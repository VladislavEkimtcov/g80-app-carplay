# -*- coding: utf-8 -*-
"""CarPlay turn-by-turn -> head-up display / cluster relay (docs/43_carplay_hud_relay.md).

Head unit, Python 2.6 (also Python 3 for the host tests and the emulator). Pure parts are host-tested
(apps/carplay/test_cp_hud.py); the CAN writer uses ctypes (PF_CAN needs Python 3.3, the unit has 2.6).

    iPhone --iAP2 0x5201/0x5202--> x6_carplay.iap2_session (ROUTE_GUIDANCE hook)
           --> Relay.on_iap2 --> RouteModel (what the phone says) --> Guidance (one maneuver to show)
           --> HudEncoder (profile) --> CAN frames 0x115 (HU_CLU_PE_02) ... --> can0 (CanSocket)

What is measured and what is not (docs/43 section 3): the iAP2 parameter ids come from carplayd's
spec.rs and match identification() parameter 30 (car-accepted); the enum numbers (route state,
maneuver type, units, driving side, exit-angle sign) follow Apple's order and are NOT yet confirmed on
a phone. The CAN side copies the car: 0x115 as AppNavi sends it (encoder 0x82168b0, DLC 8, sent only
when it changes), byte 0 = the maneuver kind and byte 3 = the turn angle as the navigation engine
writes them (CRGMan::MakeRFClusterInfo, docs/43 section 4.1f), the distance, unit and bar exactly as
the engine and AppNavi compute them (section 4.1g), checked against the car's own frames (Excursion
18, section 4.1b). By default only frame shapes the car's HUD has drawn are used (engine_kinds=0):
AppNavi's own (Excursion 18) and the engine's U-turn 1F, roundabout 20 and right exit 11, which the
HUD drew correctly when sent by this relay's encoder (Excursion 20, 2026-12-11, section 4.1i).
engine_kinds=1 adds the engine kinds the HUD has not shown yet (keep, left exit, far forms).

Beyond the arrow (Excursion 23, car 2026-12-13, docs/51 section 8): 0x123 b7 = the approach bar the HUD
draws only with it (100 - progress within the approach, FF = no bar before it, AppNavi's rule: docs/43
section 4.1n), 0x506 = the trip on the cluster (distance and h:mm
left, from the phone's DistanceRemaining / TimeRemainingToDestination), and the next street as CAN-TP F0
on the HUD (cp_tp.py, run as meego). 0x1E5 (the speed limit) stays AppNavi's.
"""
import collections
import os
import struct
import sys
import threading
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(_HERE, 'lib'), _HERE):      # lib/ = in the repository; one folder on the car
    if _p not in sys.path:
        sys.path.append(_p)
import cp_clock  # noqa: E402,F401  (before our other modules: time.time() never jumps)
from cp_can import CanSocket  # noqa: E402,F401
try:
    import cp_tp
except ImportError:              # the relay works without the street text
    cp_tp = None

# ------------------------------------------------------------------ iAP2 route guidance (0x5201/0x5202)
MSG_UPDATE = 0x5201        # RouteGuidanceUpdate
MSG_MANEUVER = 0x5202      # RouteGuidanceManeuverInformation

# RouteGuidanceUpdate parameter ids (carplayd crates/iap2-core/src/spec.rs, route_guidance_update)
U_COMPONENT, U_STATE, U_MSTATE, U_ROAD, U_DEST = 0, 1, 2, 3, 4
U_ETA, U_TIME_LEFT, U_DIST_LEFT, U_DIST_LEFT_STR, U_DIST_LEFT_UNITS = 5, 6, 7, 8, 9
U_DIST_NEXT, U_DIST_NEXT_STR, U_DIST_NEXT_UNITS, U_CURRENT, U_COUNT = 10, 11, 12, 13, 14
U_SOURCE, U_SUPPORTS = 0x13, 0x14      # SourceName: the app that guides; SourceSupportsRouteGuidance: 1 = it gives the car its guidance
# RouteGuidanceManeuverInformation parameter ids (spec.rs, route_maneuver)
M_COMPONENT, M_INDEX, M_DESC, M_TYPE, M_ROAD, M_DIST = 0, 1, 2, 3, 4, 5
M_DIST_STR, M_DIST_UNITS, M_SIDE, M_JUNCTION, M_ANGLE, M_EXIT_ANGLE = 6, 7, 8, 9, 10, 11

# Enum numbers: Apple's order (CPManeuverType; RouteGuidanceState / ManeuverState / units of the
# accessory spec). Car-confirmed maneuver types 1, 2, 11, 14, 23, 24, 25, 49 (iPhone, docs/43 4.1m); the
# rest are unconfirmed (the relay logs the raw numbers).
ROUTE_STATES = {0: 'no-route', 1: 'route-set', 2: 'arrived', 3: 'loading', 4: 'locating',
                5: 'rerouting', 6: 'proceed-to-route'}
MANEUVER_STATES = {0: 'continue', 1: 'initial', 2: 'prepare', 3: 'execute'}
UNITS = {0: 'km', 1: 'mi', 2: 'm', 3: 'yd', 4: 'ft'}
MANEUVER_TYPES = [
    'no-turn', 'left', 'right', 'straight', 'u-turn', 'follow-road', 'enter-roundabout',
    'exit-roundabout', 'off-ramp', 'on-ramp', 'arrive-end-of-navigation', 'start-route',
    'arrive', 'keep-left', 'keep-right', 'enter-ferry', 'exit-ferry', 'change-ferry',
    'start-route-u-turn', 'u-turn-at-roundabout', 'left-at-end', 'right-at-end',
    'off-ramp-left', 'off-ramp-right', 'arrive-left', 'arrive-right', 'u-turn-when-possible',
    'arrive-end-of-directions'] + ['roundabout-exit-%d' % n for n in range(1, 20)] + [
    'sharp-left', 'sharp-right', 'slight-left', 'slight-right', 'change-highway',
    'change-highway-left', 'change-highway-right']

# Every maneuver type -> one of the few arrow kinds a HUD can draw (the profile maps kinds to codes).
KINDS = ('none', 'straight', 'left', 'right', 'slight-left', 'slight-right', 'sharp-left',
         'sharp-right', 'u-turn', 'keep-left', 'keep-right', 'exit-left', 'exit-right',
         'roundabout', 'arrive', 'arrive-left', 'arrive-right', 'arrived')
_KIND_OF = {
    'no-turn': 'straight', 'left': 'left', 'right': 'right', 'straight': 'straight',
    'u-turn': 'u-turn', 'follow-road': 'straight', 'enter-roundabout': 'roundabout',
    'exit-roundabout': 'roundabout', 'off-ramp': 'exit-right', 'on-ramp': 'keep-right',
    'arrive-end-of-navigation': 'arrive', 'start-route': 'straight', 'arrive': 'arrive',
    'keep-left': 'keep-left', 'keep-right': 'keep-right', 'enter-ferry': 'straight',
    'exit-ferry': 'straight', 'change-ferry': 'straight', 'start-route-u-turn': 'u-turn',
    'u-turn-at-roundabout': 'u-turn', 'left-at-end': 'left', 'right-at-end': 'right',
    'off-ramp-left': 'exit-left', 'off-ramp-right': 'exit-right', 'arrive-left': 'arrive-left',
    'arrive-right': 'arrive-right', 'u-turn-when-possible': 'u-turn',
    'arrive-end-of-directions': 'arrive', 'sharp-left': 'sharp-left', 'sharp-right': 'sharp-right',
    'slight-left': 'slight-left', 'slight-right': 'slight-right', 'change-highway': 'straight',
    'change-highway-left': 'keep-left', 'change-highway-right': 'keep-right'}


# Maneuvers that are on a highway whatever the speed: their approach (the bar) is the engine's highway one.
HIGHWAY_TYPES = ('off-ramp', 'off-ramp-left', 'off-ramp-right', 'change-highway', 'change-highway-left',
                 'change-highway-right')


def maneuver_name(t):
    if t is None:
        return 'unknown'
    if 0 <= t < len(MANEUVER_TYPES):
        return MANEUVER_TYPES[t]
    return 'type-%d' % t


def maneuver_kind(t, driving_side=None):
    """The arrow kind for an iAP2 maneuver type number (unknown numbers: 'straight', never 'none',
    so an unexpected type still shows that a maneuver is coming)."""
    name = maneuver_name(t)
    if name.startswith('roundabout-exit-'):
        return 'roundabout'
    return _KIND_OF.get(name, 'straight')


# What the HUD says when the phone names no street (owner 2026-12-20: like Google Maps, "Turn right" beats a
# blank). At most TEXT_MAX (32) UTF-16 units; kept short for the HUD line.
_PHRASE_OF = {
    'no-turn': u'Continue', 'left': u'Turn left', 'right': u'Turn right', 'straight': u'Continue straight',
    'u-turn': u'Make a U-turn', 'follow-road': u'Follow the road', 'enter-roundabout': u'Enter the roundabout',
    'exit-roundabout': u'Exit the roundabout', 'off-ramp': u'Take the exit', 'on-ramp': u'Take the ramp',
    'arrive-end-of-navigation': u'Arrive at destination', 'start-route': u'Head to the route',
    'arrive': u'Arrive at destination', 'keep-left': u'Keep left', 'keep-right': u'Keep right',
    'enter-ferry': u'Take the ferry', 'exit-ferry': u'Leave the ferry', 'change-ferry': u'Change ferry',
    'start-route-u-turn': u'Make a U-turn', 'u-turn-at-roundabout': u'U-turn at the roundabout',
    'left-at-end': u'Turn left at the end', 'right-at-end': u'Turn right at the end',
    'off-ramp-left': u'Take the exit on the left', 'off-ramp-right': u'Take the exit on the right',
    'arrive-left': u'Destination on the left', 'arrive-right': u'Destination on the right',
    'u-turn-when-possible': u'U-turn when possible', 'arrive-end-of-directions': u'Arrive at destination',
    'sharp-left': u'Sharp left', 'sharp-right': u'Sharp right', 'slight-left': u'Slight left',
    'slight-right': u'Slight right', 'change-highway': u'Change highway',
    'change-highway-left': u'Keep left to change highway', 'change-highway-right': u'Keep right to change highway'}
