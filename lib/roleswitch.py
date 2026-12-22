#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Front USB port role-switch controller for the G80 (DH) 9.2" head unit.

Runs on the car (Python 2.6; also valid Python 3). Kernel interface per
docs/13 section 7:

  device mode : write "T" to /dev/mfd-iap2      (or netlink 31, payload 1)
  host mode   : netlink protocol 31, payload 4  (the only way back)
  events      : read /dev/mfd-iap2 -> 'O' gadget ready, 'X' bus suspend, 'Z' wake

Commands:
  status                 show current role and what is present
  device                 switch the port to device mode (no phone handshake)
  host                   switch the port back to host mode
  session [options]      full test: ask the iPhone to become host, switch to
                         device mode, watch the iAP2 tty and ncm link, then
                         ALWAYS switch back to host mode
                         (--no-tty: do not open the iAP2 tty; another program
                         runs iAP2 on it, e.g. tools/excursion6/x6_carplay.py)
                         (--ncm-down: take ncm* down before switching back)
                         (--stop-file PATH: leave the hold early as soon as PATH
                         exists; the switch back to host mode is unchanged)
                         (--quiet MIN,MAX: before the switch back wait at least MIN s
                         and until the device controller is quiet, at most MAX s;
                         --busy-leave: still busy at MAX = stay in device mode,
                         RESULT left_device=True; docs/47 section 1)
  host [--quiet MIN,MAX [--busy-leave]]   the same gate before the switch (exit 3 = left)
  cycle [--off-ms N]     power-cycle the console port (UCS8100x, carplay/hu/ucs.py) so a
                         phone that did not come back re-enumerates; host mode only

Nothing here is persistent: a head-unit restart returns the port to host mode.
"""
import cp_clock  # noqa: F401  (first: time.time() never jumps)
import glob
import os
import select
import signal
import socket
import struct
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import g80usb  # noqa: E402

MFD_NODE = '/dev/mfd-iap2'
NETLINK_PROTO = 31
NL_DEVICE = 1
NL_HOST = 4
IAP2_DETECT = bytearray([0xFF, 0x55, 0x02, 0x00, 0xEE, 0x10])

_log_file = None
_t0 = time.time()


def log(msg):
    line = '[%7.2f] %s' % (time.time() - _t0, msg)
    sys.stdout.write(line + '\n')
    sys.stdout.flush()
    if _log_file is not None:
        _log_file.write(line + '\n')
        _log_file.flush()
        try:
            os.fsync(_log_file.fileno())
        except OSError:
            pass


def _read(path):
    try:
        f = open(path)
        try:
            return f.read().strip()
        finally:
            f.close()
    except (IOError, OSError):
        return ''


# --------------------------------------------------------------- kernel state
_otg_path = []


def otg_mode_path():
    """The read-only otg_mode attribute lives on the MICOM SPI device."""
    if not _otg_path:
        hit = None
        for pat in ('/sys/bus/spi/devices/*/otg_mode', '/sys/devices/pci*/*/*/otg_mode',
                    '/sys/devices/pci*/*/*/*/otg_mode', '/sys/devices/pci*/*/*/*/*/otg_mode'):
            hits = glob.glob(pat)
            if hits:
                hit = hits[0]
                break
        _otg_path.append(hit)
    return _otg_path[0]


def otg_mode():
    """'host', 'device', or '' if the attribute is missing."""
    p = otg_mode_path()
    return _read(p) if p else ''


def iap2_ttys():
    return sorted(glob.glob('/dev/ttyIAP2*'))


def ncm_ifaces():
    return sorted([os.path.basename(p) for p in glob.glob('/sys/class/net/ncm*')])


# --------------------------------------------------------------- the quiet gate (docs/47 section 1)
QUIET_WINDOW = 2.0          # s
QUIET_IRQS = 20             # device-controller interrupts per window that still count as quiet
_INTR = '/proc/interrupts'


def udc_irqs(path=None):
    """(count, line) of the device controller's interrupt line(s) in /proc/interrupts, (None, '') if absent."""
    try:
        lines = open(path or _INTR).read().splitlines()
    except (IOError, OSError):
        return None, ''
    total = None
    hit = ''
    for l in lines:
        if 'pch_udc' not in l or ':' not in l:
            continue
        n = 0
        for w in l.split(':', 1)[1].split():
            if not w.isdigit():
                break
            n += int(w)
        total = (total or 0) + n
        hit = ' '.join(l.split())
    return total, hit


