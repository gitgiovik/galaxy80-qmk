# Copyright 2026 gitgiovik
# SPDX-License-Identifier: GPL-2.0-or-later
"""WL_FAIL regression of v1.1.0 (hardware, 2026-12-10) and the v1.1.1 flash primitives
(g80_wear_leveling.c: whole-page programs, verified erases, g80_wl_diag).

    python -u suite_wlf.py <fw_dir> [out_dir] [--only=1,2,3,4]

The flash controller model is a knob of the emulator (g80emu.py: prog and_words / page_stale /
page_overwrite, erase ff / noop / zero / noop_if_lvden); which one the SN32F240B follows is not known
(research/qmk/17-stability-audit/wlfail-verdict.md). Here the models are set per machine:
  A  = page_stale + ff, buffer power-on value 0x00   (diagnosis A)
  B  = and_words + noop                             (diagnosis B: PER has no effect)
  B' = page_overwrite + noop
  WLF-1  the released v1.1.0 .bin (sha256 28d1ea7b..., G80_V110_DIR or the 17-stability-audit final-out
         build) on its own 0x00 band reproduces the hardware record under A and B: degraded 1, wipe 6
         (WL_FAIL), flags 0x01, stage 1, cause POR. Regression oracle (skipped if the .bin is missing).
  WLF-2  the image under test over a band that is 0x00 (the .bin as flashed), random, 0xFF, what A leaves
         after v1.1.0 boot 1, what B leaves: boot 1 wipe BLANK or GARBAGE, not degraded, flags 0;
         boot 2 0 flash ops; 6 cycles of a VIA keymap edit + cold reboot keep 6 of 6 (the 3rd edit
         consolidates). Matrix: the 0x00 band under page_stale / page_overwrite x ff / noop and
         and_words + ff; every band variant under the default model.
  WLF-3  injected real failures still latch: a page program that never takes (PROG_VERIFY), STATUS.ERR
         after every program (PROG_STATUS), PER and the 0xFF page program both without effect
         (and_words + noop: ERASE_VERIFY). Degraded 1, flags 0x01, g80_wl_diag op / address / words,
         no flash op after the latch, the next boot (working flash) reads the data of before.
  WLF-4  power-cut sweeps under the page models: the first consolidation of a band freshly flashed
         with 0x00 and an Apply consolidation over user data, cut before every op (plain) and inside
         every op (torn: page_overwrite tears the whole page, page_stale every word that changes).
         Plain cuts give the old data, the new data or the data after some of the action's writes (PREFIX). Torn cuts:
         every boot ok, never latched for good (the boot after a torn op is not degraded or the one after
         it is not), 2nd boot settles; the outcomes are counted (docs/stability.md, F3: a torn whole-page
         program can lose the log entries of that page or the hash).
"""
import os, sys, json, time, random, struct, gc, hashlib
from collections import Counter
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pc_common import *
from via_host import parse_args
try:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
except Exception:
    pass

FW, OUT, opt, OUT_TMP = parse_args(sys.argv, 'wlf')
NM = os.path.join(FW, 'nm_via.txt')
BIN = os.path.join(FW, 'epomaker_galaxy80_via.bin')
ONLY = set(opt['only'].split(',')) if 'only' in opt else None
TMP = os.path.join(OUT, 'wlf_tmp_%d.bin' % os.getpid())
results = []
t_start = time.time()
W_WLFAIL, W_BLANK, W_GARBAGE = 6, 7, 8
OP_PROG_STATUS, OP_PROG_VERIFY, OP_ERASE_VERIFY = 2, 3, 4
MODELS = {'A': ('page_stale', 'ff', 0x00000000), 'B': ('and_words', 'noop', 0xFFFFFFFF),
          "B'": ('page_overwrite', 'noop', 0xFFFFFFFF), 'stale+ff': ('page_stale', 'ff', 0xFFFFFFFF),
          'stale+noop': ('page_stale', 'noop', 0xFFFFFFFF), 'over+ff': ('page_overwrite', 'ff', 0xFFFFFFFF),
          'over+noop': ('page_overwrite', 'noop', 0xFFFFFFFF), 'and+ff': ('and_words', 'ff', 0xFFFFFFFF)}
V110_SHA = '28d1ea7b9c842febf6891888b62b0a69933d57348325428193dfb285faa1f1b3'


def want(n):
    return ONLY is None or n in ONLY


def check(tid, name, ok, detail):
    results.append(dict(id=tid, name=name, result='PASS' if ok else 'FAIL', detail=detail))
    print('%s  %-8s %s :: %s' % ('PASS' if ok else 'FAIL', tid, name, detail), flush=True)


