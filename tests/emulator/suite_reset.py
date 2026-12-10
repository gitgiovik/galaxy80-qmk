# Copyright 2026 gitgiovik
# SPDX-License-Identifier: GPL-2.0-or-later
"""Galaxy80 v1.1.0 batch B1: reset-cause record, fault / ISP / watchdog paths, macro player, VIA read bounds.

    python -u suite_reset.py <fw_dir> [out_dir]

  T-RST-1   fault after init (undefined instruction, VIA image): reboot into the firmware (no ISP); the
            record holds cause FAULT, fault_count 1 and the faulting PC; VIA id 35 reads it back.
  T-RST-1b  the same with a pended HardFault in the minimal (stage1) image: reboot, cause FAULT.
  T-RST-2   three faults in a row (each within 60 s of its boot): the third goes to the ROM ISP.
  T-RST-2b  a fault before keyboard_post_init_kb ended: ROM ISP at once (as v1.0.0).
  T-RST-3   power-on: record initialised (magic, cause POR, boot_count 1, RSTST = POR), RSTST cleared.
  T-RST-4   watchdog reset (VIA image): cause WDT, prev snapshot = the previous boot; the persistent
            counter (eeconfig_user bits 16..27) goes up by one in RAM at boot, reaches flash only through
            the deferred save (not before the main loop + 0.9 s, never in the boot phase), and survives a
            power cycle.
  T-ISP-1   Esc (and P) held across a watchdog reset and a software reset (mcu_reset): firmware boots, no
            ISP (early check and bootmagic skipped); power-on with Esc held: ROM ISP (unchanged).
  T-MAC-1   VIA macro 'a' SS_DELAY(12000) 'b': no watchdog reset, the delay is capped at 10 s and fed.
  T-SEC-4   VIA 0x12 / 0x0E (keymap / macro get_buffer; 0x0D is macro_get_buffer_size) with size 29 and 255: clamped to 28, no fault.
  T-RBT-1   mcu_reset (QK_REBOOT) with a key held: an empty (release) report reaches the host first.
"""
import os, sys, json, gc, struct
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from g80emu import *
from via_host import parse_args
try:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
except Exception:
    pass

FW, OUT, _opt, OUT_TMP = parse_args(sys.argv, 'reset')
results = []
C_POR, C_EXT, C_WDT, C_SW, C_FAULT, C_ISP = 1, 2, 3, 4, 5, 6
DIAG_MAGIC = 0x47384452
ESC, P_KEY, A_KEY = (0, 0), (2, 10), (3, 1)


def check(tid, name, ok, detail):
    results.append(dict(id=tid, name=name, result='PASS' if ok else 'FAIL', detail=detail))
    print('%s  %-9s %s :: %s' % ('PASS' if ok else 'FAIL', tid, name, detail), flush=True)


class G80Fast(G80):
    """watchdog prescaler ignored: 256 x 4 ms = ~1.02 s timeout (as run_tests D7)"""
    def wdt_period(self):
        return 128 / 32000.0


def img(kind):
    return os.path.join(FW, 'epomaker_galaxy80_%s.bin' % kind), os.path.join(FW, 'nm_%s.txt' % kind)


def mkm(path, kind='via', cls=G80, **kw):
    gc.collect()
    m = cls(path, img(kind)[1], **kw)
    m.keep_reg_writes = m.keep_col_reads = m.keep_ct1_events = False
    return m


def run_until(m, t_ms, step=5.0):
    r = 'TIME'
    while m.t_ms() < t_ms:
        r = m.run(min(t_ms, m.t_ms() + step))
        if r != 'TIME':
            break
    return r


def diag(m):
    b = m.ram_read(m.sym['g80_diag'], 40)
    return dict(cause=b[0], usb=b[1], up=struct.unpack_from('<H', b, 6)[0], prev_cause=b[8], prev_usb=b[9],
                prev_up=struct.unpack_from('<H', b, 14)[0], rstst=b[16], fault_count=b[17], stage=b[21],
                boot_count=struct.unpack_from('<H', b, 22)[0], pc=struct.unpack_from('<I', b, 24)[0],
                lr=struct.unpack_from('<I', b, 28)[0], magic=struct.unpack_from('<I', b, 32)[0],
                inv=struct.unpack_from('<I', b, 36)[0])


def ucfg(m):
    return struct.unpack('<I', m.ram_read(m.sym['g80_ucfg'], 4))[0]


def pad(p):
    return list(p) + [0] * (32 - len(p))


def inj_undef(mm):
    mm.uc.mem_write(0x20001F00, bytes.fromhex('ffde'))
    mm.uc.reg_write(UC_ARM_REG_PC, 0x20001F00); mm.note('INJECT: undefined instruction')


def inj_pend_hf(mm):
    mm.pending.add(EXC_HARDFAULT); mm.note('INJECT: HardFault pended')


