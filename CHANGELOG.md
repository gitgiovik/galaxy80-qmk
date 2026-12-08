# Changelog

All notable changes. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions
follow semantic versioning.

"Hardware-tested" below means: run on a real keyboard by the maintainer. Everything marked *emulator only* passes the
emulator suite but has not been tried on hardware yet (see `docs/hardware-test-checklist.md`).

## [1.0.0] - not yet released

First public version: the "super stage" on top of the hardware-tested wired, 2.4G, Bluetooth, RGB, editor, side-bar,
gaming and VIA firmware (hardware-tested until the stage before it).

### Fixed (emulator only)

* **Settings not persisting on the wired-only board** (single-mode hardware, 2026-12-06): the wired board's SN32F24xB
  flash is opposite to the tri-mode SN32F248B — erased cells read 0x00000000 and programming sets bits (skipped with
  PGERR on any non-blank word), where the driver assumed 0xFFFFFFFF and clearing. The complemented wear-leveling store
  therefore saw the blank band as fully programmed: the boot self-heal aborted before it could write its state-log
  BEGIN, log playback failed, every boot reset the settings to defaults and each rewrite was silently skipped. The
  single-mode image now stores values raw with blank = 0x00000000 (`G80_WL_BLANK` / `G80_WL_X` in
  `g80_wear_leveling.c`); measured on the board with the firmware's own page erases and read-backs, and covered by
  `tests/emulator/test_single_eeprom.py` (SGL-1..4).
* **Colour strobe while a flash write runs** (Apply, deferred save, VIA queue): the write stalls the CPU for up to
  hundreds of milliseconds and a frame frozen mid-refresh shows random rows in a single saturated colour. The frame is
  blanked before the write, so the display pauses dark and is repopulated afterwards; the write itself is unchanged.
  The LED engine is shared, so this runs in every image, the tri-mode `via` included.
* **Dim LEDs flickering** (wired board; the floor also applies to the tri-mode `via` image, same shared LED engine): a lit channel is floored to `G80_DUTY_MIN` (4/256), below which a single late
  phase or one animation step used to swing a 1-2 tick channel by 50-100 %. Brightness mapping and stored colours are
  unchanged.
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

* **Single-mode image** (`single` keymap, experimental): the wired-only Galaxy80 RGB (stock V1.03) build — no radio,
  battery, charger or slider paths, its own VIA definition (`via_json/galaxy80-single.json`, without the five
  wireless/battery menu items), same keymap, RGB engine and side bar as the tri-mode build. Hardware on the wired
  board (reporter, 2026-12-06): boot, USB, VIA, raw HID and — with the flash-polarity fix below — settings, keymap
  and colours persisting across replugs. Everything else is emulator-tested only.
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