class Inj(Rec):
    """Rec with injected controller failures: inj = 'pg_noop' (a program START changes nothing) or
    'pg_err' (STATUS.ERR set after every program), from the op number inj_from on"""
    inj = None
    inj_from = 0

    def fmc_start(self, pc):
        ctrl = self.reg[FMC + 8]
        if self.inj and len(self.flash_ops) >= self.inj_from and ctrl & 1 and not ctrl & 2:
            if self.inj == 'pg_noop':
                addr = self.reg[FMC + 0x10]
                self.flash_ops.append(('PROGRAM', addr, 4 * len(self.flash_buf), self.sym.at(pc), round(self.t_ms(), 3)))
                self.oprec.append(('P', addr & ~63, list(struct.unpack_from('<16I', self.flash, addr & ~63)), round(self.t_ms(), 3), None, None))
                self.flash_buf = []
                return
            super().fmc_start(pc)
            self.reg[FMC + 4] |= 4
            return
        super().fmc_start(pc)


def boot(flash, model='stale+ff', extra=50, nm=NM, inj=None, inj_from=0, snap=False):
    write_img(TMP, flash)
    gc.collect()
    p, e, b0 = MODELS[model]
    Inj.inj, Inj.inj_from = inj, inj_from
    m = Inj(TMP, nm, stress=False, fmc_prog=p, fmc_erase=e, fmc_buf0=b0, snap_cache=snap)
    m.keep_reg_writes = m.keep_col_reads = m.keep_ct1_events = False
    run_until(m, 6000, lambda mm: mm.first_main_loop_t is not None and mm.t_ms() > mm.first_main_loop_t + extra, step=10.0)
    return m


def diag(m):
    r = m.ram_read(m.sym['g80_diag'], 40)
    d = dict(cause=r[0], rstst=r[16], wipe=r[18], flags=r[19], stage=r[21])
    d['degr'] = m.ram_read(m.sym['wear_leveling_degraded'], 1)[0]
    if m.sym.get('g80_wl_diag') is not None:
        w = m.ram_read(m.sym['g80_wl_diag'], 28)
        d.update(op=w[0], st=w[1], addr=struct.unpack_from('<H', w, 4)[0], exp=struct.unpack_from('<I', w, 8)[0],
                 got=struct.unpack_from('<I', w, 12)[0], cnt=list(w[16:20]), probe=w[3], pmask=struct.unpack_from('<H', w, 20)[0])
    return d


def hx(d):
    return {k: (hex(v) if k in ('addr', 'exp', 'got', 'pmask') else v) for k, v in d.items()}


KEYS = [(0, 2, 3, 0x0004), (1, 2, 4, 0x0005), (2, 3, 5, 0x0029), (0, 3, 3, 0x0006), (1, 1, 1, 0x0007), (0, 4, 4, 0x0008)]


def first_boots(flash, model):
    """boot 1 and boot 2 of a freshly flashed image -> (d1, ops1, ok1, d2, ops2, ok2, flash after boot 2)"""
    m = boot(flash, model, 300)
    d1, o1, ok1, f = diag(m), len(m.oprec), boot_ok(m), bytes(m.flash)
    m = None
    m = boot(f, model, 300)
    d2, o2, ok2, f = diag(m), len(m.oprec), boot_ok(m), bytes(m.flash)
    m = None
    gc.collect()
    return d1, o1, ok1, d2, o2, ok2, f


def edit_cycles(flash, model, n=6, fill_at=2):
    """n x (VIA keymap edit, cold reboot): -> (kept, notes)"""
    kept, notes, f = 0, [], flash
    for c in range(n):
        m = boot(f, model, 50)
        if c == fill_at:
            prefill(m, 4)
        l, r, col, kc = KEYS[c]
        m.call('dynamic_keymap_set_keycode', l, r, col, kc, max_insn=50000000)
        run_until(m, m.t_ms() + 50)
        exp, f, d = m.wl_cache(), bytes(m.flash), diag(m)
        m = None
        m = boot(f, model, 50)
        d2 = diag(m)
        ok = boot_ok(m) and m.wl_cache() == exp and not d['degr'] and not d2['degr']
        kept += ok
        if not ok:
            notes.append(dict(cycle=c, deg=d['degr'], deg2=d2['degr'], op=d.get('op'), same=m.wl_cache() == exp))
        f = bytes(m.flash)
        m = None
        gc.collect()
    return kept, notes


img = open(BIN, 'rb').read()
band00 = bytes(img)

