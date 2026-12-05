#pragma once

#include <stdint.h>

#define VITACOMPANION_KERNEL_ABI_VERSION 5
#define VITACOMPANION_KERNEL_MODULE_NAME "vitacompanion_kernel"
/* This syscall lost its fifth, stack-passed argument on device. */
#define VITACOMPANION_TOUCH_ACTIVE_FLAG 0x100

int vitaCompanionKernelGetApiVersion(void);
int vitaCompanionKernelSetButtons(uint32_t buttons, int pressed);
int vitaCompanionKernelSetAnalog(int stick, int x, int y, int active);
int vitaCompanionKernelSetTouch(int port, int slot_and_active, int x, int y);
int vitaCompanionKernelReset(void);
int vitaCompanionKernelRequestReboot(void);
int vitaCompanionKernelForceReboot(void);

/*
 * Process memory access. Every call is only honoured when it comes from the
 * Shell process (where the VitaCompanion user module lives) and never targets
 * the kernel process.
 */
#define VITACOMPANION_MEM_IO_MAX 0x10000
#define VITACOMPANION_MEM_PAGE_SIZE 0x1000
#define VITACOMPANION_MEM_PROBE_PAGES_MAX 0x8000
#define VITACOMPANION_MODULE_LIST_MAX 128
#define VITACOMPANION_MODULE_SEGMENTS 4

#define VITACOMPANION_MEM_READ 1
#define VITACOMPANION_MEM_WRITE 2
/* Read-only code: written through the text-domain copy. */
#define VITACOMPANION_MEM_PATCH 4

/*
 * What may be done with a page, decided purely by the type of the memory
 * block behind it. Only block types known to hold ordinary application code
 * and data are listed; everything else, including the system areas mapped
 * into every process, gets no access at all. Writing to such an area once
 * took the whole console down.
 */
static inline unsigned int vitacompanion_mem_access(uint32_t type)
{
    switch (type)
    {
    case 0x0C20D040: /* USER_MAIN_R */
    case 0x0C80D040: /* USER_MAIN_PHYCONT_R */
    case 0x0D808040: /* USER_MAIN_PHYCONT_NC_R */
    case 0x09408040: /* USER_CDRAM_R */
    case 0x09408060: /* USER_CDRAM_RW: graphics memory, read only here */
    case 0x09404060: /* USER_CDRAM_L1WBWA_RW */
        return VITACOMPANION_MEM_READ;
    case 0x0C20D050: /* USER_MAIN_RX: module code */
        return VITACOMPANION_MEM_READ | VITACOMPANION_MEM_PATCH;
    case 0x0C20D060: /* USER_MAIN_RW */
    case 0x0C208060: /* USER_MAIN_NC_RW */
    case 0x0C50D060: /* USER_MAIN_GAME_RW */
    case 0x0C80D060: /* USER_MAIN_PHYCONT_RW */
    case 0x0D808060: /* USER_MAIN_PHYCONT_NC_RW */
        return VITACOMPANION_MEM_READ | VITACOMPANION_MEM_WRITE;
    default:
        return 0;
    }
}

typedef struct {
    uint32_t vaddr;
    uint32_t memsz;
    uint32_t perms;
} vitacompanion_segment_info;

typedef struct {
    int32_t modid;
    char name[28];
    char path[128];
    vitacompanion_segment_info segments[VITACOMPANION_MODULE_SEGMENTS];
} vitacompanion_module_info;

typedef struct {
    int32_t pid;
    uint32_t base;
    uint32_t pitch;
    uint32_t width;
    uint32_t height;
    uint32_t pixelformat;
} vitacompanion_framebuf_info;

/* Returns the number of bytes copied, or a negative error. */
int vitaCompanionKernelMemRead(int pid, uint32_t address, void *out,
    uint32_t length);
int vitaCompanionKernelMemWrite(int pid, uint32_t address, const void *in,
    uint32_t length);
/* Stores the memory block type backing each page, 0 when it has none. */
int vitaCompanionKernelMemProbe(int pid, uint32_t address, uint32_t pages,
    uint32_t *types);
/* Returns the number of module IDs stored. */
int vitaCompanionKernelModuleList(int pid, int32_t *modids, uint32_t capacity);
int vitaCompanionKernelModuleInfo(int pid, int modid,
    vitacompanion_module_info *out);
int vitaCompanionKernelProcessSuspend(int pid);
int vitaCompanionKernelProcessResume(int pid);
/* pid -1 selects the process that currently owns the display. */
int vitaCompanionKernelFrameBuf(int pid, vitacompanion_framebuf_info *out);
