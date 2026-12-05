#include "net.h"

#include "cmd.h"
#include "ftp_watch.h"
#include "heap.h"
#include "log.h"

#include <ftpvita.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <taihen.h>
#include <vitasdk.h>

#define NETCTL_LIBRARY_NID 0xC6083AE1u
#define NETCTL_GET_STATE_NID 0x6D26AC68u
#define NETWORK_POLL_US (1000 * 1000)
/* Probe the FTP greeting every 30 polls; restart after three silent
 * probes in a row. */
#define FTP_PROBE_POLLS 30
#define FTP_PROBE_FAILURES 3

#ifndef FTP_PORT
#define FTP_PORT 1337
#endif

extern volatile int run;

volatile int net_connected;

SceUID net_thid = -1;
static bool command_started;
static bool ftp_started;
static char ftp_ip[16];
static unsigned int ftp_polls;
static unsigned int ftp_failures;
static unsigned int ftp_restarts;
static int ftp_last_probe;
static bool ftp_probe_seen;
static volatile int ftp_restart_requested;

int net_start(void)
{
    int result;

    net_thid = sceKernelCreateThread("vitacompanion_net_thread", net_thread, 0x40, 0x10000, 0, 0, NULL);
    if (net_thid < 0)
        return net_thid;

    result = sceKernelStartThread(net_thid, 0, NULL);
    if (result < 0)
    {
        sceKernelDeleteThread(net_thid);
        net_thid = -1;
        return result;
    }

    return 0;
}

void net_end()
{
    net_connected = 0;
    if (command_started)
    {
        cmd_end();
        command_started = false;
    }
    if (ftp_started)
    {
        ftpvita_fini();
        ftp_started = false;
    }
}

static void do_net_connected(void)
{
    /* An occupied FTP port (e.g. VitaShell) should not block commands. */
    if (!command_started)
    {
        int result = cmd_start();
        command_started = result >= 0;
        LOG("command listener: 0x%08X\n", result);
    }
    if (ftp_started || !run)
        return;

    char vita_ip[16];
    unsigned short vita_port;
#if ENABLE_LOGGING == 1
    ftpvita_set_info_log_cb(LOG_CALLBACK);
    ftpvita_set_debug_log_cb(LOG_CALLBACK);
#endif

    ftpvita_set_file_buf_size(64 * 1024);

    int result = ftpvita_init_existing_network(vita_ip, &vita_port);
    LOG("FTP listener: 0x%08X\n", result);
    if (result >= 0)
    {
        ftpvita_add_device("ux0:");
        ftpvita_add_device("ur0:");
        ftpvita_add_device("uma0:");
        ftpvita_add_device("imc0:");
        ftpvita_add_device("xmc0:");
        ftpvita_add_device("grw0:");

        memcpy(ftp_ip, vita_ip, sizeof(ftp_ip));
        ftp_ip[sizeof(ftp_ip) - 1] = '\0';
        ftp_polls = 0;
        ftp_failures = 0;
        ftp_restart_requested = 0;
        ftp_probe_seen = false;
        ftp_started = true;
    }
}

static void ftp_restart(const char *reason)
{
    ftp_watch_log(reason, ftp_last_probe);
    LOG("FTP restart: %s\n", reason);
    ftpvita_fini();
    ftp_started = false;
    ftp_restarts++;
}

/* The FTP accept loop has been seen to stop answering while its port
 * still accepts connections. Check it end to end and start it again. */
static void ftp_watch_step(void)
{
    if (!ftp_started)
        return;

    if (ftp_restart_requested)
    {
        ftp_restart_requested = 0;
        ftp_restart("requested");
        return;
    }

    if (++ftp_polls < FTP_PROBE_POLLS)
        return;
    ftp_polls = 0;

    ftp_last_probe = ftp_watch_probe(ftp_ip, FTP_PORT);
    if (ftp_last_probe >= 0)
    {
        ftp_failures = 0;
        ftp_probe_seen = true;
        return;
    }
    /* Only trust a failed probe once a probe has worked on this server:
     * if the probe itself cannot reach the port, never restart. */
    if (!ftp_watch_probe_timed_out(ftp_last_probe))
        return;
    if (ftp_probe_seen && ++ftp_failures >= FTP_PROBE_FAILURES)
    {
        ftp_failures = 0;
        ftp_restart("no greeting");
    }
}

void net_ftp_request_restart(void)
{
    ftp_restart_requested = 1;
}

void net_ftp_status(char *buf, unsigned int size)
{
    size_t in_use, peak, capacity;
    int used;

    if (!buf || size == 0)
        return;
    heap_stats(&in_use, &peak, &capacity);
    used = snprintf(buf, size,
        "running=%d restarts=%u last_probe=%d probe_ok=%d misses=%u\n"
        "heap: %u in use, %u peak, %u capacity\n",
        ftp_started ? 1 : 0, ftp_restarts, ftp_last_probe,
        ftp_probe_seen ? 1 : 0, ftp_failures, (unsigned int)in_use,
        (unsigned int)peak, (unsigned int)capacity);
    if (used < 0 || (unsigned int)used >= size)
        return;
    if (ftp_started)
        ftpvita_status_report(buf + used, size - (unsigned int)used);
}

int net_thread(unsigned int args, void* argp)
{
    int (*get_state)(int *) = NULL;
#if ENABLE_LOGGING == 1
    int last_state = -1;
    int last_result = -1;
#endif

    (void)args;
    (void)argp;

    /* SceShell owns Net and NetCtl. Calling sceNetCtlInit before Shell's
     * IPC client exists can crash its failure cleanup on firmware 3.60.
     * Resolve the query after the library loads. The query returns an error
     * until Shell has initialized the service. */
    while (run)
    {
        if (!get_state)
        {
            uintptr_t address = 0;
            int result = taiGetModuleExportFunc("SceLibNetCtl",
                NETCTL_LIBRARY_NID, NETCTL_GET_STATE_NID, &address);
            if (result >= 0 && address != 0)
            {
                get_state = (int (*)(int *))address;
                LOG("NetCtl state query resolved\n");
            }
        }

        if (get_state)
        {
            int state = SCE_NETCTL_STATE_DISCONNECTED;
            int result = get_state(&state);
#if ENABLE_LOGGING == 1
            if (result != last_result || state != last_state)
            {
                LOG("NetCtl state query: 0x%08X state=%d\n", result, state);
                last_result = result;
                last_state = state;
            }
#endif
            if (result >= 0 && state == SCE_NETCTL_STATE_CONNECTED && run)
            {
                net_connected = 1;
                do_net_connected();
                ftp_watch_step();
            }
            else if (net_connected)
            {
                net_end();
            }
        }
        if (run)
            sceKernelDelayThread(NETWORK_POLL_US);
    }

    return 0;
}
