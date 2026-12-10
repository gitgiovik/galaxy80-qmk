# Backup and restore of the settings

`tools/g80_backup.py` copies everything you can configure into one JSON file and puts it back: keymap (all layers),
macros, the Galaxy80 menu values, the lighting, the per-key colours. Use it before a firmware update, before
experiments, and after a reset that wiped the settings. It works on the **cable**, with the VIA app **closed**
(two programs on the raw HID interface would break the one-packet-at-a-time exchange), and while you are not typing.

## Install and use

```
pip install hidapi
python tools/g80_backup.py dump    my-keyboard.json
python tools/g80_backup.py diff    my-keyboard.json          # what differs, no writes
python tools/g80_backup.py restore my-keyboard.json --dry-run # what would be written
python tools/g80_backup.py restore my-keyboard.json
```

`restore` first saves the current state of the keyboard to `pre-restore-<time>.json` (in the current folder, or
`--backup-dir`), writes only what differs, waits until the keyboard says it has finished saving, and then reads
everything back and compares it with the file. Do not unplug the keyboard until it prints "restore verified".
## What is in the file

| Field | Source |
|---|---|
| firmware version, VIA protocol, layer count, macro count and size | the keyboard (the file is refused on another geometry; another firmware version needs `--allow-fw-mismatch`) |
| keymap, all layers | VIA 0x12, 28 bytes per packet |
| macros | VIA 0x0E (0x0D gives the buffer size), 28 bytes per packet |
| layout options | VIA keyboard value 2 |
| lighting | rgb_matrix channel 3: brightness, effect, speed, colour |
| Galaxy80 menu values | custom value ids 2-15, 19, 26-32 (see [via.md](via.md)) |
| per-key colours | id 37 (raw table, exact); on v1.0.0 the key painter (id 1): hue and saturation only, with a warning, and dimmed or switched-off keys come back fully lit |
| reset record | id 35, informational, never restored |

Not covered: the wireless pairings (they live in the radio module), the persistent default layer and the magic-key
settings (NKRO, one-shot), which only the magic keycodes change.

## How it stays safe

* One packet at a time; the answer is awaited before the next packet goes out.
* A fixed list of commands. The tool never sends the keymap reset (0x06), macro reset (0x10), EEPROM reset (0x0A),
  bootloader jump (0x0B), the per-key reset (value 18), or anything that starts with 0xAA (the ISP magic of the stock
  updater). Keymap and macro packets are at most 28 bytes. The check is in one function that every packet passes.
* An answer of 0xFF means "busy" (a keymap or macro write is still in flash) or "unknown". A plain 0x01 packet tells
  which: busy is retried with a growing delay (up to 60 s), unknown stops the command (on v1.0.0 it switches the
  per-key part to the painter).
* After every write that goes to flash, the tool polls the read-only value 36 "Save pending" until it reads 0, so it
  stays behind the firmware's write gate ([stability.md](stability.md)). On v1.0.0 there is no value 36 and it waits a
  fixed 3 s instead.
* A dump first waits (up to 30 s) for value 36 to read 0 and records the outcome in the file: `"persisted": true` when
  the keyboard reports everything saved, `false` when the flash writes failed (value 36 = 2, the keyboard blinks side-bar
  LED 5 red) or the save never ended, `null` on v1.0.0 (no value 36: only a dump taken after a replug proves the values
  are in flash). A `false` dump prints a loud warning and exits with code 3: it holds RAM state that the keyboard will
  not have after a restart.
* A restore refuses to start on a keyboard that reports a failed flash write, and exits with code 3 when the failure
  shows up during the restore (the values are written and read back, but they are in RAM only). Replug the keyboard and
  run the restore again.
* The per-key table is written with id 37 into RAM only; it counts as unsaved until the tool sends Apply (id 24).

## Tests

`tests/emulator/test_backup_tool.py` runs the tool against the emulated keyboard: dump, change keymap, macros, values,
lighting and key colours, restore, dump again (identical, also after a power cycle), busy handling, the v1.0.0
fallback, the 28-byte limit and the never-sent commands. The tool has not been run against real hardware yet.