def quiet_gate(min_s, max_s, irqs=udc_irqs, clock=time.time, sleep=time.sleep):
    """Wait at least min_s, then until one QUIET_WINDOW sees <= QUIET_IRQS device-controller interrupts,
    at most max_s. A switch back with the phone still sending hard-stopped the unit (docs/13 16.7,
    docs/47 section 1). Without the interrupt line it is min_s only. Returns a result dict."""
    t0 = clock()
    first, line = irqs()
    res = {'quiet': False, 'waited': 0.0, 'irq_line': line, 'irq_start': first, 'irq_last_window': None}
    while clock() - t0 < min_s:
        sleep(0.2)
    if first is None:
        res['quiet'] = True
        res['waited'] = round(clock() - t0, 1)
        return res
    prev, _ = irqs()
    tw = clock()
    while True:
        sleep(0.2)
        now = clock()
        if now - tw >= QUIET_WINDOW:
            cur, _ = irqs()
            res['irq_last_window'] = (cur or 0) - (prev or 0)
            if res['irq_last_window'] <= QUIET_IRQS:
                res['quiet'] = True
                break
            prev, tw = cur, now
        if now - t0 >= max_s:
            break
    res['waited'] = round(clock() - t0, 1)
    res['irq_end'] = irqs()[0]
    return res


def _quiet_opts(opts):
    q = opts.get('quiet')
    if not q:
        return None
    a, _, b = q.partition(',')
    return float(a), float(b or a)


def status():
    return {
        'otg_mode': otg_mode() or 'unknown',
        'mfd_node': os.path.exists(MFD_NODE),
        'iap2_ttys': iap2_ttys(),
        'ncm': dict([(n, {'carrier': _read('/sys/class/net/%s/carrier' % n),
                          'operstate': _read('/sys/class/net/%s/operstate' % n)})
                     for n in ncm_ifaces()]),
        'apple_devices': ['%s:%s %s on %s (%s port)' % (d['vid'], d['pid'], d['product'], d['port'], d['role'])
                          for d in g80usb.find_devices()],
    }


# --------------------------------------------------------------- role control
def _netlink_send(mode):
    """Send the role message the kernel's recv_msg() expects: a netlink header
    followed by one 32-bit word (1 = device, 4 = host). The kernel runs the
    whole switch inside this call (the host switch sleeps about 2 s)."""
    s = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, NETLINK_PROTO)
    try:
        s.bind((0, 0))
        msg = struct.pack('=IHHII', 20, 0, 0, 0, os.getpid()) + struct.pack('=I', mode)
        s.sendto(msg, (0, 0))
    finally:
        s.close()


def to_host():
    _netlink_send(NL_HOST)


def to_device(use_netlink=False):
    if use_netlink:
        _netlink_send(NL_DEVICE)
        return
    fd = os.open(MFD_NODE, os.O_WRONLY)
    try:
        os.write(fd, b'T')
    finally:
        os.close(fd)


class EventReader(threading.Thread):
    """Collects the one-byte events from /dev/mfd-iap2 ('O', 'X', 'Z').

    The kernel read blocks until the next event and cannot be polled, so it
    runs in a daemon thread. Start it BEFORE switching to device mode or the
    'O' event is missed."""

    def __init__(self):
        threading.Thread.__init__(self)
        self.daemon = True
        self.events = []
        self._quit = False

    def run(self):
        try:
            fd = os.open(MFD_NODE, os.O_RDONLY)
        except OSError as e:
            log('event reader: cannot open %s: %s' % (MFD_NODE, e))
            return
        while not self._quit:
            try:
                b = os.read(fd, 1)
            except OSError:
                break
            if not b:
                time.sleep(0.05)
                continue
            c = bytearray(b)[0]
            self.events.append((time.time(), chr(c)))
            log('event from %s: %r' % (MFD_NODE, chr(c)))
        os.close(fd)

    def stop(self):
        self._quit = True
        try:   # wake the blocked read
            fd = os.open(MFD_NODE, os.O_WRONLY)
            os.write(fd, b'Z')
            os.close(fd)
        except OSError:
            pass

    def seen(self, ch):
        return any([e[1] == ch for e in self.events])


