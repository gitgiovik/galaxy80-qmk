# Copyright 2026 gitgiovik
# SPDX-License-Identifier: GPL-2.0-or-later
"""v1.1.0 review fix: the raw HID (VIA) OUT endpoint must take packets again after a USB suspend/resume
that has no bus reset. Emulator only: never talks to a real USB device.
usage: python suite_usb_out.py <fw_dir>      (epomaker_galaxy80_via.bin + nm_via.txt)

Unlike via_host.py / g80emu.hid_send (which hand packets to raw_hid_task directly), the host here goes
through the SN32 USB hardware model below, so EPCTL matters:
  - the endpoints are configured by the real code (usb_event_cb(USB_EVENT_CONFIGURED): CFG direction
    bits, EPBUFOS, OUT reception armed by usb_start_receive -> usb_lld_start_out -> EPCTL ACK);
  - a host OUT packet is accepted only while EPCTL[out] is in the ACK state: the model writes it into
    the endpoint FIFO, sets EPCTL = EN | count (the hardware NAKs after a transaction), raises
    EPn_ACK in INSTS and the USB IRQ; the real ISR reads the FIFO (RWADDR/RWSTATUS/RWDATA model),
    posts the buffer and QMK re-arms. While EPCTL[out] is NAK the packet stays with the host (retried
    every 1 ms, as a real host does);
  - IN endpoints armed (ACK) are read by the host every 1 ms (EPCTL -> NAK, EPn_ACK interrupt).
T-OUT-0  model check: configured, VIA packet answered; OUT endpoint forced to NAK: packet not taken
T-OUT-1  BUS_SUSPEND then BUS_WAKEUP through the ISR (no bus reset): OUT endpoint still/again ACK,
         IN endpoints were disarmed, VIA packet answered
T-OUT-2  OUT endpoint NAK when the suspend comes (queue full / disarmed): re-armed on WAKEUP, the
         packet the host was retrying is taken and answered
T-OUT-3  stale suspend, frames moving: the keyboard's own forced wake-up (galaxy80.c) re-arms too,
         VIA packet answered
"""
import gc, sys, os, struct
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from g80emu import *

fw = sys.argv[1]
results = []

USB_IRQ = 1
UB = 0x4005C000
CFG, EPCTL0, EPBUFOS0 = UB + 0x10, UB + 0x18, UB + 0x48
RWADDR, RWDATA, RWSTATUS, RWADDR2, RWDATA2, RWSTATUS2 = (UB + o for o in (0x78, 0x7C, 0x80, 0x84, 0x88, 0x8C))
BUS_SUSPEND, BUS_WAKEUP = 1 << 30, 1 << 25
EN, ACK, STATE, CNT = 0x80000000, 1 << 29, 3 << 29, 0x1FF
USB_EVENT_CONFIGURED = 2
VIA_PROTO = bytes([0x01]) + bytes(31)  # id_get_protocol_version


def check(tid, name, ok, detail):
    results.append(ok)
    print('%s  %-8s %s :: %s' % ('PASS' if ok else 'FAIL', tid, name, detail), flush=True)


