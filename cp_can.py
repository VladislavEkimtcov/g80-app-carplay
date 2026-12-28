# -*- coding: utf-8 -*-
"""A raw CAN socket for the unit's Python 2.6 (its socket module has no PF_CAN): the HUD relay (cp_hud.py), the cluster's
Jukebox state (cp_music.Cluster). No rights are needed: the car's own apps send as meego, too."""
import os
import struct


class CanSocket(object):
    """A raw SocketCAN socket bound to <iface>, as DHAVN_QCANController's (docs/41 section 9.2):
    PF_CAN/SOCK_RAW/CAN_RAW, SIOCGIFINDEX by name, bind, write struct can_frame (16 bytes)."""
    PF_CAN, SOCK_RAW, CAN_RAW, SIOCGIFINDEX = 29, 3, 1, 0x8933
    SOL_CAN_RAW, CAN_RAW_FILTER = 101, 1      # SOL_CAN_BASE (100) + CAN_RAW

    def __init__(self, iface='can0', rx_ids=()):
        import ctypes
        self.ct = ctypes
        try:
            libc = ctypes.CDLL('libc.so.6', use_errno=True)
        except OSError:
            libc = ctypes.CDLL(None, use_errno=True)
        self.libc = libc
        fd = libc.socket(self.PF_CAN, self.SOCK_RAW, self.CAN_RAW)
        if fd < 0:
            raise OSError(ctypes.get_errno(), 'socket(PF_CAN) failed')
        ifr = ctypes.create_string_buffer(40)
        name = iface.encode('ascii')[:15]
        ctypes.memmove(ifr, name, len(name))
        if libc.ioctl(fd, self.SIOCGIFINDEX, ifr) < 0:
            e = ctypes.get_errno()
            os.close(fd)
            raise OSError(e, 'no CAN interface %s' % iface)
        ifindex = struct.unpack('i', ifr.raw[16:20])[0]
        addr = ctypes.create_string_buffer(struct.pack('HxxiII', self.PF_CAN, ifindex, 0, 0), 16)
        if libc.bind(fd, addr, 16) < 0:
            e = ctypes.get_errno()
            os.close(fd)
            raise OSError(e, 'bind(%s) failed' % iface)
        self.fd = fd
        self.iface = iface
        self.receiving = False
        if rx_ids:
            # receive only these ids (other senders' frames: the CAN core's local loopback, which
            # QCANController leaves on), our own are not echoed to us (CAN_RAW_RECV_OWN_MSGS = 0)
            flt = b''.join([struct.pack('II', i, 0x7FF) for i in rx_ids])
            fb = ctypes.create_string_buffer(flt, len(flt))
            if libc.setsockopt(fd, self.SOL_CAN_RAW, self.CAN_RAW_FILTER, fb, len(flt)) == 0:
                import fcntl
                fl = fcntl.fcntl(fd, fcntl.F_GETFL)
                fcntl.fcntl(fd, fcntl.F_SETFL, fl | os.O_NONBLOCK)
                self.receiving = True
        else:
            libc.setsockopt(fd, self.SOL_CAN_RAW, self.CAN_RAW_FILTER, None, 0)    # send only

    def recv(self):
        """(can_id, data) of a frame another sender put on the bus, or None (nothing waiting)."""
        if not self.receiving or self.fd is None:
            return None
        try:
            raw = os.read(self.fd, 16)
        except OSError:
            return None
        if len(raw) < 16:
            return None
        can_id, dlc = struct.unpack('IB', raw[:5])
        return can_id & 0x1FFFFFFF, raw[8:8 + min(dlc, 8)]

    def send(self, can_id, data):
        data = bytes(bytearray(data))[:8]
        frame = struct.pack('IB3x', can_id, len(data)) + data + b'\x00' * (8 - len(data))
        return os.write(self.fd, frame) == 16

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