def hang(mm):
    mm.uc.mem_write(0x20001F00, b'\xfe\xe7')
    mm.uc.reg_write(UC_ARM_REG_PC, 0x20001F00); mm.note('INJECT: main thread stuck in endless loop')


def inj_reboot(mm):
    mm.uc.reg_write(UC_ARM_REG_PC, mm.sym['mcu_reset']); mm.note('INJECT: mcu_reset()')


# EEPROM formatted once by a first boot, so the VIA scenarios start like a keyboard in use
base = os.path.join(OUT, 'base_formatted_via.bin')
m0 = mkm(img('via')[0], stress=True)
run_until(m0, 1500, 50.0)
open(base, 'wb').write(bytes(m0.flash))
m0 = None

# ------------------------------------------------------------------ T-RST-3 power-on
m = mkm(img('via')[0])
run_until(m, 400, 20.0)
d = diag(m)
check('T-RST-3', 'power-on: record initialised (magic + complement, cause POR, boot_count 1, RSTST raw = POR), '
      'RSTST cleared by write-1-to-clear, stage 1 after keyboard_post_init_kb',
      d['magic'] == DIAG_MAGIC and d['inv'] == (~DIAG_MAGIC & 0xFFFFFFFF) and d['cause'] == C_POR and d['boot_count'] == 1
      and d['rstst'] == 0x10 and m.reg[SYS0 + 0x14] == 0 and d['stage'] == 1 and d['fault_count'] == 0 and not m.resets,
      'record=%s RSTST now=%#x resets=%s' % (d, m.reg[SYS0 + 0x14], m.resets))
m = None

# ------------------------------------------------------------------ T-RST-1 fault -> firmware
m = mkm(base, stress=True)
m.inject = [(1000, inj_undef)]
r = run_until(m, 1700, 20.0)
d = diag(m)
m.hid_send(pad([0x08, 0x00, 35, 0]), 1700)
run_until(m, 1800)
a0 = m.hid_tx[-1][1] if m.hid_tx else b''
m.hid_send(pad([0x08, 0x00, 35, 1]), 1800)
run_until(m, 1900)
a1 = m.hid_tx[-1][1] if m.hid_tx else b''
via_pc = struct.unpack_from('<I', a0, 3 + 24)[0] if len(a0) >= 31 else None
via_ucfg = struct.unpack_from('<I', a1, 3 + 11)[0] if len(a1) >= 18 else None
check('T-RST-1', 'fault after init (VIA image): SYSRESETREQ -> firmware again (no ISP); record cause FAULT, '
      'fault_count 1, stacked PC = faulting instruction, prev uptime kept; VIA id 35 page 0 returns it, page 1 eeconfig_user',
      m.isp is None and [x[1] for x in m.resets] == ['SYSRESETREQ'] and m.boot_index == 1
      and m.loop_last_boot == 1 and d['cause'] == C_FAULT and d['fault_count'] == 1
      and d['pc'] == 0x20001F00 and d['prev_cause'] == C_POR and d['boot_count'] == 2 and d['stage'] == 1
      and a0[:3] == bytes([0x08, 0x00, 35]) and a0[3] == C_FAULT and via_pc == 0x20001F00 and via_ucfg == ucfg(m),
      'ret=%s resets=%s ISP=%s record=%s VIA page0=%s page1=%s (ucfg %#x)' % (
          r, m.resets, m.isp, {k: (hex(v) if k in ('pc', 'lr', 'magic', 'inv') else v) for k, v in d.items()},
          a0[:12].hex(), a1[:18].hex(), ucfg(m)))
m = None

m = mkm(img('stage1')[0], kind='stage1')
m.inject = [(300, inj_pend_hf)]
r = run_until(m, 800, 20.0)
d = diag(m)
check('T-RST-1b', 'pended HardFault in the minimal (stage1) image: reboot into the firmware, cause FAULT, no ISP',
      m.isp is None and m.boot_index == 1 and d['stage'] == 1 and d['cause'] == C_FAULT
      and d['fault_count'] == 1, 'ret=%s resets=%s record=%s' % (r, m.resets, d))
m = None

# ------------------------------------------------------------------ T-RST-2 three faults -> ISP
m = mkm(base, stress=True)
m.inject = [(1000, inj_undef), (2000, inj_undef), (3000, inj_pend_hf)]
r = run_until(m, 3600, 20.0)
i = m.isp or {}
check('T-RST-2', 'three faults in a row (1 s apart): faults 1 and 2 reboot into the firmware, the 3rd goes to the ROM ISP '
      '(early hook, USB untouched, watchdog stopped)',
      r == 'ISP' and i.get('boot') == 3 and len(m.resets) == 3 and m.sym.func(i.get('lr', 0)) == 'early_hardware_init_pre'
      and i.get('usb_touched') is None and not i.get('wdt_en'),
      'ret=%s resets=%s ISP boot=%s caller=%s' % (r, m.resets, i.get('boot'), m.sym.at(i.get('lr', 0))))
