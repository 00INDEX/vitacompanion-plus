import pathlib
import subprocess
import tempfile
import textwrap
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]

FAKE_VITASDK = r"""
#pragma once
#include <stddef.h>
#include <stdint.h>

typedef int SceUID;
typedef unsigned int SceSize;
typedef int32_t SceInt32;

#define SCE_O_WRONLY 1
#define SCE_O_CREAT 2
#define SCE_O_TRUNC 4

SceUID sceIoOpen(const char *path, int flags, int mode);
int sceIoWrite(SceUID fd, const void *data, SceSize size);
int sceIoClose(SceUID fd);
SceUID sceKernelGetProcessId(void);
SceUID sceKernelCreateMutex(const char *name, unsigned int attr, int count,
    void *option);
int sceKernelDeleteMutex(SceUID id);
int sceKernelLockMutex(SceUID id, int count, unsigned int *timeout);
int sceKernelUnlockMutex(SceUID id, int count);
SceUID sceKernelCreateThread(const char *name,
    int (*entry)(SceSize, void *), int priority, SceSize stack,
    unsigned int attr, int affinity, void *option);
int sceKernelStartThread(SceUID id, SceSize size, void *args);
int sceKernelDeleteThread(SceUID id);
int sceKernelWaitThreadEnd(SceUID id, int *status, unsigned int *timeout);
int sceKernelExitDeleteThread(int status);
int sceKernelDelayThread(unsigned int delay);
int sceAppMgrGetRunningAppIdListForShell(SceInt32 *ids, int count);
SceUID sceAppMgrGetProcessIdByAppIdForShell(SceInt32 app);
int sceAppMgrGetNameById(SceUID pid, char *name);
"""