def start_guardian(seconds):
    """Fork a watchdog that forces host mode after <seconds> no matter what
    happens to the main process. Returns its pid. A main process that is gone (killed by the engine, which
    then hands the port back itself) needs no watchdog: left alone it would switch the port a day later, in
    the middle of another session."""
    parent = os.getpid()
    pid = os.fork()
    if pid:
        return pid
    try:
        signal.signal(signal.SIGTERM, lambda *a: os._exit(0))
        end = time.time() + seconds
        while time.time() < end:
            time.sleep(min(2.0, max(0.0, end - time.time())))
            if os.getppid() != parent:
                os._exit(0)
        try:
            to_host()
        except Exception:
            pass
    finally:
        os._exit(0)


# --------------------------------------------------------------- tty helpers
def open_tty_raw(path):
    import termios
    fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    try:
        a = termios.tcgetattr(fd)
        a[0] = 0                                   # iflag
        a[1] = 0                                   # oflag
        a[2] = termios.CS8 | termios.CREAD | termios.CLOCAL   # cflag
        a[3] = 0                                   # lflag
        a[6][termios.VMIN] = 0
        a[6][termios.VTIME] = 0
        termios.tcsetattr(fd, termios.TCSANOW, a)
    except Exception as e:
        log('termios on %s: %s (continuing)' % (path, e))
    return fd


def tty_read(fd, seconds):
    """Read whatever arrives within <seconds>. Returns a bytearray."""
    out = bytearray()
    end = time.time() + seconds
    while time.time() < end:
        r, _, _ = select.select([fd], [], [], max(0.0, min(0.25, end - time.time())))
        if r:
            try:
                out.extend(bytearray(os.read(fd, 4096)))
            except OSError:
                pass
    return out


# --------------------------------------------------------------- the session
def stop_requested(opts):
    """Excursion 15: True once the --stop-file exists (the card asks to leave the hold early)."""
    p = opts.get('stop_file')
    return bool(p) and os.path.exists(p)


