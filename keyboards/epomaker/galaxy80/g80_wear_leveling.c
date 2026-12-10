// Copyright 2022 Nick Brassel (@tzarc), 2026 gitgiovik
// SPDX-License-Identifier: GPL-2.0-or-later
//
// Wear-leveling backing store for the VIA image (WEAR_LEVELING_DRIVER = custom).
// Based on platforms/chibios/drivers/wear_leveling/wear_leveling_efl.c, with these differences:
//  - values are stored complemented: the SN32F240B EFL descriptor does not report
//    FLASH_ATTR_ERASED_IS_ONE, so the stock backend handed erased cells (0xFF) to the
//    wear-leveling layer as log data. That layer expects erased = 0: the log never looked
//    empty and the whole area was erased and rewritten at every boot.
//  - the area is fixed: sectors 991..1022 = 0xF7C0..0xFFBF (config.h). Sector 1023 with the
//    boot flag at 0xFFFC is outside it.
//  - the consolidation is power-fail safe (2026-10-21, "settings sometimes all reset on unplug").
//    QMK's wear_leveling_consolidate_force() erases the whole area (the only consolidated copy and
//    the log) and then rewrites it: a power cut in that ~1.2 s window left a hash mismatch and the
//    boot reset everything to defaults. Here backing_store_erase() only records the request and the
//    consolidation runs sector by sector (below), with 4 auxiliary sectors below the area
//    (G80_WL_AUX_BASE = 0xF6C0, config.h) as copy buffer and state log. A cut at any point boots to
//    the data of main + intact log, never to zeros. QMK core is unchanged.
//  - watchdog feeds: one per erased sector and one every 16 programmed lines. All loops are
//    bounded; a flash controller stuck busy is still caught (no feed inside the busy waits).
//  - the write-log fill level (g80_wl_log_free), taken from the addresses the wear-leveling layer
//    reads during playback and writes afterwards, so that a write which will trigger a
//    consolidation can wait for the write gate (g80_settings.h).
//  - flash primitives (v1.1.1, WL_FAIL regression of 2026-12-10): the EFL driver is not used. The
//    controller is driven directly the way the stock firmware does it: every program is one whole
//    64 B page (CTRL = PG, ADDR = page, 16 x DATA, START), built by read-modify-write of the page,
//    then STATUS.ERR is checked and all 16 words are read back; a mismatch is programmed once more and,
//    on a page that held nothing else (never a log / state / hash page with earlier words, which a
//    failed retry or a cut would lose), once more after an erase. Every erase is read back: a sector that does not read 0xFF after PER gets a 0xFF page
//    program, then one more PER. Nothing relies on PER working (B) or on a one-word program leaving
//    the rest of its page alone (A); which path the chip took is counted in g80_wl_diag (VIA id 35
//    page 2, id 38). Flash ops outside 0xF6C0..0xFFBF are refused (latch, op RANGE).
//  - write latch (W4, v1.1.0): a program is only ever made on an erased line (0xFFFFFFFF, an invariant
//    check: every target area went through a verified erase first) and read back. The first failure (a program that does not verify, a line not erased, a consolidation
//    that can not complete) sets wear_leveling_degraded (QMK patch 0001) and the
//    G80_DIAG_F_FLASH_FAIL flag of the reset record: from then on until the next boot every write,
//    write_bulk and erase is refused at once. Without it QMK restarts its log at the log start after
//    a failed consolidation and the next entries would be AND-merged into the old ones. The cache in
//    RAM keeps the current values for the session; the next boot reads what is stored (old values
//    or, through the recovery below, the consolidation's), never zeros.
//
// Safe consolidation (backing_store_write_bulk(0, cache) right after the deferred erase):
//   state log ST = 32 raw words (2 sectors, erased = 0xFFFFFFFF), one 4 B program each:
//     BEGIN, then per changed logical sector i: COPY(i, crc20), finally PHASE2.
//   0. no recovery pending: erase ST (verified) if it holds anything; main with an invalid hash (blank,
//      0x00 from the flasher, garbage or corrupt area: QMK used zeros as the base) is erased (verified);
//      program BEGIN.
//   1. for each logical sector i (64 B) that differs from the cache: erase scratch SCR[i & 1],
//      program the cache sector into it, program COPY(i, crc of the scratch), then erase main i and
//      program it. The log is untouched and its last entry per byte is the cached value, so
//      main + log == cache at every instant. (Exception: the tail of the write that filled the log,
//      not in the log: those bytes come back new in the sectors already rewritten, old in the
//      others, like a write cut half-way.)
//   2. program PHASE2, erase hash + log (sectors 16..31). QMK then writes the hash; the program of
//      its second word erases ST.
// Boot (backing_store_init, before QMK reads anything), ST active (word 0 == BEGIN and every other word
// erased, a COPY entry or PHASE2; anything else is garbage, cleared by the next consolidation):
//   - FNV(main) == stored hash: cut before the first main erase or after the hash: erase ST.
//   - PHASE2 present: main is final: erase hash + log, program the hash, erase ST.
//   - else phase 1: the last COPY(i) whose scratch matches its crc and differs from main i is
//     copied back to main i (idempotent), then main is trusted: reads of the hash return FNV(main),
//     QMK plays the (still full or still invalid) log over it and consolidates again at once, which
//     continues the procedure (more COPY words). Fewer than 2 free ST words (>= 14 nested power
//     cuts inside one consolidation) -> the old erase-all consolidation (not power-fail safe).
// Format (wear_leveling_erase(): the deferred erase followed by anything else than
//   write_bulk(0)): ST first, then hash + log, then main (a cut leaves the old data or the defaults).
#include <stdbool.h>
#include <hal.h>
#include "fnv.h"
#include "wear_leveling.h"
#include "wear_leveling_internal.h"
#include "g80_diag.h"

