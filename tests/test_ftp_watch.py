import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def build_and_run(work, sources, test_source, headers):
    for name, text in headers.items():
        (work / name).write_text(textwrap.dedent(text))
    (work / "test.c").write_text(textwrap.dedent(test_source))
    executable = work / "test"
    subprocess.run(
        ["cc", "-std=c99", "-Wall", "-Wextra", "-Werror", "-I", str(work),
         "-I", str(ROOT / "src"), str(work / "test.c"),
         *(str(ROOT / "src" / source) for source in sources),
         "-o", str(executable)],
        check=True,
        cwd=ROOT,
    )
    subprocess.run([str(executable)], check=True, cwd=ROOT)


NET_HEADERS = {
    "vitasdk.h": """
        #include <stddef.h>
        typedef int SceUID;
        #define SCE_NETCTL_STATE_DISCONNECTED 0
        #define SCE_NETCTL_STATE_CONNECTED 3
        SceUID sceKernelCreateThread(const char *, int (*)(unsigned, void *),
            int, int, int, int, const void *);
        int sceKernelStartThread(SceUID, unsigned, const void *);
        int sceKernelDeleteThread(SceUID);
        int sceKernelDelayThread(unsigned);
    """,
    "taihen.h": """
        #include <stdint.h>
        int taiGetModuleExportFunc(const char *, uint32_t, uint32_t, uintptr_t *);
    """,
    "ftpvita.h": """
        void ftpvita_set_file_buf_size(unsigned);
        int ftpvita_init_existing_network(char *, unsigned short *);
        int ftpvita_add_device(const char *);
        void ftpvita_fini(void);
        int ftpvita_status_report(char *, unsigned);
    """,
}


