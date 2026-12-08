# Single-mode Galaxy80 Pro (experimental)

The `single` keymap is a port of this firmware to the **wired-only** VTER/Feker
Galaxy80 Pro, sold as **Galaxy80 RGB** in the vendor driver. It was flashed on the
wired board and reported working (2026-12-06, see *Hardware test checklist* below),
but it is still **experimental**: the tri-mode image remains the supported one, and
most of this variant is covered by the emulator suite rather than by hardware runs.

## What the variant is

| Item | Single mode | Tri-mode (supported) |
|---|---|---|
| Vendor update package | `V1.03_20240403_0x1019` | `V1.20_20240318_0x80D3` |
| Stock application image | 64 KiB, product `Galaxy80 RGB` | 64 KiB, product `Galaxy80` |
| USB device descriptor | `05AC:024F`, bcdDevice `0x0103` | `05AC:024F`, bcdDevice `0x0120` |
| MCU | SN32F24xB family, 64 KiB flash | SN32F248BF, 64 KiB flash |
| Connectivity | USB only | USB + 2.4G + Bluetooth |
| Slider / battery / charger | absent | present |

Both stock application images are valid ARM Cortex-M images with initial SP
`0x20001C20`. The single-mode reset vector is `0x00006590`; the tri-mode one is
`0x000065A8`. The vendor driver's `config.xml` lists them as separate device types:
type 101 `Galaxy80` (USB + 2.4G) and type 102 `Galaxy80 RGB` (USB only). Both use the
same 88-key layout in the driver and the same stock USB ID.

The single-mode stock image still contains the UART2/radio code (the same init sequence as
the tri-mode image; it starts at `0x64C6` in the single build), but the board has no radio
module. This is why the QMK image keeps the shared matrix/LED code and only disables the
wireless paths.

Both stock images also contain the same column/row/LED masks at corresponding addresses:
`0x9FFF` (P2 columns), `0xB000` (P1 columns), `0x0FC0` (P3 rows), `0x4FDF` / `0xFF00` /
`0x0008` (LED select groups). A 28 KiB block comparison of the two application images
matches about 21 KiB after the small build-to-build shifts, so the pin groups are the
same; only the connectivity code and strings differ. The function/table-level comparison
is in [single-mode-verification.md](single-mode-verification.md): the GPIO init function,
the 136-byte key table and the 75-byte HID keyboard descriptor are byte-identical between
the single and tri-mode stock images, and the QMK base layer matches the stock key table
at all 102 matrix positions.

## What the `single` keymap changes

It is the `via` keymap plus `-DG80_SINGLE_MODE`:

* `g80_slider_wireless()`, `g80_raw_slider_now()`, `g80_charge_state()`,
  `g80_raw_charging()` and `g80_raw_full()` are constant `false`/`0`, so a floating
  P0.7/P3.4/P3.5 cannot put the firmware into wireless or charging states.
* `g80_radio_init()` only marks the battery as unknown and returns; it does not enable
  UART2.
* `g80_radio_request()` returns false and `g80_radio_idle()` returns true, so the flash
  write gate stays open without a radio.
* `g80_radio_task()` and `g80_lpm_task()` are not called; deep sleep and the radio
  pairing/channel logic are inactive.
* Everything else is unchanged: 17x6 matrix, per-key RGB, side bar, Win/Mac switch,
  Fn layer, gaming functions, VIA and the persistent EEPROM band.

The USB product string is `Galaxy80 QMK (single mode)`; the VID/PID stay `4758:0080`
so the existing VIA JSON and `via_json/galaxy80.json` still apply.

## Build

```sh
tools/build.sh single
```

Requirements are the same as the main build (see [building.md](building.md)). The image
is `out/galaxy80_single.bin`, 65536 bytes.

Measured on an audit build (2026-12-08; sizes move with the firmware, the
SHA256 is not recorded because it also carries the pinned build date):

```
text 53906 + data 1624 = 55530 B (limit 63168, free 7638)
heap 904 B (minimum 512)
image 65536 B, flag at 0xFFFC = 0xAAAA5555
```

`tools/check_size.py out/emu` and `tests/emulator/static_check.py out/emu single`
pass. The emulator persistence tests `tests/emulator/test_single_eeprom.py`
(SGL-1..4) pass against this image; `tools/dev/g80_check.sh` builds `single`
and runs them locally.

## Flashing (first time, stock firmware installed)

The single-mode board has no slider. Use the same ISP procedure as the stock tri-mode
board, but omit the slider step:

1. Unplug the USB cable and wait at least 30 seconds.
2. Hold the whole stock BOOT column — **F10, 0, P, ;, . and Right Alt** — while plugging
   the cable in. Keep holding for 2–3 seconds. All LEDs stay dark.
3. Check `lsusb`: the ROM ISP is `0C45:7040`.
4. Read-only chip check (must report an SN32F240B-family chip with 64 KB):
   `sonixflasher -v 0c45/7040 -i`
5. Flash: `sonixflasher -v 0c45/7040 -f galaxy80_single.bin`
6. Replug without keys. The keyboard enumerates as `4758:0080`, product
   `Galaxy80 QMK (single mode)`.

After this firmware is installed, the bootloader is entered with **P** or **Esc** (or
**Fn + Right Shift + Esc** while running). Do **not** run the vendor updater against this
firmware; the vendor updater only works with stock firmware. Recovery is the chip's
mask-ROM ISP, which cannot be overwritten.

## Hardware test checklist

Reported done on the wired board (2026-12-06): boot, USB enumeration, VIA over raw
HID, and — with the flash-polarity fix — settings, keymap and per-key colours
persisting across replugs. Apply behaviour and the dim-light flicker fix were
also observed. Flashing the stock V1.03 image back from the ISP was likewise
user-reported working. Power cuts mid-write and the remaining items below are
not yet hardware-checked; they are emulator-tested only.

- Every key on the 88-key matrix, including F13; Shift+Backspace = Delete.
- Fn layer: F10–F12 media, Fn+Esc+RShift bootloader, Fn+Space (battery gauge will show
  unknown on this board), Fn+Q/W/E/R (should do nothing).
- Per-key RGB, all effects, side bar modes, brightness/speed keys.
- Win/Mac switch changes Alt/GUI as before.
- VIA connects over USB and persists keymap/colours after a replug.
- Lights-off timeout (default 5 min).
- Bootloader entry with P and with Fn+RShift+Esc; recovery from the ISP.
- No wireless, battery or charger behaviour is expected.

Report further results with the board revision/PCB marking. Until the remaining
checklist has run on hardware, treat this image as experimental.
