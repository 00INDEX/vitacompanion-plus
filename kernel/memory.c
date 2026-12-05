/*
 * Cross-process memory access for the VitaCompanion command server.
 *
 * The user module runs inside SceShell and cannot touch another process's
 * address space, so these syscalls stage every transfer through a kernel
 * buffer: target process <-> kernel <-> Shell. Target addresses are never
 * dereferenced directly; all copies go through the fault-tolerant
 * ksceKernelCopy*Proc helpers and return an error for unmapped memory.
 */
#include <vitacompanion_kernel.h>

#include "memory.h"

#include <psp2kern/display.h>
#include <psp2kern/kernel/cpu.h>
#include <psp2kern/kernel/modulemgr.h>
#include <psp2kern/kernel/processmgr.h>
#include <psp2kern/kernel/sysmem.h>
#include <psp2kern/kernel/sysmem/data_transfers.h>
#include <psp2kern/kernel/sysroot.h>
#include <psp2kern/kernel/threadmgr.h>
#include <stdint.h>
#include <string.h>
#include <taihen.h>

/* From taiHEN's module utilities; not declared in taihen.h. */
int module_get_export_func(SceUID pid, const char *modname, uint32_t libnid,
    uint32_t funcnid, uintptr_t *func);

#define USER_SPACE_START 0x40000000u
#define STAGE_SIZE 0x4000
/* Status used by debuggers for a user-requested halt. */
#define SUSPEND_REASON_USER 0x11

static SceUID memory_mutex = -1;
static uint8_t stage[STAGE_SIZE];
static int32_t block_stage[STAGE_SIZE / sizeof(int32_t)];
static SceKernelModuleInfo module_info_stage;
static vitacompanion_module_info module_out_stage;

/*
 * These live in ForKernel libraries whose NIDs changed in firmware 3.63, so
 * they are looked up at start-up instead of being imported. A function that
 * cannot be found simply leaves its command unavailable.
 */
static int (*get_module_list)(SceUID pid, int flags1, int flags2,
    SceUID *modids, SceSize *num);
static int (*get_module_info)(SceUID pid, SceUID modid,
    SceKernelModuleInfo *info);
static int (*suspend_process)(SceUID pid, int status);
static int (*resume_process)(SceUID pid);
static int (*copy_to_user_text)(SceUID pid, void *dst, const void *src,
    SceSize len);
static int (*get_block_type)(SceUID uid, unsigned int *type);

typedef struct {
    const char *module;
    uint32_t library_360;
    uint32_t function_360;
    uint32_t library_363;
    uint32_t function_363;
    uintptr_t *target;
} kernel_import;

static void resolve_imports(void)
{
    const kernel_import imports[] = {
        {"SceKernelModulemgr", 0xC445FA63, 0x97CF7B4E, 0x92C9FFC2,
            0xB72C75A4, (uintptr_t *)&get_module_list},
        {"SceKernelModulemgr", 0xC445FA63, 0xD269F915, 0x92C9FFC2,
            0xDAA90093, (uintptr_t *)&get_module_info},
        {"SceProcessmgr", 0x7A69DE86, 0x6AECE4CD, 0xEB1F8EF7,
            0x93B8E785, (uintptr_t *)&suspend_process},
        {"SceProcessmgr", 0x7A69DE86, 0x080CDC59, 0xEB1F8EF7,
            0x6894499C, (uintptr_t *)&resume_process},
        {"SceSysmem", 0x63A519E5, 0x30931572, 0x02451F0F,
            0x2995558D, (uintptr_t *)&copy_to_user_text},
        {"SceSysmem", 0x63A519E5, 0x289BE3EC, 0x02451F0F,
            0xD44FE44B, (uintptr_t *)&get_block_type},
    };
    unsigned int i;

    for (i = 0; i < sizeof(imports) / sizeof(imports[0]); ++i)
    {
        uintptr_t address = 0;

        if (module_get_export_func(KERNEL_PID, imports[i].module,
                imports[i].library_360, imports[i].function_360,
                &address) < 0 &&
            module_get_export_func(KERNEL_PID, imports[i].module,
                imports[i].library_363, imports[i].function_363,
                &address) < 0)
            address = 0;
        *imports[i].target = address;
    }
}