void     g80_wdt_kick(void);     /* galaxy80.c: watchdog feed, no-op before the watchdog runs */
uint32_t g80_wl_log_free(void);  /* g80_via.h */

#define G80_SECTOR 64u /* SN32F240B: erase sector = program page = 16 lines of 4 B */
#define G80_WL_BASE 0xF7C0u
#define G80_WL_HASH (G80_WL_BASE + (WEAR_LEVELING_LOGICAL_SIZE)) /* hash + log: sectors 16..31 */
#define G80_SCR (G80_WL_AUX_BASE)                                 /* 2 scratch sectors, stored like main */
#define G80_ST (G80_WL_AUX_BASE + 128u)                           /* 2 state sectors = 32 raw words */
#define G80_ST_WORDS 32u
#define G80_LINES 16u        /* lines per sector */
#define G80_PAGE_LAST 0xFF80u /* last page the backend may touch (0xFFC0.. holds the boot flag) */

#define G80_ST_BEGIN 0x5A17C0DEu
#define G80_ST_PHASE2 0xA5E81F21u
#define G80_ST_COPY 0xC6u /* tag (top byte): COPY(i, crc20) = 0xC6 << 24 | i << 20 | crc20 */

/* FLASH controller (SN32F240B.h SN_FLASH): STATUS.BUSY 0, STATUS.ERR 2; CTRL.PG 0, PER 1, START 6 */
#define G80_FMC_BUSY 0x01u
#define G80_FMC_ERR 0x04u
#define G80_FMC_PG 0x01u
#define G80_FMC_PER 0x02u
#define G80_FMC_START 0x40u

_Static_assert(BACKING_STORE_WRITE_SIZE == 4, "write size = flash line");
_Static_assert(G80_WL_BASE + (WEAR_LEVELING_BACKING_SIZE) == 0xFFC0u, "area must end below the boot-flag sector");
_Static_assert(G80_WL_AUX_BASE + 256u == G80_WL_BASE, "aux sectors just below the area");
_Static_assert((WEAR_LEVELING_LOGICAL_SIZE) == 1024 && (WEAR_LEVELING_BACKING_SIZE) == 2048, "16 data sectors, hash at 1024, 16 hash + log sectors");
_Static_assert(sizeof(g80_wl_diag_t) == 28, "g80_wl_diag: VIA id 35 page 2 layout (via.md)");

