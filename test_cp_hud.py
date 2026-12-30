# -*- coding: utf-8 -*-
"""Host tests of the CarPlay -> HUD relay (apps/carplay/cp_hud.py, docs/43). Python 3 and 2.7:

    python3 apps/carplay/test_cp_hud.py
    CP_TEST_PY=/full/path/python2.7 python3 apps/carplay/test_cp_hud.py     (also runs itself under 2.7)
"""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
G80_PLATFORM = os.environ.get('G80_PLATFORM') or os.path.join(os.path.dirname(HERE), 'g80-platform')
for p in (HERE, os.path.join(HERE, 'lib'), os.path.join(G80_PLATFORM, 'sdk', 'python', 'g80guide')):
    if p not in sys.path:
        sys.path.insert(0, p)
import cp_hud as H  # noqa: E402

FAILS = []
COUNT = [0]


def check(cond, what):
    COUNT[0] += 1
    if not cond:
        FAILS.append(what)
        print('FAIL %s' % what)


class Clock(object):
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def plain(profile=None):
    """<profile> (default: the defaults) with only 0x115: no 0x123, no 0x506, no street."""
    p = dict(profile or H.load_profile([]))
    p.update({'approach_id': 0, 'trip': 0, 'street': 0})
    return p


def relay(profile=None, metric=False, extras=False, street=None):
    """A relay on a ListSink. extras=False: 0x115 only (the tests written before Excursion 23 count its
    frames); extras=True: also 0x123, 0x506 and the street, as shipped."""
    clk = Clock()
    sink = H.ListSink()
    logs = []
    if not extras:
        profile = plain(profile)
    r = H.Relay(sink, profile, metric=metric, log=logs.append, clock=clk, street=street)
    return r, sink, clk, logs


def t_parse():
    # through the real wire encoding and x6's parser, as iap2_session hands it over
    import x6_carplay as X6
    pl = X6.parse_params(H.wire_params(H.build_update(1, [3, 4], 1234, '0.8', 1, u'Grüne Straße')))
    u = H.parse_update(pl)
    check(u.get('state') == 1 and u.get('current') == [3, 4] and u.get('dist_next') == 1234, 'update fields %r' % u)
    check(u.get('road') == u'Grüne Straße', 'utf-8 road name %r' % u.get('road'))
    check(u.get('dist_next_str') == '0.8' and u.get('dist_next_units') == 1, 'display text %r' % u)
    m = H.parse_maneuver(X6.parse_params(H.wire_params(H.build_maneuver(3, 50, 'I-5 N', 4000))))
    check(m == {'component': 42, 'index': 3, 'type': 50, 'road': 'I-5 N', 'dist': 4000}, 'maneuver %r' % m)
    check(H._int16([0xFF, 0xA6]) == -90, 'int16')
    check(H.parse_update([(99, [1, 2, 3])]) == {}, 'unknown params ignored')


def t_kinds():
    check(H.maneuver_name(1) == 'left' and H.maneuver_name(53) == 'change-highway-right', 'names')
    check(len(H.MANEUVER_TYPES) == 54, 'type table 0..53 (%d)' % len(H.MANEUVER_TYPES))
    check(H.maneuver_kind(28) == 'roundabout' and H.maneuver_kind(46) == 'roundabout', 'roundabout exits')
    check(H.maneuver_kind(49) == 'slight-left' and H.maneuver_kind(48) == 'sharp-right', 'slight / sharp')
    check(H.maneuver_kind(200) == 'straight' and H.maneuver_name(200) == 'type-200', 'unknown type shows an arrow')
    for t in range(len(H.MANEUVER_TYPES)):
        check(H.maneuver_kind(t) in H.KINDS, 'kind of %d known' % t)


def t_distance():
    check(H.parse_display('0.2', 1) == (0, 2, 'mi'), 'parse 0.2 mi')
    check(H.parse_display('500', 4) == (500, None, 'ft'), 'parse 500 ft')
    check(H.parse_display('1,2', 0) == (1, 2, 'km'), 'parse 1,2 km (comma decimal)')
    check(H.parse_display(' 12 mi', 1) == (12, None, 'mi'), 'parse with unit text')
    check(H.parse_display('', 1) is None and H.parse_display('3', 9) is None, 'parse rejects')
    check(H.display_meters('0.2', 1) == 322 and H.display_meters(None, 1) is None, 'phone text -> meters')
    cd = H.car_distance
    # imperial: AppNavi 0x80d7b40 / engine ClusterSetRemainDistNA steps (docs/43 4.1d, 4.1g)
    check(cd(0, False) == (0, None, 'ft') and cd(2, False) == (10, None, 'ft'), 'imperial 0 / 1-3 m')
    check(cd(12, False) == (30, None, 'ft'), '4-15 m: feet down to 10 %r' % (cd(12, False),))
    check(cd(160, False) == (500, None, 'ft'), '16-289 m: feet down to 50 %r' % (cd(160, False),))
    check(cd(289, False) == (900, None, 'ft') and cd(290, False) == (0, 2, 'mi'), 'feet top out at 900, then 0.2 mi')
    check(cd(400, False) == (0, 2, 'mi') and cd(1000, False) == (0, 6, 'mi'), 'tenths of a mile')
    check(cd(160949, False) == (99, 9, 'mi') and cd(200000, False) == (124, None, 'mi'), 'whole miles beyond')
    check(cd(5, True) == (5, None, 'm') and cd(9, True) == (10, None, 'm'), 'metric up to 9 m')
    check(cd(437, True) == (400, None, 'm') and cd(299, True) == (290, None, 'm'), 'metric 100 m / 10 m steps')
    check(cd(2449, True) == (2, 4, 'km') and cd(120000, True) == (120, None, 'km'), 'metric km')
    check(cd(None, True) == (None, None, None), 'no distance')
    # every distance the car showed with a turn (Excursion 18) is a value of the formatter
    car_ft = [900, 850, 800, 750, 700, 650, 600, 550, 500, 450, 400, 350, 300, 250, 200, 150, 100, 50, 40, 30, 20, 10]
    made = set([cd(m, False) for m in range(0, 2000)])
    check(all((f, None, 'ft') in made for f in car_ft) and (0, 3, 'mi') in made, 'car feet steps reproducible')
    # the bar (engine progress / 10): A at the approach start, 0 at the junction; car pairs
    check(H.approach_bar(488, 488) == 0xA and H.approach_bar(0, 488) == 0, 'bar A .. 0')
    check(H.approach_bar(160, 488) == 4 and H.approach_bar(275, 488) == 6 and H.approach_bar(46, 488) == 1,
          'car: 500 ft bar 4, 900 ft bar 6, 150 ft bar 1')


def t_model():
    m = H.RouteModel()
    check(not m.guidance().active, 'empty model is off')
    m.feed(H.MSG_UPDATE, H.build_update(1, [1], 400, '0.2', 1))
    g = m.guidance()
    check(not g.active and 'not yet received' in g.state, 'update before its maneuver: off, says why (%s)' % g.state)
    m.feed(H.MSG_MANEUVER, H.build_maneuver(1, 2, 'Main St'))
    g = m.guidance()
    check(g.active and g.kind == 'right' and (g.value, g.tenths, g.unit) == (0, 2, 'mi') and g.road == 'Main St',
          'right turn 0.2 mi: %s' % g.describe())
    m.feed(H.MSG_UPDATE, H.build_update(1, [1], 250))         # the car's own rounding of the meters
    g = m.guidance()
    check((g.value, g.tenths, g.unit) == (800, None, 'ft'), 'car rounding of 250 m (%s)' % g.describe())
    m.feed(H.MSG_UPDATE, H.build_update(5))                   # rerouting: the last arrow stays
    check(m.guidance().active, 'rerouting keeps the arrow')
    m.feed(H.MSG_UPDATE, H.build_update(2))
    check(m.guidance().kind == 'arrived', 'arrived')
    m.feed(H.MSG_UPDATE, H.build_update(0))
    check(not m.guidance().active and m.maneuvers == {}, 'no route: off, list forgotten')
    m.feed(H.MSG_UPDATE, H.build_update(1, [7]))
    m.feed('end', [])
    check(not m.guidance().active and m.update == {}, 'end resets')


def enc(prof, kind, meters, metric=False, **kw):
    v, t, u = H.car_distance(meters, metric)
    return H.hexs(H.HudEncoder(prof).encode(H.Guidance(True, kind, None, meters, v, t, u, **kw))[0x115])


