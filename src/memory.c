/*
 * Remote process-memory commands: list processes and modules, map, read,
 * write, dump and snapshot memory, pause/resume a process, keep values
 * frozen, and capture the framebuffer. All access to another process goes
 * through the VitaCompanion kernel module.
 */
#include "memory.h"

#include <vitacompanion_kernel.h>

#include <stdarg.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <vitasdk.h>

#define RESPONSE_MAX 2048
#define USER_SPACE_START 0x40000000u
#define USER_SPACE_END 0xF0000000u
#define SNAPSHOT_DEFAULT_START 0x80000000u
#define SNAPSHOT_DEFAULT_END 0xC0000000u
#define PAGE_SIZE VITACOMPANION_MEM_PAGE_SIZE
#define PROBE_PAGES 0x1000
#define REGION_MAX 1024
#define APP_LIST_MAX 16
#define PEEK_MAX 512
#define POKE_MAX 256
#define FIND_PATTERN_MAX 64
#define FIND_RESULT_MAX 128
#define FREEZE_MAX 32
#define FREEZE_DATA_MAX 16
#define FREEZE_INTERVAL_US (50 * 1000)
#define FREEZE_FAILURE_LIMIT 40
#define APP_SELECTOR_GAME (-3)

/* Present in SceAppMgr, missing from the SDK header. */
int32_t sceAppMgrGetAppIdByAppId(int32_t app_id);

typedef struct {
    uint32_t address;
    uint32_t size;
    uint32_t type;
} region;

typedef struct {
    bool used;
    SceUID pid;
    uint32_t address;
    uint32_t length;
    uint32_t failures;
    uint8_t data[FREEZE_DATA_MAX];
} freeze_entry;

/* Output goes either to the command response or, when a path is given, to
 * a file on the console (fetched afterwards over FTP). */
typedef struct {
    char *response;
    size_t used;
    SceUID fd;
    bool truncated;
    bool failed;
} sink;

static uint8_t io_buffer[VITACOMPANION_MEM_IO_MAX];
static uint32_t probe_buffer[PROBE_PAGES];
static region regions[REGION_MAX];
static int32_t module_ids[VITACOMPANION_MODULE_LIST_MAX];

static freeze_entry freeze_entries[FREEZE_MAX];
static SceUID freeze_mutex = -1;
static SceUID freeze_thread_id = -1;
static volatile int freeze_running;

static SceUID paused_pid = -1;

/*
 * vita-elf-create appends its module info to the code segment and fails when
 * fewer than about 2 KiB are left before the data segment, which starts at
 * the next 64 KiB boundary. The code currently ends just short of one, so
 * this padding pushes it past the boundary. Remove it if the build still
 * succeeds without it.
 */
static const char segment_padding[0x800] __attribute__((used)) = {1};

/* ---------------------------------------------------------------- helpers */

static bool kernel_ready(void)
{
    return vitaCompanionKernelGetApiVersion() ==
        VITACOMPANION_KERNEL_ABI_VERSION;
}

static void sink_open(sink *out, char *response, const char *path)
{
    out->response = response;
    out->used = 0;
    out->fd = -1;
    out->truncated = false;
    out->failed = false;
    response[0] = '\0';
    if (path)
    {
        out->fd = sceIoOpen(path,
            SCE_O_WRONLY | SCE_O_CREAT | SCE_O_TRUNC, 0666);
        if (out->fd < 0)
            out->failed = true;
    }
}

static void sink_printf(sink *out, const char *format, ...)
{
    char line[384];
    va_list args;
    int length;

    va_start(args, format);
    length = vsnprintf(line, sizeof(line), format, args);
    va_end(args);
    if (length <= 0)
        return;
    if ((size_t)length >= sizeof(line))
        length = sizeof(line) - 1;

    if (out->fd >= 0)
    {
        if (sceIoWrite(out->fd, line, length) != length)
            out->failed = true;
        return;
    }
    /* Leave room for the truncation notice. */
    if (out->used + (size_t)length >= RESPONSE_MAX - 96)
    {
        out->truncated = true;
        return;
    }
    memcpy(out->response + out->used, line, length);
    out->used += length;
    out->response[out->used] = '\0';
}