/* The write log starts after the consolidated copy and its 8 B hash. */
#define G80_WL_LOG_START ((WEAR_LEVELING_LOGICAL_SIZE) + 8u)
#define G80_RD(a) (*(const volatile uint32_t *)(a))

/* First free log address; the end of the area (= full, a consolidation is due) until the boot
 * playback has seen the real end. */
static uint32_t g80_wl_log_end = (WEAR_LEVELING_BACKING_SIZE);
static bool     g80_wl_erase_pending; /* backing_store_erase() called, not yet resolved */
static bool     g80_wl_trust_main;    /* phase-1 recovery: main is the base, the hash reads are faked */
static uint32_t g80_wl_fake_hash[2];
/* boot: what the band held (g80_boot_check wipe reason): 0 data, G80_WIPE_BLANK (main all erased or
 * all zero: blank, or just flashed), G80_WIPE_GARBAGE (no data and a state log this firmware never
 * writes: random bytes, old code) */
uint8_t       g80_wl_blank;
g80_wl_diag_t g80_wl_diag; /* RAM only, this boot (g80_diag.h) */

uint32_t g80_wl_log_free(void) {
    return (WEAR_LEVELING_BACKING_SIZE) - g80_wl_log_end;
}

/* W4 latch: no flash write until the next boot (see the header). Returns false for the caller. */
static bool g80_wl_fail(void) {
    wear_leveling_degraded = true;
    g80_diag.flags |= G80_DIAG_F_FLASH_FAIL;
    return false;
}

/* latch, recording the first cause (g80_wl_diag) */
static __attribute__((noinline)) bool g80_latch(uint8_t op, uint32_t a, uint32_t exp) {
    if (!g80_wl_diag.op) {
        g80_wl_diag.op   = op;
        g80_wl_diag.addr = a;
        g80_wl_diag.exp  = exp;
        g80_wl_diag.got  = G80_RD(a & 0xFFFCu);
        g80_wl_diag.lvd  = SN_SYS0->LVDCTRL;
    }
    return g80_wl_fail();
}

static void g80_count(uint8_t i) {
    if (g80_wl_diag.cnt[i] != 0xFFu) {
        g80_wl_diag.cnt[i]++;
    }
}

static void g80_fmc_wait(void) {
    /* no watchdog feed: a controller stuck busy is caught by the watchdog */
    while (SN_FLASH->STATUS & G80_FMC_BUSY) {
    }
}

/* One controller operation, the sequence of the stock firmware and of the EFL driver: clear ERR
 * (written 0, as the driver does), CTRL = PG or PER, ADDR = page, then for a program n x DATA
 * (img == NULL: 0xFFFFFFFF), START, wait. Refused outside 0xF6C0..0xFF80 (64-aligned): latch RANGE.
 * -> STATUS after the operation (recorded with CTRL in g80_wl_diag). */
static __attribute__((noinline)) uint32_t g80_fmc(uint32_t ctrl, uint32_t a, const uint32_t *img, uint32_t n) {
    if ((a & (G80_SECTOR - 1u)) || a < G80_WL_AUX_BASE || a > G80_PAGE_LAST) {
        g80_latch(G80_WLOP_RANGE, a, 0);
        return G80_FMC_ERR;
    }
    SN_FLASH->STATUS &= ~G80_FMC_ERR;
    SN_FLASH->CTRL = ctrl;
    SN_FLASH->ADDR = a;
    g80_fmc_wait();
    for (uint32_t k = 0; k < n; ++k) {
        SN_FLASH->DATA = img ? img[k] : 0xFFFFFFFFu;
        g80_fmc_wait();
    }
    SN_FLASH->CTRL |= G80_FMC_START;
    g80_fmc_wait();
    uint32_t st        = SN_FLASH->STATUS;
    g80_wl_diag.status = st;
    g80_wl_diag.ctrl   = SN_FLASH->CTRL;
    SN_FLASH->CTRL     = 0;
    return st;
}

