# Copyright 2026 gitgiovik
# SPDX-License-Identifier: GPL-2.0-or-later
"""Galaxy80 v1.1.0 batch B4: VIA ids 36 / 37, VIA json consistency and tools/g80_backup.py against the
emulated keyboard (via image) through tests/emulator/via_host.py.

    python -u test_backup_tool.py <fw_dir> [out_dir]

  F-VIA-4     via_json/galaxy80.json against the firmware: value ids 2..36 listed (37 is not), 33 / 34 / 35 / 36
              are read-only dropdowns, the version option equals G80_FW_VERSION and the id-33 answer, every
              listed id is answered (no 0xFF), ids 37 (in range) answered, out of range / 38 refused.
  T-VIA-37    id 37: raw per-key bytes read back, a write is RAM only and "unsaved" (34 = 1, 36 = 0) until
              Apply, then 34 = 0 and the table is in flash (survives a power cycle); out of range refused.
  T-BK-1      dump -> mutate (keymap, macros, g80 values, lighting, per-key + Apply) -> restore -> dump: equal;
              the automatic pre-restore backup holds the mutated state; read back equal after a power cycle.
  T-BK-2      busy handling: 0xFF answers are retried with growing sleeps (a plain 0x01 tells busy from
              unknown); unknown commands raise Unhandled at once; a keyboard busy for good gives BackupError.
  T-BK-3      fallback when id 36 / 37 are unknown (v1.0.0): per-key through the painter with a warning,
              restore works, fixed settle time.
  T-BK-4      keymap / macro packets are never larger than 28 bytes (guard and every packet sent).
  T-BK-5      0xAA, 0x06, 0x10, 0x0A, 0x0B and custom value 18 are refused by the guard and never sent in any run.
  T-BK-6      --dry-run sends no write; a firmware mismatch is refused.
  T-BK-7      flash writes latched off (wear_leveling_degraded, W4): id 36 reads 2; dump marks the file "persisted": false
              with a warning (main exits 3); restore refuses before any write (main exits 3); a latch that sets during a
              restore: written, read back equal, then NotPersisted (exit 3). Normal dumps say "persisted": true.
  T-BK-8      id 36 that never returns to 0: dump waits the bounded settle time, then "persisted": false with a warning.
"""
import os, sys, json, gc, tempfile, shutil
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, '..', '..', 'tools'))
from g80emu import *
from via_host import G80Via, parse_args, run_until, via_sync, boot_to_loop
import g80_backup as bk
try:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
except Exception:
    pass

FW, OUT, _opt, OUT_TMP = parse_args(sys.argv, 'backup')
NM = os.path.join(FW, 'nm_via.txt')
BIN = os.path.join(FW, 'epomaker_galaxy80_via.bin')
KBD = os.environ.get('G80_KBD') or os.path.normpath(os.path.join(HERE, '..', '..', 'keyboards', 'epomaker', 'galaxy80'))
results = []


def check(tid, name, ok, detail):
    results.append(dict(id=tid, name=name, result='PASS' if ok else 'FAIL', detail=detail))
    print('%s  %-9s %s :: %s' % ('PASS' if ok else 'FAIL', tid, name, detail), flush=True)


def mkm(path):
    gc.collect()
    m = G80Via(path, NM, stress=True)
    m.keep_reg_writes = m.keep_col_reads = m.keep_ct1_events = False
    return m


class EmuT:
    """tools/g80_backup.py transport on top of the emulator (lock-step, emulated time for sleep())"""
    def __init__(self, m, hide=()):
        self.m, self.hide, self.sent, self.slept = m, set(hide), [], 0.0

    def xfer(self, p):
        p = bytes(p)
        self.sent.append(p)
        if p[0] in (0x07, 0x08) and p[1] == 0 and p[2] in self.hide:
            return bytes([0xFF]) + p[1:]
        ans, r = via_sync(self.m, [list(p)], timeout_ms=60000)
        if not ans:
            raise TimeoutError('no answer to %s (%s)' % (p[:6].hex(), r))
        return bytes(ans[-1])

    def sleep(self, s):
        self.slept += s
        run_until(self.m, self.m.t_ms() + s * 1000.0, step=5.0)


