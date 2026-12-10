// Copyright 2026 gitgiovik
// SPDX-License-Identifier: GPL-2.0-or-later
//
// Reset-cause record (v1.1.0, B1). A 40-byte record in RAM that no startup code clears (.ram0,
// between __ram0_noinit__ and __ram0_free__), so it survives the watchdog, software and fault
// resets. It tells, after the fact, why the keyboard restarted and what it was doing before:
//   - this boot: cause, raw SYS0_RSTST, faults in this power session, PC/LR of the last fault;
//   - "prev": the live copy of the previous boot (cause, uptime, USB state, counters), frozen at
//     boot; "live": updated at most once per ~1 s from housekeeping, RAM only.
// Read back through VIA value id 35 (g80_via.c). Never written to flash; the persistent
// abnormal-reset counter lives in eeconfig_user (g80_settings.h).
#pragma once

#include <stdint.h>
#include <stdbool.h>

/* Boot causes (the first byte of the record and of VIA id 35 page 0; via_json lists them).
 * Values fit in 4 bits (persisted in g80_ucfg.rst_cause). Only ever append. */
enum g80_rst_cause {
    G80_RST_UNKNOWN = 0, /* RSTST read as 0 (no flag), or several flags none of which decides */
    G80_RST_POR,         /* power-on (plug-in) */
    G80_RST_EXT,         /* external reset pin (disabled on this board: should never appear) */
    G80_RST_WDT,         /* hardware watchdog */
    G80_RST_SW,          /* software reset (QK_REBOOT, mcu_reset) */
    G80_RST_FAULT,       /* HardFault, unhandled interrupt or chSysHalt -> reboot */
    G80_RST_ISP,         /* QK_BOOT / bootloader_jump (0xDEADBEEF): went to the ROM ISP */
    G80_RST_LVD,         /* low-voltage detector */
    G80_RST_FRST,        /* factory reset (Fn+Backspace 3 s, EE_CLR) */
    G80_RST_WIPE,        /* settings found invalid at boot and re-initialised (B2) */
};

/* SYS0_RSTST bits (SN32F240B.h: SWRSTF 0, WDTRSTF 1, LVDRSTF 2, EXTRSTF 3, PORRSTF 4) */
#define G80_RSTF_SW 0x01u
#define G80_RSTF_WDT 0x02u
#define G80_RSTF_LVD 0x04u
#define G80_RSTF_EXT 0x08u
#define G80_RSTF_POR 0x10u
#define G80_RSTF_ALL 0x1Fu

/* Fault magic at __ram0_end__-4 (galaxy80_fault_to_isp), distinct from the 0xDEADBEEF bootloader
 * magic. Plain number: pasted into assembly. */
#define G80_FAULT_MAGIC 0xFA175EEDu
#define G80_DIAG_MAGIC 0x47384452u /* "RD8G" */
/* A fault reboots into the firmware; the G80_FAULT_ISP_COUNT-th fault of a power session (the
 * count is cleared after G80_FAULT_CLEAR_UP live-uptime units = ~60 s of uptime and at power-on),
 * or a fault before keyboard_post_init_kb ended, goes to the ROM ISP instead. */
#define G80_FAULT_ISP_COUNT 3u
#define G80_FAULT_CLEAR_UP 59u /* units of 1.024 s */

/* uptime snapshot: "live" is updated from housekeeping (and the USB suspend loop), "prev" is the live
 * copy of the previous boot, frozen at boot (one 8-byte block copy) */
typedef struct {
    uint8_t  cause;  /* enum g80_rst_cause of that boot */
    uint8_t  usb;    /* USBD1.state, every main-loop pass; in the suspend loop 5 | 0x80 if the PHY is off */
    uint8_t  cnt[4]; /* USB recovery counters (B3), saturating at 255: index enum g80_diag_cnt */
    uint16_t up;     /* uptime, units of 1.024 s, saturating at 65535 (~18.6 h) */
} g80_diag_snap_t;

/* live.cnt[] / prev.cnt[] (record bytes 2..5 / 10..13). Only ever append (4 at most). */
enum g80_diag_cnt {
    G80_DC_SUSPEND = 0, /* USB suspend-loop episodes entered */
    G80_DC_WAKE,        /* stale suspend (SOF frames moving): wake-up forced by the guard */
    G80_DC_RESTART,     /* restart_usb_driver() by a B3 recovery (any of the three paths) */
    G80_DC_IN_STUCK,    /* keyboard IN endpoint stuck "transmitting": recovery */
};
#define G80_DIAG_USB_PHY_OFF 0x80u /* in live.usb: written in the suspend loop with the PHY off */

typedef struct {
    g80_diag_snap_t live; /*  0 this boot (live.cause: first byte of VIA id 35 page 0) */
    g80_diag_snap_t prev; /*  8 previous boot */
    uint8_t  rstst;       /* 16 raw SYS0_RSTST of this boot (bits 0..4) */
    uint8_t  fault_count; /* 17 faults in this power session (saturating; fault asm offset) */
    uint8_t  wipe_reason; /* 18 enum g80_wipe_reason of this boot (g80_boot_check, B2) */
    uint8_t  flags;       /* 19 G80_DIAG_F_* (sticky until the record is re-initialised) */
    uint8_t  req;         /* 20 cause announced before a software reset (consumed at boot) */
    uint8_t  stage;       /* 21 0 = init, 1 = keyboard_post_init_kb done */
    uint16_t boot_count;  /* 22 boots since the record was (re)initialised */
    uint32_t fault_pc;    /* 24 stacked PC of the last fault (0: no valid frame) */
    uint32_t fault_lr;    /* 28 stacked LR (or the caller, for chSysHalt) */
    uint32_t magic;       /* 32 G80_DIAG_MAGIC */
    uint32_t magic_inv;   /* 36 ~G80_DIAG_MAGIC */
} g80_diag_t;

