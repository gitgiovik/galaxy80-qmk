# Copyright 2026 gitgiovik
# SPDX-License-Identifier: GPL-2.0-or-later
"""Galaxy80 v1.1.0 batch B2: EEPROM integrity (VIA image).

    python -u suite_eeprom_b2.py <fw_dir> [out_dir]

  T-WL-FAIL-*  a program of the boot-time consolidate_force (B4 image: invalid log entry) does not verify (BEGIN,
               scratch, main, PHASE2, hash): the boot keeps the cache (consolidated image + valid log prefix, QMK
               patch 0001) instead of zeros, wear_leveling_degraded + record flag FLASH_FAIL set, no wipe, no
               flash op after the failure (W4 latch); the next boot (flash good again) reads the same data and
               the one after it does 0 flash ops.
  T-WL-FAIL-rt the PHASE2 word of a runtime consolidation (deferred save that fills the log) does not verify:
               latched (0 ops after), flag set; the reboot gives the data of the consolidation start (never the
               defaults), the 2nd reboot 0 ops.
  T-W4         a runtime consolidation fails its first scratch verify, then 20 settings writes: 0 flash ops after the
               failure (no entry AND-merged over the old log: every program of the run lands on an erased line);
               reboot: user data kept, no wipe.
  T-H2         Fn+Backspace held 5 s (factory reset): the whole boot-time re-initialisation (erases + programs) is over
               before USB is first touched; cause FRST, wipe reason FRST, data = the defaults.
  T-FRST-1     Fn+Backspace released during the white flashes (3.5 s), and Fn released with Backspace still held:
               red flashes, no reset, 0 flash ops; the LEDs (rgb suspend state set before) are lit for the flashes.
  T-FRST-2     EE_CLR (QK_CLEAR_EEPROM, set from VIA) tapped: nothing; held 5 s: factory reset (cause FRST, wipe FRST).
  T-LVD-BOOT   SYS0_LVDCTRL = 0xC002 written once, in board_init, before the first flash op and before USB.
  T-E3         (typing 14 taps 200 ms apart) a deferred save that will consolidate (log free < 320 B) waits for 2 s of matrix quiet; with room in
               the log it waits only the 250 ms gate.
"""
import os, sys, json, gc, struct, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pc_common import *
from via_host import parse_args, run_until, boot_to_loop
try:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
except Exception:
    pass

FW, OUT, opt, OUT_TMP = parse_args(sys.argv, 'b2')
NM = os.path.join(FW, 'nm_via.txt')
results = []
t_start = time.time()
C_FRST = 8
W_NONE, W_EE, W_VIA, W_FRST, W_MAGIC, W_LAYOUT, W_WLFAIL = range(7)
FN, BKSP, PAUS, A_KEY = (5, 11), (1, 13), (0, 16), (3, 1)
EE_CLR = 0x7C03


def check(tid, name, ok, detail):
    results.append(dict(id=tid, name=name, result='PASS' if ok else 'FAIL', detail=detail))
    print('%s  %-13s %s :: %s' % ('PASS' if ok else 'FAIL', tid, name, detail), flush=True)


def new_words(mm, a, w):
    """(address, value) of each word a program changes (v1.1.1 programs whole pages, re-writing the words a page
    already holds: the predicates look at what a program adds, whatever the flash controller model)"""
    return [(a + 4 * i, v) for i, v in enumerate(w) if struct.unpack_from('<I', mm.flash, a + 4 * i)[0] != v]


class FailRec(Rec):
    """Rec with an injectable program failure: every program op for which fail(m, addr, words) is true (a genuine
    fault: v1.1.1 retries a failed page program after an erase, so the retry fails too) is recorded in fail_hits
    but leaves the cells as they are, so its read-back fails."""
    def __init__(self, *a, fail=None, **k):
        self.fail = fail
        self.fail_hits = []
        super().__init__(*a, **k)

    def fmc_start(self, pc):
        ctrl = self.reg[FMC + 8]
        addr = self.reg[FMC + 0x10]
        if (ctrl & 3) == 1 and self.fail is not None and self.fail(self, addr, list(self.flash_buf)):
            self.fail_hits.append((round(self.t_ms(), 3), addr, list(self.flash_buf), self.boot_index))
            self.note('INJECT: program at %#x does not verify' % addr)
            self.flash_buf = []
            return
        super().fmc_start(pc)


TMP = os.path.join(OUT, 'b2_tmp_%d.bin' % os.getpid())