def pk(*b):
    return list(b) + [0] * (32 - len(b))


def raw(m, *pkts):
    return via_sync(m, [pk(*p) for p in pkts], timeout_ms=60000)[0]


def settle(m):
    for _ in range(4000):
        a = raw(m, [0x08, 0, 36])
        if a and a[0][3] == 0:
            return True
        run_until(m, m.t_ms() + 20, step=5.0)
    return False


def same(a, b):
    return {k: v for k, v in a.items() if k not in ('created', 'warnings', 'diag')} == {k: v for k, v in b.items() if k not in ('created', 'warnings', 'diag')}


def save_img(m, name):
    p = os.path.join(OUT, name)
    open(p, 'wb').write(bytes(m.flash))
    return p


# ------------------------------------------------------------------ formatted base image
m0 = mkm(BIN)
run_until(m0, 1500, step=50.0)
BASE = save_img(m0, 'base_formatted_via.bin')
m0 = None

# ================================================================== F-VIA-4 / T-VIA-37
m = mkm(BASE)
boot_to_loop(m, 300)
j = json.load(open(os.path.join(KBD, 'via_json', 'galaxy80.json'), encoding='utf-8'))
items = []


def walk(n):
    if isinstance(n, dict):
        c = n.get('content')
        if isinstance(c, list) and len(c) == 3 and isinstance(c[0], str) and c[1] == 0:
            items.append(n)
        for v in n.values():
            walk(v)
    elif isinstance(n, list):
        for v in n:
            walk(v)


walk(j['menus'])
ids = sorted(n['content'][2] for n in items)
ver_h = open(os.path.join(KBD, 'g80_version.h')).read()
import re
ver = re.search(r'G80_FW_VERSION\s+"(\d)\.(\d)\.(\d)"', ver_h).groups()
code = int(ver[0]) * 100 + int(ver[1]) * 10 + int(ver[2])
by = {n['content'][2]: n for n in items}
ro = all(by[i]['type'] == 'dropdown' and ('read only' in by[i]['label'].lower()) for i in (33, 34, 35, 36, 38))
opt = [o for o in by[33]['options'] if o[1] == code]
fwcode = raw(m, [0x08, 0, 33])[0][3]
answered = []
for i in ids:
    if i == 1:
        continue
    a = raw(m, [0x08, 0, i])[0]
    answered.append((i, a[0]))
unh = [i for i, c in answered if c == 0xFF]
a37 = raw(m, [0x08, 0, 37, 0, 26])[0]
a37_end = raw(m, [0x08, 0, 37, 160, 26])[0]
a37_bad = raw(m, [0x08, 0, 37, 170, 26])[0]
a37_len = raw(m, [0x08, 0, 37, 0, 27])[0]
a38 = raw(m, [0x08, 0, 38])[0]
a38_set = raw(m, [0x07, 0, 38, 5])[0]       # id 38 (v1.1.1 flash check) is read-only: a set is ignored
a39 = raw(m, [0x08, 0, 39])[0]
ok = (ids == list(range(2, 37)) + [38] and 37 not in ids and ro and len(opt) == 1 and opt[0][0] == '.'.join(ver) and fwcode == code
      and not unh and a37[0] == 0x08 and a37_end[0] == 0x08 and a37_bad[0] == 0xFF and a37_len[0] == 0xFF and a38[0] == 0x08 and a38[3] == 0 and a38_set[0] == 0x07 and a39[0] == 0xFF)
check('F-VIA-4', 'via json against the firmware: ids 2..36 and 38 listed (37 hidden), 33..36 and 38 read-only, version option %s = id-33 answer %d, every listed id answered, 37 bounded, 38 answers op 0 (no flash failure), 39 refused' % ('.'.join(ver), code), ok,
      'ids=%s..%s n=%d ro=%s opt=%s fw=%s unhandled=%s 37:%02x/%02x/%02x/%02x 38:%02x' % (ids[0], ids[-1], len(ids), ro, opt, fwcode, unh, a37[0], a37_end[0], a37_bad[0], a37_len[0], a38[0]))

