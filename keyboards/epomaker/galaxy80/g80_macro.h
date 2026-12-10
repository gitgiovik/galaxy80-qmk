// Copyright 2026 gitgiovik
// SPDX-License-Identifier: GPL-2.0-or-later
#pragma once

#include <stdint.h>

/* VIA dynamic macro player (QK_MACRO_0..15) that feeds the watchdog (F-2): same lookup and player as QMK's
 * dynamic_keymap_macro_send(), but every SS_DELAY waits in 10 ms steps with a feed between them
 * and is capped at G80_MACRO_DELAY_MAX ms (rounded up to 10 ms). */
#define G80_MACRO_DELAY_MAX 10000u
#define G80_MACRO_DELAY_STEP 10u
void g80_macro_send(uint8_t id);