_ORDINAL = {1: u'1st', 2: u'2nd', 3: u'3rd'}


def maneuver_phrase(t):
    """The words for an iAP2 maneuver type number, for the HUD street line when the phone sends no street:
    "Turn right", "Take the 2nd exit" (roundabout exit n), "Continue" for an unknown number."""
    name = maneuver_name(t)
    if name.startswith('roundabout-exit-'):
        n = int(name[len('roundabout-exit-'):])
        return u'Take the %s exit' % _ORDINAL.get(n, u'%dth' % n)
    return _PHRASE_OF.get(name, u'Continue')


def _uint(b):
    v = 0
    for x in b:
        v = (v << 8) | (x & 0xFF)
    return v


def _int16(b):
    v = _uint(b[:2])
    return v - 0x10000 if v >= 0x8000 else v


def _utf8(b):
    raw = bytearray(b)
    while raw and raw[-1] == 0:
        raw = raw[:-1]
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError:
        return raw.decode('latin-1')


def _u16_list(b):
    return [_uint(b[i:i + 2]) for i in range(0, len(b) - 1, 2)]


def parse_update(plist):
    """RouteGuidanceUpdate params [(id, [bytes])] -> dict of the fields present."""
    out = {}
    for pid, b in plist:
        if pid == U_COMPONENT:
            out['component'] = _uint(b)
        elif pid == U_STATE:
            out['state'] = _uint(b)
        elif pid == U_MSTATE:
            out['maneuver_state'] = _uint(b)
        elif pid == U_ROAD:
            out['road'] = _utf8(b)
        elif pid == U_DEST:
            out['destination'] = _utf8(b)
        elif pid == U_ETA:
            out['eta'] = _uint(b)
        elif pid == U_TIME_LEFT:
            out['time_left'] = _uint(b)
        elif pid == U_DIST_LEFT:
            out['dist_left'] = _uint(b)
        elif pid == U_DIST_LEFT_STR:
            out['dist_left_str'] = _utf8(b)
        elif pid == U_DIST_LEFT_UNITS:
            out['dist_left_units'] = _uint(b)
        elif pid == U_DIST_NEXT:
            out['dist_next'] = _uint(b)
        elif pid == U_DIST_NEXT_STR:
            out['dist_next_str'] = _utf8(b)
        elif pid == U_DIST_NEXT_UNITS:
            out['dist_next_units'] = _uint(b)
        elif pid == U_CURRENT:
            out['current'] = _u16_list(b)
        elif pid == U_SOURCE:
            out['source'] = _utf8(b)
        elif pid == U_SUPPORTS:
            out['supports'] = _uint(b)
        elif pid == U_COUNT:
            out['count'] = _uint(b)
    return out


def parse_maneuver(plist):
    out = {}
    for pid, b in plist:
        if pid == M_COMPONENT:
            out['component'] = _uint(b)
        elif pid == M_INDEX:
            out['index'] = _uint(b)
        elif pid == M_DESC:
            out['description'] = _utf8(b)
        elif pid == M_TYPE:
            out['type'] = _uint(b)
        elif pid == M_ROAD:
            out['road'] = _utf8(b)
        elif pid == M_DIST:
            out['dist'] = _uint(b)
        elif pid == M_DIST_STR:
            out['dist_str'] = _utf8(b)
        elif pid == M_DIST_UNITS:
            out['dist_units'] = _uint(b)
        elif pid == M_SIDE:
            out['side'] = _uint(b)
        elif pid == M_JUNCTION:
            out['junction'] = _uint(b)
        elif pid == M_EXIT_ANGLE:
            out['exit_angle'] = _int16(b)
    return out


class Guidance(object):
    """What the HUD should show now. active False = no guidance (clear the HUD)."""

    def __init__(self, active=False, kind='none', mtype=None, dist_m=None, value=None, tenths=None,
                 unit=None, road='', state='no-route', exit_angle=None, side=None, trip=None, trip_s=None):
        self.active = active
        self.kind = kind
        self.mtype = mtype
        self.dist_m = dist_m          # meters to the maneuver (phone's number)
        self.value = value            # displayed distance as the car rounds it, whole part
        self.tenths = tenths          # displayed tenth digit, None = no decimal shown
        self.unit = unit              # 'km' 'mi' 'm' 'ft'
        self.road = road
        self.state = state
        self.exit_angle = exit_angle  # roundabout exit, degrees (phone's number)
        self.side = side              # phone's driving side (1 = left-hand traffic, unconfirmed)
        self.trip = trip              # (whole, tenths, unit) to the destination as the car shows it, or None
        self.trip_s = trip_s          # seconds to the destination (phone's TimeRemainingToDestination)
        self.bar_m = None             # meters for the approach bar: dist_m counted down by the car's speed
        self.near_m = None            # this maneuver's approach length (Relay._approach); None: the profile's near_m

    def key(self):
        return (self.active, self.kind, self.value, self.tenths, self.unit)

    def describe(self):
        if not self.active:
            return 'off (%s)' % self.state
        d = '-' if self.value is None else ('%d' % self.value if self.tenths is None else
                                            '%d.%d' % (self.value, self.tenths))
        return '%s %s %s (%s, %s m)%s' % (self.kind, d, self.unit or '', maneuver_name(self.mtype),
                                          self.dist_m, (' onto %s' % self.road) if self.road else '')


def car_distance(meters, metric):
    """The distance as the car shows it on the HUD: AppNavi's formatter 0x80d7b40 (docs/43 4.1d),
    the same steps as the engine's CRGMan::ClusterSetRemainDistNA (section 4.1g; constants 0.000621,
    3.28084, 0.05, 0.5, 10 read from libiEngine2.so). (whole, tenths or None, unit) or Nones.
    Imperial: 0 -> 0 ft; 1-3 m -> 10 ft; 4-15 m -> feet down to 10; 16-289 m -> feet down to 50
    (900 ft at most); up to 160949 m -> tenths of a mile, truncated after + 0.05; beyond: whole miles.
    Metric: up to 9 m -> 5 or 10 m; up to 299 m -> down to 10 m; up to 949 m -> nearest 100 m; up to
    99949 m -> tenths of a km (nearest); beyond: whole km."""
    if meters is None:
        return None, None, None
    m = max(0, int(meters))
    if metric:
        if m == 0:
            return 0, None, 'm'
        if m <= 9:
            return (5 if m < 8 else 10), None, 'm'
        if m <= 299:
            return m // 10 * 10, None, 'm'
        if m <= 949:
            return (m + 50) // 100 * 100, None, 'm'
        if m <= 99949:
            t = (m + 50) // 100
            return t // 10, t % 10, 'km'
        return (m + 500) // 1000, None, 'km'
    if m == 0:
        return 0, None, 'ft'
    if m <= 3:
        return 10, None, 'ft'
    ft = int(m * 3.28084)
    if m <= 15:
        return ft // 10 * 10, None, 'ft'
    if m <= 289:
        return ft // 50 * 50, None, 'ft'
    if m <= 160949:
        t = int((m * 0.000621 + 0.05) * 10)
        return t // 10, t % 10, 'mi'
    return int(m * 0.000621 + 0.5), None, 'mi'


_UNIT_M = {'km': 1000.0, 'mi': 1609.344, 'm': 1.0, 'ft': 0.3048, 'yd': 0.9144}


def display_meters(text, units):
    """The phone's display text + units enum -> meters (used only when the phone sent no meters)."""
    d = parse_display(text, units)
    if d is None:
        return None
    whole, tenths, unit = d
    return int((whole + (tenths or 0) / 10.0) * _UNIT_M[unit] + 0.5)


def parse_display(text, units):
    """The phone's own display string ("0.2", "500", "1,2") + units enum -> (whole, tenths, unit)."""
    unit = UNITS.get(units)
    if not text or unit is None:
        return None
    t = text.strip().replace(',', '.')
    num = ''
    for ch in t:
        if ch.isdigit() or ch == '.':
            num += ch
        elif num:
            break
    if not num or num == '.':
        return None
    if '.' in num:
        whole, frac = num.split('.', 1)
        whole = int(whole or '0')
        tenths = int(frac[0]) if frac[:1].isdigit() else 0
        return whole, tenths, unit
    return int(num), None, unit


def road_from_description(desc):
    """The street in a maneuver description, for apps that leave AfterManeuverRoadName empty: Google Maps
    sends "Merge onto 485 North" as ManeuverDescription only (hmg_nemesis #135, a Hyundai/Genesis head unit).
    The text after the last " onto ", cut at " toward "; '' when there is no " onto " (English only)."""
    if not desc:
        return u''
    i = desc.rfind(u' onto ')
    if i < 0:
        return u''
    road = desc[i + 6:]
    j = road.find(u' toward ')
    if j >= 0:
        road = road[:j]
    return road.strip().rstrip(u'.,;:').strip()


