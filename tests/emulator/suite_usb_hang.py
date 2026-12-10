"""B3 (v1.1.0): USB hang recovery. Emulator only: never talks to a real USB device.
usage: python suite_usb_hang.py <fw_dir>      (epomaker_galaxy80_via.bin + nm_via.txt)
Promoted from research/qmk/17-stability-audit/scratch-hang/s_hang.py (scenarios A-D of hang-usb.md),
now with the bus events delivered through the real USB interrupt (g80emu usb_insts + IRQ 1).
T-USB-A    stale suspend (driver SUSPENDED, PHY off, frames frozen), a key held: USB restarted within
           1.5 s, release report sent, suspend loop left, LEDs back once the host enumerates
T-USB-B    stale suspend, frames moving (PHY back, wake-up missed): forced wake-up, no watchdog reset
T-USB-B2   the forced wake-up does not take (state stays SUSPENDED): backstop, watchdog reset, record
           shows prev usb 5 and one wake attempt
T-USB-C    ACTIVE, keyboard IN endpoint stuck "transmitting": recovery within 0.5 s
T-USB-C2   ACTIVE, endpoint busy but completing (EP ACKs keep coming): no recovery
T-USB-C3   ACTIVE, endpoint stuck but the host is gone (no frames): no IN recovery
T-USB-D    backstop watchdog reset with Esc held: never ROM ISP (B1 warm-reset gate)
T-USB-E    real PC sleep (no frames, no key) 15 s: stays suspended, fed, no restart
T-USB-F    host lost (LEDs dark) and a key pressed: one restart, rate-limited (5 s)
T-USB-G    suspend with remote wake-up enabled: a held key restarts only after ~4 s
T-LLD-1    BUS_SUSPEND interrupt disarms EP1..4 (NAK, enable kept; unconfigured here, so all four have the IN
           direction: OUT endpoints are left armed, see suite_usb_out.py); BUS_RESUME leaves SUSPENDED
T-LLD-2    BUS_RESET and BUS_SUSPEND pending together: reset served, stale SUSPEND cleared, EP1..4 off
T-LLD-3    usb_lld_clear_in/out: an armed endpoint is left armed, a stalled one goes to NAK
"""
import gc, sys, os, struct
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from g80emu import *

fw = sys.argv[1]
results = []

KEY = (3, 1)       # A
ESC = (0, 0)
USB_IRQ = 1        # USB_IRQn
USB_BASE = 0x4005C000
EPCTL = USB_BASE + 0x18
CFG = USB_BASE + 0x10
PHY_EN = 1 << 30
BUS_RESET, BUS_SUSPEND, BUS_RESUME = 1 << 31, 1 << 30, 1 << 29
EN, ACK, STALL = 0x80000000, 1 << 29, 3 << 29
# USBDriver offsets (hal_usb_lld.h: state, config, transmitting, receiving, epc[5], in_params[4],
# out_params[4], ep0state, ep0next, ep0n, ep0endcb, setup[8], status, address, configuration, saved_state)
O_STATE, O_TX, O_STATUS, O_SAVED = 0, 8, 88, 92
# g80_diag record: live.cause 0, usb 1, cnt[4] 2..5, up 6; prev at 8
DC_SUSPEND, DC_WAKE, DC_RESTART, DC_IN_STUCK = 0, 1, 2, 3
C_WDT = 3


def check(tid, name, ok, detail):
    results.append(ok)
    print('%s  %-9s %s :: %s' % ('PASS' if ok else 'FAIL', tid, name, detail), flush=True)


def mk():
    gc.collect()  # unicorn segfaults in mem_map with many live engines
    m = G80(fw + '/epomaker_galaxy80_via.bin', fw + '/nm_via.txt', stress=True)
    m.keep_reg_writes = m.keep_col_reads = m.keep_ct1_events = False
    m.schedule = []
    return m


def usbd(m):
    return m.sym['USBD1']


def st(m):
    return m.uc.mem_read(usbd(m), 1)[0]


def rec(m):
    b = m.ram_read(m.sym['g80_diag'], 40)
    return dict(cause=b[0], usb=b[1], cnt=list(b[2:6]), prev_cause=b[8], prev_usb=b[9], prev_cnt=list(b[10:14]))


def usb_event(mm, bits):
    """a bus event through the real USB ISR"""
    mm.usb_insts |= bits
    mm.pend_irq(USB_IRQ)


def lit_frac(m, t0, t1, step=7):
    n = lit = 0
    t = t0
    while t < t1:
        m.run(t)
        n += 1
        lit += bool(m.lit_leds())
        t += step
    return lit, n


def first(m, t0, t1, cond, step=5):
    """run in steps; first time cond(m) holds (or None)"""
    t = t0
    while t <= t1:
        m.run(t)
        if cond(m):
            return t
        t += step
    return None