static void sink_close(sink *out, const char *path, unsigned int count,
    const char *noun)
{
    if (out->fd >= 0)
    {
        sceIoClose(out->fd);
        if (out->failed)
            snprintf(out->response, RESPONSE_MAX,
                "Error: cannot write %s\n", path);
        else
            snprintf(out->response, RESPONSE_MAX,
                "Wrote %u %s to %s\n", count, noun, path);
    }
    else if (out->failed)
    {
        snprintf(out->response, RESPONSE_MAX,
            "Error: cannot open %s\n", path ? path : "output");
    }
    else if (out->truncated)
    {
        snprintf(out->response + out->used, RESPONSE_MAX - out->used,
            "... truncated (%u %s); pass a file path for all of them\n",
            count, noun);
    }
}

static bool parse_u32(const char *text, uint32_t *value)
{
    uint32_t result = 0;
    unsigned int base = 10;
    size_t i = 0;

    if (!text || !text[0])
        return false;
    if (text[0] == '0' && (text[1] == 'x' || text[1] == 'X'))
    {
        base = 16;
        i = 2;
        if (!text[i])
            return false;
    }
    for (; text[i]; ++i)
    {
        unsigned int digit;
        char c = text[i];

        if (c >= '0' && c <= '9')
            digit = c - '0';
        else if (base == 16 && c >= 'a' && c <= 'f')
            digit = c - 'a' + 10;
        else if (base == 16 && c >= 'A' && c <= 'F')
            digit = c - 'A' + 10;
        else
            return false;
        if (result > (0xFFFFFFFFu - digit) / base)
            return false;
        result = result * base + digit;
    }
    *value = result;
    return true;
}

/* Hex string ("0a1B...") to bytes. Returns the byte count or -1. */
static int parse_hex_bytes(const char *text, uint8_t *out, size_t capacity)
{
    size_t length = strlen(text);
    size_t i;

    if (length == 0 || (length & 1) != 0 || length / 2 > capacity)
        return -1;
    for (i = 0; i < length; ++i)
    {
        char c = text[i];
        unsigned int digit;

        if (c >= '0' && c <= '9')
            digit = c - '0';
        else if (c >= 'a' && c <= 'f')
            digit = c - 'a' + 10;
        else if (c >= 'A' && c <= 'F')
            digit = c - 'A' + 10;
        else
            return -1;
        if (i & 1)
            out[i / 2] |= digit;
        else
            out[i / 2] = digit << 4;
    }
    return (int)(length / 2);
}

static SceUID game_pid(void)
{
    int32_t app = sceAppMgrGetAppIdByAppId(APP_SELECTOR_GAME);

    return app > 0 ? sceAppMgrGetProcessIdByAppIdForShell(app) : -1;
}

/* Target is "game" (the running game), "shell", or a Title ID. */
static bool resolve_target(const char *target, SceUID *pid, char *res_msg)
{
    SceUID apps[APP_LIST_MAX];
    int count;
    int i;

    if (!kernel_ready())
    {
        strcpy(res_msg, "Error: kernel module is missing or outdated.\n");
        return false;
    }
    if (!strcmp(target, "shell"))
    {
        *pid = sceKernelGetProcessId();
        return true;
    }
    if (!strcmp(target, "game"))
    {
        *pid = game_pid();
        if (*pid > 0)
            return true;
        strcpy(res_msg, "Error: no game is running.\n");
        return false;
    }

    count = sceAppMgrGetRunningAppIdListForShell(apps, APP_LIST_MAX);
    for (i = 0; i < count; ++i)
    {
        char name[32] = {0};
        SceUID candidate = sceAppMgrGetProcessIdByAppIdForShell(apps[i]);

        if (candidate > 0 && sceAppMgrGetNameById(candidate, name) >= 0 &&
            !strcmp(name, target))
        {
            *pid = candidate;
            return true;
        }
    }
    strcpy(res_msg,
        "Error: target not running. Use 'game', 'shell' or a Title ID.\n");
    return false;
}

/*
 * Collect contiguous pages of the same memory block type into regions.
 * With readable_only, pages the kernel would refuse to read are skipped.
 */
