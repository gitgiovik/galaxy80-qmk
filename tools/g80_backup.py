#!/usr/bin/env python3
# Copyright 2026 gitgiovik
# SPDX-License-Identifier: GPL-2.0-or-later
"""Galaxy80 settings backup / restore over the VIA raw HID interface (wired, VIA app closed).

    python g80_backup.py dump    FILE.json            read everything into one JSON file
    python g80_backup.py restore FILE.json [--dry-run] [--backup-dir DIR] [--allow-fw-mismatch]
    python g80_backup.py diff    FILE.json            compare the file with the keyboard (no writes)

Needs the hidapi binding (pip install hidapi, module "hid"). See docs/backup.md.

Safety rules, enforced in one place (Link.xfer, before anything reaches the transport):
  - one packet at a time, the answer is awaited before the next packet;
  - command whitelist: never 0x06 (keymap reset), 0x10 (macro reset), 0x0A (EEPROM reset), 0x0B
    (bootloader jump), custom value id 18 (per-key reset) or a packet that starts with 0xAA (the ISP
    magic of the stock updater); keymap / macro transfers are at most 28 bytes per packet;
  - an answer of 0xFF means "busy" (a write is still open) or "unknown": a plain 0x01 packet tells
    them apart; busy is retried with exponential backoff, unknown raises Unhandled;
  - after every write that goes to flash the tool polls custom value 36 (save pending) until it
    reads 0, which keeps it inside the firmware's write gate;
  - value 36 = 2 means the flash writes failed and are latched off until the next boot (v1.1.0): every
    setting is in RAM only. A dump taken then is marked "persisted": false, a restore refuses to start
    (or, when it happens during the restore, exits with code 3 after the read-back).
The tool is written for a keyboard on its cable and not being typed on.
"""
import argparse
import datetime
import json
import os
import sys
import time

FORMAT = "g80-backup/1"
VID, PID, USAGE_PAGE, USAGE = 0x4758, 0x0080, 0xFF60, 0x61
PKT = 32
CHUNK = 28            # keymap / macro bytes per packet (VIA: size <= 28)
PK_CHUNK = 26         # id 37 bytes per packet
PK_BYTES = 186        # 93 LEDs x (hue, sat|val)
PK_LEDS = 93
PAINT_LEDS = 13       # LEDs per packet of the painter protocol (id 1)
PER_KEY_EFFECT = 3    # rgb_matrix effect id of "Per-key" (tests/emulator/via_effect_ids.json)

# VIA commands
GET_PROTO, GET_KB, SET_KB = 0x01, 0x02, 0x03
CSET, CGET, CSAVE = 0x07, 0x08, 0x09
MACRO_COUNT, MACRO_SIZE, MACRO_GET, MACRO_SET = 0x0C, 0x0D, 0x0E, 0x0F
LAYER_COUNT, KEYMAP_GET, KEYMAP_SET = 0x11, 0x12, 0x13
UNHANDLED = 0xFF
KB_LAYOUT_OPTIONS = 0x02
CH_CUSTOM, CH_RGB = 0, 3

# custom (channel 0) value ids
ID_PAINT, ID_PAINT_OFF, ID_APPLY = 1, 21, 24
ID_FW, ID_UNSAVED, ID_DIAG, ID_PENDING, ID_PK_RAW = 33, 34, 35, 36, 37
ID_PK_RESET = 18
PENDING_FAILED = 2    # id 36: flash writes latched off (W4) until the next boot
SETTLE_TIMEOUT = 30.0 # dump: longest wait for id 36 = 0 before reading
EXIT_NOT_PERSISTED = 3
G80_IDS = list(range(2, 16)) + [19] + list(range(26, 33))
FORBIDDEN_CMDS = {0x06, 0x10, 0x0A, 0x0B}
ISP_MAGIC = 0xAA
ALLOWED_CMDS = {GET_PROTO, GET_KB, SET_KB, CSET, CGET, CSAVE, MACRO_COUNT, MACRO_SIZE, MACRO_GET, MACRO_SET,
                LAYER_COUNT, KEYMAP_GET, KEYMAP_SET}
SET_IDS_CH0 = set(G80_IDS) | {ID_PAINT, ID_PAINT_OFF, ID_APPLY, ID_PK_RAW}
SET_IDS_CH3 = {1, 2, 3, 4}
GET_IDS_CH0 = set(G80_IDS) | {ID_PAINT, ID_FW, ID_UNSAVED, ID_DIAG, ID_PENDING, ID_PK_RAW}
LIGHT = {1: "brightness", 2: "effect", 3: "speed", 4: "color"}   # rgb_matrix channel value ids