def released_after(m, t0):
    r = [x for x in m.reports if x[0] >= t0]
    if not r:
        return False, 'no report'
    t, kind, b = r[-1]
    ok = not any(b) if kind == 'kb' else not any(b[1:])
    return ok, '%d reports after %.0f ms, last %s %s' % (len(r), t0, kind, b[:8].hex())


def ok_sys(m):
    return not m.faults and not m.resets and m.isp is None


def suspend_isr(m, t):
    m.inject.append((t, lambda mm: usb_event(mm, BUS_SUSPEND)))


# ---------------------------------------------------------------------------------------------- A
m = None
m = mk()
m.run(1500)
s0 = st(m)
m.schedule = [(1800, 4000, KEY)]
m.inject = [(1990, lambda mm: setattr(mm, 'usb_frmno_live', False))]   # PHY off: no frames
suspend_isr(m, 2000)
m.run(2100)
susp = st(m) == 5
saved = m.uc.mem_read(usbd(m) + O_SAVED, 1)[0]
r_s = rec(m)
t_rst = first(m, 2100, 4000, lambda mm: rec(mm)['cnt'][DC_RESTART] > 0)
st_after = st(m)
rel, rdet = released_after(m, (t_rst or 0) - 6)   # t_rst: first 5 ms step after the restart
m.usb_frmno_live = None                     # the host enumerates the keyboard again: frames move, and the
                                            # SET_CONFIGURATION event (QMK sends WAKEUP after a suspend)
m.inject = [((t_rst or 4000) + 100, lambda mm: mm.call('usb_event_cb', usbd(mm), 2))]
lit, n = lit_frac(m, (t_rst or 4000) + 300, (t_rst or 4000) + 3000)
r = rec(m)
check('T-USB-A', 'stale suspend (ISR, PHY off, frames frozen) + key held: USB restarted within 1.5 s, release report, '
      'loop left, LEDs lit with the host back, counters, no reset',
      susp and saved == s0 and r_s['usb'] == 0x85 and t_rst is not None and t_rst - 2000 <= 1500 and st_after != 5 and rel
      and lit > 0.3 * n and r['cnt'][DC_SUSPEND] == 1 and r['cnt'][DC_RESTART] == 1 and r['cnt'][DC_WAKE] == 0 and ok_sys(m),
      'state %d->5 (saved %d), usb byte %#x, restart at %s ms (+%s), state after %d, %s, lit %d/%d, cnt %s, faults=%s resets=%s isp=%s'
      % (s0, saved, r_s['usb'], t_rst, (t_rst - 2000) if t_rst else None, st_after, rdet, lit, n, r['cnt'], m.faults[:1], m.resets, m.isp))

# ---------------------------------------------------------------------------------------------- B
m = None
m = mk()
m.run(1500)
s0 = st(m)
m.usb_frmno_live = True                     # PHY back on, frames move, no wake-up interrupt
suspend_isr(m, 2000)
t_wake = first(m, 2005, 4000, lambda mm: st(mm) != 5)
st_w = st(m)
lit, n = lit_frac(m, 3500, 6000)
m.run(13000)
r = rec(m)
check('T-USB-B', 'stale suspend, frames moving: forced wake-up ~0.5 s later (state back), LEDs lit, no watchdog reset in 11 s',
      t_wake is not None and 2400 <= t_wake <= 3000 and st_w == s0 and lit > 0.3 * n and r['cnt'][DC_WAKE] == 1
      and r['cnt'][DC_RESTART] == 0 and ok_sys(m),
      'woken at %s ms, state %d (before %d), lit %d/%d, cnt %s, faults=%s resets=%s isp=%s' % (
          t_wake, st_w, s0, lit, n, r['cnt'], m.faults[:1], m.resets, m.isp))

# --------------------------------------------------------------------------------------------- B2
for tid in ('T-USB-B2', 'T-USB-D'):
    m = None
    m = mk()
    m.run(1500)
    m.usb_frmno_live = True

    def stuck_susp(mm):
        mm.uc.mem_write(usbd(mm) + O_SAVED, b'\x05')   # the wake-up can not take: state stays SUSPENDED
        mm.uc.mem_write(usbd(mm), b'\x05')
    m.inject = [(2000, stuck_susp)]
    if tid == 'T-USB-D':
        m.schedule = [(13200, 16000, ESC)]   # held into the reset (the key restart would need ~1 s of it)
    m.run(16000)
    wr = [x for x in m.resets if x[1] == 'WDT']
    r = rec(m)
    if tid == 'T-USB-B2':
        check(tid, 'forced wake-up does not take: feeding stops 3 s after it -> watchdog reset (~13.7 s), reboot into the '
              'firmware, record: cause WDT, previous usb 5, one wake attempt',
              bool(wr) and 13000 <= wr[0][0] <= 14500 and m.isp is None and not m.faults and r['cause'] == C_WDT
              and r['prev_usb'] == 5 and r['prev_cnt'][DC_WAKE] == 1,
              'WDT at %s, isp=%s, record %s' % (wr[:1], m.isp, r))
    else:
        check(tid, 'backstop watchdog reset with Esc held through it: firmware reboot, never the ROM ISP',
              bool(wr) and m.isp is None and not m.faults and m.first_main_loop_t is not None and r['cause'] == C_WDT,
              'WDT at %s, isp=%s, cause %d' % (wr[:1], m.isp, r['cause']))