def t_encoder():
    prof = H.load_profile([os.path.join(HERE, 'hud_profile.txt')])
    e = H.HudEncoder(prof)
    f = e.encode(H.Guidance(True, 'right', 2, 400, 0, 2, 'mi'))
    check(sorted(f.keys()) == [0x115, 0x123, 0x506] and len(f[0x115]) == 8 and len(f[0x123]) == 8 and f[0x506] is None,
          '0x115 and 0x123, DLC 8 as AppNavi (0x809f610); 0x506 None without a trip')
    # frames the car itself sent (Excursion 18), byte for byte
    check(enc(prof, 'right', 160) == '0D00000C01F43040', 'right 500 ft = car %s' % enc(prof, 'right', 160))
    check(enc(prof, 'left', 400) == '0D00002400002092', 'left 0.2 mi = car %s' % enc(prof, 'left', 400))
    check(enc(prof, 'left', 275) == '0D00002403843060', 'left 900 ft = car %s' % enc(prof, 'left', 275))
    check(enc(prof, 'arrive', 50) == '70000000009630A0', 'destination right 150 ft = car %s' % enc(prof, 'arrive', 50))
    check(enc(prof, 'arrived', 0) == '03000000000030A0', 'arrived = car with b3 0 %s' % enc(prof, 'arrived', 0))
    # far: 43/46 with bar A (car 43000012000020A6: b3 is the car's heading there, the relay sends 0)
    check(enc(prof, 'right', 900) == '43000000000020A6', 'far right 0.6 mi %s' % enc(prof, 'right', 900))
    check(enc(prof, 'left', 3000) == '46000000000120A9', 'far left 1.9 mi %s' % enc(prof, 'left', 3000))
    check(enc(prof, 'arrive-left', 900).startswith('72') and enc(prof, 'arrive-left', 900).endswith('A6'),
          'destination left: 72 at any distance, bar A')
    # car mode: the five frames the HUD drew right in Excursion 20 (docs/43 4.1i), byte for byte
    for kind, kw, want in (('right', {}, '0D00000C01F43040'), ('slight-right', {}, '0D00000601F43040'),
                           ('u-turn', {}, '1F00002401F43040'), ('roundabout', {'exit_angle': 90}, '2000000C01F43040'),
                           ('exit-right', {}, '1100000C01F43040')):
        check(enc(prof, kind, 160, **kw) == want, 'Excursion 20 %s 500 ft = %s (%s)' % (kind, want, enc(prof, kind, 160, **kw)))
    # car mode: the kinds the HUD has not shown use 0D + the engine's angle; far forms stay 43/46
    check(enc(prof, 'sharp-left', 100)[:8] == '0D00001E' and enc(prof, 'keep-left', 100)[:8] == '0D00002A',
          'sharp / keep: 0D with the engine angle')
    check(enc(prof, 'u-turn', 900)[:2] == '46', 'U-turn far away: far left 46 (the far 48 is unseen)')
    check(enc(prof, 'u-turn', 100, side=1)[:8] == '0D00000C', 'left-hand traffic U-turn = right (1F/0C unseen)')
    check(enc(prof, 'exit-left', 100)[:8] == '0D00002A' and enc(prof, 'exit-right', 900)[:8] == '1100000C',
          'left exit as slight left (12 unseen); far exit keeps the exit ramp 11 (no far turn)')
    # owner's drive 2026-12-16 (I-57): keep right 643 m and off-ramp right 15932 m showed a hard right (far 43)
    for kind, dist, want in (('keep-right', 643, '0D000006'), ('exit-right', 15932, '1100000C'),
                             ('keep-left', 3000, '0D00002A'), ('slight-right', 3000, '0D000006'),
                             ('slight-left', 3000, '0D00002A'), ('exit-left', 3000, '0D00002A')):
        got = enc(prof, kind, dist)
        check(got[:8] == want and got[14] == 'A', '%s at %d m: its own arrow %s, no bar (got %s)' % (kind, dist, want, got))
    check(enc(prof, 'right', 900)[:2] == '43' and enc(prof, 'sharp-right', 900)[:2] == '43',
          'real turns keep the far turn 43 far away')
    check(enc(prof, 'straight', 3000)[:8] == '0D000000', 'straight stays 0D far away')
    check(enc(prof, 'roundabout', 3000, exit_angle=-90)[:8] == '46000000' and
          enc(prof, 'roundabout', 100, exit_angle=180)[:8] == '20000018' and
          enc(prof, 'roundabout', 3000, exit_angle=0)[:8] == '20000000', 'car mode roundabout: 20 + angle, far 43/46 by side')
    check(enc(prof, 'roundabout', 100)[:8] == '20000000', 'roundabout without angle: 20, straight across')
    # far and arrived frames carry the car's heading in b3 when AppNavi's is known (as the car's 43000012...)
    he = H.HudEncoder(prof)
    he.heading = 0x12
    g = H.Guidance(True, 'right', None, 900, 0, 6, 'mi')
    check(H.hexs(he.encode(g)[0x115]) == '43000012000020A6', 'far right with heading 0x12 = car 43000012000020A6')
    check(H.hexs(he.encode(H.Guidance(True, 'arrived', None, 0, 0, None, 'ft'))[0x115]) == '0300001200003' + '0A0',
          'arrived carries the heading')
    check(H.hexs(he.encode(H.Guidance(True, 'arrive-left', None, 122, 400, 0, 'ft'))[0x115]) == '72000012019030A0',
          'destination left 400 ft with heading = the car\'s 72000012019030A0 shape')
    check(H.hexs(he.encode(H.Guidance(True, 'right', None, 160, 500, 0, 'ft'))[0x115]) == '0D00000C01F43040',
          'near frame keeps the turn angle')
    fixed = dict(prof)
    fixed['far_b3'] = 0
    he2 = H.HudEncoder(fixed)
    he2.heading = 0x12
    check(H.hexs(he2.encode(g)[0x115])[:8] == '43000000', 'far_b3=0: fixed b3, heading ignored')
    # engine kinds (docs/43 4.1f)
    eng = dict(prof)
    eng['engine_kinds'] = 1
    check(enc(eng, 'u-turn', 100)[:8] == '1F000024' and enc(eng, 'u-turn', 900)[:2] == '48', 'engine U-turn 1F/24, far 48')
    check(enc(eng, 'u-turn', 100, side=1)[:8] == '1F00000C' and enc(eng, 'u-turn', 900, side=1)[:2] == '49',
          'engine U-turn, left-hand traffic 1F/0C, far 49')
    check(enc(eng, 'exit-right', 100)[:8] == '1100000C' and enc(eng, 'exit-left', 900)[:2] == 'A5', 'engine exits 11/12, A4/A5')
    check(enc(eng, 'keep-right', 900)[:2] == 'A1' and enc(eng, 'slight-left', 900)[:2] == '47', 'engine keep / far slight')
    check(enc(eng, 'roundabout', 100, exit_angle=90)[:8] == '2000000C' and
          enc(eng, 'roundabout', 900, exit_angle=90)[:2] == '63', 'engine roundabout 20 + angle, far 60 + 3 o\'clock')
    check(enc(eng, 'roundabout', 900, exit_angle=135)[:2] == '64', 'roundabout 135 deg: far 64 as the engine')
    # metric: unit bytes from ClusterSetRemainDistNA, AppNavi's minimum of 10 with no unit nibble
    check(enc(prof, 'right', 437, metric=True)[8:12] == '0190' and enc(prof, 'right', 437, metric=True)[12:14] == '00',
          'metric 400 m, unit 00 %s' % enc(prof, 'right', 437, metric=True))
    check(enc(prof, 'right', 5, metric=True)[8:12] == '000A', 'metric 5 m sent as 10 (AppNavi no-unit rule)')
    check(enc(prof, 'right', 2449, metric=True)[8:] == '000210A4', 'metric 2.4 km, unit 10 %s' % enc(prof, 'right', 2449, metric=True))
    # no distance from the phone: the no-unit form
    check(H.hexs(e.encode(H.Guidance(True, 'left', 1))[0x115]) == '0D000024000A00F0', 'no distance: 000A00F0')
    check(H.hexs(H.HudEncoder(H.load_profile([])).idle()[0x115]) == '08000000000A00F0', 'idle without profile = car idle')
    prof2 = dict(prof)
    prof2['idle_frame'] = '08 00 00 2A'
    check(bytearray(H.HudEncoder(prof2).idle()[0x115]) == bytearray([8, 0, 0, 0x2A, 0, 0, 0, 0]), 'idle_frame hex padded')
    prof2['kind.right'] = '0D 12 -'
    check(enc(prof2, 'right', 3000)[:8] == '0D000012', 'kind override, far "-" = near form')
    check(H.decode(0x115, b'\x0d\x00\x00\x0c\x01\xf4\x30\x40').startswith('HU_CLU_PE_02 (TBT) kind=0d'), 'decoder names 0x115')
    check(H.decode(0x7FF, b'') is None, 'decoder ignores others')


def t_facts():
    """Who guides and whether it gives a car its guidance (0x5201 parameters 0x13, 0x14): for guidance_last.txt."""
    r, sink, clk, logs = relay()
    wire = H.wire_params(H.build_update(1, source='Waze', supports=0, road='Secret Road'))
    import x6_carplay as X6
    for _ in range(3):
        r.on_iap2(H.MSG_UPDATE, X6.parse_params(wire))
    check(len(r.facts) == 1 and '"Waze", supports route guidance: 0, route: route-set, maneuvers: none yet' in r.facts[0]
          and sink.frames == [], 'an app that gives none: said once: %r' % list(r.facts))
    clk.t += 5
    r.on_iap2(H.MSG_UPDATE, H.build_update(1, [1], 400, '0.2', 1, source='Waze', supports=1))
    r.on_iap2(H.MSG_MANEUVER, H.build_maneuver(1, 1, 'Oak'))
    r.on_iap2(H.MSG_MANEUVER, H.build_maneuver(2, 1, 'Elm'))
    check(len(r.facts) == 3 and 'supports route guidance: 1' in r.facts[1] and 'maneuvers: yes' in r.facts[2], 'one that does: %r' % list(r.facts))
    check(len(sink.frames) == 1, 'the arrow does not ask who guides')
    r.on_iap2(H.MSG_UPDATE, H.build_update(1, source=u'Karten', supports=1))
    r.on_iap2(H.MSG_UPDATE, H.build_update(1, source=u'Karten', supports=1))
    check(len(r.facts) == 4 and '"Karten"' in r.facts[3] and 'none yet' in r.facts[3], 'another app: counted anew')
    r.on_iap2(H.MSG_UPDATE, H.build_update(1, source=u'Caf\xe9', supports=1))
    r.on_iap2(H.MSG_UPDATE, H.build_update(1, source=u'Caf\xe9', supports=1))
    check(len(r.facts) == 5 and '"Caf?"' in r.facts[4], 'a name that is not ASCII, once: %r' % list(r.facts))
    check(not [x for x in r.facts if 'Oak' in x or 'Elm' in x or 'Secret' in x], 'no names of places')
    r.stop()


def t_map_limit():
    """AppNavi's speed limit (0x1E5) is noted and never written; without the map card the record says why there is none."""
    prof = H.load_profile([os.path.join(HERE, 'hud_profile.txt')])
    check(0x1E5 in H.rx_ids(prof), 'the relay listens to 0x1E5')
    car = H.bytes_from_hex('FFF01F0F030F991E')                 # Excursions 18 and 20
    check([H.limit_mph(H.bytes_from_hex(x)) for x in ('FFF01F0F030F991E', 'FFF01F0F030F9919', 'FFFC1F0FF30FFFFF', '00')]
          == [30, 25, None, None], 'the car\'s frames: 30, 25, no limit, short')
    r, sink, clk, logs = relay(prof)
    r.map_card = True
    r.on_iap2(H.MSG_MANEUVER, H.build_maneuver(1, 2))
    r.on_iap2(H.MSG_UPDATE, H.build_update(1, [1], 300, '0.2', 1))
    n = len(sink.frames)
    for x in (car, car, H.bytes_from_hex('FFF01F0F030F9919')):
        sink.inbox.append((0x1E5, x))
        clk.t += 1
        r.tick()
    check((r.limit, r.limits) == (25, 3) and not r.yielded and len(sink.frames) == n, 'noted: no yield, nothing sent')
    check([x for x in r.facts if 'speed limit' in x][0].endswith('maps: yes') and 'map card in the slot: yes' in r.facts[0]
          and len([x for x in r.facts if 'speed limit' in x]) == 1, 'said once: %r' % list(r.facts))
    check('speed limit 25, last 0x1E5 0.0 s ago, 3 with a limit' in r.dump_text(), 'in the dump')
    sink.inbox.append((0x1E5, H.bytes_from_hex('FFFC1F0FF30FFFFF')))
    r.tick()
    check(r.limit is None and r.limits == 3, 'no limit: gone')
    r.on_iap2('end', [])
    r.stop()
    check(0x1E5 not in [f[1] for f in sink.frames] and 0x1E5 not in r.foreign and 0x1E5 not in r.on_bus,
          'never written, not at the end either')
    r, sink, clk, logs = relay(prof)
    r.map_card = False
    r.on_iap2(H.MSG_MANEUVER, H.build_maneuver(1, 2))
    check('map card in the slot: no, so no speed limit' in r.facts[0] and len(r.facts) == 2, 'no map card: %r' % list(r.facts))
    r.stop()
    prof['limit_id'] = 0
    check(0x1E5 not in H.rx_ids(prof), 'limit_id=0: not listened to')