class Refused(Exception):
    """a packet the whitelist does not allow (never sent)"""


class Unhandled(Exception):
    """the firmware does not know this command / value id"""


class BackupError(Exception):
    pass


class SaveTimeout(BackupError):
    """id 36 did not go back to 0 in time"""


class NotPersisted(BackupError):
    """the keyboard reports that its flash writes failed (id 36 = 2): the settings are in RAM only"""


NOT_PERSISTED_MSG = ("THE KEYBOARD REPORTS A FAILED FLASH WRITE (save pending = 2): its settings are in RAM only and "
                     "will NOT survive a restart. Unplug and replug it, then restore from a backup taken before.")


def guard(p):
    """raise Refused unless the packet may be sent"""
    if len(p) != PKT:
        raise Refused("packet must be %d bytes" % PKT)
    c = p[0]
    if c == ISP_MAGIC:
        raise Refused("ISP magic 0xAA")
    if c in FORBIDDEN_CMDS or c not in ALLOWED_CMDS:
        raise Refused("command 0x%02X is not allowed" % c)
    if c in (KEYMAP_GET, KEYMAP_SET, MACRO_GET, MACRO_SET) and p[3] > CHUNK:
        raise Refused("size %d > %d" % (p[3], CHUNK))
    if c == SET_KB and p[1] != KB_LAYOUT_OPTIONS:
        raise Refused("set_keyboard_value only for the layout options")
    if c in (CSET, CGET, CSAVE):
        ch, vid = p[1], p[2]
        if c == CSAVE:
            if ch not in (CH_CUSTOM, CH_RGB):
                raise Refused("save channel %d" % ch)
        elif vid == ID_PK_RESET and ch == CH_CUSTOM:
            raise Refused("custom value 18 (per-key reset)")
        elif ch == CH_CUSTOM:
            if vid not in (SET_IDS_CH0 if c == CSET else GET_IDS_CH0):
                raise Refused("custom value %d is not allowed" % vid)
        elif ch == CH_RGB:
            if vid not in SET_IDS_CH3:
                raise Refused("lighting value %d" % vid)
        else:
            raise Refused("channel %d" % ch)


def pad(*b):
    b = bytes(b)
    return b + bytes(PKT - len(b))


class Link:
    """one packet at a time, whitelisted, with busy handling. transport: xfer(bytes32) -> bytes32 and
    sleep(seconds)."""

    def __init__(self, transport, busy_timeout=60.0, log=None):
        self.t = transport
        self.busy_timeout = busy_timeout
        self.log = log or (lambda s: None)
        self.sent = 0

    def xfer(self, p):
        p = bytes(p) + bytes(max(0, PKT - len(p)))
        guard(p)
        waited, delay = 0.0, 0.02
        while True:
            a = bytes(self.t.xfer(p))
            self.sent += 1
            if len(a) != PKT:
                raise BackupError("short answer (%d bytes)" % len(a))
            if a[0] != UNHANDLED:
                return a
            if p[0] != GET_PROTO:
                probe = bytes(self.t.xfer(pad(GET_PROTO)))
                self.sent += 1
                if probe[0] != UNHANDLED:
                    raise Unhandled("0x%02X %s" % (p[0], p[1:4].hex()))
            if waited >= self.busy_timeout:
                raise BackupError("keyboard busy for %.0f s (answers 0xFF); is a write stuck or the VIA app open?" % waited)
            self.log("busy, retry in %.2f s" % delay)
            self.t.sleep(delay)
            waited += delay
            delay = min(delay * 2, 0.5)

    # --- value helpers
    def cget(self, ch, vid, *args):
        return self.xfer(pad(CGET, ch, vid, *args))

    def cset(self, ch, vid, *args):
        a = self.xfer(pad(CSET, ch, vid, *args))
        return a

    def save(self, ch):
        self.xfer(pad(CSAVE, ch))

    def wait_idle(self, has_pending=True, timeout=120.0, interval=0.05):
        """poll custom value 36 until 0 (a deferred save / Apply / write has finished): -> "ok", "failed"
        (2: flash writes latched off, nothing will ever be saved in this session) or None (no id 36);
        raises SaveTimeout"""
        if not has_pending:
            self.t.sleep(3.0)   # v1.0.0: no way to see it: settle time of the 1 s save delay plus the flash write
            return None
        waited = 0.0
        while True:
            v = self.cget(CH_CUSTOM, ID_PENDING)[3]
            if v == 0:
                return "ok"
            if v == PENDING_FAILED:
                return "failed"
            if waited >= timeout:
                raise SaveTimeout("the keyboard is still saving after %.0f s" % waited)
            self.t.sleep(interval)
            waited += interval