class RouteModel(object):
    """The phone's route guidance as last reported (RouteGuidanceUpdate + ManeuverInformation)."""

    ACTIVE_STATES = (1, 6)       # route-set, proceed-to-route (rerouting keeps the last arrow, below)

    def __init__(self, metric=False):
        self.metric = metric
        self.reset()

    def reset(self):
        self.update = {}
        self.maneuvers = {}
        self.updates = 0

    def feed(self, msgid, plist):
        if msgid == MSG_UPDATE:
            u = parse_update(plist)
            if u.get('state') is not None and u.get('state') != self.update.get('state'):
                if u['state'] in (0, 2):              # no route / arrived: forget the list
                    self.maneuvers = {}
            self.update.update(u)
            self.updates += 1
        elif msgid == MSG_MANEUVER:
            m = parse_maneuver(plist)
            if 'index' in m:
                old = self.maneuvers.get(m['index'], {})
                old.update(m)
                self.maneuvers[m['index']] = old
        elif msgid == 'end':
            self.reset()

    def guidance(self):
        u = self.update
        st = u.get('state')
        state = ROUTE_STATES.get(st, 'state-%s' % st)
        if st is None or st == 0:
            return Guidance(state=state)
        if st == 2:
            return Guidance(True, 'arrived', None, 0, 0, None, 'm' if self.metric else 'ft', '', state)
        if st not in self.ACTIVE_STATES and st != 5:
            return Guidance(state=state)
        cur = u.get('current') or []
        m = {}
        for i in cur:
            if i in self.maneuvers:
                m = self.maneuvers[i]
                break
        if not m and cur:
            return Guidance(state=state + ' (maneuver %d not yet received)' % cur[0])
        if not m:
            return Guidance(state=state + ' (no current maneuver)')
        dist = u.get('dist_next')
        if dist is None:
            dist = display_meters(u.get('dist_next_str'), u.get('dist_next_units'))
        value, tenths, unit = car_distance(dist, self.metric)
        left = u.get('dist_left')
        if left is None:
            left = display_meters(u.get('dist_left_str'), u.get('dist_left_units'))
        trip = car_distance(left, self.metric) if left is not None else None
        return Guidance(True, maneuver_kind(m.get('type'), m.get('side')), m.get('type'), dist,
                        value, tenths, unit, m.get('road') or road_from_description(m.get('description')), state,
                        m.get('exit_angle'), m.get('side'),
                        trip, u.get('time_left'))


# ------------------------------------------------------------------ HUD profile and encoder
# 0x115 as the car sends it (docs/43 4.1b measured, 4.1d/4.1f/4.1g code): b0 maneuver kind, b1-2 0,
# b3 direction in 48 steps of 7.5 deg clockwise (0C right, 24 left), b4-5 distance (whole part,
# big-endian), b6 unit (30 ft, 20 mi, 10 km, 00 m), b7 = bar << 4 | tenth digit. Bar: 10 - progress/10
# while the maneuver is near (A far away, 0 at the junction), F with no distance.
#
# Arrow kind -> (near b0, near b3, far b0). Near = within near_m of the maneuver; far b3 is the car's
# heading in the car's frames: the relay takes it from AppNavi's own idle frames (far_b3=-1, see
# Relay._poll). far b0 None = the near form at every distance. b3 None = from the roundabout exit angle.
# FRAMES_CAR: only shapes the car's HUD has drawn. AppNavi's (Excursion 18: 0D with a turn angle, far
# 43/46, destination 70/72) and, drawn right when this encoder sent them (Excursion 20, docs/43 4.1i):
# slight right 0D/06, U-turn 1F/24, roundabout 20/0C, right exit 11/0C. The engine's 0D angles stand in
# for the kinds the HUD has not shown (keep, left exit); far forms stay 43/46. 70 = destination on the
# right, 72 = on the left (AppNavi's screen in both drives; the engine's side of 8004 / 802E agrees).
FRAMES_CAR = {
    'straight': (0x0D, 0x00, None), 'left': (0x0D, 0x24, 0x46), 'right': (0x0D, 0x0C, 0x43),
    'slight-left': (0x0D, 0x2A, None), 'slight-right': (0x0D, 0x06, None),
    'sharp-left': (0x0D, 0x1E, 0x46), 'sharp-right': (0x0D, 0x12, 0x43),
    'u-turn': (0x1F, 0x24, 0x46),
    'keep-left': (0x0D, 0x2A, None), 'keep-right': (0x0D, 0x06, None),
    'exit-left': (0x0D, 0x2A, None), 'exit-right': (0x11, 0x0C, None),
    'roundabout': (0x20, None, None),
    'arrive': (0x70, 0x00, 0x70), 'arrive-left': (0x72, 0x00, 0x72), 'arrive-right': (0x70, 0x00, 0x70),
}
# Slight turns, keeps and exits have no far form (owner's drives 2026-12-16, docs/43 4.1m): AppNavi's far
# 43/46 is a full turn, so the I-57 ramp (keep-right 0.4 mi, off-ramp-right 9.9 mi) showed a hard right.
# They keep their near arrow at every distance, as 'straight' does.
# FRAMES_ENGINE (engine_kinds=1): the engine's kinds (docs/43 4.1f table); HUD icons not yet seen for
# 12, 41/42/44/45/47/48, 60-6B, A1/A2/A4/A5 (1F, 20 and 11 drawn right, Excursion 20). exit = highway
# family 2 (the HUD drew 11 as an exit ramp), keep = family 1.
FRAMES_ENGINE = {
    'straight': (0x0D, 0x00, 0x41), 'left': (0x0D, 0x24, 0x46), 'right': (0x0D, 0x0C, 0x43),
    'slight-left': (0x0D, 0x2A, 0x47), 'slight-right': (0x0D, 0x06, 0x42),
    'sharp-left': (0x0D, 0x1E, 0x45), 'sharp-right': (0x0D, 0x12, 0x44),
    'u-turn': (0x1F, 0x24, 0x48),
    'keep-left': (0x0D, 0x2A, 0xA2), 'keep-right': (0x0D, 0x06, 0xA1),
    'exit-left': (0x12, 0x24, 0xA5), 'exit-right': (0x11, 0x0C, 0xA4),
    'roundabout': (0x20, None, None),
    'arrive': (0x70, 0x00, 0x70), 'arrive-left': (0x72, 0x00, 0x72), 'arrive-right': (0x70, 0x00, 0x70),
}
# Left-hand traffic (phone's driving side 1): the U-turn turns the other way (engine 1F/0C, far 49; the
# HUD has drawn only 1F/24, so car mode keeps the right turn).
UTURN_LHT = {'car': (0x0D, 0x0C, 0x43), 'engine': (0x1F, 0x0C, 0x49)}
# Roundabout, engine: near 20 + exit angle (45 deg steps), far 60 + clock hour (engine table 0101-010D).
ROUNDABOUT_FAR = {0x00: 0x60, 0x06: 0x62, 0x0C: 0x63, 0x12: 0x64, 0x18: 0x66, 0x1E: 0x68, 0x24: 0x69,
                  0x2A: 0x6B}
DEST_KINDS = (0x70, 0x71, 0x72) + tuple(range(0x73, 0x7F))
ARRIVED = 0x03
# AppNavi's 0x115 b0 when it is not guiding: 08 no route, 01 map SD removed (AppNavi exits). Every
# other b0 (09/0A route search, 02 not on the route, 0D/4x/7x/03 guiding) = AppNavi owns the HUD
# (car: both Excursion 18 drives, docs/43 4.1h).
NAVI_IDLE_KINDS = (0x08, 0x01)


def rx_ids(prof):
    """The CAN ids the relay listens to: those it writes (AppNavi writes them too), AppNavi's 0x506 and 0x1E5
    (its speed limit, never written by us) and the car's speed."""
    out = [prof['tbt_id']]
    for k in ('eta_id', 'approach_id', 'speed_id', 'limit_id'):
        if prof.get(k) and prof[k] not in out:
            out.append(prof[k])
    return out

PROFILE_DEFAULTS = {
    'tbt_id': 0x115,          # HU_CLU_PE_02
    'status_idle': 0x08,      # byte 0 with no guidance (AppNavi's reset value of the record, 0x810672d)
    'idle_frame': '',         # whole idle frame as hex (overrides status_idle when set)
    'engine_kinds': 0,        # 1 = also the engine kinds the car has not shown (U-turn, exit, keep, roundabout)
    'near_m': 488,            # the engine's approach length: near form and the bar within it (car: 1600 ft)
    'near_highway_m': 1760,   # the same on a highway (engine: 1600 + 160 m, docs/43 4.1n); 0 = near_m everywhere
    'highway_kmh': 88,        # a keep left / right counts as a highway one from this speed (55 mph)
    'far_b3': -1,             # b3 of far / arrived frames: -1 = AppNavi's heading (its idle frames), else fixed
    'exit_angle_sign': 1,     # phone's exit angle * sign = clockwise degrees (GUESS until a phone is logged)
    'repeat_s': 0,            # 0 = send on change only (as AppNavi); > 0 = also repeat every n s
    'min_gap_ms': 200,        # at most one frame per gap (the phone may update several times a second)
    'yield_to_navi': 1,       # 1 = stay off the bus while the built-in navigation (AppNavi) is guiding
    'resume_s': 5,            # AppNavi idle this long (08 on 0x115, FF on 0x506) before the relay resumes
    'eta_id': 0x506,          # AppNavi's arrival-time frame: b0 FF = no route (car, docs/43 4.1h)
    'arrived_s': 3,           # arrival shown this long, then the HUD is cleared (AppNavi: 03 with 0 ft
                              # 1 s, 03 without distance 2 s, then 08; car, Excursion 18, docs/43 4.1j)
    'approach_id': 0x123,     # HU_CLU_PE_07: b7 = the HUD's approach bar (Excursion 23); 0 = not sent
    'trip': 1,                # 1 = the trip on the cluster in eta_id (0x506, Excursion 23); 0 = not sent
    'street': 1,              # 1 = the next street on the HUD (CAN-TP F0 through cp_tp.py); 0 = not sent
    'limit_id': 0x1E5,        # AppNavi's speed limit: listened to for the record, never written; 0 = not
    'speed_id': 0x56E,        # vehicle speed, b0 km/h, on change (docs/49 2.2): the approach bar counts the
                              # phone's distance down between its updates (owner, 2026-12-16); 0 = off
}
for _k in KINDS:
    PROFILE_DEFAULTS['kind.' + _k] = ''   # "b0 b3 far" hex override, e.g. kind.right=0D 0C 43 (far - = none)
for _u, _v in (('km', 0x10), ('m', 0x00), ('mi', 0x20), ('ft', 0x30)):
    PROFILE_DEFAULTS['unit.' + _u] = _v   # byte 6 (engine ClusterSetRemainDistNA, docs/43 4.1g)


