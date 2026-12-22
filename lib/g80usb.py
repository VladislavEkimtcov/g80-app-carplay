# -*- coding: utf-8 -*-
"""USB helpers for the G80 head unit (runs on the car: Python 2.6, also Python 3).

Talks to devices on the host-mode port through usbfs control transfers.
No libusb needed.
"""
import cp_clock  # noqa: F401  first: time.time() is monotonic from here on
import ctypes
import glob
import os
import subprocess
import time

APPLE_VID = '05ac'

# Apple vendor requests on the default control pipe (docs/13 section 8).
APPLE_REQ_CARPLAY_CAPABLE = 0x53   # IN, 4 bytes; first byte 1 = CarPlay over USB supported
APPLE_REQ_ROLE_SWITCH = 0x51       # OUT, wValue 1 = phone becomes USB host


class _Ctrl(ctypes.Structure):
    _fields_ = [('bRequestType', ctypes.c_uint8), ('bRequest', ctypes.c_uint8),
                ('wValue', ctypes.c_uint16), ('wIndex', ctypes.c_uint16),
                ('wLength', ctypes.c_uint16), ('timeout', ctypes.c_uint32),
                ('data', ctypes.c_void_p)]


_USBDEVFS_CONTROL = (3 << 30) | (ctypes.sizeof(_Ctrl) << 16) | (ord('U') << 8) | 0
_libc = None


def _ioctl(fd, req, arg):
    global _libc
    if _libc is None:
        _libc = ctypes.CDLL('libc.so.6')
    return _libc.ioctl(fd, ctypes.c_ulong(req), arg)


def _read(path):
    try:
        f = open(path)
        try:
            return f.read().strip()
        finally:
            f.close()
    except (IOError, OSError):
        return ''


# Root-hub port names on this head unit (factory iPod code, DHAVN_IPodController:
# iPodUsbPort1 = "2-2" when the vehicle type (-evv, micom dh_car_model) is 0, else "1-1";
# iPodUsbPort2 = "2-1"). The owner's car reports 17, so its console port is 1-1 on EHCI
# 02:02.1 (car run 2026-11-16, docs/13 section 12). Only the console port has the role
# switch, and the factory iPod software ignores a phone anywhere else.
CAR_MODEL = '/sys/module/micom/parameters/dh_car_model'


def _front_port(path=CAR_MODEL, secs=2.0):
    """Read by a child with a deadline: every module parameter hangs behind one kernel lock, and a reader that
    waits for it can neither go on nor be killed (the emulator does that; the car answers at once). No answer:
    1-1, the owner's car."""
    try:
        p = subprocess.Popen(['cat', path], stdout=subprocess.PIPE, stderr=open(os.devnull, 'w'), close_fds=True)
    except (IOError, OSError):
        return '1-1'
    end = time.time() + secs
    while p.poll() is None:
        if time.time() > end:
            p.stdout.close()
            return '1-1'
        time.sleep(0.01)
    return '2-2' if p.stdout.read().strip() == b'0' else '1-1'


FRONT_PORT = _front_port()
REAR_PORT = '2-1'


def port_role(port):
    if port == FRONT_PORT:
        return 'front'
    if port == REAR_PORT:
        return 'rear'
    return 'other'


def find_devices(vid=APPLE_VID):
    """Return a list of dicts for USB devices with the given vendor id (hex string)."""
    out = []
    for d in sorted(glob.glob('/sys/bus/usb/devices/*')):
        if _read(d + '/idVendor') != vid:
            continue
        try:
            bus, dev = int(_read(d + '/busnum')), int(_read(d + '/devnum'))
        except ValueError:
            continue
        out.append({'sysfs': d, 'vid': vid, 'pid': _read(d + '/idProduct'),
                    'product': _read(d + '/product'), 'speed': _read(d + '/speed'),
                    'busnum': bus, 'devnum': dev,
                    'port': os.path.basename(d), 'role': port_role(os.path.basename(d))})
    # console-port phone first, so callers that take [0] get the one that can role-switch
    out.sort(key=lambda x: x['role'] != 'front')
    return out


class UsbDevice(object):
    """One USB device opened through usbfs, control transfers only."""

    def __init__(self, info):
        self.info = info
        self.fd = -1
        err = None
        for node in ('/dev/bus/usb/%03d/%03d', '/proc/bus/usb/%03d/%03d'):
            try:
                self.fd = os.open(node % (info['busnum'], info['devnum']), os.O_RDWR)
                break
            except OSError as e:
                err = e
        if self.fd < 0:
            raise err

    def close(self):
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1

    def control_in(self, rtype, req, value, index, length, timeout_ms=1000):
        """Device-to-host control transfer. Returns a bytearray, or None on failure."""
        buf = ctypes.create_string_buffer(max(length, 1))
        c = _Ctrl(rtype, req, value, index, length, timeout_ms,
                  ctypes.cast(buf, ctypes.c_void_p))
        n = _ioctl(self.fd, _USBDEVFS_CONTROL, ctypes.byref(c))
        if n < 0:
            return None
        return bytearray(buf.raw[:n])

    def control_out(self, rtype, req, value, index, data=b'', timeout_ms=1000):
        """Host-to-device control transfer. Returns bytes written, or -1."""
        data = bytes(data)
        buf = ctypes.create_string_buffer(data, max(len(data), 1))
        c = _Ctrl(rtype, req, value, index, len(data), timeout_ms,
                  ctypes.cast(buf, ctypes.c_void_p))
        return _ioctl(self.fd, _USBDEVFS_CONTROL, ctypes.byref(c))

    # ---- Apple specifics -------------------------------------------------
    def carplay_capable(self):
        """Ask the phone whether it supports CarPlay over USB.

        Returns (True/False/None, raw reply). None means the request failed.
        """
        r = self.control_in(0xC0, APPLE_REQ_CARPLAY_CAPABLE, 0, 0, 4)
        if r is None:
            return None, None
        return (len(r) >= 1 and r[0] == 1), r

    def request_phone_host_mode(self):
        """Ask the phone to become the USB host. The phone then leaves the bus
        and waits for the accessory to show up as a device. Returns True if the
        request was accepted."""
        return self.control_out(0x40, APPLE_REQ_ROLE_SWITCH, 1, 0) >= 0


def hexs(b):
    if b is None:
        return 'none'
    return ' '.join(['%02x' % x for x in bytearray(b)])