class FtpWatchdogTests(unittest.TestCase):
    def test_missed_greetings_and_requests_restart_the_ftp_server(self):
        with tempfile.TemporaryDirectory() as directory:
            build_and_run(Path(directory), ["net.c"], r"""
                #include "net.h"
                #include <assert.h>
                #include <stdint.h>
                #include <stdio.h>
                #include <string.h>
                #include <vitasdk.h>

                volatile int run = 1;
                static unsigned polls, ftp_starts, ftp_stops, probes, logs;
                static int ftp_online;
                static char last_reason[32];

                static int get_state(int *state) { *state = 3; return 0; }

                int taiGetModuleExportFunc(const char *name, uint32_t library,
                    uint32_t symbol, uintptr_t *address)
                {
                    (void)name; (void)library; (void)symbol;
                    *address = (uintptr_t)get_state;
                    return 0;
                }
                int cmd_start(void) { return 0; }
                void cmd_end(void) {}

                int ftpvita_init_existing_network(char *ip, unsigned short *port)
                {
                    assert(!ftp_online);
                    strcpy(ip, "192.168.1.20");
                    *port = 1337;
                    ftp_online = 1;
                    ++ftp_starts;
                    return 0;
                }
                void ftpvita_fini(void)
                {
                    assert(ftp_online);
                    ftp_online = 0;
                    ++ftp_stops;
                }
                void ftpvita_set_file_buf_size(unsigned size) { (void)size; }
                int ftpvita_add_device(const char *name) { (void)name; return 1; }
                int ftpvita_status_report(char *buf, unsigned size)
                {
                    return snprintf(buf, size, "initialized=1\n");
                }
                void heap_stats(size_t *a, size_t *b, size_t *c)
                { *a = 1000; *b = 2000; *c = 1048576; }

                int ftp_watch_probe(const char *ip, unsigned short port)
                {
                    assert(ftp_online);
                    assert(strcmp(ip, "192.168.1.20") == 0 && port == 1337);
                    ++probes;
                    /* Answer, then a closed connection (ignored), then three
                     * silent probes. */
                    if (probes == 1)
                        return 220;
                    if (probes == 2)
                        return -1;
                    return (int)0x80410123;
                }
                int ftp_watch_probe_timed_out(int result)
                {
                    return result == (int)0x80410123;
                }
                void ftp_watch_log(const char *reason, int probe)
                {
                    ++logs;
                    strcpy(last_reason, reason);
                    if (logs == 1)
                        assert(probe == (int)0x80410123 &&
                            strcmp(reason, "no greeting") == 0);
                }

                int sceKernelDelayThread(unsigned duration)
                {
                    (void)duration;
                    ++polls;
                    if (polls == 149)
                        assert(ftp_online && probes == 4 && logs == 0);
                    if (polls == 150)
                        assert(!ftp_online && probes == 5 && logs == 1);
                    if (polls == 151)
                        assert(ftp_online && ftp_starts == 2);
                    if (polls == 155)
                        net_ftp_request_restart();
                    if (polls == 156)
                        assert(!ftp_online && logs == 2 &&
                            strcmp(last_reason, "requested") == 0);
                    if (polls == 160)
                        run = 0;
                    return 0;
                }
                SceUID sceKernelCreateThread(const char *name,
                    int (*entry)(unsigned, void *), int priority, int stack,
                    int attr, int affinity, const void *option)
                {
                    (void)name; (void)entry; (void)priority; (void)stack;
                    (void)attr; (void)affinity; (void)option;
                    return -1;
                }
                int sceKernelStartThread(SceUID thread, unsigned size, const void *arg)
                { (void)thread; (void)size; (void)arg; return -1; }
                int sceKernelDeleteThread(SceUID thread) { (void)thread; return -1; }

                int main(void)
                {
                    char status[256];

                    assert(net_thread(0, 0) == 0);
                    assert(ftp_starts == 3 && ftp_stops == 2 && probes == 5);
                    net_ftp_status(status, sizeof(status));
                    assert(strstr(status, "running=1 restarts=2") != NULL);
                    assert(strstr(status, "initialized=1") != NULL);
                    assert(strstr(status,
                        "heap: 1000 in use, 2000 peak, 1048576 capacity") != NULL);
                    net_end();
                    assert(!ftp_online);
                    return 0;
                }
            """, NET_HEADERS)

    def test_a_probe_that_never_worked_does_not_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            build_and_run(Path(directory), ["net.c"], r"""
                #include "net.h"
                #include <assert.h>
                #include <stdint.h>
                #include <stdio.h>
                #include <string.h>
                #include <vitasdk.h>

                volatile int run = 1;
                static unsigned polls, ftp_starts, probes;

                static int get_state(int *state) { *state = 3; return 0; }
                int taiGetModuleExportFunc(const char *name, uint32_t library,
                    uint32_t symbol, uintptr_t *address)
                {
                    (void)name; (void)library; (void)symbol;
                    *address = (uintptr_t)get_state;
                    return 0;
                }
                int cmd_start(void) { return 0; }
                void cmd_end(void) {}
                int ftpvita_init_existing_network(char *ip, unsigned short *port)
                { strcpy(ip, "10.0.0.2"); *port = 1337; ++ftp_starts; return 0; }
                void ftpvita_fini(void) {}
                void ftpvita_set_file_buf_size(unsigned size) { (void)size; }
                int ftpvita_add_device(const char *name) { (void)name; return 1; }
                void heap_stats(size_t *a, size_t *b, size_t *c)
                { *a = *b = *c = 0; }
                int ftpvita_status_report(char *buf, unsigned size)
                { (void)buf; (void)size; return 0; }
                int ftp_watch_probe(const char *ip, unsigned short port)
                { (void)ip; (void)port; ++probes; return (int)0x80410123; }
                int ftp_watch_probe_timed_out(int result)
                { return result == (int)0x80410123; }
                void ftp_watch_log(const char *reason, int probe)
                { (void)reason; (void)probe; assert(0); }
                int sceKernelDelayThread(unsigned duration)
                { (void)duration; if (++polls == 300) run = 0; return 0; }
                SceUID sceKernelCreateThread(const char *name,
                    int (*entry)(unsigned, void *), int priority, int stack,
                    int attr, int affinity, const void *option)
                {
                    (void)name; (void)entry; (void)priority; (void)stack;
                    (void)attr; (void)affinity; (void)option;
                    return -1;
                }
                int sceKernelStartThread(SceUID thread, unsigned size, const void *arg)
                { (void)thread; (void)size; (void)arg; return -1; }
                int sceKernelDeleteThread(SceUID thread) { (void)thread; return -1; }

                int main(void)
                {
                    assert(net_thread(0, 0) == 0);
                    assert(ftp_starts == 1 && probes == 10);
                    return 0;
                }
            """, NET_HEADERS)

    def test_probe_reads_a_split_greeting_and_rejects_silence(self):
        headers = {
            "vitasdk.h": """
                #include <stddef.h>
                #include <stdint.h>
                typedef int SceUID;
                typedef struct { int sin_family; unsigned short sin_port;
                    uint32_t sin_addr; } SceNetSockaddrIn;
                typedef struct { int unused; } SceNetSockaddr;
                typedef struct { unsigned short year, month, day, hour,
                    minute, second; unsigned int microsecond; } SceDateTime;
                typedef struct { long long st_size; } SceIoStat;
                #define SCE_NET_AF_INET 2
                #define SCE_NET_SOCK_STREAM 1
                #define SCE_NET_SOL_SOCKET 0xffff
                #define SCE_NET_SO_SNDTIMEO 0x1005
                #define SCE_NET_SO_RCVTIMEO 0x1006
                #define SCE_O_WRONLY 2
                #define SCE_O_CREAT 0x200
                #define SCE_O_APPEND 0x100
                #define SCE_O_TRUNC 0x400
                int sceNetSocket(const char *, int, int, int);
                int sceNetSetsockopt(int, int, int, const void *, unsigned);
                unsigned short sceNetHtons(unsigned short);
                int sceNetInetPton(int, const char *, void *);
                int sceNetConnect(int, const SceNetSockaddr *, unsigned);
                int sceNetRecv(int, void *, unsigned, int);
                int sceNetSend(int, const void *, unsigned, int);
                int sceNetSocketClose(int);
                int sceIoGetstat(const char *, SceIoStat *);
                SceUID sceIoOpen(const char *, int, int);
                int sceIoWrite(SceUID, const void *, unsigned);
                int sceIoClose(SceUID);
                int sceRtcGetCurrentClockLocalTime(SceDateTime *);
            """,
            "ftpvita.h": """
                int ftpvita_status_report(char *, unsigned);
            """,
        }
        with tempfile.TemporaryDirectory() as directory:
            build_and_run(Path(directory), ["ftp_watch.c"], r"""
                #include "ftp_watch.h"
                #include <assert.h>
                #include <string.h>
                #include <vitasdk.h>

                static const char *script;
                static int open_sockets, sent_quit, connect_result;

                int sceNetSocket(const char *n, int a, int b, int c)
                { (void)n; (void)a; (void)b; (void)c; ++open_sockets; return 7; }
                int sceNetSetsockopt(int s, int l, int o, const void *v, unsigned n)
                { (void)s; (void)l; (void)o; (void)v; (void)n; return 0; }
                unsigned short sceNetHtons(unsigned short v) { return v; }
                int sceNetInetPton(int af, const char *ip, void *out)
                { (void)af; (void)out; return strcmp(ip, "bad") ? 1 : 0; }
                int sceNetConnect(int s, const SceNetSockaddr *a, unsigned n)
                { (void)s; (void)a; (void)n; return connect_result; }
                int sceNetRecv(int s, void *buf, unsigned size, int flags)
                {
                    (void)s; (void)flags; (void)size;
                    if (!*script)
                        return (int)0x80410123; /* timed out */
                    /* Deliver one byte at a time to exercise reassembly. */
                    *(char *)buf = *script++;
                    return 1;
                }
                int sceNetSend(int s, const void *buf, unsigned size, int flags)
                {
                    (void)s; (void)flags;
                    assert(size == 6 && memcmp(buf, "QUIT\r\n", 6) == 0);
                    ++sent_quit;
                    return 6;
                }
                int sceNetSocketClose(int s) { assert(s == 7); --open_sockets; return 0; }
                int sceIoGetstat(const char *p, SceIoStat *st) { (void)p; (void)st; return -1; }
                SceUID sceIoOpen(const char *p, int f, int m) { (void)p; (void)f; (void)m; return -1; }
                int sceIoWrite(SceUID fd, const void *b, unsigned n) { (void)fd; (void)b; (void)n; return 0; }
                int sceIoClose(SceUID fd) { (void)fd; return 0; }
                int sceRtcGetCurrentClockLocalTime(SceDateTime *t) { (void)t; return 0; }
                int ftpvita_status_report(char *b, unsigned n) { (void)b; (void)n; return 0; }

                int main(void)
                {
                    script = "220 VitaCompanion Server ready.\r\n";
                    assert(ftp_watch_probe("192.168.1.20", 1337) == 220);
                    assert(sent_quit == 1 && open_sockets == 0);

                    script = "421 Too many FTP clients.\r\n";
                    assert(ftp_watch_probe("192.168.1.20", 1337) == 421);

                    script = "";
                    assert(ftp_watch_probe("192.168.1.20", 1337) < 0);
                    script = "HTTP/1.1";
                    assert(ftp_watch_probe("192.168.1.20", 1337) < 0);

                    connect_result = -1;
                    script = "220 ";
                    assert(ftp_watch_probe("192.168.1.20", 1337) < 0);
                    connect_result = 0;
                    assert(ftp_watch_probe("bad", 1337) < 0);

                    assert(sent_quit == 2 && open_sockets == 0);

                    assert(ftp_watch_probe_timed_out((int)0x80410123));
                    assert(ftp_watch_probe_timed_out((int)0x8041013C));
                    assert(!ftp_watch_probe_timed_out(-1));
                    assert(!ftp_watch_probe_timed_out((int)0x8041013D));
                    assert(!ftp_watch_probe_timed_out(220));
                    return 0;
                }
            """, headers)

    def test_library_bounds_waits_and_drops_idle_control_connections(self):
        source = (ROOT / "vendor" / "libftpvita" / "ftpvita.c").read_text()
        self.assertIn("CONTROL_SOCKET_IDLE_TIMEOUT_US", source)
        self.assertIn("SCE_NET_SO_RCVTIMEO, &idle_us", source)
        self.assertIn("sceNetSocketAbort(server_sockfd, 0)", source)
        self.assertIn("sceKernelWaitThreadEnd(server_thid, NULL, &wait_timeout)",
                      source)
        self.assertIn("sceKernelWaitThreadEnd(it->thid, NULL, &wait_timeout)",
                      source)
        self.assertIn("int ftpvita_status_report(char *buf, size_t size)", source)
        self.assertIn("refused: thread=%u alloc=%u start=%u", source)
        self.assertIn("thread_failures++;", source)


if __name__ == "__main__":
    unittest.main()