static int collect_regions(SceUID pid, uint32_t start, uint32_t end,
    bool readable_only, bool *overflow)
{
    int count = 0;
    uint32_t address = start & ~(PAGE_SIZE - 1);
    bool open = false;

    *overflow = false;
    while (address < end)
    {
        uint32_t pages = (end - address + PAGE_SIZE - 1) / PAGE_SIZE;
        uint32_t i;

        if (pages > PROBE_PAGES)
            pages = PROBE_PAGES;
        if (vitaCompanionKernelMemProbe(pid, address, pages,
                probe_buffer) < 0)
            return -1;
        for (i = 0; i < pages; ++i)
        {
            uint32_t page = address + i * PAGE_SIZE;

            if (probe_buffer[i] == 0 || (readable_only &&
                !(vitacompanion_mem_access(probe_buffer[i]) &
                    VITACOMPANION_MEM_READ)))
            {
                open = false;
                continue;
            }
            if (open && regions[count - 1].type == probe_buffer[i] &&
                regions[count - 1].address +
                    regions[count - 1].size == page)
            {
                regions[count - 1].size += PAGE_SIZE;
                continue;
            }
            if (count == REGION_MAX)
            {
                *overflow = true;
                return count;
            }
            regions[count].address = page;
            regions[count].size = PAGE_SIZE;
            regions[count].type = probe_buffer[i];
            ++count;
            open = true;
        }
        address += pages * PAGE_SIZE;
        if (address == 0)
            break;
    }
    return count;
}

/* Read a range into io_buffer; unreadable pages come back zero-filled. */
static uint32_t read_tolerant(SceUID pid, uint32_t address, uint32_t length)
{
    uint32_t bad_pages = 0;
    uint32_t offset;

    if (vitaCompanionKernelMemRead(pid, address, io_buffer, length) ==
            (int)length)
        return 0;
    for (offset = 0; offset < length; offset += PAGE_SIZE)
    {
        uint32_t chunk = length - offset;

        if (chunk > PAGE_SIZE)
            chunk = PAGE_SIZE;
        if (vitaCompanionKernelMemRead(pid, address + offset,
                io_buffer + offset, chunk) != (int)chunk)
        {
            memset(io_buffer + offset, 0, chunk);
            ++bad_pages;
        }
    }
    return bad_pages;
}

static bool write_range(SceUID fd, SceUID pid, uint32_t address,
    uint32_t length, uint32_t *bad_pages)
{
    uint32_t done = 0;

    while (done < length)
    {
        uint32_t chunk = length - done;

        if (chunk > sizeof(io_buffer))
            chunk = sizeof(io_buffer);
        *bad_pages += read_tolerant(pid, address + done, chunk);
        if (sceIoWrite(fd, io_buffer, chunk) != (int)chunk)
            return false;
        done += chunk;
    }
    return true;
}

/* ---------------------------------------------------------------- commands */

void cmd_ps(char **arg_list, size_t arg_count, char *res_msg)
{
    SceUID apps[APP_LIST_MAX];
    SceUID game = game_pid();
    sink out;
    int count;
    int i;

    (void)arg_list;
    (void)arg_count;
    sink_open(&out, res_msg, NULL);
    count = sceAppMgrGetRunningAppIdListForShell(apps, APP_LIST_MAX);
    if (count < 0)
        count = 0;
    for (i = 0; i < count; ++i)
    {
        char name[32] = {0};
        SceUID pid = sceAppMgrGetProcessIdByAppIdForShell(apps[i]);

        if (pid <= 0 || sceAppMgrGetNameById(pid, name) < 0)
            continue;
        sink_printf(&out, "%s pid=0x%08x%s%s\n", name, (unsigned int)pid,
            pid == game ? " game" : "",
            pid == paused_pid ? " paused" : "");
    }
    if (out.used == 0)
        strcpy(res_msg, "No application is running.\n");
}

void cmd_modules(char **arg_list, size_t arg_count, char *res_msg)
{
    const char *path = arg_count > 2 ? arg_list[2] : NULL;
    vitacompanion_module_info info;
    SceUID pid;
    sink out;
    int count;
    int i;
    int s;

    if (!resolve_target(arg_list[1], &pid, res_msg))
        return;
    count = vitaCompanionKernelModuleList(pid, module_ids,
        VITACOMPANION_MODULE_LIST_MAX);
    if (count < 0)
    {
        snprintf(res_msg, RESPONSE_MAX,
            "Error: cannot list modules (0x%08x).\n", (unsigned int)count);
        return;
    }

    sink_open(&out, res_msg, path);
    /* The kernel returns the newest module first; print in load order. */
    for (i = count - 1; i >= 0; --i)
    {
        if (vitaCompanionKernelModuleInfo(pid, module_ids[i], &info) < 0)
            continue;
        sink_printf(&out, "%s %s\n", info.name, info.path);
        for (s = 0; s < VITACOMPANION_MODULE_SEGMENTS; ++s)
        {
            if (info.segments[s].memsz == 0)
                continue;
            sink_printf(&out, "  seg%d 0x%08x 0x%08x perms=%x\n", s,
                (unsigned int)info.segments[s].vaddr,
                (unsigned int)info.segments[s].memsz,
                (unsigned int)info.segments[s].perms);
        }
    }
    sink_close(&out, path, (unsigned int)count, "modules");
}