/* first line k of the sector at a with a[k] != (src ? src[k] : 0) ^ x; 16 = all equal
 * (src NULL, x ~0: the sector reads erased) */
static __attribute__((noinline)) uint32_t g80_diff(uint32_t a, const uint32_t *src, uint32_t x) {
    uint32_t k = 0;
    for (; k < G80_LINES; ++k) {
        if (G80_RD(a + 4u * k) != ((src ? src[k] : 0) ^ x)) {
            break;
        }
    }
    return k;
}

/* sector at a == src ^ x */
static bool g80_eq(uint32_t a, const uint32_t *src, uint32_t x) {
    return g80_diff(a, src, x) == G80_LINES;
}

/* one whole page, ERR checked and read back */
static bool g80_pg16(uint32_t base, const uint32_t *img) {
    return !(g80_fmc(G80_FMC_PG, base, img, G80_LINES) & G80_FMC_ERR) && g80_eq(base, img, 0);
}

/* n sectors from a, erased and read back, one watchdog feed per sector. A sector already erased is
 * skipped; one that does not read erased after PER gets a page program of 0xFF, then one more PER.
 * Still not erased: latch (ERASE_VERIFY). */
static __attribute__((noinline)) bool g80_erase(uint32_t a, uint32_t n) {
    for (; n; --n, a += G80_SECTOR) {
        g80_wdt_kick();
        uint32_t s = 0; /* steps: 1 PER, 2 page program of 0xFF, 3 PER again */
        for (uint32_t k; (k = g80_diff(a, NULL, ~0u)) < G80_LINES; ++s) {
            if (s == 3u) {
                return g80_latch(G80_WLOP_ERASE_VERIFY, a + 4u * k, ~0u);
            }
            if (s == 1u) {
                g80_count(G80_WLC_PER_FAIL);
            }
            g80_fmc(s == 1u ? G80_FMC_PG : G80_FMC_PER, a, NULL, s == 1u ? G80_LINES : 0);
        }
        if (s) {
            g80_count(s == 2u ? G80_WLC_OVERWRITE : G80_WLC_ERASE);
        }
    }
    return true;
}

/* page program + read back; a mismatch: program once more, and only on a page that read erased before
 * (fresh: nothing else in it) erase (verified) and program again, then latch. A page holding earlier words
 * (a log page with its entries, a state page with BEGIN / COPY, the hash page) is never erased here: a
 * retry that fails, or a power cut between the erase and the program, would lose them. */
static bool g80_page_write(uint32_t base, const uint32_t *img, bool fresh) {
    /* (a RANGE refusal fails the same way, every retry refused again) */
    if (g80_pg16(base, img)) {
        return true;
    }
    if (g80_pg16(base, img) || (fresh && g80_erase(base, 1) && g80_pg16(base, img))) {
        g80_count(G80_WLC_RETRY);
        return true;
    }
    uint32_t k = g80_diff(base, img, 0);
    return g80_latch((SN_FLASH->STATUS & G80_FMC_ERR) ? G80_WLOP_PROG_STATUS : G80_WLOP_PROG_VERIFY, base + 4u * (k & 15u), img[k & 15u]);
}

/* n lines src[k] ^ x at a (x = ~0: logical -> stored complement), by read-modify-write of whole
 * pages. Each target line must read erased (an invariant: every area written went through a verified
 * erase; else latch PRECHECK). One feed per page. */
static __attribute__((noinline)) bool g80_prog(uint32_t a, const uint32_t *src, uint32_t n, uint32_t x) {
    while (n) {
        const uint32_t base = a & ~(G80_SECTOR - 1u);
        uint32_t       img[G80_LINES];
        uint32_t       all = 0xFFFFFFFFu;
        g80_wdt_kick();
        for (uint32_t k = 0; k < G80_LINES; ++k) {
            img[k] = G80_RD(base + 4u * k);
            all &= img[k];
        }
        do {
            uint32_t k = (a >> 2) & (G80_LINES - 1u);
            uint32_t v = *src++ ^ x;
            if (img[k] != 0xFFFFFFFFu) {
                return g80_latch(G80_WLOP_PRECHECK, a, v);
            }
            img[k] = v;
            a += 4u;
            --n;
        } while (n && (a & (G80_SECTOR - 1u)));
        if (!g80_page_write(base, img, all == 0xFFFFFFFFu)) {
            return false;
        }
    }
    return true;
}

