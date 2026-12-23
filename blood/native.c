// POSIX interfaces missing from Blood's portable filesystem and terminal layers.
#define _DARWIN_C_SOURCE
#define _DEFAULT_SOURCE
#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <poll.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/wait.h>
#ifdef __APPLE__
#include <sys/acl.h>
#include <sys/ioctl.h>
#include <sys/random.h>
#endif
#include <termios.h>
#include <unistd.h>

static int output_failed;

int wut_output_failed(void) {
    int result = output_failed;
    output_failed = 0;
    return result;
}

int wut_write(int fd, const unsigned char *p, size_t n) {
    FILE *f = fd == 1 ? stdout : stderr;
    if (fwrite(p, 1, n, f) == n && fflush(f) == 0) return 1;
    if (fd == 1 && errno != EPIPE) output_failed = 1;
    return 0;
}

static struct termios original;
static volatile sig_atomic_t interrupted;
static void cancel(int sig) { (void)sig; interrupted = 1; }

void wut_pause(int ms) {
    if (!interrupted) poll(NULL, 0, ms);
}

void wut_init(void) {
    umask(0077);
    struct sigaction action = {.sa_handler = cancel};
    sigemptyset(&action.sa_mask);
    sigaction(SIGINT, &action, NULL);
}

int wut_cancelled(void) {
    int result = interrupted;
    interrupted = 0;
    return result;
}

int wut_raw(int enable) {
    if (!enable) {
        int status = tcsetattr(0, TCSANOW, &original);
#ifdef __APPLE__
        // Darwin sets PENDIN on return to canonical mode. Let the driver
        // finish the transition without discarding buffered input.
        int pending;
        if (!status && (original.c_lflag & ICANON)) (void)ioctl(0, FIONREAD, &pending);
#endif
        return status;
    }
    if (tcgetattr(0, &original)) return -1;
    struct termios mode = original;
    mode.c_lflag &= ~(ECHO | ICANON | ISIG | IEXTEN);
    mode.c_iflag &= ~(ICRNL | IXON);
    mode.c_cc[VMIN] = 1;
    mode.c_cc[VTIME] = 0;
    return tcsetattr(0, TCSANOW, &mode);
}

int wut_byte(int timeout) {
    struct pollfd input = {0, POLLIN, 0};
    unsigned char b;
    if (poll(&input, 1, timeout) <= 0 || read(0, &b, 1) != 1) return -1;
    return b;
}

int wut_piped(void) {
    struct stat s;
    return !fstat(0, &s) && (S_ISFIFO(s.st_mode) || S_ISREG(s.st_mode));
}

static int no_acl(int fd) {
#ifdef __APPLE__
    acl_t acl = acl_get_fd_np(fd, ACL_TYPE_EXTENDED);
    if (!acl) return errno == ENOENT;
    acl_entry_t entry;
    int empty = acl_get_entry(acl, ACL_FIRST_ENTRY, &entry) == -1 && errno == EINVAL;
    acl_free(acl);
    return empty;
#else
    (void)fd;
    return 1;
#endif
}

static int private_dir(int dir, int repair);

// Walk one directory descriptor at a time. Workspace operations reject
// absolute paths, parent traversal and symlinks, including intermediate ones.
static int parent_fd(char *path, int workspace, int create, int key, char **leaf) {
    if (workspace && path[0] == '/') return -1;
    int flags = O_DIRECTORY | O_RDONLY | O_CLOEXEC;
    int dir = open(path[0] == '/' ? "/" : ".", flags);
    char *start = path, *slash;
    // key paths end with wut/[provider/]credentials. Only the managed
    // directories may be tightened, never an XDG or home directory.
    char *managed = NULL;
    if (key) {
        for (char *p = path; (p = strstr(p, "/wut/")); p++) managed = p + 1;
        if (!managed) { if (dir >= 0) close(dir); errno = EINVAL; return -1; }
    }
    while (dir >= 0 && (slash = strchr(start, '/'))) {
        *slash = 0;
        if (*start && strcmp(start, ".")) {
            if (workspace && !strcmp(start, "..")) { close(dir); return -1; }
            if (create) mkdirat(dir, start, 0700);
            int next = openat(dir, start, flags | ((workspace || (managed && start >= managed)) ? O_NOFOLLOW : 0));
            if (next >= 0 && managed && start >= managed && !private_dir(next, create)) {
                close(next);
                close(dir);
                errno = EACCES;
                return -1;
            }
            close(dir);
            dir = next;
        }
        start = slash + 1;
    }
    *leaf = start;
    if (workspace && !strcmp(start, "..")) {
        if (dir >= 0) close(dir);
        return -1;
    }
    return dir;
}