def load_profile(paths):
    """Defaults, overridden by each existing file in order. Unknown keys are kept (logged by caller)."""
    prof = dict(PROFILE_DEFAULTS)
    unknown = []
    for p in paths:
        if not p or not os.path.isfile(p):
            continue
        for line in open(p).read().splitlines():
            line = line.split('#', 1)[0].strip()
            if '=' not in line:
                continue
            k, v = [x.strip() for x in line.split('=', 1)]
            if k not in PROFILE_DEFAULTS:
                unknown.append(k)
                continue
            if isinstance(PROFILE_DEFAULTS[k], str):
                if k.startswith('kind.') and v and _kind_override(v) is None:
                    unknown.append(k)
                    continue
                prof[k] = v
            else:
                try:
                    prof[k] = int(v, 0)
                except ValueError:
                    unknown.append(k)
    prof['_unknown'] = unknown
    return prof


def _kind_override(v):
    """'0D 0C 43' -> (0x0D, 0x0C, 0x43); far '-' -> None; b3 '-' -> None (roundabout angle). Bad: None."""
    parts = v.split()
    if len(parts) != 3:
        return None
    out = []
    for x in parts:
        if x == '-':
            out.append(None)
            continue
        try:
            n = int(x, 16)
        except ValueError:
            return None
        if not 0 <= n <= 0xFF:
            return None
        out.append(n)
    if out[0] is None:
        return None
    return tuple(out)


APPROACH_HEAD = bytes(bytearray([0, 0, 0, 0xC0, 0xFF, 0xFF, 0x0F]))   # 0x123 b0-6, never changed in the car
APPROACH_NONE = 0x64                 # b7 with no route, and when arrived (car)
APPROACH_OFF = 0xFF                  # b7 = no bar: a maneuver still beyond its approach (car: every far 43/46
                                     # frame), and the destination approach (70/72)
TRIP_IDLE = bytes(bytearray([0xFF, 0xFF, 0xFF, 0x00, 0xFF, 0xFF, 0x0F, 0x00]))   # AppNavi's 0x506, no route


def approach_b7(dist_m, near_m):
    """0x123 b7 within the approach (docs/43 4.1c table and 4.1j: 100 - the engine's progress, 0 -> 1): 64
    at near_m, counting down to 1 at the junction. Car: 900 ft 56-59, 500 ft 30-33, 50 ft 2-5. Beyond near_m
    there is no bar: APPROACH_OFF (HudEncoder._tbt)."""
    near_m = max(1, near_m)
    progress = int(100 * (near_m - min(max(dist_m, 0), near_m)) / near_m)
    return max(1, 100 - progress)


def approach_bar(dist_m, near_m):
    """b7 high nibble while near: the engine's record bar = progress / 10 (GS+0xab5 * 205 >> 11),
    progress = percent of the approach driven; AppNavi sends 0xA - bar (docs/43 4.1g)."""
    near_m = max(1, near_m)
    progress = int(100 * (near_m - min(max(dist_m, 0), near_m)) / near_m)
    return 0xA - progress // 10


def snap_angle(deg):
    """Clockwise degrees -> b3 in the engine's 45-degree set (00 06 0C 12 18 1E 24 2A)."""
    return (int(round((deg % 360) / 45.0)) % 8) * 6


class HudEncoder(object):
    """Guidance -> {can_id: 8 bytes}, the 0x115 layout the car sends (see the tables above)."""

    def __init__(self, profile=None):
        self.p = profile or dict(PROFILE_DEFAULTS)
        self.heading = None          # AppNavi's compass b3 (0-47), set by the relay from its idle frames

    def head_b3(self):
        """b3 of far, destination and arrived frames: the car's compass heading, as the engine puts it
        there (GetClusterDirectionForCompass, docs/43 4.1f), taken from AppNavi's idle frames; or far_b3."""
        fb = self.p.get('far_b3', -1)
        if fb is not None and fb >= 0:
            return fb & 0xFF
        return self.heading or 0

    def idle(self):
        """Every frame the relay writes, as AppNavi sends it with no route (the relay prefers AppNavi's
        own last frame where it saw one: Relay._frames)."""
        out = {}
        if self.p.get('approach_id'):
            out[self.p['approach_id']] = APPROACH_HEAD + bytes(bytearray([APPROACH_NONE]))
        if self.p.get('trip') and self.p.get('eta_id'):
            out[self.p['eta_id']] = TRIP_IDLE
        hx = self.p.get('idle_frame') or ''
        if hx:
            b = bytearray(bytes_from_hex(hx))[:8]
            while len(b) < 8:
                b.append(0)
            out[self.p['tbt_id']] = bytes(b)
            return out
        b = bytearray(8)
        b[0] = self.p['status_idle'] & 0xFF
        b[5] = 0x0A
        b[7] = 0xF0
        out[self.p['tbt_id']] = bytes(b)
        return out

    def trip(self, g):
        """0x506 for <g>'s trip (docs/43 4.1j, Excursion 23: 23 01 25 .. 000C 0A00 = 12.3 mi, 1:37 on the
        cluster): b0 unit nibble | tenth digit, b1-2 hours and minutes left (binary, rounded up), b3 0 (a
        direction in 48 steps relative to the car, 0/48 = ahead in the car's frames; the phone gives none),
        b4-5 the whole part, b6-7 0A 00. None without both distance and time from the phone."""
        if g.trip is None or g.trip[0] is None or g.trip_s is None:
            return None
        whole, tenths, unit = g.trip
        b = bytearray(8)
        b[0] = (self.p.get('unit.' + (unit or ''), 0) & 0xF0) | ((tenths or 0) & 0xF)
        mins = (max(0, int(g.trip_s)) + 59) // 60
        h, m = mins // 60, mins % 60
        if h > 99:
            h, m = 99, 59
        b[1], b[2], b[3] = h, m, 0
        whole = max(0, min(0xFFFF, int(whole)))
        b[4], b[5] = whole >> 8, whole & 0xFF
        b[6], b[7] = 0x0A, 0x00
        return bytes(b)

    def shape(self, g):
        """(near b0, near b3, far b0) for <g>'s kind, None for no arrow."""
        mode = 'engine' if self.p.get('engine_kinds') else 'car'
        ov = self.p.get('kind.' + g.kind) or ''
        if ov:
            return _kind_override(ov)
        if g.kind == 'u-turn' and g.side == 1:
            return UTURN_LHT[mode]
        tab = FRAMES_ENGINE if mode == 'engine' else FRAMES_CAR
        sh = tab.get(g.kind)
        if sh is None or sh[1] is not None or g.kind != 'roundabout':
            return sh
        # roundabout: 20 + the exit angle as b3 (no angle from the phone: 20/00, straight across); far
        # away the engine's clock-hour kind, or in car mode AppNavi's far turn 43/46 by side
        b3 = 0
        if g.exit_angle is not None:
            b3 = snap_angle(g.exit_angle * (self.p.get('exit_angle_sign') or 1))
        if mode == 'engine':
            return (sh[0], b3, ROUNDABOUT_FAR[b3])
        return (sh[0], b3, 0x43 if b3 in (0x06, 0x0C, 0x12) else 0x46 if b3 in (0x1E, 0x24, 0x2A) else None)

    def encode(self, g):
        """{can_id: 8 bytes} for <g>: 0x115, and 0x123 / 0x506 where the profile sends them (0x506 None:
        no trip from the phone, the bus keeps AppNavi's)."""
        if not g.active:
            return self.idle()
        out, b7 = self._tbt(g)
        if self.p.get('approach_id'):
            out[self.p['approach_id']] = APPROACH_HEAD + bytes(bytearray([b7]))
        if self.p.get('trip') and self.p.get('eta_id'):
            out[self.p['eta_id']] = None if g.kind == 'arrived' else self.trip(g)
        return out

    def _tbt(self, g):
        """({0x115: frame}, 0x123 b7) for an active <g>."""
        p = self.p
        b = bytearray(8)
        unit_byte = p.get('unit.' + (g.unit or ''), 0) & 0xFF
        if g.kind == 'arrived':               # car: 0300000C000030A0 (b3 = heading, distance 0)
            b[0], b[3] = ARRIVED, self.head_b3()
            if g.value is None:               # car, a second later: 0300000C000A00F0 (no distance)
                b[5], b[7] = 0x0A, 0xF0
            else:
                b[6], b[7] = unit_byte, 0xA0
            return {p['tbt_id']: bytes(b)}, APPROACH_NONE
        sh = self.shape(g)
        if sh is None:
            return {p['tbt_id']: self.idle()[p['tbt_id']]}, APPROACH_NONE
        near_b0, near_b3, far_b0 = sh
        dest = near_b0 in DEST_KINDS
        bar_m = g.bar_m if g.bar_m is not None else g.dist_m
        near_m = g.near_m or p['near_m']
        far = bar_m is not None and bar_m > near_m
        if far and far_b0 is not None and not dest:
            b[0], b[3], bar = far_b0, self.head_b3(), 0xA
        else:                             # destination 70/72: b3 = heading, as the engine writes it
            b[0], b[3] = near_b0, self.head_b3() if dest else (near_b3 or 0) & 0xFF
            bar = 0xA if (dest or far) else approach_bar(bar_m or 0, near_m)
        if dest or far or g.dist_m is None or g.value is None:
            b7 = APPROACH_OFF                 # the bar appears where the approach starts, as AppNavi's
        else:
            b7 = approach_b7(bar_m, near_m)
        if g.value is None:                   # no distance: as AppNavi's no-unit frames (000A00F0)
            b[5], b[7] = 0x0A, 0xF0
            return {p['tbt_id']: bytes(b)}, b7
        value = max(0, min(0xFFFF, int(g.value)))
        if unit_byte & 0xF0 == 0:             # AppNavi: no unit nibble -> at least 10
            value = max(value, 10)
        b[4], b[5] = value >> 8, value & 0xFF
        b[6] = unit_byte
        b[7] = ((bar & 0xF) << 4) | ((g.tenths or 0) & 0xF)
        return {p['tbt_id']: bytes(b)}, b7


