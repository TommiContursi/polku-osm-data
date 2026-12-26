"""The lit tiles: only what OpenStreetMap says, at every zoom, each way once; and the uphill grades, as Polku grades them."""
import io
import json
from pathlib import Path
import random
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

import numpy as np
from pmtiles.tile import Compression, TileType, zxy_to_tileid
from pmtiles.writer import Writer
from rasterio.io import MemoryFile

from tools.osm_data import littiles, uphill
from tools.osm_data.test_trailtiles import trails_archive, way


def segments(lines):
    return sorted(tuple(sorted(pair)) for line in lines for pair in zip(line, line[1:]))


class LitTileTests(unittest.TestCase):
    def test_a_way_nobody_tagged_is_never_unlit(self):
        # Polku's js/lit.js: LIT, UNLIT, and any other value counts as no tag
        for value in ('yes', '24/7', 'automatic', 'sunset-sunrise', 'limited', 'interval'):
            self.assertEqual(littiles.state({'lit': value}), 1, value)
        for value in ('no', 'disused'):
            self.assertEqual(littiles.state({'lit': value}), 0, value)
        for tags in ({}, {'lit': ''}, {'lit': 'sometimes'}, {'lit': 'yes;no'}, {'lit': 'Mo-Su 06:00-23:00'}, {'highway': 'path'}):
            self.assertIsNone(littiles.state(tags), tags)

    def test_every_tagged_way_at_every_zoom_and_no_other(self):
        ways = [way(1, {'highway': 'path', 'lit': 'yes'}, [[0.09, 0.10], [0.11, 0.10]]),
                way(2, {'highway': 'residential', 'lit': 'no'}, [[0.09, 0.12], [0.11, 0.12]]),
                way(3, {'highway': 'footway', 'lit': 'sometimes'}, [[0.09, 0.14], [0.11, 0.14]]),
                way(4, {'highway': 'footway'}, [[0.09, 0.13], [0.11, 0.13]])]
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            for name in ('a', 'b'):  # (the same ways in a second country)
                (tmp / f'{name}.pmtiles').write_bytes(trails_archive(ways))
            for out in ('one', 'two'):
                (tmp / out).mkdir()
                counts, measured = littiles.build([tmp / 'a.pmtiles', tmp / 'b.pmtiles'], tmp / out, attribution='©')
            self.assertEqual(measured['ways'], 2)
            self.assertEqual(sorted(counts), list(littiles.ZOOMS))
            for name, _ in counts.values():
                self.assertEqual((tmp / 'one' / name).read_bytes(), (tmp / 'two' / name).read_bytes(), 'same ways, same cells')
                decoded = json.loads(subprocess.run(['tippecanoe-decode', str(tmp / 'one' / name)], check=True, capture_output=True).stdout)
                rows = [(f['properties'], f['geometry']) for t in decoded['features'] for layer in t['features'] for f in layer['features']]
                lat = {lit: {round(c[1], 2) for p, g in rows if p['lit'] == lit
                             for line in (g['coordinates'] if g['type'] == 'MultiLineString' else [g['coordinates']]) for c in line} for lit in (0, 1)}
                self.assertEqual(lat, {1: {0.10}, 0: {0.12}}, name)
                self.assertTrue(all(set(p) == {'lit'} for p, _ in rows))

    def test_stitching_keeps_every_segment_once(self):
        # on random networks (forks, rings, ways that double back) the joined lines have the very same segments
        for seed in range(300):
            rng = random.Random(seed)
            lines = []
            for _ in range(rng.randint(1, 14)):
                line = [(rng.randint(0, 3), rng.randint(0, 3))]
                while len(line) < rng.randint(2, 5):
                    line.append((rng.randint(0, 3), rng.randint(0, 3)))
                if len(line) > 1:
                    lines.append(line)
            out = list(littiles.stitch(lines))
            self.assertEqual(segments(out), segments(lines), seed)
            self.assertLessEqual(len(out), len(lines))