void cmd_maps(char **arg_list, size_t arg_count, char *res_msg)
{
    const char *path = arg_count > 2 ? arg_list[2] : NULL;
    bool overflow;
    SceUID pid;
    sink out;
    int count;
    int i;

    if (!resolve_target(arg_list[1], &pid, res_msg))
        return;
    count = collect_regions(pid, USER_SPACE_START, USER_SPACE_END, false,
        &overflow);
    if (count < 0)
    {
        strcpy(res_msg, "Error: cannot probe the process memory.\n");
        return;
    }

    sink_open(&out, res_msg, path);
    /* Columns: address, size, memory block type, allowed access. */
    for (i = 0; i < count; ++i)
    {
        unsigned int access = vitacompanion_mem_access(regions[i].type);

        sink_printf(&out, "0x%08x 0x%08x 0x%08x %c%c%c\n",
            (unsigned int)regions[i].address,
            (unsigned int)regions[i].size,
            (unsigned int)regions[i].type,
            access & VITACOMPANION_MEM_READ ? 'r' : '-',
            access & VITACOMPANION_MEM_WRITE ? 'w' : '-',
            access & VITACOMPANION_MEM_PATCH ? 'p' : '-');
    }
    if (overflow)
        sink_printf(&out, "# region table full, list is incomplete\n");
    sink_close(&out, path, (unsigned int)count, "regions");
}

void cmd_peek(char **arg_list, size_t arg_count, char *res_msg)
{
    static const char digits[] = "0123456789abcdef";
    uint32_t address;
    uint32_t length;
    uint32_t i;
    SceUID pid;
    int result;

    (void)arg_count;
    if (!parse_u32(arg_list[2], &address) ||
        !parse_u32(arg_list[3], &length) ||
        length == 0 || length > PEEK_MAX)
    {
        snprintf(res_msg, RESPONSE_MAX,
            "Error: usage: peek <target> <address> <length 1-%d>\n",
            PEEK_MAX);
        return;
    }
    if (!resolve_target(arg_list[1], &pid, res_msg))
        return;

    result = vitaCompanionKernelMemRead(pid, address, io_buffer, length);
    if (result != (int)length)
    {
        snprintf(res_msg, RESPONSE_MAX,
            "Error: cannot read 0x%08x (0x%08x).\n",
            (unsigned int)address, (unsigned int)result);
        return;
    }
    for (i = 0; i < length; ++i)
    {
        res_msg[i * 2] = digits[io_buffer[i] >> 4];
        res_msg[i * 2 + 1] = digits[io_buffer[i] & 15];
    }
    res_msg[length * 2] = '\n';
    res_msg[length * 2 + 1] = '\0';
}

void cmd_poke(char **arg_list, size_t arg_count, char *res_msg)
{
    uint8_t data[POKE_MAX];
    uint32_t address;
    SceUID pid;
    int length;
    int result;

    (void)arg_count;
    length = parse_hex_bytes(arg_list[3], data, sizeof(data));
    if (!parse_u32(arg_list[2], &address) || length <= 0)
    {
        snprintf(res_msg, RESPONSE_MAX,
            "Error: usage: poke <target> <address> <hex bytes, max %d>\n",
            POKE_MAX);
        return;
    }
    if (!resolve_target(arg_list[1], &pid, res_msg))
        return;

    result = vitaCompanionKernelMemWrite(pid, address, data, length);
    if (result != length)
        snprintf(res_msg, RESPONSE_MAX,
            "Error: cannot write 0x%08x (0x%08x).\n",
            (unsigned int)address, (unsigned int)result);
    else
        snprintf(res_msg, RESPONSE_MAX, "Wrote %d bytes at 0x%08x.\n",
            length, (unsigned int)address);
}