# ---------------------------------------------------------------------------------------------- C
for tid, txb in (('T-USB-C', 0x16), ('T-USB-C1', 0x02)):
    m = None
    m = mk()
    m.run(1500)
    t_inj = {}

    def stuck(mm, txb=txb):
        mm.uc.mem_write(usbd(mm), b'\x04')                              # USB_ACTIVE
        mm.uc.mem_write(usbd(mm) + O_TX, struct.pack('<H', txb))        # transmitting, never completes
        t_inj['t'] = mm.t_ms()
    m.inject = [(1600, stuck)]
    t_rec = first(m, 1600, 3000, lambda mm: rec(mm)['cnt'][DC_IN_STUCK] > 0, step=2)
    st_c = st(m)
    m.run(8000)
    r = rec(m)
    check(tid, 'ACTIVE, transmitting %#x stuck, frames moving: IN-endpoint recovery (restart) within 0.5 s, once' % txb,
          t_rec is not None and t_rec - t_inj['t'] <= 500 and st_c != 4 and r['cnt'][DC_IN_STUCK] == 1
          and r['cnt'][DC_RESTART] == 1 and ok_sys(m),
          'stuck at %.1f, recovered at %s ms (+%s), state after %d, cnt %s, faults=%s resets=%s' % (
              t_inj['t'], t_rec, round(t_rec - t_inj['t'], 1) if t_rec else None, st_c, r['cnt'], m.faults[:1], m.resets))

# C2: busy endpoint, completions keep coming
m = None
m = mk()
m.run(1500)
ack = m.sym['sn32_usb_ep_ack']
m.inject = [(1600, lambda mm: (mm.uc.mem_write(usbd(mm), b'\x04'), mm.uc.mem_write(usbd(mm) + O_TX, struct.pack('<H', 0x12))))]
m.inject += [(1600 + 2 * i, lambda mm: mm.uc.mem_write(ack, b'\x12')) for i in range(1, 1000)]
m.run(3700)
r = rec(m)
check('T-USB-C2', 'ACTIVE, EP1+EP4 always transmitting but completing (ACK every 2 ms) for 2 s: no recovery',
      r['cnt'][DC_IN_STUCK] == 0 and r['cnt'][DC_RESTART] == 0 and st(m) == 4 and ok_sys(m),
      'cnt %s, state %d, faults=%s resets=%s' % (r['cnt'], st(m), m.faults[:1], m.resets))

# C3: stuck but the host is gone
m = None
m = mk()
m.run(1500)
m.inject = [(1600, lambda mm: (setattr(mm, 'usb_frmno_live', False), mm.uc.mem_write(usbd(mm), b'\x04'),
                               mm.uc.mem_write(usbd(mm) + O_TX, struct.pack('<H', 0x12))))]
m.run(5000)
r = rec(m)
check('T-USB-C3', 'ACTIVE, endpoint stuck, no frames (host gone), no key: no recovery attempt',
      r['cnt'][DC_IN_STUCK] == 0 and r['cnt'][DC_RESTART] == 0 and ok_sys(m),
      'cnt %s, faults=%s resets=%s' % (r['cnt'], m.faults[:1], m.resets))

# ---------------------------------------------------------------------------------------------- E
m = None
m = mk()
m.run(1500)
m.usb_frmno_live = False
suspend_isr(m, 2000)
m.run(17000)
r = rec(m)
fs = [f for f in m.wdt_feeds if f[0] * 1e3 > 16000]
check('T-USB-E', 'real PC sleep (no frames, no key) 15 s: still suspended, fed by the suspend loop, no wake-up / restart',
      st(m) == 5 and fs and all(f[1] == 'suspend_power_down_kb' for f in fs) and r['cnt'][DC_WAKE] == 0
      and r['cnt'][DC_RESTART] == 0 and r['cnt'][DC_SUSPEND] == 1 and ok_sys(m),
      'state %d, feeds after 16 s %d by %s, cnt %s, resets=%s' % (st(m), len(fs), sorted(set(f[1] for f in fs)), r['cnt'], m.resets))

