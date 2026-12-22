# -*- coding: utf-8 -*-
"""CarPlay boot prime: the root half of the boot warm-up (spec 80 section 10.3).

    cp_prime.py <stage-dir> [--no-port]

Run once per boot by cp_root.sh (mode g80carplay-prime, as root, from the RAM stage it has just made in
/tmp/g80carplay/stage), started by cp_service.py when the car is on (ACC) and WARM_AT_BOOT=1. It readies
what a CarPlay start would otherwise do at plug-in time, so the plug-in path is shorter and touches less:

* native helpers: libcpchacha.so and cpstream must run on this unit (else they are linked from the shipped
  objects with the unit's gcc, as cp_engine.native() does, into the stage);
* the console port ("possession", skipped with --no-port: the service saw a USB storage device on the
  port, which then stays the car's): /dev/mfd-iap2 present, the role-switch netlink socket can be made,
  otg_mode read (only reported: a port left in device mode is handed back by the engine, never here), and
  the MFi chip's certificate read ONCE into <stage>/chip_cert.der (root, 0600). The receiver then uses
  that copy instead of reading the chip right after a plug-in, while the car's own iPod check may be
  using the same chip (docs/38 section 5 risk 2). The chip is NOT read when an Apple device is already on
  the bus (the car's iPod stack may be authenticating with it now).

It writes nothing to the card or the unit's flash, never switches the port, never sends anything to a
phone. Status: <stage>/prime.txt (key=value, world-readable). A hard 20 s alarm ends it whatever happens.
Python 2.6 (the head unit) and 3 (host tests). Test hooks: CP_USB_ROOT, CP_PRIME_FAKE_CHIP (a file whose
bytes stand in for the chip's certificate), CP_MFD (stands in for /dev/mfd-iap2), CP_PRIME_NO_NETLINK=1.
"""
import os
import signal
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(HERE, 'lib'), HERE):        # lib/ = in the repository; one folder on the car
    if _p not in sys.path:
        sys.path.insert(0, _p)
import cp_clock  # noqa: E402,F401  (before our other modules: time.time() never jumps)

PHONE_VENDOR = '05ac'
MAX_S = 20


def usb_root():
    return os.environ.get('CP_USB_ROOT') or '/sys/bus/usb/devices'


def console_devices(root=None, port='1-1'):
    """[(name, vendor, device class, [interface classes])] on the console port (and behind a hub on it)."""
    root = root or usb_root()
    out = []
    try:
        names = os.listdir(root)
    except OSError:
        return out
    for n in sorted(names):
        if ':' in n or not (n == port or n.startswith(port + '.')):
            continue
        d = os.path.join(root, n)

        def rd(name, base=d):
            try:
                return open(os.path.join(base, name)).read().strip().lower()
            except (IOError, OSError):
                return ''
        ifs = []
        for m in names:
            if m.startswith(n + ':'):
                c = rd('bInterfaceClass', os.path.join(root, m))
                if c:
                    ifs.append(c)
        out.append((n, rd('idVendor'), rd('bDeviceClass'), ifs))
    return out


def storage_on_port(root=None):
    """True when a USB mass-storage device (interface class 08) is on the console port: music or a
    recovery stick. The boot prime then leaves the port alone (the owner's 'possession is cancelled')."""
    for _n, _v, cls, ifs in console_devices(root):
        if cls == '08' or '08' in ifs:
            return True
    return False


def apple_on_port(root=None):
    return any([v == PHONE_VENDOR for _n, v, _c, _i in console_devices(root)])


def otg_mode():
    import glob
    for pat in ('/sys/bus/spi/devices/*/otg_mode', '/sys/devices/pci*/*/*/otg_mode',
                '/sys/devices/pci*/*/*/*/otg_mode', '/sys/devices/pci*/*/*/*/*/otg_mode'):
        for h in glob.glob(pat):
            try:
                return open(h).read().strip()
            except (IOError, OSError):
                pass
    return ''


def run_quiet(cmd, timeout=15.0):
    try:
        p = subprocess.Popen(cmd, stdout=open(os.devnull, 'w'), stderr=subprocess.STDOUT, close_fds=True)
    except (IOError, OSError):
        return -1
    end = time.time() + timeout
    while p.poll() is None and time.time() < end:
        time.sleep(0.05)
    if p.poll() is None:
        try:
            p.kill()
        except OSError:
            pass
        return -1
    return p.returncode