void cmd_dump(char **arg_list, size_t arg_count, char *res_msg)
{
    uint32_t bad_pages = 0;
    uint32_t address;
    uint32_t length;
    SceUID pid;
    SceUID fd;
    bool ok;

    (void)arg_count;
    if (!parse_u32(arg_list[2], &address) ||
        !parse_u32(arg_list[3], &length) || length == 0 ||
        address < USER_SPACE_START ||
        (uint64_t)address + length > 0x100000000ull)
    {
        strcpy(res_msg,
            "Error: usage: dump <target> <address> <length> <path>\n");
        return;
    }
    if (!resolve_target(arg_list[1], &pid, res_msg))
        return;
    fd = sceIoOpen(arg_list[4],
        SCE_O_WRONLY | SCE_O_CREAT | SCE_O_TRUNC, 0666);
    if (fd < 0)
    {
        snprintf(res_msg, RESPONSE_MAX, "Error: cannot open %s\n",
            arg_list[4]);
        return;
    }
    ok = write_range(fd, pid, address, length, &bad_pages);
    sceIoClose(fd);
    if (!ok)
        snprintf(res_msg, RESPONSE_MAX, "Error: cannot write %s\n",
            arg_list[4]);
    else
        snprintf(res_msg, RESPONSE_MAX,
            "Dumped 0x%08x bytes from 0x%08x to %s (%u unreadable pages)\n",
            (unsigned int)length, (unsigned int)address, arg_list[4],
            (unsigned int)bad_pages);
}

/*
 * snapshot <target> <path> [start end] [nopause]
 *
 * File layout (little endian): "VCSNAP1\0", u32 region count, then one
 * {u32 address, u32 size} pair per region, then the region contents in the
 * same order. The process is suspended while its memory is copied so the
 * snapshot is consistent.
 */
void cmd_snapshot(char **arg_list, size_t arg_count, char *res_msg)
{
    static const char magic[8] = "VCSNAP1";
    uint32_t start = SNAPSHOT_DEFAULT_START;
    uint32_t end = SNAPSHOT_DEFAULT_END;
    uint32_t bad_pages = 0;
    uint32_t total = 0;
    uint32_t header_count;
    bool suspend = true;
    bool suspended = false;
    bool overflow;
    bool ok = true;
    size_t next = 3;
    SceUID pid;
    SceUID fd;
    int count;
    int i;

    if (arg_count > next + 1 && parse_u32(arg_list[next], &start))
    {
        if (!parse_u32(arg_list[next + 1], &end))
        {
            strcpy(res_msg, "Error: invalid end address.\n");
            return;
        }
        next += 2;
    }
    if (arg_count > next)
    {
        if (strcmp(arg_list[next], "nopause"))
        {
            strcpy(res_msg, "Error: usage: snapshot <target> <path> "
                "[start end] [nopause]\n");
            return;
        }
        suspend = false;
    }
    if (start < USER_SPACE_START || end <= start)
    {
        strcpy(res_msg, "Error: invalid address range.\n");
        return;
    }
    if (!resolve_target(arg_list[1], &pid, res_msg))
        return;

    if (suspend && pid != paused_pid && pid != sceKernelGetProcessId())
        suspended = vitaCompanionKernelProcessSuspend(pid) >= 0;

    count = collect_regions(pid, start, end, true, &overflow);
    fd = count > 0 ? sceIoOpen(arg_list[2],
        SCE_O_WRONLY | SCE_O_CREAT | SCE_O_TRUNC, 0666) : -1;
    if (count <= 0 || fd < 0)
    {
        if (suspended)
            vitaCompanionKernelProcessResume(pid);
        if (count <= 0)
            strcpy(res_msg, "Error: no memory found in that range.\n");
        else
            snprintf(res_msg, RESPONSE_MAX, "Error: cannot open %s\n",
                arg_list[2]);
        return;
    }

    header_count = (uint32_t)count;
    ok = sceIoWrite(fd, magic, sizeof(magic)) == (int)sizeof(magic) &&
        sceIoWrite(fd, &header_count, sizeof(header_count)) ==
            (int)sizeof(header_count);
    for (i = 0; ok && i < count; ++i)
        ok = sceIoWrite(fd, &regions[i], 8) == 8;
    for (i = 0; ok && i < count; ++i)
    {
        ok = write_range(fd, pid, regions[i].address, regions[i].size,
            &bad_pages);
        total += regions[i].size;
    }
    sceIoClose(fd);
    if (suspended)
        vitaCompanionKernelProcessResume(pid);

    if (!ok)
        snprintf(res_msg, RESPONSE_MAX, "Error: cannot write %s\n",
            arg_list[2]);
    else
        snprintf(res_msg, RESPONSE_MAX,
            "Snapshot: %d regions, 0x%08x bytes, %u unreadable pages, "
            "%s -> %s%s\n",
            count, (unsigned int)total, (unsigned int)bad_pages,
            suspended ? "paused" : "not paused", arg_list[2],
            overflow ? " (region table full, incomplete)" : "");
}

