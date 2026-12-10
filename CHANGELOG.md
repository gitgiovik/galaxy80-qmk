# Changelog

All notable changes. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions
follow semantic versioning.

"Hardware-tested" below means: run on a real keyboard by the maintainer. Everything marked *emulator only* passes the
emulator suite but has not been tried on hardware yet (see `docs/hardware-test-checklist.md`).

## [1.1.0] - not yet released

Stability release after reports of rare lock-ups, resets of the settings and stuck keys on the cable (all *emulator
only*, see `docs/hardware-test-checklist.md`). The EEPROM layout (`G80_EE_LAYOUT` 0xA8) and the VIA magic are unchanged,
but flashing the `.bin` still overwrites the settings band: take a backup with `tools/g80_backup.py dump` first and
restore it after the update (see `docs/backup.md`).

### Added

* **Reset record** (B1): a RAM record that survives restarts and tells why the keyboard last restarted (VIA "Ultimo reset",
  value id 35), with a persistent counter of abnormal restarts in the unused bits of the user settings.
* **Backup tool** (B4): `tools/g80_backup.py dump | restore | diff` over VIA ([docs/backup.md](docs/backup.md)); new VIA ids 36
  (save pending, read only) and 37 (raw per-key table, not shown in the menu).
* **Flash-failure warning** (E1): while the flash writes are latched off after a failure, side-bar LED 5 blinks red slowly
  and VIA id 36 reads 2 ("flash write failed"); the backup tool waits for id 36 = 0 before a dump, marks the file
  `"persisted": false` (exit 3) when it does not get it, and a restore into such a keyboard fails with exit 3 (E2).
* Tests: reset, EEPROM, USB hang, torn-write and backup suites (`tests/emulator/suite_*.py`, `test_backup_tool.py`).

### Changed

* **Faults restart the firmware** instead of entering the ISP (the third fault in a session or one during start-up still
  does); Esc / P select the ISP only at power-on; `mcu_reset` releases all keys first; macros no longer starve the
  watchdog (delays capped at 10 s) and VIA keymap / macro reads are bounded (B1).
* **EEPROM integrity** (B2): a damaged settings or VIA magic is repaired without wiping anything; the boot check and any
  re-initialisation run before USB connects; a flash failure keeps the data in RAM and stops writing instead of resetting
  everything (QMK patch 0001); the factory reset (Fn+Backspace, `EE_CLR`) needs a held key for 3 s plus the flashes;
  saves that may consolidate the log wait for 2 s of matrix quiet; the low-voltage detector is armed at boot.
* **USB hang recovery** (B3): the keyboard re-connects itself when the USB suspend state is stale, when the keyboard
  endpoint is stuck, or when the host is lost and a key is pressed; wake-up from suspend sends a release of all keys;
  QMK patch 0002 for the Sonix USB driver (halted endpoints, suspend / resume; only the IN endpoints are disarmed on
  suspend) and QMK patch 0003 (the raw HID / VIA OUT endpoint is re-armed on wake-up, so VIA keeps working after a PC
  sleep or a selective suspend without a bus reset).

### Known limits

* Changes made in the last ~1.25 s (the deferred-save delay) are not written before a jump to the bootloader
  (Fn+RShift+Esc, VIA bootloader jump) or a soft reset: they are lost. A flush on those paths was deliberately left out
  (it would add a flash write to the reset path). Wait until side-bar LED 5 stops blinking magenta, or VIA id 36 reads 0,
  before entering the bootloader.

### Fixed

* The three failure modes of the 2026-12-09 report on the cable: keyboard dead with a key stuck and every setting back to
  default after a replug, a restart with a settings reset, and short input stalls. The causes and the fixes are in
  `docs/stability.md` and `docs/recovery.md`.

## [1.0.0] - not yet released

First public version: the "super stage" on top of the hardware-tested wired, 2.4G, Bluetooth, RGB, editor, side-bar,
gaming and VIA firmware (hardware-tested until the stage before it).

### Fixed (emulator only)

* **Settings sometimes all reset after unplugging** (report of 2026-10-21, `via` image s8 and earlier). When the
  wear-leveling log was full, QMK's consolidation erased the whole settings band before rewriting it; an unplug in that
  window (about 1.2 s, typically right after an Apply or a settings save) left no valid copy and the next boot reset
  everything, VIA keymaps and macros included. `g80_wear_leveling.c` now consolidates sector by sector with two copy
  buffers and a state log in four new sectors at 0xF6C0..0xF7BF and finishes an interrupted consolidation at boot: a cut
  at any point keeps the data (at most the not-yet-logged 5 bytes of the write that filled the log come back old). QMK
  core, the band and the EEPROM layout are unchanged, so the firmware itself forces no reformat. Flashing still wipes the
  stored data: the `via` .bin is a full 64 KiB image padded with 0x00 over 0xF6C0..0xFFBF, so the documented
  `sonixflasher -f` overwrites the band, and the first boot recreates the defaults. **The first flash of this image will
  not keep your current settings, keymap or colours**: save the VIA layout (*Save + Load*) before flashing and load it
  again afterwards (see `docs/install.md`). Code must now end below 0xF6C0.
