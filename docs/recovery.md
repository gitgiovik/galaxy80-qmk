# Recovery and the ISP bootloader

The SN32F248BF has a bootloader in mask ROM ("ISP"). It cannot be erased or overwritten by any firmware,
and it is entered at power-on by pulling one pin low. On this keyboard that pin (BOOT, P2.2) is shared with a
matrix column, so holding a key on that column while the chip powers up enters the ISP. **This works
whatever is in flash, if the chip really loses power first.** The case never has to be opened.

The ISP shows up on USB as **0C45:7040**. It writes nothing by itself: it only answers a flasher program on
the PC.

## The one rule: a true power-off

With the slider ON (wireless) the battery keeps the chip powered, so plugging the cable in is not a
reset and the keys are never read. So:

1. Slider to **OFF** (wired position).
2. **Unplug the USB cable.** Wait at least **30 seconds**.
3. Hold the key (below), plug the cable in, keep holding 2-3 seconds.
4. Check the USB ID. `0C45:7040` means you are in the ISP; the keyboard is dark and does not type.

If the ID is 4758:0080 (this firmware) or 05AC:024F (stock), the chip did not see the key: repeat with a longer
wait, a direct USB port (no hub) and a data cable.

To leave the ISP without flashing: unplug, wait a few seconds, plug in with no key held.

## Ways in

| Situation | How |
|---|---|
| This firmware, not running or cold | hold **P** or **Esc** while plugging in (both are checked at every reset, before anything else starts) |
| This firmware, running | **Fn + Right Shift + Esc**. The Fn+Esc key alone does nothing; Right Shift must be held |
| This firmware, crashed | automatic: a fault or a halt restarts the firmware (LEDs off first); the third one within a minute of each start, or one during start-up, ends in the ISP. A hang ends in a normal watchdog restart. Keys held during a watchdog or software restart never lead to the ISP: Esc and P count only when the cable is plugged in. VIA "Ultimo reset" (value id 35) shows why the keyboard last restarted |
| This firmware, VIA | assign *Safe Boot* (needs Right Shift held too) or QMK `QK_BOOT` to a key |
| Stock firmware installed | hold the whole group of keys on the BOOT column: **F10, 0, P, ;, . and Right Alt** together while plugging in. Holding only P was not enough on the stock firmware in the maintainer's test, and which of the six are needed was not isolated |

Notes:

* Esc is checked at every reset, so a key held down while the keyboard resets (for example by the watchdog)
  also lands in the ISP. If the keyboard keeps "dropping to the bootloader" check for a stuck Esc or P.
* The updater command of the vendor driver is not a way in for you: this firmware accepts it only while the
  Fn key is physically held (SECURITY.md). Do not run the vendor updater against this firmware.

## Flashing from the ISP

See [install.md](install.md). Any image can be flashed from here, including the `minimal` safety image and
the stock firmware.

## What to do when something goes wrong

| Symptom | Action |
|---|---|
| `0C45:7040` does not appear with the key held | unplug, wait 30 s, slider OFF, try again holding longer, or use Esc instead of P, direct port, other cable. Do not flash while not in the ISP |
| The flasher does not see the device | confirm `0C45:7040`; close other programs that use the keyboard; do not install drivers on any other device |
| `-i` shows a different chip family or size | stop, unplug, and open a hardware-revision issue |
| Write or verify error, or the cable was pulled during the write | enter the ISP again and flash again: it is safe, the ISP is untouched |
| After two failed attempts | flash the `minimal` image, which is the simplest firmware, then report |
| The ID stays `0C45:7040` after flashing | `sonixflasher -v 0c45/7040 -u`, or unplug and plug in with no key held. If it persists, the image may fault at start: re-flash another image |
| Keyboard "dead" after flashing | a fault at start-up (or three in a row) leaves the keyboard in the ISP: look for `0C45:7040`; otherwise unplug, wait 30 s and enter the ISP with P |
| Repeated restarts every few seconds | the watchdog is catching a hang: enter the ISP, flash `minimal`, report with the image name |
| Driver installed on the wrong device | Device Manager > uninstall the device's driver (tick "delete driver software"), unplug and replug |
| Slider ON, replug has no effect | slider OFF, unplug, wait 30 s |
| Wireless deep sleep seems stuck | the chip may be asleep or hung on battery: slider OFF, unplug the cable, wait 30 s, then enter the ISP if needed. Then plug the cable in and set "Deep Sleep After" to Never in VIA (the stored option re-arms deep sleep in wireless after a reset) |

## Faults, restarts and the ISP keys

* A CPU fault, an unhandled interrupt or a system halt does not leave the ISP any more: the firmware records the cause,
  releases the keys, and restarts itself. Only a fault during start-up, or the third fault of a power session (the count
  is cleared after about 60 s of uptime and at power-on), ends in the ISP, so that a firmware that cannot start never
  becomes a loop. A hang ends in a watchdog restart.
* **Esc and P select the ISP only at power-on** (when the cable is plugged in). A watchdog, software or fault restart
  never reads them, so a key stuck down, or held through a restart, cannot throw the keyboard into the bootloader.
  `Fn + Right Shift + Esc` and the SafeBoot key are the deliberate ways in while the keyboard runs.
* Why it last restarted: "Ultimo reset" in VIA ([stability.md](stability.md), section Diagnostica).

## Going back to stock

Unverified, see the README. The route is: enter the ISP (stock needs the whole key group, this firmware
needs P or Esc), then flash a stock image that you obtained from the vendor yourself, with the same flasher
command as in [install.md](install.md). The vendor's updater only works against the stock firmware,
not against this one. This repository does not contain or link any vendor image.

## What the firmware itself does for safety

* Boot-entry keys are read in the first instructions after reset, before the clocks, RAM and USB start; a
  wrong build can therefore not lock them out (the Esc/P positions are fixed in the code).
* A hardware watchdog (about 8 s, worst case about 1 s) restarts a hung main loop.
* USB hang recovery (v1.1.0, wired): the keyboard re-connects itself to the PC (`restart_usb_driver`: the PC sees an
  unplug and a plug, and releases every key) when
  * it believes the PC is asleep (USB suspend) and keys are down for a total of about 1 s (about 4 s if the PC
    allowed the keyboard to wake it); this can wake a sleeping PC, at most once every 10 s;
  * the PC is talking (frames every millisecond) but the keyboard endpoint has not delivered a report for 250 ms,
    at most once every 5 s;
  * the LEDs went dark because the PC was lost and a key is pressed, at most once every 5 s.

  A suspend that is clearly over (the PC sends frames again) is ended in place within about 0.5 s instead; if that
  does not take within 3 s, the watchdog restarts the keyboard as before. The reset record (VIA id 35) counts these
  events: bytes 2..5 = suspends, forced wake-ups, USB restarts, endpoint recoveries (the previous boot's copy at
  10..13); byte 1 / 9 = the last USB state (5 = suspended, +0x80 = PHY off), bytes 6..7 / 14..15 = uptime in units
  of 1.024 s (saturating at about 18 h).
* Hard fault, unhandled interrupt and system halt record the cause and the faulting PC (RAM reset record, VIA id 35) and restart the firmware; during start-up, or for the third fault of a power session (count cleared after ~60 s of uptime), they go to the ISP.
* The firmware never touches the chip's code-option / code-protection area, never writes the boot flag at the
  end of flash, and flash writes (via image only) are limited to the last 2 KiB band before it. A
  link-time check refuses images whose code reaches that band.