/*
 * find <target> <hex pattern> [start end] [align]
 *
 * Searches the readable memory of a process for a byte pattern on the
 * console and prints the matching addresses, so a full scan does not need a
 * snapshot transfer. Matches are reported only at addresses that are a
 * multiple of align (default 1).
 */
void cmd_find(char **arg_list, size_t arg_count, char *res_msg)
{
    uint8_t pattern[FIND_PATTERN_MAX];
    uint32_t start = SNAPSHOT_DEFAULT_START;
    uint32_t end = SNAPSHOT_DEFAULT_END;
    uint32_t align = 1;
    uint32_t matches = 0;
    bool overflow;
    size_t next = 3;
    SceUID pid;
    sink out;
    int length;
    int count;
    int r;

    length = parse_hex_bytes(arg_list[2], pattern, sizeof(pattern));
    if (arg_count > next + 1)
    {
        if (!parse_u32(arg_list[next], &start) ||
            !parse_u32(arg_list[next + 1], &end))
            length = -1;
        next += 2;
    }
    if (arg_count > next && (!parse_u32(arg_list[next], &align) ||
            align == 0 || align > PAGE_SIZE || (align & (align - 1)) != 0))
        length = -1;
    if (length <= 0 || start < USER_SPACE_START || end <= start)
    {
        snprintf(res_msg, RESPONSE_MAX, "Error: usage: find <target> "
            "<hex, max %d bytes> [start end] [align]\n", FIND_PATTERN_MAX);
        return;
    }
    if (!resolve_target(arg_list[1], &pid, res_msg))
        return;

    count = collect_regions(pid, start, end, true, &overflow);
    sink_open(&out, res_msg, NULL);
    for (r = 0; r < count && matches < FIND_RESULT_MAX; ++r)
    {
        uint32_t region_start = regions[r].address;
        uint32_t region_end = region_start + regions[r].size;
        uint32_t position;

        if (region_start < start)
            region_start = start;
        if (region_end > end || region_end < region_start)
            region_end = end;
        position = region_start;
        while (position + (uint32_t)length <= region_end &&
            matches < FIND_RESULT_MAX)
        {
            uint32_t chunk = region_end - position;
            uint32_t advance;
            uint32_t i;

            if (chunk > sizeof(io_buffer))
                chunk = sizeof(io_buffer);
            read_tolerant(pid, position, chunk);
            /* Overlap the next chunk so a match across the boundary is
             * found once, by the chunk where it starts. */
            advance = chunk - (uint32_t)length + 1;
            i = (align - (position & (align - 1))) & (align - 1);
            for (; i < advance && matches < FIND_RESULT_MAX; i += align)
            {
                if (io_buffer[i] == pattern[0] &&
                    memcmp(io_buffer + i, pattern, (size_t)length) == 0)
                {
                    sink_printf(&out, "0x%08x\n",
                        (unsigned int)(position + i));
                    ++matches;
                }
            }
            position += advance;
        }
    }
    sink_printf(&out, "%u matches%s\n", (unsigned int)matches,
        matches >= FIND_RESULT_MAX ? " (limit reached)" :
        overflow ? " (region table full, incomplete)" : "");
}

void cmd_pause(char **arg_list, size_t arg_count, char *res_msg)
{
    SceUID pid;
    int result;

    (void)arg_count;
    if (!resolve_target(arg_list[1], &pid, res_msg))
        return;
    if (pid == paused_pid)
    {
        strcpy(res_msg, "Already paused.\n");
        return;
    }
    if (paused_pid > 0)
    {
        strcpy(res_msg, "Error: another process is paused; resume it "
            "first.\n");
        return;
    }
    result = vitaCompanionKernelProcessSuspend(pid);
    if (result < 0)
    {
        snprintf(res_msg, RESPONSE_MAX, "Error: cannot pause (0x%08x).\n",
            (unsigned int)result);
        return;
    }
    paused_pid = pid;
    strcpy(res_msg, "Paused.\n");
}

void cmd_resume(char **arg_list, size_t arg_count, char *res_msg)
{
    int result;

    (void)arg_list;
    (void)arg_count;
    if (paused_pid <= 0)
    {
        strcpy(res_msg, "Nothing is paused.\n");
        return;
    }
    result = vitaCompanionKernelProcessResume(paused_pid);
    paused_pid = -1;
    if (result < 0)
        snprintf(res_msg, RESPONSE_MAX, "Error: cannot resume (0x%08x).\n",
            (unsigned int)result);
    else
        strcpy(res_msg, "Resumed.\n");
}

/* ------------------------------------------------------------------ freeze */