m = None

m = mkm(base, stress=True)
m.inject = [(3, inj_pend_hf)]
r = run_until(m, 300, 2.0)
i = m.isp or {}
check('T-RST-2b', 'fault during init (3 ms, before keyboard_post_init_kb): ROM ISP at the next boot (as v1.0.0)',
      r == 'ISP' and i.get('boot') == 1 and m.first_main_loop_t is None,
      'ret=%s resets=%s ISP boot=%s main loop=%s' % (r, m.resets, i.get('boot'), m.first_main_loop_t))
m = None

# ------------------------------------------------------------------ T-RST-4 WDT -> counter (deferred save)
# (the emulator's flash_ctx() calls every write after a reset "boot", so the boot-phase check is by time: the
# counter is marked dirty in keyboard_post_init_kb and the deferred save may start G80_SAVE_DELAY_MS = 1 s later)
m = mkm(base, cls=G80Fast, stress=True)
m.inject = [(1500, hang)]
run_until(m, 2700, 20.0)
wr = [x for x in m.resets if x[1] == 'WDT']
t_wr = wr[0][0] if wr else 1e9
run_until(m, t_wr + 400, 20.0)
d = diag(m)
u1 = ucfg(m)
n_ops_boot1_early = len([op for op in m.flash_ops if t_wr < op[-1] < t_wr + 1000])
run_until(m, t_wr + 3500, 20.0)
ops1 = [op for op in m.flash_ops if op[-1] > t_wr]
boot_ctx = []
dirty = m.ram_read(m.sym['g80_save_dirty'], 1)[0] if 'g80_save_dirty' in m.sym.by_name else None
flash_after = bytes(m.flash)
m = None
open(os.path.join(OUT, 'after_wdt.bin'), 'wb').write(flash_after)
m2 = mkm(os.path.join(OUT, 'after_wdt.bin'))
run_until(m2, 600, 20.0)
u2 = ucfg(m2)
d2 = diag(m2)
check('T-RST-4', 'watchdog reset (VIA image): cause WDT, RSTST WDT, prev = previous boot (cause POR, uptime > 0); '
      'rst_count 1 / rst_cause WDT in RAM at boot; no flash write in the first 1 s after the reset (boot phase included); '
      'the deferred save stores it (survives a power cycle, which shows cause POR)',
      len(wr) == 1 and d['cause'] == C_WDT and d['rstst'] == 0x02 and d['prev_cause'] == C_POR and d['prev_up'] >= 1
      and (u1 >> 16) & 0xFF == 1 and (u1 >> 24) & 0xF == C_WDT and n_ops_boot1_early == 0 and ops1 and not boot_ctx
      and dirty == 0 and (u2 >> 16) & 0xFF == 1 and (u2 >> 24) & 0xF == C_WDT and d2['cause'] == C_POR,
      'WDT resets=%s record=%s ucfg boot1=%#x, flash ops in boot 1 before ml+0.9 s=%d, after=%d (first %s), boot-phase writes=%d, '
      'dirty=%s, after power cycle ucfg=%#x cause=%d' % (wr, d, u1, n_ops_boot1_early, len(ops1), ops1[:1], len(boot_ctx), dirty,
                                                         u2, d2['cause']))
m2 = None

# ------------------------------------------------------------------ T-ISP-1 keys only at power-on
m = mkm(img('default')[0], kind='default', cls=G80Fast)
m.schedule = [(200, 4000, ESC), (200, 4000, P_KEY)]
m.inject = [(600, hang)]
r = run_until(m, 2400, 20.0)
wr = [x for x in m.resets if x[1] == 'WDT']
d = diag(m)
ok_wdt = r == 'TIME' and m.isp is None and len(wr) == 1 and m.boot_index == 1 and d['stage'] == 1 and d['cause'] == C_WDT
det_wdt = 'ret=%s resets=%s ISP=%s boot=%d stage=%d cause=%d' % (r, m.resets, m.isp is not None, m.boot_index, d['stage'], d['cause'])
m = None
m = mkm(img('default')[0], kind='default')
m.schedule = [(200, 2000, ESC)]
m.inject = [(500, inj_reboot)]
r = run_until(m, 1200, 20.0)
d = diag(m)
ok_sw = r == 'TIME' and m.isp is None and [x[1] for x in m.resets] == ['SYSRESETREQ'] and d['stage'] == 1 and d['cause'] == C_SW
det_sw = 'ret=%s resets=%s ISP=%s cause=%d' % (r, m.resets, m.isp is not None, d['cause'])
m = None
m = mkm(img('default')[0], kind='default', pressed={ESC})
r = m.run(50)
ok_por = r == 'ISP' and (m.isp or {}).get('boot') == 0
m = None
check('T-ISP-1', 'Esc+P held across a watchdog reset -> firmware; Esc held across mcu_reset -> firmware (early check and '
      'bootmagic skipped on warm resets); power-on with Esc held -> ROM ISP',
      ok_wdt and ok_sw and ok_por, 'WDT: %s | SW: %s | power-on: ISP=%s' % (det_wdt, det_sw, ok_por))