def t_profile():
    import tempfile
    d = tempfile.mkdtemp()
    a, b = os.path.join(d, 'a.txt'), os.path.join(d, 'b.txt')
    open(a, 'w').write('kind.left = 0D 24 46  # comment\nnear_m=600\nbogus=1\nunit.mi=zz\nkind.right=0D 0C\n')
    open(b, 'w').write('kind.left=0D 2A 47\nidle_frame=0800\ncode.left=0x10\n')
    p = H.load_profile([a, b, os.path.join(d, 'missing.txt'), ''])
    check(p['kind.left'] == '0D 2A 47' and p['near_m'] == 600 and p['idle_frame'] == '0800', 'later file wins')
    check(sorted(p['_unknown']) == ['bogus', 'code.left', 'kind.right', 'unit.mi'] and p['unit.mi'] == 0x20,
          'bad keys / values (and the old code.* keys) reported, defaults kept %r' % p['_unknown'])
    shipped = H.load_profile([os.path.join(HERE, 'hud_profile.txt')])
    check(shipped['_unknown'] == [], 'shipped profile has only known keys (%r)' % shipped['_unknown'])
    check(shipped['engine_kinds'] == 0, 'shipped profile: car-confirmed shapes only')
    check(shipped['far_b3'] == -1 and shipped['resume_s'] == 5 and shipped['yield_to_navi'] == 1,
          'shipped: heading from AppNavi, resume 5 s, yield on')
    for k in H.KINDS:
        if k not in ('none', 'arrived'):
            for tab in (H.FRAMES_CAR, H.FRAMES_ENGINE):
                check(k in tab, 'frame table has %s' % k)


def t_relay():
    r, sink, clk, logs = relay()
    r.on_iap2('end', [])
    check(sink.frames == [], 'nothing shown, session end: AppNavi frames left alone')
    r.on_iap2(H.MSG_UPDATE, H.build_update(1, [1], 400, '0.2', 1))
    check(sink.frames == [], 'no maneuver yet: nothing sent')
    r.on_iap2(H.MSG_MANEUVER, H.build_maneuver(1, 1, 'Oak'))
    check(len(sink.frames) == 1 and H.hexs(sink.frames[0][2]) == '0D00002400002092', 'first arrow sent at once')
    r.on_iap2(H.MSG_UPDATE, H.build_update(1, [1], 399, '0.2', 1))
    check(len(sink.frames) == 1, 'same picture: no frame (send on change, as AppNavi)')
    clk.t += 0.05
    r.on_iap2(H.MSG_UPDATE, H.build_update(1, [1], 300, '0.1', 1))
    check(len(sink.frames) == 1 and r.pending, 'change within min gap: held back')
    clk.t += 0.1
    r.on_iap2(H.MSG_UPDATE, H.build_update(1, [1], 200, '500', 4))
    clk.t += 0.2
    r.tick()
    check(len(sink.frames) == 2 and H.hexs(sink.frames[1][2]) == '0D000024028A3050', 'only the newest held frame goes out')
    r.tick()
    check(len(sink.frames) == 2, 'no repeats with repeat_s=0')
    r.on_iap2('end', [])
    check(len(sink.frames) == 3 and bytearray(sink.frames[2][2])[0] == 8, 'session end clears the HUD at once')
    check(any('hud: left' in l for l in logs) and any('maneuver 1 type 1 (left)' in l for l in logs), 'logged')
    # a new session after the end starts clean
    clk.t += 1
    r.on_iap2(H.MSG_MANEUVER, H.build_maneuver(1, 2))
    r.on_iap2(H.MSG_UPDATE, H.build_update(1, [1], 100, '300', 4))
    check(len(sink.frames) == 4, 'second session shows again')
    r.stop()
    check(len(sink.frames) == 5 and bytearray(sink.frames[4][2])[0] == 8, 'stop() without end clears')
    # repeat
    prof = H.load_profile([])
    prof['repeat_s'] = 2
    r, sink, clk, logs = relay(prof)
    r.on_iap2(H.MSG_MANEUVER, H.build_maneuver(0, 3))
    r.on_iap2(H.MSG_UPDATE, H.build_update(1, [0], 1000, '0.6', 1))
    clk.t += 2.5
    r.tick()
    check(len(sink.frames) == 2 and sink.frames[0][2] == sink.frames[1][2], 'repeat_s re-sends the frame')


def t_relay_other_sender():
    """AppNavi writes 0x115 too (on change only): our arrow is re-sent when it is overwritten, and
    clearing restores AppNavi's own last frame."""
    r, sink, clk, logs = relay()
    navi_idle = bytes(bytearray([8, 0, 0, 3, 0, 0x0A, 0, 0xF0]))
    sink.inbox.append((0x115, navi_idle))
    sink.inbox.append((0x123, b'\x00' * 8))                 # not ours: ignored
    r.tick()
    check(r.foreign.get(0x115) == navi_idle and 0x123 not in r.foreign, 'AppNavi frame seen, other ids ignored')
    check(sink.frames == [] and any('other sender 115' in l for l in logs), 'seen frames only logged while idle')
    r.on_iap2(H.MSG_MANEUVER, H.build_maneuver(1, 2))
    r.on_iap2(H.MSG_UPDATE, H.build_update(1, [1], 300, '0.2', 1))
    ours = sink.frames[-1][2]
    compass = bytes(bytearray([8, 0, 0, 4, 0, 0x0A, 0, 0xF0]))   # the car turned: AppNavi's compass frame
    sink.inbox.append((0x115, compass))
    clk.t += 1
    r.tick()
    check(len(sink.frames) == 2 and sink.frames[-1][2] == ours and r.overwritten == 1,
          'overwritten arrow re-sent at once (%d frames)' % len(sink.frames))
    sink.inbox.append((0x115, compass))
    clk.t += 0.05
    r.tick()
    check(r.pending and r.pending.get(0x115) == ours, 'second overwrite within the gap: re-send held')
    clk.t += 0.3
    r.tick()
    check(len(sink.frames) == 3 and sink.frames[-1][2] == ours, 'then re-sent')
    clk.t += 1
    r.on_iap2('end', [])
    check(sink.frames[-1][2] == compass, 'end restores AppNavi\'s last frame, not the idle guess')
    check(r.enc.heading == 4, 'heading taken from AppNavi\'s idle frame (b3 4)')
    check('re-sent 2' in r.stats() and 'other senders 2 distinct' in r.stats(), 'stats %s' % r.stats())
    # nothing of AppNavi seen: the profile's measured idle frame
    prof = H.load_profile([os.path.join(HERE, 'hud_profile.txt')])
    r, sink, clk, logs = relay(prof)
    r.on_iap2(H.MSG_MANEUVER, H.build_maneuver(1, 2))
    r.on_iap2(H.MSG_UPDATE, H.build_update(1, [1], 300, '0.2', 1))
    clk.t += 1
    r.stop()
    check(H.hexs(sink.frames[-1][2]) == '08000000000A00F0', 'clear without AppNavi seen = measured idle %s' % H.hexs(sink.frames[-1][2]))


def _guide(r, clk, dist=300):
    r.on_iap2(H.MSG_MANEUVER, H.build_maneuver(1, 2))
    r.on_iap2(H.MSG_UPDATE, H.build_update(1, [1], dist))