static int freeze_thread(SceSize args, void *argp)
{
    (void)args;
    (void)argp;

    while (freeze_running)
    {
        int i;

        sceKernelLockMutex(freeze_mutex, 1, NULL);
        for (i = 0; i < FREEZE_MAX; ++i)
        {
            freeze_entry *entry = &freeze_entries[i];

            if (!entry->used)
                continue;
            if (vitaCompanionKernelMemWrite(entry->pid, entry->address,
                    entry->data, entry->length) == (int)entry->length)
                entry->failures = 0;
            /* The process is gone or the memory was freed: drop it. */
            else if (++entry->failures >= FREEZE_FAILURE_LIMIT)
                entry->used = false;
        }
        sceKernelUnlockMutex(freeze_mutex, 1);
        sceKernelDelayThread(FREEZE_INTERVAL_US);
    }
    return sceKernelExitDeleteThread(0);
}

static bool freeze_start(void)
{
    if (freeze_mutex < 0)
        freeze_mutex = sceKernelCreateMutex("vitacompanion_freeze", 0, 0,
            NULL);
    if (freeze_mutex < 0)
        return false;
    if (freeze_thread_id >= 0)
        return true;

    freeze_running = 1;
    freeze_thread_id = sceKernelCreateThread("vitacompanion_freeze",
        freeze_thread, 0x10000100, 0x4000, 0, 0, NULL);
    if (freeze_thread_id < 0 ||
        sceKernelStartThread(freeze_thread_id, 0, NULL) < 0)
    {
        freeze_running = 0;
        if (freeze_thread_id >= 0)
            sceKernelDeleteThread(freeze_thread_id);
        freeze_thread_id = -1;
        return false;
    }
    return true;
}

void cmd_freeze(char **arg_list, size_t arg_count, char *res_msg)
{
    const char *action = arg_list[1];
    sink out;
    int i;

    if (!strcmp(action, "list") && arg_count == 2)
    {
        unsigned int shown = 0;

        sink_open(&out, res_msg, NULL);
        if (freeze_mutex >= 0)
            sceKernelLockMutex(freeze_mutex, 1, NULL);
        for (i = 0; i < FREEZE_MAX; ++i)
        {
            char hex[FREEZE_DATA_MAX * 2 + 1];
            uint32_t b;

            if (!freeze_entries[i].used)
                continue;
            for (b = 0; b < freeze_entries[i].length; ++b)
                snprintf(hex + b * 2, 3, "%02x", freeze_entries[i].data[b]);
            sink_printf(&out, "%d pid=0x%08x 0x%08x %s\n", i,
                (unsigned int)freeze_entries[i].pid,
                (unsigned int)freeze_entries[i].address, hex);
            ++shown;
        }
        if (freeze_mutex >= 0)
            sceKernelUnlockMutex(freeze_mutex, 1);
        if (shown == 0)
            strcpy(res_msg, "No frozen values.\n");
        return;
    }

    if (!strcmp(action, "clear") && arg_count == 2)
    {
        if (freeze_mutex >= 0)
            sceKernelLockMutex(freeze_mutex, 1, NULL);
        memset(freeze_entries, 0, sizeof(freeze_entries));
        if (freeze_mutex >= 0)
            sceKernelUnlockMutex(freeze_mutex, 1);
        strcpy(res_msg, "Cleared.\n");
        return;
    }

    if (!strcmp(action, "del") && arg_count == 3)
    {
        uint32_t index;

        if (!parse_u32(arg_list[2], &index) || index >= FREEZE_MAX ||
            !freeze_entries[index].used)
        {
            strcpy(res_msg, "Error: no such entry.\n");
            return;
        }
        sceKernelLockMutex(freeze_mutex, 1, NULL);
        freeze_entries[index].used = false;
        sceKernelUnlockMutex(freeze_mutex, 1);
        strcpy(res_msg, "Deleted.\n");
        return;
    }

    if (!strcmp(action, "add") && arg_count == 5)
    {
        freeze_entry entry;
        SceUID pid;
        int length;

        memset(&entry, 0, sizeof(entry));
        length = parse_hex_bytes(arg_list[4], entry.data,
            sizeof(entry.data));
        if (!parse_u32(arg_list[3], &entry.address) || length <= 0)
        {
            snprintf(res_msg, RESPONSE_MAX, "Error: usage: freeze add "
                "<target> <address> <hex bytes, max %d>\n",
                FREEZE_DATA_MAX);
            return;
        }
        if (!resolve_target(arg_list[2], &pid, res_msg))
            return;
        entry.used = true;
        entry.pid = pid;
        entry.length = (uint32_t)length;
        if (vitaCompanionKernelMemWrite(pid, entry.address, entry.data,
                entry.length) != length)
        {
            strcpy(res_msg, "Error: cannot write that address.\n");
            return;
        }
        if (!freeze_start())
        {
            strcpy(res_msg, "Error: cannot start the freeze thread.\n");
            return;
        }
        sceKernelLockMutex(freeze_mutex, 1, NULL);
        for (i = 0; i < FREEZE_MAX && freeze_entries[i].used; ++i)
            ;
        if (i < FREEZE_MAX)
            freeze_entries[i] = entry;
        sceKernelUnlockMutex(freeze_mutex, 1);
        if (i == FREEZE_MAX)
            snprintf(res_msg, RESPONSE_MAX,
                "Error: freeze table is full (%d).\n", FREEZE_MAX);
        else
            snprintf(res_msg, RESPONSE_MAX, "Frozen as entry %d.\n", i);
        return;
    }

    strcpy(res_msg, "Error: usage: freeze add <target> <address> <hex> | "
        "freeze list | freeze del <index> | freeze clear\n");
}