# ------------------------------------------------------------------------------------------ dump
def hexs(b):
    return bytes(b).hex()


def read_buf(link, cmd, size):
    out = bytearray()
    while len(out) < size:
        n = min(CHUNK, size - len(out))
        a = link.xfer(pad(cmd, len(out) >> 8, len(out) & 255, n))
        out += a[4:4 + n]
    return bytes(out)


def read_perkey(link, warnings):
    """-> dict(source, hex[, ...]); id 37 (v1.1.0), else the painter (id 1): hue and saturation only"""
    try:
        raw = bytearray()
        while len(raw) < PK_BYTES:
            n = min(PK_CHUNK, PK_BYTES - len(raw))
            a = link.cget(CH_CUSTOM, ID_PK_RAW, len(raw), n)
            raw += a[5:5 + n]
        return {"source": "raw", "hex": hexs(raw)}
    except Unhandled:
        warnings.append("firmware without custom value 37: per-key colours read through the painter (hue and "
                        "saturation only); dimmed or switched-off keys are restored as fully lit")
    hs = bytearray()
    for first in range(0, PK_LEDS, PAINT_LEDS):
        n = min(PAINT_LEDS, PK_LEDS - first)
        a = link.cget(CH_CUSTOM, ID_PAINT, first, n)
        hs += a[5:5 + 2 * n]
    return {"source": "painter", "hex": hexs(hs)}


def settle_state(link, timeout=SETTLE_TIMEOUT):
    """-> "ok" (id 36 = 0), "failed" (2), "timeout", or None (firmware without id 36)"""
    try:
        return link.wait_idle(True, timeout=timeout)
    except Unhandled:
        return None
    except SaveTimeout:
        return "timeout"