def t_relay_yield():
    """The built-in navigation wins (docs/43 4.1h): AppNavi's own frames say when it guides."""
    r, sink, clk, logs = relay()
    _guide(r, clk)
    ours = sink.frames[-1][2]
    check(H.hexs(ours) == '0D00000C00002072', 'CarPlay arrow shown %s' % H.hexs(ours))
    # AppNavi's idle compass frames do not make the relay yield (it re-sends, as before)
    sink.inbox.append((0x115, bytes(bytearray.fromhex('08000006000A00F0'))))
    clk.t += 1
    r.tick()
    check(not r.yielded and sink.frames[-1][2] == ours, 'idle 08 from AppNavi: no yield, arrow re-sent')
    n = len(sink.frames)
    # the car's route start (Excursion 18): 09 search, 08 for a moment, 02, then the guidance
    for hx in ('09000000000A00F0', '08000000000A00F0', '02000018000020F0'):
        sink.inbox.append((0x115, bytes(bytearray.fromhex(hx))))
        clk.t += 1
        r.tick()
        if hx.startswith('09'):
            check(r.yielded and len(sink.frames) == n, 'AppNavi 09 (route search): yield at once, nothing sent')
    check(r.yielded and len(sink.frames) == n, 'brief 08 within resume_s: still yielded')
    check(any('yield to the built-in navigation (0x115 kind 09)' in l for l in logs), 'yield logged')
    # the phone keeps talking: nothing goes out, not even on overwrite
    for d in (250, 200, 150):
        clk.t += 1
        r.on_iap2(H.MSG_UPDATE, H.build_update(1, [1], d))
        sink.inbox.append((0x115, bytes(bytearray.fromhex('0D00002400963020'))))
        r.tick()
    check(len(sink.frames) == n and r.overwritten == 1, 'yielded: phone updates and AppNavi frames send nothing')
    # AppNavi stopped at a light: no frames for 20 s; still yielded (last frame stands)
    clk.t += 20
    r.tick()
    check(r.yielded, 'silence does not end the yield')
    # arrival as the car did it: 03, 03, 08 -> resume after resume_s
    for hx in ('0300000C000030A0', '0300000C000A00F0', '0800000C000A00F0'):
        sink.inbox.append((0x115, bytes(bytearray.fromhex(hx))))
        clk.t += 1
        r.tick()
    check(r.yielded and len(sink.frames) == n, 'AppNavi idle: not yet resumed')
    clk.t += r.p['resume_s'] - 0.01
    r.tick()
    check(r.yielded, 'still yielded just before resume_s')
    clk.t += 0.02
    r.tick()
    check(not r.yielded and len(sink.frames) == n + 1 and H.hexs(sink.frames[-1][2]) == '0D00000C01C23040',
          'resumed after resume_s with the current CarPlay arrow (%s)' % H.hexs(sink.frames[-1][2]))
    check('yielded to navi 1' in r.stats(), 'stats %s' % r.stats())
    # 0x506 with a route (b0 not FF) also yields, and puts AppNavi's last 0x115 back over our arrow
    navi_frame = bytes(bytearray.fromhex('0D00002400963020'))
    r2, sink2, clk2, logs2 = relay()
    sink2.inbox.append((0x115, bytes(bytearray.fromhex('08000000000A00F0'))))
    r2.tick()
    _guide(r2, clk2)
    r2.foreign[0x115] = navi_frame           # AppNavi's frame from before our arrow
    sink2.inbox.append((0x506, bytes(bytearray.fromhex('2800043000000A00'))))
    clk2.t += 1
    r2.tick()
    check(r2.yielded and sink2.frames[-1][2] == navi_frame, '0x506 route set: yield, AppNavi frame restored')
    sink2.inbox.append((0x506, bytes(bytearray.fromhex('FFFFFF24FFFF0F00'))))
    clk2.t += 4
    r2.tick()
    check(r2.yielded, '0x506 idle but the last 0x115 says guiding: still yielded')
    sink2.inbox.append((0x115, bytes(bytearray.fromhex('08000000000A00F0'))))
    r2.tick()
    clk2.t += r2.p['resume_s']
    r2.tick()
    check(not r2.yielded, 'both idle: resumed')
    # SD removed (01): AppNavi is gone, the relay keeps the HUD
    r3, sink3, clk3, logs3 = relay()
    _guide(r3, clk3)
    sink3.inbox.append((0x115, bytes(bytearray.fromhex('01FFFFFFFFFFFFFF'))))
    clk3.t += 1
    r3.tick()
    check(not r3.yielded and sink3.frames[-1][2] == sink3.frames[0][2], 'AppNavi 01 (SD removed): no yield')
    # yielded at the end of the session / receiver stop: AppNavi's frame is left alone
    r4, sink4, clk4, logs4 = relay()
    _guide(r4, clk4)
    sink4.inbox.append((0x115, bytes(bytearray.fromhex('0D00002400963020'))))
    clk4.t += 1
    r4.tick()
    n4 = len(sink4.frames)
    r4.on_iap2('end', [])
    r4.stop()
    check(len(sink4.frames) == n4, 'end + stop while yielded: nothing sent')
    # AppNavi guiding before CarPlay: the relay never sends
    r5, sink5, clk5, logs5 = relay()
    sink5.inbox.append((0x115, bytes(bytearray.fromhex('46000018000020A5'))))
    r5.tick()
    _guide(r5, clk5)
    check(sink5.frames == [], 'AppNavi already guiding: CarPlay arrow not sent')
    # switch off
    prof = H.load_profile([])
    prof['yield_to_navi'] = 0
    r6, sink6, clk6, logs6 = relay(prof)
    _guide(r6, clk6)
    sink6.inbox.append((0x115, bytes(bytearray.fromhex('0D00002400963020'))))
    clk6.t += 1
    r6.tick()
    check(not r6.yielded and r6.overwritten == 1, 'yield_to_navi=0: old behaviour')
    check(H.rx_ids(H.load_profile([])) == [0x115, 0x506, 0x123, 0x56E, 0x1E5],
          'listens to 0x115, 0x506, 0x123, the speed 0x56E and the limit 0x1E5')


def t_relay_arrival():
    """Arrival as AppNavi shows it (car, Excursion 18): 03 with 0 ft 1 s, 03 without distance 2 s, then
    idle, though the phone stays in its arrived state (Google Maps kept the HUD on the finished trip)."""
    r, sink, clk, logs = relay()
    navi_idle = bytes(bytearray.fromhex('08000007000A00F0'))
    sink.inbox.append((0x115, navi_idle))
    r.tick()
    r.on_iap2(H.MSG_MANEUVER, H.build_maneuver(1, 12))           # arrive
    r.on_iap2(H.MSG_UPDATE, H.build_update(1, [1], 60))
    check(H.hexs(sink.frames[-1][2]).startswith('70'), 'destination ahead %s' % H.hexs(sink.frames[-1][2]))
    clk.t += 1
    r.on_iap2(H.MSG_UPDATE, H.build_update(2, [1], 0))           # arrived
    check(H.hexs(sink.frames[-1][2]) == '03000007000030A0', 'arrived with 0 ft %s' % H.hexs(sink.frames[-1][2]))
    n = len(sink.frames)
    for _i in range(9):                                          # 0.9 s of ticks
        clk.t += 0.1
        r.tick()
    check(len(sink.frames) == n, 'arrived 0 ft held for 1 s')
    clk.t += 0.15
    r.tick()
    check(H.hexs(sink.frames[-1][2]) == '03000007000A00F0', 'then arrived without distance %s' % H.hexs(sink.frames[-1][2]))
    clk.t += 1.0
    r.on_iap2(H.MSG_UPDATE, H.build_update(2, [1], 0))           # the phone repeats "arrived"
    r.tick()
    check(H.hexs(sink.frames[-1][2]) == '03000007000A00F0', 'still arrived at 2.2 s')
    clk.t += 1.0
    r.tick()
    check(sink.frames[-1][2] == navi_idle, 'cleared after 3 s to AppNavi\'s own frame %s' % H.hexs(sink.frames[-1][2]))
    n = len(sink.frames)
    for _i in range(50):
        clk.t += 1
        r.on_iap2(H.MSG_UPDATE, H.build_update(2, [1], 0))
        r.tick()
    check(len(sink.frames) == n, 'the phone stays "arrived" for a minute: HUD stays clear')
    sink.inbox.append((0x115, bytes(bytearray.fromhex('08000009000A00F0'))))   # AppNavi's compass moves
    clk.t += 1
    r.tick()
    check(len(sink.frames) == n, 'after the arrival AppNavi\'s frames are not fought')
    # a new route afterwards shows again
    r.on_iap2(H.MSG_MANEUVER, H.build_maneuver(1, 2))
    r.on_iap2(H.MSG_UPDATE, H.build_update(1, [1], 300))
    check(H.hexs(sink.frames[-1][2]).startswith('0D00000C'), 'next route shown %s' % H.hexs(sink.frames[-1][2]))
    # the phone never says "arrived" but sits on the destination at 0 m: the same steps
    r, sink, clk, logs = relay()
    r.on_iap2(H.MSG_MANEUVER, H.build_maneuver(1, 25))           # arrive-right
    r.on_iap2(H.MSG_UPDATE, H.build_update(1, [1], 0))
    check(H.hexs(sink.frames[-1][2]).startswith('03') and H.hexs(sink.frames[-1][2]).endswith('30A0'),
          'destination at 0 m = arrived %s' % H.hexs(sink.frames[-1][2]))
    for _i in range(40):
        clk.t += 0.1
        r.tick()
    check(H.hexs(sink.frames[-1][2]) == '08000000000A00F0', 'and cleared after 3 s %s' % H.hexs(sink.frames[-1][2]))
    check(any('arrival shown' in l for l in logs), 'logged')
    # arrived_s from the profile
    prof = H.load_profile([os.path.join(HERE, 'hud_profile.txt')])
    check(prof['arrived_s'] == 3 and not prof['_unknown'], 'profile arrived_s')


def t_relay_user_clear():
    """The driver's "Clear navi arrow" (CarPlay's MENU menu): the HUD is cleared at once and stays clear
    until the phone's picture changes, also after the built-in navigation; the history is dumped."""
    import shutil
    import tempfile
    d = tempfile.mkdtemp()
    try:
        r, sink, clk, logs = relay()
        navi_idle = bytes(bytearray.fromhex('08000007000A00F0'))
        sink.inbox.append((0x115, navi_idle))
        r.tick()
        r.on_iap2(H.MSG_MANEUVER, H.build_maneuver(1, 2, 'Oak'))
        r.on_iap2(H.MSG_MANEUVER, H.build_maneuver(2, 1, u'Caf\u00e9 Stra\u00dfe'))   # non-ASCII names dump as UTF-8
        r.on_iap2(H.MSG_UPDATE, H.build_update(1, [1], 6100))       # right in 3.8 mi
        stuck = sink.frames[-1][2]
        check(H.hexs(stuck) == '43000007000320A8', 'far right 3.8 mi %s' % H.hexs(stuck))
        clk.t += 600                                                 # the phone falls silent
        r.tick()
        n = len(sink.frames)
        res = r.user_clear(d)
        check(len(sink.frames) == n + 1 and sink.frames[-1][2] == navi_idle, 'cleared at once to AppNavi\'s frame')
        check(res.startswith('cleared, dump hud_dump_'), 'summary %s' % res)
        files = [x for x in os.listdir(d) if x.startswith('hud_dump_')]
        check(len(files) == 1, 'one dump file')
        text = open(os.path.join(d, files[0]), 'rb').read().decode('utf-8')
        for want in ('phone guidance now: right 3.8 mi', 'last 0x5201 600.0 s ago', 'maneuver 1: {',
                     'road="Oak"', 'we last sent: 115 43000007000320A8', '--- phone messages', '5201 {',
                     '--- relay events', 'sent 115 43000007000320A8', 'bus 115 08000007000A00F0 (other sender)',
                     'profile: ', u'road="Caf\u00e9 Stra\u00dfe"'):
            check(want in text, 'dump has %r' % want)
        check(any('cleared by the driver' in l for l in logs), 'logged')
        r.on_iap2(H.MSG_UPDATE, H.build_update(1, [1], 6099))       # same picture (3.8 mi): stays clear
        clk.t += 1
        r.tick()
        check(len(sink.frames) == n + 1, 'the same stuck picture is not shown again')
        # the built-in navigation guides, then ends: the relay resumes without the stale arrow
        sink.inbox.append((0x115, bytes(bytearray.fromhex('0D00000C01F43040'))))
        r.tick()
        check(r.yielded, 'yielded to AppNavi')
        sink.inbox.append((0x115, navi_idle))
        r.tick()
        clk.t += 6
        r.tick()
        check(not r.yielded and len(sink.frames) == n + 1, 'resumed, the cleared arrow not re-sent (%d)' % (len(sink.frames) - n))
        # the phone's picture changes: shown again
        clk.t += 1
        r.on_iap2(H.MSG_UPDATE, H.build_update(1, [1], 5900))       # 3.7 mi
        check(H.hexs(sink.frames[-1][2]) == '43000007000320A7', 'new distance shows again %s' % H.hexs(sink.frames[-1][2]))
        # cleared while the built-in navigation guides: the bus is left alone
        sink.inbox.append((0x115, bytes(bytearray.fromhex('0D00000C01F43040'))))
        r.tick()
        n = len(sink.frames)
        r.user_clear(None)
        check(len(sink.frames) == n and r.yielded, 'AppNavi guiding: no frame sent')
        # dumps: the newest 10 kept; a dump that cannot be written still clears
        for i in range(12):
            open(os.path.join(d, 'hud_dump_20000101_0000%02d.txt' % i), 'w').write('x')
        r2, sink2, clk2, logs2 = relay()
        r2.on_iap2(H.MSG_MANEUVER, H.build_maneuver(1, 2))
        r2.on_iap2(H.MSG_UPDATE, H.build_update(1, [1], 300))
        r2.user_clear(d)
        check(len([x for x in os.listdir(d) if x.startswith('hud_dump_')]) == 10, 'ten dumps kept')
        bad = os.path.join(d, 'afile')
        open(bad, 'w').write('x')
        res = r2.user_clear(bad)
        check(res == 'cleared, no dump' and any('dump failed' in l for l in logs2), 'unwritable dump: %s' % res)
        # nothing shown yet (no route): clearing sends AppNavi's idle frame once, harmless
        r3, sink3, clk3, logs3 = relay()
        check(r3.user_clear() == 'cleared' and H.hexs(sink3.frames[-1][2]) == '08000000000A00F0', 'clear with no route')
    finally:
        shutil.rmtree(d)