#define G80_DIAG_F_FLASH_FAIL 0x01u /* flash backend failed and stopped writing (W4 latch, B2) */

/* Why the stored settings were repaired or re-initialised in this boot (g80_boot_check(), before USB
 * connects; via_json lists them). Only ever append. */
enum g80_wipe_reason {
    G80_WIPE_NONE = 0,
    G80_WIPE_EE_REPAIRED,  /* eeconfig magic bad, VIA magic + layout byte good: magic rewritten */
    G80_WIPE_VIA_REPAIRED, /* VIA magic bad, eeconfig magic + layout byte good: magic rewritten */
    G80_WIPE_FRST,         /* factory reset (Fn+Backspace / EE_CLR) before this boot: full init */
    G80_WIPE_MAGIC,        /* eeconfig magic and VIA magic or layout byte bad, band not blank: full init */
    G80_WIPE_LAYOUT,       /* eeconfig good, layout byte of another layout: VIA data re-initialised */
    G80_WIPE_WL_FAIL,      /* full init while the flash backend is latched (RAM only this session) */
    G80_WIPE_BLANK,        /* blank band (first boot, or the first boot after flashing): full init */
    G80_WIPE_GARBAGE,      /* the band held no data and a state log this firmware never writes (random
                            * bytes, old code): full init, not counted as a loss */
};

/* Flash backend diagnostic (v1.1.1, RAM only, this boot; g80_wear_leveling.c). Read through VIA id 35
 * page 2 and id 38 (g80_via.c). Separate from g80_diag_t, whose layout is fixed. */
enum g80_wl_op {
    G80_WLOP_NONE = 0,
    G80_WLOP_PRECHECK,     /* a program target line did not read erased */
    G80_WLOP_PROG_STATUS,  /* a page program kept STATUS.ERR set, also after erase + retry */
    G80_WLOP_PROG_VERIFY,  /* a page program did not read back, also after erase + retry */
    G80_WLOP_ERASE_VERIFY, /* a sector not erased after PER, 0xFF page program and PER again */
    G80_WLOP_ST_FULL,      /* (reserved) */
    G80_WLOP_RANGE,        /* a flash operation outside 0xF6C0..0xFF80 refused */
    G80_WLOP_CONSOLIDATE,  /* the consolidation could not complete (state log full) */
};
/* cnt[] */
enum g80_wl_cnt {
    G80_WLC_ERASE = 0,  /* sector erased by PER (E1 holds) */
    G80_WLC_PER_FAIL,   /* a PER that left the sector non-erased (diagnosis B) */
    G80_WLC_OVERWRITE,  /* the 0xFF page program over the non-erased sector erased it: the page
                         * program overwrites (sets bits), it does not AND */
    G80_WLC_RETRY,      /* a page program that verified only at a retry (again, or after an erase if the
                         * page held nothing else) */
};
typedef struct {
    uint8_t  op;     /*  0 enum g80_wl_op of the first latch */
    uint8_t  status; /*  1 FLASH_STATUS after the last flash op */
    uint8_t  ctrl;   /*  2 FLASH_CTRL right after that op */
    uint8_t  probe;  /*  3 single-word program probe: 0 not run, 0x80 | 1 if the word took */
    uint16_t addr;   /*  4 flash address of the latch */
    uint16_t lvd;    /*  6 SYS0_LVDCTRL at the latch */
    uint32_t exp;    /*  8 expected word at addr */
    uint32_t got;    /* 12 word read at addr */
    uint8_t  cnt[4]; /* 16 enum g80_wl_cnt, saturating at 255 */
    uint16_t pmask;  /* 20 probe: other words of the page that changed (bit k = word k) */
    uint16_t rsvd;   /* 22 */
    uint32_t pword;  /* 24 probe: value of the first word that changed */
} g80_wl_diag_t;
extern g80_wl_diag_t g80_wl_diag;

/* Offsets pasted into the fault-path assembly (galaxy80.c), tied to the struct in g80_diag.c. */
#define G80_DIAG_OFF_FAULT_COUNT 17
#define G80_DIAG_OFF_FAULT_PC 24
#define G80_DIAG_OFF_FAULT_LR 28

extern g80_diag_t g80_diag;

/* early_hardware_init_pre only (before clocks and before .data/.bss init: touches nothing but the
 * record). rst = RSTST as read, magic = the word at __ram0_end__-4. Classifies the boot, freezes
 * the previous live copy, re-initialises an invalid record. true = go to the ROM ISP. */
bool g80_diag_boot(uint32_t rst, uint32_t magic);
/* housekeeping: live uptime / USB state, at most once per 1.024 s; RAM only */
void g80_diag_task(void);
/* one more event of kind i (enum g80_diag_cnt), saturating at 255; RAM only */
static inline void g80_diag_count(uint8_t i) {
    if (g80_diag.live.cnt[i] != 0xFFu) {
        g80_diag.live.cnt[i]++;
    }
}
/* announces the cause of the software reset that follows (e.g. G80_RST_FRST) */
static inline void g80_diag_request(uint8_t cause) {
    g80_diag.req = cause;
}
/* a warm reset (watchdog or software flag, and no power-on / external / LVD flag): the ISP keys
 * Esc / P are not honoured. Anything else, RSTST 0 included, counts as cold (fail-safe). */
static inline bool g80_diag_rst_warm(uint32_t rst) {
    return (rst & (G80_RSTF_SW | G80_RSTF_WDT)) && !(rst & (G80_RSTF_POR | G80_RSTF_EXT | G80_RSTF_LVD));
}