HARNESS = r"""
#include "memory.h"

#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <vitacompanion_kernel.h>
#include <vitasdk.h>

#define GAME_PID 0x10101
#define SHELL_PID 0x10017
#define OTHER_PID 0x10202
#define BASE 0x81000000u
#define FB_BASE 0x90000000u
#define SYSTEM_BASE 0x80000000u

/* Fake game memory: three pages, an unmapped page, then two pages. The
 * page at BASE + 0x1000 has a block but cannot be read. */
static uint8_t low[0x3000];
static uint8_t high[0x2000];
static uint8_t framebuffer[8 * 2 * 4];
static int suspend_calls;
static int resume_calls;
static int api_version = VITACOMPANION_KERNEL_ABI_VERSION;
static int game_running = 1;
static FILE *files[8];

static uint8_t *translate(int pid, uint32_t address, uint32_t length)
{
    if (pid == SHELL_PID)
        return address >= FB_BASE &&
            address + length <= FB_BASE + sizeof(framebuffer)
            ? framebuffer + (address - FB_BASE) : NULL;
    if (pid != GAME_PID)
        return NULL;
    if (address >= BASE && address + length <= BASE + sizeof(low))
    {
        uint32_t first = (address - BASE) / 0x1000;
        uint32_t last = (address + length - 1 - BASE) / 0x1000;
        if (first <= 1 && last >= 1)
            return NULL;
        return low + (address - BASE);
    }
    if (address >= BASE + 0x4000 &&
        address + length <= BASE + 0x4000 + sizeof(high))
        return high + (address - BASE - 0x4000);
    return NULL;
}

int vitaCompanionKernelGetApiVersion(void) { return api_version; }

int vitaCompanionKernelMemRead(int pid, uint32_t address, void *out,
    uint32_t length)
{
    uint8_t *source = translate(pid, address, length);
    assert(length <= VITACOMPANION_MEM_IO_MAX);
    assert(address < SYSTEM_BASE || address >= SYSTEM_BASE + 0x1000);
    if (!source)
        return -1;
    memcpy(out, source, length);
    return (int)length;
}

int vitaCompanionKernelMemWrite(int pid, uint32_t address, const void *in,
    uint32_t length)
{
    uint8_t *target = translate(pid, address, length);
    if (!target || pid == SHELL_PID)
        return -1;
    memcpy(target, in, length);
    return (int)length;
}

int vitaCompanionKernelMemProbe(int pid, uint32_t address, uint32_t pages,
    uint32_t *types)
{
    uint32_t i;
    assert(pages <= VITACOMPANION_MEM_PROBE_PAGES_MAX);
    assert((address & 0xfff) == 0);
    for (i = 0; i < pages; ++i)
    {
        uint32_t page = address + i * 0x1000;
        int mapped = pid == GAME_PID &&
            ((page >= BASE && page < BASE + 0x3000) ||
             (page >= BASE + 0x4000 && page < BASE + 0x6000));
        /* A system block below the game must be listed but never touched. */
        if (pid == GAME_PID && page == SYSTEM_BASE)
            types[i] = 0x0B100260;
        else if (!mapped)
            types[i] = 0;
        else if (page < BASE + 0x2000)
            types[i] = 0x0C20D050;
        else
            types[i] = 0x0C20D060;
    }
    return (int)pages;
}

int vitaCompanionKernelModuleList(int pid, int32_t *modids,
    uint32_t capacity)
{
    assert(capacity >= 2);
    if (pid != GAME_PID)
        return -1;
    modids[0] = 22; /* newest first */
    modids[1] = 11;
    return 2;
}

int vitaCompanionKernelModuleInfo(int pid, int modid,
    vitacompanion_module_info *out)
{
    (void)pid;
    memset(out, 0, sizeof(*out));
    out->modid = modid;
    if (modid == 11)
    {
        strcpy(out->name, "eboot");
        strcpy(out->path, "ux0:/app/TEST00001/eboot.bin");
        out->segments[0].vaddr = BASE;
        out->segments[0].memsz = 0x2000;
        out->segments[0].perms = 5;
        out->segments[1].vaddr = BASE + 0x4000;
        out->segments[1].memsz = 0x1000;
        out->segments[1].perms = 6;
    }
    else
    {
        strcpy(out->name, "plugin");
        strcpy(out->path, "ur0:tai/plugin.suprx");
        out->segments[0].vaddr = 0x82000000u;
        out->segments[0].memsz = 0x100;
        out->segments[0].perms = 5;
    }
    return 0;
}

int vitaCompanionKernelProcessSuspend(int pid)
{
    assert(pid == GAME_PID);
    ++suspend_calls;
    return 0;
}

int vitaCompanionKernelProcessResume(int pid)
{
    assert(pid == GAME_PID);
    ++resume_calls;
    return 0;
}

int vitaCompanionKernelFrameBuf(int pid, vitacompanion_framebuf_info *out)
{
    if (pid != SHELL_PID && pid != -1)
        return -1;
    out->pid = SHELL_PID;
    out->base = FB_BASE;
    out->pitch = 8;
    out->width = 6;
    out->height = 2;
    out->pixelformat = 0x60400000;
    return 0;
}

SceUID sceIoOpen(const char *path, int flags, int mode)
{
    int i;
    (void)flags;
    (void)mode;
    if (strstr(path, "denied"))
        return -1;
    for (i = 0; i < 8; ++i)
        if (!files[i])
        {
            files[i] = fopen(path, "wb");
            return files[i] ? i + 1 : -1;
        }
    return -1;
}
int sceIoWrite(SceUID fd, const void *data, SceSize size)
{
    return (int)fwrite(data, 1, size, files[fd - 1]);
}
int sceIoClose(SceUID fd)
{
    fclose(files[fd - 1]);
    files[fd - 1] = NULL;
    return 0;
}
SceUID sceKernelGetProcessId(void) { return SHELL_PID; }
SceUID sceKernelCreateMutex(const char *name, unsigned int attr, int count,
    void *option)
{
    (void)name; (void)attr; (void)count; (void)option;
    return 77;
}
int sceKernelDeleteMutex(SceUID id) { (void)id; return 0; }
int sceKernelLockMutex(SceUID id, int count, unsigned int *timeout)
{
    (void)id; (void)count; (void)timeout;
    return 0;
}
int sceKernelUnlockMutex(SceUID id, int count)
{
    (void)id; (void)count;
    return 0;
}
SceUID sceKernelCreateThread(const char *name,
    int (*entry)(SceSize, void *), int priority, SceSize stack,
    unsigned int attr, int affinity, void *option)
{
    (void)name; (void)entry; (void)priority; (void)stack; (void)attr;
    (void)affinity; (void)option;
    return 88;
}
int sceKernelStartThread(SceUID id, SceSize size, void *args)
{
    (void)id; (void)size; (void)args;
    return 0;
}
int sceKernelDeleteThread(SceUID id) { (void)id; return 0; }
int sceKernelWaitThreadEnd(SceUID id, int *status, unsigned int *timeout)
{
    (void)id; (void)status; (void)timeout;
    return 0;
}
int sceKernelExitDeleteThread(int status) { return status; }
int sceKernelDelayThread(unsigned int delay) { (void)delay; return 0; }

int32_t sceAppMgrGetAppIdByAppId(int32_t app)
{
    assert(app == -3);
    return game_running ? 5 : -1;
}
int sceAppMgrGetRunningAppIdListForShell(SceInt32 *ids, int count)
{
    assert(count >= 2);
    ids[0] = 5;
    ids[1] = 6;
    return game_running ? 2 : 0;
}
SceUID sceAppMgrGetProcessIdByAppIdForShell(SceInt32 app)
{
    return app == 5 ? GAME_PID : app == 6 ? OTHER_PID : -1;
}
int sceAppMgrGetNameById(SceUID pid, char *name)
{
    strcpy(name, pid == GAME_PID ? "TEST00001" : "VITASHELL");
    return 0;
}

static char response[2048];

static const char *run_cmd(void (*command)(char **, size_t, char *),
    size_t count, ...)
{
    char *args[8];
    char storage[8][160];
    va_list list;
    size_t i;

    va_start(list, count);
    for (i = 0; i < count; ++i)
    {
        strcpy(storage[i], va_arg(list, const char *));
        args[i] = storage[i];
    }
    va_end(list);
    memset(response, 0x7f, sizeof(response));
    command(args, count, response);
    assert(memchr(response, 0, sizeof(response)));
    return response;
}

static size_t slurp(const char *path, uint8_t *out, size_t capacity)
{
    FILE *file = fopen(path, "rb");
    size_t size;
    assert(file);
    size = fread(out, 1, capacity, file);
    fclose(file);
    return size;
}

#define EXPECT(text) do { \
    if (strcmp(response, text) != 0) { \
        fprintf(stderr, "line %d: got <%s>\n", __LINE__, response); \
        return 1; \
    } } while (0)
#define EXPECT_HAS(text) do { \
    if (!strstr(response, text)) { \
        fprintf(stderr, "line %d: got <%s>\n", __LINE__, response); \
        return 1; \
    } } while (0)
"""