def t_relay_sink_failures():
    opened = []

    def factory():
        opened.append(1)
        raise OSError(19, 'no CAN interface can0')
    clk = Clock()
    logs = []
    r = H.Relay(factory, plain(), log=logs.append, clock=clk)
    r.on_iap2(H.MSG_MANEUVER, H.build_maneuver(0, 2))
    r.on_iap2(H.MSG_UPDATE, H.build_update(1, [0], 50, '150', 4))
    r.on_iap2(H.MSG_UPDATE, H.build_update(1, [0], 40, '100', 4))
    check(len(opened) == 1 and any('CAN not available' in l for l in logs), 'missing can0: one try, logged')
    clk.t += 11
    sink = H.ListSink()
    r.sink_factory = lambda: sink
    r.on_iap2(H.MSG_UPDATE, H.build_update(1, [0], 30, '90', 4))
    check(len(sink.frames) == 1, 'retried after 10 s')

    class Bad(object):
        def send(self, i, d):
            raise IOError(105, 'No buffer space')

        def close(self):
            pass
    r2 = H.Relay(Bad(), plain(), log=logs.append, clock=clk)
    r2.on_iap2(H.MSG_MANEUVER, H.build_maneuver(0, 2))
    r2.on_iap2(H.MSG_UPDATE, H.build_update(1, [0], 50, '150', 4))
    check(r2.errors == 1 and r2.sent == 0, 'send errors counted, never raised')


def t_demo():
    r, sink, clk, logs = relay()
    for at, msgid, plist in H.DEMO_DRIVE:
        clk.t = 1000 + at
        r.on_iap2(msgid, plist)
        r.tick()
    kinds = [l for l in logs if l.startswith('hud: ') and 'maneuver' not in l]
    check(len(sink.frames) >= 7 and bytearray(sink.frames[-1][2])[0] == 8, 'demo drive ends cleared (%d frames)' % len(sink.frames))
    check(any('slight-left' in l for l in kinds) and any('u-turn' in l for l in kinds), 'demo covers kinds')


def t_x6_hook():
    import x6_carplay as X6
    body = X6.start_route_guidance_body()
    check(body == [0, 6, 0, 0, 0, 42, 0, 4, 0, 1, 0, 4, 0, 2], 'StartRouteGuidanceUpdates body = carplayd/playport %r' % body)
    ident = dict(X6.parse_params(X6.identification('full')))
    sub = dict(X6.parse_params(ident[30]))
    check(sub[0] == [0, 42], 'identification component id = the one subscribed')


def t_hud_sim_x15():
    """x15_live.hud_relay / hud_sim with a fake CAN: the emulator path minus the kernel."""
    os.environ['X15_HUD'] = '1'
    os.environ['X15_HUD_PROFILE'] = os.path.join(HERE, 'hud_profile.txt')
    try:
        import x15_live as XL
    except Exception as e:
        print('SKIP x15_live import: %r' % (e,))
        return
    sink = H.ListSink()
    real = H.CanSocket
    H.CanSocket = lambda iface, rx=(): sink
    try:
        import cp_hud
        cp_hud.CanSocket = H.CanSocket
        r = XL.hud_relay()
        check(r is not None, 'hud_relay on with X15_HUD=1')
        fast = [(0.0, m, pl) for _a, m, pl in H.DEMO_DRIVE]
        old = H.DEMO_DRIVE
        H.play.__defaults__ = (fast,) + H.play.__defaults__[1:]
        n = [0]

        def stop():
            n[0] += 1
            return len(sink.frames) >= 7
        XL.hud_sim(r, stop)
        r.stop()
        check(len(sink.frames) >= 7, 'hud_sim drove the relay (%d frames)' % len(sink.frames))
        H.play.__defaults__ = (old,) + H.play.__defaults__[1:]
    finally:
        H.CanSocket = real
        os.environ.pop('X15_HUD', None)
    os.environ['X15_HUD'] = '0'
    check(XL.hud_relay() is None, 'hud_relay off by default')
    # MENU > Clear navi arrow: the key line "H clear" -> hud_clear() -> the relay, dump into X15_HUD_DUMP
    import shutil
    import tempfile
    d = tempfile.mkdtemp()
    old_relay = XL.HUD_RELAY
    try:
        XL.HUD_RELAY = None
        check(XL.hud_clear() == 'no hud relay', 'H clear without a relay: harmless')
        r, sink2, clk, logs = relay()
        r.on_iap2(H.MSG_MANEUVER, H.build_maneuver(1, 2))
        r.on_iap2(H.MSG_UPDATE, H.build_update(1, [1], 300))
        XL.HUD_RELAY = r
        os.environ['X15_HUD_DUMP'] = d
        res = XL.hud_clear()
        check(res.startswith('cleared, dump hud_dump_') and len(os.listdir(d)) == 1, 'H clear: cleared and dumped (%s)' % res)

        class Boom(object):
            def user_clear(self, dump_dir=None):
                raise RuntimeError('x')
        XL.HUD_RELAY = Boom()
        check(XL.hud_clear().startswith('failed'), 'H clear never raises into the key loop')
        src = open(XL.__file__.replace('.pyc', '.py')).read()
        check("parts[0] == 'H' and parts[1] == 'clear'" in src and 'HUD_RELAY = _relay' in src,
              'x15_live key loop handles H clear for the running relay')
    finally:
        XL.HUD_RELAY = old_relay
        os.environ.pop('X15_HUD_DUMP', None)
        shutil.rmtree(d)


class FakeStreet(object):
    """TpHelper stand-in: records the payloads."""

    def __init__(self):
        self.payloads = []
        self.closed = 0

    def put(self, payload):
        self.payloads.append(bytes(payload))
        return True

    def close(self):
        self.closed += 1

    def texts(self):
        return [bytes(bytearray(p)[4:]).decode('utf-16-le').rstrip(u'\x00') for p in self.payloads]


def ids(sink, can_id):
    return [H.hexs(d) for _t, i, d in sink.frames if i == can_id]