static int private_dir(int dir, int repair) {
    struct stat s;
    if (fstat(dir, &s) || s.st_uid != geteuid() || !no_acl(dir)) return 0;
    if (!(s.st_mode & 0077)) return 1;
    return repair && !fchmod(dir, 0700);
}

// A successful open returns the size and leaves exactly one descriptor
// for the caller. Negative results distinguish absent, unsafe and oversized.
int64_t wut_open(const char *p, size_t n, int kind, uint64_t limit, int *fd) {
    char path[PATH_MAX], *leaf;
    if (!n || n >= sizeof path || memchr(p, 0, n)) return -2;
    memcpy(path, p, n);
    path[n] = 0;
    int dir = parent_fd(path, kind == 2, 0, kind == 1, &leaf);
    if (dir < 0) return kind != 2 && errno == ENOENT ? -1 : -2;
    int file = openat(dir, leaf, O_RDONLY | (kind == 0 ? 0 : O_NOFOLLOW) | O_NOCTTY | O_NONBLOCK | O_CLOEXEC);
    int missing = file < 0 && errno == ENOENT;
    int safe = kind != 1 || private_dir(dir, 0);
    close(dir);
    if (file < 0) return missing ? -1 : -2;
    struct stat s;
    if (fstat(file, &s) || !S_ISREG(s.st_mode)) { close(file); return -2; }
    if (!safe || (kind == 2 && s.st_nlink != 1) || (kind == 1 && (!no_acl(file) || s.st_uid != geteuid() || s.st_nlink != 1 || (s.st_mode & 07177)))) {
        close(file);
        return -3;
    }
    if ((uint64_t)s.st_size > limit) { close(file); return -4; }
    *fd = file;
    return s.st_size;
}

int wut_read(int fd, unsigned char *dest, size_t length) {
    size_t off = 0;
    while (off < length) {
        ssize_t n = read(fd, dest + off, length - off);
        if (n <= 0) break;
        off += n;
    }
    close(fd);
    return off == length;
}

int wut_save(const char *p, size_t n, const char *data, size_t len, int key) {
    char path[PATH_MAX], *leaf, tmp[96];
    if (!n || n >= sizeof path || memchr(p, 0, n)) return 0;
    memcpy(path, p, n);
    path[n] = 0;
    int dir = parent_fd(path, 0, 1, key, &leaf);
    if (dir < 0) return 0;
    struct stat s;
    int ok = 0;
    if (key && !private_dir(dir, 1)) goto done;
    if (fstatat(dir, leaf, &s, AT_SYMLINK_NOFOLLOW) == 0 &&
        (!S_ISREG(s.st_mode) || s.st_uid != geteuid() || s.st_nlink != 1)) goto done;
    unsigned int nonce;
    if (getentropy(&nonce, sizeof nonce)) goto done;
    snprintf(tmp, sizeof tmp, ".credentials.%ld.%08x.tmp", (long)getpid(), nonce);
    int fd = openat(dir, tmp, O_CREAT | O_EXCL | O_WRONLY | O_CLOEXEC, 0600);
    if (fd < 0) goto done;
    size_t off = 0;
    while (off < len) {
        ssize_t count = write(fd, data + off, len - off);
        if (count <= 0) break;
        off += count;
    }
    ok = off == len && (!key || no_acl(fd)) && !fsync(fd);
    if (close(fd) || !ok || renameat(dir, tmp, dir, leaf)) {
        unlinkat(dir, tmp, 0);
        ok = 0;
    }
done:
    close(dir);
    return ok;
}