/* One-shot probe (first consolidation of a boot, on the scratch sector it has just erased): a
 * program with a single DATA word. The other 15 words staying erased = the controller programs only
 * what was written (P1); words that changed (mask, first value) = it writes the whole page from its
 * buffer (diagnosis A). The sector is erased again afterwards. */
static bool g80_probe(uint32_t a) {
    static const uint32_t pw = 0x6B5A0F3Cu;
    if (g80_wl_diag.probe) {
        return true;
    }
    g80_fmc(G80_FMC_PG, a, &pw, 1);
    g80_wl_diag.probe = 0x80u | (G80_RD(a) == pw);
    for (uint32_t k = 1; k < G80_LINES; ++k) {
        uint32_t w = G80_RD(a + 4u * k);
        if (w != 0xFFFFFFFFu) {
            if (!g80_wl_diag.pmask) {
                g80_wl_diag.pword = w;
            }
            g80_wl_diag.pmask |= 1u << k;
        }
    }
    return g80_erase(a, 1);
}

/* FNV-1a over the logical bytes of n stored lines */
static __attribute__((noinline)) uint64_t g80_fnv(uint32_t a, uint32_t n, uint64_t h) {
    for (; n; --n, a += 4u) {
        uint32_t v = ~G80_RD(a);
        h          = fnv_64a_buf(&v, 4, h);
    }
    return h;
}

static uint64_t g80_main_fnv(void) {
    return g80_fnv(G80_WL_BASE, (WEAR_LEVELING_LOGICAL_SIZE) / 4u, FNV1A_64_INIT);
}

/* h == the stored hash of the consolidated data */
static bool g80_hash_ok(uint64_t h) {
    return ~(uint32_t)h == G80_RD(G80_WL_HASH) && ~(uint32_t)(h >> 32) == G80_RD(G80_WL_HASH + 4u);
}

/* COPY word of logical sector i: crc over its scratch sector, seeded with i */
static uint32_t g80_copy_word(uint32_t i) {
    return G80_ST_COPY << 24 | i << 20 | ((uint32_t)g80_fnv(G80_SCR + 64u * (i & 1u), G80_LINES, FNV1A_64_INIT ^ i) & 0xFFFFFu);
}

/* next state word: after the last programmed one (0 = the state log is erased) */
static uint32_t g80_st_next(void) {
    uint32_t n = 0;
    for (uint32_t k = 0; k < G80_ST_WORDS; ++k) {
        if (G80_RD(G80_ST + 4u * k) != 0xFFFFFFFFu) {
            n = k + 1;
        }
    }
    return n;
}

/* the state log: 1 = an interrupted consolidation (word 0 BEGIN, every other word erased, a COPY
 * entry or PHASE2, or one of them torn by a cut: a torn program clears only some of the bits it was
 * clearing, so the word keeps every 1-bit of its target: the COPY tag bits or all of PHASE2),
 * 0 = erased, 2 = anything else (garbage, a torn erase, the flasher's 0x00) */
static uint32_t g80_st_state(void) {
    uint32_t r = 0;
    for (uint32_t k = 0; k < G80_ST_WORDS; ++k) {
        uint32_t w = G80_RD(G80_ST + 4u * k);
        if (w == 0xFFFFFFFFu) {
            continue;
        }
        if (k ? !r || ((w & G80_ST_PHASE2) != G80_ST_PHASE2 && (w >> 24 & G80_ST_COPY) != G80_ST_COPY) : w != G80_ST_BEGIN) {
            return 2u;
        }
        r = 1u;
    }
    return r;
}

/* appends w; false when fewer than `need` words are free */
static bool g80_st_add(uint32_t w, uint32_t need) {
    uint32_t k = g80_st_next();
    return k + need <= G80_ST_WORDS && g80_prog(G80_ST + 4u * k, &w, 1, 0);
}