def mkf(flash, fail=None, stress=True, **kw):
    write_img(TMP, flash)
    gc.collect()
    m = FailRec(TMP, NM, fail=fail, stress=stress, snap_cache=True, **kw)
    m.keep_reg_writes = m.keep_col_reads = m.keep_ct1_events = False
    return m


def diag(m):
    b = m.ram_read(m.sym['g80_diag'], 40)
    return dict(cause=b[0], wipe=b[18], flags=b[19])


def degraded(m):
    return m.ram_read(m.sym['wear_leveling_degraded'], 1)[0]


def markers_ok(c):
    return c[0:2] == b'\xe3\xfe' and c[37:40] == bytes([0x26, 0x10, 0x20]) and c[41] == 0xA8


def ok_sys(m):
    return not m.faults and m.isp is None and not m.lockup


def ops_after(m, t, page=None):
    """ops after t; the erases of page (the sector of the last failing program: the verified erase that ends in the
    latch) are not counted"""
    return [o for o in m.oprec if o[3] > t and not (o[0] == 'E' and o[1] == page)]


def erased_programs(start_flash, oprec):
    """every recorded program lands on 0xFFFFFFFF lines: -> list of violations (addr)"""
    f = bytearray(start_flash)
    bad = []
    for o in oprec:
        if o[0] == 'E':
            p = o[1] & ~63
            f[p:p + 64] = b'\xff' * 64
        else:
            for i, w in enumerate(o[2]):
                p = o[1] + 4 * i
                old = struct.unpack_from('<I', f, p)[0]
                if old != 0xFFFFFFFF and old != w:      # (a whole-page program re-writes the words it holds)
                    bad.append(hex(p))
                struct.pack_into('<I', f, p, w if FMC_PROG != 'and_words' else old & w)
    return bad


def wl_next(mm):
    return ((struct.unpack('<I', mm.ram_read(mm.sym['g80_config'], 4))[0] >> 22) + 1) & 3


def at(m, t, fn):
    out = {}
    m.inject.append((t, lambda mm: out.__setitem__('v', fn(mm))))
    return out


B = Bench(FW, OUT)
D, P0 = B.D, B.P0
m = B.booted(P0, 30)
C_P0 = m.wl_cache()
m = None
gc.collect()
B4 = B.b4_image()

# ------------------------------------------------------------------ T-WL-FAIL at boot
preds = {
    'BEGIN': lambda mm, a, w: ST0 <= a < WL0 and ST_BEGIN in [v for _, v in new_words(mm, a, w)],
    'scratch': lambda mm, a, w: AUX0 <= a < ST0,
    'main': lambda mm, a, w: WL0 <= a < WL0 + 1024,
    'PHASE2': lambda mm, a, w: ST0 <= a < WL0 and ST_PHASE2 in [v for _, v in new_words(mm, a, w)],
    'hash': lambda mm, a, w: any(p in (WL0 + 1024, WL0 + 1028) for p, _ in new_words(mm, a, w)),
}
exp = model_boot(B4)['cache']
for name, pred in preds.items():
    m = mkf(B4, fail=pred)
    boot_to_loop(m, 300)
    hit = m.fail_hits[-1:]
    t_f = hit[0][0] if hit else 1e9
    d = diag(m)
    cache, dg, ok1 = m.wl_cache(), degraded(m), m.first_main_loop_t is not None and ok_sys(m)
    after = len(ops_after(m, t_f, hit[0][1] & ~63 if hit else None))
    fl = bytes(m.flash)
    m = None
    r1, r2 = boot_twice(TMP, NM, fl, 50)
    check('T-WL-FAIL-' + name, 'boot consolidate_force, %s program does not verify: cache kept (= consolidated + valid log '
          'prefix), degraded + FLASH_FAIL flag, no wipe, 0 ops after the failure; reboot reads the same data, 2nd reboot 0 ops' % name,
          bool(hit) and ok1 and cache == exp == C_P0 and dg == 1 and d['flags'] & 1 and d['wipe'] == W_NONE and after == 0
          and r1['ok'] and r1['cache'] == exp and r2['ok'] and r2['ops'] == 0 and r2['cache'] == exp,
          'hit %s; cache == P0 %s; degraded %d flags %#x wipe %d; ops after %d; reboot ok %s same %s ops %d; 2nd ops %d same %s' % (
              [(t, hex(a)) for t, a, _, _ in hit], cache == exp, dg, d['flags'], d['wipe'], after, r1['ok'],
              r1['cache'] == exp, r1['ops'], r2['ops'], r2['cache'] == r1['cache']))
    gc.collect()