# T-VIA-37
tab0 = bytes(raw(m, [0x08, 0, 37, 0, 26])[0][5:31])
new = bytes(range(0x21, 0x21 + 26))
w = raw(m, [0x07, 0, 37, 4, 26] + list(new))[0]
rd = bytes(raw(m, [0x08, 0, 37, 4, 26])[0][5:31])
ram = bytes(m.ram_read(m.sym['g80_pk'], 186))
uns = raw(m, [0x08, 0, 34])[0][3]
bad = raw(m, [0x07, 0, 37, 170, 26] + [9] * 26)[0]
ram2 = bytes(m.ram_read(m.sym['g80_pk'], 186))
pend_before = raw(m, [0x08, 0, 36])[0][3]
settle(m)
flash_before = bytes(m.flash)
raw(m, [0x07, 0, 24, 1])
okp = settle(m)
uns2 = raw(m, [0x08, 0, 34])[0][3]
img = save_img(m, 'after_apply.bin')
m = None
m = mkm(img)
boot_to_loop(m, 300)
after = bytes(raw(m, [0x08, 0, 37, 4, 26])[0][5:31])
ok = (w[0] == 0x07 and rd == new and ram[4:30] == new and uns == 1 and bad[0] == 0xFF and ram2 == ram and okp and uns2 == 0 and after == new and tab0 != new)
check('T-VIA-37', 'id 37: write = RAM only and unsaved (34=1) until Apply, out of range refused and unchanged, stored by Apply, survives a power cycle', ok,
      'echo=%02x readback=%s ram=%s unsaved=%d bad=%02x apply_done=%s unsaved_after=%d after_reboot=%s pending_before=%d' % (w[0], rd == new, ram[4:30] == new, uns, bad[0], okp, uns2, after == new, pend_before))
m = None

# ================================================================== T-BK-1 round trip
m = mkm(BASE)
boot_to_loop(m, 300)
t = EmuT(m)
link = bk.Link(t)
A = bk.dump(link)
raw(m, [0x13, 0, 0, 28] + [0x00, 0x05] * 14)             # keymap chunk 0 (two layers' worth of A keycodes are not needed)
raw(m, [0x13, 0, 56, 6, 0x00, 0x06, 0x00, 0x07, 0x00, 0x08])
raw(m, [0x0F, 0, 0, 6, 1, 1, 0x61, 0x62, 0, 0])           # macro buffer
for vid, val in ((2, 1), (5, 1), (12, 7), (28, 2), (31, 1)):
    raw(m, [0x07, 0, vid, val])
raw(m, [0x09, 0])
raw(m, [0x07, 3, 1, 100], [0x07, 3, 3, 50], [0x07, 3, 4, 10, 200], [0x09, 3])
raw(m, [0x07, 0, 37, 0, 12, 1, 0x2F, 2, 0x3F, 3, 0x4F, 4, 0x5F, 5, 0x6F, 6, 0x7F], [0x07, 0, 24, 1])
settle(m)
B = bk.dump(link)
differs = bk.diff_dumps(B, A)
tmpb = tempfile.mkdtemp(prefix='g80bk_')
logs = []
sent0 = len(t.sent)
bk.restore(link, A, backup_dir=tmpb, log=logs.append)
C = bk.dump(link)
pre = [f for f in os.listdir(tmpb) if f.startswith('pre-restore-')]
pre_ok = bool(pre) and same(json.load(open(os.path.join(tmpb, pre[0]))), B)
img = save_img(m, 'after_restore.bin')
m = None
m2 = mkm(img)
boot_to_loop(m2, 300)
D = bk.dump(bk.Link(EmuT(m2)))
ok = (same(A, C) and same(A, D) and not same(A, B) and len(differs) >= 5 and pre_ok and not bk.diff_dumps(C, A)
      and A['persisted'] is True and C['persisted'] is True and D['persisted'] is True)
check('T-BK-1', 'dump -> mutate -> restore -> dump identical (also after a power cycle); the pre-restore backup holds the mutated state', ok,
      'mutation differs in: %s | restored==A %s, after reboot==A %s, pre-restore ok %s, packets sent in restore %d' % ('; '.join(differs)[:200], same(A, C), same(A, D), pre_ok, len(t.sent) - sent0))