def run_session(opts):
    """Full role-switch test. Returns a dict of results; always restores host mode."""
    res = {'switched': False, 'gadget_ready': False, 'phone_configured': False,
           'iap2_detect_reply': False, 'restored_host': False}

    st = status()
    log('status before: %r' % (st,))
    if not st['mfd_node']:
        log('STOP: %s does not exist' % MFD_NODE)
        return res
    if st['otg_mode'] != 'host' and not opts.get('force'):
        log('STOP: otg_mode is %r, expected "host" (use --force to override)' % st['otg_mode'])
        return res

    # 1. the phone, while we are still the host
    phones = g80usb.find_devices()
    if not phones and not opts.get('no_phone'):
        log('STOP: no Apple device on USB (use --no-phone to switch anyway)')
        return res
    if phones:
        info = phones[0]
        log('phone: %s:%s "%s" at %s (%s port)' % (info['vid'], info['pid'], info['product'],
                                                 info['sysfs'], info['role']))
        if info['role'] != 'front' and not opts.get('force'):
            log('STOP: the phone is on port %s, not the console port %s; only that port can '
                'switch roles (use --force to override)' % (info['port'], g80usb.FRONT_PORT))
            return res
        try:
            dev = g80usb.UsbDevice(info)
        except OSError as e:
            log('STOP: cannot open phone through usbfs: %s' % e)
            return res
        cap, raw = dev.carplay_capable()
        res['carplay_capable'] = cap
        log('CarPlay capability request 0x53: %s -> %r' % (g80usb.hexs(raw), cap))
        if not cap and not opts.get('force'):
            dev.close()
            log('STOP: phone did not report CarPlay over USB (use --force to try anyway)')
            return res

    guardian = start_guardian(opts.get('hold', 20) + 60)
    reader = EventReader()
    reader.start()
    frozen = []
    try:
        if opts.get('freeze_ucsd'):
            frozen = _signal_by_name('DHAVN_UcsDaemon', signal.SIGSTOP)
            log('froze DHAVN_UcsDaemon pids %r' % (frozen,))

        if phones:
            ok = dev.request_phone_host_mode()
            dev.close()
            log('role-switch request 0x51 to phone: %s' % ('accepted' if ok else 'FAILED'))
            res['phone_accepted_switch'] = ok
            # The port must only be flipped after the phone has left the bus
            # (docs/13 section 9.3).
            end = time.time() + 5.0
            while time.time() < end and g80usb.find_devices():
                time.sleep(0.1)
            gone = not g80usb.find_devices()
            res['phone_left_bus'] = gone
            log('phone left the bus: %r' % gone)
            if not gone and not opts.get('force'):
                log('STOP: phone is still on the bus after request 0x51; port not switched')
                return res
            time.sleep(0.2)

        # 2. our side
        log('switching port to device mode')
        t = time.time()
        to_device(opts.get('netlink_device', False))
        res['switched'] = True
        log('kernel returned after %.1fs; otg_mode=%r' % (time.time() - t, otg_mode()))

        # 3. gadget up?
        end = time.time() + 10
        while time.time() < end and not (iap2_ttys() and (reader.seen('O') or otg_mode() == 'device')):
            time.sleep(0.2)
        ttys = iap2_ttys()
        res['gadget_ready'] = bool(ttys)
        log('gadget: ttys=%r ncm=%r event_O=%r' % (ttys, ncm_ifaces(), reader.seen('O')))

        # 4. iAP2 detect on the tty; watch ncm carrier
        fd = -1
        if ttys and opts.get('no_tty'):
            log('--no-tty: leaving %s to another program' % ttys[0])
        elif ttys:
            try:
                fd = open_tty_raw(ttys[0])
            except OSError as e:
                log('cannot open %s: %s' % (ttys[0], e))
        end = time.time() + opts.get('hold', 20)
        rx_all = bytearray()
        last_tx = 0
        while time.time() < end and not stop_requested(opts):
            if fd >= 0 and not res['iap2_detect_reply'] and time.time() - last_tx >= 1.0:
                try:
                    os.write(fd, bytes(IAP2_DETECT))
                    log('tty tx: %s' % g80usb.hexs(IAP2_DETECT))
                except OSError as e:
                    log('tty write: %s' % e)
                last_tx = time.time()
            if fd >= 0:
                rx = tty_read(fd, 0.5)
                if rx:
                    rx_all.extend(rx)
                    log('tty rx: %s' % g80usb.hexs(rx))
                    if bytes(IAP2_DETECT) in bytes(rx_all):
                        res['iap2_detect_reply'] = True
            else:
                time.sleep(0.5)
            for n in ncm_ifaces():
                if _read('/sys/class/net/%s/carrier' % n) == '1' and not res['phone_configured']:
                    res['phone_configured'] = True
                    log('%s carrier up: the phone has configured us as its USB device' % n)
            if reader.seen('X') and not res.get('suspend_seen'):
                res['suspend_seen'] = True
                log('bus suspend event (phone left or never arrived)')
        if stop_requested(opts):
            res['left_early'] = True
            log('stop file seen: leaving the hold early')
        if res['iap2_detect_reply']:
            res['phone_configured'] = True
        res['tty_rx_bytes'] = len(rx_all)
        if fd >= 0:
            os.close(fd)
    except Exception as e:
        log('ERROR during session: %r' % (e,))
    finally:
        if opts.get('ncm_down'):
            # Excursion 6 v3: with TCP sessions and an mDNS socket on ncm0 the switch back to host
            # never returned and the head unit rebooted. Take the interface down first.
            for n in ncm_ifaces():
                rc = os.system('ifconfig %s down >/dev/null 2>&1' % n)
                log('%s down before the switch back (rc %s)' % (n, rc))
            time.sleep(1.0)
        gate = _quiet_opts(opts)
        left = False
        if gate is not None:
            log('quiet gate: at least %.0f s, at most %.0f s' % gate)
            g = quiet_gate(gate[0], gate[1])
            log('quiet gate: %r' % (g,))
            res['quiet'] = g['quiet']
            res['quiet_waited'] = g['waited']
            res['quiet_irqs'] = g.get('irq_last_window')
            left = not g['quiet'] and opts.get('busy_leave')
        if left:
            log('device controller still busy: NOT switching back (port left in device mode)')
            res['left_device'] = True
        else:
            log('switching port back to host mode')
            try:
                to_host()
                time.sleep(1.0)
                res['restored_host'] = (otg_mode() == 'host')
            except Exception as e:
                log('ERROR restoring host mode: %r' % (e,))
            log('otg_mode after restore: %r' % otg_mode())
        for pid in frozen:
            try:
                os.kill(pid, signal.SIGCONT)
            except OSError:
                pass
        reader.stop()
        try:
            os.kill(guardian, signal.SIGTERM)
            os.waitpid(guardian, 0)
        except OSError:
            pass
    if res.get('left_device'):
        log('status after: %r' % (status(),))
        return res
    # did the phone come back as a normal device?
    t_back = time.time()
    end = t_back + 15
    while time.time() < end and not g80usb.find_devices():
        time.sleep(0.5)
    res['phone_back_as_device'] = bool(g80usb.find_devices())
    res['phone_back_s'] = round(time.time() - t_back, 1) if res['phone_back_as_device'] else ''
    log('status after: %r' % (status(),))
    return res


