# -*- coding: utf-8 -*-
"""CarPlay as an Apps cartridge app: the pure parts (no X, no processes), host-tested by test_carplay.py.
Head unit Python 2.6; also Python 3 for the host tests. Spec: apps/specs/80_carplay.md.

  * g80app/1 lines (launcher <-> cp_app.py, spec 30 section 5)
  * the engine pipe (cp_app.py <-> cp_engine.py, spec 80 section 4): one ASCII line per message
  * key policy: which launcher key does what while CarPlay is open
  * texts: the tile's state line and the app's own screen for each engine state
  * auto-jump: when the app asks the launcher to come to the front (gopro.md D-open default)
  * config whitelist (data/config.txt, Documents/carplay/config.txt)
  * EngineCore: the phone / session state machine of cp_engine.py, with time and the phone injected
  * StartupTimes: the one timing line per session in carplay.log (docs/38 section 3)
"""
import errno
import os
import re


PROC = '/proc'


def engine_running(pid):
    """True while this pid is a CarPlay engine. The pid file outlives a killed engine, and the unit gives its
    pid to another program later: that one must not be signalled, nor keep CarPlay from starting."""
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except OSError as e:
        if e.errno != errno.EPERM:            # the service (meego) looks at root's engine
            return False
    try:
        f = open('%s/%d/cmdline' % (PROC, pid), 'rb')
        try:
            cmd = f.read()
        finally:
            f.close()
    except (IOError, OSError):
        return not os.path.isdir(PROC + '/self')      # a host without /proc: alive is all there is to know
    return b'cp_engine' in cmd or b'g80carplay' in cmd       # cp_root.sh becomes the engine with the same pid


# ------------------------------------------------------------------ g80app/1
_INT_RE = re.compile(r'^-?[0-9]{1,6}$')
KEY_STATUSES = ('press', 'release', 'long', 'cancel')


def parse_launcher_line(line):
    """One launcher -> app line as a tuple, or None when it is not valid g80app/1.
    ('hello', lang, w, h) ('fg',) ('bg',) ('quit',) ('lang', code) ('ping', n) ('key', name, status, n)
    ('menu', id): the app's own menu item was picked (app.json "menu_item", launcher 1.5.0)
    ('menu', id, n): its number was set (an item with a "range", launcher 1.12.0)"""
    p = line.strip().split()
    if not p:
        return None
    c = p[0]
    if c == 'hello' and len(p) >= 5 and p[1] == 'g80app/1':
        try:
            w, h = int(p[3]), int(p[4])
        except ValueError:
            return None
        if not (0 < w <= 4096 and 0 < h <= 4096):
            return None
        return ('hello', p[2], w, h)
    if c in ('fg', 'bg', 'quit') and len(p) == 1:
        return (c,)
    if c == 'lang' and len(p) == 2:
        return ('lang', p[1])
    if c == 'ping' and len(p) == 2 and p[1].isdigit():
        return ('ping', p[1])
    if c == 'menu' and len(p) == 2:
        return ('menu', p[1])
    if c == 'menu' and len(p) == 3 and _INT_RE.match(p[2]):
        return ('menu', p[1], int(p[2]))
    if c == 'key' and len(p) in (3, 4) and p[2] in KEY_STATUSES:
        n = 0
        if len(p) == 4:
            try:
                n = int(p[3])
            except ValueError:
                return None
        return ('key', p[1], p[2], n)
    return None


def title_line(text):
    """'title <text>' cut to the launcher's 60 characters (ASCII only here)."""
    t = ''.join([ch for ch in text if 32 <= ord(ch) < 127])[:60]
    return 'title ' + t if t else 'title'