ALL_SENT = list(t.sent)
RESTORE_LOGS = logs
m2 = None

# ================================================================== T-BK-2 busy handling (pure transport)
class FakeT:
    def __init__(self, busy_n, unknown_cmd=None, forever=False):
        self.busy_n, self.unknown_cmd, self.forever, self.sleeps, self.sent = busy_n, unknown_cmd, forever, [], []

    def xfer(self, p):
        self.sent.append(bytes(p))
        if self.unknown_cmd is not None and p[0] == self.unknown_cmd:
            return bytes([0xFF]) + p[1:]
        if self.forever or self.busy_n > 0:
            return bytes([0xFF]) + p[1:]
        return bytes(p[:1]) + bytes([0, 13]) + bytes(29)

    def sleep(self, s):
        self.sleeps.append(s)
        self.busy_n -= 1       # the open write finishes with time


ft = FakeT(4)
a = bk.Link(ft).xfer(bk.pad(0x01))
sl = ft.sleeps
ok1 = a[0] == 0x01 and len(sl) == 4 and sl == sorted(sl) and sl[-1] > sl[0] and len(ft.sent) == 5
ft = FakeT(0, unknown_cmd=0x08)
try:
    bk.Link(ft).cget(0, 37, 0, 26)
    ok2 = False
except bk.Unhandled:
    ok2 = not ft.sleeps and [s[0] for s in ft.sent] == [0x08, 0x01]
ft = FakeT(0, forever=True)
try:
    bk.Link(ft, busy_timeout=2.0).xfer(bk.pad(0x01))
    ok3 = False
except bk.BackupError as e:
    ok3 = sum(ft.sleeps) >= 2.0 and 'busy' in str(e)
ft = FakeT(3)    # busy while the unknown probe also fails: a real command is retried until it is answered
a = bk.Link(ft).xfer(bk.pad(0x11))
ok4 = a[0] == 0x11 and len(ft.sleeps) == 3
check('T-BK-2', '0xFF = busy: retried with growing backoff (probe 0x01 also 0xFF); unknown command -> Unhandled at once; busy for good -> BackupError after the timeout',
      ok1 and ok2 and ok3 and ok4, 'sleeps=%s unknown_ok=%s timeout_ok=%s cmd_busy_ok=%s' % (sl, ok2, ok3, ok4))

# ================================================================== T-BK-3 fallback without ids 36 / 37 (v1.0.0 behaviour)
m = mkm(BASE)
boot_to_loop(m, 300)
t3 = EmuT(m, hide=(36, 37))
l3 = bk.Link(t3)
A3 = bk.dump(l3)
raw(m, [0x07, 0, 1, 0, 4, 10, 255, 20, 255, 30, 255, 40, 255], [0x07, 0, 24, 1])   # painter strokes + Apply
raw(m, [0x07, 3, 1, 90], [0x09, 3])
settle(m)
B3 = bk.dump(l3)
logs3 = []
bk.restore(l3, A3, backup_dir=tmpb, log=logs3.append)
C3 = bk.dump(l3)
hsA, hsC = bk._hs(A3['perkey']), bk._hs(C3['perkey'])
ok = (A3['perkey']['source'] == 'painter' and any('without custom value 37' in w for w in A3['warnings']) and bk._hs(B3['perkey']) != hsA
      and hsA == hsC and C3['lighting'] == A3['lighting'] and C3['keymap_hex'] == A3['keymap_hex'] and t3.slept >= 3.0
      and any('without save-pending' in s for s in logs3))
check('T-BK-3', 'id 36 / 37 unknown (v1.0.0): per-key read and restored through the painter (hue + saturation) with a warning, fixed settle time', ok,
      'source=%s warnings=%d painter differs after mutation=%s restored hs equal=%s slept=%.1fs' % (A3['perkey']['source'], len(A3['warnings']), bk._hs(B3['perkey']) != hsA, hsA == hsC, t3.slept))
ALL_SENT += t3.sent
m = None

# ================================================================== T-BK-4 sizes, T-BK-5 forbidden commands
refused = []
for p in ([0x12, 0, 0, 29], [0x12, 0, 0, 255], [0x13, 0, 0, 29], [0x0E, 0, 0, 29], [0x0F, 0, 0, 200]):
    try:
        bk.guard(bk.pad(*p))
        refused.append(False)
    except bk.Refused:
        refused.append(True)
