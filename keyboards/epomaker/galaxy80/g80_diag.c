// Copyright 2026 gitgiovik
// SPDX-License-Identifier: GPL-2.0-or-later
//
// Reset-cause record (g80_diag.h). g80_diag_boot() runs from early_hardware_init_pre(), before the
// clock setup and before .data/.bss are initialised: it may touch only the record, its
// arguments and const data (flash); memset (pure) is allowed, no other globals.

#include "g80_diag.h"
#include <stddef.h>
#include "quantum.h"
#include <hal.h>

/* .ram0: ChibiOS (crt0) clears only __ram0_clear__..__ram0_noinit__; this lies after
 * __ram0_noinit__, so nothing initialises it. Its content is validated by the magic pair. */
g80_diag_t g80_diag __attribute__((section(".ram0")));

_Static_assert(sizeof(g80_diag_snap_t) == 8, "g80_diag_snap_t: 8 bytes");
_Static_assert(sizeof(g80_diag_t) == 40, "g80_diag_t: 40 bytes (VIA id 35 pages, RAM budget)");
_Static_assert(offsetof(g80_diag_t, fault_count) == G80_DIAG_OFF_FAULT_COUNT, "fault asm offset");
_Static_assert(offsetof(g80_diag_t, fault_pc) == G80_DIAG_OFF_FAULT_PC, "fault asm offset");
_Static_assert(offsetof(g80_diag_t, fault_lr) == G80_DIAG_OFF_FAULT_LR, "fault asm offset");
_Static_assert(G80_RST_WIPE < 16, "cause must fit the 4-bit rst_cause field");

/* RSTST bit -> cause; the highest flag set wins (POR > EXT > LVD > WDT > SW) */
static const uint8_t g80_rst_flag_cause[5] = {G80_RST_SW, G80_RST_WDT, G80_RST_LVD, G80_RST_EXT, G80_RST_POR};

bool g80_diag_boot(uint32_t rst, uint32_t magic) {
    g80_diag_t *d     = &g80_diag;
    const bool  valid = d->magic == G80_DIAG_MAGIC && (d->magic ^ d->magic_inv) == 0xFFFFFFFFu;
    bool        isp   = false;
    uint8_t     cause = G80_RST_UNKNOWN;
    for (uint32_t i = 0; i < 5; i++) {
        if (rst & (1u << i)) {
            cause = g80_rst_flag_cause[i];
        }
    }
    /* the magic word decides first: a fault reboot must never look like a power-on (which clears
     * fault_count below), even if a stale PORRSTF were never cleared */
    if (magic == G80_FAULT_MAGIC) {
        cause = G80_RST_FAULT;
        /* an unreadable record, a fault before keyboard_post_init_kb ended or the 3rd fault of the
         * power session: the firmware can not be trusted to boot, ROM ISP as in v1.0.0 */
        isp = !valid || d->stage == 0 || d->fault_count >= G80_FAULT_ISP_COUNT;
    } else if (magic == 0xDEADBEEFu) {
        cause = G80_RST_ISP;
        isp   = true;
    }
    if (!valid) {
        *d = (g80_diag_t){0};
    } else {
        d->prev = d->live;
        if (cause == G80_RST_POR) {
            d->fault_count = 0; /* new power session (RAM kept across a short power cut) */
        }
        if (cause == G80_RST_SW && d->req) {
            cause = d->req; /* announced by g80_diag_request() */
        }
    }
    d->live      = (g80_diag_snap_t){.cause = cause}; /* usb, counters and uptime 0 */
    d->rstst     = (uint8_t)rst;
    d->req       = 0;
    d->stage     = 0;
    d->wipe_reason = 0;
    d->boot_count++;
    d->magic     = G80_DIAG_MAGIC;
    d->magic_inv = ~d->magic;
    return isp;
}

void g80_diag_task(void) {
    uint32_t up = timer_read32() >> 10; /* units of 1.024 s, no division */
    if (up > 0xFFFFu) {
        up = 0xFFFFu; /* saturates at ~18.6 h */
    }
    g80_diag.live.usb = (uint8_t)USBD1.state; /* every pass: the last state before a reset (B3) */
    if (up != g80_diag.live.up) {
        g80_diag.live.up = (uint16_t)up;
        if (up >= G80_FAULT_CLEAR_UP) {
            g80_diag.fault_count = 0; /* ~60 s up: the earlier faults were not a boot loop */
        }
    }
}