def bytes_from_hex(s):
    s = ''.join(s.split())
    return bytes(bytearray([int(s[i:i + 2], 16) for i in range(0, len(s) - 1, 2)]))


def hexs(b):
    return ''.join(['%02X' % x for x in bytearray(b)])


def _brief(d):
    """A parsed iAP2 dict on one line, keys sorted, long texts cut."""
    parts = []
    for k in sorted(d.keys()):
        v = d[k]
        if isinstance(v, str) or (str is bytes and isinstance(v, unicode)):  # noqa: F821 (Python 2)
            v = v if len(v) <= 60 else v[:57] + '...'
            if str is bytes and not isinstance(v, str):
                v = v.encode('utf-8')        # Python 2: the dump is written as UTF-8 bytes
            parts.append('%s="%s"' % (k, v))
        else:
            parts.append('%s=%s' % (k, v))
    return '{' + ', '.join(parts) + '}'


def decode_115(data):
    """Raw field view of a 0x115 frame (for logs and the emulator's can_sim --decoder)."""
    b = bytearray(data)
    if len(b) < 8:
        return 'short frame'
    return 'kind=%02x code=%04x b3=%02x dist=%d unit=%02x bar=%x tenth=%d' % (
        b[0], (b[1] << 8) | b[2], b[3], (b[4] << 8) | b[5], b[6], b[7] >> 4, b[7] & 0xF)


def limit_mph(data):
    """The posted limit in AppNavi's 0x1E5 (b7, mph on this car: Excursion 23), None = no limit (b7 FF)."""
    b = bytearray(data)
    return b[7] if len(b) >= 8 and 0 < b[7] < 0xFE else None


def decode(can_id, data):
    """can_sim.py decoder hook: names the HUD/cluster frames of docs/39 + docs/43."""
    names = {0x115: 'HU_CLU_PE_02 (TBT)', 0x123: 'HU_CLU_PE_07', 0x1E5: 'HU_CLU_PE_11',
             0x506: 'HU_CLU_P_00', 0x114: 'media state', 0x1E3: 'HU_CLU_PE_09 (iBox)'}
    if can_id not in names:
        return None
    if can_id == 0x115:
        return '%s %s' % (names[can_id], decode_115(data))
    return names[can_id]


class ListSink(object):
    """Test / dry-run sink: records (time, id, bytes)."""

    def __init__(self):
        self.frames = []
        self.inbox = []              # (can_id, data) other senders' frames, for recv()

    def send(self, can_id, data):
        self.frames.append((time.time(), can_id, bytes(data)))
        return True

    def recv(self):
        return self.inbox.pop(0) if self.inbox else None

    def close(self):
        pass


# ------------------------------------------------------------------ the next street (CAN-TP F0)
class TpHelper(object):
    """The relay's side of cp_tp.py: started on the first street, as meego when we are root (root cannot use
    meego's session bus, findings F8), fed one hex payload per line; its answers are logged. A helper that
    cannot start or dies is tried again after RETRY_S, at most STARTS times; the HUD arrow never waits on it."""
    STARTS = 3
    RETRY_S = 30.0
    CLOSE_WAIT_S = 4.0               # at the end: time for the last clear to go out

    def __init__(self, log=None, clock=time.time, python=None, script=None, popen=None, address=None):
        self.log = log or (lambda s: None)
        self.clock = clock
        self.python = python or sys.executable or 'python'
        self.script = script or os.path.join(os.path.dirname(os.path.abspath(__file__)), 'cp_tp.py')
        self.popen = popen
        self.address = address       # None: found at start (find_bus_address)
        self.proc = None
        self.starts = 0
        self.retry_at = 0.0
        self.sent = 0
        self.answers = collections.deque(maxlen=50)

    def command(self, addr):
        inner = '%s %s serve' % (self.python, self.script)
        if hasattr(os, 'getuid') and os.getuid() == 0:
            return ['su', 'meego', '-c', "DBUS_SESSION_BUS_ADDRESS='%s' exec %s" % (addr, inner)], None
        env = dict(os.environ)
        env['DBUS_SESSION_BUS_ADDRESS'] = addr
        return [self.python, self.script, 'serve'], env

    def _start(self):
        now = self.clock()
        if self.starts >= self.STARTS or now < self.retry_at:
            return False
        self.starts += 1
        self.retry_at = now + self.RETRY_S
        addr = self.address or (cp_tp.find_bus_address() if cp_tp else None)
        if cp_tp is None or not cp_tp.safe_address(addr):
            self.log('hud: street text off: %s' % ('no cp_tp.py' if cp_tp is None else 'no session bus address'))
            return False
        try:
            cmd, env = self.command(addr)
            if self.popen is not None:
                self.proc = self.popen(cmd, env)
            else:
                import subprocess
                self.proc = subprocess.Popen(cmd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                             stderr=subprocess.STDOUT, close_fds=True)
                t = threading.Thread(target=self._read, args=(self.proc,))
                t.daemon = True
                t.start()
            self.log('hud: street helper started (%s)' % ('su meego' if cmd[0] == 'su' else 'same user'))
            return True
        except Exception as e:
            self.proc = None
            self.log('hud: street helper failed to start: %r' % (e,))
            return False

    def _read(self, proc):
        try:
            for line in iter(proc.stdout.readline, b''):
                line = line.decode('utf-8', 'replace').strip() if isinstance(line, bytes) else line.strip()
                if line:
                    self.answers.append(line)
                    self.log('hud: street %s' % line)
        except Exception:
            pass

    def put(self, payload):
        """Hand one payload to the helper (never blocks on the bus, never raises)."""
        if self.proc is not None and self.proc.poll() is not None:
            self.log('hud: street helper ended (%s)' % self.proc.poll())
            self.proc = None
        if self.proc is None and not self._start():
            return False
        try:
            self.proc.stdin.write(('%s\n' % hexs(payload)).encode('ascii'))
            self.proc.stdin.flush()
            self.sent += 1
            return True
        except Exception as e:
            self.log('hud: street helper write failed: %r' % (e,))
            self.proc = None
            return False

    def close(self):
        """stdin closed: the helper sends what waits (the clear) and ends; killed if it does not."""
        proc, self.proc = self.proc, None
        if proc is None:
            return
        try:
            proc.stdin.close()
        except Exception:
            pass
        end = time.time() + self.CLOSE_WAIT_S
        while proc.poll() is None and time.time() < end:
            time.sleep(0.05)
        if proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass


# ------------------------------------------------------------------ the relay
class Relay(object):
    """Receives the iAP2 hook calls, keeps the model, sends changed frames (rate-limited), clears the
    HUD when the session ends. sink: CanSocket-like (send/close) or a callable returning one (opened
    lazily, retried every 10 s, so a missing can0 never breaks CarPlay). log: callable(text)."""

    def __init__(self, sink, profile=None, metric=False, log=None, clock=time.time, street=None):
        self.sink_factory = sink if callable(sink) and not hasattr(sink, 'send') else None
        self.sink = None if self.sink_factory else sink
        self.enc = HudEncoder(profile)
        self.p = self.enc.p
        self.model = RouteModel(metric)
        self.log_out = log or (lambda s: None)
        self.clock = clock
        # the last minutes, kept in memory for a driver's "Clear navi arrow" dump (the receiver's own log is
        # off in normal use, REPORT=0): relay lines, frames, and every phone message, parsed
        self.events = collections.deque(maxlen=self.HISTORY)
        self.phone = collections.deque(maxlen=self.HISTORY)
        self.last_phone_at = {}      # msgid -> clock() of the phone's last 0x5201 / 0x5202
        self.facts = collections.deque(maxlen=100)       # who guides and whether it tells the car (guidance_last.txt); no names of places
        self.fact = self.t0 = None
        self.user_cleared = None     # Guidance.key() the driver cleared: hidden until the phone's picture changes
        self.user_clears = 0
        self.lock = threading.Lock()
        self.last = {}               # can_id -> bytes last sent
        self.last_sent_at = 0.0
        self.pending = None          # frames waiting for the min gap
        self.shown = None            # Guidance.key() last shown
        self.sent = 0
        self.errors = 0
        self.updates = 0
        self.sink_retry_at = 0.0
        self.active_seen = False
        self.stopped = False
        self.timer = None
        self.managed = list(self.enc.idle().keys())    # the ids we write (and watch others write)
        self.foreign = {}            # can_id -> last frame another sender (AppNavi) put on the bus
        self.foreign_seen = {}       # distinct foreign frames logged (at most FOREIGN_LOG of them)
        self.overwritten = 0         # our arrow replaced by another sender's frame, then re-sent
        self.on_bus = {}             # can_id -> the frame last put on the bus (by us or by AppNavi)
        self.navi_115 = False        # AppNavi's last 0x115 says it is guiding
        self.navi_eta = False        # AppNavi's last 0x506 says a route is set
        self.yielded = False         # AppNavi guides: we send nothing
        self.resume_at = None        # AppNavi idle since: resume at this time
        self.yields = 0
        self.arrived_at = None       # when the phone's arrival was first shown (cleared after arrived_s)
        self.street = street if self.p.get('street') else None   # TpHelper-like: put(payload), close()
        self.street_text = None      # the street we put on the HUD (None: nothing of ours, AppNavi's stands)
        self.streets = 0
        self.speed_id = self.p.get('speed_id') or 0
        self.speed_kmh = None        # the car's last 0x56E (sent on change only: it holds until the next)
        self.speed_at = None
        self.limit_id = self.p.get('limit_id') or 0
        self.limit = None            # AppNavi's last speed limit (0x1E5), only listened to: it draws it itself
        self.limit_at = None         # when its last 0x1E5 came (None: none heard)
        self.limits = 0              # 0x1E5 frames with a limit
        self.map_card = None         # the maps' card is in the slot (x15_live): without it no AppNavi, no speed limit
        self.odo_m = 0.0             # meters driven, the integral of speed_kmh up to speed_at
        self.dr = None               # the bar's count-down: see _reckon
        self.approach = None         # (maneuver, approach length) once its bar has started: see _approach

    FOREIGN_LOG = 200
    HISTORY = 600                    # entries per ring (events, phone messages)
    DUMPS_KEPT = 10

    def log(self, text):
        self.events.append((self.clock(), text))
        self.log_out(text)

    def _note(self, text):
        """History only (frames, AppNavi's frames): too many for the log."""
        self.events.append((self.clock(), text))
    ARRIVED_PLAIN_S = 1.0            # AppNavi: 03 with distance 0 for 1 s, then 03 without a distance

    def _view(self):
        """What to show now: the phone's guidance, except that an arrival is shown as AppNavi shows it
        (car, Excursion 18: 03 with 0 ft for 1 s, 03 without distance for 2 s, then idle 08) and then
        cleared, though the phone may stay in its arrived state, or on the destination at 0 m, for as long
        as its screen says "arrived" (Google Maps, car 2026-12-12: the HUD kept the finished trip).
        A destination maneuver at 0 m counts as an arrival, as it does for AppNavi."""
        g = self.model.guidance()
        if self.user_cleared is not None:
            if g.active and g.key() == self.user_cleared:
                return Guidance(state=g.state + ', cleared by the driver')
            self.user_cleared = None         # the phone's picture changed: show it again
        arrived = g.active and (g.kind == 'arrived' or (g.kind in ('arrive', 'arrive-left', 'arrive-right')
                                                         and g.dist_m is not None and g.dist_m <= 0))
        if not arrived:
            self.arrived_at = None
            self._reckon(g)
            self._approach(g)
            return g
        now = self.clock()
        if self.arrived_at is None:
            self.arrived_at = now
        age = now - self.arrived_at
        if age >= self.p.get('arrived_s', 3):
            return Guidance(state=g.state + ', arrival shown')
        unit = 'm' if self.model.metric else 'ft'
        if age >= self.ARRIVED_PLAIN_S:
            return Guidance(True, 'arrived', g.mtype, 0, None, None, unit, '', g.state)
        return Guidance(True, 'arrived', g.mtype, 0, 0, None, unit, '', g.state)

    # -- the approach bar between the phone's updates (owner's drives 2026-12-16, docs/43 4.1m)
    # The phone sends a new distance only when its own display changes: 0.1 mi steps (161 m) above
    # 0.1 mi, so the bar over the last 488 m fell in thirds. Between updates the distance is counted down
    # by the car's speed (0x56E), never outside the band the phone's figure allows (figure +- half a step)
    # and never back up for the same maneuver. When the figure steps down by one step, the car is at the
    # boundary between the two figures, the midpoint: the count-down restarts there.
    def _speed(self, kmh):
        now = self.clock()
        self.odo_m = self._odo(now)
        self.speed_kmh, self.speed_at = kmh, now

    def _odo(self, now):
        if self.speed_kmh is None or self.speed_at is None:
            return self.odo_m
        return self.odo_m + self.speed_kmh / 3.6 * max(0.0, now - self.speed_at)

    def _step(self, dist):
        """Meters between two of the phone's distance figures at <dist> (its own units when it sent them)."""
        units = UNITS.get(self.model.update.get('dist_next_units'))
        if units == 'mi':
            return 160.9
        if units == 'km':
            return 100.0
        if units == 'yd':
            return 45.7
        if units == 'm':
            return 50.0 if dist >= 100 else 10.0
        if units == 'ft':
            return 15.24
        if self.model.metric:
            return 100.0 if dist >= 1000 else 50.0
        return 160.9 if dist >= 150 else 15.24

    def _reckon(self, g):
        """Set g.bar_m: the phone's distance counted down by the car's speed since the phone's last figure."""
        if not self.speed_id or not g.active or g.dist_m is None:
            self.dr = None
            return
        now = self.clock()
        phone = float(g.dist_m)
        step = self._step(phone)
        key = (g.mtype, g.kind, g.road)
        dr = self.dr
        odo = self._odo(now)
        if dr is None or dr['key'] != key or phone > dr['phone'] + step * 0.5:
            dr = self.dr = {'key': key, 'phone': phone, 'anchor': phone, 'odo': odo, 'low': phone}
        elif phone != dr['phone']:
            gap = dr['phone'] - phone
            anchor = (dr['phone'] + phone) / 2.0 if abs(gap - step) < step * 0.25 else phone
            dr.update(phone=phone, anchor=anchor, odo=odo)
        est = dr['anchor'] - (odo - dr['odo'])
        est = max(phone - step / 2.0, min(phone + step / 2.0, est))
        est = max(0.0, min(est, dr['low']))
        dr['low'] = est
        g.bar_m = est

    # -- where the bar starts (docs/43 4.1n): the engine shows it from the guide distance of the road the
    # maneuver is on, 1760 m on a highway and about 488 m elsewhere. The phone does not tell the road, so:
    # exits and highway changes are highway maneuvers, a keep is one at highway speed, a turn never is.
    def _approach(self, g):
        """Set g.near_m. Decided once per maneuver, when its bar starts, so slowing down on the way (a queue at
        the exit) never makes a running bar jump or vanish."""
        if not g.active or g.dist_m is None:
            self.approach = None
            return
        near, far = self.p['near_m'], self.p.get('near_highway_m') or 0
        dist = g.bar_m if g.bar_m is not None else g.dist_m
        key = (g.mtype, g.kind, g.road)
        if self.approach is not None and (self.approach[0] != key or dist > max(near, far)):
            self.approach = None             # the next maneuver, or a new route to the same one
        if self.approach is None:
            if near < dist <= far and (maneuver_name(g.mtype) in HIGHWAY_TYPES or (
                    g.kind in ('keep-left', 'keep-right') and (self.speed_kmh or 0) >= self.p['highway_kmh'])):
                self.approach = (key, far)
            elif dist <= near:
                self.approach = (key, near)
        g.near_m = self.approach[1] if self.approach is not None else near

    def _show(self, g):
        if g.key() != self.shown:
            self.log('hud: %s' % g.describe())
            self.shown = g.key()

    # -- hook (called from the iAP2 thread)
    def on_iap2(self, msgid, plist):
        with self.lock:
            self._poll()
            if msgid in (MSG_UPDATE, MSG_MANEUVER):
                self.updates += 1
                self.last_phone_at[msgid] = self.clock()
                try:
                    d = parse_update(plist) if msgid == MSG_UPDATE else parse_maneuver(plist)
                except Exception as e:
                    d = {'error': repr(e)}
                self.phone.append((self.clock(), '%04X %s' % (msgid, _brief(d))))
                self._facts(msgid, d)
            else:
                self.phone.append((self.clock(), '%s' % (msgid,)))
            self.model.feed(msgid, plist)
            if msgid == MSG_MANEUVER:
                m = parse_maneuver(plist)
                self.log('hud: maneuver %s type %s (%s) %s m%s' % (
                    m.get('index'), m.get('type'), maneuver_name(m.get('type')), m.get('dist'),
                    (' onto %s' % m['road']) if m.get('road') else ''))
            g = self._view()
            self._show(g)
            if g.active:
                self.active_seen = True
            if not self.active_seen:
                return                       # nothing shown yet: leave AppNavi's frames alone
            if self.yielded:                 # the built-in navigation owns the HUD
                if msgid == 'end':
                    self.active_seen = False
                    self.last = {}
                return
            self._want(self._frames(g), force=(msgid == 'end'))
            self._street(g)
            if msgid == 'end':
                self.active_seen = False     # the next session starts clean
                self.last = {}

    def _facts(self, msgid, d):
        """Which app guides, whether it says that it gives guidance to a car, the route's state, and whether maneuvers come: an app that
        gives none (Waze up to 5.24, docs/43 section 8) sends a source and no 0x5202."""
        new = msgid == MSG_UPDATE and 'source' in d and d['source'] != self.model.update.get('source')
        if self.fact is None or new:
            self.fact = {'maneuvers': 0}
        f = dict(self.fact)
        for k in ('source', 'supports', 'state'):
            if k in d and msgid == MSG_UPDATE:
                f[k] = d[k]
        if 'source' in f:
            f['source'] = str(f['source'].encode('ascii', 'replace').decode('ascii'))    # for the log, under Python 2, too
        f['maneuvers'] = min(1, f['maneuvers'] + (msgid == MSG_MANEUVER))
        if f == self.fact:
            return
        self.fact = f
        text = 'guidance from %s, supports route guidance: %s, route: %s, maneuvers: %s' % (
            '"%s"' % f['source'] if 'source' in f else 'an app without a name', f.get('supports', 'not said'),
            ROUTE_STATES.get(f.get('state'), f.get('state', 'not said')), f['maneuvers'] and 'yes' or 'none yet')
        if not self.facts and self.map_card is not None:
            self._fact('map card in the slot: %s' % ('yes' if self.map_card else
                                                     'no, so no speed limit from the built-in maps'))
        self._fact(text)

    def _fact(self, text):
        now = self.clock()
        self.t0 = self.t0 or now
        self.facts.append('%8.2f %s' % (now - self.t0, text))
        self.log('hud: ' + text)

    def _limit(self, data):
        """AppNavi's 0x1E5: noted, never sent, repeated or changed by us (docs/43 section 4.1o)."""
        limit = limit_mph(data)
        self.limit_at = self.clock()
        self._note('bus %03X %s (speed limit of the built-in maps: %s)' % (self.limit_id, hexs(data), limit or 'none'))
        if limit is not None:
            self.limits += 1
            if self.limits == 1:
                self._fact('speed limit from the built-in maps: yes')
        self.limit = limit

    def _frames(self, g):
        """The frames for <g>; where we have nothing to show, AppNavi's own last frame where we saw one (so
        the HUD and cluster go back to exactly what the built-in maps showed), else the profile's idle frame
        (for 0x123 / 0x506 only after we wrote them)."""
        out = {}
        for k, v in self.enc.idle().items():
            if k in self.foreign:
                out[k] = self.foreign[k]
            elif k == self.p['tbt_id'] or k in self.on_bus:
                out[k] = v               # 0x123 / 0x506: only once we wrote them (never AppNavi's guessed idle)
        if g.active:
            for k, v in self.enc.encode(g).items():
                if v is not None:
                    out[k] = v
        return out

    def _street(self, g):
        """The next street on the HUD (CAN-TP F0) for <g>: the phone's road after the maneuver while guiding,
        cleared when guidance ends. Sent on change only; a clear only after a street of ours. A maneuver with
        no street (or only blanks) shows its name instead ("Turn right"), never an empty line."""
        if self.street is None:
            return
        text = u''
        if g.active and g.kind != 'arrived':
            text = (g.road or u'').strip() or maneuver_phrase(g.mtype)
        if cp_tp is not None:
            text = text[:cp_tp.TEXT_MAX]
        if text == (self.street_text or u''):
            return
        self._street_send(text)

    def _street_send(self, text):
        if cp_tp is None:
            return
        self.street_text = text or None
        self.streets += 1
        self.log('hud: street %s' % (('"%s"' % text) if text else 'cleared'))
        try:
            self.street.put(cp_tp.tp_street(text))
        except Exception as e:
            self.log('hud: street put failed %r' % (e,))

    def _poll(self):
        sink = self.sink
        if sink is None or not hasattr(sink, 'recv'):
            return
        for _i in range(50):
            fr = sink.recv()
            if not fr:
                return
            can_id, data = fr[0], bytes(fr[1])
            if self.speed_id and can_id == self.speed_id:
                if len(data) >= 1:
                    self._speed(bytearray(data)[0])
                continue
            if self.limit_id and can_id == self.limit_id:
                self._limit(data)
                continue
            eta = can_id == self.p.get('eta_id') and len(data) >= 1
            if can_id not in self.managed:
                if eta:
                    self._navi_state(eta=bytearray(data)[0] != 0xFF)
                continue
            self.foreign[can_id] = data
            self.on_bus[can_id] = data
            self._note('bus %03X %s (other sender)' % (can_id, hexs(data)))
            if data not in self.foreign_seen and len(self.foreign_seen) < self.FOREIGN_LOG:
                self.foreign_seen[data] = 1
                self.log('hud: other sender %03X %s  %s' % (can_id, hexs(data),
                                                          decode_115(data) if can_id == 0x115 else ''))
            if can_id == self.p['tbt_id'] and len(data) >= 1:
                b = bytearray(data)
                if b[0] == self.p['status_idle'] and len(b) >= 4 and b[3] < 48:
                    self.enc.heading = b[3]  # AppNavi's idle frame carries the compass (car, Excursion 20)
                self._navi_state(tbt=b[0] not in NAVI_IDLE_KINDS, kind=b[0])
            elif eta:
                self._navi_state(eta=bytearray(data)[0] != 0xFF)
            if self.yielded:
                continue
            if not (self.shown and self.shown[0]):
                self.last[can_id] = data     # nothing of ours shown: the bus shows AppNavi's frame
                continue
            ours = self.last.get(can_id)
            # ours again, encoded anew (a far frame takes AppNavi's new heading as the car's do); an id we
            # leave to AppNavi (0x506 without a trip from the phone) only follows its frames
            frames = self._frames(self._view())
            self.last[can_id] = data         # what the bus shows now: _want sees ours as a change
            if self.active_seen and frames.get(can_id) != data:
                if ours is not None and ours != data:
                    self.overwritten += 1
                self._want(frames)

    def _navi_state(self, tbt=None, eta=None, kind=None):
        """AppNavi's guidance state from its own frames; yield to it at once, resume once it has been
        idle for resume_s (its frames are sent on change only, so the last one stands until the next)."""
        if tbt is not None:
            self.navi_115 = tbt
        if eta is not None:
            self.navi_eta = eta
        if not self.p.get('yield_to_navi'):
            return
        if self.navi_115 or self.navi_eta:
            self.resume_at = None
            if not self.yielded:
                self._yield(kind)
        elif self.yielded and self.resume_at is None:
            self.resume_at = self.clock() + self.p.get('resume_s', 3)

    def _yield(self, kind):
        self.yielded = True
        self.yields += 1
        self.pending = None
        why = ('0x115 kind %02X' % kind) if kind is not None else '0x506 route set'
        self.log('hud: yield to the built-in navigation (%s)' % why)
        # our frames may still be the last ones on the bus (AppNavi sends on change only, so its own
        # 0x123/0x506 may never come, and its 0x506 can come before its 0x115): put AppNavi's back
        idle = self.enc.idle()
        back = {}
        for tid in self.managed:
            cur = self.on_bus.get(tid)
            navi = self.foreign.get(tid, idle.get(tid))
            if cur is not None and navi is not None and cur != navi and self.last.get(tid) == cur:
                back[tid] = navi
        if back:
            self._send(back)
        if self.street is not None and self.street_text is not None:
            self._street_send(u'')       # AppNavi's own street comes when it has one

    def _resume(self):
        self.yielded = False
        self.resume_at = None
        self.log('hud: built-in navigation idle, relay resumes')
        for k, v in self.on_bus.items():
            self.last[k] = v                 # the bus shows AppNavi's frame: ours is a change
        g = self._view()
        self._show(g)
        if self.active_seen:
            self._want(self._frames(g), force=True)
            self._street(g)

    # -- timer (called by tick(): from a thread or the owner's loop)
    def tick(self):
        with self.lock:
            self._poll()
            now = self.clock()
            if self.yielded:
                if self.resume_at is not None and now >= self.resume_at:
                    self._resume()
                return
            if self.arrived_at is not None and self.active_seen:
                g = self._view()             # the arrival steps run on the clock, not on phone updates
                self._show(g)
                self._want(self._frames(g))
                self._street(g)
            elif self.dr is not None and self.active_seen and self.shown and self.shown[0] and self.speed_kmh:
                g = self._view()             # the approach bar runs on the car's speed between phone updates
                self._want(self._frames(g))
            if self.pending and (now - self.last_sent_at) * 1000.0 >= self.p['min_gap_ms']:
                self._send(self.pending)
            elif (self.p['repeat_s'] > 0 and self.last and self.active_seen and self.shown and self.shown[0]
                  and now - self.last_sent_at >= self.p['repeat_s']):
                self._send(self.last, repeat=True)

    def _want(self, frames, force=False):
        changed = dict([(k, v) for k, v in frames.items() if self.last.get(k) != v])
        if not changed:
            return
        now = self.clock()
        if force or (now - self.last_sent_at) * 1000.0 >= self.p['min_gap_ms']:
            self._send(changed)
        else:
            self.pending = changed

    def _open(self):
        if self.sink is not None:
            return self.sink
        now = self.clock()
        if self.sink_factory is None or now < self.sink_retry_at:
            return None
        try:
            self.sink = self.sink_factory()
            self.log('hud: CAN open')
        except Exception as e:
            self.sink_retry_at = now + 10.0
            self.log('hud: CAN not available: %r' % (e,))
        return self.sink

    def _send(self, frames, repeat=False):
        self.pending = None
        sink = self._open()
        if sink is None:
            return
        for can_id in sorted(frames.keys()):
            data = frames[can_id]
            try:
                ok = sink.send(can_id, data)
            except Exception as e:
                ok = False
                self.log('hud: send %03X failed: %r' % (can_id, e))
            self._note('sent %03X %s%s%s' % (can_id, hexs(data), ' (repeat)' if repeat else '', '' if ok else ' FAILED'))
            if ok:
                self.sent += 1
                self.last[can_id] = data
                self.on_bus[can_id] = data
            else:
                self.errors += 1
        self.last_sent_at = self.clock()

    def run_timer(self, period=0.1):
        """Background ticker (daemon thread). stop() ends it and waits for it, so it never wakes while
        Python 2 tears the process down (module globals already None: 'NoneType' object is not callable)."""
        sleep = time.sleep

        def loop():
            while not self.stopped:
                sleep(period)
                try:
                    self.tick()
                except Exception as e:
                    self.log('hud: tick error %r' % (e,))
        t = threading.Thread(target=loop)
        t.daemon = True
        t.start()
        self.timer = t
        return t

    def stop(self):
        """End of the receiver: a HUD still showing our arrow is cleared (the session's 'end' did not come)."""
        self.stopped = True
        t = self.timer
        if t is not None and t is not threading.current_thread():
            t.join(2.0)
        with self.lock:
            if self.yielded:
                self.pending = None          # AppNavi owns the HUD: leave its frame alone
            elif self.active_seen:
                self.model.reset()
                self._send(dict([(k, v) for k, v in self._frames(Guidance()).items() if self.last.get(k) != v]))
                self.active_seen = False
            elif self.pending:
                self._send(self.pending)
            if self.street is not None:
                if self.street_text is not None and not self.yielded:
                    self._street_send(u'')
                try:
                    self.street.close()
                except Exception:
                    pass
            if self.sink is not None:
                try:
                    self.sink.close()
                except Exception:
                    pass

    # -- the driver's "Clear navi arrow" (CarPlay's MENU menu, launcher 1.5.0; docs/43 section 4.1k)
    def user_clear(self, dump_dir=None):
        """Clear the HUD now and keep it clear until the phone's picture changes (a stuck arrow stays away,
        also when the relay resumes after the built-in navigation). While the built-in navigation guides the
        bus is left alone. Writes the relay's recent history to dump_dir. Returns a one-line summary."""
        with self.lock:
            self.user_clears += 1
            g = self.model.guidance()
            self.user_cleared = g.key() if g.active else None
            self.arrived_at = None
            try:
                text = self.dump_text()      # the state as the driver saw it, before the clear
            except Exception as e:
                text = 'dump failed: %r\n' % (e,)
            self.log('hud: cleared by the driver (%s)%s' % (g.describe(), ', built-in navigation guides: bus left alone'
                                                           if self.yielded else ''))
            self._show(self._view())
            if not self.yielded:
                self.pending = None
                self._send(self._frames(Guidance()))   # once, whatever we think the bus shows
                if self.street is not None:
                    self._street_send(u'')
        path = None
        if dump_dir:
            path = self.write_dump(dump_dir, text)
        return 'cleared%s' % ((', dump %s' % os.path.basename(path)) if path else (', no dump' if dump_dir else ''))

    def dump_text(self):
        now = self.clock()

        def ago(t):
            return '-' if t is None else '%.1f s ago' % (now - t)
        g = self.model.guidance()
        out = ['CarPlay HUD relay dump %s (clear %d)' % (time.strftime('%Y-%m-%d %H:%M:%S'), self.user_clears),
               'phone guidance now: %s' % g.describe(),
               'shown key: %r; driver-cleared key: %r; arrived_at: %s' % (self.shown, self.user_cleared, ago(self.arrived_at)),
               'trip now: %s, %s s; street on the HUD: %s (%d sent)' % (g.trip, g.trip_s, self.street_text, self.streets),
               'built-in navigation guides: %s (0x115 %s, 0x506 %s), resume at: %s, yields %d' % (
                   self.yielded, self.navi_115, self.navi_eta,
                   '-' if self.resume_at is None else '%.1f s' % (self.resume_at - now), self.yields),
               'built-in maps: map card in the slot %s; speed limit %s, last 0x1E5 %s, %d with a limit' % (
                   {None: 'unknown', True: 'yes', False: 'no'}[self.map_card], self.limit or 'none', ago(self.limit_at), self.limits),
               'phone: %d messages; last 0x5201 %s, last 0x5202 %s; active seen %s' % (
                   self.updates, ago(self.last_phone_at.get(MSG_UPDATE)), ago(self.last_phone_at.get(MSG_MANEUVER)),
                   self.active_seen),
               'last RouteGuidanceUpdate (merged): %s' % _brief(self.model.update)]
        for i in sorted(self.model.maneuvers.keys()):
            out.append('maneuver %s: %s' % (i, _brief(self.model.maneuvers[i])))
        out.append('we last sent: %s' % ', '.join(['%03X %s' % (k, hexs(v)) for k, v in sorted(self.last.items())]))
        out.append('bus now: %s' % ', '.join(['%03X %s' % (k, hexs(v)) for k, v in sorted(self.on_bus.items())]))
        out.append('other sender last: %s; heading b3 %s' % (
            ', '.join(['%03X %s' % (k, hexs(v)) for k, v in sorted(self.foreign.items())]), self.enc.heading))
        out.append(self.stats())
        out.append('profile: %s' % ' '.join(['%s=%s' % (k, self.p[k]) for k in sorted(self.p.keys())
                                             if not k.startswith('_') and self.p[k] != '']))
        for title, ring in (('phone messages', self.phone), ('relay events', self.events)):
            out.append('--- %s, oldest first (%d)' % (title, len(ring)))
            for t, line in list(ring):
                out.append('%9.1f %s %s' % (t - now, time.strftime('%H:%M:%S', time.localtime(cp_clock.to_wall(t))), line))
        if str is bytes:                     # Python 2: unicode lines (road names) as UTF-8 bytes
            out = [x.encode('utf-8') if not isinstance(x, str) else x for x in out]
        return '\n'.join(out) + '\n'

    def write_dump(self, dump_dir, text):
        """<dump_dir>/hud_dump_<time>.txt; the newest DUMPS_KEPT are kept. Never raises (None on failure)."""
        try:
            if not os.path.isdir(dump_dir):
                os.makedirs(dump_dir)
            path = os.path.join(dump_dir, time.strftime('hud_dump_%Y%m%d_%H%M%S.txt'))
            f = open(path + '.tmp', 'w')
            f.write(text)
            f.close()
            os.rename(path + '.tmp', path)
            old = sorted([n for n in os.listdir(dump_dir) if n.startswith('hud_dump_') and n.endswith('.txt')])
            for n in old[:-self.DUMPS_KEPT]:
                os.remove(os.path.join(dump_dir, n))
            self.log('hud: dump written %s' % path)
            return path
        except Exception as e:
            self.log('hud: dump failed: %r' % (e,))
            return None

    def stats(self):
        return ('hud frames sent %d, errors %d, phone updates %d, other senders %d distinct, re-sent %d, '
                'yielded to navi %d%s, streets %d, map speed limits %d' % (self.sent, self.errors, self.updates, len(self.foreign_seen),
                                                      self.overwritten, self.yields, ' (now)' if self.yielded else '',
                                                      self.streets, self.limits))