big = [p for p in ALL_SENT if p[0] in (0x12, 0x13, 0x0E, 0x0F) and p[3] > 28]
nbuf = sum(1 for p in ALL_SENT if p[0] in (0x12, 0x13, 0x0E, 0x0F))
okmax = max(p[3] for p in ALL_SENT if p[0] in (0x12, 0x13, 0x0E, 0x0F)) == 28
check('T-BK-4', 'keymap / macro packets: size > 28 refused by the guard; none of the %d buffer packets sent in the runs is larger (max 28)' % nbuf,
      all(refused) and not big and okmax, 'refused=%s oversize sent=%d max=%s' % (refused, len(big), okmax))

forb = []
for p in ([0xAA], [0xAA, 0x55, 0x55], [0x06], [0x10], [0x0A], [0x0B], [0x05, 0, 0, 0], [0x07, 0, 18, 1], [0x08, 0, 18], [0x07, 0, 17, 1], [0x03, 0x03, 0, 0, 0, 1], [0x09, 5]):
    try:
        bk.guard(bk.pad(*p))
        forb.append((p, 'ALLOWED'))
    except bk.Refused:
        pass
sent_bad = [p[:4].hex() for p in ALL_SENT if p[0] in (0xAA, 0x06, 0x10, 0x0A, 0x0B) or (p[0] in (0x07, 0x08) and p[1] == 0 and p[2] == 18)]
sent_ft = FakeT(0)
try:
    bk.Link(sent_ft).xfer(bk.pad(0xAA))
except bk.Refused:
    pass
check('T-BK-5', '0xAA (ISP magic), 0x06, 0x10, 0x0A, 0x0B, custom value 18 (and other unlisted commands) are refused before the transport; none of the %d packets of all runs is one' % len(ALL_SENT),
      not forb and not sent_bad and not sent_ft.sent, 'allowed=%s sent_bad=%s transport saw %d' % (forb, sent_bad, len(sent_ft.sent)))

# ================================================================== T-BK-6 dry run, fw mismatch, restore to a different layout refused
m = mkm(BASE)
boot_to_loop(m, 300)
t6 = EmuT(m)
l6 = bk.Link(t6)
A6 = bk.dump(l6)
raw(m, [0x07, 0, 2, 1], [0x09, 0])
settle(m)
n0 = len(t6.sent)
logs6 = []
plan = bk.restore(l6, A6, dry=True, log=logs6.append)
writes = [p for p in t6.sent[n0:] if p[0] in (0x07, 0x09, 0x13, 0x0F, 0x03)]
badfw = dict(A6, fw_code=A6['fw_code'] + 1, fw_version='9.9.9')
badgeo = dict(A6, layers=A6['layers'] + 1)
try:
    bk.restore(l6, badfw, backup_dir=tmpb, log=lambda s: None)
    e1 = None
except bk.BackupError as e:
    e1 = str(e)
try:
    bk.restore(l6, badgeo, backup_dir=tmpb, log=lambda s: None)
    e2 = None
except bk.BackupError as e:
    e2 = str(e)
w2 = [p for p in t6.sent[n0:] if p[0] in (0x13, 0x0F, 0x03, 0x09) or (p[0] == 0x07)]
ok = not writes and plan and e1 and 'allow-fw-mismatch' in e1 and e2 and 'does not fit' in e2 and not w2
check('T-BK-6', 'dry run sends no write; a firmware version or geometry mismatch is refused before any write', ok,
      'dry-run writes=%d plan=%s fw refusal=%s geometry refusal=%s writes after refusals=%d' % (len(writes), plan, bool(e1), bool(e2), len(w2)))
m = None

# ================================================================== T-BK-7 flash writes latched off (id 36 = 2)
def latch(mm, v=1):
    mm.uc.mem_write(mm.sym['wear_leveling_degraded'], bytes([v]))


class LatchAfter(EmuT):
    """sets the latch right after the first keymap write packet reaches the keyboard"""
    def xfer(self, p):
        a = super().xfer(p)
        if p[0] == 0x13 and not getattr(self, 'done', False):
            self.done = True
            latch(self.m)
        return a


