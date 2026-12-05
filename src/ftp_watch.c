#include "ftp_watch.h"

#include <ftpvita.h>
#include <stdio.h>
#include <string.h>
#include <vitasdk.h>

#define PROBE_TIMEOUT_US (10 * 1000 * 1000)
#define NET_ERROR_EAGAIN ((int)0x80410123)
#define NET_ERROR_ETIMEDOUT ((int)0x8041013C)
#define WATCH_LOG_PATH "ux0:data/vitacompanion_ftp.log"
#define WATCH_LOG_MAX (64 * 1024)

int ftp_watch_probe(const char *ip, unsigned short port)
{
    SceNetSockaddrIn addr;
    char reply[3];
    int timeout_us = PROBE_TIMEOUT_US;
    int received = 0;
    int result;
    int fd;

    fd = sceNetSocket("vitacompanion_ftp_probe", SCE_NET_AF_INET,
        SCE_NET_SOCK_STREAM, 0);
    if (fd < 0)
        return fd;

    sceNetSetsockopt(fd, SCE_NET_SOL_SOCKET, SCE_NET_SO_SNDTIMEO,
        &timeout_us, sizeof(timeout_us));
    sceNetSetsockopt(fd, SCE_NET_SOL_SOCKET, SCE_NET_SO_RCVTIMEO,
        &timeout_us, sizeof(timeout_us));

    memset(&addr, 0, sizeof(addr));
    addr.sin_family = SCE_NET_AF_INET;
    addr.sin_port = sceNetHtons(port);
    if (sceNetInetPton(SCE_NET_AF_INET, ip, &addr.sin_addr) != 1)
    {
        sceNetSocketClose(fd);
        return -1;
    }

    result = sceNetConnect(fd, (SceNetSockaddr *)&addr, sizeof(addr));
    while (result >= 0 && received < (int)sizeof(reply))
    {
        int n = sceNetRecv(fd, reply + received,
            sizeof(reply) - (unsigned int)received, 0);
        if (n <= 0)
            result = n < 0 ? n : -1;
        else
            received += n;
    }

    if (result >= 0)
    {
        /* Any reply code proves the accept loop is alive, including
         * "421 Too many FTP clients". */
        if (reply[0] >= '1' && reply[0] <= '5' &&
            reply[1] >= '0' && reply[1] <= '9' &&
            reply[2] >= '0' && reply[2] <= '9')
        {
            result = (reply[0] - '0') * 100 + (reply[1] - '0') * 10 +
                (reply[2] - '0');
            sceNetSend(fd, "QUIT\r\n", 6, 0);
        }
        else
        {
            result = -1;
        }
    }

    sceNetSocketClose(fd);
    return result;
}

int ftp_watch_probe_timed_out(int probe_result)
{
    return probe_result == NET_ERROR_EAGAIN ||
        probe_result == NET_ERROR_ETIMEDOUT;
}

void ftp_watch_log(const char *reason, int probe_result)
{
    static char report[1536];
    char line[160];
    SceDateTime now;
    SceIoStat stat;
    SceUID fd;
    int flags = SCE_O_WRONLY | SCE_O_CREAT | SCE_O_APPEND;

    /* Keep the log small: start over once it grows past the limit. */
    if (sceIoGetstat(WATCH_LOG_PATH, &stat) >= 0 && stat.st_size > WATCH_LOG_MAX)
        flags = SCE_O_WRONLY | SCE_O_CREAT | SCE_O_TRUNC;

    fd = sceIoOpen(WATCH_LOG_PATH, flags, 0666);
    if (fd < 0)
        return;

    memset(&now, 0, sizeof(now));
    sceRtcGetCurrentClockLocalTime(&now);
    snprintf(line, sizeof(line),
        "%04d-%02d-%02d %02d:%02d:%02d FTP restart: %s (probe 0x%08X)\n",
        now.year, now.month, now.day, now.hour, now.minute, now.second,
        reason, (unsigned int)probe_result);
    sceIoWrite(fd, line, strlen(line));

    if (ftpvita_status_report(report, sizeof(report)) > 0)
        sceIoWrite(fd, report, strlen(report));

    sceIoClose(fd);
}