* Settings save **1 s** after the last change (was 3 s) and at most once per second: an early unplug loses less. The
  per-key Apply writes runs of at most 5 bytes (same log use).

### Added (emulator only)

* **Lights off** after inactivity, wired and wireless: VIA "Lights Off After" (Never / 1 / 5 / 10 / 30 min, **5 min** by
  default). Only the LEDs go dark; any key, any VIA command (not the key tester) or the wired/wireless
  slider lights them again; plugging or unplugging the charger does not.
* **Deep sleep (experimental)**, wireless only: VIA "Deep Sleep After" (Never by default, 5 / 10 / 30 / 60 min from the last
  key, also the keys the colour editor takes), wake by any key or by the slider, low-voltage reset at about 2.4 V. Register
  sequence from the stock firmware, bounded waits, watchdog restarted first on wake.
* **Battery gauge**: Fn+Space on the side bar (20 % per LED).
* Power options in VIA: low-battery warning style, brightness cap on battery, charge LED when wired.
  Critical battery inhibits every flash write and refuses the factory reset.
* **VIA stability**: no flash work in the USB handler, queued keymap and macro writes answered when done, a write gate (no
  writes while typing, while the radio is busy or on a critical battery), a coalesced settings save (1 s after the last change,
  30 s maximum latency, 1 s minimum interval), watchdog feeding during flash cleanups.
* **Paint Apply / Discard**: painted key colours stay in RAM until Apply (Fn+Enter in the editor or the VIA button); Discard
  (Fn+Delete or the VIA button); an unsaved-paint indicator on side-bar LED 5. Leaving the editor no longer saves.
* **SEC-1**: the stock updater's bootloader command is honoured only while Fn is physically held.
* **Wireless**: hybrid NKRO over the radio (VIA option, default on) and system-control keys.
* **Snap Click** modes (Last, First, Second, Neutral) per pair, set in VIA.
* **OS keys**: Mission Control, Launchpad, Siri (Cmd+Space held 0.5 s), Task View, File Explorer, Snip (VIA custom keycodes,
  appended after Game Mode; the Windows chords and Siri are blocked while the Win lock or game mode is on).
* Chordal Hold and Flow Tap (150 ms) for `MT()`/`LT()` keys assigned in VIA (`via` image only).
* **Key override** (`via` image only): Shift+Backspace sends Delete.
* QMK **magic keycodes** (`CL_*`, `AG_*`, `GU_*`, `NK_*`, `EC_*`...) are applied in RAM at once and saved with the settings
  instead of writing flash inside the key event, and so are `PDF(n)` (persistent default layer; a layer the keymap does not have
  is ignored) and the one-shot switches `OS_TOGG`/`OS_ON`/`OS_OFF`; `EE_CLR` runs the factory reset and is refused on a critical battery.
* Brightness steps down to off and Fn+Up brings the lights back.
* Documentation (`docs/`), build scripts (`tools/build.sh`, `tools/build.ps1`, `tools/fetch_qmk.sh`), CI workflows, issue templates, and the
  emulator test suite with its tools.

### Removed

* RGB effects other than **Solid**, **Rainbow** (QMK's rainbow rise, the factory default) and **Per-key**: Breathing, Color
  Cycle, Rainbow Wave, Reactive and the stock replicas Tap Off, Colorful, Flowing and Shuttle. The side-bar modes are unchanged.
* Pre-release features that are not kept: Layer Lock (Fn+F13), the `Sleep Now` keycode, the growing gauge animation and
  the number-row battery mirror. The VIA custom keycodes are 20 (Safe Boot .. Game Mode, then the six OS keys).

### Build notes

* Flash was reclaimed by cutting the RGB effect list to three effects, removing the features above and restructuring the
  sources. The `via` image ends about 2.5 KB below 0xF6C0 (the power-fail-safe consolidation sectors) and has about 620
  bytes of free RAM.
* The VIA EEPROM layout is version 0xA8 (3 layers, 2 bytes per LED, the effect ids and the power options of this version).
  A new layout or a flash wipes the stored VIA data.
* Builds are reproducible: the build date used by VIA's EEPROM magic is pinned.

### Known limits

See the README. In particular: deep sleep and everything above are emulator only, the back-to-stock route is unverified, and
only one hardware revision (stock USB ID 05AC:024F, stock firmware v1.10) has been tested.