def run_harness(body):
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = pathlib.Path(tmpdir)
        (tmp / "vitasdk.h").write_text(textwrap.dedent(FAKE_VITASDK))
        source = tmp / "test.c"
        source.write_text(
            "#include <stdarg.h>\n" + textwrap.dedent(HARNESS) +
            "int main(int argc, char **argv)\n{\n"
            "    const char *tmp = argv[1];\n    char path[128];\n"
            "    static uint8_t data[0x20000];\n    size_t size;\n"
            "    (void)argc; (void)tmp; (void)path; (void)data; (void)size;\n"
            "    (void)slurp;\n"
            "    {\n        unsigned int i;\n"
            "        for (i = 0; i < sizeof(low); ++i) low[i] = (uint8_t)i;\n"
            "        for (i = 0; i < sizeof(high); ++i)\n"
            "            high[i] = (uint8_t)(0x80 + i);\n"
            "        for (i = 0; i < sizeof(framebuffer); ++i)\n"
            "            framebuffer[i] = (uint8_t)(i + 1);\n    }\n" +
            textwrap.dedent(body) + "\n    return 0;\n}\n")
        executable = tmp / "test"
        subprocess.run(
            ["cc", "-std=c99", "-Wall", "-Wextra", "-Werror",
             "-I", str(tmp), "-I", str(ROOT / "src"),
             "-I", str(ROOT / "include"),
             str(source), str(ROOT / "src" / "memory.c"),
             "-o", str(executable)],
            check=True, cwd=ROOT)
        subprocess.run([str(executable), str(tmp)], check=True, cwd=ROOT)