# ------------------------------------------------------------------ runtime consolidation failures
def runtime_fail(pred, extra_writes=0):
    m = mkf(P0, fail=lambda mm, a, w: mm.first_main_loop_t is not None and mm.t_ms() > 200 and pred(mm, a, w))
    boot_to_loop(m, 100)
    prefill(m, 4)
    run_until(m, m.t_ms() + 20)
    pre = bytes(m.flash)
    n0 = len(m.oprec)
    m.call('g80_wl_mode_set', wl_next(m), max_insn=5000000)
    m.call('rgb_matrix_sethsv_noeeprom', 10, 200, 77, max_insn=5000000)
    m.uc.mem_write(m.sym['g80_save_rgb'], b'\x01')
    run_until(m, m.t_ms() + 4000, step=5.0)
    hit = m.fail_hits[-1:]
    t_f = hit[0][0] if hit else 1e9
    pg = hit[0][1] & ~63 if hit else None
    after_fail = len(ops_after(m, t_f, pg))
    for i in range(extra_writes):
        m.call('eeconfig_update_kb', 0x1000 + i * 0x101, max_insn=50000000)
        run_until(m, m.t_ms() + 50)
    after_all = len(ops_after(m, t_f, pg))
    ops = m.oprec[n0:]
    i0 = next((i for i, o in enumerate(ops) if o[0] == 'E' or o[1] < WL0), None)
    C = ops[i0][5] if i0 is not None else None
    res = dict(hit=hit, after_fail=after_fail, after_all=after_all, d=diag(m), dg=degraded(m), ok=ok_sys(m),
               C=C, L=model_boot(apply_ops(pre, ops[:i0]))['cache'] if i0 is not None else None, pre=pre,
               merged=erased_programs(P0, m.oprec), flash=bytes(m.flash))
    m = None
    gc.collect()
    r1, r2 = boot_twice(TMP, NM, res['flash'], 50)
    res.update(r1=r1, r2=r2)
    return res


r = runtime_fail(lambda mm, a, w: ST0 <= a < WL0 and ST_PHASE2 in [v for _, v in new_words(mm, a, w)])
o = outcome(r['r1']['cache'], r['C'], r['L'], D) if r['C'] is not None else ('?', '?')
check('T-WL-FAIL-rt', 'runtime consolidation (deferred save fills the log), PHASE2 word does not verify: latched (0 ops after), '
      'FLASH_FAIL flag; reboot = data of the consolidation start (KEPT / LAST_LOST / PARTIAL), never the defaults; 2nd reboot 0 ops',
      bool(r['hit']) and r['after_fail'] == 0 and r['dg'] == 1 and r['d']['flags'] & 1 and r['ok'] and r['r1']['ok']
      and o[0] in ('KEPT', 'LAST_LOST', 'PARTIAL') and markers_ok(r['r1']['cache']) and r['r2']['ok'] and r['r2']['ops'] == 0
      and r['r2']['cache'] == r['r1']['cache'],
      'hit %s; ops after %d; degraded %d flags %#x; reboot outcome %s, markers ok %s; 2nd reboot ops %d' % (
          [(t, hex(a)) for t, a, _, _ in r['hit']], r['after_fail'], r['dg'], r['d']['flags'], o,
          markers_ok(r['r1']['cache']), r['r2']['ops']))

r = runtime_fail(lambda mm, a, w: AUX0 <= a < ST0, extra_writes=20)
kept = r['r1']['cache'][228:1024] == C_P0[228:1024] and r['r1']['cache'][42:228] == C_P0[42:228]
check('T-W4', 'runtime consolidation fails its first scratch verify, then 20 settings writes: 0 flash ops after the failure, '
      'every program of the run on an erased line (no AND-merged log entry); reboot: keymaps / macros / per-key kept, markers '
      'good, no wipe (wipe reason 0)',
      bool(r['hit']) and r['after_all'] == 0 and not r['merged'] and r['dg'] == 1 and r['d']['flags'] & 1 and r['r1']['ok']
      and kept and markers_ok(r['r1']['cache']) and r['r1']['cache'] != D and r['r2']['ops'] == 0,
      'hit %s; ops after the failure incl. 20 writes %d; programs on non-erased lines %s; reboot ok %s, VIA data kept %s, '
      'markers %s, 2nd reboot ops %d' % ([(t, hex(a)) for t, a, _, _ in r['hit']], r['after_all'], r['merged'][:4],
                                         r['r1']['ok'], kept, markers_ok(r['r1']['cache']), r['r2']['ops']))