class G80Usb(G80):
    """g80emu.G80 + endpoint FIFO (RWADDR/RWDATA/RWSTATUS[2]) + a 1 ms USB host on EPCTL"""

    def __init__(self, *a, **kw):
        self.fifo = {}
        self.host_out = []      # 32 B packets the host keeps offering to the OUT endpoint
        self.host_in = []       # (t_ms, ep, bytes) IN packets the host read
        self.out_taken = []     # (t_ms, ep) OUT packets the endpoint accepted
        self.host_on = False
        super().__init__(*a, **kw)

    def on_write(self, uc, access, addr, size, value, user):
        super().on_write(uc, access, addr, size, value, user)
        a = addr & ~3
        for st, ad, da in ((RWSTATUS, RWADDR, RWDATA), (RWSTATUS2, RWADDR2, RWDATA2)):
            if a == st:
                if value & 1:
                    self.fifo[self.reg[ad]] = self.reg[da]
                if value & 2:
                    self.reg[da] = self.fifo.get(self.reg[ad], 0)
                self.reg[st] = 0                    # transfer done at once

    def epctl(self, ep):
        return self.reg[EPCTL0 + 4 * ep]

    def is_out(self, ep):
        return bool(self.reg[CFG] & (1 << (ep - 1)))

    def host_tick(self):
        if self.host_on and not (self.usb_insts & 0xFF00) and self.uc.mem_read(self.sym['USBD1'], 1)[0] == 4:
            base = lambda ep: self.reg[EPBUFOS0 + 4 * (ep - 1)]
            for ep in range(1, 5):
                v = self.epctl(ep)
                if not (v & EN) or (v & STATE) != ACK:
                    continue
                if self.is_out(ep):
                    if not self.host_out:
                        continue
                    p = self.host_out.pop(0)
                    for i in range(0, 32, 4):
                        self.fifo[base(ep) + i] = struct.unpack_from('<I', p, i)[0]
                    self.reg[EPCTL0 + 4 * ep] = EN | 32          # hardware: NAK after the transaction
                    self.out_taken.append((round(self.t_ms(), 2), ep))
                else:
                    n = v & CNT
                    b = b''.join(struct.pack('<I', self.fifo.get(base(ep) + i, 0)) for i in range(0, n, 4))[:n]
                    self.host_in.append((round(self.t_ms(), 2), ep, b))
                    self.reg[EPCTL0 + 4 * ep] = EN
                self.usb_insts |= 1 << (8 + ep - 1)
                self.pend_irq(USB_IRQ)
                break                                           # one transaction per tick
        self.inject.append((self.t_ms() + 1.0, lambda mm: mm.host_tick()))


def mk():
    gc.collect()  # unicorn segfaults in mem_map with many live engines
    m = G80Usb(fw + '/epomaker_galaxy80_via.bin', fw + '/nm_via.txt', stress=True)
    m.keep_reg_writes = m.keep_col_reads = m.keep_ct1_events = False
    m.schedule = []
    return m


def usbd(m):
    return m.sym['USBD1']


def st(m):
    return m.uc.mem_read(usbd(m), 1)[0]


def configure(mm):
    """what SET_CONFIGURATION does: ACTIVE, then QMK's CONFIGURED event (real endpoint init + start_receive)"""
    mm.uc.mem_write(usbd(mm), b'\x04')
    mm.call('usb_event_cb', usbd(mm), USB_EVENT_CONFIGURED)
    mm.host_on = True
    mm.host_tick()


def usb_event(mm, bits):
    mm.usb_insts |= bits
    mm.pend_irq(USB_IRQ)


def out_eps(m):
    return [ep for ep in range(1, 5) if m.is_out(ep) and m.epctl(ep) & EN]


def in_eps(m):
    return [ep for ep in range(1, 5) if not m.is_out(ep) and m.epctl(ep) & EN]


def answered(m, t0):
    return [t for t, b in m.hid_tx if t >= t0 and b[:1] == b'\x01']


def ok_sys(m):
    return not m.faults and not m.resets and m.isp is None


def boot():
    m = mk()
    m.run(1500)
    m.inject = [(1500, configure)]
    m.run(1600)
    return m


# ------------------------------------------------------------------------------------------ T-OUT-0
m = None
m = boot()
oe, ie = out_eps(m), in_eps(m)
ep = oe[0] if oe else None
armed0 = ep is not None and (m.epctl(ep) & STATE) == ACK
m.host_out.append(VIA_PROTO)
m.run(1700)
a0 = answered(m, 1600)
m.reg[EPCTL0 + 4 * ep] = EN if ep else 0                        # endpoint NAK (as if never re-armed)
t1 = m.t_ms()
m.host_out.append(VIA_PROTO)
m.run(t1 + 200)
a1 = answered(m, t1)
check('T-OUT-0', 'model: configured (state 4, one OUT endpoint armed), VIA answered; OUT endpoint NAK: packet stays with '
      'the host, no answer in 200 ms',
      st(m) == 4 and len(oe) == 1 and armed0 and len(a0) == 1 and not a1 and len(m.host_out) == 1 and ok_sys(m),
      'out eps %s in eps %s, armed %s, answers %d then %d, host queue %d, faults=%s resets=%s' % (
          oe, ie, armed0, len(a0), len(a1), len(m.host_out), m.faults[:1], m.resets))