class MemoryCommandTests(unittest.TestCase):
    def test_ps_and_target_resolution(self):
        run_harness(r"""
            run_cmd(cmd_ps, 1, "ps");
            EXPECT("TEST00001 pid=0x00010101 game\nVITASHELL pid=0x00010202\n");

            run_cmd(cmd_peek, 4, "peek", "NOPE00000", "0x81000000", "4");
            EXPECT_HAS("Error: target not running");

            game_running = 0;
            run_cmd(cmd_ps, 1, "ps");
            EXPECT("No application is running.\n");
            run_cmd(cmd_peek, 4, "peek", "game", "0x81000000", "4");
            EXPECT("Error: no game is running.\n");
            game_running = 1;

            api_version = 3;
            run_cmd(cmd_peek, 4, "peek", "game", "0x81000000", "4");
            EXPECT("Error: kernel module is missing or outdated.\n");
        """)

    def test_peek_and_poke(self):
        run_harness(r"""
            run_cmd(cmd_peek, 4, "peek", "game", "0x81000004", "6");
            EXPECT("040506070809\n");
            run_cmd(cmd_peek, 4, "peek", "TEST00001", "2164277248", "2");
            EXPECT("8081\n");

            run_cmd(cmd_poke, 4, "poke", "game", "0x81000004", "DEADbeef");
            EXPECT("Wrote 4 bytes at 0x81000004.\n");
            run_cmd(cmd_peek, 4, "peek", "game", "0x81000003", "6");
            EXPECT("03deadbeef08\n");

            run_cmd(cmd_peek, 4, "peek", "game", "0x81001000", "4");
            EXPECT_HAS("Error: cannot read 0x81001000");
            run_cmd(cmd_poke, 4, "poke", "game", "0x81003000", "00");
            EXPECT_HAS("Error: cannot write 0x81003000");

            run_cmd(cmd_peek, 4, "peek", "game", "0x81000000", "513");
            EXPECT_HAS("Error: usage: peek");
            run_cmd(cmd_peek, 4, "peek", "game", "zz", "4");
            EXPECT_HAS("Error: usage: peek");
            run_cmd(cmd_peek, 4, "peek", "game", "0x1ffffffff", "4");
            EXPECT_HAS("Error: usage: peek");
            run_cmd(cmd_poke, 4, "poke", "game", "0x81000000", "abc");
            EXPECT_HAS("Error: usage: poke");
            run_cmd(cmd_poke, 4, "poke", "game", "0x81000000", "zz");
            EXPECT_HAS("Error: usage: poke");

            run_cmd(cmd_peek, 4, "peek", "game", "0x81000000", "512");
            if (strlen(response) != 1025) return 1;
        """)

    def test_maps_and_modules(self):
        run_harness(r"""
            run_cmd(cmd_maps, 2, "maps", "game");
            EXPECT("0x80000000 0x00001000 0x0b100260 ---\n"
                "0x81000000 0x00002000 0x0c20d050 r-p\n"
                "0x81002000 0x00001000 0x0c20d060 rw-\n"
                "0x81004000 0x00002000 0x0c20d060 rw-\n");

            run_cmd(cmd_modules, 2, "modules", "game");
            EXPECT("eboot ux0:/app/TEST00001/eboot.bin\n"
                "  seg0 0x81000000 0x00002000 perms=5\n"
                "  seg1 0x81004000 0x00001000 perms=6\n"
                "plugin ur0:tai/plugin.suprx\n"
                "  seg0 0x82000000 0x00000100 perms=5\n");

            snprintf(path, sizeof(path), "%s/maps.txt", tmp);
            run_cmd(cmd_maps, 3, "maps", "game", path);
            EXPECT_HAS("Wrote 4 regions to ");
            size = slurp(path, data, sizeof(data));
            if (size != 4 * 37 ||
                memcmp(data, "0x80000000 0x00001000 0x0b100260 ---\n", 37))
                return 1;

            run_cmd(cmd_maps, 3, "maps", "game", "ux0:/denied.txt");
            EXPECT("Error: cannot open ux0:/denied.txt\n");
            run_cmd(cmd_modules, 2, "modules", "shell");
            EXPECT_HAS("Error: cannot list modules");
        """)

    def test_dump_zero_fills_unreadable_pages(self):
        run_harness(r"""
            snprintf(path, sizeof(path), "%s/dump.bin", tmp);
            run_cmd(cmd_dump, 5, "dump", "game", "0x81000000", "0x3000",
                path);
            EXPECT_HAS("Dumped 0x00003000 bytes from 0x81000000");
            EXPECT_HAS("(1 unreadable pages)");
            size = slurp(path, data, sizeof(data));
            if (size != 0x3000) return 1;
            if (data[5] != 5 || data[0xfff] != 0xff) return 1;
            if (data[0x1000] != 0 || data[0x1fff] != 0) return 1;
            if (data[0x2000] != 0 || data[0x2001] != 1) return 1;

            run_cmd(cmd_dump, 5, "dump", "game", "0x1000", "16", path);
            EXPECT_HAS("Error: usage: dump");
            run_cmd(cmd_dump, 5, "dump", "game", "0x81000000", "0", path);
            EXPECT_HAS("Error: usage: dump");
            run_cmd(cmd_dump, 5, "dump", "game", "0x81000000", "16",
                "ux0:/denied.bin");
            EXPECT("Error: cannot open ux0:/denied.bin\n");
        """)

    def test_find_reports_aligned_matches_in_readable_memory(self):
        run_harness(r"""
            run_cmd(cmd_find, 3, "find", "game", "0a0b0c");
            /* Pages 0 and 2 of the low block hold i & 0xff and the high
             * block 0x80 + i; page 1 cannot be read and must not match. */
            EXPECT_HAS("0x8100000a\n0x8100010a\n");
            EXPECT_HAS("0x81002f0a\n0x8100408a\n");
            EXPECT_HAS("0x81005f8a\n64 matches\n");
            if (strstr(response, "0x8100100a")) return 1;

            run_cmd(cmd_find, 5, "find", "game", "0c0d", "0x81000000",
                "0x81000200");
            EXPECT("0x8100000c\n0x8100010c\n2 matches\n");
            run_cmd(cmd_find, 6, "find", "game", "0c0d", "0x81000000",
                "0x81000200", "4");
            EXPECT("0x8100000c\n0x8100010c\n2 matches\n");
            run_cmd(cmd_find, 6, "find", "game", "0c0d", "0x81000000",
                "0x81000200", "8");
            EXPECT("0 matches\n");

            /* The end bound excludes a match that would cross it. */
            run_cmd(cmd_find, 5, "find", "game", "8081", "0x81004000",
                "0x81004101");
            EXPECT("0x81004000\n1 matches\n");

            run_cmd(cmd_find, 3, "find", "game", "00");
            EXPECT_HAS("128 matches (limit reached)\n");

            run_cmd(cmd_find, 3, "find", "game", "abc");
            EXPECT_HAS("Error: usage: find");
            run_cmd(cmd_find, 6, "find", "game", "00", "0x81000000",
                "0x81001000", "3");
            EXPECT_HAS("Error: usage: find");
            run_cmd(cmd_find, 5, "find", "game", "00", "0x81001000",
                "0x81000000");
            EXPECT_HAS("Error: usage: find");
        """)

    def test_snapshot_layout_and_pause(self):
        run_harness(r"""
            uint32_t words[7];

            snprintf(path, sizeof(path), "%s/snap.bin", tmp);
            run_cmd(cmd_snapshot, 3, "snapshot", "game", path);
            EXPECT_HAS("Snapshot: 3 regions, 0x00005000 bytes, "
                "1 unreadable pages, paused -> ");
            if (suspend_calls != 1 || resume_calls != 1) return 1;
            size = slurp(path, data, sizeof(data));
            if (size != 8 + 4 + 24 + 0x5000) return 1;
            if (memcmp(data, "VCSNAP1\0", 8)) return 1;
            memcpy(words, data + 8, sizeof(words));
            if (words[0] != 3 || words[1] != 0x81000000u ||
                words[2] != 0x2000 || words[3] != 0x81002000u ||
                words[4] != 0x1000 || words[5] != 0x81004000u ||
                words[6] != 0x2000) return 1;
            if (data[36 + 7] != 7 || data[36 + 0x1000] != 0 ||
                data[36 + 0x3000] != 0x80 || data[36 + 0x3001] != 0x81)
                return 1;

            run_cmd(cmd_snapshot, 6, "snapshot", "game", path,
                "0x81004000", "0x81005000", "nopause");
            EXPECT_HAS("Snapshot: 1 regions, 0x00001000 bytes, "
                "0 unreadable pages, not paused -> ");
            if (suspend_calls != 1 || resume_calls != 1) return 1;

            run_cmd(cmd_snapshot, 5, "snapshot", "game", path,
                "0x70000000", "0x70100000");
            EXPECT("Error: no memory found in that range.\n");
            if (suspend_calls != 2 || resume_calls != 2) return 1;
            run_cmd(cmd_snapshot, 4, "snapshot", "game", path, "bogus");
            EXPECT_HAS("Error: usage: snapshot");
            run_cmd(cmd_snapshot, 5, "snapshot", "game", path,
                "0x81000000", "0x80000000");
            EXPECT("Error: invalid address range.\n");

            run_cmd(cmd_pause, 2, "pause", "game");
            EXPECT("Paused.\n");
            run_cmd(cmd_ps, 1, "ps");
            EXPECT_HAS("TEST00001 pid=0x00010101 game paused\n");
            run_cmd(cmd_pause, 2, "pause", "game");
            EXPECT("Already paused.\n");
            run_cmd(cmd_snapshot, 3, "snapshot", "game", path);
            EXPECT_HAS("not paused");
            if (suspend_calls != 3 || resume_calls != 2) return 1;
            run_cmd(cmd_resume, 1, "resume");
            EXPECT("Resumed.\n");
            run_cmd(cmd_resume, 1, "resume");
            EXPECT("Nothing is paused.\n");
            if (resume_calls != 3) return 1;

            run_cmd(cmd_pause, 2, "pause", "game");
            memory_end();
            if (resume_calls != 4) return 1;
        """)

    def test_freeze_table(self):
        run_harness(r"""
            int i;

            run_cmd(cmd_freeze, 2, "freeze", "list");
            EXPECT("No frozen values.\n");
            run_cmd(cmd_freeze, 5, "freeze", "add", "game", "0x81000010",
                "63000000");
            EXPECT("Frozen as entry 0.\n");
            if (low[0x10] != 0x63 || low[0x11] != 0) return 1;
            run_cmd(cmd_freeze, 5, "freeze", "add", "game", "0x81004000",
                "ff");
            EXPECT("Frozen as entry 1.\n");
            run_cmd(cmd_freeze, 2, "freeze", "list");
            EXPECT("0 pid=0x00010101 0x81000010 63000000\n"
                "1 pid=0x00010101 0x81004000 ff\n");

            run_cmd(cmd_freeze, 3, "freeze", "del", "0");
            EXPECT("Deleted.\n");
            run_cmd(cmd_freeze, 3, "freeze", "del", "0");
            EXPECT("Error: no such entry.\n");
            run_cmd(cmd_freeze, 5, "freeze", "add", "game", "0x81003000",
                "00");
            EXPECT("Error: cannot write that address.\n");
            run_cmd(cmd_freeze, 5, "freeze", "add", "game", "0x81000000",
                "00112233445566778899aabbccddeeff00");
            EXPECT_HAS("Error: usage: freeze add");
            run_cmd(cmd_freeze, 2, "freeze", "bogus");
            EXPECT_HAS("Error: usage: freeze add");

            for (i = 0; i < 31; ++i)
                run_cmd(cmd_freeze, 5, "freeze", "add", "game",
                    "0x81000020", "01");
            EXPECT_HAS("Frozen as entry 31.");
            run_cmd(cmd_freeze, 5, "freeze", "add", "game", "0x81000020",
                "01");
            EXPECT("Error: freeze table is full (32).\n");
            run_cmd(cmd_freeze, 2, "freeze", "list");
            EXPECT_HAS("31 pid=0x00010101 0x81000020 01\n");
            run_cmd(cmd_freeze, 2, "freeze", "clear");
            EXPECT("Cleared.\n");
            run_cmd(cmd_freeze, 2, "freeze", "list");
            EXPECT("No frozen values.\n");
            memory_end();
        """)

    def test_screenshot_falls_back_to_shell(self):
        run_harness(r"""
            uint32_t words[4];

            snprintf(path, sizeof(path), "%s/shot.bin", tmp);
            run_cmd(cmd_screenshot, 2, "screenshot", path);
            EXPECT_HAS("Screenshot 6x2 pitch=8 format=0x60400000 "
                "pid=0x00010017 -> ");
            size = slurp(path, data, sizeof(data));
            if (size != 8 + 16 + 8 * 2 * 4) return 1;
            if (memcmp(data, "VCFB1\0\0\0", 8)) return 1;
            memcpy(words, data + 8, sizeof(words));
            if (words[0] != 6 || words[1] != 2 || words[2] != 8 ||
                words[3] != 0x60400000u) return 1;
            if (data[24] != 1 || data[24 + 63] != 64) return 1;

            run_cmd(cmd_screenshot, 3, "screenshot", path, "game");
            EXPECT_HAS("Error: no framebuffer available");
            run_cmd(cmd_screenshot, 2, "screenshot", "ux0:/denied.bin");
            EXPECT("Error: cannot open ux0:/denied.bin\n");
        """)


if __name__ == "__main__":
    unittest.main()
