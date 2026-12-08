# Single-mode hardware verification against the stock images

This is the function/table-level comparison behind the experimental `single` keymap. It compares
the stock **single-mode** application (V1.03, `Galaxy80 RGB`) with the stock **tri-mode**
application (V1.20, `Galaxy80`), then checks the QMK base layer against the stock key table.

Sources (not shipped in this repository):

| Image | Size | SHA256 |
|---|---:|---|
| `galaxy80-single-V1.03-0x1019-app.bin` | 65536 | `592ab8681c9f02bf2f66e5ef79c217fb24e5864be4a79205da92a8254cc3e7d6` |
| `galaxy80-triple-V1.20-0x80D3-app.bin` | 65536 | `04b667c624c1eb6ee219770f6f7be613ac7ad428f44ef28a7368187c51c6b359` |

## Results

| Check | Single vs triple | QMK |
|---|---|---|
| GPIO init function at `0x6174` / `0x618C`, 50 bytes | **identical**, SHA256 `f046b068e04dfa47…` | MODE values match `board_init()` exactly |
| Key table at `0x6B85` / `0x6B95`, 136 bytes | **identical**, SHA256 `a56d1786a1a605fe…` | `G80_LAYER_BASE` matches **102/102** matrix positions |
| HID keyboard report descriptor, 75 bytes | **identical**, SHA256 `3675babbeb2d6d2f…` | QMK uses its own standard NKRO/VIA descriptor |
| USB configuration block | both 3 interfaces, HID report lengths 75 / 158 / 30 | QMK enumerates its own standard interfaces |
| 93-byte LED position table at `0x6DDB` / `0x6DF7` | **identical**, SHA256 `dbb1f51bb9630a80…` | QMK uses the tri-mode LED table; first 63 decoded positions match |
| Esc / P matrix positions | Esc col 0 row 0; P col 10 row 2 | QMK early ISP check uses the same positions |

### GPIO init

The 50-byte function at `0x6174` (single) and `0x618C` (triple) is byte-identical. It writes:

```
GPIO0 MODE = 0xFF00
GPIO1 MODE = 0xFFDF
GPIO2 MODE = 0x9FFF
GPIO3 MODE = 0x0008
```

Those are exactly the `G80_LED_MASK_P0 / G80_LED_MASK_P1|G80_COL_MASK_P1 / G80_COL_MASK_P2 /
G80_LED_MASK_P3` values in `galaxy80.c` `board_init()`. The same function writes CFG values
`0x8000 / 0 / 0 / 0x00AAA200`; QMK writes the fuller pull-up CFG values
`0xAAAA8000 / 0xAAAAA2AA / 0x82AAAAAA / 0x00AAA280`. The direction/MODE values are exact; the CFG
difference only affects pull-ups on unused or output pins, and the tri-mode QMK image is
hardware-tested with its values.

### Key table

The stock table is 17 columns × 6 rows, column-major, 8 bytes per column (6 keys + 2 pad). The
single and triple tables are byte-identical. The QMK `G80_LAYER_BASE` was expanded through the
`keyboard.json` `LAYOUT_all` matrix positions and compared position by position:

- **102/102 positions match** (91 populated keys plus 11 empty positions).
- Ordinary entries are HID usages and match directly.
- The vendor uses custom codes `0xA0..0xA7` for the left/right modifiers, `0xB5` for F13 and
  `0xAF` for the Fn key; these map to QMK `0xE0..0xE7`, `KC_F13` and `MO(1)`.
- The 11 empty positions are zero in both.

The stock table also confirms the BOOT column: column 10 contains exactly
**F10, 0, P, ;, ., Right Alt**, and Esc is column 0 row 0. That is the same column the QMK early
ISP check uses for P (`P2.2` / `P3.9`) and Esc (`P2.12` / `P3.11`).

### USB

The 75-byte keyboard report descriptor and the USB configuration layout (3 HID interfaces, report
lengths 75 / 158 / 30) are identical between the single and triple stock applications. The product
strings and bcdDevice differ (`Galaxy80 RGB` / `0x0103` vs `Galaxy80` / `0x0120`), which is
expected. QMK deliberately uses its own standard NKRO/VIA descriptors, so a byte-for-byte
descriptor match is not expected or required.

## Not yet verified

- The stock 93-byte LED table is identical between single and triple (SHA256
  `dbb1f51bb9630a80…`). The vendor encodes a position as `row*21 + col`; decoding the first
  63 entries matches the QMK row/column positions, but the full 93-entry mapping and the exact
  matrix scan timing were not completed. The GPIO mode groups and the key table match, so the
  remaining static gap is the LED-index-to-select-line mapping.
- The QMK image was flashed on the wired board (reporter, 2026-12-06): boot, USB
  enumeration, VIA and — with the flash-polarity fix in `g80_wear_leveling.c` —
  settings, keymap and per-key colours persisting across replugs were reported
  working. Stock ROM flashing from the ISP was user-reported working the same
  day. Power-cut behaviour and the rest of the checklist in
  [single-mode.md](single-mode.md) remain emulator-tested only.
- The emulator persistence tests for this image (`tests/emulator/test_single_eeprom.py`,
  SGL-1..4) pass (2026-12-08 audit build); the build was also checked with
  `check_size.py` and `static_check.py`.
- The vendor custom key codes are mapped by inference (`0xA0..0xA7`, `0xB5`, `0xAF`); the physical
  matrix positions and ordinary HID usages match exactly.

## Conclusion

The hardware-defining keyboard data — GPIO direction masks, the 17×6 matrix/key table, the USB
keyboard report descriptor and the boot column — is identical between the stock single-mode and
tri-mode applications. The QMK base layer matches the stock key table at every matrix position.
That is strong evidence the `single` image has the right matrix and keymap. The image
has since been flashed on the board and reported working for boot, USB, VIA and
persistence; the full 93-entry LED mapping and scan timing above are still not
proven 100% on hardware.
