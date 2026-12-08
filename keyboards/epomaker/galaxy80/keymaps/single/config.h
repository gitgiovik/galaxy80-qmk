// Copyright 2026 gitgiovik
// SPDX-License-Identifier: GPL-2.0-or-later
#pragma once

/* Distinguish the wired-only build from the tri-mode image in the host's device list. VIA still
 * matches on VID/PID (4758:0080), so the JSON needs no change. info_config.h already defined it
 * from keyboard.json (it is included first), so take it over. */
#undef PRODUCT
#define PRODUCT "Galaxy80 QMK (single mode)"

/* Home-row mods for MT()/LT() keys assigned from VIA ("Any"). Both options only act on tap-hold
 * keys, so they are inert while the keymap has none:
 *  - Chordal Hold: a tap-hold key becomes a hold only together with a key of the other hand
 *    (hand map: chordal_hold_handedness() in g80_fn.c);
 *  - Flow Tap: a tap-hold key pressed within FLOW_TAP_TERM ms of the previous key is a tap, so fast
 *    typing on a home-row mod does not misfire. */
#define CHORDAL_HOLD
#define FLOW_TAP_TERM 150