# ------------------------------------------------------------------------------------------ T-OUT-1
for tid, nak_first in (('T-OUT-1', False), ('T-OUT-2', True)):
    m = None
    m = boot()
    ep = out_eps(m)[0]
    m.usb_frmno_live = False                                    # PC asleep: no frames, no forced wake
    if nak_first:
        m.inject += [(1690, lambda mm: mm.reg.__setitem__(EPCTL0 + 4 * ep, EN)),
                    (1690, lambda mm: mm.host_out.append(VIA_PROTO))]
    m.inject += [(1700, lambda mm: usb_event(mm, BUS_SUSPEND))]
    m.run(1800)
    susp, ep_s = st(m), m.epctl(ep)
    in_s = [m.epctl(e) & STATE for e in in_eps(m)]
    taken_s = len(m.out_taken)
    m.usb_frmno_live = None
    m.inject += [(2300, lambda mm: usb_event(mm, BUS_WAKEUP))]
    m.run(2350)
    ep_w = m.epctl(ep)
    t1 = m.t_ms()
    if not nak_first:
        m.host_out.append(VIA_PROTO)
    m.run(t1 + 200)
    a = answered(m, 1650)
    if nak_first:
        check(tid, 'OUT endpoint NAK at suspend (host retrying a VIA packet): no packet while suspended, OUT re-armed on '
              'BUS_WAKEUP, the packet is taken and answered',
              susp == 5 and taken_s == 0 and len(m.out_taken) == 1 and len(a) == 1 and not m.host_out
              and st(m) == 4 and ok_sys(m),
              'state at suspend %d, EPCTL[%d] suspend %#x wake %#x, packets taken %d at suspend -> %d, answers %d, '
              'host queue %d, faults=%s resets=%s' % (susp, ep, ep_s, ep_w, taken_s, len(m.out_taken), len(a),
                                                      len(m.host_out), m.faults[:1], m.resets))
    else:
        check(tid, 'BUS_SUSPEND + BUS_WAKEUP (no reset): IN endpoints NAK at suspend, OUT endpoint ACK after it, '
              'VIA packet after the wake-up answered',
              susp == 5 and (ep_s & STATE) == ACK and all(s == 0 for s in in_s) and (ep_w & STATE) == ACK
              and st(m) == 4 and len(a) == 1 and ok_sys(m),
              'state at suspend %d, EPCTL[%d] suspend %#x wake %#x, IN states %s, state now %d, answers %d, '
              'faults=%s resets=%s' % (susp, ep, ep_s, ep_w, in_s, st(m), len(a), m.faults[:1], m.resets))

# ------------------------------------------------------------------------------------------ T-OUT-3
m = None
m = boot()
ep = out_eps(m)[0]
m.usb_frmno_live = True                                         # frames keep moving: stale suspend
m.inject += [(1700, lambda mm: usb_event(mm, BUS_SUSPEND))]       # += : keep the host tick
m.run(1750)
susp = st(m)
woke = None
for t in range(1800, 4000, 20):
    m.run(t)
    if st(m) == 4:
        woke = t
        break
m.usb_frmno_live = None
t1 = m.t_ms()
m.host_out.append(VIA_PROTO)
m.run(t1 + 200)
a = answered(m, t1)
check('T-OUT-3', 'stale suspend, frames moving: the forced wake-up (galaxy80.c guard) brings the driver back and the OUT '
      'endpoint takes and answers a VIA packet',
      susp == 5 and woke is not None and (m.epctl(ep) & EN) and len(a) == 1 and ok_sys(m),
      'state at suspend %d, woke at %s, EPCTL[%d] %#x, answers %d, faults=%s resets=%s' % (
          susp, woke, ep, m.epctl(ep), len(a), m.faults[:1], m.resets))

print('%d/%d PASS' % (sum(results), len(results)))