# ------------------------------------------------------------------ iAP2 message builders (sim + tests)
def _param(pid, data):
    data = list(bytearray(data))
    n = 4 + len(data)
    return [n >> 8, n & 0xFF, pid >> 8, pid & 0xFF] + data


def _be(v, n):
    return [(v >> (8 * (n - 1 - i))) & 0xFF for i in range(n)]


def build_maneuver(index, mtype, road='', dist=None, component=42, desc=''):
    """[(pid, [bytes])] for RouteGuidanceManeuverInformation, as the phone would send it."""
    pl = [(M_COMPONENT, _be(component, 2)), (M_INDEX, _be(index, 2)), (M_TYPE, [mtype & 0xFF])]
    if desc:
        pl.append((M_DESC, list(bytearray(desc.encode('utf-8'))) + [0]))
    if road:
        pl.append((M_ROAD, list(bytearray(road.encode('utf-8'))) + [0]))
    if dist is not None:
        pl.append((M_DIST, _be(dist, 4)))
    return pl


def build_update(state, current=None, dist_next=None, dist_str=None, units=None, road='', component=42,
                 dist_left=None, time_left=None, source=None, supports=None):
    pl = [(U_COMPONENT, _be(component, 2)), (U_STATE, [state & 0xFF])]
    if source is not None:
        pl.append((U_SOURCE, list(bytearray(source.encode('utf-8'))) + [0]))
    if supports is not None:
        pl.append((U_SUPPORTS, [supports]))
    if time_left is not None:
        pl.append((U_TIME_LEFT, _be(time_left, 8)))
    if dist_left is not None:
        pl.append((U_DIST_LEFT, _be(dist_left, 4)))
    if road:
        pl.append((U_ROAD, list(bytearray(road.encode('utf-8'))) + [0]))
    if dist_next is not None:
        pl.append((U_DIST_NEXT, _be(dist_next, 4)))
    if dist_str is not None:
        pl.append((U_DIST_NEXT_STR, list(bytearray(dist_str.encode('utf-8'))) + [0]))
    if units is not None:
        pl.append((U_DIST_NEXT_UNITS, [units & 0xFF]))
    if current is not None:
        cl = []
        for i in current:
            cl += _be(i, 2)
        pl.append((U_CURRENT, cl))
    return pl