m = mkm(BASE)
boot_to_loop(m, 300)
t7 = EmuT(m)
l7 = bk.Link(t7)
A7 = bk.dump(l7)
latch(m)
p36 = raw(m, [0x08, 0, 36])[0][3]
B7 = bk.dump(l7)
fpath = os.path.join(tmpb, 'latched.json')
saved_hid = bk.HidTransport
bk.HidTransport = lambda: t7
try:
    rc_dump = bk.main(['dump', fpath])
    F7 = json.load(open(fpath, encoding='utf-8'))
    raw(m, [0x07, 0, 2, 1], [0x09, 0])                 # a difference to restore (RAM only, latched)
    n0 = len(t7.sent)
    json.dump(A7, open(fpath, 'w', encoding='utf-8'))
    rc_rest = bk.main(['restore', fpath, '--backup-dir', tmpb])
    w7 = [p for p in t7.sent[n0:] if p[0] in (0x13, 0x0F, 0x03, 0x09) or (p[0] == 0x07)]
finally:
    bk.HidTransport = saved_hid
m = None
m = mkm(BASE)
boot_to_loop(m, 300)
t7b = LatchAfter(m)
l7b = bk.Link(t7b)
A7b = bk.dump(l7b)
raw(m, [0x13, 0, 0, 6, 0x00, 0x05, 0x00, 0x06, 0x00, 0x07], [0x07, 0, 5, 1], [0x09, 0])
settle(m)
try:
    bk.restore(l7b, A7b, backup_dir=tmpb, log=lambda s: None)
    e7 = None
except bk.NotPersisted as e:
    e7 = str(e)
C7b = bk.dump(l7b)
ok = (A7['persisted'] is True and p36 == 2 and B7['persisted'] is False and any('NOT survive' in s for s in B7['warnings'])
      and rc_dump == 3 and F7['persisted'] is False and rc_rest == 3 and not w7
      and getattr(t7b, 'done', False) and e7 and 'NOT survive' in e7 and not bk.diff_dumps(C7b, A7b) and C7b['persisted'] is False)
check('T-BK-7', 'latched flash (id 36 = 2): dump marked persisted=false + warning, exit 3; restore refused before any write, exit 3; '
      'latch during a restore: values written and read back, then NotPersisted', ok,
      'id36=%d dump persisted %s/%s rc %s; restore rc %s writes %d; mid-restore latch %s, error %s, read back equal %s' % (
          p36, A7['persisted'], B7['persisted'], rc_dump, rc_rest, len(w7), getattr(t7b, 'done', False), bool(e7),
          not bk.diff_dumps(C7b, A7b)))
m = None


# ================================================================== T-BK-8 save that never ends (pure transport)
class StuckT:
    def __init__(self):
        self.sleeps = []

    def xfer(self, p):
        if p[0] == 0x08 and p[1] == 0 and p[2] == 36:
            return bytes(p[:3]) + bytes([1]) + bytes(28)
        return bytes(p[:1]) + bytes([0, 13]) + bytes(29)

    def sleep(self, s):
        self.sleeps.append(s)


st8 = StuckT()
D8 = bk.dump(bk.Link(st8), settle_timeout=2.0)
ok = D8['persisted'] is False and any('STILL SAVING' in s for s in D8['warnings']) and 2.0 <= sum(st8.sleeps) <= 2.2
check('T-BK-8', 'id 36 stuck at 1: dump waits the bounded settle time, then persisted=false with a warning', ok,
      'persisted=%s waited %.2f s warnings=%s' % (D8['persisted'], sum(st8.sleeps), [s[:40] for s in D8['warnings']]))
shutil.rmtree(tmpb, ignore_errors=True)

json.dump(results, open(os.path.join(OUT, 'test_backup_tool_results.json'), 'w'), indent=1, default=str)
print('\nBACKUP SUMMARY: %d PASS, %d FAIL' % (sum(r['result'] == 'PASS' for r in results), sum(r['result'] == 'FAIL' for r in results)))
if OUT_TMP:
    shutil.rmtree(OUT, ignore_errors=True)