# ------------------------------------------------------------------ WLF-1
leftover = {}
if want('1'):
    vdir = os.environ.get('G80_V110_DIR') or os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))))), 'research', 'qmk', '17-stability-audit', 'final-out', 'fw')
    vbin, vnm = os.path.join(vdir, 'epomaker_galaxy80_via.bin'), os.path.join(vdir, 'nm_via.txt')
    if os.path.exists(vbin) and hashlib.sha256(open(vbin, 'rb').read()).hexdigest() == V110_SHA:
        v = open(vbin, 'rb').read()
        res, ok = {}, True
        for model in ('A', 'B', "B'"):
            m = boot(v, model, 300, nm=vnm)
            d1, f1 = diag(m), bytes(m.flash)
            m = None
            m = boot(f1, model, 300, nm=vnm)
            d2 = diag(m)
            m = None
            gc.collect()
            leftover[model] = f1[AUX0:WL1]
            res[model] = (d1, d2)
            ok &= all(d['degr'] == 1 and d['wipe'] == W_WLFAIL and d['flags'] & 1 and d['stage'] == 1 and d['cause'] == 1
                      for d in (d1, d2))
        check('WLF-1', 'released v1.1.0 .bin (0x00 band) reproduces the hardware record under A and B: degraded 1, wipe 6, '
              'flags 0x01, stage 1, cause POR at boot 1 and boot 2', ok, str({k: [hx(x) for x in v_] for k, v_ in res.items()}))
    else:
        print('SKIP  WLF-1    v1.1.0 .bin (sha %s...) not found in %s' % (V110_SHA[:8], vdir), flush=True)

# ------------------------------------------------------------------ WLF-2
if want('2'):
    rnd = random.Random(2026)
    bands = {'0x00': None, 'random': bytes(rnd.getrandbits(8) for _ in range(WL1 - AUX0)), '0xFF': b'\xff' * (WL1 - AUX0)}
    for k, v in leftover.items():
        bands['v1.1.0 leftover ' + k] = v
    runs = [(b, 'stale+ff') for b in bands] + [('0x00', mo) for mo in ('stale+noop', 'over+ff', 'over+noop', 'and+ff')]
    for band, model in runs:
        f = bytearray(img)
        if bands[band] is not None:
            f[AUX0:WL1] = bands[band]
        d1, o1, ok1, d2, o2, ok2, f2 = first_boots(bytes(f), model)
        kept, notes = edit_cycles(f2, model)
        ok = (ok1 and ok2 and d1['wipe'] in (W_BLANK, W_GARBAGE) and not d1['degr'] and d1['flags'] == 0 and d1['op'] == 0
              and o2 == 0 and not d2['degr'] and kept == 6)
        check('WLF-2', 'band %s, model %s: boot 1 BLANK/GARBAGE not degraded, boot 2 0 ops, 6 edit + reboot cycles kept'
              % (band, model), ok, 'boot1 ok %s ops %d %s; boot2 ok %s ops %d wipe %d degr %d; kept %d/6 %s' % (
                  ok1, o1, hx(d1), ok2, o2, d2['wipe'], d2['degr'], kept, notes[:2]))

# ------------------------------------------------------------------ WLF-3
if want('3'):
    _, _, _, _, _, _, good = first_boots(band00, 'stale+ff')
    for inj, model, want_op in (('pg_noop', 'stale+ff', OP_PROG_VERIFY), ('pg_err', 'stale+ff', OP_PROG_STATUS),
                                (None, 'B', OP_ERASE_VERIFY)):
        if inj:
            m = boot(good, model, 50)
            before = m.wl_cache()
            Inj.inj, Inj.inj_from = inj, len(m.flash_ops)
            m.call('dynamic_keymap_set_keycode', 0, 2, 3, 0x0004, max_insn=50000000)
            run_until(m, m.t_ms() + 50)
            d, edited = diag(m), m.wl_cache()
            n_latch = len(m.flash_ops)
            m.call('dynamic_keymap_set_keycode', 1, 2, 4, 0x0005, max_insn=50000000)
            m.call('eeconfig_update_kb', 0x12345678, max_insn=50000000)
            run_until(m, m.t_ms() + 1500)
            later = len(m.flash_ops) - n_latch
            f = bytes(m.flash)
            Inj.inj = None
            m = None
            m = boot(f, 'stale+ff', 50)
            d2, after = diag(m), m.wl_cache()
            m = None
            gc.collect()
            # pg_err: the page took, only STATUS.ERR says otherwise: latched all the same, and the next boot
            # may read the edit (its log entry is complete) or the data of before
            ok = (d['degr'] == 1 and d['flags'] & 1 and d['op'] == want_op and WL0 <= d['addr'] < WL1
                  and (d['exp'] != d['got'] or inj == 'pg_err') and later == 0 and not d2['degr']
                  and (after == before or (inj == 'pg_err' and after == edited)))
            det = 'latched %s; ops after the latch %d; next boot degraded %d, data of before %s, of the edit %s' % (
                hx(d), later, d2['degr'], after == before, after == edited)
        else:
            m = boot(band00, model, 300)
            d, ops = diag(m), len(m.flash_ops)
            out = [o for o in m.flash_ops if not (AUX0 <= o[1] < WL1)]
            run_until(m, m.t_ms() + 1500)
            later = len(m.flash_ops) - ops
            ok = (boot_ok(m) and d['degr'] == 1 and d['flags'] & 1 and d['op'] == want_op and d['exp'] == 0xFFFFFFFF
                  and d['got'] != 0xFFFFFFFF and not out and later == 0 and m.isp is None and d['cnt'][1] >= 1)
            det = 'boot ok %s; %s; ops %d, outside the band %d, after the latch %d' % (boot_ok(m), hx(d), ops, len(out), later)
            m = None
            gc.collect()
        check('WLF-3', 'injected failure %s (%s) latches with op %d and the failing address / words, nothing written after it'
              % (inj or 'PER + 0xFF page program without effect', model, want_op), ok, det)