static bool g80_st_clear(void) {
    g80_wl_trust_main = false;
    return g80_erase(G80_ST, 2);
}

/* the plain erase (format, fallback): state first, then hash + log, then main */
static bool g80_erase_all(void) {
    g80_wl_erase_pending = false;
    g80_wl_log_end       = G80_WL_LOG_START;
    return g80_st_clear() && g80_erase(G80_WL_HASH, 16) && g80_erase(G80_WL_BASE, 16);
}

/* the deferred erase + write_bulk(0, cache): sector by sector, see the header. A false return
 * (a flash operation that does not verify, or the state log is full) leaves the old log in place and
 * latches (backing_store_write_bulk): nothing more is written until the next boot, whose phase-1
 * recovery completes the consolidation. Only on a flash error; no stored data is lost. */
static bool g80_consolidate(const uint32_t *v) {
    g80_wl_erase_pending = false;
    if (!g80_wl_trust_main) {
        /* erased and verified before BEGIN: a state log or a main holding the flasher's 0x00 or
         * garbage is cleared here (g80_erase skips the sectors already erased) */
        if (!g80_st_clear() || (!g80_hash_ok(g80_main_fnv()) && !g80_erase(G80_WL_BASE, 16)) || !g80_st_add(G80_ST_BEGIN, 2)) {
            return false;
        }
    }
    for (uint32_t i = 0; i < (WEAR_LEVELING_LOGICAL_SIZE) / 64u; ++i) {
        const uint32_t *s    = v + i * G80_LINES;
        const uint32_t  main = G80_WL_BASE + 64u * i;
        const uint32_t  scr  = G80_SCR + 64u * (i & 1u);
        if (g80_eq(main, s, ~0u)) {
            continue;
        }
        if (!g80_erase(scr, 1) || !g80_probe(scr) || !g80_prog(scr, s, G80_LINES, ~0u)) {
            return false;
        }
        if (!g80_st_add(g80_copy_word(i), 2)) {
            /* state log exhausted (>= 14 nested power cuts): the erase-all consolidation */
            return g80_erase_all() && g80_prog(G80_WL_BASE, v, (WEAR_LEVELING_LOGICAL_SIZE) / 4u, ~0u);
        }
        if (!g80_erase(main, 1) || !g80_prog(main, s, G80_LINES, ~0u)) {
            return false;
        }
    }
    if (!g80_st_add(G80_ST_PHASE2, 1)) {
        return false;
    }
    g80_wl_log_end = G80_WL_LOG_START;
    return g80_erase(G80_WL_HASH, 16);
}

/* boot recovery of an interrupted consolidation, before QMK reads the area */
static void g80_recover(void) {
    if (g80_st_state() != 1u) {
        return; /* erased, a torn state erase or garbage: cleared by the next consolidation */
    }
    backing_store_unlock();
    uint64_t h    = g80_main_fnv();
    uint32_t last = 0;
    if (!g80_hash_ok(h)) {
        bool ph2 = false;
        for (uint32_t k = 1; k < G80_ST_WORDS; ++k) {
            uint32_t w = G80_RD(G80_ST + 4u * k);
            ph2 |= w == G80_ST_PHASE2;
            if (w >> 24 == G80_ST_COPY) {
                last = w;
            }
        }
        bool trust = true;
        if (ph2) {
            /* main is final: finish phase 2. If the hash does not program (latched), main is still
             * trusted below with its hash faked and the state is kept: retried at the next boot. */
            uint32_t hw[2] = {(uint32_t)h, (uint32_t)(h >> 32)};
            trust          = !(g80_erase(G80_WL_HASH, 16) && g80_prog(G80_WL_HASH, hw, 2, ~0u));
        } else {
            /* phase 1: complete the sector cut while main i was being erased / programmed */
            uint32_t        i    = last >> 20 & 15u;
            uint32_t        main = G80_WL_BASE + 64u * i;
            const uint32_t *scr  = (const uint32_t *)(G80_SCR + 64u * (i & 1u));
            if (last && g80_copy_word(i) == last && !g80_eq(main, scr, 0) && g80_erase(main, 1)) {
                g80_prog(main, scr, G80_LINES, 0);
            }
            h = g80_main_fnv();
        }
        last = trust;
        if (trust) {
            g80_wl_fake_hash[0] = (uint32_t)h;
            g80_wl_fake_hash[1] = (uint32_t)(h >> 32);
            g80_wl_trust_main   = true;
        }
    }
    if (!last) {
        g80_st_clear(); /* (never after a latch: a latch above leaves trust, so last, set) */
    }
    backing_store_lock();
}