def t_extras_encoder():
    """0x123 (approach bar) and 0x506 (trip), Excursion 23 (docs/51 section 8)."""
    b7 = H.approach_b7
    check(56 <= b7(275, 488) <= 59 and 30 <= b7(160, 488) <= 33 and 2 <= b7(15, 488) <= 5,
          'car pairs: 900 ft 56-59, 500 ft 30-33, 50 ft 2-5 (%d %d %d)' % (b7(275, 488), b7(160, 488), b7(15, 488)))
    check(b7(0, 488) == 1 and b7(488, 488) == 100 and b7(5000, 488) == 100, 'at the junction 1 (0 -> 1), 64 at near_m')
    prof = H.load_profile([os.path.join(HERE, 'hud_profile.txt')])
    e = H.HudEncoder(prof)

    def f(kind, meters, **kw):
        v, t, u = H.car_distance(meters, False)
        return dict([(k, H.hexs(x) if x is not None else None)
                     for k, x in e.encode(H.Guidance(True, kind, None, meters, v, t, u, **kw)).items()])
    check(f('right', 160)[0x123] == '000000C0FFFF0F21', 'right 500 ft: 0x123 b7 33 %s' % f('right', 160)[0x123])
    check(f('right', 900)[0x123] == '000000C0FFFF0FFF' and f('keep-right', 900)[0x123].endswith('FF') and
          f('right', 489)[0x123].endswith('FF') and f('right', 488)[0x123].endswith('64'),
          'beyond the approach: FF, no bar (car: both far stretches), 64 where it starts')
    check(f('arrive', 50)[0x123] == '000000C0FFFF0FFF' and f('arrive-left', 900)[0x123].endswith('FF'),
          'destination approach: FF (car 70/72)')
    check(H.hexs(e.encode(H.Guidance(True, 'arrived', None, 0, 0, None, 'ft'))[0x123]) == '000000C0FFFF0F64', 'arrived: 64')
    check(H.hexs(e.encode(H.Guidance(True, 'left', 1))[0x123]) == '000000C0FFFF0FFF', 'no distance: no bar')
    check(H.hexs(e.idle()[0x123]) == '000000C0FFFF0F64' and H.hexs(e.idle()[0x506]) == 'FFFFFF00FFFF0F00',
          'idle 0x123 / 0x506 = AppNavi\'s measured idle frames')
    # trip: the Excursion 23 frame, which the cluster drew as 12.3 mi and 1:37
    trip = H.car_distance(19795, False)
    g = H.Guidance(True, 'right', None, 160, 500, None, 'ft', trip=trip, trip_s=97 * 60 - 30)
    check(trip == (12, 3, 'mi') and H.hexs(e.encode(g)[0x506]) == '23012500000C0A00',
          'trip 12.3 mi, 1:37 = 23012500000C0A00 (Excursion 23) %s' % H.hexs(e.encode(g)[0x506]))
    e.heading = 0x12
    check(H.hexs(e.encode(g)[0x506])[6:8] == '00', '0x506 b3 0 (ahead), not the heading')
    near = H.Guidance(True, 'right', None, 160, 500, None, 'ft', trip=H.car_distance(150, False), trip_s=40)
    check(H.hexs(e.encode(near)[0x506]) == '3000010001C2' + '0A00', '150 m = 450 ft, 1 min left: as the car\'s 3000010001..0A00 %s'
          % H.hexs(e.encode(near)[0x506]))
    long_ = H.Guidance(True, 'right', None, 9000, 5, 6, 'mi', trip=H.car_distance(900000, False), trip_s=200 * 3600)
    check(H.hexs(e.encode(long_)[0x506]) == '20633B00022F0A00', 'beyond 99 h: 99:59; 559 whole miles %s' % H.hexs(e.encode(long_)[0x506]))
    check(e.encode(H.Guidance(True, 'right', None, 160, 500, None, 'ft', trip=trip))[0x506] is None,
          'no time from the phone: no trip (AppNavi\'s 0x506 stays)')
    check(e.encode(H.Guidance(True, 'arrived', None, 0, 0, None, 'ft', trip=trip, trip_s=10))[0x506] is None,
          'arrived: no trip (AppNavi: FF at the 03)')
    off = dict(prof)
    off.update({'approach_id': 0, 'trip': 0})
    check(sorted(H.HudEncoder(off).encode(g).keys()) == [0x115], 'approach_id=0, trip=0: 0x115 only')
    # the model: DistanceRemaining / TimeRemainingToDestination
    m = H.RouteModel()
    m.feed(H.MSG_MANEUVER, H.build_maneuver(1, 2, 'Main St'))
    m.feed(H.MSG_UPDATE, H.build_update(1, [1], 300, dist_left=19795, time_left=5790))
    g = m.guidance()
    check(g.trip == (12, 3, 'mi') and g.trip_s == 5790 and g.road == 'Main St', 'model trip %r %r' % (g.trip, g.trip_s))
    # car frames: every 0x123 b7 AppNavi sent next to a 0D turn frame is within the display rounding
    import glob
    import re
    lab = os.environ.get('G80_LAB')
    logs = glob.glob(os.path.join(lab, 'excursion18', '*', 'can.log')) if lab else []
    n = bad = 0
    far_b7 = {}                          # b7 on the bus during AppNavi's far turns 43/46, held 2 s or longer
    for path in logs:
        far_at = cur7 = None
        for line in open(path):
            mm = re.search(r'\(([0-9.]+)\).*\s(115|123)#([0-9A-F]{16})', line)
            if not mm:
                continue
            t, b = float(mm.group(1)), bytearray(H.bytes_from_hex(mm.group(3)))
            if mm.group(2) == '123':
                cur7 = b[7]
            elif b[0] in (0x43, 0x46):
                far_at = far_at or t
                if t - far_at >= 2:
                    far_b7[cur7] = far_b7.get(cur7, 0) + 1
            else:
                far_at = None
    if logs:
        check(list(far_b7.keys()) == [0xFF], 'car: 0x123 b7 is FF (no bar) during every far turn %r' % far_b7)
    for path in logs:
        last = None
        for line in open(path):
            mm = re.search(r'\s(115|123)#([0-9A-F]{16})', line)
            if not mm:
                continue
            b = bytearray(H.bytes_from_hex(mm.group(2)))
            if mm.group(1) == '115':
                last = b
                continue
            if last is None or last[0] != 0x0D or b[7] in (0x64, 0xFF):
                continue
            n += 1
            feet = (last[4] << 8 | last[5]) if last[6] == 0x30 else None
            meters = feet * 0.3048 if feet is not None else ((last[4] << 8 | last[5]) + (last[7] & 0xF) / 10.0) * 1609.344
            hi = meters + (15 if feet is not None else 161)      # the display truncates: the truth is up to a step above
            if not (b7(meters, 488) - 5 <= b[7] <= b7(hi, 488) + 5):     # 0x123 changes each second, 0x115 per step
                bad += 1
    if n:
        check(bad <= n // 10, 'car 0x123 b7 next to 0D frames fits 100 - progress (%d of %d outside)' % (bad, n))
    else:
        print('skip car 0x123 b7 check: no G80_LAB excursion18 can.log')


def t_relay_extras():
    """The relay with 0x123 / 0x506 / street on, as shipped."""
    st = FakeStreet()
    r, sink, clk, logs = relay(extras=True, street=st)
    navi = {0x115: '08000007000A00F0', 0x123: '000000C0FFFF0F64', 0x506: 'FFFFFF07FFFF0F00'}
    for k in (0x115, 0x123, 0x506):
        sink.inbox.append((k, H.bytes_from_hex(navi[k])))
    r.tick()
    check(sink.frames == [] and set(r.foreign) == set([0x115, 0x123, 0x506]), 'AppNavi\'s three frames seen, nothing sent')
    r.on_iap2(H.MSG_MANEUVER, H.build_maneuver(1, 2, 'Main St'))
    r.on_iap2(H.MSG_UPDATE, H.build_update(1, [1], 160, dist_left=19795, time_left=5790))
    check(ids(sink, 0x115) == ['0D00000C01F43040'] and ids(sink, 0x123) == ['000000C0FFFF0F21'] and
          ids(sink, 0x506) == ['23012500000C0A00'], 'arrow, bar and trip sent together %r' % sink.frames)
    check(st.texts() == [u'Main St'] and H.hexs(st.payloads[0]).startswith('049B0FF04D00'), 'street sent %r' % st.texts())
    # AppNavi's idle 0x506 (its own on-change frame) overwrites the trip: re-sent
    sink.inbox.append((0x506, H.bytes_from_hex('FFFFFF08FFFF0F00')))
    clk.t += 1
    r.tick()
    check(ids(sink, 0x506)[-1] == '23012500000C0A00' and len(ids(sink, 0x506)) == 2 and not r.yielded,
          'idle 0x506 over our trip: no yield, trip re-sent')
    # the phone stops sending a time: the trip goes back to AppNavi's frame
    clk.t += 1
    r.model.update.pop('time_left', None)
    r.on_iap2(H.MSG_UPDATE, H.build_update(1, [1], 150))
    check(ids(sink, 0x506)[-1] == 'FFFFFF08FFFF0F00', 'no trip: AppNavi\'s last 0x506 restored %s' % ids(sink, 0x506)[-1])
    n506 = len(ids(sink, 0x506))
    sink.inbox.append((0x506, H.bytes_from_hex('FFFFFF09FFFF0F00')))
    clk.t += 1
    r.tick()
    check(len(ids(sink, 0x506)) == n506, 'an id left to AppNavi is not fought (its new idle frame stands)')
    # the same street again: not re-sent; a new one: sent
    clk.t += 1
    r.on_iap2(H.MSG_UPDATE, H.build_update(1, [1], 140, dist_left=19000, time_left=5000))
    check(len(st.payloads) == 1, 'same street: not re-sent')
    r.on_iap2(H.MSG_MANEUVER, H.build_maneuver(2, 1, u'Café Straße'))
    clk.t += 1
    r.on_iap2(H.MSG_UPDATE, H.build_update(1, [2], 900, dist_left=18000, time_left=4800))
    check(st.texts()[-1] == u'Café Straße' and ids(sink, 0x123)[-1] == '000000C0FFFF0FFF',
          'next maneuver: its street (UTF-16), far: no bar')
    # a maneuver without a road name: its name instead of a blank
    r.on_iap2(H.MSG_MANEUVER, H.build_maneuver(3, 2))
    clk.t += 1
    r.on_iap2(H.MSG_UPDATE, H.build_update(1, [3], 300, dist_left=17000, time_left=4700))
    check(st.texts()[-1] == u'Turn right', 'no road name: the maneuver name %r' % st.texts()[-1])
    r.on_iap2(H.MSG_MANEUVER, H.build_maneuver(4, 2, 'Oak'))
    clk.t += 1
    r.on_iap2(H.MSG_UPDATE, H.build_update(1, [4], 300, dist_left=16000, time_left=4600))
    # AppNavi starts guiding: yield; our 0x123 / 0x506 / street go back to AppNavi's
    n = len(sink.frames)
    sink.inbox.append((0x115, H.bytes_from_hex('09000000000A00F0')))
    clk.t += 1
    r.tick()
    back = dict([(i, H.hexs(d)) for _t, i, d in sink.frames[n:]])
    check(r.yielded and back == {0x123: '000000C0FFFF0F64', 0x506: 'FFFFFF09FFFF0F00'},
          'yield: AppNavi\'s last 0x123 and 0x506 put back over ours %r' % back)
    check(H.hexs(st.payloads[-1]) == '049B03F00000' and r.street_text is None, 'yield: our street cleared')
    n, ns = len(sink.frames), len(st.payloads)
    r.on_iap2(H.MSG_UPDATE, H.build_update(1, [4], 250, dist_left=15000, time_left=4500))
    check(len(sink.frames) == n and len(st.payloads) == ns, 'yielded: nothing sent, no street')
    # AppNavi idle again: resume with all three and the street
    sink.inbox.append((0x115, H.bytes_from_hex('08000007000A00F0')))
    r.tick()
    clk.t += r.p['resume_s'] + 0.1
    r.tick()
    check(not r.yielded and ids(sink, 0x115)[-1].startswith('0D00000C') and ids(sink, 0x506)[-1] == '23010F0000090A00'
          and st.texts()[-1] == u'Oak', 'resumed: arrow, trip (9.3 mi, 1:15) and street %s %r' % (ids(sink, 0x506)[-1], st.texts()))
    # session end: everything back to AppNavi's, street cleared
    clk.t += 1
    r.on_iap2('end', [])
    check(ids(sink, 0x115)[-1] == '08000007000A00F0' and ids(sink, 0x123)[-1] == '000000C0FFFF0F64' and
          ids(sink, 0x506)[-1] == 'FFFFFF09FFFF0F00' and H.hexs(st.payloads[-1]) == '049B03F00000',
          'end: AppNavi\'s frames and the street clear')
    r.stop()
    check(st.closed == 1, 'stop closes the street helper')
    # nothing of AppNavi seen: the measured idle frames, and never a 0x506 we did not write
    st2 = FakeStreet()
    r2, sink2, clk2, logs2 = relay(extras=True, street=st2)
    r2.on_iap2(H.MSG_MANEUVER, H.build_maneuver(1, 2))
    r2.on_iap2(H.MSG_UPDATE, H.build_update(1, [1], 300))
    check(ids(sink2, 0x506) == [] and len(ids(sink2, 0x123)) == 1 and st2.texts() == [u'Turn right'],
          'no trip, no road: 0x506 untouched, the maneuver name as the street %r' % st2.texts())
    clk2.t += 1
    r2.stop()
    check(ids(sink2, 0x115)[-1] == '08000000000A00F0' and ids(sink2, 0x123)[-1] == '000000C0FFFF0F64' and ids(sink2, 0x506) == [],
          'stop: measured idle 0x115 / 0x123, 0x506 still untouched')
    # arrival: 64 / FF on 0x123, trip gone at the 03, street cleared
    st3 = FakeStreet()
    r3, sink3, clk3, logs3 = relay(extras=True, street=st3)
    r3.on_iap2(H.MSG_MANEUVER, H.build_maneuver(1, 12, 'Home'))
    r3.on_iap2(H.MSG_UPDATE, H.build_update(1, [1], 60, dist_left=60, time_left=20))
    check(ids(sink3, 0x123)[-1].endswith('FF') and ids(sink3, 0x506)[-1] == '30000100' + '00960A00',
          'destination ahead: bar FF, trip 150 ft %s' % ids(sink3, 0x506)[-1])
    clk3.t += 1
    r3.on_iap2(H.MSG_UPDATE, H.build_update(2, [1], 0))
    check(ids(sink3, 0x115)[-1].startswith('03') and ids(sink3, 0x123)[-1].endswith('64') and
          ids(sink3, 0x506)[-1] == 'FFFFFF00FFFF0F00' and H.hexs(st3.payloads[-1]) == '049B03F00000',
          'arrived: 03, bar 64, trip idle, street cleared')
    for _i in range(40):
        clk3.t += 0.1
        r3.tick()
    check(ids(sink3, 0x115)[-1] == '08000000000A00F0', 'arrival cleared after 3 s')
    # the driver's clear: all three ids and the street, also when nothing was shown
    st4 = FakeStreet()
    r4, sink4, clk4, logs4 = relay(extras=True, street=st4)
    r4.on_iap2(H.MSG_MANEUVER, H.build_maneuver(1, 2, 'Oak'))
    r4.on_iap2(H.MSG_UPDATE, H.build_update(1, [1], 6100, dist_left=19795, time_left=5790))
    n = len(sink4.frames)
    r4.user_clear(None)
    back = dict([(i, H.hexs(d)) for _t, i, d in sink4.frames[n:]])
    check(back == {0x115: '08000000000A00F0', 0x123: '000000C0FFFF0F64', 0x506: 'FFFFFF00FFFF0F00'} and
          H.hexs(st4.payloads[-1]) == '049B03F00000', 'driver clear: idle frames and the street clear %r' % back)
    check('trip now: ' in r4.dump_text() and 'streets 2' in r4.stats(), 'dump and stats tell the trip and streets')
    # street=0 in the profile: no street calls even with a helper
    prof = H.load_profile([])
    prof['street'] = 0
    st5 = FakeStreet()
    r5, sink5, clk5, logs5 = relay(prof, extras=True, street=st5)
    r5.on_iap2(H.MSG_MANEUVER, H.build_maneuver(1, 2, 'Oak'))
    r5.on_iap2(H.MSG_UPDATE, H.build_update(1, [1], 300))
    check(st5.payloads == [] and r5.street is None, 'street=0: no street')


def t_relay_speed_bar():
    """The approach bar between the phone's distance figures (owner's drives 2026-12-16, docs/43 4.1m): the
    phone sends 0.4 / 0.3 / 0.2 / 0.1 mi (643 / 482 / 321 / 160 m, as on I-57), so the bar over the last
    488 m fell in thirds. With the car's speed (0x56E) it counts down in small steps."""
    def drive(speed_kmh, send_speed=True, start=700.0, figure_mi=True):
        r, sink, clk, logs = relay(extras=True)
        r.on_iap2(H.MSG_MANEUVER, H.build_maneuver(3, 2, 'Oak'))     # a turn: the 488 m approach
        v = speed_kmh / 3.6
        shown, b7s, last_fig = None, [], None
        if send_speed:
            sink.inbox.append((0x56E, bytes(bytearray([speed_kmh, 0, 0, 0, 0, 0, 0, 0]))))
        t0 = clk.t
        while True:
            d = start - v * (clk.t - t0)
            if d <= 0:
                break
            if figure_mi and d >= 152:
                fig = int(round(d / 160.9))
                meters, text, units = int(fig * 160.9 - 0.5), '0.%d' % fig, 1
            else:
                fig = int(round(d * 3.28084 / 50.0)) * 50
                meters, text, units = int(fig / 3.28084), '%d' % fig, 4
            if fig != last_fig:
                r.on_iap2(H.MSG_UPDATE, H.build_update(1, [3], meters, text, units))
                last_fig = fig
            r.tick()
            f = r.last.get(0x123)
            if f is not None and d < 470:
                b7s.append((round(d), bytearray(f)[7]))
            clk.t += 0.1
        return r, b7s

    r, b7s = drive(100)
    vals = [b for _d, b in b7s]
    jumps = [vals[i] - vals[i + 1] for i in range(len(vals) - 1)]
    check(vals and all(j >= 0 for j in jumps), 'bar never goes back up (%s)' % vals[:12])
    check(max(jumps) <= 6, 'with the speed: steps of at most 6 of 100 (largest %d)' % max(jumps))
    check(vals[-1] <= 3, 'bar near empty at the junction (%d)' % vals[-1])
    near = [b for d, b in b7s if 380 <= d <= 400]
    check(near and all(70 <= b <= 90 for b in near), 'bar follows the true distance at 390 m (%s)' % near)
    r, b7s = drive(100, send_speed=False)
    vals = [b for _d, b in b7s]
    jumps = [vals[i] - vals[i + 1] for i in range(len(vals) - 1)]
    check(max(jumps) >= 20, 'no speed frame: the phone figures alone (jumps of %d, as before)' % max(jumps))
    # a speed far too high never takes the bar outside the band the phone's figure allows
    r, b7s = drive(30)
    r.on_iap2(H.MSG_UPDATE, H.build_update(1, [3], 482, '0.3', 1))
    r.dr = None
    r.on_iap2(H.MSG_UPDATE, H.build_update(1, [3], 482, '0.3', 1))
    r.sink.inbox.append((0x56E, bytes(bytearray([250, 0, 0, 0, 0, 0, 0, 0]))))
    r.tick()
    r.clock.t += 30
    r.tick()
    g = r._view()
    check(abs(g.bar_m - (482 - 80.45)) < 1, 'clamped to the figure - half a step (%.1f)' % g.bar_m)
    # a new route (the figure goes up) starts the count-down again
    r.on_iap2(H.MSG_UPDATE, H.build_update(1, [3], 1609, '1.0', 1))
    check(r._view().bar_m == 1609, 'reroute: the new figure (%s)' % r._view().bar_m)
    # speed_id 0: off, the phone's figure as before
    prof = H.load_profile([])
    prof['speed_id'] = 0
    check(0x56E not in H.rx_ids(prof), 'speed_id 0: 0x56E not received')


def t_relay_bar_appears():
    """The bar is not there until the maneuver is close, as AppNavi's (owner 2026-12-28, docs/43 4.1n): 0x123 b7
    FF before the approach, then 64 -> 1. The approach is 1760 m on a highway, 488 m elsewhere."""
    def drive(mtype, kmh, start, slow=None, prof=None):
        """[(true distance, b7)] over a drive to the maneuver; slow (m, km/h): that speed from there on."""
        r, sink, clk, logs = relay(prof, extras=True)
        r.on_iap2(H.MSG_MANEUVER, H.build_maneuver(1, mtype, 'Oak'))
        out, d, last_fig, v = [], float(start), None, None
        while d > 0:
            want = slow[1] if slow and d <= slow[0] else kmh
            if want != v:
                v = want
                sink.inbox.append((0x56E, bytes(bytearray([v, 0, 0, 0, 0, 0, 0, 0]))))
                r.tick()
            if d >= 152:
                fig = int(round(d / 160.9))
                meters, text, units = int(fig * 160.9 - 0.5), '%d.%d' % (fig // 10, fig % 10), 1
            else:
                fig = -int(round(d * 3.28084 / 50.0)) * 50
                meters, text, units = int(-fig / 3.28084), '%d' % -fig, 4
            if fig != last_fig:
                r.on_iap2(H.MSG_UPDATE, H.build_update(1, [1], meters, text, units))
                last_fig = fig
            r.tick()
            f = r.last.get(0x123)
            if f is not None:
                out.append((d, bytearray(f)[7]))
            clk.t += 0.1
            d -= v / 3.6 * 0.1
        return out, r

    def starts(b7s):
        return [d for d, b in b7s if b != 0xFF][0]

    def runs_down(b7s):
        seen = [b for _d, b in b7s]
        first = [i for i, b in enumerate(seen) if b != 0xFF][0]
        run = seen[first:]
        return (set(seen[:first]) <= set([0xFF]) and run[0] >= 0x60 and run[-1] <= 3 and
                all([0 <= run[i] - run[i + 1] <= 6 for i in range(len(run) - 1)]))
    # the owner's case: a turn, the next one 3 miles on
    b7s, r = drive(2, 60, 4828)
    check(runs_down(b7s) and 400 <= starts(b7s) <= 500, 'a turn 3 mi away: no bar, then 100 -> 1 from about 0.3 mi (from %d m)' % starts(b7s))
    r.on_iap2(H.MSG_MANEUVER, H.build_maneuver(2, 1, 'Elm'))
    r.clock.t += 1
    r.on_iap2(H.MSG_UPDATE, H.build_update(1, [2], 4828, '3.0', 1))
    check(ids(r.sink, 0x123)[-1].endswith('FF') and ids(r.sink, 0x115)[-1][:2] == '46', 'after the turn: the bar goes, it does not fill up')
    b7s, r = drive(2, 100, 4828)
    check(runs_down(b7s) and 400 <= starts(b7s) <= 500, 'a fast road\'s turn: still 0.3 mi (from %d m)' % starts(b7s))
    # highway: exits always, keeps at highway speed
    b7s, r = drive(23, 110, 4828)
    check(runs_down(b7s) and 1650 <= starts(b7s) <= 1770, 'an exit: from about 1.1 mi (from %d m)' % starts(b7s))
    b7s, r = drive(23, 110, 4828, slow=(1000, 20))
    check(runs_down(b7s), 'a queue before the exit: the bar goes on, no jump')
    b7s, r = drive(14, 110, 4828, slow=(1000, 40))
    check(runs_down(b7s) and starts(b7s) > 1600, 'a keep at highway speed: from 1.1 mi, also when slowing down (from %d m)' % starts(b7s))
    b7s, r = drive(14, 60, 4828)
    check(runs_down(b7s) and 400 <= starts(b7s) <= 500, 'a keep in the city: from 0.3 mi (from %d m)' % starts(b7s))
    b7s, r = drive(14, 60, 1200, slow=(480, 110))
    check(runs_down(b7s), 'speeding up once the bar runs: no jump back')
    # a new route to the same exit starts over; 0 = one length everywhere
    b7s, r = drive(23, 110, 2500)
    r.clock.t += 1
    r.on_iap2(H.MSG_UPDATE, H.build_update(1, [1], 3218, '2.0', 1))
    check(ids(r.sink, 0x123)[-1].endswith('FF') and r.approach is None, 'reroute to the same exit from 2 mi: no bar again')
    prof = H.load_profile([])
    prof['near_highway_m'] = 0
    b7s, r = drive(23, 110, 4828, prof=prof)
    check(runs_down(b7s) and 400 <= starts(b7s) <= 500, 'near_highway_m=0: an exit from 0.3 mi')


def t_road_fallback():
    """No AfterManeuverRoadName (Google Maps): the street after " onto " in ManeuverDescription."""
    f = H.road_from_description
    check(f(u'Merge onto 485 North') == u'485 North', 'hmg_nemesis example')
    check(f(u'Turn right onto Main St') == u'Main St' and f(u'Continue onto I-5 N toward Seattle') == u'I-5 N',
          'onto, cut at toward')
    check(f(u'Take the ramp onto US-101 S.') == u'US-101 S' and f(u'Keep left onto the ramp onto CA-1') == u'CA-1',
          'trailing dot dropped; the last onto wins')
    check(f(u'Turn right') == u'' and f(None) == u'' and f(u'') == u'' and f(u'Head north on Elm St') == u'',
          'no onto: no street')
    m = H.RouteModel()
    m.feed(H.MSG_MANEUVER, H.build_maneuver(1, 2, '', desc=u'Turn right onto Caf\u00e9 Stra\u00dfe'))
    m.feed(H.MSG_UPDATE, H.build_update(1, [1], 300))
    check(m.guidance().road == u'Caf\u00e9 Stra\u00dfe', 'model: description fallback %r' % m.guidance().road)
    m.feed(H.MSG_MANEUVER, H.build_maneuver(1, 2, 'Oak Ave', desc=u'Turn right onto Main St'))
    check(m.guidance().road == u'Oak Ave', 'the road name wins over the description')
    st = FakeStreet()
    r, sink, clk, logs = relay(extras=True, street=st)
    r.on_iap2(H.MSG_MANEUVER, H.build_maneuver(1, 2, '', desc=u'Merge onto 485 North'))
    r.on_iap2(H.MSG_UPDATE, H.build_update(1, [1], 300))
    check(st.texts() == [u'485 North'], 'relay sends the fallback street %r' % st.texts())


def t_maneuver_phrase():
    """No street at all: the HUD line says the maneuver (owner 2026-12-20, as Google Maps does)."""
    import cp_tp as T
    f = H.maneuver_phrase
    check(f(1) == u'Turn left' and f(2) == u'Turn right' and f(4) == u'Make a U-turn', 'basic turns')
    check(f(H.MANEUVER_TYPES.index('roundabout-exit-2')) == u'Take the 2nd exit' and
          f(H.MANEUVER_TYPES.index('roundabout-exit-11')) == u'Take the 11th exit', 'roundabout exits')
    check(f(None) == u'Continue' and f(999) == u'Continue', 'unknown type: Continue')
    long_ = [(t, f(t)) for t in range(len(H.MANEUVER_TYPES)) if len(f(t)) > T.TEXT_MAX]
    check(long_ == [], 'every phrase fits the HUD line %r' % long_)
    st = FakeStreet()
    r, sink, clk, logs = relay(extras=True, street=st)
    r.on_iap2(H.MSG_MANEUVER, H.build_maneuver(1, H.MANEUVER_TYPES.index('slight-left'), '   ', desc=u'Bear left'))
    r.on_iap2(H.MSG_UPDATE, H.build_update(1, [1], 300))
    check(st.texts() == [u'Slight left'], 'blank road, no onto: the maneuver name %r' % st.texts())
    r.on_iap2(H.MSG_MANEUVER, H.build_maneuver(2, 2, '', desc=u'Turn right onto Elm St'))
    clk.t += 1
    r.on_iap2(H.MSG_UPDATE, H.build_update(1, [2], 300))
    check(st.texts()[-1] == u'Elm St', 'a street in the description still wins %r' % st.texts())


def t_cp_tp():
    """cp_tp.py: the payloads, the gate, the serve loop and the relay-side launcher."""
    import io
    import cp_tp as T
    check(T.tp_street(u'Test Street') == H.bytes_from_hex('049B17F054006500730074002000530074007200650065007400'),
          'Test Street = the payload Excursion 22/23 sent (car)')
    check(T.TP_CLEAR == H.bytes_from_hex('049B03F00000'), 'clear = AppNavi\'s own 049B03F00000')
    check(len(T.tp_street(u'x' * 80)) == 4 + 2 * T.TEXT_MAX and T.tp_valid(T.tp_street(u'x' * 80)), 'long names cut at 32 units')
    for bad in ('049B03F10000', '049A03F00000', '049B04F00000', '049B04F0000000', '049B01F0', ''):
        check(not T.tp_valid(H.bytes_from_hex(bad)), 'refused %s' % bad)
    check(not T.safe_address("unix:abstract=/tmp/x';reboot'") and T.safe_address('unix:abstract=/tmp/dbus-AbC1,guid=9f0e'),
          'bus address check for su -c')
    clk = Clock()
    g = T.Gate(clock=clk)
    check(g.offer('zz') == 'refused not hex' and g.offer('049B03F10000').startswith('refused'), 'gate refuses')
    check(g.offer(H.hexs(T.tp_street(u'A'))) is None and g.take() == T.tp_street(u'A'), 'first goes at once')
    g.offer(H.hexs(T.tp_street(u'B')))
    g.offer(H.hexs(T.tp_street(u'C')))
    check(g.take() is None and 0.49 < g.wait() <= 0.5, 'within the gap: waits')
    clk.t += 0.5
    check(g.take() == T.tp_street(u'C') and g.wait() is None, 'then only the newest')
    # serve: a pipe of lines, a fake D-Bus call; the last clear still goes out at stdin's end
    import os as _os
    rfd, wfd = _os.pipe()
    _os.write(wfd, ('%s\nnonsense\n%s\n' % (H.hexs(T.tp_street(u'Main')), H.hexs(T.TP_CLEAR))).encode('ascii'))
    _os.close(wfd)
    inp = _os.fdopen(rfd, 'r')
    out = io.StringIO() if str is not bytes else io.BytesIO()
    calls = []
    rc = T.serve(inp, out, calls.append)
    said = out.getvalue()
    check(rc == 0 and calls == [T.tp_street(u'Main'), T.TP_CLEAR] and 'refused not hex' in said and said.count('ok ') == 2,
          'serve: two calls, a bad line refused %r' % said)

    def boom(p):
        raise RuntimeError('org.freedesktop.DBus.Error.ServiceUnknown')
    rfd, wfd = _os.pipe()
    _os.write(wfd, (H.hexs(T.TP_CLEAR) + '\n').encode('ascii'))
    _os.close(wfd)
    out = io.StringIO() if str is not bytes else io.BytesIO()
    T.serve(_os.fdopen(rfd, 'r'), out, boom)
    check('error org.freedesktop.DBus.Error.ServiceUnknown' in out.getvalue(), 'a failed call is reported, serve goes on')
    src = open(T.__file__.replace('.pyc', '.py')).read()
    check(src.count("'LgeDBus_CANTPSendMsg'") == 1 and 'Clear' not in src.replace('clear', '') and 'Reset' not in src,
          'the only micom method named is LgeDBus_CANTPSendMsg')
    # the launcher: su meego when root, the address passed, retries limited
    logs = []
    tclk = Clock()
    started = []

    class P(object):
        def __init__(self, cmd, env):
            started.append((cmd, env))
            self.stdin = io.BytesIO()
            self.rc = None

        def poll(self):
            return self.rc
    h = H.TpHelper(log=logs.append, clock=tclk, python='python', script='/tmp/g80carplay/run.1/lib/cp_tp.py',
                   popen=P, address='unix:abstract=/tmp/dbus-X,guid=1')
    cmd, env = h.command('unix:abstract=/tmp/dbus-X,guid=1')
    if hasattr(os, 'getuid') and os.getuid() == 0:
        check(cmd[:3] == ['su', 'meego', '-c'], 'root: su meego')
    else:
        check(cmd == ['python', '/tmp/g80carplay/run.1/lib/cp_tp.py', 'serve'] and
              env['DBUS_SESSION_BUS_ADDRESS'] == 'unix:abstract=/tmp/dbus-X,guid=1', 'not root: same user, address in env')
    old_uid = os.getuid
    try:
        os.getuid = lambda: 0
        cmd, env = h.command('unix:abstract=/tmp/dbus-X,guid=1')
        check(cmd == ['su', 'meego', '-c', "DBUS_SESSION_BUS_ADDRESS='unix:abstract=/tmp/dbus-X,guid=1' exec python "
                      "/tmp/g80carplay/run.1/lib/cp_tp.py serve"] and env is None, 'root: su meego -c with the address %r' % cmd)
    finally:
        os.getuid = old_uid
    check(h.put(T.tp_street(u'Oak')) and len(started) == 1 and started[0][0][0] in ('su', 'python'), 'started on the first street')
    check(h.put(T.TP_CLEAR) and len(started) == 1, 'one helper for many streets')
    h.proc.rc = 1                                     # the helper died
    check(not h.put(T.TP_CLEAR) and any('street helper ended' in l for l in logs), 'a dead helper is noticed')
    tclk.t += 31
    check(h.put(T.TP_CLEAR) and len(started) == 2, 'restarted after 30 s')
    h.proc.rc = 1
    tclk.t += 31
    h.put(T.TP_CLEAR)
    h.proc.rc = 1
    tclk.t += 31
    check(not h.put(T.TP_CLEAR) and len(started) == 3, 'at most 3 starts')
    nob = H.TpHelper(log=logs.append, clock=tclk, popen=P, address='bad address;')
    check(not nob.put(T.TP_CLEAR) and any('no session bus address' in l for l in logs), 'no safe bus address: off, logged')


def main():
    for t in (t_parse, t_kinds, t_distance, t_model, t_encoder, t_facts, t_map_limit, t_profile, t_relay, t_relay_other_sender, t_relay_yield, t_relay_arrival, t_relay_user_clear,
              t_relay_sink_failures, t_demo, t_extras_encoder, t_relay_extras, t_relay_speed_bar, t_relay_bar_appears, t_road_fallback, t_maneuver_phrase, t_cp_tp,
              t_x6_hook, t_hud_sim_x15):
        try:
            t()
        except Exception:
            import traceback
            FAILS.append(t.__name__)
            traceback.print_exc()
    py = os.environ.get('CP_TEST_PY')
    if py and sys.version_info[0] == 3:
        env = dict(os.environ)
        env.pop('CP_TEST_PY')
        rc = subprocess.call([py, os.path.abspath(__file__)], env=env)
        check(rc == 0, 'the same tests under %s' % py)
    print('test_cp_hud: %d checks, %s (python %d.%d)' % (COUNT[0], 'FAIL %d' % len(FAILS) if FAILS else 'PASS',
                                                         sys.version_info[0], sys.version_info[1]))
    return 1 if FAILS else 0


if __name__ == '__main__':
    sys.exit(main())