/* -------------------------------------------------------------- screenshot */

/*
 * screenshot <path> [target]
 *
 * File layout (little endian): "VCFB1\0\0\0", u32 width, u32 height,
 * u32 pitch, u32 pixelformat, then pitch * height 32-bit pixels.
 */
void cmd_screenshot(char **arg_list, size_t arg_count, char *res_msg)
{
    static const char magic[8] = "VCFB1";
    vitacompanion_framebuf_info info;
    uint32_t bad_pages = 0;
    uint32_t header[4];
    uint32_t length;
    SceUID pid = -1;
    SceUID fd;
    int result = -1;
    bool ok;

    if (arg_count > 2)
    {
        if (!resolve_target(arg_list[2], &pid, res_msg))
            return;
        result = vitaCompanionKernelFrameBuf(pid, &info);
    }
    else
    {
        if (!kernel_ready())
        {
            strcpy(res_msg,
                "Error: kernel module is missing or outdated.\n");
            return;
        }
        /* Whatever is on screen right now: the game or LiveArea. */
        result = vitaCompanionKernelFrameBuf(-1, &info);
    }
    if (result >= 0)
        pid = info.pid;
    if (result < 0 || info.width == 0 || info.height == 0 ||
        info.pitch < info.width || info.pitch > 4096 || info.height > 4096)
    {
        snprintf(res_msg, RESPONSE_MAX,
            "Error: no framebuffer available (0x%08x).\n",
            (unsigned int)result);
        return;
    }

    fd = sceIoOpen(arg_list[1],
        SCE_O_WRONLY | SCE_O_CREAT | SCE_O_TRUNC, 0666);
    if (fd < 0)
    {
        snprintf(res_msg, RESPONSE_MAX, "Error: cannot open %s\n",
            arg_list[1]);
        return;
    }
    header[0] = info.width;
    header[1] = info.height;
    header[2] = info.pitch;
    header[3] = info.pixelformat;
    length = info.pitch * info.height * 4;
    ok = sceIoWrite(fd, magic, sizeof(magic)) == (int)sizeof(magic) &&
        sceIoWrite(fd, header, sizeof(header)) == (int)sizeof(header) &&
        write_range(fd, pid, info.base, length, &bad_pages);
    sceIoClose(fd);

    if (!ok)
        snprintf(res_msg, RESPONSE_MAX, "Error: cannot write %s\n",
            arg_list[1]);
    else
        snprintf(res_msg, RESPONSE_MAX,
            "Screenshot %ux%u pitch=%u format=0x%08x pid=0x%08x -> %s "
            "(%u unreadable pages)\n",
            (unsigned int)info.width, (unsigned int)info.height,
            (unsigned int)info.pitch, (unsigned int)info.pixelformat,
            (unsigned int)pid, arg_list[1], (unsigned int)bad_pages);
}

void memory_end(void)
{
    freeze_running = 0;
    if (freeze_thread_id >= 0)
    {
        sceKernelWaitThreadEnd(freeze_thread_id, NULL, NULL);
        freeze_thread_id = -1;
    }
    if (paused_pid > 0)
    {
        vitaCompanionKernelProcessResume(paused_pid);
        paused_pid = -1;
    }
    if (freeze_mutex >= 0)
    {
        sceKernelDeleteMutex(freeze_mutex);
        freeze_mutex = -1;
    }
}