# ------------------------------------------------------------------ T-MAC-1 macro with a long delay
m = mkm(base, stress=True)
run_until(m, 500, 20.0)
m.hid_send(pad([0x05, 0, 0, 1, 0x77, 0x00]), 500)                 # layer 0 r0c1 (F1) = QK_MACRO_0
run_until(m, 800)
macro = [ord('a'), 0x01, 0x04] + list(b'12000') + [ord('|'), ord('b'), 0x00]
m.hid_send(pad([0x0F, 0, 0, len(macro)] + macro), 800)
run_until(m, 2000, 20.0)
m.pressed = {(0, 1)}
run_until(m, 2100)
m.pressed = set()
r = run_until(m, 14500, 20.0)


def keys_of(rep):
    kind, b = rep[1], rep[2]
    if kind == 'kb':
        return {k for k in b[2:8] if k}
    return {i * 8 + bit for i, byte in enumerate(b[2:32]) for bit in range(8) if byte >> bit & 1} if len(b) >= 3 else set()


ta = next((x[0] for x in m.reports if x[0] > 2000 and 0x04 in keys_of(x)), None)
tb = next((x[0] for x in m.reports if x[0] > 2000 and 0x05 in keys_of(x)), None)
gap = (tb - ta) if ta and tb else None
check('T-MAC-1', "VIA macro 'a' SS_DELAY(12000) 'b' (QK_MACRO_0): no watchdog reset, delay capped at 10 s, max feed gap < 50 ms",
      r == 'TIME' and not m.resets and not m.faults and gap is not None and 9900 <= gap <= 10300 and m.max_feed_gap < 0.05,
      'ret=%s resets=%s faults=%s a at %s ms, b at %s ms (gap %s ms), max feed gap %.1f ms' % (
          r, m.resets, m.faults[:2], ta, tb, gap, m.max_feed_gap * 1e3))
m = None

# ------------------------------------------------------------------ T-SEC-4 get_buffer sizes
outs = []
okall = True
for cmd in (0x12, 0x0E):   # id_dynamic_keymap_get_buffer, id_dynamic_keymap_macro_get_buffer
    for size in (29, 255):
        m = mkm(base, stress=True)
        run_until(m, 500, 20.0)
        m.hid_send(pad([cmd, 0, 0, size]), 500)
        r = run_until(m, 900)
        a = m.hid_tx[-1][1] if m.hid_tx else b''
        ok = r == 'TIME' and not m.faults and not m.resets and m.isp is None and len(a) == 32 and a[0] == cmd and a[3] == 28
        okall &= ok
        outs.append('%#04x/%d: ret=%s answer size=%s faults=%d resets=%s' % (cmd, size, r, a[3] if len(a) > 3 else None, len(m.faults), m.resets))
        m = None
check('T-SEC-4', 'VIA keymap / macro get_buffer with size 29 and 255: answered with size 28, no fault, no reset', okall, ' | '.join(outs))

# ------------------------------------------------------------------ T-RBT-1 mcu_reset releases keys
m = mkm(base, stress=True)
run_until(m, 400, 20.0)
m.pressed = {A_KEY}
m.inject = [(700, inj_reboot)]
r = run_until(m, 1200, 20.0)
rst_t = m.resets[0][0] if m.resets else None
before = [x for x in m.reports if rst_t and x[0] < rst_t]
pressed_seen = any(0x04 in keys_of(x) for x in before)
last = before[-1] if before else None
check('T-RBT-1', 'mcu_reset (QK_REBOOT) with A held: A reached the host, and the last report before the reset is empty (release)',
      rst_t is not None and pressed_seen and last is not None and not keys_of(last) and m.isp is None,
      'reset at %s, reports before=%d, A seen=%s, last=%s' % (rst_t, len(before), pressed_seen, (last[1], last[2].hex()) if last else None))
m = None

json.dump(results, open(os.path.join(OUT, 'suite_reset_results.json'), 'w'), indent=1, default=str)
print('\nRESET SUMMARY: %d PASS, %d FAIL' % (sum(r['result'] == 'PASS' for r in results), sum(r['result'] == 'FAIL' for r in results)))
if OUT_TMP:
    import shutil
    shutil.rmtree(OUT, ignore_errors=True)
