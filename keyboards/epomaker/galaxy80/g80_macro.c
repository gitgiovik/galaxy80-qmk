// Copyright 2026 gitgiovik
// SPDX-License-Identifier: GPL-2.0-or-later
//
// VIA dynamic macro player (g80_macro.h). QMK plays a macro inside one key event with
// wait_ms(SS_DELAY) in one piece: a macro with long delays starves the watchdog (F-2: ~8 s of
// SS_DELAY = watchdog reset). Same lookup as dynamic_keymap_macro_send() (quantum/dynamic_keymap.c)
// and the same player, QMK's send_string_with_delay_impl(), but fed by g80_mac_next(): it feeds the
// watchdog for every byte and runs every SS_DELAY itself, in 10 ms steps with a feed after each,
// capped at G80_MACRO_DELAY_MAX ms; QMK's player then sees a delay with no digits (0 ms). Bounded:
// the offset only grows and stops at the end of the macro buffer.

#include "galaxy80.h"

#if defined(VIA_ENABLE) && defined(DYNAMIC_KEYMAP_ENABLE)
#    include "g80_macro.h"
#    include "dynamic_keymap.h"
#    include "send_string.h"

#    ifndef DYNAMIC_KEYMAP_MACRO_DELAY
#        define DYNAMIC_KEYMAP_MACRO_DELAY TAP_CODE_DELAY
#    endif

typedef struct {
    uint16_t off;  /* next byte of the macro buffer */
    uint8_t  st;   /* parser state: 0 text, 1 after SS_QMK_PREFIX, 2 keycode byte, 3 pend next */
    uint8_t  pend; /* the byte that ended a delay (QMK consumes it as the delay terminator) */
} g80_mac_t;

/* next macro byte; 0 past the end of the buffer (the offset then stops growing) */
static uint8_t g80_mac_get(g80_mac_t *s) {
    uint8_t b = 0;
    if (s->off < dynamic_keymap_macro_get_buffer_size()) {
        dynamic_keymap_macro_get_buffer(s->off, 1, &b);
        s->off++;
    }
    return b;
}

static char g80_mac_next(void *arg) {
    g80_mac_t *s = arg;
    g80_wdt_kick();
    if (s->st == 3) {
        s->st = 0;
        return (char)s->pend;
    }
    const uint8_t c  = g80_mac_get(s);
    const uint8_t st = s->st;
    s->st            = 0;
    if (st == 0) {
        if (c == SS_QMK_PREFIX) {
            s->st = 1;
        }
    } else if (st == 1) {
        if (c == SS_DELAY_CODE) {
            uint32_t ms = 0;
            uint8_t  d;
            while ((d = g80_mac_get(s)) >= '0' && d <= '9') {
                if (ms < G80_MACRO_DELAY_MAX) {
                    ms = ms * 10u + (uint32_t)(d - '0');
                }
            }
            if (ms > G80_MACRO_DELAY_MAX) {
                ms = G80_MACRO_DELAY_MAX;
            }
            while (ms) { /* 10 ms steps (the last one rounded up), one feed each */
                wait_ms(G80_MACRO_DELAY_STEP);
                g80_wdt_kick();
                ms = ms > G80_MACRO_DELAY_STEP ? ms - G80_MACRO_DELAY_STEP : 0;
            }
            s->pend = d;
            s->st   = 3;
        } else if ((uint8_t)(c - SS_TAP_CODE) <= SS_UP_CODE - SS_TAP_CODE) {
            s->st = 2; /* tap / down / up: the keycode byte follows */
        }
    }
    return (char)c;
}

/* noinline: its own entry for the static watchdog audit (S4-WDT-sites) */
__attribute__((noinline)) void g80_macro_send(uint8_t id) {
    const uint16_t end = dynamic_keymap_macro_get_buffer_size();
    g80_mac_t      s   = {.off = (uint16_t)(end - 1u)};
    if (id >= DYNAMIC_KEYMAP_MACRO_COUNT || g80_mac_get(&s) != 0) {
        return; /* last byte not 0: a buffer write was cut short, play nothing (as QMK) */
    }
    s.off = 0;
    while (id) { /* skip id macros (NUL-terminated) */
        if (s.off >= end) {
            return;
        }
        if (g80_mac_get(&s) == 0) {
            id--;
        }
    }
    send_string_with_delay_impl(g80_mac_next, &s, DYNAMIC_KEYMAP_MACRO_DELAY);
}
#endif