bool backing_store_init(void) {
    backing_store_lock();
    /* main all erased or all zero (blank, or the .bin's 0x00 padding after a flash): tells the boot
     * check's first-boot initialisation from a real loss of data (g80_boot_check, wipe reason) */
    uint32_t a = G80_WL_BASE;
    while (a < G80_WL_HASH && G80_RD(a) + 1u <= 1u) {
        a += 4u;
    }
    g80_wl_blank = a == G80_WL_HASH ? G80_WIPE_BLANK : g80_st_state() == 2u ? G80_WIPE_GARBAGE : 0;
    g80_recover();
    return true;
}

/* the controller needs no unlock on this chip (eflStart only cleared CTRL, which g80_fmc sets for
 * every operation and clears after it) */
bool backing_store_unlock(void) {
    return true;
}

/* Deferred: the next call tells a consolidation (write_bulk(0)) from a format (anything else).
 * Refused while latched (W4). */
bool backing_store_erase(void) {
    if (wear_leveling_degraded) {
        return false;
    }
    g80_wl_erase_pending = true;
    return true;
}

bool backing_store_write(uint32_t address, backing_store_int_t value) {
    if (wear_leveling_degraded) {
        return false; /* W4 latch: until the next boot */
    }
    if (g80_wl_erase_pending && !g80_erase_all()) {
        return false;
    }
    if (address >= (WEAR_LEVELING_BACKING_SIZE)) {
        return false;
    }
    if (address >= G80_WL_LOG_START) {
        g80_wl_log_end = address + BACKING_STORE_WRITE_SIZE;
    }
    bool ok = g80_prog(G80_WL_BASE + address, &value, 1, ~0u);
    /* second hash word after a safe consolidation: done, clear the state */
    if (ok && address == (WEAR_LEVELING_LOGICAL_SIZE) + 4u && G80_RD(G80_ST) == G80_ST_BEGIN) {
        ok = g80_st_clear();
    }
    return ok;
}

bool backing_store_write_bulk(uint32_t address, backing_store_int_t *values, size_t item_count) {
    if (wear_leveling_degraded) {
        return false; /* W4 latch: until the next boot */
    }
    if (address == 0 && g80_wl_erase_pending) {
        return g80_consolidate(values) || g80_latch(G80_WLOP_CONSOLIDATE, 0, 0);
    }
    for (size_t i = 0; i < item_count; ++i) {
        if (!backing_store_write(address + (i * BACKING_STORE_WRITE_SIZE), values[i])) {
            return false;
        }
    }
    return true;
}

bool backing_store_lock(void) {
    if (g80_wl_erase_pending) {
        g80_erase_all(); /* wear_leveling_erase(): format (a failure latches) */
    }
    return true;
}

bool backing_store_read(uint32_t address, backing_store_int_t *value) {
    if (address >= (WEAR_LEVELING_BACKING_SIZE)) {
        *value = 0;
        return false;
    }
    uint32_t v = ~G80_RD(G80_WL_BASE + address);
    if (g80_wl_trust_main && (address & ~4u) == (WEAR_LEVELING_LOGICAL_SIZE)) {
        v = g80_wl_fake_hash[(address >> 2) & 1u];
    }
    /* playback reads the log in order and stops at the first empty entry: the last log read
     * gives the end */
    if (address >= G80_WL_LOG_START) {
        g80_wl_log_end = v ? address + BACKING_STORE_WRITE_SIZE : address;
    }
    *value = v;
    return true;
}