# ---------------------------------------------------------------------------------------------- F
m = None
m = mk()
m.run(1000)
m.usb_host = False                           # PC off, 5 V on: no frames, state unchanged
m.schedule = [(4000, 4060, KEY), (4500, 4560, KEY), (9600, 9660, KEY)]
m.run(3900)
c0 = rec(m)['cnt'][DC_RESTART]
t1 = first(m, 3900, 4400, lambda mm: rec(mm)['cnt'][DC_RESTART] > c0, step=2)
m.run(9000)
c1 = rec(m)['cnt'][DC_RESTART]
m.run(10200)
c2 = rec(m)['cnt'][DC_RESTART]
check('T-USB-F', 'host lost, LEDs dark, key at 4.0 s: restart within 0.1 s; key at 4.5 s: none (5 s gap); key at 9.6 s: one more',
      c0 == 0 and t1 is not None and t1 - 4000 <= 100 and c1 == 1 and c2 == 2 and ok_sys(m),
      'restart at %s ms, counts %d/%d/%d, faults=%s resets=%s' % (t1, c0, c1, c2, m.faults[:1], m.resets))

# ---------------------------------------------------------------------------------------------- G
m = None
m = mk()
m.run(1500)
m.usb_frmno_live = False
m.inject = [(1990, lambda mm: mm.uc.mem_write(usbd(mm) + O_STATUS, struct.pack('<H', 2)))]   # remote wake-up enabled
suspend_isr(m, 2000)
m.schedule = [(2100, 9000, KEY)]
t_rst = first(m, 2100, 9000, lambda mm: rec(mm)['cnt'][DC_RESTART] > 0, step=10)
check('T-USB-G', 'remote wake-up enabled, key held in a stale suspend: QMK wake-up first, restart only after ~4 s of key',
      t_rst is not None and 5800 <= t_rst <= 9500 and m.isp is None and not m.faults and not m.resets,
      'restart at %s ms, faults=%s resets=%s' % (t_rst, m.faults[:1], m.resets))

# ------------------------------------------------------------------------------------------- LLD
m = None
m = mk()
m.run(1500)
s0 = st(m)
arm = lambda mm: [mm.reg.__setitem__(EPCTL + 4 * ep, EN | ACK | 8) for ep in range(1, 5)]
m.inject = [(1990, arm)]
suspend_isr(m, 2000)
m.usb_frmno_live = False
m.run(2050)
ep_s = [m.reg[EPCTL + 4 * ep] for ep in range(1, 5)]
st_s, phy_s, ins_s = st(m), bool(m.reg[CFG] & PHY_EN), m.usb_insts
m.inject = [(2100, lambda mm: usb_event(mm, BUS_RESUME))]
m.run(2110)
st_r, phy_r = st(m), bool(m.reg[CFG] & PHY_EN)
check('T-LLD-1', 'BUS_SUSPEND ISR: EP1..4 disarmed (EN kept, NAK), PHY off, SUSPENDED; BUS_RESUME ISR alone: back to the saved state',
      ep_s == [EN] * 4 and st_s == 5 and not phy_s and ins_s == 0 and st_r == s0 and phy_r and ok_sys(m),
      'EPCTL after suspend %s, state %d phy %s insts %#x; after resume state %d (saved %d) phy %s' % (
          [hex(x) for x in ep_s], st_s, phy_s, ins_s, st_r, s0, phy_r))

m.inject = [(2200, arm), (2200, lambda mm: usb_event(mm, BUS_RESET | BUS_SUSPEND))]
m.run(2210)
ep_r = [m.reg[EPCTL + 4 * ep] for ep in range(1, 5)]
st_rr, ins_r = st(m), m.usb_insts
m.run(2400)
check('T-LLD-2', 'BUS_RESET + BUS_SUSPEND in one snapshot: reset served (READY), SUSPEND flag cleared (not served later), '
      'EP1..4 disabled',
      st_rr == 2 and ins_r == 0 and ep_r == [0] * 4 and st(m) == 2 and ok_sys(m),
      'state %d -> %d, insts %#x, EPCTL %s' % (st_rr, st(m), ins_r, [hex(x) for x in ep_r]))

res = []


def clr(mm):
    for fn in ('usb_lld_clear_in', 'usb_lld_clear_out'):
        for start in (EN | ACK | 8, EN | STALL):
            mm.reg[EPCTL + 4] = start
            mm.call(fn, usbd(mm), 1)
            res.append((fn, hex(start), hex(mm.reg[EPCTL + 4])))
    mm.reg[EPCTL + 4] = 0
m.inject = [(2500, clr)]
m.run(2600)
ok = [r[2] for r in res] == [hex(EN | ACK | 8), hex(EN), hex(EN | ACK | 8), hex(EN)]
check('T-LLD-3', 'usb_lld_clear_in/out (CLEAR_FEATURE HALT): armed endpoint left armed, stalled endpoint -> NAK', ok, str(res))

print('%d/%d PASS' % (sum(results), len(results)))
