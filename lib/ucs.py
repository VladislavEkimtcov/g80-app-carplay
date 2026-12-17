# -*- coding: utf-8 -*-
"""The console USB port's power switch (SMSC UCS8100x on /dev/i2c-1 at 0x54), docs/13 section 2.3a.

Python 2.6 on the head unit (ctypes), Python 3 for the host tests. Mirrors the factory daemon
(rootfs/usr/src/debug/DHAVN_UcsDaemon/i2c_rw.c: I2C_RDWR, one register byte then the data;
err_monitor.c ucs_pin_toggle: read 0x17, write it XOR 0x02 = power switch off, wait, write it back).

    power_cycle(io, off_s)   the factory toggle with a longer off time (a re-plug for the phone)
    read_regs(io)            0x00 0x10 0x14 0x17 for the log (reads only)

Only known switch modes are toggled (KNOWN_MODES, all with the power bit set): anything else is refused
untouched. The register is always written back to the exact value read, then read again to check.
"""
import os
import time

I2C_DEV = '/dev/i2c-1'
ADDR_FRONT = 0x54
REG_CURRENT = 0x00          # the kernel's VBUS monitor polls this one (0 = phone gone), docs/13 section 7.2
REG_INT_STATE = 0x10
REG_PIN_STATE = 0x14
REG_SWITCH = 0x17
PWR_SWITCH_OFF = 0x02       # mode ^ 0x02: the kernel's own host sequence writes 0xbc before 0xbe
KNOWN_MODES = (0xBE, 0xB6, 0xAE, 0x8E, 0x92)     # CDP DCP DCE SDP data pass-through (docs/13 2.3a)
I2C_RDWR = 0x0707
I2C_M_RD = 0x0001


class I2CBus(object):
    """Register reads / writes on one i2c adapter (the factory's i2c_io_read / i2c_io_write)."""

    def __init__(self, dev=I2C_DEV, addr=ADDR_FRONT):
        import ctypes
        self.ct = ctypes
        self.addr = addr
        self.fd = os.open(dev, os.O_RDWR)

        class Msg(ctypes.Structure):
            _fields_ = [('addr', ctypes.c_uint16), ('flags', ctypes.c_uint16), ('len', ctypes.c_uint16),
                        ('buf', ctypes.POINTER(ctypes.c_uint8))]

        class Data(ctypes.Structure):
            _fields_ = [('msgs', ctypes.POINTER(Msg)), ('nmsgs', ctypes.c_uint32)]
        self.Msg, self.Data = Msg, Data
        self.libc = ctypes.CDLL(None, use_errno=True)

    def _xfer(self, msgs):
        arr = (self.Msg * len(msgs))(*msgs)
        data = self.Data(arr, len(msgs))
        for _ in range(3):                                   # the factory retries (NUM_OF_IC_CHECK)
            if self.libc.ioctl(self.fd, I2C_RDWR, self.ct.byref(data)) >= 0:
                return True
            time.sleep(0.01)
        return False

    def read(self, reg):
        ct = self.ct
        a = (ct.c_uint8 * 1)(reg)
        b = (ct.c_uint8 * 1)(0)
        ok = self._xfer([self.Msg(self.addr, 0, 1, ct.cast(a, ct.POINTER(ct.c_uint8))),
                         self.Msg(self.addr, I2C_M_RD, 1, ct.cast(b, ct.POINTER(ct.c_uint8)))])
        if not ok:
            raise IOError('i2c read 0x%02x failed' % reg)
        return b[0]

    def write(self, reg, val):
        ct = self.ct
        a = (ct.c_uint8 * 2)(reg, val)
        if not self._xfer([self.Msg(self.addr, 0, 2, ct.cast(a, ct.POINTER(ct.c_uint8)))]):
            raise IOError('i2c write 0x%02x=0x%02x failed' % (reg, val))

    def close(self):
        try:
            os.close(self.fd)
        except OSError:
            pass


def read_regs(io):
    out = {}
    for r in (REG_CURRENT, REG_INT_STATE, REG_PIN_STATE, REG_SWITCH):
        try:
            out['0x%02x' % r] = '0x%02x' % io.read(r)
        except Exception as e:
            out['0x%02x' % r] = 'error %s' % (e,)
    return out


def power_cycle(io, off_s=1.0, sleep=time.sleep, log=lambda m: None):
    """Port power off for off_s, then the exact mode back. Returns a result dict; never leaves the power
    off on purpose (the restore is retried; a failed restore is reported loudly)."""
    res = {'ok': False, 'mode': None, 'off_s': off_s, 'restored': None}
    mode = io.read(REG_SWITCH)
    res['mode'] = '0x%02x' % mode
    if mode not in KNOWN_MODES:
        res['refused'] = 'switch register 0x%02x is not a known powered mode' % mode
        log('ucs: %s: not touched' % res['refused'])
        return res
    log('ucs: switch 0x%02x -> 0x%02x (power off) for %.2f s' % (mode, mode ^ PWR_SWITCH_OFF, off_s))
    try:
        io.write(REG_SWITCH, mode ^ PWR_SWITCH_OFF)
        sleep(off_s)
    finally:
        back = None
        for _ in range(5):
            try:
                io.write(REG_SWITCH, mode)
                back = io.read(REG_SWITCH)
                if back == mode:
                    break
            except Exception as e:
                log('ucs: restore: %r' % (e,))
            sleep(0.05)
        res['restored'] = '0x%02x' % back if back is not None else 'unknown'
        res['ok'] = back == mode
        log('ucs: switch back to 0x%02x: read 0x%s %s' % (mode, '%02x' % back if back is not None else '??',
                                                        'OK' if res['ok'] else 'RESTORE FAILED'))
    return res