def wire_params(plist):
    """The on-wire parameter bytes of a message body (what x6.parse_params reads back)."""
    out = []
    for pid, data in plist:
        out += _param(pid, data)
    return out


# A short drive for the emulator / dry runs: (seconds after start, msgid, plist)
DEMO_DRIVE = [
    (0.0, MSG_MANEUVER, build_maneuver(0, 11, 'Start')),
    (0.0, MSG_MANEUVER, build_maneuver(1, 2, 'Main St', 400)),
    (0.0, MSG_MANEUVER, build_maneuver(2, 1, 'Oak Ave', 1200)),
    (0.0, MSG_MANEUVER, build_maneuver(3, 49, 'Highway 1', 3000)),
    (0.0, MSG_MANEUVER, build_maneuver(4, 4, '', 800, desc='Make a U-turn onto Pine Rd')),   # no road name (Google Maps)
    (0.0, MSG_MANEUVER, build_maneuver(5, 12, 'Destination', 50)),
    (0.5, MSG_UPDATE, build_update(1, [1], 400, '0.2', 1, 'Elm St', dist_left=8650, time_left=772)),
    (2.0, MSG_UPDATE, build_update(1, [1], 160, '500', 4, 'Elm St', dist_left=8410, time_left=750)),
    (3.5, MSG_UPDATE, build_update(1, [2], 1200, '0.7', 1, 'Main St', dist_left=8250, time_left=731)),
    (5.0, MSG_UPDATE, build_update(1, [3], 3000, '1.9', 1, 'Oak Ave', dist_left=7050, time_left=610)),
    (6.5, MSG_UPDATE, build_update(5, [3], 3000, '1.9', 1, 'Oak Ave', dist_left=7050, time_left=610)),
    (8.0, MSG_UPDATE, build_update(1, [4], 800, '0.5', 1, 'Highway 1', dist_left=850, time_left=95)),
    (9.5, MSG_UPDATE, build_update(1, [5], 50, '150', 4, 'Highway 1', dist_left=50, time_left=12)),
    (11.0, MSG_UPDATE, build_update(2, [5], 0, '0', 4)),
    (12.5, MSG_UPDATE, build_update(0)),
]


def play(relay, script=DEMO_DRIVE, speed=1.0, stop=None, sleep=time.sleep):
    """Feed a scripted drive into relay.on_iap2 (through the real parameter encoding)."""
    t0 = time.time()
    for at, msgid, plist in script:
        while time.time() - t0 < at / speed:
            if stop and stop():
                return
            sleep(0.02)
        relay.on_iap2(msgid, plist)
        relay.tick()


if __name__ == '__main__':
    # Dry run on the unit or in the emulator guest: python cp_hud.py demo [iface] [profile...]
    import sys
    a = sys.argv[1:]
    if a and a[0] == 'demo':
        iface = a[1] if len(a) > 1 else 'can0'
        prof = load_profile(a[2:])

        def say(s):
            sys.stdout.write('%.2f %s\n' % (time.time(), s))
            sys.stdout.flush()
        r = Relay(lambda: CanSocket(iface, rx_ids(prof)), prof, log=say)
        r.run_timer()
        play(r)
        time.sleep(1.0)
        r.on_iap2('end', [])
        r.stop()
        say(r.stats())
        sys.exit(0 if r.sent and not r.errors else 1)
    sys.stderr.write(__doc__)
    sys.exit(2)
