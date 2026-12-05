#pragma once

#include <stddef.h>

int heap_init(size_t requested_size);
void heap_term(void);
/* Bytes in use, peak bytes in use and capacity; all 0 without a heap. */
void heap_stats(size_t *in_use, size_t *peak, size_t *capacity);
