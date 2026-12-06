# Copyright 2026 gitgiovik
# SPDX-License-Identifier: GPL-2.0-or-later
"""Galaxy80 single-mode image: EEPROM persistence under the SN32F24xB flash polarity.

The wired-only board's SN32F24xB reads erased cells as 0x00000000 and programming sets
bits (skipped with PGERR on any non-blank word), the opposite of the tri-mode board's
SN32F248B. The g80 wear-leveling store therefore uses raw values in the single image
(G80_WL_BLANK / G80_WL_X in g80_wear_leveling.c): an erased word already reads as the
logical 0 the QMK wear-leveling core expects. g80emu.py models the chip with
flash_blank00=True for this image.

Boots the single image from its pristine (zero) band like a first flash, then:
  SGL-1  first boot reaches the main loop; every flash op stays in the EEPROM band
  SGL-2  a lighting change + save persists across a power cycle (brightness served back)
  SGL-3  a keymap change persists across a power cycle (no reset loop)
  SGL-4  the second power cycle keeps both values: no wipe loop, log grows sanely

Run:  python test_single_eeprom.py <fw_dir> [out_dir]      (after tools/build.sh single)
"""
import os, sys, struct, tempfile, gc

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from g80emu import G80
try:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
except Exception:
    pass

HERE = os.path.dirname(os.path.abspath(__file__))
FAILS = []


def check(tid, what, ok, detail=''):
    print('%-8s %s' % (tid, 'PASS' if ok else 'FAIL'), ('- ' + what) if what else '', detail or '')
    if not ok:
        FAILS.append(tid)


def run(fw, out_dir):
    img = os.path.join(fw, 'epomaker_galaxy80_single.bin')
    nm = os.path.join(fw, 'nm_single.txt')
    os.makedirs(out_dir, exist_ok=True)

    def mk(flash=None):
        src = img if flash is None else None
        if flash is not None:
            fd, src = tempfile.mkstemp(suffix='.bin', dir=out_dir)
            os.write(fd, bytes(flash))
            os.close(fd)
        m = G80(src, nm, flash_blank00=True)
        if flash is not None:
            os.unlink(src)
        m.keep_reg_writes = m.keep_col_reads = m.keep_ct1_events = False
        m.schedule = []
        return m

    def raw(m, pkt):
        buf = m.sym['__heap_base__']
        p = bytes(pkt) + b'\x00' * (32 - len(pkt))
        m.uc.mem_write(buf, p)
        m.call('raw_hid_receive', buf, 32, max_insn=60000000)
        return bytes(m.uc.mem_read(buf, 32))

    def do(m, t, fn):
        out = {}
        m.inject = [(t, lambda mm: out.__setitem__('r', fn(mm)))]
        m.run(t + 6)
        return out.get('r')

    def power_cycle(m):
        fd, p = tempfile.mkstemp(suffix='.bin', dir=out_dir)
        os.write(fd, bytes(m.flash))
        os.close(fd)
        gc.collect()
        m2 = G80(p, nm, flash_blank00=True)
        os.unlink(p)
        m2.keep_reg_writes = m2.keep_col_reads = m2.keep_ct1_events = False
        m2.schedule = []
        return m2

    # SGL-1: pristine band, like the first power-on after flashing
    m = mk()
    r = m.run(400)
    ops = m.flash_ops
    bad = [o for o in ops if not (0xF6C0 <= (o[1] & ~63) < 0xFFC0)]
    check('SGL-1', 'first boot from the zero band reaches the main loop, flash ops only inside the EEPROM band',
          r == 'TIME' and m.first_main_loop_t is not None and not m.faults and ops and not bad,
          'result=%s main_loop=%s faults=%s ops=%d bad=%d' % (r, m.first_main_loop_t, m.faults[:2], len(ops), len(bad)))
    m = None
    gc.collect()

    # fresh instance for the session (SGL-1 may already have run its one-time init)
    m = mk()
    m.run(400)
    base_ops = len(m.flash_ops)

    # SGL-2: lighting change + save persists
    do(m, 450, lambda mm: raw(mm, [0x07, 3, 1, 64]))
    do(m, 460, lambda mm: raw(mm, [0x09, 3]))
    m.run(3600)
    ops = m.flash_ops[base_ops:]
    bad = [o for o in ops if not (0xF6C0 <= (o[1] & ~63) < 0xFFC0)]
    served = do(m, 3650, lambda mm: raw(mm, [0x08, 3, 1]))[3]
    check('SGL-2', 'brightness 64 + save -> served 64, deferred save wrote the band only',
          served == 64 and ops and not bad, 'served=%d ops=%d bad=%d' % (served, len(ops), len(bad)))

    # SGL-3: keymap change (F1 = KC_A) persists
    resp = do(m, 3700, lambda mm: raw(mm, [0x05, 0, 0, 1, 0x00, 0x04]))
    m.run(3900)
    m2 = power_cycle(m)
    r2 = m2.run(400)
    served_b = do(m2, 450, lambda mm: raw(mm, [0x08, 3, 1]))[3]
    served_f1 = do(m2, 460, lambda mm: raw(mm, [0x04, 0, 0, 1]))[5]
    check('SGL-3', 'after one power cycle: brightness 64 and F1 = A are served back',
          r2 == 'TIME' and m2.first_main_loop_t is not None and served_b == 64 and served_f1 == 0x04,
          'result=%s brightness=%d f1=%#x' % (r2, served_b, served_f1))
    boot2_ops = len(m2.flash_ops)

    # SGL-4: one more power cycle keeps everything (no wipe loop)
    m3 = power_cycle(m2)
    r3 = m3.run(400)
    served_b = do(m3, 450, lambda mm: raw(mm, [0x08, 3, 1]))[3]
    served_f1 = do(m3, 460, lambda mm: raw(mm, [0x04, 0, 0, 1]))[5]
    check('SGL-4', 'second power cycle: values still served, boot writes nothing (healthy state)',
          r3 == 'TIME' and served_b == 64 and served_f1 == 0x04 and len(m3.flash_ops) == 0,
          'result=%s brightness=%d f1=%#x boot ops=%d (previous boot %d)' % (r3, served_b, served_f1, len(m3.flash_ops), boot2_ops))

    m = m2 = m3 = None
    gc.collect()
    return 1 if FAILS else 0


if __name__ == '__main__':
    fw = sys.argv[1] if len(sys.argv) > 1 else os.path.join(HERE, '..', '..', 'out', 'emu')
    out = sys.argv[2] if len(sys.argv) > 2 else os.path.join(HERE, '..', '..', 'out', 't')
    fw = os.path.abspath(fw)
    out = os.path.abspath(out)
    code = run(fw, out)
    print('single EEPROM persistence: %s' % ('PASS' if not FAILS else 'FAIL %s' % ' '.join(FAILS)))
    sys.exit(code)
