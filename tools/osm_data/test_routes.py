"""Marked routes (Polku #2540): strands, what's missing, and one route over two countries."""
import json
from pathlib import Path
import socket
import tempfile
import time
import unittest
from unittest.mock import patch

from tools.osm_data import routes

A, B, C, D, E = [245000000, 603000000], [245010000, 603000000], [245020000, 603000000], [245010000, 603010000], [245010000, 603005000]


class RouteTests(unittest.TestCase):
    def test_strands(self):
        # two ways end to end are one, named by the lower and in its direction
        self.assertEqual(routes.strands({7: [B, A], 9: [B, C]}), [('7', [tuple(C), tuple(B), tuple(A)])])
        # a way that ends on another's middle cuts it: three strands, the cut way's second part with a name of its own
        got = routes.strands({3: [A, B, C], 4: [D, E, B]})
        self.assertEqual([rid for rid, _ in got], ['3', '3_1', '4'])
        # a loop of three ways is one closed strand, and so is a loop of one way
        ring = routes.strands({1: [A, B], 2: [B, D], 5: [D, A]})
        self.assertEqual((len(ring), ring[0][1][0], ring[0][1][-1]), (1, tuple(A), tuple(A)))
        self.assertEqual(len(routes.strands({1: [A, B, D, A]})), 1)
        # a loop with a spur: the spur and the loop meet at the junction
        self.assertEqual(sorted(len(line) for _, line in routes.strands({1: [A, B, D, A], 2: [B, C]})), [2, 4])

    def build(self, relation, ways):
        relations = {1: (routes.kinds(relation[0]), *relation)}
        return routes.element(1, relations, ways, {})

    def test_what_is_missing_or_shut_is_said(self):
        path = {'highway': 'path'}
        ways = {1: (path, [A, B]), 2: ({'highway': 'path', 'access': 'private'}, [B, C]), 3: ({**path, 'access': 'private', 'foot': 'yes'}, [C, D])}
        facts, lines = self.build(({'route': 'hiking', 'name': 'R'}, [['w', 1, ''], ['w', 2, ''], ['w', 3, ''], ['w', 8, '']]), ways)
        self.assertEqual((facts['miss'], len(lines)), (1, 1))
        self.assertAlmostEqual(facts['shut'], routes.length([B, C]), delta=1)
        self.assertNotIn('boat', facts)
        self.assertAlmostEqual(self.build(({'route': 'hiking'}, [['w', 1, ''], ['w', 2, '']]), {1: (path, [A, B]), 2: ({'route': 'ferry'}, [B, C])})[0]['boat'], routes.length([B, C]), delta=1)
        # a side trail isn't the route; a route that isn't there yet is none
        facts, _ = self.build(({'route': 'foot;mtb'}, [['w', 1, 'main'], ['w', 2, 'alternative']]), ways)
        self.assertEqual((facts['kinds'], facts['m'], 'shut' in facts), (['foot', 'mtb'], round(routes.length([A, B])), False))
        self.assertIsNone(self.build(({'route': 'hiking', 'state': 'proposed'}, [['w', 1, '']]), ways))

    def test_one_way_ways_are_all_the_route(self):
        # a one-way loop: its ways are drawn either way, so it has both roles, and it's whole
        path, east, north, both = {'highway': 'path'}, [245020000, 603000000], [245020000, 603010000], [245000000, 603010000]
        ways = {1: (path, [A, east]), 2: (path, [north, east]), 3: (path, [north, both]), 4: (path, [A, both])}
        facts, lines = self.build(({'route': 'mtb'}, [['w', 1, 'forward'], ['w', 2, 'backward'], ['w', 3, 'forward'], ['w', 4, 'backward']]), ways)
        self.assertEqual((len(lines), facts['m']), (1, round(sum(routes.length(pts) for _, pts in ways.values()))))
        # a stretch with a way there and another back beside it is walked once
        f, g = [245030000, 603000000], [245010000, 603000300]
        ways = {1: (path, [A, B]), 2: (path, [B, C]), 3: (path, [C, [245015000, 603000900], g, B]), 4: (path, [C, f])}
        facts, lines = self.build(({'route': 'bicycle'}, [['w', 1, ''], ['w', 2, 'forward'], ['w', 3, 'forward'], ['w', 4, '']]), ways)
        self.assertEqual((sorted(rid for rid, _ in lines), facts['m']), (['1', '2', '4'], round(routes.length([A, f]))))
        ways |= {w: ({'route': 'ferry'}, ways[w][1]) for w in (2, 3)}  # (and so is a ferry)
        self.assertAlmostEqual(self.build(({'route': 'bicycle'}, [['w', 1, ''], ['w', 2, 'forward'], ['w', 3, 'forward'], ['w', 4, '']]), ways)[0]['boat'], routes.length([B, C]), delta=1)

    def test_a_stage_that_is_not_here_is_missing(self):
        relations = {1: (['hiking'], {'route': 'hiking'}, [['w', 1, ''], ['r', 77, '']])}
        self.assertEqual(routes.element(1, relations, {1: ({}, [A, B])}, {})[0]['miss'], 1)
        # a trail whose one stage is here is there once, as the stage, with the name it lacks
        def stage(top, middle=2, **more):
            relations = {middle: (['hiking'], {'route': 'hiking'}, [['r', 3, '']]), 3: (['hiking'], {'route': 'hiking', 'ref': 'B'}, [['w', 1, '']]),
                         top: (['hiking'], {'route': 'hiking', 'name': 'Etapp 15', 'name:en': 'Stage 15', 'ref': '15', 'from': 'X', **more}, [['r', middle, '']])}
            (one,), = routes.tiles(relations, {1: ({}, [A, B])}).values()
            return {k: v for k, v in json.loads(one).items() if k in ('id', 'name', 'names', 'ref', 'from')}
        for top in (1, 9):  # (in whatever order they're read)
            self.assertEqual(stage(top), {'id': 3, 'name': 'Etapp 15', 'names': {'en': 'Stage 15'}, 'ref': 'B'})
        self.assertEqual(stage(1, state='proposed'), {'id': 3, 'ref': 'B'})  # (a trail that isn't there names nothing)
        relations = {1: (['hiking'], {'route': 'hiking'}, [['r', 2, '']]), 2: (['hiking'], {'route': 'hiking'}, [['w', 1, '']])}
        self.assertEqual([routes.element(i, relations, {1: ({}, [A, B])}, {}) is None for i in (1, 2)], [True, False])

    def test_a_long_trail_of_stages_is_its_stages_unless_it_has_a_line_of_its_own(self):
        far = [[240000000 + 2000000 * i, 603000000] for i in range(12)]  # (11 km each)
        ways = {i + 1: ({}, far[i:i + 2]) for i in range(11)}
        stage = (['hiking'], {'route': 'hiking'}, [['w', w, ''] for w in range(1, 6)])
        trail = lambda own: {1: (['hiking'], {'route': 'hiking'}, [['r', 2, ''], ['r', 3, ''], *own]), 2: stage, 3: (['hiking'], {'route': 'hiking'}, [['w', w, ''] for w in range(6, 11)])}
        self.assertIsNone(routes.element(1, trail([['w', 5, '']]), ways, {}))
        self.assertGreater(routes.element(1, trail([['w', 11, '']]), ways, {})[0]['m'], routes.LONG)

    def test_a_way_that_is_gone_is_shut_and_a_bad_grade_is_none(self):
        facts, _ = self.build(({'route': 'hiking'}, [['w', 1, ''], ['w', 2, '']]), {1: ({'abandoned:highway': 'path'}, [A, B]), 2: ({'highway': 'path', 'mtb:scale': '²', 'removed:highway': 'track'}, [B, C])})
        self.assertAlmostEqual(facts['shut'], routes.length([A, B]), delta=1)
        self.assertNotIn('mtb', facts)

    def test_only_the_walked_part_of_a_way_counts(self):
        # way 2 goes beside the way back at first, then on alone: that's closed
        near, on = [245010000, 603000300], [245100000, 603000000]
        ways = {1: ({}, [A, B]), 2: ({'access': 'private'}, [B, C, on]), 3: ({}, [C, [245015000, 603000400], near, B])}
        facts, lines = self.build(({'route': 'hiking'}, [['w', 1, ''], ['w', 2, 'forward'], ['w', 3, 'forward']]), ways)
        drawn = sum(routes.length(line) for rid, line in lines if rid.startswith('2'))
        self.assertAlmostEqual(facts['shut'], drawn, delta=1)
        self.assertGreater(drawn, 400)

    def test_a_route_over_a_border_is_whole(self):
        osm = '<osm version="0.6"><node id="1" lon="24.5" lat="60.3"/><node id="2" lon="24.501" lat="60.3"/><node id="3" lon="24.501" lat="60.301"/>%s' \
              '<relation id="5"><member type="way" ref="10" role=""/><member type="way" ref="11" role=""/><tag k="type" v="route"/><tag k="route" v="hiking"/></relation></osm>'
        with tempfile.TemporaryDirectory() as tmp:
            parts = []
            for i, way in enumerate(('<way id="10"><nd ref="1"/><nd ref="2"/><tag k="highway" v="path"/></way>', '<way id="11"><nd ref="2"/><nd ref="3"/><tag k="highway" v="path"/></way>')):
                source = Path(tmp) / f'{i}.osm'
                source.write_text(osm % way)
                parts.append(Path(tmp) / f'{i}.jsonl.gz')
                self.assertEqual(routes.collect(lambda entity: [str(source)], parts[-1])['ways_not_here'], 1)
            facts, lines = routes.element(5, *routes.read(parts), {})
            self.assertNotIn('miss', facts)
            self.assertEqual(len(lines[0][1]), 3)

    def test_the_line_reads_back(self):
        self.assertEqual(routes.polyline([(-1202000000, 385000000), (-1209500000, 407000000), (-1264530000, 432520000)]), '_p~iF~ps|U_ulLnnqC_mqNvxq`@')

    def test_a_long_route_is_in_a_tile_by_the_strands_there(self):
        far = [[240000000 + 2000000 * i, 603000000] for i in range(12)]  # (11 km each)
        ways = {i + 1: ({}, far[i:i + 2]) for i in range(11)} | {20: ({}, [far[3], [far[3][0], 603100000]]), 21: ({}, [far[0], [far[0][0], 603100000]])}
        long, short = (['hiking'], {'route': 'hiking', 'name': 'Long'}, [['w', w, ''] for w in (*range(1, 12), 20)]), (['hiking'], {'route': 'hiking'}, [['w', 21, '']])
        got = routes.tiles({1: long, 2: short}, ways)
        first, last = (json.loads(got[routes.tile_of(p)][0]) for p in (far[0], far[-1]))
        self.assertEqual([first['part'], first['m'], last['m']], [1, first['m'], first['m']])
        self.assertEqual((first['at'], len(first['at'])), (last['at'], 2 * len({routes.tile_of(p) for p in far})))
        self.assertEqual([[rid for rid, *_ in r['lines']] for r in (first, last)], [['1'], ['4']])  # (the trail is cut where the spur leaves it)
        self.assertNotIn('part', json.loads(got[routes.tile_of(far[0])][1]))

    def test_a_long_straight_leg_is_in_the_tiles_it_crosses(self):
        a, b = [[round(v * 1e7) for v in p] for p in ((24.0, 60.3), (25.5, 60.3))]
        x, y = routes.tile_of(a)
        self.assertEqual(routes.tiles_of([a, b]), {(i, y) for i in range(x, routes.tile_of(b)[0] + 1)})
        self.assertEqual(len(routes.tiles_of([a, b])), 5)
        # over a corner it's in the tile between the two, whichever way it's drawn, and one within a tile is in that alone
        p, q = [246000000, 604800000], [246400000, 604000000]
        self.assertEqual((len(routes.tiles_of([p, q])), routes.tiles_of([p, q])), (3, routes.tiles_of([q, p])))
        self.assertEqual(routes.tiles_of([A, B]), {routes.tile_of(A)})

    def test_terrain_that_stops_answering_costs_the_climbs_only(self):
        def some(terrain, listed):
            yield [[5, 6]]
            raise OSError('HTTP Error 429')
        relations = {i: (['hiking'], {'route': 'hiking'}, [['w', i, '']]) for i in (1, 2, 3)}
        with patch.object(routes, 'climbed', some), patch('builtins.print') as said:
            (got,) = routes.tiles(relations, {1: ({}, [A, B]), 2: ({}, [B, C]), 3: ({}, [C, D])}, 'terrain').values()
        self.assertEqual([len(json.loads(e)['lines'][0]) for e in got], [4, 2, 2])
        self.assertIn('2 of 3 marked routes have no climb', said.call_args[0][0])

    def test_a_long_route_with_a_ferry_out_of_the_countries_is_whole_in_the_tiles_there_are(self):
        far = [[240000000 + 2000000 * i, 603000000] for i in range(12)]  # (11 km each; the countries end after the sixth)
        ways = {1: ({}, far[:6]), 2: ({'route': 'ferry'}, far[5:9]), 3: ({}, far[8:]), 4: ({}, [far[5], [far[5][0], 603100000]]), 5: ({}, [far[8], [far[8][0], 603100000]])}
        route = lambda last: (['bicycle'], {'route': 'bicycle'}, [['w', w, ''] for w in range(1, last + 1)])
        here = routes.tiles_of(far[:6])
        got = {t: json.loads(e) for t, (e,) in routes.tiles({1: route(5)}, ways, None, here).items()}
        self.assertEqual({tuple(r['at'][i:i + 2]) for r in got.values() for i in range(0, len(r['at']), 2)}, here)  # (each tile the app is told of is one it can read)
        self.assertEqual(set(got), here)
        self.assertEqual({rid for r in got.values() for rid, *_ in r['lines']}, {'1', '2', '3', '4', '5'})
        self.assertEqual(routes.tiles({1: route(1)}, ways, None, {(0, 0)}), {})

    def test_climbs_that_take_too_long_are_not_waited_for(self):
        with socket.create_server(('127.0.0.1', 0)) as silent, patch.object(routes, 'CLIMBING', .5), patch('builtins.print') as said:  # (a host that never answers: a read of it takes a minute)
            since = time.monotonic()
            got = routes.climbs_of(f'http://127.0.0.1:{silent.getsockname()[1]}/current.json', [[[A, B]]] * 30)
        self.assertLess(time.monotonic() - since, 30)
        self.assertEqual(got, [[None]] * 30)
        self.assertIn('TimeoutError', said.call_args[0][0])

    def test_the_climb_is_counted_as_the_app_does(self):
        class Hill:  # 100 m up over the first half, and down again, with a metre's noise
            def sample(self, lon, lat):
                import numpy as np
                return 100 - np.abs(lon - 24.51) * 1e4 + np.where(np.arange(len(lon)) % 2, .5, -.5)
        up, down = routes.climbs([[[245000000, 603000000], [245200000, 603000000]]], Hill())[0]
        self.assertTrue(90 <= up <= 101 and 90 <= down <= 101, (up, down))

    def test_a_hill_counts_whole_and_the_way_back_the_same(self):
        ele = [10, 9, 11.5, 14, 12.5, 15, 12, 13.5, 10, 11]  # (two dips of under 2 m don't count)
        self.assertEqual(routes.up_and_down(ele), (6, 5))
        self.assertEqual(routes.up_and_down(ele[::-1]), (5, 6))
        self.assertEqual(routes.up_and_down([10, 11, 10, 12, 10]), (0, 0))

    def test_a_tile_on_the_border_is_covered_whole(self):
        square = {'type': 'Polygon', 'coordinates': [[[24, 60], [25, 60], [25, 61], [24, 61], [24, 60]]]}
        here, around = routes.border(square)
        self.assertIn(routes.tile_of([240000001, 600000001]), here)
        x, y = routes.tile_of([240000001, 600000001])
        west = x / 1024 * 360 - 180
        self.assertLessEqual(min(c[0] for c in around['coordinates'][0][0]), west)
        self.assertEqual(len(around['coordinates']), 1)


if __name__ == '__main__':
    unittest.main()