/* Bounded copy that always terminates the destination. */
static void copy_string(char *out, const char *in, unsigned int capacity)
{
    unsigned int i;

    for (i = 0; i + 1 < capacity && in[i]; ++i)
        out[i] = in[i];
    out[i] = '\0';
}

int vitacompanion_memory_start(void)
{
    resolve_imports();
    memory_mutex = ksceKernelCreateMutex("VitaCompanionMemory", 0, 0, NULL);
    return memory_mutex < 0 ? memory_mutex : 0;
}

void vitacompanion_memory_stop(void)
{
    if (memory_mutex >= 0)
        ksceKernelDeleteMutex(memory_mutex);
    memory_mutex = -1;
}

/* Only the Shell process (which hosts the user module) may use these calls. */
static int caller_allowed(void)
{
    SceUID shell = ksceKernelSysrootGetShellPid();

    return memory_mutex >= 0 && shell > 0 &&
        ksceKernelGetProcessId() == shell;
}

static int target_readable(int pid)
{
    return pid > 0 && pid != KERNEL_PID;
}

/* Writing into Shell itself would let a typo take down LiveArea. */
static int target_writable(int pid)
{
    return target_readable(pid) && pid != ksceKernelSysrootGetShellPid();
}

static int range_valid(uint32_t address, uint32_t length)
{
    return length > 0 && address >= USER_SPACE_START &&
        (uint64_t)address + length <= 0x100000000ull;
}

/* Type of the memory block behind an address, 0 when there is none. */
static uint32_t block_type_at(int pid, uint32_t address)
{
    unsigned int type = 0;
    SceUID block;

    if (!get_block_type)
        return 0;
    block = ksceKernelFindProcMemBlockByAddr(pid,
        (const void *)(uintptr_t)address, 0);
    if (block < 0 || get_block_type(block, &type) < 0)
        return 0;
    return type;
}

/*
 * Access shared by every page of a range. Nothing is copied unless each
 * page sits in a memory block whose type is on the allow list.
 */
static unsigned int range_access(int pid, uint32_t address, uint32_t length)
{
    uint32_t page = address & ~(VITACOMPANION_MEM_PAGE_SIZE - 1);
    uint32_t last = (address + length - 1) & ~(VITACOMPANION_MEM_PAGE_SIZE - 1);
    unsigned int access = VITACOMPANION_MEM_READ | VITACOMPANION_MEM_WRITE |
        VITACOMPANION_MEM_PATCH;

    for (;;)
    {
        access &= vitacompanion_mem_access(block_type_at(pid, page));
        if (access == 0 || page == last)
            return access;
        page += VITACOMPANION_MEM_PAGE_SIZE;
    }
}

int vitaCompanionKernelMemRead(int pid, uint32_t address, void *out,
    uint32_t length)
{
    uint32_t state;
    uint32_t done = 0;
    int result = 0;

    ENTER_SYSCALL(state);
    if (!caller_allowed() || !target_readable(pid) || !out ||
        length > VITACOMPANION_MEM_IO_MAX || !range_valid(address, length))
    {
        EXIT_SYSCALL(state);
        return -1;
    }

    if (!(range_access(pid, address, length) & VITACOMPANION_MEM_READ))
    {
        EXIT_SYSCALL(state);
        return -2;
    }

    ksceKernelLockMutex(memory_mutex, 1, NULL);
    while (done < length)
    {
        uint32_t chunk = length - done;

        if (chunk > STAGE_SIZE)
            chunk = STAGE_SIZE;
        result = ksceKernelCopyFromUserProc(pid, stage,
            (const void *)(uintptr_t)(address + done), chunk);
        if (result < 0)
            break;
        result = ksceKernelCopyToUser((uint8_t *)out + done, stage, chunk);
        if (result < 0)
            break;
        done += chunk;
    }
    ksceKernelUnlockMutex(memory_mutex, 1);

    EXIT_SYSCALL(state);
    return result < 0 ? result : (int)done;
}