def _signal_by_name(name, sig):
    pids = []
    for p in glob.glob('/proc/[0-9]*/cmdline'):
        try:
            cmd = open(p).read().split('\0')[0]
        except (IOError, OSError):
            continue
        if os.path.basename(cmd) == name:
            pid = int(p.split('/')[2])
            try:
                os.kill(pid, sig)
                pids.append(pid)
            except OSError:
                pass
    return pids


def run_cycle(opts, wait_s=20.0):
    """Power-cycle the console port in host mode (the phone that stayed a USB host after a lost link
    sees a re-plug). Refused in device mode or with an ncm interface: only the plain host port is cut."""
    import ucs
    res = {'ok': False}
    mode = otg_mode()
    res['otg_mode'] = mode
    if mode != 'host' or ncm_ifaces():
        res['refused'] = 'otg_mode %r, ncm %r: not a plain host port' % (mode, ncm_ifaces())
        log('cycle: %s' % res['refused'])
        return res
    res['apple_before'] = bool(g80usb.find_devices())
    try:
        io = ucs.I2CBus()
    except OSError as e:
        res['refused'] = 'i2c: %s' % (e,)
        log('cycle: %s' % res['refused'])
        return res
    try:
        res['regs_before'] = ucs.read_regs(io)
        log('cycle: registers before %r' % (res['regs_before'],))
        r = ucs.power_cycle(io, opts.get('off_ms', 1000) / 1000.0, log=log)
        res.update(dict([('ucs_' + k, v) for k, v in r.items()]))
        res['ok'] = r.get('ok', False)
        res['regs_after'] = ucs.read_regs(io)
    finally:
        io.close()
    t = time.time()
    while time.time() - t < wait_s and not g80usb.find_devices():
        time.sleep(0.25)
    res['phone_back'] = bool(g80usb.find_devices())
    res['phone_back_s'] = round(time.time() - t, 1) if res['phone_back'] else ''
    log('cycle: phone back as a device: %r after %s s' % (res['phone_back'], res['phone_back_s']))
    return res


def main(argv):
    global _log_file
    if len(argv) < 2 or argv[1] in ('-h', '--help'):
        sys.stdout.write(__doc__)
        return 2
    cmd, args = argv[1], argv[2:]
    opts = {'hold': 20}
    i = 0
    while i < len(args):
        a = args[i]
        if a == '--hold':
            i += 1
            opts['hold'] = int(args[i])
        elif a == '--stop-file':
            i += 1
            opts['stop_file'] = args[i]
        elif a == '--quiet':
            i += 1
            opts['quiet'] = args[i]
        elif a == '--off-ms':
            i += 1
            opts['off_ms'] = int(args[i])
        elif a == '--log':
            i += 1
            _log_file = open(args[i], 'a')
        elif a in ('--force', '--no-phone', '--freeze-ucsd', '--netlink-device', '--no-tty', '--ncm-down',
                   '--busy-leave'):
            opts[a[2:].replace('-', '_')] = True
        else:
            sys.stderr.write('unknown option %s\n' % a)
            return 2
        i += 1

    if cmd == 'status':
        for k, v in sorted(status().items()):
            log('%-14s %r' % (k, v))
        return 0
    if cmd == 'device':
        to_device(opts.get('netlink_device', False))
        log('otg_mode now %r' % otg_mode())
        return 0
    if cmd == 'host':
        gate = _quiet_opts(opts)
        if gate is not None:
            g = quiet_gate(gate[0], gate[1])
            log('quiet gate: %r' % (g,))
            log('RESULT quiet=%s' % g['quiet'])
            if not g['quiet'] and opts.get('busy_leave'):
                log('RESULT left_device=True')
                return 3
        to_host()
        log('otg_mode now %r' % otg_mode())
        log('RESULT restored_host=%s' % (otg_mode() == 'host'))
        return 0
    if cmd == 'cycle':
        res = run_cycle(opts)
        for k, v in sorted(res.items()):
            log('RESULT %s=%s' % (k, v))
        return 0 if res.get('ok') else 1
    if cmd == 'session':
        res = run_session(opts)
        for k, v in sorted(res.items()):
            log('RESULT %s=%s' % (k, v))
        return 0 if res.get('restored_host') or not res.get('switched') else 1
    sys.stderr.write('unknown command %s\n' % cmd)
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv))
