// One transfer at a time. Keep the multi handle for connection reuse.
// The Blood caller consumes complete SSE lines and can stop at [DONE].
#include <curl/curl.h>
#include <dlfcn.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>

extern int wut_cancelled(void);

// Avoid loading the TLS stack for local operations like --models and
// --set-key. The header supplies the precise ABI for each function.
#define CURL_FUNCTIONS(X) \
    X(easy_cleanup) \
    X(easy_getinfo) \
    X(easy_init) \
    X(easy_setopt) \
    X(multi_add_handle) \
    X(multi_info_read) \
    X(multi_init) \
    X(multi_perform) \
    X(multi_poll) \
    X(multi_remove_handle) \
    X(slist_append) \
    X(slist_free_all)
#define DECLARE(name) __typeof__(&curl_##name) name;
static struct { CURL_FUNCTIONS(DECLARE) } http;
#undef DECLARE

static int load_curl(void) {
    static int loaded;
    if (loaded) return 1;
#ifdef __APPLE__
    const char *path = "/usr/lib/libcurl.4.dylib";
#else
    const char *path = "libcurl.so.4";
#endif
    void *lib = dlopen(path, RTLD_LOCAL | RTLD_NOW);
    if (!lib) return 0;
#define LOAD(name) if (!(http.name = dlsym(lib, "curl_" #name))) { dlclose(lib); return 0; }
    CURL_FUNCTIONS(LOAD)
#undef LOAD
    loaded = 1;
    return 1;
}
#undef CURL_FUNCTIONS

#define LINE_LIMIT (1024 * 1024)
#define BODY_LIMIT (16 * LINE_LIMIT)
static CURLM *pool;
static CURL *request;
static struct curl_slist *headers;
static char *pending;
static size_t used, offset, total, capacity;
static int finished;
static int retry_ms, has_ms;

int wut_retry_ms(void) { return retry_ms; }

// libcurl header slices are not NUL terminated. Bound delays to the entire
// triage budget before conversion, including on overflowing Retry-After.
static size_t retry_header(char *bytes, size_t size, size_t count, void *ctx) {
    (void)ctx;
    size_t n = size * count;
    int ms = n >= 15 && !strncasecmp(bytes, "retry-after-ms:", 15);
    if (!ms && (has_ms || n < 12 || strncasecmp(bytes, "retry-after:", 12))) return n;
    size_t prefix = ms ? 15 : 12;
    char value[64];
    if (n - prefix >= sizeof value) { retry_ms = 2000; return n; }
    memcpy(value, bytes + prefix, n - prefix);
    value[n - prefix] = 0;
    double delay = strtod(value, NULL) * (ms ? 1 : 1000);
    if (delay >= 0) {
        retry_ms = delay >= 2000 ? 2000 : (int)delay;
        has_ms = ms;
    }
    return n;
}

static size_t receive(char *bytes, size_t size, size_t count, void *ctx) {
    (void)ctx;
    size_t n = size * count;
    if (n > BODY_LIMIT - total) return 0;
    if (!n) return 0;
    if (used + n > capacity) {
        size_t target = capacity ? capacity : 16384;
        while (target < used + n) target *= 2;
        char *next = realloc(pending, target);
        if (!next) return 0;
        pending = next;
        capacity = target;
    }
    memcpy(pending + used, bytes, n);
    used += n;
    total += n;
    return n;
}

void wut_end(void) {
    if (request) {
        http.multi_remove_handle(pool, request);
        http.easy_cleanup(request);
    }
    request = NULL;
    http.slist_free_all(headers);
    headers = NULL;
    free(pending);
    pending = NULL;
    used = offset = total = capacity = 0;
    finished = 0;
}

static int header(const char *s) {
    struct curl_slist *list = http.slist_append(headers, s);
    if (!list) return 0;
    headers = list;
    return 1;
}

// Do not retain pointers into borrowed Blood slices beyond this call.
int wut_start(const char *url, size_t nu, const char *key, size_t nk,
              const char *data, size_t n, int local, int timeout, int exa,
              const char *session, size_t ns) {
    char address[4096], auth[4200];
    if (nu >= sizeof address || nk > 4096 || memchr(url, 0, nu)) return 0;
    for (size_t i = 0; i < nk; ++i) if (key[i] < 33 || key[i] > 126) return 0;
    memcpy(address, url, nu);
    address[nu] = 0;
    snprintf(auth, sizeof auth, "%s%.*s", exa ? "x-api-key: " : "Authorization: Bearer ", (int)nk, key);
    if (!load_curl()) return 0;
    if (!pool) pool = http.multi_init();
    if (!pool || !(request = http.easy_init())) return 0;
    if (!header(auth) || !header("Content-Type: application/json") || !header("Expect:")) goto fail;
#define SET(opt, value) if (http.easy_setopt(request, CURLOPT_##opt, value) != CURLE_OK) goto fail
    if (ns) {
        char id[160];
        if (ns > 128 || memchr(session, 0, ns) || memchr(session, '\r', ns) || memchr(session, '\n', ns)) goto fail;
        snprintf(id, sizeof id, "x-opencode-session: %.*s", (int)ns, session);
        if (!header(id)) goto fail;
        SET(USERAGENT, "wut/blood");
    }
    SET(URL, address);
    SET(HTTPHEADER, headers);
    SET(POSTFIELDSIZE_LARGE, (curl_off_t)n);
    SET(COPYPOSTFIELDS, data);
    SET(WRITEFUNCTION, receive);
    SET(CONNECTTIMEOUT, 10L);
    retry_ms = has_ms = 0;
    SET(HEADERFUNCTION, retry_header);
    SET(TIMEOUT_MS, (long)timeout);
    SET(LOW_SPEED_LIMIT, 1L);
    SET(LOW_SPEED_TIME, 90L);
    SET(NOSIGNAL, 1L);
    SET(FOLLOWLOCATION, 0L);
    if (local) { SET(PROXY, ""); }
#undef SET
    if (http.multi_add_handle(pool, request) == CURLM_OK) return 1;
fail:
    wut_end();
    return 0;
}

int wut_status(void) {
    long status = 0;
    http.easy_getinfo(request, CURLINFO_RESPONSE_CODE, &status);
    return (int)status;
}

// Return byte count, -1 for EOF, -2 for transport failure, -3 for
// cancellation, -4 for an oversized line, or -5 for a display tick.
int wut_line(char *out, size_t cap) {
    for (;;) {
        if (wut_cancelled()) return -3;
        size_t left = used - offset;
        if (left) {
            char *line = pending + offset;
            char *end = memchr(line, '\n', left);
            size_t n = end ? (size_t)(end - line) : left;
            if (n > cap) return -4;
            if (end || finished) {
                memcpy(out, line, n);
                offset += n + (end != NULL);
                return (int)n;
            }
        }
        if (finished) return finished;
        if (offset) {
            if (left) memmove(pending, pending + offset, left);
            offset = 0;
            used = left;
        }
        int running;
        size_t before = used;
        if (http.multi_perform(pool, &running) != CURLM_OK) return -2;
        if (!running) {
            int queued;
            CURLMsg *msg = http.multi_info_read(pool, &queued);
            finished = msg && msg->msg == CURLMSG_DONE && msg->data.result == CURLE_OK ? -1 : -2;
        } else if (used == before) {
            int ready = 0;
            if (http.multi_poll(pool, NULL, 0, 100, &ready) != CURLM_OK) return -2;
            if (!ready) return -5;
        }
    }
}