def dump(link, settle_timeout=SETTLE_TIMEOUT):
    w = []
    d = {"format": FORMAT, "created": datetime.datetime.now().isoformat(timespec="seconds"), "warnings": w}
    # only what the keyboard reports as saved is a backup: wait for id 36 = 0 first
    st = settle_state(link, settle_timeout)
    d["persisted"] = None if st is None else st == "ok"
    if st == "failed":
        w.append(NOT_PERSISTED_MSG + " This file holds that RAM state.")
    elif st == "timeout":
        w.append("THE KEYBOARD WAS STILL SAVING after %.0f s: the values read may not be in flash yet "
                 "(persisted: false); dump again with the keyboard idle" % settle_timeout)
    elif st is None:
        w.append("firmware without save-pending (id 36): cannot tell whether the values are in flash; "
                 "only a dump taken after a replug proves it")
    d["via_protocol"] = (lambda a: (a[1] << 8) | a[2])(link.xfer(pad(GET_PROTO)))
    fw = link.cget(CH_CUSTOM, ID_FW)[3]
    d["fw_code"] = fw
    d["fw_version"] = "%d.%d.%d" % (fw // 100, fw // 10 % 10, fw % 10)
    d["layers"] = link.xfer(pad(LAYER_COUNT))[1]
    d["rows"], d["cols"] = 6, 17
    d["macro_count"] = link.xfer(pad(MACRO_COUNT))[1]
    a = link.xfer(pad(MACRO_SIZE))
    d["macro_size"] = (a[1] << 8) | a[2]
    d["keymap_hex"] = hexs(read_buf(link, KEYMAP_GET, d["layers"] * d["rows"] * d["cols"] * 2))
    d["macros_hex"] = hexs(read_buf(link, MACRO_GET, d["macro_size"]))
    a = link.xfer(pad(GET_KB, KB_LAYOUT_OPTIONS))
    d["layout_options"] = int.from_bytes(a[2:6], "big")
    d["lighting"] = {
        "brightness": link.cget(CH_RGB, 1)[3], "effect": link.cget(CH_RGB, 2)[3], "speed": link.cget(CH_RGB, 3)[3],
        "hue": link.cget(CH_RGB, 4)[3], "sat": link.cget(CH_RGB, 4)[4]}
    d["g80"] = {str(i): link.cget(CH_CUSTOM, i)[3] for i in G80_IDS}
    if link.cget(CH_CUSTOM, ID_UNSAVED)[3]:
        w.append("the keyboard holds painted key colours that were not applied; the backup holds that unsaved state")
    d["perkey"] = read_perkey(link, w)
    try:
        d["diag"] = {"page0": hexs(link.cget(CH_CUSTOM, ID_DIAG, 0)[3:PKT]), "page1": hexs(link.cget(CH_CUSTOM, ID_DIAG, 1)[3:PKT])}
    except Unhandled:
        d["diag"] = None
    return d


# ------------------------------------------------------------------------------------------ restore
COMPARE_KEYS = ("keymap_hex", "macros_hex", "layout_options", "lighting", "g80", "perkey")


def preflight(link, want):
    a = link.xfer(pad(GET_PROTO))   # raises BackupError when the keyboard stays busy
    cur = {"via_protocol": (a[1] << 8) | a[2], "layers": link.xfer(pad(LAYER_COUNT))[1],
           "macro_count": link.xfer(pad(MACRO_COUNT))[1]}
    b = link.xfer(pad(MACRO_SIZE))
    cur["macro_size"] = (b[1] << 8) | b[2]
    for k, v in cur.items():
        if want.get(k) != v:
            raise BackupError("the file does not fit this keyboard: %s is %s here, %s in the file" % (k, v, want.get(k)))
    return link.cget(CH_CUSTOM, ID_FW)[3]


def write_chunks(link, cmd, cur, new, has_pending):
    """send only the 28-byte chunks that differ; returns the number of packets"""
    n = 0
    for off in range(0, len(new), CHUNK):
        c = new[off:off + CHUNK]
        if cur[off:off + CHUNK] != c:
            link.xfer(pad(cmd, off >> 8, off & 255, len(c), *c))
            link.wait_idle(has_pending)
            n += 1
    return n


def restore(link, d, dry=False, backup_dir=None, allow_fw=False, log=print):
    if d.get("format") != FORMAT:
        raise BackupError("not a %s file" % FORMAT)
    fw_now = preflight(link, d)
    if fw_now != d.get("fw_code") and not allow_fw:
        raise BackupError("firmware %s in the file, %d here: use --allow-fw-mismatch to restore anyway" % (d.get("fw_version"), fw_now))
    cur = dump(link)
    has_pending = True
    try:
        link.cget(CH_CUSTOM, ID_PENDING)
    except Unhandled:
        has_pending = False
        log("note: firmware without save-pending (id 36): fixed settle times")
    plan = diff_dumps(cur, d)
    for p in plan:
        log("differs: " + p)
    if cur["persisted"] is False and not dry:
        # latched (or a save that never ends): nothing written now would reach the flash
        raise NotPersisted(NOT_PERSISTED_MSG if link.cget(CH_CUSTOM, ID_PENDING)[3] == PENDING_FAILED
                           else "the keyboard is still saving after %.0f s: nothing written" % SETTLE_TIMEOUT)
    if dry:
        log("dry run: nothing written (%d differences)" % len(plan))
        return plan
    # 0. automatic backup of the state we are about to overwrite
    bdir = backup_dir or os.getcwd()
    os.makedirs(bdir, exist_ok=True)
    bpath = os.path.join(bdir, "pre-restore-%s.json" % datetime.datetime.now().strftime("%Y%m%d-%H%M%S"))
    with open(bpath, "w", encoding="utf-8") as f:
        json.dump(cur, f, indent=1)
    log("current state saved to " + bpath)
    # 1. keymap, 2. macros: only the chunks that differ, each waited for
    write_chunks(link, KEYMAP_SET, bytes.fromhex(cur["keymap_hex"]), bytes.fromhex(d["keymap_hex"]), has_pending)
    write_chunks(link, MACRO_SET, bytes.fromhex(cur["macros_hex"]), bytes.fromhex(d["macros_hex"]), has_pending)
    if cur["layout_options"] != d["layout_options"]:
        link.xfer(pad(SET_KB, KB_LAYOUT_OPTIONS, *d["layout_options"].to_bytes(4, "big")))
        link.wait_idle(has_pending)
    # 3. g80 values (RAM) then one save
    changed = False
    for k in G80_IDS:
        if cur["g80"][str(k)] != d["g80"][str(k)]:
            link.cset(CH_CUSTOM, k, d["g80"][str(k)])
            changed = True
    if changed:
        link.save(CH_CUSTOM)
        link.wait_idle(has_pending)
    # 4. per-key table
    if pk_differs(cur["perkey"], d["perkey"]):
        restore_perkey(link, cur["perkey"], d["perkey"], has_pending, log)
    # 5. lighting
    lc, ld = cur["lighting"], d["lighting"]
    if lc != ld:
        for vid, keys in ((1, ("brightness",)), (2, ("effect",)), (3, ("speed",)), (4, ("hue", "sat"))):
            if any(lc[k] != ld[k] for k in keys):
                link.cset(CH_RGB, vid, *[ld[k] for k in keys])
        link.save(CH_RGB)
        link.wait_idle(has_pending)
    # 6. settle, then read everything back
    link.wait_idle(has_pending)
    after = dump(link)
    bad = diff_dumps(after, d)
    if bad:
        raise BackupError("verification failed, differences left: " + "; ".join(bad))
    if after["persisted"] is False:
        raise NotPersisted("the values read back are right but " + NOT_PERSISTED_MSG)
    if after["persisted"] is None:
        log("warning: firmware without save-pending (id 36): replug the keyboard and run diff to prove the restore is in flash")
    log("restore verified: %d settings groups written, read back identical" % len(plan))
    return plan


def restore_perkey(link, cur, new, has_pending, log):
    if new["source"] == "painter" and cur["source"] == "raw":   # file from v1.0.0 onto a raw-capable firmware: fully lit keys
        hs = bytes.fromhex(new["hex"])
        raw = b"".join(bytes([hs[2 * i], (hs[2 * i + 1] // 17) << 4 | 15]) for i in range(PK_LEDS))
        new = {"source": "raw", "hex": raw.hex()}
    if new["source"] == "raw" and cur["source"] == "raw":
        a, b = bytes.fromhex(cur["hex"]), bytes.fromhex(new["hex"])
        for off in range(0, PK_BYTES, PK_CHUNK):
            c = b[off:off + PK_CHUNK]
            if a[off:off + PK_CHUNK] != c:
                link.cset(CH_CUSTOM, ID_PK_RAW, off, len(c), *c)
        link.cset(CH_CUSTOM, ID_APPLY, 1)
    else:
        # painter path: hue + saturation of every LED, all lit (value 15); the effect first, so that the
        # first stroke does not take a snapshot of another effect
        if new["source"] == "raw":
            raw = bytes.fromhex(new["hex"])
            hs = b"".join(bytes([raw[2 * i], (raw[2 * i + 1] >> 4) * 17]) for i in range(PK_LEDS))
            log("warning: this firmware has no raw per-key access: dimmed or off keys come back fully lit")
        else:
            hs = bytes.fromhex(new["hex"])
        link.cset(CH_RGB, 2, PER_KEY_EFFECT)
        link.cset(CH_CUSTOM, ID_PAINT_OFF, 0)
        for first in range(0, PK_LEDS, PAINT_LEDS):
            n = min(PAINT_LEDS, PK_LEDS - first)
            link.cset(CH_CUSTOM, ID_PAINT, first, n, *hs[2 * first:2 * (first + n)])
        link.cset(CH_CUSTOM, ID_APPLY, 1)
    # Apply is stored behind the write gate: unsaved (34) goes to 0 when the write runs
    waited = 0.0
    while link.cget(CH_CUSTOM, ID_UNSAVED)[3]:
        if waited > 120:
            raise BackupError("key colours still unsaved after Apply")
        link.t.sleep(0.05)
        waited += 0.05
    link.wait_idle(has_pending)


def diff_dumps(a, b):
    """human readable differences between two dump dicts (a = keyboard, b = file)"""
    out = []
    for k in COMPARE_KEYS:
        if k == "perkey":
            if pk_differs(a[k], b[k]):
                out.append(k + ": " + _pk_summary(a[k], b[k]))
        elif a[k] != b[k]:
            if k.endswith("_hex"):
                x, y = bytes.fromhex(a[k]), bytes.fromhex(b[k])
                n = sum(1 for i in range(0, max(len(x), len(y)), CHUNK) if x[i:i + CHUNK] != y[i:i + CHUNK])
                out.append("%s: %d of %d packets differ" % (k, n, (len(y) + CHUNK - 1) // CHUNK))
            elif isinstance(a[k], dict):
                out.append("%s: %s" % (k, ", ".join("%s %s->%s" % (i, a[k][i], b[k].get(i)) for i in a[k] if a[k][i] != b[k].get(i))))
            else:
                out.append("%s: %s -> %s" % (k, a[k], b[k]))
    return out


def pk_differs(a, b):
    """same source: the bytes; painter against raw: hue and saturation only"""
    if a["source"] == b["source"]:
        return a["hex"] != b["hex"]
    return _hs(a) != _hs(b)


def _hs(p):
    raw = bytes.fromhex(p["hex"])
    if p["source"] == "raw":
        return [(raw[2 * i], raw[2 * i + 1] >> 4) for i in range(PK_LEDS)]
    return [(raw[2 * i], raw[2 * i + 1] // 17) for i in range(PK_LEDS)]


def _pk_summary(a, b):
    n = sum(1 for x, y in zip(_hs(a), _hs(b)) if x != y)
    if a["source"] == b["source"] == "raw":
        ra, rb = bytes.fromhex(a["hex"]), bytes.fromhex(b["hex"])
        n = max(n, sum(1 for i in range(PK_LEDS) if ra[2 * i:2 * i + 2] != rb[2 * i:2 * i + 2]))
    return "%d of %d LEDs differ" % (n, PK_LEDS)


# ------------------------------------------------------------------------------------------ hidapi
class HidTransport:
    """hidapi transport: the raw HID interface (usage page 0xFF60, usage 0x61) of 4758:0080"""

    def __init__(self, timeout_ms=40000):
        try:
            import hid
        except ImportError:
            sys.exit("missing module 'hid': install it with  pip install hidapi")
        paths = [d["path"] for d in hid.enumerate(VID, PID) if d.get("usage_page") == USAGE_PAGE and d.get("usage") == USAGE]
        if not paths:
            sys.exit("no Galaxy80 raw HID interface (4758:0080, 0xFF60/0x61) found: cable plugged in? VIA app closed?")
        self.timeout = timeout_ms
        if hasattr(hid, "device"):
            self.dev = hid.device()
            self.dev.open_path(paths[0])
            self._w = lambda b: self.dev.write(b)
            self._r = lambda: self.dev.read(PKT, self.timeout)
        else:
            self.dev = hid.Device(path=paths[0])
            self._w = lambda b: self.dev.write(bytes(b))
            self._r = lambda: self.dev.read(PKT, self.timeout)

    def xfer(self, p):
        self._w(bytes([0]) + bytes(p))
        r = self._r()
        if not r:
            raise BackupError("no answer within %d s" % (self.timeout // 1000))
        return bytes(r)

    def sleep(self, s):
        time.sleep(s)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("cmd", choices=["dump", "restore", "diff"])
    ap.add_argument("file")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--backup-dir", default=None)
    ap.add_argument("--allow-fw-mismatch", action="store_true")
    a = ap.parse_args(argv)
    link = Link(HidTransport(), log=lambda s: print("  " + s, file=sys.stderr))
    try:
        if a.cmd == "dump":
            d = dump(link)
            with open(a.file, "w", encoding="utf-8") as f:
                json.dump(d, f, indent=1)
            for w in d["warnings"]:
                print("warning: " + w)
            print("saved %s (firmware %s, %d packets)" % (a.file, d["fw_version"], link.sent))
            if d["persisted"] is False:
                print("\n" + "!" * 78 + "\n!! NOT PERSISTED: this dump is RAM state, not proven to be in flash\n" + "!" * 78, file=sys.stderr)
                return EXIT_NOT_PERSISTED
        else:
            d = json.load(open(a.file, encoding="utf-8"))
            if a.cmd == "diff":
                diffs = diff_dumps(dump(link), d)
                print("\n".join(diffs) if diffs else "identical")
                return 1 if diffs else 0
            restore(link, d, dry=a.dry_run, backup_dir=a.backup_dir, allow_fw=a.allow_fw_mismatch)
    except NotPersisted as e:
        print("\n" + "!" * 78 + "\n!! NOT PERSISTED: %s\n" % e + "!" * 78, file=sys.stderr)
        return EXIT_NOT_PERSISTED
    except (BackupError, Refused, Unhandled) as e:
        print("error: %s" % e, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