def native(stage_lib, res):
    """The same checks as cp_engine.native(): the Mac-linked helpers run here, else link the objects."""
    py = sys.executable or 'python'
    lib = os.path.join(stage_lib, 'libcpchacha.so')

    def ok_lib(p):
        return os.path.exists(p) and run_quiet([py, '-c', 'import ctypes, sys; sys.exit(ctypes.CDLL(sys.argv[1]).cp_version() != 1)', p]) == 0
    if ok_lib(lib):
        res['native_lib'] = 'ok'
    else:
        obj = os.path.join(stage_lib, 'cpchacha.obj')
        if os.path.exists(obj) and run_quiet(['gcc', '-shared', '-o', lib, obj]) == 0 and ok_lib(lib):
            res['native_lib'] = 'linked'
        else:
            res['native_lib'] = 'no'
    cand = os.path.join(stage_lib, 'cpstream')
    if os.path.exists(cand) and run_quiet([cand, '--version']) == 0:
        res['native_stream'] = 'ok'
    else:
        objs = [os.path.join(stage_lib, 'cpstream.obj'), os.path.join(stage_lib, 'cpchacha.obj')]
        if all([os.path.exists(o) for o in objs]) and run_quiet(['gcc', '-o', cand] + objs + ['-lpthread']) == 0 \
                and run_quiet([cand, '--version']) == 0:
            res['native_stream'] = 'linked'
        else:
            res['native_stream'] = 'no'


def netlink_ok():
    if os.environ.get('CP_PRIME_NO_NETLINK') == '1':
        return 'skipped'
    try:
        s = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, 31)      # made and closed: nothing is sent
        s.close()
        return 'ok'
    except Exception as e:
        return 'no (%s)' % (str(e)[:40],)


def read_certificate():
    fake = os.environ.get('CP_PRIME_FAKE_CHIP')
    if fake:
        return list(bytearray(open(fake, 'rb').read()))
    import iap2auth as A
    chip = A.Chip()
    try:
        return chip.certificate()
    finally:
        try:
            os.close(chip.fd)
        except OSError:
            pass


def save_certificate(stage, cert):
    import x8_receiver as X8
    data = bytes(bytearray(cert or []))
    if X8.valid_certificate(data) is None:
        return 'invalid (%d bytes)' % len(data)
    path = os.path.join(stage, 'chip_cert.der')
    tmp = path + '.new'
    old = os.umask(0o077)
    try:
        f = open(tmp, 'wb')
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        finally:
            f.close()
        os.chmod(tmp, 0o600)
        os.rename(tmp, path)
    finally:
        os.umask(old)
    return '%d bytes' % len(data)


def port(stage, res):
    mfd = os.environ.get('CP_MFD') or '/dev/mfd-iap2'
    res['mfd_iap2'] = 'yes' if os.path.exists(mfd) else 'no'
    res['netlink'] = netlink_ok()
    res['otg_mode'] = otg_mode() or 'unknown'
    if storage_on_port():
        res['port'] = 'storage-on-port'          # a stick came in after the service looked: hands off
        return
    if apple_on_port():
        res['port'] = 'phone-on-port'
        res['chip_cert'] = 'not read (an Apple device is on the bus: the car may be using the chip)'
        return
    if os.path.exists(os.path.join(stage, 'chip_cert.der')):
        res['chip_cert'] = 'kept'
    else:
        try:
            res['chip_cert'] = save_certificate(stage, read_certificate())
        except Exception as e:
            res['chip_cert'] = 'not read (%s)' % (str(e)[:60],)
    if res['mfd_iap2'] != 'yes':
        res['port'] = 'no-iap2-node'
    elif not (res['netlink'] == 'ok' or res['netlink'] == 'skipped'):
        res['port'] = 'no-role-switch-socket'      # the emulator (no MICOM netlink, docs/13 8.5); the car has it
    else:
        res['port'] = 'ready'


def write_status(stage, res):
    order = ['state', 'port', 'chip_cert', 'mfd_iap2', 'netlink', 'otg_mode', 'native_lib', 'native_stream',
             'secs', 't']
    keys = order + sorted([k for k in res if k not in order])
    text = ''.join(['%s=%s\n' % (k, str(res[k]).replace('\n', ' ')) for k in keys if k in res])
    tmp = os.path.join(stage, 'prime.txt.new')
    f = open(tmp, 'w')
    f.write(text)
    f.close()
    os.chmod(tmp, 0o644)
    os.rename(tmp, os.path.join(stage, 'prime.txt'))


def main(argv):
    if len(argv) < 2 or not os.path.isdir(argv[1]):
        sys.stderr.write('usage: cp_prime.py <stage-dir> [--no-port]\n')
        return 2
    stage = argv[1]
    no_port = '--no-port' in argv[2:]
    t0 = time.time()
    res = {'state': 'running', 't': int(cp_clock.wall())}

    def on_alarm(signum, frame):
        res['state'] = 'timeout'
        res['secs'] = '%.1f' % (time.time() - t0)
        try:
            write_status(stage, res)
        finally:
            os._exit(3)
    signal.signal(signal.SIGALRM, on_alarm)
    signal.alarm(MAX_S)
    try:
        native(os.path.join(stage, 'lib'), res)
    except Exception as e:
        res['native_lib'] = 'error (%s)' % (str(e)[:40],)
    if no_port:
        res['port'] = 'cancelled (USB storage on the console port)'
    else:
        try:
            port(stage, res)
        except Exception as e:
            res['port'] = 'error (%s)' % (str(e)[:60],)
    res['state'] = 'done'
    res['secs'] = '%.1f' % (time.time() - t0)
    signal.alarm(0)
    write_status(stage, res)
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
