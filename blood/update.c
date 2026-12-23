// Fixed release commands only. No user or model text is interpolated into shell code.
#define _DARWIN_C_SOURCE
#define _DEFAULT_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdio.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>
#ifdef __APPLE__
#include <mach-o/dyld.h>
#endif

// Embed the same checksum-verifying installer that is used for shell installs.
// The embedded script checks the new executable for OpenCode support during key setup.
#ifdef __APPLE__
#define START "_wut_installer"
#else
#define START "wut_installer"
#endif
__asm__(".pushsection "
#ifdef __APPLE__
        "__TEXT,__const"
#else
        ".rodata"
#endif
        "\n.globl " START "\n" START ":\n.incbin \"../install.sh\"\n.byte 0\n.popsection");
extern const char wut_installer[];

static int executable(char *path) {
#ifdef __APPLE__
    char name[PATH_MAX];
    uint32_t len = sizeof name;
    return !_NSGetExecutablePath(name, &len) && realpath(name, path);
#else
    ssize_t n = readlink("/proc/self/exe", path, PATH_MAX);
    if (n <= 0 || n >= PATH_MAX) return 0;
    path[n] = 0;
    return 1;
#endif
}

int wut_release_json(char *buffer, size_t cap) {
    FILE *f = popen(
        "gh api repos/ethanolivertroy/wut/releases/latest 2>/dev/null || "
        "curl --proto '=https' --tlsv1.2 -fsSL --connect-timeout 10 --max-time 30 "
        "https://api.github.com/repos/ethanolivertroy/wut/releases/latest || "
        "wget -T 30 -t 1 -qO- https://api.github.com/repos/ethanolivertroy/wut/releases/latest", "r");
    if (!f) return -1;
    size_t n = fread(buffer, 1, cap, f);
    int ok = feof(f) && !ferror(f);
    return pclose(f) == 0 && ok && n < cap ? (int)n : -1;
}

static int success(pid_t pid) {
    int status;
    if (pid < 0) return 0;
    while (waitpid(pid, &status, 0) < 0) if (errno != EINTR) return 0;
    return WIFEXITED(status) && WEXITSTATUS(status) == 0;
}

int wut_install(const char *v, size_t n) {
    char path[PATH_MAX], version[64];
    if (n >= sizeof version || !executable(path)) return 0;
    memcpy(version, v, n);
    version[n] = 0;
    char *slash = strrchr(path, '/');
    if (!slash || strcmp(slash, "/wut")) return -1;
    *slash = 0;
    pid_t pid = fork();
    if (pid == 0) {
        if (setenv("WUT_INSTALL_DIR", path, 1)) _exit(1);
        execl("/bin/sh", "sh", "-c", wut_installer, "sh", version, (char *)NULL);
        _exit(1);
    }
    return success(pid);
}

int wut_refresh(void) {
    char path[PATH_MAX];
    if (!executable(path)) return 0;
    pid_t pid = fork();
    if (pid == 0) {
        if (setsid() < 0) _exit(1);
        int fd = open("/dev/null", O_RDWR);
        if (fd < 0) _exit(1);
        for (int i = 0; i < 3; i++) if (dup2(fd, i) < 0) _exit(1);
        if (fd > 2) close(fd);
        pid_t child = fork();
        if (child != 0) _exit(child < 0);
        execl(path, path, "--internal-update-check", (char *)NULL);
        _exit(1);
    }
    return success(pid);
}

int wut_lock(const char *name, size_t n, int wait) {
    char path[PATH_MAX];
    if (!n || n >= sizeof path || memchr(name, 0, n)) return -1;
    memcpy(path, name, n);
    path[n] = 0;
    int fd = open(path, O_RDONLY | O_NONBLOCK | O_CREAT | O_NOFOLLOW | O_CLOEXEC, 0600);
    if (fd < 0) return -1;
    struct stat s;
    if (!fstat(fd, &s) && S_ISREG(s.st_mode) && !flock(fd, LOCK_EX | (wait ? 0 : LOCK_NB))) return fd;
    close(fd);
    return -1;
}

void wut_unlock(int fd) { close(fd); }