def terrain(folder, rise):
    """A terrain copy of one tile around the fixtures' ways, `rise` metres higher a pixel east: its pointer's address."""
    heights = np.tile(np.arange(512) * rise + 32768, (512, 1))
    rgb = np.stack([heights // 256, heights % 256, heights % 1 * 256]).astype(np.uint8)
    with MemoryFile() as file:
        with file.open(driver='WEBP', width=512, height=512, count=3, dtype='uint8', LOSSLESS='YES') as image:
            image.write(rgb)
        data = file.read()
    out = io.BytesIO()
    writer = Writer(out)
    writer.write_tile(zxy_to_tileid(12, 2049, 2046), data)
    writer.finalize({'tile_type': TileType.WEBP, 'tile_compression': Compression.NONE}, {})
    (folder / 'files').mkdir(parents=True)
    (folder / 'files' / f"{'a' * 64}.pmtiles").write_bytes(out.getvalue())
    (folder / 'files' / 'index.json').write_text(json.dumps({'schema': 1, 'zoom': 12, 'cells': [[12, 2049, 2046, len(data), 'a' * 64]]}))
    (folder / 'current.json').write_text(json.dumps({'datasets': {'terrain-12': {'url': 'files/index.json'}}}))
    return (folder / 'current.json').as_uri()


class Slope:
    """Terrain rising 111.2 m a 0.001 degrees north times `grade`."""
    def __init__(self, grade):
        self.grade = grade

    def sample(self, lon, lat):
        return (lat - 60) * uphill.RADIUS * np.pi / 180 * self.grade


class UphillTests(unittest.TestCase):
    def pieces(self, tags, grade, coords=((25, 60), (25, 60.002))):
        return [f['properties'] | {'line': f['geometry']['coordinates']} for f in uphill.features([(tags, list(coords))], Slope(grade))]

    def test_grades_as_polku(self):
        # js/analysis.js by hand: 12 % on ground is ↑S1 and one more for loose ground, on asphalt ↑S1; mtb:scale 3 adds two
        for tags, grade, cls in (({'highway': 'path'}, 0.12, 2), ({'highway': 'path', 'surface': 'asphalt'}, 0.12, 1),
                                 ({'highway': 'path', 'surface': 'asphalt', 'mtb:scale': '3'}, 0.12, 3), ({'highway': 'path'}, 0.03, 0),
                                 ({'highway': 'track'}, 0.5, 5), ({'highway': 'steps'}, 0.02, 5),
                                 ({'highway': 'path', 'mtb:scale:uphill': '4'}, 0.12, 4), ({'highway': 'path', 'mtb:scale:uphill': '4'}, 0.03, 0)):
            rows = self.pieces(tags, grade)
            self.assertEqual({r['cls'] for r in rows}, {cls}, (tags, grade))
        self.assertTrue(self.pieces({'highway': 'path', 'mtb:scale:uphill': '4'}, 0.12)[0]['osm'])

    def test_points_uphill_whichever_way_it_was_drawn(self):
        for coords in (((25, 60), (25, 60.002)), ((25, 60.002), (25, 60))):
            for r in self.pieces({'highway': 'path'}, 0.12, coords):
                self.assertLess(r['line'][0][1], r['line'][-1][1])

    def test_the_band_carries_the_trails_width(self):
        self.assertEqual(self.pieces({'highway': 'path', 'width': '0.4'}, 0.1)[0]['wf'], 0.62)
        self.assertNotIn('wf', self.pieces({'highway': 'path'}, 0.1)[0])

    def test_the_terrain_is_asked_again_when_it_is_asked_too_often_but_not_for_what_it_lacks(self):
        fails = lambda code: urllib.error.HTTPError('u', code, '', {}, None)
        for answers, waits in (([fails(429), fails(503), io.BytesIO(b'x')], [5, 20]), ([fails(429)] * 5, [5, 20, 60, 180]), ([fails(404)], [])):
            with patch.object(uphill.urllib.request, 'urlopen', side_effect=answers), patch.object(uphill.time, 'sleep') as slept:
                if isinstance(answers[-1], io.BytesIO):
                    self.assertEqual(uphill.Terrain.get('https://x'), b'x')
                else:
                    self.assertRaisesRegex(OSError, '^https://x: HTTP Error 4', uphill.Terrain.get, 'https://x')
            self.assertEqual([c.args[0] for c in slept.call_args_list], waits)

    def test_from_the_terrain_copy_to_tiles(self):
        # 0.0879 degrees a tile, 19.1 m a pixel: 2 m a pixel is 10.5 %, on a path one step up for loose ground
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            pointer = terrain(tmp / 'terrain', 2)
            (tmp / 'a.pmtiles').write_bytes(trails_archive([way(1, {'highway': 'path'}, [[0.11, 0.17], [0.10, 0.17]]), way(2, {'highway': 'path'}, [[0.3, 0.17], [0.31, 0.17]])]))
            counts, measured = uphill.build([tmp / 'a.pmtiles'], tmp, attribution='©', terrain=pointer, workers=1)
            self.assertEqual(sorted(counts), [12, 13])
            decoded = json.loads(subprocess.run(['tippecanoe-decode', str(tmp / counts[13][0])], check=True, capture_output=True).stdout)
            rows = [f for t in decoded['features'] for layer in t['features'] for f in layer['features']]
            self.assertEqual({(f['properties']['cls'], f['properties']['grade']) for f in rows}, {(2, 10), (0, 9)})  # (the ends smoothed, as on the phone)
            for line in (l for f in rows for l in (f['geometry']['coordinates'] if f['geometry']['type'] == 'MultiLineString' else [f['geometry']['coordinates']])):
                self.assertLess(line[0][0], line[-1][0], 'drawn downhill, stored uphill')
                self.assertLess(line[-1][0], 0.12, 'and none where the copy has no terrain')

    def test_a_terrain_copy_that_isnt_there_fails_the_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / 'current.json').write_text('{"datasets": {}}')
            (tmp / 'a.pmtiles').write_bytes(trails_archive([way(1, {'highway': 'path'}, [[0.10, 0.17], [0.11, 0.17]])]))
            with self.assertRaises(KeyError):
                uphill.build([tmp / 'a.pmtiles'], tmp, attribution='©', terrain=(tmp / 'current.json').as_uri(), workers=1)

    def test_no_terrain_no_grade(self):
        self.assertEqual(self.pieces({'highway': 'path'}, float('nan')), [])

    def test_town_pavements_are_left_out(self):
        self.assertEqual([uphill.graded(t) for t in ({'highway': 'footway', 'surface': 'asphalt'}, {'highway': 'footway'}, {'highway': 'footway', 'surface': 'gravel'},
                                                     {'highway': 'footway', 'mtb:scale': '1'}, {'highway': 'path'}, {'barrier': 'fence'})],
                         [False, False, True, True, True, False])


if __name__ == '__main__':
    unittest.main()
