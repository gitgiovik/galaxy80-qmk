# Building from source

The repository contains only the keyboard (`keyboards/epomaker/galaxy80`), tools and tests. The QMK tree it is
built in is fetched at a pinned commit: **SonixQMK/qmk_firmware `62973ee48a976c6f7cc6d4f7b198bd48a2fdfe60`**
(with the ChibiOS, ChibiOS-Contrib, LUFA, printf and V-USB submodule commits listed in `tools/fetch_qmk.sh`), plus the
patches in `tools/patches/qmk/` (see [Patches to the QMK tree](#patches-to-the-qmk-tree)).

## Requirements

| Tool | Version |
|---|---|
| bash, git | Git Bash or MSYS2 on Windows |
| Python | 3.10 or newer |
| `qmk` CLI | 1.2.0 (what CI uses); `python -m pip install qmk==1.2.0` |
| `arm-none-eabi-gcc` | **10.3-2021.10** (GNU Arm Embedded). Other versions may build, but the size budget was set with this one; check with `arm-none-eabi-gcc --version` |

## Build

    tools/build.sh                 # all four keymaps
    tools/build.sh via default     # a subset
    tools/build.ps1 -Keymaps via   # Windows wrapper around tools/build.sh

What it does: `tools/fetch_qmk.sh` clones the pinned commit into `third_party/qmk_firmware` (git-ignored), verifies
the commits of the submodules, applies the patches of `tools/patches/qmk/` and copies the keyboard directory in; then `qmk compile -kb epomaker/galaxy80 -km <keymap>`
for each keymap. Output in `out/` (override with `G80_OUT`):

    galaxy80_<keymap>.bin   firmware images
    SHA256SUMS              hashes of the .bin files
    BUILDINFO.txt           repository commit, QMK and submodule commits, compiler, build date
    emu/                    the .bin/.elf/.map and nm_*.txt files the emulator tests use
                            (the minimal image is called "stage1" there)

Other variables: `G80_QMK_DIR` (use another QMK checkout), `G80_JOBS` (make jobs), `G80_ENV_SCRIPT` (a shell script that
puts the toolchain on PATH), `G80_BUILD_DATE` (see below). On Windows, `G80_BASH` selects the bash for `build.ps1`.

## Patches to the QMK tree

The pinned tree gets a few small patches, kept as plain `git diff` files in `tools/patches/qmk/NNNN-name.patch` and
applied in name order by `tools/fetch_qmk.sh` right after the checkout:

* `git apply --reverse --check` first: a patch that reverse-applies is already in and is skipped, so re-running the
  fetch is safe;
* otherwise `git apply --check`, then `git apply`; a patch that does not apply stops the fetch.

`tools/dev/g80_check.sh` refuses to build when one of the patches is not applied to its tree (`G80_QMK`). A tree
you manage yourself (for example a dev checkout shared by several builds) needs the same patches:

    git -C <qmk tree> apply tools/patches/qmk/0001-wear-leveling-keep-cache-on-failed-init.patch
    git -C <qmk tree> apply tools/patches/qmk/0002-sn32-usb-lld-suspend-resume-clear-halt.patch
    git -C <qmk tree> apply tools/patches/qmk/0003-chibios-usb-rearm-out-endpoint-on-wakeup.patch

0002 touches a file of the `lib/chibios-contrib` submodule; `git apply` run from the QMK root patches it in place
(paths in the patch start with `lib/chibios-contrib/`).

| Patch | File | What it changes |
|---|---|---|
| 0001 | `quantum/wear_leveling/wear_leveling.c`, `.h` | `wear_leveling_init()` no longer zeroes the cache when the log playback (or the forced consolidation after it) fails: it keeps the consolidated image plus the valid log prefix, reports success and sets `wear_leveling_degraded`. Zeros used to mean "every setting reset to its default" after a flash error at boot. The keyboard's backing store (`g80_wear_leveling.c`) refuses every write while the flag is set, until the next boot, and also sets it itself when a program fails (W4 latch). |
| 0002 | `lib/chibios-contrib/os/hal/ports/SN32/LLD/SN32F2xx/USB/hal_usb_lld.c` | SN32 USB driver: `usb_lld_clear_in/out` (CLEAR_FEATURE ENDPOINT_HALT) act only on a stalled endpoint (the old test compared with the NAK state, which is 0, so it was always true and threw away an armed IN packet, leaving the endpoint "transmitting" for good); the data toggle is still not reset (EPTOGGLE write semantics not confirmed). BUS_RESUME now also leaves the SUSPENDED state (was only BUS_WAKEUP). BUS_SUSPEND disarms the IN endpoints of EP1..n (NAK); OUT endpoints (raw HID / VIA) are left armed, since nothing re-arms them on WAKEUP; a bus reset or driver start disables them (`usb_lld_reset`), which also clears a SUSPEND flag pending with the reset. The ISR records which endpoints completed a transaction (`sn32_usb_ep_ack`) for the keyboard's IN-endpoint watchdog (galaxy80.c), so the patch is required by the keyboard code (link error without it). |
| 0003 | `tmk_core/protocol/chibios/usb_driver.c` | `usb_endpoint_out_wakeup_cb()` restarts OUT reception (`usb_start_receive`, a no-op unless the driver is ACTIVE). The suspend callback empties the OUT queue and the driver clears `receiving`, so an OUT endpoint that was NAK when the bus suspended (queue full) stayed mute until the next SET_CONFIGURATION: VIA, `g80_backup.py` and the updater path went dead after a PC sleep or selective suspend without bus reset. Tested by `tests/emulator/suite_usb_out.py` (EPCTL-level host model). |

## Keymaps

| Keymap | Content |
|---|---|
| `via` | full firmware with VIA and persistent settings in 0xF7C0..0xFFBF (plus the wear-leveling aux sectors 0xF6C0..0xF7BF); Shift+Backspace = Delete |
| `default` | the same without VIA; settings in RAM only, no flash writes at run time |
| `minimal` | safety image: USB keyboard, LEDs off, no RGB or radio, no VIA |
| `debug` | `default` plus the QMK console on a HID interface (raw matrix, LED engine, radio counters); use `tools/g80_console.py` to read it and `tools/g80_matrix_report.py` to analyse a capture. Read-only tools |

## Size and RAM limits

* Code plus initialised data must end **below 0xF6C0** (`G80_FW_END`: the wear-leveling aux sectors start there, the EEPROM
  band at 0xF7C0). The linker script `galaxy80_guard.ld` fails the build otherwise.
* Free RAM (the unused ChibiOS heap) must stay at **least 512 bytes**; the link also fails otherwise.
* `python tools/check_size.py out/emu` checks all of it on the built images (also the 65536-byte image size and
  the boot flag 0xAAAA5555 at 0xFFFC) and prints the free bytes.
* `python tests/emulator/static_check.py out/emu via default stage1` checks the images for stray pointers into
  the chip's option area and that the settings band is blank.

## Reproducible builds

QMK stamps the build date into the VIA EEPROM magic. The build scripts pin the date (the commit date of HEAD, or
`G80_BUILD_DATE=YYYY-MM-DD-HH:MM:SS`) so the same sources give the same image; the date inside the firmware is a
fixed constant (`g80_version.h`). The QMK tree is the pinned commit plus the patches of `tools/patches/qmk/` (their
content is part of the input: changing a patch changes the image). Changing that constant, or the EEPROM layout byte `G80_EE_LAYOUT`, makes a new
firmware reset the stored VIA data at the first boot. Releases are built by CI (`.github/workflows`) from a tag with
the same scripts; `BUILDINFO.txt` lists the exact inputs.

## Working on the code

* Keep the free-flash and heap numbers in mind; compare `check_size.py` before and after.
* Keyboard sources are meant to stay upstream-clean, so that they can be proposed to SonixQMK as a plain directory.
* Run the emulator suite ([testing.md](testing.md)) before sending a change. There is no substitute for the hardware
  checklist for anything that touches sleep, flash writes, the radio or the boot path.
* Nothing in this repository may flash a keyboard or talk to one automatically.