int wut_kind(const char *p, size_t n) {
    char path[PATH_MAX], *leaf;
    if (!n || n >= sizeof path || memchr(p, 0, n)) return 0;
    memcpy(path, p, n);
    path[n] = 0;
    int dir = parent_fd(path, 1, 0, 0, &leaf);
    if (dir < 0) return 0;
    struct stat s;
    int ok = !fstatat(dir, *leaf ? leaf : ".", &s, AT_SYMLINK_NOFOLLOW);
    close(dir);
    return ok && S_ISDIR(s.st_mode) ? 2 : 0;
}


int wut_enter(const char *p, size_t n) {
    char path[PATH_MAX];
    if (!n || n >= sizeof path || p[0] != '/' || memchr(p, 0, n)) return 0;
    memcpy(path, p, n);
    path[n] = 0;
    return chdir(path) == 0;
}

int wut_delete_session(const char *p, size_t n) {
    char path[PATH_MAX], *leaf;
    if (!n || n >= sizeof path || memchr(p, 0, n)) return 0;
    memcpy(path, p, n);
    path[n] = 0;
    int dir = parent_fd(path, 0, 0, 0, &leaf);
    if (dir < 0) return 0;
    struct stat s;
    int ok = !fstatat(dir, leaf, &s, AT_SYMLINK_NOFOLLOW) && S_ISREG(s.st_mode)
        && s.st_uid == geteuid() && !unlinkat(dir, leaf, 0);
    close(dir);
    return ok;
}

// An opt-in per-user executable, never a command from a workspace or model.
// Return 0 for absent, -1 for unsafe/failed, or the length of one bounded key.
int wut_go_helper(unsigned char *out, size_t cap) {
    const char *home = getenv("HOME");
    if (!home || home[0] != '/') return 0;
    char path[PATH_MAX], dir[PATH_MAX];
    struct stat s;
    if (snprintf(path, sizeof path, "%s/.local/libexec/wut-opencode-go", home) >= (int)sizeof path) return -1;
    if (lstat(path, &s)) return errno == ENOENT || errno == ENOTDIR ? 0 : -1;
    if (!S_ISREG(s.st_mode) || s.st_uid != geteuid() || s.st_nlink != 1 || (s.st_mode & 07777) != 0700) return -1;
    strcpy(dir, path);
    for (int i = 0; i < 2; i++) {
        *strrchr(dir, '/') = 0;
        if (lstat(dir, &s) || !S_ISDIR(s.st_mode) || s.st_uid != geteuid() || (s.st_mode & 0022)) return -1;
    }
    int fds[2];
    if (pipe(fds)) return -1;
    pid_t pid = fork();
    if (pid == 0) {
        close(fds[0]);
        int null = open("/dev/null", O_RDWR);
        if (null < 0 || chdir(home) || dup2(null, 0) < 0 || dup2(null, 2) < 0 ||
            dup2(fds[1], 1) < 0) _exit(1);
        if (null > 2) close(null);
        if (fds[1] > 2) close(fds[1]);
        execl(path, path, (char *)NULL);
        _exit(1);
    }
    close(fds[1]);
    if (pid < 0) { close(fds[0]); return -1; }
    size_t n = 0;
    int eof = 0;
    while (n < cap) {
        ssize_t got = read(fds[0], out + n, cap - n);
        if (got <= 0) { eof = got == 0; break; }
        n += got;
    }
    close(fds[0]);
    if (!eof) kill(pid, SIGKILL);
    int status;
    while (waitpid(pid, &status, 0) < 0) if (errno != EINTR) return -1;
    if (!eof || !n || !WIFEXITED(status) || WEXITSTATUS(status)) return -1;
    return (int)n;
}
