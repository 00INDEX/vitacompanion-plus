#include "untar.h"

#include <psp2/io/fcntl.h>
#include <psp2/io/stat.h>
#include <psp2/io/devctl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define BLOCK 512
#define COPY_BUFFER (256 * 1024)
#define PATH_MAX_LEN 512
#define RESPONSE_MAX 2048

static uint8_t s_header[BLOCK];

static unsigned long long octal(const char *field, size_t length)
{
    unsigned long long value = 0;
    size_t i;

    for (i = 0; i < length && field[i]; ++i)
    {
        if (field[i] == ' ')
            continue;
        if (field[i] < '0' || field[i] > '7')
            break;
        value = value * 8 + (unsigned long long)(field[i] - '0');
    }
    return value;
}

/* Creates every folder of path up to its last slash (or the whole path when it ends in one). */
static void make_parents(const char *path)
{
    char buffer[PATH_MAX_LEN];
    size_t i;

    strncpy(buffer, path, sizeof(buffer) - 1);
    buffer[sizeof(buffer) - 1] = 0;
    for (i = 1; buffer[i]; ++i)
    {
        if (buffer[i] != '/')
            continue;
        buffer[i] = 0;
        if (buffer[i - 1] != ':')
            sceIoMkdir(buffer, 0777);
        buffer[i] = '/';
    }
}

/* A member name: ustar prefix and name, without a leading "./". */
static void member_name(char *out, size_t size)
{
    char name[101], prefix[156];
    const char *n;

    memcpy(name, s_header, 100);
    name[100] = 0;
    memcpy(prefix, s_header + 345, 155);
    prefix[155] = 0;
    if (prefix[0])
        snprintf(out, size, "%s/%s", prefix, name);
    else
        snprintf(out, size, "%s", name);
    n = out;
    while (n[0] == '.' && n[1] == '/')
        n += 2;
    if (n != out)
        memmove(out, n, strlen(n) + 1);
}

static int read_full(SceUID fd, void *buffer, unsigned int size)
{
    unsigned int done = 0;

    while (done < size)
    {
        int n = sceIoRead(fd, (uint8_t *)buffer + done, size - done);
        if (n <= 0)
            return -1;
        done += (unsigned int)n;
    }
    return 0;
}

/* untar <archive> <destination folder>: regular files and folders of a ustar archive, written under the folder. */
void cmd_untar(char **arg_list, size_t arg_count, char *res_msg)
{
    const char *archive = arg_list[1];
    const char *destination = arg_list[2];
    char name[PATH_MAX_LEN], path[PATH_MAX_LEN * 2];
    unsigned int files = 0, folders = 0, failures = 0;
    unsigned long long bytes = 0;
    uint8_t *buffer;
    SceUID in;

    (void)arg_count;
    in = sceIoOpen(archive, SCE_O_RDONLY, 0);
    if (in < 0)
    {
        snprintf(res_msg, RESPONSE_MAX, "Error: cannot open %s (0x%08X)\n", archive, (unsigned int)in);
        return;
    }
    buffer = malloc(COPY_BUFFER);
    if (!buffer)
    {
        sceIoClose(in);
        strcpy(res_msg, "Error: out of memory\n");
        return;
    }
    snprintf(path, sizeof(path), "%s/", destination);
    make_parents(path);

    while (read_full(in, s_header, BLOCK) == 0)
    {
        unsigned long long size, left;
        char type;
        SceUID out;

        if (s_header[0] == 0)
            break;      /* the two zero blocks at the end */
        size = octal((const char *)s_header + 124, 12);
        type = (char)s_header[156];
        member_name(name, sizeof(name));
        snprintf(path, sizeof(path), "%s/%s", destination, name);

        if (type == '5')
        {
            strncat(path, "/", sizeof(path) - strlen(path) - 1);
            make_parents(path);
            ++folders;
        }
        out = -1;
        if (type == '0' || type == 0)
        {
            make_parents(path);
            out = sceIoOpen(path, SCE_O_WRONLY | SCE_O_CREAT | SCE_O_TRUNC, 0666);
            if (out < 0)
                ++failures;
            else
                ++files;
        }
        /* Data of the member, in whole blocks; skipped for other types (links, pax headers). */
        left = (size + BLOCK - 1) / BLOCK * BLOCK;
        while (left)
        {
            unsigned int chunk = left > COPY_BUFFER ? COPY_BUFFER : (unsigned int)left;
            unsigned long long payload;

            if (read_full(in, buffer, chunk) < 0)
            {
                left = 0;
                ++failures;
                break;
            }
            payload = size < chunk ? size : chunk;
            if (out >= 0 && payload)
                sceIoWrite(out, buffer, (unsigned int)payload);
            size -= payload;
            bytes += payload;
            left -= chunk;
        }
        if (out >= 0)
            sceIoClose(out);
    }
    free(buffer);
    sceIoClose(in);
    snprintf(res_msg, RESPONSE_MAX, "Extracted %u files and %u folders (%llu bytes) to %s, %u failures\n", files,
             folders, bytes, destination, failures);
}

/* df [device]: free and total bytes of a device (ux0: by default). */
void cmd_df(char **arg_list, size_t arg_count, char *res_msg)
{
    struct
    {
        unsigned long long max_size;
        unsigned long long free_size;
        unsigned int cluster_size;
        void *unk;
    } info;
    const char *device = arg_count > 1 ? arg_list[1] : "ux0:";
    int result;

    memset(&info, 0, sizeof(info));
    result = sceIoDevctl(device, 0x3001, NULL, 0, &info, sizeof(info));
    if (result < 0)
    {
        snprintf(res_msg, RESPONSE_MAX, "Error: devctl on %s failed (0x%08X)\n", device, (unsigned int)result);
        return;
    }
    snprintf(res_msg, RESPONSE_MAX, "%s %llu MB free of %llu MB\n", device, info.free_size >> 20,
             info.max_size >> 20);
}