int vitaCompanionKernelMemWrite(int pid, uint32_t address, const void *in,
    uint32_t length)
{
    uint32_t state;
    uint32_t done = 0;
    unsigned int access;
    int result = 0;

    ENTER_SYSCALL(state);
    if (!caller_allowed() || !target_writable(pid) || !in ||
        length > VITACOMPANION_MEM_IO_MAX || !range_valid(address, length))
    {
        EXIT_SYSCALL(state);
        return -1;
    }

    /* The copy routine is chosen from the block type, never by retrying. */
    access = range_access(pid, address, length);
    if (!(access & VITACOMPANION_MEM_WRITE) &&
        !((access & VITACOMPANION_MEM_PATCH) && copy_to_user_text))
    {
        EXIT_SYSCALL(state);
        return -2;
    }

    ksceKernelLockMutex(memory_mutex, 1, NULL);
    while (done < length)
    {
        uint32_t chunk = length - done;
        void *target = (void *)(uintptr_t)(address + done);

        if (chunk > STAGE_SIZE)
            chunk = STAGE_SIZE;
        result = ksceKernelCopyFromUser(stage, (const uint8_t *)in + done,
            chunk);
        if (result < 0)
            break;
        if (access & VITACOMPANION_MEM_WRITE)
            result = ksceKernelCopyToUserProc(pid, target, stage, chunk);
        else
            result = copy_to_user_text(pid, target, stage, chunk);
        if (result < 0)
            break;
        done += chunk;
    }
    ksceKernelUnlockMutex(memory_mutex, 1);

    EXIT_SYSCALL(state);
    return result < 0 ? result : (int)done;
}

int vitaCompanionKernelMemProbe(int pid, uint32_t address, uint32_t pages,
    uint32_t *types)
{
    uint32_t state;
    uint32_t i;
    int result = 0;

    ENTER_SYSCALL(state);
    if (!caller_allowed() || !target_readable(pid) || !types ||
        pages == 0 || pages > VITACOMPANION_MEM_PROBE_PAGES_MAX ||
        (address & (VITACOMPANION_MEM_PAGE_SIZE - 1)) != 0 ||
        !range_valid(address, pages * VITACOMPANION_MEM_PAGE_SIZE))
    {
        EXIT_SYSCALL(state);
        return -1;
    }

    ksceKernelLockMutex(memory_mutex, 1, NULL);
    for (i = 0; i < pages && result >= 0; )
    {
        uint32_t count = pages - i;
        uint32_t j;

        if (count > sizeof(block_stage) / sizeof(block_stage[0]))
            count = sizeof(block_stage) / sizeof(block_stage[0]);
        for (j = 0; j < count; ++j)
            block_stage[j] = (int32_t)block_type_at(pid, address +
                (i + j) * VITACOMPANION_MEM_PAGE_SIZE);
        result = ksceKernelCopyToUser(types + i, block_stage,
            count * sizeof(block_stage[0]));
        i += count;
    }
    ksceKernelUnlockMutex(memory_mutex, 1);

    EXIT_SYSCALL(state);
    return result < 0 ? result : (int)pages;
}

int vitaCompanionKernelModuleList(int pid, int32_t *modids, uint32_t capacity)
{
    uint32_t state;
    SceSize count = VITACOMPANION_MODULE_LIST_MAX;
    int result;

    ENTER_SYSCALL(state);
    if (!caller_allowed() || !target_readable(pid) || !modids ||
        capacity == 0 || !get_module_list)
    {
        EXIT_SYSCALL(state);
        return -1;
    }

    ksceKernelLockMutex(memory_mutex, 1, NULL);
    result = get_module_list(pid, 0x7FFFFFFF, 1,
        (SceUID *)block_stage, &count);
    if (result >= 0)
    {
        if (count > capacity)
            count = capacity;
        result = ksceKernelCopyToUser(modids, block_stage,
            count * sizeof(int32_t));
    }
    ksceKernelUnlockMutex(memory_mutex, 1);

    EXIT_SYSCALL(state);
    return result < 0 ? result : (int)count;
}

