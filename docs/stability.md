# Stability: how settings are saved

Writing the chip's flash stalls the processor for a while (erasing and programming take milliseconds, a clean-up of
the whole settings band much longer), and the same processor scans the keys and drives the LEDs from an interrupt.
A flash write in the wrong moment can therefore freeze the LEDs or lose a keystroke. The firmware is organised so
that this does not happen, even when VIA sends many requests in a row. Everything in this page applies to the
`via` image; the other images never write flash. Status: emulator-tested only (the VIA stress suite);
checklist items H-V1 and H-V2 are the hardware check.

## Where the data lives

* The flash band **0xF7C0 to 0xFFBF** (2 KiB) holds a wear-leveling log with a 1 KiB logical EEPROM: the QMK/VIA
  settings, the VIA keymaps (3 layers) and macros, the Galaxy80 settings words and the per-key colour table.
* The four sectors just below it, **0xF6C0 to 0xF7BF** (256 B), belong to the same driver: two copy buffers and a small
  state log that make the clean-up of the band safe against power cuts (see [Power cuts](#power-cuts-and-unplugging)).
* Nothing else is ever erased or programmed. The boot flag at 0xFFFC and the chip's option area are never touched, and the
  linker refuses an image whose code would reach 0xF6C0.
* The backing store is the project's own driver (`g80_wear_leveling.c`): it stores values complemented, because the
  chip's flash reads as 0xFF when erased, and that way a fresh band is recognised as empty. The stock QMK backend
  erased and rewrote the whole band at every boot.
* The first byte of the custom block is a layout version. If a new firmware has another layout, VIA data is reset at the
  first boot instead of being misread.

## The save model in one paragraph

**Settings and lighting save automatically about one second after your last change. Key colours save only when you
press Apply. Keymap and macro writes from VIA are queued and written while you are not typing. Unplug only after the
magenta blink of side-bar LED 5 has stopped and, after an Apply, after the green flash.**

## Settings (Fn toggles, VIA menu, lighting)

* A change only marks the settings "dirty" in RAM. Nothing is written in the key event or inside the USB handler.
* The write becomes due **1 s after the last change** (`G80_SAVE_DELAY_MS`), or **30 s after the first unsaved change** (a slider
  dragged for minutes is still saved), and never sooner than 1 s after the previous settings write (`G80_SAVE_MIN_INTERVAL_MS`;
  a VIA slider drag costs at most one small write per second). A value toggled back to what is stored is not written at all.
  Until 2026-10-21 both were 3 s: an unplug up to ~3.25 s after a change lost it.
* A due write starts at the first moment the **write gate** is open.

## The write gate

A settings save, an Apply, and a VIA write that would clean up the log start only while:

* no key is down and no key event has happened for 250 ms (a key held without any change for 10 minutes stops
  counting, so an object resting on a key cannot block saving forever),
* nothing is queued or in flight on the radio link,
* the battery is not critical.

Otherwise the write waits and is retried. The write keeps feeding the watchdog.

## Per-key colours: Apply and Discard

* Painting (from the on-board editor, from VIA, the brush, the bar gradient, Reset Key Colors) changes **only RAM**
  and marks the colours **unsaved**.
* **Apply** (Fn+Enter inside the editor, or the VIA button) writes the table and the effect once, behind the gate.
  **Discard** (Fn+Delete inside the editor, or the VIA button) reloads the stored table, no flash write.
* Leaving the editor, also by its 2-minute idle timeout, does not save. Unsaved colours are shown by the slow magenta
  blink of side-bar LED 5.
* A replug, reset or power cut with unsaved colours loses them. This is by design.

## VIA keymap and macro writes

* VIA sends one request and waits for the answer. The firmware's USB handler does no flash work at all. Keymap
  and macro writes are copied and executed from the main loop in bounded steps; **the answer is sent when the write is
  done**, so VIA never shows something as saved before it is.
* A step that will fill the log, and so force a clean-up (the consolidation: the changed 64-byte sectors of the 1 KiB
  are rewritten one by one, then the log is erased), waits for the write gate, so it does not run while you type.
* A request that arrives while a deferred write is still open (a host that does not wait for answers) is answered
  "unhandled" and ignored.
* The per-loop volume of VIA packets is bounded by the small receive queue (2 packets).

## Critical battery

When the radio module reports a critical battery, **no flash write starts**: not the settings, not Apply, not a VIA keymap write
that cleans up the log, and the factory reset is refused. Everything waits in RAM until the battery recovers or a charger
is connected. Deep sleep with a pending save is still allowed in that case (the save stays in RAM).

## Factory reset

Fn+Backspace held for 3 s (or a key with `EE_CLR` from VIA, held the same way) shows 7 white flashes, then invalidates the
stored data and restarts. The keys must stay physically down through the hold **and** the flashes (about 4.6 s in all;
the key that started it and, if it was down then, Fn): letting go at any point cancels with red flashes and nothing is
written, so a key that only looks held to the PC (a lost release) can never wipe the settings. The flashes are shown also
when the LEDs were dark (lights-off timeout, PC gone). On the next boot everything is re-created with the defaults, all of
it before USB connects (see below). It is refused on a critical battery, also if the report arrives during the flashes.

## Boot check of the stored data (v1.1.0)

Right after the EEPROM driver has read the band and **before USB connects**, `g80_boot_check()` (g80_settings.c) looks at
three markers: the QMK settings magic (bytes 0..1), the VIA magic (37..39) and the layout byte (41).

* All good: nothing is written (the normal boot).
* One magic bad while the other magic and the layout byte are good: only that magic is rewritten (a damaged log entry or
  a bit error must not reset every setting).
* QMK settings good, another layout byte: the VIA data are re-created (keymaps, macros, colours), the QMK settings kept.
* Anything else (factory reset, a blank band after flashing, a band that could not be read): the full re-initialisation.

All the flash work of a re-initialisation (about 110 erases and 1400 writes) is therefore over before the PC starts to
enumerate the keyboard; before v1.1.0 it ran with USB already connected and could make the enumeration fail. The reason is
kept in the reset record (VIA id 35, byte 18: 1 settings magic repaired, 2 VIA magic repaired, 3 factory reset, 4 data
lost, 5 other layout, 6 flash failure, 7 blank band, 8 band of garbage); a "data lost" or "flash failure" re-initialisation also counts in
the persistent reset counter (cause 9 = wipe).

If the flash itself fails (a write that does not read back, a consolidation that cannot finish), the keyboard keeps the
data it read at boot in RAM, stops writing until the next restart (reset record flag 0x01) and the next boot reads what is
on the flash; it never falls back to the defaults because of it. QMK's own code would have zeroed everything: patch 0001
in `tools/patches/qmk` changes that ([building.md](building.md)).

That latch is not silent (v1.1.0): while it is set, **side-bar LED 5 blinks red slowly** (1 s on, 1 s off, over the
magenta "unsaved" blink and the layer colour, also with "Status Indicators" off) and the read-only VIA value 36 "Save
pending" reads **2** ("flash write failed") instead of 0 / 1. Everything changed in that session lives in RAM only and is
lost at the next restart, so: unplug and replug the keyboard, then restore the settings from a backup
([backup.md](backup.md); the backup tool refuses to restore into a latched keyboard and marks a dump taken then
`"persisted": false`). The latch does not keep the keyboard awake: the deep-sleep / LED-off gate looks at the pending
saves only (`g80_save_pending()`), and the latch discards them, so a latched keyboard on battery still sleeps.

### Flash primitives (v1.1.1, after the v1.1.0 "flash failure at every boot")

v1.1.0 latched at the first boot after flashing on real hardware (record: wipe 6, flags 0x01, VIA 36 = 2) while the
emulator passed. It relied on two flash behaviours nobody had checked on this chip: an erase (PER) leaves a sector at
0xFF (E1), and a program of one word leaves the other 15 words of its 64-byte page alone (P1). Its first consolidation
always runs on the band the flasher left (all 0x00), and any departure from E1 or P1 there latches. Which one fails is
not known (research/qmk/17-stability-audit/wlfail-verdict.md), so v1.1.1 depends on neither:

* The ChibiOS flash driver is no longer used. `g80_wear_leveling.c` drives the controller the way the stock firmware
  does: every program is a whole 64-byte page (CTRL = PG, ADDR = page, 16 DATA words, START), built by reading the page
  and changing the words to write; then STATUS.ERR is checked and all 16 words are read back. A mismatch is programmed
  once more and, only on a page that held nothing else, once more after an erase (a log, state-log or hash page with
  earlier words is never erased to retry: a failed retry or a cut would lose those words).
* Every erase is read back. A sector already at 0xFF is not erased again; one that does not read 0xFF after PER gets a
  page program of 0xFF and, if that does not do it either, one more PER. Only then does it latch.
* Flash operations outside 0xF6C0..0xFF80 (page addresses) are refused (latch, op 6); the boot-flag sector 0xFFC0 is
  never touched.
* A band that is all 0x00 or all 0xFF reads as "blank" (wipe 7); a state log this firmware never writes (random
  bytes, the flasher's zeros) is not taken as a cut consolidation and is erased (verified) by the next one; with no
  valid data the reason is 8 (garbage). Neither is counted as a loss.
* What happened is kept in RAM in `g80_wl_diag` (28 bytes, this boot only), read with VIA value id 38 or id 35 page 2
  ([via.md](via.md)), shown as "Flash check" in the VIA menu: byte 0 the operation of the first latch (0 none,
  1 target not erased, 2 program error flag, 3 program read-back, 4 erase read-back, 6 address out of range,
  7 consolidation), 1 FLASH STATUS and 2 CTRL after the last operation, 3 the probe result, 4..5 the latch address,
  6..7 SYS0 LVDCTRL, 8..11 the expected word, 12..15 the word read, 16..19 counters (PER that erased, PER that did
  not, 0xFF page programs that erased a sector, page programs that verified only after the retry), 20..21 / 24..27
  the probe mask and the first changed word.
* The probe: the first consolidation of a boot programs a single DATA word into the scratch sector it has just
  erased, records whether the other 15 words changed (they do if the controller writes the whole page from its
  buffer), then erases the sector again. After the first boot on a freshly flashed band the counters and the probe
  answer which model the chip follows: PER works and the probe mask is non-zero = the page model (diagnosis A); PER
  failing while the 0xFF page program erases = diagnosis B.

The emulator models both (tests/emulator/g80emu.py, `G80_FMC`: programs `and_words` / `page_stale` /
`page_overwrite`, erase `ff` / `noop` / `zero` / `noop_if_lvden`; default `page_stale:ff`) and
`tools/dev/g80_check.sh` runs the flash-writing suites under five of them. suite_wlf.py WLF-1 boots the released
v1.1.0 .bin and reproduces the hardware record under both diagnoses.

## Diagnostica

After an unexplained restart, plug the keyboard in again and read **Galaxy80 > Keyboard > Ultimo reset** in VIA, or the
full record with value id 35 ([via.md](via.md)). It lives in RAM that no restart clears, so it answers until the cable is
pulled.

| Cause | Meaning |
|---|---|
| Power-on | the cable was plugged in (or the PC lost power to the port). Normal after a replug |
| Reset pin | should never appear on this board |
| Watchdog | the main loop or the USB suspend loop hung and the hardware watchdog restarted the keyboard |
| Software reboot | `QK_REBOOT` or an internal restart |
| Crash (fault) | the firmware hit a CPU fault and restarted itself; the faulting address is in the record (bytes 24..31) |
| Bootloader | a jump to the ISP |
| Low voltage | the supply dipped below the detector level: a bad cable, a hub or a port that browns out |
| Factory reset | Fn+Backspace or `EE_CLR` |
| Settings wiped | the stored data was found invalid at boot and re-created (byte 18 tells why) |

Record layout (page 0 = bytes 0..28): 0 cause; 1 last USB state (5 = suspended, +0x80 = PHY off); 2..5 counters (USB
suspends, forced wake-ups, USB restarts, stuck-endpoint recoveries); 6..7 uptime in units of 1.024 s; 8..15 the same for
the previous boot; 16 raw reset flags; 17 faults in this power session; 18 settings repair reason (1 settings magic
repaired, 2 VIA magic repaired, 3 factory reset, 4 data lost, 5 other layout, 6 flash failure, 7 blank band, 8 band of
garbage); 19 flags
(0x01 = flash writes stopped); 21 start-up stage; 22..23 boots since the record was created; 24..27 address of the
last fault; 28 its caller. Page 1 adds bytes 32..39 (record check words) and the persistent counter of abnormal restarts
(bits 16..23 of the settings word) with the cause of the last one (bits 24..27); this one survives unplugging.

Reading it: Watchdog or Crash with an uptime of hours and a Settings wiped after replug points at the firmware; Low
voltage, or Power-on without you having replugged, points at the cable, hub or port. A restart counter that keeps rising
while nothing visible happens means short stalls: keep the record (copy it with the backup tool) and report it.

**Windows side.** When the keyboard "crashes" and keys stay stuck, open Event Viewer > Windows Logs > System (or
Applications and Services Logs > Microsoft > Windows > Kernel-PnP > Configuration) and look for the event time: a
Kernel-PnP "device started / removed" or a USB "device not responding" event for VID 4758 PID 0080 near that time means the PC
saw the keyboard disconnect (the firmware re-connects itself on a USB hang, [recovery.md](recovery.md)); no event
at all means the PC thinks the keyboard was fine, so look at the cable and port first. Compare with a different
cable and a port directly on the motherboard, without a hub.

## Power cuts and unplugging

When the log is full, the driver consolidates: the current 1 KiB is written back as the new base copy and the log is
erased. QMK's own procedure erases the whole band first and rewrites it afterwards, so an unplug in that window (more
than a second, and it ran right after an Apply or a settings save that filled the log, which is when people unplug)
left no valid copy: the next boot reset **everything** to the defaults, VIA keymaps and macros included. That was the
"sometimes everything is reset when I unplug" bug of 2026-10-21 (firmware s8 and earlier, also s7b).

Since then `g80_wear_leveling.c` consolidates **sector by sector**. QMK core, the band and the EEPROM layout are
unchanged, so the firmware itself forces no reformat; but flashing still wipes the stored data, because the `via` .bin is
a full 64 KiB image padded with 0x00 over 0xF6C0..0xFFBF and the flasher writes all of it (the first boot then recreates
the defaults, test PC-5-flash). The first flash of this firmware therefore does not keep the current settings, keymap or
colours either: save the VIA layout before flashing ([install.md](install.md)). The procedure:

1. A state log (32 words in the sectors at 0xF740 and 0xF780) gets a BEGIN word.
2. For each 64-byte sector of the 1 KiB that changed: its new content goes to a copy buffer (0xF6C0 or 0xF700), a COPY
   word with the sector number and a check value is written, then the sector itself is erased and rewritten. The log
   stays untouched all the time, so base copy + log always give the data back.
3. A PHASE2 word, then the hash and the log are erased and the new hash is written; the state log is erased.

At boot, before anything is read, the driver looks at the state log: if a consolidation was cut it finishes the sector
that was being rewritten from its copy buffer, takes the base copy as valid, lets QMK replay the log on top of it and
continue the consolidation; a cut after PHASE2 just finishes phase 2. A cut at any moment therefore gives back the data
as it was when the consolidation started. The only exception is the write that filled the log: what of it no longer fit
in the log (at most 5 bytes of an Apply, at most one settings word) can come back old. A cut during the factory reset or
the first boot on an erased band gives the old data or the defaults.

Tested in the emulator only (power cut before every flash operation, cuts during the recovery itself, chains of cuts,
cells half-programmed or half-erased by the cut): `suite_powercut*.py`, [tests/README.md](../tests/README.md). The behaviour
of the real flash cells when the power fails during one operation has not been measured on hardware.

* **When to unplug.** Settings, Fn toggles and lighting are on flash about 1.25 s after the last change: the magenta blink
  of side-bar LED 5 stops when nothing is pending. An Apply is written at once and ends with the green flash; if it has to
  consolidate, the keyboard is busy for up to about 2 s first. Unplugging earlier loses only the changes not yet saved.
* A save that may consolidate (less than 320 bytes left in the log) waits for 2 s without key changes instead of 250 ms,
  so the pause of up to about 2 s does not land in the middle of typing (v1.1.0).
* The state log has room for 14 interruptions inside one consolidation that leave a half-written state word; after that
  the driver falls back to the old erase-and-rewrite (not safe against a cut). Normal cuts do not use that room.
* A cut inside a single 4-byte log write (a few tens of microseconds) can still damage that entry. Since v1.1.0 such an
  entry never resets everything (suite_powercut_torn.py): at most the bytes of that one entry come back wrong, and a damaged
  magic is repaired. One case remains: a damaged entry that lands on the layout byte (41) with another value reads as an
  EEPROM layout change and re-creates the VIA data (keymaps, macros, colours, the second settings word); the QMK settings
  stay.
* **Torn page programs (v1.1.1).** Every program now rewrites a whole 64-byte page, so a cut inside one can disturb
  the other words of that page too, not only the 4 bytes being written. How much depends on the chip: if a page
  program only adds 0-bits (the words already there are written again with their own value) a word that does not
  change is not disturbed and the case is the one above; if the controller erases the page internally the whole
  page can come back wrong. That page is a log page holding up to 15 earlier entries, a sector of main, a scratch
  sector or a state-log page. The consolidation is unaffected (main sector i is only rewritten after its copy and
  the COPY word are in place, and the boot recovery checks the copy's crc); the log is: a torn log-page program can
  lose the entries already in that page, the same class of damage as a torn entry above (at most those bytes come
  back old or wrong, a damaged magic is repaired). The worst page is the first one of the hash area (0xFBC0): it
  holds the 8-byte hash of the consolidated copy and the first 14 log words, so a torn program of one of the first
  log entries after a consolidation can damage the hash, and QMK then takes zeros as the base: the boot check
  can re-create the defaults. Window: a few milliseconds, once per consolidation cycle. suite_wlf.py WLF-4 counts these
  outcomes: in the v1.1.1 sweeps (about 45 torn cuts per model over an Apply that consolidates) 0 DEFAULTS and 1 to 6
  OTHER (some bytes neither old nor new) per model, every boot healthy and none latched.
  Decision for v1.1.1 (review F3): keep the layout. The state log redesign (two sectors used alternately, each update
  a full state record with a sequence number and a crc, so a torn write leaves the previous one) and moving the
  write log off the hash page (backing addresses 1032.. mapped one page further, 56 bytes less log) both change the
  on-flash layout and the power-cut models, and the image has 548 bytes of flash left against a floor of 512. They are
  the plan for the release after the hardware check, and only if the check shows the page-overwrite behaviour; with
  an AND-only page program (the probe mask and the counters tell) the risk is the one of v1.1.0.
* Two QMK limits that the consolidation does not change (the old firmware has them too): a cut between the two 4-byte
  lines of one log entry makes the last bytes of that entry read 0 (a settings word or up to 4 colour bytes); and QMK's
  `eeconfig_init()` writes its valid marker before the fields, so a cut during the first boot after a factory reset can
  leave a few QMK settings (for example the NKRO / swap bits) at 0 instead of their defaults. Neither touches the VIA
  keymaps, and both need the cut inside a window of milliseconds.

## Limits

* Nothing outside 0xF6C0..0xFFBF can be damaged by a power cut, and the bootloader always remains.
* The longest stall of the key scan during a flash operation has not been measured on hardware, and nothing in
  this repository measures it (the emulator's flash timing is a model). The write gate keeps the operations away
  from typing; a key tapped shorter than a stall that begins exactly then could still be missed. Checklist
  items H-V1 and H-V2 look for the symptoms.
* Writes consume flash endurance (the chip is rated for a limited number of erase cycles per sector). The log
  approach and the coalescing keep the number of cleanups small; do not script thousands of writes.
* A key held down while a VIA write is requested delays that write; it does not fail.
