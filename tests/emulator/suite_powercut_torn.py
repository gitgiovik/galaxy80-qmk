# Copyright 2026 gitgiovik
# SPDX-License-Identifier: GPL-2.0-or-later
"""Torn single log programs (v1.1.0 B2): a power cut inside ONE program of a write-log entry, never a full reset.

    python -u suite_powercut_torn.py <fw_dir> [out_dir] [--rand=N]

A program cut half-way leaves a bit-subset of the line it was writing (logical value v -> v & M, erased = 0). QMK
log entries carry no checksum, so a torn header still decodes as a valid entry, with a subset of its length and
address bits and of its first value byte. Writes on top of a user image (P0), each recorded op by op:
  kb      eeconfig_update_kb (4 B at 15: header + data word)
  layout  VIA layout options byte (40: header only)
  key     dynamic_keymap_set_keycode (2 B in the keymaps: header + data word)
  macro   one macro byte at 1007 (header only; 1007 = 0b1111101111 holds the bits of 0, 1 and 37..41)
For every program of every entry: N random masks (--rand, default 10) and the crafted masks that make a header decode
to the addresses of the eeconfig magic (0, 1), the VIA magic (37..39), the layout-options byte (40) and the layout
byte (41), whenever the real address holds those bits. Each torn image is booted twice. Checked:
  T-TORN      boots (no fault / ISP / reset), never a full reset (no full init, markers good after the boot),
              every byte is the old or the new value except at most one entry's worth (<= 5 contiguous bytes: the
              torn entry's own target), a bad magic is repaired (wipe reason EE / VIA repaired) and not wiped; the
              second boot does 0 flash ops and reads the same data.
  T-TORN-41   the torn header that lands on the layout byte (41) with another value: documented limitation. It reads
              as another EEPROM layout, so the VIA data (keymaps, macros, per-key, RGB, eeconfig_user) are
              re-initialised (wipe reason LAYOUT); eeconfig_kb and the eeconfig magic are kept. Checked: exactly that,
              never more.
  T-REPAIR    crafted complete entries: eeconfig magic overwritten -> EE repaired; VIA magic overwritten -> VIA
              repaired; both -> full init (MAGIC); every other byte kept in the repaired cases.
"""
import os, sys, json, gc, struct, time, random
from collections import Counter
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pc_common import *
from via_host import parse_args
try:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
except Exception:
    pass

FW, OUT, opt, OUT_TMP = parse_args(sys.argv, 'torn')
NM = os.path.join(FW, 'nm_via.txt')
NRAND = int(opt.get('rand', 10))
results = []
t_start = time.time()
W_NONE, W_EE, W_VIA, W_FRST, W_MAGIC, W_LAYOUT, W_WLFAIL, W_BLANK = range(8)
TARGETS = (0, 1, 37, 38, 39, 40, 41)


def check(tid, name, ok, detail):
    results.append(dict(id=tid, name=name, result='PASS' if ok else 'FAIL', detail=detail))
    print('%s  %-10s %s :: %s' % ('PASS' if ok else 'FAIL', tid, name, detail), flush=True)


def markers_ok(c):
    return c[0:2] == b'\xe3\xfe' and c[37:40] == bytes([0x26, 0x10, 0x20]) and c[41] == 0xA8


B = Bench(FW, OUT)
D, P0, TMP = B.D, B.P0, B.tmp


def boot1(flash):
    m = boot_img(TMP, NM, flash, 50)
    b = m.ram_read(m.sym['g80_diag'], 40)
    r = dict(ok=boot_ok(m), cache=m.wl_cache(), wipe=b[18], flags=b[19], ops=len(m.oprec), flash=bytes(m.flash))
    m = None
    gc.collect()
    return r


# ------------------------------------------------------------------ record the writes
m = B.booted(P0, 30)
WRITES = [('kb', lambda mm: mm.call('eeconfig_update_kb', 0x00A5C301, max_insn=50000000)),
          ('layout', lambda mm: mm.call('eeprom_update_byte', 40, 0x01, max_insn=50000000)),
          ('key', lambda mm: mm.call('dynamic_keymap_set_keycode', 1, 2, 7, 0x0007, max_insn=50000000)),
          ('macro', lambda mm: mm.call('eeprom_update_byte', 1007, 0x5A, max_insn=50000000))]
rec = []
for name, fn in WRITES:
    old = m.wl_cache()
    pre = bytes(m.flash)
    n0 = len(m.oprec)
    fn(m)
    ops = m.oprec[n0:]
    rec.append(dict(name=name, old=old, new=m.wl_cache(), pre=pre, ops=ops))
m = None
gc.collect()
for r in rec:
    assert r['ops'] and all(o[0] == 'P' and o[1] >= WL0 + LOG_START for o in r['ops']), (r['name'], r['ops'])


def entry_addr(v):
    return ((v & 7) << 16) | (((v >> 8) & 0xFF) << 8) | ((v >> 16) & 0xFF)


cases = []
rnd = random.Random(2026)
for r in rec:
    for k, o in enumerate(r['ops']):
        v = ~o[2][0] & 0xFFFFFFFF
        masks = [('rand', rnd.getrandbits(32)) for _ in range(NRAND)]
        if k == 0:                                         # header
            a = entry_addr(v)
            for t in TARGETS:
                if a & t == t:
                    masks.append(('->%d' % t, (v & 0xF8) | (t >> 16) | ((t >> 8) & 0xFF) << 8 | (t & 0xFF) << 16 | 0xFF << 24))
        for kind, msk in masks:
            cases.append((r, k, kind, msk))