# ------------------------------------------------------------------ factory reset
def frst_run(sched, t_end, pre_dark=False, eeclr=False, probes=()):
    m = mkf(P0, stress=True)
    boot_to_loop(m, 200)
    if eeclr:
        m.call('dynamic_keymap_set_keycode', 0, PAUS[0], PAUS[1], EE_CLR, max_insn=50000000)
        run_until(m, m.t_ms() + 100)
    if pre_dark:
        m.call('rgb_matrix_set_suspend_state', 1, max_insn=5000000)
    t0 = (int(m.t_ms()) // 100 + 3) * 100
    for a, b, k in sched:
        m.schedule.append((t0 + a, t0 + b, k))
    n0 = len(m.flash_ops)
    pr = {name: at(m, t0 + t, fn) for name, t, fn in probes}
    run_until(m, t0 + t_end, step=5.0)
    return m, t0, n0, pr


def fl(mm):
    return mm.ram_read(mm.sym['g80_fl'], 5)


probes = (('dark0', 100, lambda mm: mm.call('rgb_matrix_get_suspend_state') & 1),
          ('fl', 3300, fl), ('dark', 3300, lambda mm: mm.call('rgb_matrix_get_suspend_state') & 1),
          ('fl_red', 3650, fl))
m, t0, n0, pr = frst_run([(0, 3500, FN), (10, 3500, BKSP)], 8000, pre_dark=True, probes=probes)
ok_a = (not m.resets and len(m.flash_ops) == n0 and pr['fl']['v'][2:] == b'\xff\xff\xff' and pr['dark0']['v'] == 1
        and pr['dark']['v'] == 0 and pr['fl_red']['v'][2:] == b'\xff\x00\x00' and m.ram_read(m.sym['g80_frst_running'], 1)[0] == 0
        and ok_sys(m))
det_a = 'resets %s, flash ops %d, white flashes %s, rgb dark before %s / during the flashes %s, red after release %s' % (
    m.resets, len(m.flash_ops) - n0, pr['fl']['v'].hex(), pr['dark0']['v'], pr['dark']['v'], pr['fl_red']['v'].hex())
m = None
m, t0, n0, pr = frst_run([(0, 3500, FN), (10, 5500, BKSP)], 8000, probes=(('fl_red', 3650, fl),))
ok_b = not m.resets and len(m.flash_ops) == n0 and pr['fl_red']['v'][2:] == b'\xff\x00\x00' and ok_sys(m)
det_b = 'Fn released at 3.5 s, Backspace held: resets %s, flash ops %d, flashes %s' % (m.resets, len(m.flash_ops) - n0, pr['fl_red']['v'].hex())
m = None
check('T-FRST-1', 'factory reset released during the white flashes (both keys, or Fn only): cancelled with red flashes, '
      'no reset, 0 flash ops; the white flashes lit even with the LEDs dark (rgb suspend) before', ok_a and ok_b,
      det_a + '; ' + det_b)

m, t0, n0, pr = frst_run([(0, 5200, FN), (10, 5200, BKSP)], 9500)
rs = [x for x in m.resets if x[1] == 'SYSRESETREQ']
t_r = rs[0][0] if rs else 1e9
boot_ops = [o for o in m.flash_ops if o[-1] > t_r]
usb = m.usb_first_write
d = diag(m)
cache = m.wl_cache()
same_def = cache[:19] == D[:19] and cache[23:] == D[23:]
check('T-H2', 'factory reset (Fn+Backspace 5 s): the boot-time re-initialisation is over before USB is first touched; '
      'cause FRST, wipe reason FRST, data = defaults',
      len(rs) == 1 and len(boot_ops) >= 100 and usb is not None and usb[1] == m.boot_index
      and max(o[-1] for o in boot_ops) < usb[0] and d['cause'] == C_FRST and d['wipe'] == W_FRST and same_def and ok_sys(m),
      'reset at +%s ms; reboot: %d flash ops from %.1f to %.1f ms, USB first touched at %s; cause %d wipe %d; defaults %s' % (
          round(t_r - t0) if rs else None, len(boot_ops), boot_ops[0][-1] if boot_ops else -1,
          boot_ops[-1][-1] if boot_ops else -1, usb, d['cause'], d['wipe'], same_def))
m = None

m, t0, n0, pr = frst_run([(0, 60, PAUS)], 6000, eeclr=True)
ok_t = not m.resets and len(m.flash_ops) == n0 and ok_sys(m)
det_t = 'tap: resets %s, flash ops %d' % (m.resets, len(m.flash_ops) - n0)
m = None
m, t0, n0, pr = frst_run([(0, 5200, PAUS)], 9500, eeclr=True)
rs = [x for x in m.resets if x[1] == 'SYSRESETREQ']
d = diag(m)
ok_h = len(rs) == 1 and 4400 < rs[0][0] - t0 < 5200 and d['cause'] == C_FRST and d['wipe'] == W_FRST and ok_sys(m)
det_h = 'held 5.2 s: reset at +%s ms, cause %d wipe %d' % (round(rs[0][0] - t0) if rs else None, d['cause'], d['wipe'])
m = None
check('T-FRST-2', 'EE_CLR tapped: no factory reset, 0 flash ops; held through the 3 s hold and the flashes: factory reset '
      '(cause FRST, wipe reason FRST)', ok_t and ok_h, det_t + '; ' + det_h)

# ------------------------------------------------------------------ T-LVD-BOOT
img = bytearray(open(B.bin, 'rb').read())
img[AUX0:WL1] = b'\xff' * (WL1 - AUX0)
write_img(TMP, img)
gc.collect()
m = Rec(TMP, NM)
m.keep_col_reads = m.keep_ct1_events = False
run_until(m, 3000, lambda mm: mm.first_main_loop_t is not None and mm.t_ms() > mm.first_main_loop_t + 100, step=10.0)
lvd = [(w[0], m.sym.func(w[2]), w[4]) for w in m.reg_writes if w[3] == SYS0 + 0x18]
f0 = m.flash_ops[0][-1] if m.flash_ops else None
usb = m.usb_first_write
check('T-LVD-BOOT', 'blank band (first boot formats it): SYS0_LVDCTRL = 0xC002 written once, in board_init, before the first '
      'flash op and before USB', len(lvd) == 1 and lvd[0][2] == 0xC002 and lvd[0][1] == 'board_init' and f0 is not None
      and lvd[0][0] < f0 and usb is not None and lvd[0][0] < usb[0],
      'LVDCTRL writes %s; first flash op %s ms; USB first touched %s' % ([(t, f, hex(v)) for t, f, v in lvd], f0, usb))
m = None


# ------------------------------------------------------------------ T-E3
def e3(fill):
    m = mkf(P0)
    boot_to_loop(m, 100)
    if fill:
        prefill(m, 100)
    run_until(m, m.t_ms() + 20)
    free = log_free(m)
    t0 = (int(m.t_ms()) // 100 + 3) * 100
    for i in range(14):
        m.schedule.append((t0 + 200 * i, t0 + 200 * i + 40, A_KEY))
    last = t0 + 200 * 13 + 40
    m.inject.append((t0 + 5, lambda mm: mm.call('g80_wl_mode_set', wl_next(mm), max_insn=5000000)))
    n0 = len(m.oprec)
    run_until(m, last + 4000, step=5.0)
    ops = m.oprec[n0:]
    first = ops[0][3] if ops else None
    m = None
    gc.collect()
    return free, (first - last) if first is not None else None, len(ops)


free_f, gap_f, n_f = e3(True)
free_e, gap_e, n_e = e3(False)
check('T-E3', 'deferred save while typing (14 taps 200 ms apart): log nearly full (free < 320 B) -> the save starts >= 2 s after '
      'the last key change; room in the log -> >= 250 ms (and < 1 s) after it',
      gap_f is not None and 2000 <= gap_f < 2600 and free_f < 320 and gap_e is not None and 250 <= gap_e < 1000 and free_e >= 320,
      'full: log free %d B, first op %s ms after the last release (%d ops); room: free %d B, first op %s ms after (%d ops)' % (
          free_f, None if gap_f is None else round(gap_f), n_f, free_e, None if gap_e is None else round(gap_e), n_e))

json.dump(results, open(os.path.join(OUT, 'suite_eeprom_b2_results.json'), 'w'), indent=1, default=str)
print('\nB2 SUMMARY: %d PASS, %d FAIL, wall %.0f s' % (sum(r['result'] == 'PASS' for r in results),
                                                    sum(r['result'] == 'FAIL' for r in results), time.time() - t_start), flush=True)
try:
    os.remove(TMP)
except OSError:
    pass
if OUT_TMP:
    import shutil
    shutil.rmtree(OUT, ignore_errors=True)
