#pragma once

#include <stddef.h>

void memory_end(void);

void cmd_ps(char **arg_list, size_t arg_count, char *res_msg);
void cmd_modules(char **arg_list, size_t arg_count, char *res_msg);
void cmd_maps(char **arg_list, size_t arg_count, char *res_msg);
void cmd_peek(char **arg_list, size_t arg_count, char *res_msg);
void cmd_poke(char **arg_list, size_t arg_count, char *res_msg);
void cmd_dump(char **arg_list, size_t arg_count, char *res_msg);
void cmd_find(char **arg_list, size_t arg_count, char *res_msg);
void cmd_snapshot(char **arg_list, size_t arg_count, char *res_msg);
void cmd_pause(char **arg_list, size_t arg_count, char *res_msg);
void cmd_resume(char **arg_list, size_t arg_count, char *res_msg);
void cmd_freeze(char **arg_list, size_t arg_count, char *res_msg);
void cmd_screenshot(char **arg_list, size_t arg_count, char *res_msg);