# ------------------------------------------------------------------ keys (spec 80 section 5)
def phone_height(cfg_h, win_h):
    """The picture height asked of the phone (1280 wide): PHONE_H, or with 0 the window's height in whole
    16-px H.264 blocks (fullscreen 1280x720 -> 720: no scaling at all; 1280x627 under the header -> 624)."""
    h = cfg_h or (int(win_h) // 16) * 16
    return max(480, min(720, h))


_KNOB_TILTS = {
    'up': (0, -1), 'down': (0, 1),
    'left': (-1, 0), 'ul': (-1, 0), 'dl': (-1, 0),
    'right': (1, 0), 'ur': (1, 0), 'dr': (1, 0),
}


def key_action(name, status, n, jog='knob', live=True):
    """What a launcher key does while CarPlay is open (in front). Returns one of
      ('park',)              BACK pressed (when JOG != 'knob'): hide CarPlay behind the Apps grid
      ('engine', line)       a line for the engine (jog / knob / media to the phone)
      None                   swallowed (the car never sees it: the launcher forwards only to the app)
    With JOG=knob (default), CarPlay takes over the jog dial and BACK (matching Durak's spin + push +
    tilts): BACK goes to the phone as AC Back, while MENU (launcher app menu) and HOME (UISM -> bg)
    manage CarPlay state. With JOG=none or swipe, BACK still parks as the safe fallback.
    live: CarPlay's picture is up (engine word 'live'). Without it (plug-in / connecting / ended / error
    screens) the phone has nothing to go back in, so BACK parks there in every JOG mode; BACK's release
    still goes to the engine so a press made while live can never stay held on the phone."""
    if jog == 'knob':
        if name == 'back':
            if status == 'press':
                return ('engine', 'knob-btn back 1') if live else ('park',)
            if status in ('release', 'cancel'):
                return ('engine', 'knob-btn back 0')
            return None
        if name in ('jog', 'tune') and status == 'press' and n:
            return ('engine', 'jog %d' % max(-20, min(20, n)))
        if name in ('push', 'tunepush'):
            if status == 'press':
                return ('engine', 'knob-btn select 1')
            if status in ('release', 'cancel'):
                return ('engine', 'knob-btn select 0')
            return None
        if name in _KNOB_TILTS and status == 'press':
            tx, ty = _KNOB_TILTS[name]
            return ('engine', 'knob-tilt %d %d' % (tx, ty))
    else:
        if name == 'back':
            return ('park',) if status == 'press' else None   # held BACK does nothing: Stop CarPlay is on MENU
        if name == 'jog' and status == 'press' and n:
            return ('engine', 'jog %d' % max(-20, min(20, n)))
    if name in ('seek+', 'seek-') and status in ('press', 'release'):
        return ('engine', 'media %s %d' % ('next' if name == 'seek+' else 'prev', 1 if status == 'press' else 0))
    return None


# ------------------------------------------------------------------ the engine pipe
ENGINE_STATES = ('idle', 'connecting', 'live', 'ended', 'error', 'closing', 'replug', 'test')


def parse_engine_line(line):
    """engine -> app: ('state', word, text) ('video',) ('log', text) ('bye',); None if invalid."""
    s = line.rstrip('\r\n')
    if s == 'video' or s == 'bye':
        return (s,)
    if s.startswith('log '):
        return ('log', s[4:][:300])
    if s.startswith('state '):
        rest = s[6:]
        word, _, text = rest.partition(' ')
        if word in ENGINE_STATES:
            return ('state', word, text[:120])
    return None


def parse_app_line(line):
    """app -> engine: ('fg',) ('bg',) ('quit',) ('start',) ('hud-clear',) ('jog', n) ('media', which, 0|1)
    ('knob-btn', 'reset') ('knob-btn', which, 0|1) ('knob-tilt', x, y) ('set', key, 0|1 or dB); None if invalid."""
    p = line.strip().split()
    if not p:
        return None
    if p[0] in ('fg', 'bg', 'quit', 'start', 'hud-clear') and len(p) == 1:
        return (p[0],)
    if p[0] == 'set' and len(p) == 3 and p[1] in TOGGLE_KEYS and p[2] in ('0', '1'):
        return ('set', p[1], int(p[2]))
    if p[0] == 'set' and len(p) == 3 and p[1] in LEVEL_KEYS and p[2] in LEVEL_WORDS:
        return ('set', p[1], int(p[2]))
    if p[0] == 'jog' and len(p) == 2:
        try:
            return ('jog', max(-20, min(20, int(p[1]))))
        except ValueError:
            return None
    if p[0] == 'media' and len(p) == 3 and p[1] in ('next', 'prev', 'playpause') and p[2] in ('0', '1'):
        return ('media', p[1], int(p[2]))
    if p[0] == 'knob-btn':
        if len(p) == 2 and p[1] == 'reset':
            return ('knob-btn', 'reset')
        if len(p) == 3 and p[1] in ('select', 'back', 'home') and p[2] in ('0', '1'):
            return ('knob-btn', p[1], int(p[2]))
        return None
    if p[0] == 'knob-tilt' and len(p) == 3 and p[1] in ('-1', '0', '1') and p[2] in ('-1', '0', '1'):
        tx, ty = int(p[1]), int(p[2])
        if tx or ty:
            return ('knob-tilt', tx, ty)
        return None
    return None


def receiver_key_line(cmd):
    """An app -> engine key command as the receiver's UDP key line (x15_live.key_loop)."""
    if cmd[0] == 'jog':
        return 'J %d' % cmd[1]
    if cmd[0] == 'media':
        return 'K %s %d' % (cmd[1], cmd[2])
    if cmd[0] == 'knob-btn':
        if cmd[1] == 'reset':
            return 'N reset'
        return 'N %s %d' % (cmd[1], cmd[2])
    if cmd[0] == 'knob-tilt':
        return 'T %d %d' % (cmd[1], cmd[2])
    return None


# ------------------------------------------------------------------ texts (tile state line + screen)
SCREEN = {
    # word: (tile state line, screen line, hint, button)
    'starting': ('Starting', 'Starting', '', None),
    'idle': ('Plug in iPhone', 'Plug in your iPhone', 'Use the USB port in the center console.', None),
    'connecting': ('Connecting', 'Connecting', 'Keep your iPhone unlocked.', None),
    'live': ('Live', 'CarPlay is on', '', None),
    'ended': ('Ended', 'CarPlay ended', 'Unplug and plug in the iPhone, or tap Start.', 'Start CarPlay'),
    'error': ('Not available', 'CarPlay is not available', '', None),
    'closing': ('Closing', 'Closing CarPlay', 'One moment.', None),
    # after a lost link the iPhone did not come back on the bus although it may still be plugged in
    # (it stays a USB host and only charges, docs/47 section 2)
    'replug': ('Plug in iPhone', 'Plug in the iPhone again', 'If it is plugged in, unplug it and plug it back in.', None),
    'test': ('Testing', '', '', None),      # the excursion 19 test run: main|hint from the engine's text
}


def screen_for(word, text=''):
    """(title, main line, hint, button label or None) for an engine state; text = the engine's detail."""
    t, main, hint, button = SCREEN.get(word, SCREEN['error'])
    if word == 'test':
        main, _, hint = (text or '').partition('|')
        return t, main, hint, None
    if word in ('error', 'ended', 'connecting') and text:
        hint = text
    return t, main, hint, button


def tile_title(word, parked):
    t = SCREEN.get(word, SCREEN['error'])[0]
    if word == 'live' and parked:
        return 'Live - tap to show'
    return t


# ------------------------------------------------------------------ auto-jump (gopro.md D-open default)
class AutoFront(object):
    """Jump to the front on the first picture after a plug-in, never after a minimize: a session that
    starts while CarPlay is out of sight asks for the front when its picture arrives, unless the owner
    hid CarPlay (BACK / HOME) after that session started."""

    def __init__(self, enabled=True):
        self.enabled = enabled
        self.hidden_by_user = False

    def session_started(self):
        self.hidden_by_user = False

    def user_hid(self):
        self.hidden_by_user = True

    def on_video(self, in_front):
        """True: send want-fg now."""
        return self.enabled and not in_front and not self.hidden_by_user


# ------------------------------------------------------------------ config (data/config.txt)
# name: (default, kind, lo, hi) - kind int | enum (lo = the choices); config.txt is never executed
CONFIG = {
    'PREWARM': (1, 'int', 0, 1),            # black clip through the decoder before the role switch
    'PREWARM_SECS': (4, 'int', 1, 10),      # the pre-warm's ceiling (it ends earlier on PREWARM_PICS)
    'PREWARM_PICS': (5, 'int', 0, 300),     # decoded pictures that end the pre-warm; 0 = PREWARM_SECS only
    'PREWARM_SETTLE': (1, 'int', 0, 20),    # was 8: an excursion 15 experiment (H1), docs/38 section 2.1
    'OVERLAP': (1, 'int', 0, 1),            # start the receiver with the viewer, not after the pre-warm
    'PLUG_SETTLE': (4, 'int', 1, 30),       # s after the iPhone shows up before the switch (iPod auth)
    'DECODER': ('auto', 'enum', ('auto', 'mix', 'xv', 'x'), None),
    'VIDEO_MAP': ('scale', 'enum', ('scale', 'crop'), None),
    'PHONE_H': (0, 'int', 0, 720),         # picture height asked of the phone (1280 wide); 0 = the window's,
                                           # in whole 16-px blocks (fullscreen 720, under the header 624)
    'JOG': ('knob', 'enum', ('none', 'swipe', 'knob'), None),
    'JOG_AXIS': ('v', 'enum', ('v', 'h'), None),
    'LINK_GRACE': (6, 'int', 2, 30),
    'PHONE_SILENT_WARN': (8, 'int', 2, 120),
    'PHONE_SILENT_EXIT': (25, 'int', 5, 600),
    'NATIVE': (1, 'int', 0, 1),
    'NATIVE_QUEUE': (4, 'int', 1, 30),
    'NATIVE_AUD': (1, 'int', 0, 1),         # 1 = a delimiter after each picture: no picture stuck in the parser (docs/47 7)
    'MAX_FPS': (30, 'int', 15, 60),
    'AUTO_FG': (1, 'int', 0, 1),            # jump to the front on the first picture after a plug-in
    'REPORT': (0, 'int', 0, 1),             # 1 = log the first LOG_SECS of each session to Documents/carplay/reports
    'LOG_SECS': (600, 'int', 10, 86400),
    'SIMULATE': (0, 'int', 0, 1),           # emulator / host: no phone, the receiver replays data/sim
    'HUD': (1, 'int', 0, 1),                # 1 = CarPlay turn arrows to the HUD / cluster over can0 (docs/43 4.1i)
    'HUD_METRIC': (0, 'int', 0, 1),         # HUD distances: 1 = m/km, 0 = ft/mi (as the car's own setting)
    # CarPlay music through the car's speakers as its Jukebox source, the song on the cluster (section 11).
    # One switch for both (owner, 2026-12-22), and since 2026-12-23 for the CarPlay tile in the car's Home > Media,
    # which the service shows while the iPhone is there in place of the empty Jukebox's (section 13)
    'MUSIC': (0, 'int', 0, 1),
    'MUSIC_DEV': ('hw:0,1', 'enum', ('hw:0,1', 'plughw:0,1'), None),
    'MUSIC_HOLD': (15, 'int', 2, 600),      # s of silence before the car's own source comes back
    # spoken directions over whatever the car itself plays (its own source stays on), section 11.6
    'NAVI': (0, 'int', 0, 1),
    # CarPlay's own spoken directions, wherever they are heard; the car map's voice has its own button (section 11.6)
    'NAVI_VOICE': (1, 'int', 0, 1),
    # how loud they are, and Siri and calls, in dB against what the iPhone sends (owner, 2026-12-24)
    'NAVI_LEVEL': (0, 'int', -12, 12),
    'SIRI_LEVEL': (0, 'int', -12, 12),
    # CALL and END on the wheel for the phone's own calls (section 12.4): declares two iAP2 messages no phone was seen
    # accepting yet, so not in the menu; a try that fails is not repeated (Documents/carplay/call_keys.txt)
    'CALL_KEYS': (0, 'int', 0, 1),
    # Siri on the steering wheel's voice button: held = CarPlay's Siri, pressed = the car's own voice command
    # (section 12). On by default since 1.12.0 (owner, 2026-12-29)
    'SIRI': (1, 'int', 0, 1),
    'SIRI_HOLD_MS': (500, 'int', 200, 900), # a press this long is Siri's (the car's own long press: about 950 ms)
    'SIRI_DUPLEX': (0, 'int', 0, 1),        # 1 = the microphone is never closed, even before the echo canceller has learned the car
    # docs/47: the switch back to host waits for a quiet USB link (at least MIN s, at most MAX s); a link
    # still busy at MAX is left in device mode (handed back once it is quiet)
    'PORT_QUIET_MIN': (8, 'int', 0, 60),
    'PORT_QUIET_MAX': (25, 'int', 1, 120),
    'AUTO_RECONNECT': (1, 'int', 0, 1),     # a new session by itself after a lost link (AUTO_MAX in 10 min)
    'AUTO_MAX': (3, 'int', 0, 10),
    'PORT_CYCLE': (0, 'int', 0, 1),         # power-cycle the port when the iPhone does not come back (Excursion 19)
    'TRIAL': (0, 'int', 0, 1),              # run the Excursion 19 test once (docs/47 section 4)
    'X25': (0, 'int', 0, 1),                # once per card: a new pairing identity + the made-up black clip (docs/53)
    'PARK': (1, 'int', 0, 1),               # BACK/HOME: picture parked in the rear-display half, decoder kept (docs/47 s5)
    'PARK_MAX': (600, 'int', 30, 3600),     # s parked before the decoder is stopped anyway
    'PIC_COUNT': (0, 'int', 0, 1),          # test runs: log each resumed decoder's first picture and the touches before it
    'UNIT_LOGS': (0, 'int', 0, 1),          # copy the unit's launcher / shell / kernel logs to Documents/carplay/unit
    # ride out a bad cable (owner, 2026-12-16): after a lost link keep the port in CarPlay mode, the receiver
    # and the warm decoder for RIDE_OUT_SECS; the phone coming back carries on, else the port goes back as before
    'RIDE_OUT': (1, 'int', 0, 1),
    'RIDE_OUT_SECS': (20, 'int', 5, 60),
    # read by the CarPlay service (spec 30 services, spec 80): start CarPlay as soon as an iPhone is plugged
    # in, with no tap (the iPhone is then never the car's iPod source); WARM_AT_BOOT: prewarm the decoder chip
    # out of sight in the rear-display half (y = 720) at boot so CarPlay starts faster
    'CARPLAY_ON_PLUG': (1, 'int', 0, 1),    # on by default since 1.3.0 (owner 2026-12-21)
    'WARM_AT_BOOT': (1, 'int', 0, 1),
}
# settings that are gone: an old config.txt on a card may still have them. JUKEBOX_TILE: part of MUSIC since 1.8.0
OLD_KEYS = ('JUKEBOX_TILE',)
_KEY_RE = re.compile(r'^[A-Z][A-Z0-9_]*$')

# MENU button toggle items (app.json "menu_items", launcher 1.7.0): (menu_id, config_key, label_prefix).
# Launchers before 1.9.0 list no app with more than 6 "menu_items"; what is over is in "menu_more", which they ignore.
MENU_TOGGLES = (
    ('ride-out', 'RIDE_OUT', 'Bad cable guard'),
    ('on-plug', 'CARPLAY_ON_PLUG', 'Auto-start on plug'),
    ('music', 'MUSIC', 'Enable audio relay'),
    ('navi', 'NAVI', 'Directions over radio'),
    ('siri', 'SIRI', 'Siri on voice button'),
    ('voice', 'NAVI_VOICE', 'CarPlay directions'),
    ('warm-boot', 'WARM_AT_BOOT', 'Prewarm at boot'),
)
TOGGLE_KEYS = tuple([t[1] for t in MENU_TOGGLES])
TOGGLE_BY_ID = dict([(t[0], t) for t in MENU_TOGGLES])
# Volumes, taken up at once, also by a running session. Launcher 1.12.0 opens its adjuster for them (app.json "range":
# jog, - and +, a finger on the bar); on an older one each tap is the next of LEVEL_STEPS, then from the start again
MENU_LEVELS = (
    ('siri-level', 'SIRI_LEVEL', 'Siri and call volume'),
    ('navi-level', 'NAVI_LEVEL', 'Directions volume'),
)
LEVEL_STEPS = (-6, 0, 6, 10)
LEVEL_RANGE = [-12, 12, 2]      # the least, the most, one click; dB
LEVEL_SAVE_S = 1.0              # config.txt is written when the knob has been still this long, not at every click
LEVEL_KEYS = tuple([t[1] for t in MENU_LEVELS])
LEVEL_WORDS = tuple([str(db) for db in range(-12, 13)])
LEVEL_BY_ID = dict([(t[0], t) for t in MENU_LEVELS])


def next_level(db):
    """The step after db; a value of one's own in config.txt goes to the next louder step."""
    up = [v for v in LEVEL_STEPS if v > db]
    return up[0] if up else LEVEL_STEPS[0]


def menu_level_label(menu_id, db):
    """'Directions volume: +6 dB' for a volume's item id, or None. 0 = as the iPhone sends it: Normal."""
    t = LEVEL_BY_ID.get(menu_id)
    return None if t is None else '%s: %s' % (t[2], '%+d dB' % db if db else 'Normal')

# Switches that a running CarPlay session takes up only in part (owner, 2026-12-23: say so when one is changed):
# (key, new value) -> what is missing until the iPhone connects again
NOT_AT_ONCE = {
    ('MUSIC', 1): 'the song on the cluster is asked for when the phone connects; sound already open stays silent',
    ('NAVI', 1): 'a stream the phone has open already stays silent',
    ('SIRI', 1): 'the session was set up without it',
    ('RIDE_OUT', 0): 'the receiver that runs was started with the guard',
    ('RIDE_OUT', 1): 'the receiver that runs was started without the guard',
}
SERVICE_KEYS = ('CARPLAY_ON_PLUG', 'WARM_AT_BOOT', 'MUSIC', 'NAVI', 'SIRI')     # all off = the boot service ends, until the next start
RESTART_NOTICE = 'Restart the car to apply this change fully.'


def menu_notice(key, cfg):
    """The pop-up after key was switched (cfg = the settings now), or None. Launcher 1.10.0's "notice"; an older one
    ignores the line."""
    if (key, cfg[key]) in NOT_AT_ONCE or key in SERVICE_KEYS and [k for k in SERVICE_KEYS if cfg[k] == 1] == [key]:
        return RESTART_NOTICE
    return None


def menu_toggle_label(menu_id, val):
    """'Bad cable guard: On' for a toggle item id, or None."""
    t = TOGGLE_BY_ID.get(menu_id)
    if t is None:
        return None
    return '%s: %s' % (t[2], 'On' if val else 'Off')


def update_config_text(text, updates):
    """Replace KEY=value lines in a config.txt string (keeping comments, order, and unknown lines) and
    append any key from updates that was not already present."""
    lines = (text or '').splitlines()
    seen = set()
    out = []
    for line in lines:
        head = line.split('#', 1)[0]
        if '=' in head:
            k = head.split('=', 1)[0].strip()
            if k in updates and _KEY_RE.match(k):
                comment = (' #' + line.split('#', 1)[1]) if '#' in line else ''
                out.append('%s=%s%s' % (k, updates[k], comment))
                seen.add(k)
                continue
        out.append(line)
    for k in sorted(updates.keys()):
        if k not in seen and _KEY_RE.match(k):
            out.append('%s=%s' % (k, updates[k]))
    return '\n'.join(out) + '\n'


def parse_config(text, cfg=None, notes=None):
    """NAME=value lines over the defaults (or over cfg). Unknown names and bad values are noted, not used."""
    out = dict(cfg) if cfg else dict([(k, v[0]) for k, v in CONFIG.items()])
    notes = notes if notes is not None else []
    for raw in (text or '').splitlines():
        line = raw.split('#', 1)[0].strip()
        if not line or '=' not in line:
            continue
        k, v = [x.strip() for x in line.split('=', 1)]
        if k in OLD_KEYS:
            continue
        if not _KEY_RE.match(k) or k not in CONFIG:
            notes.append('config: unknown key %r ignored' % k)
            continue
        default, kind, lo, hi = CONFIG[k]
        if kind == 'int':
            if not _INT_RE.match(v) or not (lo <= int(v) <= hi):
                notes.append('config: %s=%r is invalid; %r kept' % (k, v, out[k]))
                continue
            out[k] = int(v)
        else:
            if v not in lo:
                notes.append('config: %s=%r is invalid; %r kept' % (k, v, out[k]))
                continue
            out[k] = v
    return out


# ------------------------------------------------------------------ the engine's state machine
# ------------------------------------------------------------------ the Excursion 19 test run (docs/47 section 4)
# step id: (instruction, seconds allowed). Nothing to do for the owner: the card measures everything.
TRIAL_STEPS = [
    ('intro', 'CarPlay test: two restarts, then HOME and Apps', 8),
    ('restart', 'Test 1: CarPlay restarts by itself', 120),
    ('cycle', 'Test 2: USB power cut, then CarPlay again', 120),
    ('park', 'Test 3: press HOME, then press Apps', 35),   # 4 s reading + two keys; last step: no closing note
]
PARK_AFTER_HOME = 20                     # s for Apps once HOME was seen (the step's 35 s at the least)
TRIAL_HINT = 'Leave the iPhone plugged in.'


def trial_text(i, left):
    """'main|hint' for the app screen and the viewer: one instruction, Step n of N, live countdown."""
    sid, text, _ = TRIAL_STEPS[i]
    return '%s|Step %d of %d   %s   %d s' % (text, i + 1, len(TRIAL_STEPS), TRIAL_HINT, max(0, int(left + 0.999)))


# ------------------------------------------------------------------ the Excursion 25 check (docs/53)
# Nothing for the owner to do but use CarPlay: shown from the session start until the first picture.
X25_STEPS = [
    ('pair', 'CarPlay check: new pairing, please wait...', 90),
]
X25_HINT = 'Leave the iPhone plugged in.'
X25_HOLD_S = 30                          # s of picture after which the link counts as held


def x25_text(i, left):
    sid, text, _ = X25_STEPS[i]
    return '%s|Step %d of %d   %s   %d s' % (text, i + 1, len(X25_STEPS), X25_HINT, max(0, int(left + 0.999)))


AUTO_REASONS = ('link-lost', 'phone-silent', 'roleswitch-ended', 'receiver-died', 'phone-lost-in-prewarm',
                'trial-restart', 'trial-cycle')


class EngineCore(object):
    """Phone and session decisions of cp_engine.py. The runner calls tick() about 5 times a second with
    the clock and whether an Apple device is on the console port's bus, and does what it returns:
      'start'   start a session (role switch etc.)
    The runner reports session_over(phone_gone) when a session has fully ended (role switch back to host).
    After a session that ended with the iPhone still attached, a new one starts only on 'start' (the
    owner's tap) or after an unplug + plug-in: never in a loop by itself. The role switch takes the phone
    off the host bus and puts it back at the end, so the first GRACE_S after a session ignore the bus."""
    GRACE_S = 15.0
    GONE_S = 3.0
    AUTO_WINDOW = 600.0

    def __init__(self, plug_settle=4.0, auto=False, auto_max=3):
        self.plug_settle = float(plug_settle)
        self.auto = bool(auto)          # docs/47: after a lost link, a new session when the phone is there
        self.auto_max = int(auto_max)
        self.auto_starts = []
        self.present_since = None
        self.replug = False             # gone after a lost link: "plug in again" (it may only be charging)
        self.state = 'idle'           # idle settle session ended error
        self.settle_until = None
        self.ended_at = None
        self.absent_since = None
        self.want_start = False
        self.reason = ''
        self.plug_at = None           # when the iPhone was first seen (or Start tapped): the timing line's 0

    def word(self):
        """The state word for the app (ENGINE_STATES)."""
        if self.state == 'idle' and self.replug:
            return 'replug'
        return {'idle': 'idle', 'settle': 'connecting', 'session': 'connecting', 'ended': 'ended',
                'error': 'error'}[self.state]

    def request_start(self):
        """The owner tapped Start (ended / error screen)."""
        if self.state in ('ended', 'idle', 'error'):
            self.want_start = True

    def fail(self, reason):
        self.state = 'error'
        self.reason = reason

    def tick(self, now, phone):
        if self.state == 'idle':
            if phone:
                self.replug = False
            if phone or self.want_start:
                if phone:
                    self.state = 'settle'
                    self.settle_until = now + (0 if self.want_start else self.plug_settle)
                    self.plug_at = now
                self.want_start = False
            return None
        if self.state == 'settle':
            if not phone:
                self.state = 'idle'
                return None
            if now >= self.settle_until:
                self.state = 'session'
                return 'start'
            return None
        if self.state in ('ended', 'error'):
            if self.want_start:
                self.want_start = False
                if phone:
                    self.state = 'session'
                    self.plug_at = now
                    return 'start'
                self.state = 'idle'
                return None
            if self.state == 'error':
                return None
            if self.auto_ok(now):
                if phone:
                    if self.present_since is None:
                        self.present_since = now
                    if now - self.present_since >= self.plug_settle and now - self.ended_at >= self.plug_settle:
                        self.auto_starts.append(now)
                        self.state = 'session'
                        self.plug_at = now
                        self.present_since = None
                        return 'start'
                else:
                    self.present_since = None
            if now - self.ended_at < self.GRACE_S:
                return None
            if phone:
                self.absent_since = None
            else:
                if self.absent_since is None:
                    self.absent_since = now
                if now - self.absent_since >= self.GONE_S:
                    self.state = 'idle'
                    self.absent_since = None
                    self.replug = self.reason in AUTO_REASONS
            return None
        return None

    def auto_ok(self, now):
        """A lost link (not the owner's or the phone's own end) and fewer than auto_max restarts lately."""
        if not self.auto or self.reason not in AUTO_REASONS:
            return False
        self.auto_starts = [t for t in self.auto_starts if now - t < self.AUTO_WINDOW]
        return len(self.auto_starts) < self.auto_max

    def session_over(self, now, reason=''):
        self.state = 'ended'
        self.reason = reason
        self.ended_at = now
        self.absent_since = None
        self.present_since = None
        self.want_start = False


# ------------------------------------------------------------------ the startup timing line (docs/38 section 3)
class StartupTimes(object):
    """Seconds after the plug-in at which each startup stage was first reached, for one line per session
    in carplay.log (written without REPORT=1), so an ordinary drive measures every speed-up of docs/38:

      startup: plug 0.0 settle 4.0 viewer 4.9 prewarm 6.1 rx_ready 6.3 switch 7.2 ncm 8.6 ... picture 15.1

    Only the first time of a stage counts. Events after the picture (carrier drops) are counted, not timed
    over again: carrier_drops n, plus the first drop's time, answer docs/38 section 4's H1 question."""
    ORDER = ('settle', 'viewer', 'decoder', 'prewarm', 'rx_start', 'rx_ready', 'switch', 'ncm', 'carrier',
             'st_waiting', 'st_session', 'picture', 'carrier_lost')

    def __init__(self, plug_at, now, in_front):
        self.t0 = plug_at if plug_at is not None and plug_at <= now else now
        self.at = {}
        self.in_front = in_front
        self.drops = 0
        self.was_up = False
        self.mark('settle', now)

    def mark(self, stage, now):
        """True the first time a stage is reached."""
        if stage in self.at:
            return False
        self.at[stage] = max(0.0, now - self.t0)
        return True

    def carrier(self, up, now):
        """The gadget link's carrier as read this tick (None = no ncm0 yet)."""
        if up:
            self.mark('carrier', now)
            self.was_up = True
        elif up is not None and self.was_up:
            self.was_up = False
            self.drops += 1
            self.mark('carrier_lost', now)

    def line(self, extra=''):
        parts = ['plug 0.0']
        for k in self.ORDER:
            if k in self.at:
                parts.append('%s %.1f' % (k, self.at[k]))
        for k in sorted(self.at):
            if k not in self.ORDER:
                parts.append('%s %.1f' % (k, self.at[k]))
        parts.append('front %d' % (1 if self.in_front else 0))
        parts.append('carrier_drops %d' % self.drops)
        if extra:
            parts.append(extra)
        return 'startup: ' + ' '.join(parts)