int vitaCompanionKernelModuleInfo(int pid, int modid,
    vitacompanion_module_info *out)
{
    uint32_t state;
    int result;
    int i;

    ENTER_SYSCALL(state);
    if (!caller_allowed() || !target_readable(pid) || !out ||
        !get_module_info)
    {
        EXIT_SYSCALL(state);
        return -1;
    }

    ksceKernelLockMutex(memory_mutex, 1, NULL);
    memset(&module_info_stage, 0, sizeof(module_info_stage));
    module_info_stage.size = sizeof(module_info_stage);
    result = get_module_info(pid, modid, &module_info_stage);
    if (result >= 0)
    {
        memset(&module_out_stage, 0, sizeof(module_out_stage));
        module_out_stage.modid = modid;
        copy_string(module_out_stage.name, module_info_stage.module_name,
            sizeof(module_out_stage.name));
        copy_string(module_out_stage.path, module_info_stage.path,
            sizeof(module_out_stage.path));
        for (i = 0; i < VITACOMPANION_MODULE_SEGMENTS; ++i)
        {
            module_out_stage.segments[i].vaddr =
                (uint32_t)(uintptr_t)module_info_stage.segments[i].vaddr;
            module_out_stage.segments[i].memsz =
                module_info_stage.segments[i].memsz;
            module_out_stage.segments[i].perms =
                module_info_stage.segments[i].perms;
        }
        result = ksceKernelCopyToUser(out, &module_out_stage,
            sizeof(module_out_stage));
    }
    ksceKernelUnlockMutex(memory_mutex, 1);

    EXIT_SYSCALL(state);
    return result;
}

int vitaCompanionKernelProcessSuspend(int pid)
{
    uint32_t state;
    int result;

    ENTER_SYSCALL(state);
    result = caller_allowed() && target_writable(pid) && suspend_process
        ? suspend_process(pid, SUSPEND_REASON_USER) : -1;
    EXIT_SYSCALL(state);
    return result;
}

int vitaCompanionKernelProcessResume(int pid)
{
    uint32_t state;
    int result;

    ENTER_SYSCALL(state);
    result = caller_allowed() && target_writable(pid) && resume_process
        ? resume_process(pid) : -1;
    EXIT_SYSCALL(state);
    return result;
}

int vitaCompanionKernelFrameBuf(int pid, vitacompanion_framebuf_info *out)
{
    uint32_t state;
    SceDisplayFrameBufInfo info;
    vitacompanion_framebuf_info result_info;
    int head;
    int result;

    ENTER_SYSCALL(state);
    /* pid -1 asks for whichever process currently owns the display. */
    if (!caller_allowed() || (pid != -1 && !target_readable(pid)) || !out)
    {
        EXIT_SYSCALL(state);
        return -1;
    }

    memset(&info, 0, sizeof(info));
    info.size = sizeof(info);
    head = ksceDisplayGetPrimaryHead();
    result = ksceDisplayGetProcFrameBufInternal(pid, head, 0, &info);
    if (result < 0 || !info.framebuf.base)
        result = ksceDisplayGetProcFrameBufInternal(pid, head, 1, &info);
    if (result >= 0 && (!info.framebuf.base || !target_readable(info.pid)))
        result = -1;
    if (result >= 0)
    {
        result_info.pid = info.pid;
        result_info.base = (uint32_t)(uintptr_t)info.framebuf.base;
        result_info.pitch = info.framebuf.pitch;
        result_info.width = info.framebuf.width;
        result_info.height = info.framebuf.height;
        result_info.pixelformat = info.framebuf.pixelformat;
        result = ksceKernelCopyToUser(out, &result_info, sizeof(result_info));
    }

    EXIT_SYSCALL(state);
    return result;
}