tally, bad, hit41 = Counter(), [], []
for r, k, kind, msk in cases:
    o = r['ops'][k]
    v = ~o[2][0] & 0xFFFFFFFF
    f = apply_ops(r['pre'], r['ops'][:k])
    cell = struct.unpack_from('<I', f, o[1])[0]
    struct.pack_into('<I', f, o[1], cell & (~(v & msk) & 0xFFFFFFFF))
    r1 = boot1(bytes(f))
    r2 = boot1(r1['flash'])
    R, O, N = r1['cache'], r['old'], r['new']
    X = [i for i in range(1024) if R[i] != O[i] and R[i] != N[i]]
    if not r1['ok'] or not markers_ok(R):
        cls = 'BROKEN'
    elif r1['wipe'] in (W_FRST, W_MAGIC, W_WLFAIL, W_BLANK):
        cls = 'FULL_RESET'
    elif r1['wipe'] == W_LAYOUT:
        cls = 'LAYOUT'
    elif not X:
        cls = 'OLD' if R == O else 'NEW' if R == N else 'MIX'
    elif max(X) - min(X) < 5:
        cls = 'TORN_ENTRY'
    else:
        cls = 'BAD'
    if r1['wipe'] in (W_EE, W_VIA):
        cls += '+REPAIRED'
    tally[cls] += 1
    steady = r2['ok'] and r2['ops'] == 0 and r2['cache'] == R
    dec = entry_addr(v & msk) if k == 0 else None
    if cls == 'LAYOUT':
        hit41.append(dict(w=r['name'], k=k, kind=kind, dec=dec, kb=R[15:19] == O[15:19] and R[0:2] == O[0:2], steady=steady,
                          ln=(v & msk) >> 3 & 7 if k == 0 else None))
    elif cls.split('+')[0] not in ('OLD', 'NEW', 'MIX', 'TORN_ENTRY') or not steady:
        bad.append(dict(w=r['name'], k=k, kind=kind, mask=hex(msk), dec=dec, cls=cls, X=X[:8], wipe=r1['wipe'],
                        steady=steady, ops=(r1['ops'], r2['ops'])))

check('T-TORN', 'torn single log program (%d cases: %d writes, random + crafted masks hitting 0..1 / 37..41): boots, never a full '
      'reset, every byte old or new except <= one entry, a bad magic repaired, 2nd boot 0 ops' % (len(cases), len(rec)),
      not bad and tally['FULL_RESET'] == 0, 'classes %s; bad %d %s' % (dict(tally), len(bad), bad[:4]))
covers41 = [h for h in hit41 if h['dec'] is not None and h['dec'] <= 41 < h['dec'] + max(1, h['ln'] or 1)]
check('T-TORN-41', 'documented limitation: a torn header decoded onto the layout byte (41) reads as another layout -> VIA data '
      're-initialised (wipe LAYOUT), eeconfig magic and eeconfig_kb kept; only for headers that really decode onto 41',
      len(covers41) == len(hit41) and all(h['kb'] and h['steady'] for h in hit41),
      'LAYOUT cases %d (decoded onto 41: %d): %s' % (len(hit41), len(covers41), hit41[:6]))

# ------------------------------------------------------------------ T-REPAIR: complete crafted entries
m = B.booted(P0, 30)
end = model_boot(bytes(m.flash))['log_end']
C0 = m.wl_cache()
m = None
gc.collect()


def with_entries(flash, entries, at_addr):
    f = bytearray(flash)
    a = at_addr
    for addr, data in entries:
        h = (len(data) << 3) | (addr >> 16) | ((addr >> 8) & 0xFF) << 8 | (addr & 0xFF) << 16 | data[0] << 24
        words = [h] + ([struct.unpack('<I', (bytes(data[1:]) + b'\x00' * 4)[:4])[0]] if len(data) > 1 else [])
        for w in words:
            struct.pack_into('<I', f, WL0 + a, ~w & 0xFFFFFFFF)
            a += 4
    return bytes(f)


rep = {}
for name, ents, want in (('ee', [(0, b'\x12\x34')], W_EE), ('via', [(37, b'\x00\x00\x00')], W_VIA),
                         ('both', [(0, b'\x12\x34'), (37, b'\x00')], W_MAGIC)):
    r1 = boot1(with_entries(P0, ents, end))
    r2 = boot1(r1['flash'])
    same = r1['cache'] == C0
    rep[name] = dict(wipe=r1['wipe'], same=same, markers=markers_ok(r1['cache']), ok=r1['ok'], ops2=r2['ops'],
                     defaults=r1['cache'][228:1024] == D[228:1024])
    rep[name]['pass'] = (r1['ok'] and r1['wipe'] == want and markers_ok(r1['cache']) and r2['ops'] == 0
                         and (same if want != W_MAGIC else rep[name]['defaults']))
check('T-REPAIR', 'complete log entries over a magic: eeconfig magic -> EE repaired, VIA magic -> VIA repaired (every other byte '
      'kept, 1 log entry, 2nd boot 0 ops); both magics -> full init (MAGIC)', all(v['pass'] for v in rep.values()), str(rep))

json.dump(results, open(os.path.join(OUT, 'suite_powercut_torn_results.json'), 'w'), indent=1, default=str)
print('\nTORN SUMMARY: %d PASS, %d FAIL, wall %.0f s' % (sum(r['result'] == 'PASS' for r in results),
                                                      sum(r['result'] == 'FAIL' for r in results), time.time() - t_start), flush=True)
if OUT_TMP:
    import shutil
    shutil.rmtree(OUT, ignore_errors=True)