# ------------------------------------------------------------------ WLF-4
if want('4'):
    def rec_ops(flash, model, action=None, extra=300):
        m = boot(flash, model, 30, snap=True)
        pre, n0 = bytes(m.flash), len(m.oprec)
        if action is None:
            return bytes(flash), list(m.oprec)
        action(m)
        run_until(m, m.t_ms() + extra)
        ops = m.oprec[n0:]
        return pre, list(ops)

    def apply_ed(m):
        prefill(m, 4)
        for (l, r, c, kc) in KEYS[:3]:
            m.call('dynamic_keymap_set_keycode', l, r, c, kc, max_insn=50000000)

    for model in ('stale+ff', 'over+ff', 'over+noop'):
        p, e, _ = MODELS[model]
        _, _, _, _, _, _, user = first_boots(band00, model)
        m = boot(user, model, 30)
        C_def = m.wl_cache()   # the defaults (what the boot check re-creates after a lost base copy)
        m = None
        for trig, (pre, ops) in (('first boot on the 0x00 band', rec_ops(band00, model)),
                                 ('edit that consolidates', rec_ops(user, model, apply_ed))):
            final = apply_ops(pre, ops, prog=p, erase=e)
            m = boot(final, model, 30)
            C_end = m.wl_cache()
            m = None
            m = boot(pre, model, 30)
            C_pre = m.wl_cache()
            m = None
            gc.collect()
            ks = list(range(0, len(ops), max(1, len(ops) // 40))) + [len(ops) - 1]
            cnt = Counter()
            bad = []
            for torn in (False, True):
                for k in ks:
                    t = (ops[k], random.Random(k)) if torn else None
                    f = apply_ops(pre, ops[:k], torn=t, prog=p, erase=e)
                    m = boot(f, model, 30)
                    d1, c1, ok1, f1 = diag(m), m.wl_cache(), boot_ok(m), bytes(m.flash)
                    m = None
                    m = boot(f1, model, 30)
                    d2, c2, ok2, o2 = diag(m), m.wl_cache(), boot_ok(m), len(m.oprec)
                    m = None
                    gc.collect()
                    # PREFIX: the data after some of the action's writes (each op's cache snapshot before k)
                    oc = ('NEW' if c2 == C_end else 'OLD' if c2 == C_pre else
                          'PREFIX' if any(o[5] == c2 for o in ops[:k]) else 'DEFAULTS' if c2 == C_def else 'OTHER')
                    cnt[('torn' if torn else 'plain', oc)] += 1
                    healthy = ok1 and ok2 and not d2['degr']
                    if not healthy or (not torn and oc == 'OTHER' and trig.startswith('edit')):
                        bad.append(dict(k=k, torn=torn, ok=(ok1, ok2), degr=(d1['degr'], d2['degr']), op=(d1.get('op'), d2.get('op')), oc=oc))
            check('WLF-4', 'power cuts under %s, %s: %d ops, cut before / inside each of %d: boots ok, not latched by the 2nd '
                  'boot, plain cuts give the old data, the new data or the data after some of the writes (PREFIX); torn '
                  'cuts counted (DEFAULTS / OTHER: docs/stability.md, torn page programs)' % (model, trig, len(ops), len(ks)), not bad,
                  'outcomes %s; problems %s' % (dict(cnt), bad[:3]))

json.dump(results, open(os.path.join(OUT, 'suite_wlf_results.json'), 'w'), indent=1, default=str)
print('\nWLF SUMMARY: %d PASS, %d FAIL, wall %.0f s' % (sum(r['result'] == 'PASS' for r in results),
                                                     sum(r['result'] == 'FAIL' for r in results), time.time() - t_start), flush=True)
if OUT_TMP:
    import shutil
    shutil.rmtree(OUT, ignore_errors=True)
