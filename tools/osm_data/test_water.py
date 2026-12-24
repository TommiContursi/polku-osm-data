"""The water tiles: the water drawn from vector tiles, the OSM data's planes, the chord across a river, the tile's
format and its coarse level, on small synthetic tiles."""

import gzip
import json
import struct
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
from pmtiles.tile import Compression, TileType, zxy_to_tileid
from pmtiles.writer import Writer

from tools.osm_data import cells, publish, r2, water as W
from tools.osm_data import test_r2
from tools.osm_data.test_publish import ENV
from tools.osm_data.test_routing import SITE, RoutingHost



def varint(n):
    out = bytearray()
    while True:
        out.append(n & 0x7f | (0x80 if n > 0x7f else 0))
        n >>= 7
        if not n:
            return bytes(out)


def field(number, value):
    if isinstance(value, int):
        return varint(number << 3) + varint(value)
    return varint(number << 3 | 2) + varint(len(value)) + value


def zig(n):
    return (n << 1) ^ (n >> 63)

def layer(name, features):
    """A vector tile layer: features [(type, props, [[(x, y), ...], ...])] (2 a line, 3 a polygon)."""
    keys, values, body = [], [], b''
    for kind, props, parts in features:
        tags = []
        for k, v in props.items():
            keys.append(k) if k not in keys else None
            values.append(v) if v not in values else None
            tags += [keys.index(k), values.index(v)]
        geometry, cx, cy = [], 0, 0
        for points in parts:
            geometry.append(1 | 1 << 3)
            for i, (x, y) in enumerate(points):
                if i == 1:
                    geometry.append(2 | (len(points) - 1) << 3)
                geometry += [zig(x - cx), zig(y - cy)]
                cx, cy = x, y
            if kind == 3:
                geometry.append(7 | 1 << 3)
        body += field(2, field(2, b''.join(map(varint, tags))) + field(3, kind) +
                      field(4, b''.join(map(varint, geometry))))
    return field(3, field(1, name.encode()) + body + b''.join(field(3, k.encode()) for k in keys) +
                 b''.join(field(4, field(1, v.encode()) if isinstance(v, str) else field(5, v)) for v in values) +
                 field(5, 4096))


def tile(**layers):
    return gzip.compress(b''.join(layer(name, features) for name, features in layers.items()))


def square(x0, y0, x1, y1, clockwise=True):
    ring = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]  # clockwise with y down
    return ring if clockwise else ring[::-1]


def joined(wet, a, b):
    return W.joined(wet.astype(np.uint8), a, b)


class WaterPlane(unittest.TestCase):
    def test_a_lake_with_an_island_rivers_streams_and_a_pier(self):
        lake = (3, {'class': 'lake'}, [square(0, 0, 2048, 2048), square(512, 512, 1024, 1024, clockwise=False)])
        pool = (3, {'class': 'swimming_pool'}, [square(3000, 3000, 3500, 3500)])
        river = (2, {'class': 'river'}, [[(2048, 1032), (4000, 1032)]])  # centred on cell row 64
        tunnel = (2, {'class': 'river', 'brunnel': 'tunnel'}, [[(2048, 3000), (4000, 3000)]])
        stream = (2, {'class': 'stream'}, [[(1024, 2048), (1024, 4000)]])
        ditch = (2, {'class': 'stream', 'intermittent': 1}, [[(3000, 2048), (3000, 4000)]])
        pier = (2, {'class': 'pier'}, [[(1600, 0), (1600, 1600)]])
        deck = (3, {'class': 'pier'}, [square(256, 1536, 768, 1792)])  # a pier mapped as an area
        data = tile(water=[lake, pool], waterway=[river, tunnel, stream, ditch], transportation=[pier, deck])
        cells = W.water_cells(lambda x, y: data if (x, y) == (0, 0) else None, 0, 0, 512, 512)
        self.assertEqual(cells[10, 10], W.WATER)
        self.assertEqual(cells[48, 48], W.LAND)  # the island
        self.assertEqual(cells[200, 200], W.LAND)  # a swimming pool isn't water
        self.assertEqual(cells[64, 200], W.WATER)  # the river, 3 cells across
        self.assertEqual(cells[63:66, 200].tolist(), [W.WATER] * 3)
        self.assertEqual(cells[187, 200], W.LAND)  # the river in a tunnel
        self.assertEqual(cells[200, 64], W.STREAM)
        self.assertEqual(cells[200, 187], W.LAND)  # an intermittent stream
        self.assertEqual(cells[50, 100], W.LAND)  # the pier on the lake
        self.assertEqual(cells[96, 32], W.LAND)  # the pier area's edge
        self.assertEqual(cells[104, 16], W.LAND)  # its closing edge too
        self.assertEqual(cells[104, 32], W.LAND)  # and within it, though the hidden map draws only the outline
        self.assertEqual(cells[127, 64], W.WATER)  # where the stream meets the lake, the lake stays water
        self.assertEqual(cells.shape, (512, 512))  # a zoom-14 tile is 256 cells: the window holds four

    def test_a_river_line_stays_joined_however_it_turns(self):
        zigzag = [(100 + 40 * i, 100 + (300 if i % 2 else 0) + 7 * i) for i in range(60)]
        data = tile(waterway=[(2, {'class': 'river'}, [zigzag])])
        cells = W.water_cells(lambda x, y: data if (x, y) == (0, 0) else None, 0, 0, 256, 256)
        start, end = (int(zigzag[0][1] / 16), int(zigzag[0][0] / 16)), (int(zigzag[-1][1] / 16), int(zigzag[-1][0] / 16))
        self.assertTrue(joined(cells != W.LAND, start, end))

    def test_the_window_reads_the_tiles_under_it_at_their_place(self):
        data = tile(water=[(3, {'class': 'lake'}, [square(0, 0, 4096, 4096)])])
        cells = W.water_cells(lambda x, y: data if (x, y) == (5, 7) else None, 5 * 256 - 100, 7 * 256 - 50, 200, 100)
        self.assertEqual(cells[:50].max(), W.LAND)
        self.assertEqual(cells[50:, :100].max(), W.LAND)
        self.assertEqual(cells[50:, 100:].min(), W.WATER)


class Shapes(unittest.TestCase):
    def node(self, lon, lat, **tags):
        return {'type': 'node', 'id': hash((lon, lat)), 'lon': lon, 'lat': lat, 'tags': tags}

    def test_hazards_keep_clear_by_kind_and_rapids_apart(self):
        clear, rapids = W.hazard_shapes([
            self.node(22.0, 60.0, natural='rock'), self.node(22.01, 60.0, **{'seamark:type': 'rock',
                                                                              'seamark:rock:water_level': 'always_dry'}),
            self.node(22.02, 60.0, waterway='rapids'),
            {'type': 'way', 'id': 1, 'tags': {'waterway': 'rapids'}, 'geometry': [{'lon': 22.0, 'lat': 60.1},
                                                                                {'lon': 22.01, 'lat': 60.1}]}])
        metres = W.EARTH * np.cos(np.radians(60)) / W.CELLS
        radius = lambda s: np.sqrt(s.area / np.pi) * metres
        self.assertEqual(len(clear), 2)
        self.assertAlmostEqual(radius(clear[0]), W.CLEAR_POINT, delta=0.5)
        self.assertAlmostEqual(radius(clear[1]), W.CLEAR_ABOVE, delta=0.5)
        self.assertAlmostEqual(radius(rapids[0]), W.RAPIDS_M, delta=0.5)
        x0, y0, x1, y1 = rapids[1].bounds  # an east-west way: the band is as tall as it is wide
        self.assertAlmostEqual((y1 - y0) * metres, 2 * W.RAPIDS_M, delta=1)

    def test_barriers_locks_and_portages(self):
        way = lambda tags, line: {'type': 'way', 'id': hash(str(line)), 'tags': tags,
                                  'geometry': [{'lon': lon, 'lat': lat} for lon, lat in line]}
        points, barrier, locks, portage = W.barrier_shapes([
            self.node(22.0, 60.0, waterway='weir'), self.node(22.1, 60.0, waterway='lock_gate'),
            way({'waterway': 'dam'}, [(22.0, 60.0), (22.001, 60.0)]),
            way({'waterway': 'canal', 'lock': 'yes'}, [(22.0, 60.0), (22.001, 60.0), (22.001, 60.001), (22.0, 60.0)]),
            way({'canoe': 'portage'}, [(22.0, 60.0), (22.0, 60.002)]), way({'waterway': 'river'}, [(0, 0), (1, 1)])])
        self.assertEqual(len(points), 1)
        self.assertEqual((len(barrier), len(locks), len(portage)), (1, 2, 1))
        self.assertTrue(locks[1].contains(locks[1].centroid))  # a closed lock is filled

    def test_reedbeds_from_areas_ways_and_relations_even_odd(self):
        ring = lambda x0, y0, x1, y1: [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]
        geometry = lambda r: [{'lon': lon, 'lat': lat} for lon, lat in r]
        outer, inner = ring(22.0, 60.0, 22.01, 60.01), ring(22.004, 60.004, 22.006, 60.006)
        half = [geometry(outer[:3]), geometry(outer[2:])]  # an outer ring in two ways
        found = W.reed_shapes([
            {'type': 'relation', 'id': 1, 'tags': {'wetland': 'reedbed'}, 'area': [[outer, inner]]},
            {'type': 'way', 'id': 2, 'tags': {'natural': 'reedbed'}, 'geometry': geometry(outer)},
            {'type': 'relation', 'id': 3, 'tags': {'wetland': 'reedbed'},
             'members': [{'type': 'way', 'role': 'outer', 'geometry': half[0]},
                         {'type': 'way', 'role': 'outer', 'geometry': half[1]},
                         {'type': 'way', 'role': 'inner', 'geometry': geometry(inner)}]},
            {'type': 'way', 'id': 4, 'tags': {'wetland': 'marsh'}, 'geometry': geometry(outer)},
            {'type': 'relation', 'id': 5, 'tags': {'wetland': 'reedbed'},  # inner rings alone: nothing, as in the app
             'members': [{'type': 'way', 'role': 'inner', 'geometry': geometry(inner)}]}])
        self.assertEqual(len(found), 3)
        hole = W.shapely.Point(*W.world(22.005, 60.005))
        self.assertFalse(found[0].contains(hole))
        self.assertTrue(found[1].contains(hole))
        self.assertFalse(found[2].contains(hole))
        self.assertAlmostEqual(found[0].area, found[2].area)


class World(unittest.TestCase):
    def test_a_part_takes_the_planets_elements_near_it_relations_too(self):
        ring = lambda lon, lat: [{'lon': lon + a, 'lat': lat + b} for a, b in ((0, 0), (0.01, 0), (0.01, 0.01), (0, 0.01), (0, 0))]
        near = lambda tags, lon=1.2, lat=44.8: {'type': 'relation', 'id': 1, 'tags': tags, 'members': [
            {'type': 'way', 'role': 'outer', 'geometry': ring(lon, lat)}]}
        elements = [near({'natural': 'reef'}), near({'waterway': 'dam'}), near({'natural': 'wetland', 'wetland': 'reedbed'}), near({'natural': 'reef'}, 40, 44),
                    {'type': 'node', 'id': 2, 'lon': 1.2, 'lat': 44.8, 'tags': {'waterway': 'weir'}}]
        with tempfile.TemporaryDirectory() as work:
            with gzip.open(Path(work) / '8-5.jsonl.gz', 'wt') as out:
                out.writelines(json.dumps(e) + '\n' for e in elements)
            shapes, points = W.planet_shapes(work, 16, 11)
            self.assertEqual(W.planet_shapes(work, 0, 0), ({k: [] for k in shapes}, []))  # (the sea has no file)
        self.assertEqual({k: len(s) for k, s in shapes.items()},
                         {'clear': 1, 'rapids': 0, 'barrier': 1, 'locks': 0, 'portage': 0, 'reeds': 1})
        self.assertEqual(len(points), 1)
        self.assertTrue(shapes['clear'][0].contains(W.shapely.Point(*W.world(1.205, 44.805))))

    def test_a_quadrant_with_no_map_is_counted_and_has_no_cells(self):
        remote = SimpleNamespace(url='https://a/tiles.pmtiles', modified=lambda: 't')
        with tempfile.TemporaryDirectory() as work, patch.object(W.extract, 'Remote', return_value=remote), \
                patch.object(W.basemap, 'version', return_value='v'), patch.object(W.extract, 'extract', side_effect=W.extract.NoTiles):
            (Path(work) / 'planet.json').write_text('{}')
            W.world_part(Path(work) / 'out', 840, 1024, work)
            part = json.loads((Path(work) / 'out/rows-840.json').read_text())
        self.assertEqual((part['quadrants'], part['rows']), (1, {'10': [], '13': []}))

    def test_the_parts_become_one_release_and_a_missing_part_none(self):
        part = {'source': 'https://a/tiles.pmtiles', 'timestamp': 't', 'quadrants': 512, 'tiles': 1, 'seconds': 1}
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            (folder / 'planet.json').write_text('{"url": "https://b/planet.osm.pbf"}')
            for k in (1, 0):
                self.assertRaises(ValueError, W.gather, folder, folder, folder / 'none')
                rows = {'10': [[5, k, 0, 9, 'a' * 64, 'aGVhZA==']], '13': [[6, k, 0, 9, 'b' * 64, 'aGVhZA==']]}
                (folder / f'rows-{k}.json').write_text(json.dumps({**part, 'rows': rows}))
            fall = json.dumps({'type': 'node', 'id': 3, 'lon': -72.5, 'lat': -51.7, 'tags': {'waterway': 'waterfall', 'name': 'Salto'}})
            for name in ('4-10', '4-11'):  # (one on the edge is in both files, and named once)
                with gzip.open(folder / f'{name}.jsonl.gz', 'wt') as out:
                    out.write(fall + '\n')
            W.gather(folder, folder, folder / 'out')
            at = lambda name: json.loads((folder / f'out/{name}.cells.json').read_text())
            index, (row,) = at('water-13'), at('barriers-11')['cells']
            with cells.archive(folder / 'out' / f'{row[4]}.pmtiles') as (_, _, tiles, get_bytes):
                (place,) = tiles.values()
                self.assertEqual(json.loads(gzip.decompress(get_bytes(*place))), {'points': [[-72.5, -51.7, 'waterfall', 'Salto']], 'areas': []})
        self.assertEqual([row[:3] for row in index['cells']], [[6, 0, 0], [6, 1, 0]])

    def test_the_world_goes_up_built_as_cells_and_a_build_that_lost_a_tenth_does_not(self):
        with tempfile.TemporaryDirectory() as work:
            folder, bucket, clock = Path(work), test_r2.Bucket(), iter(range(1, 9))

            def build(name, dams):
                rows, out = {}, folder / name
                out.mkdir()
                for z in (10, 13):
                    W.write(folder / 'z.pmtiles', z, {zxy_to_tileid(z, 5, 5): name.encode() * 9}, W.WORLD)
                    rows[z] = []
                    for quadrant, data in cells.cells(folder / 'z.pmtiles'):
                        rows[z].append([*quadrant, len(data), W.hashlib.sha256(data).hexdigest(), 'aGVhZA=='])
                        (out / f'{rows[z][-1][4]}.pmtiles').write_bytes(data)
                (folder / 'rows-0.json').write_text(json.dumps({'source': 's', 'timestamp': 't', 'quadrants': 1024, 'rows': rows}))
                (folder / 'planet.json').write_text(json.dumps({'url': 'p', 'tags': {'waterway=dam': dams}}))
                W.gather(folder, folder, out, W.datetime(2026, 12, next(clock), tzinfo=W.timezone.utc))
                return out

            with gzip.open(folder / '4-10.jsonl.gz', 'wt') as lines:
                lines.write(json.dumps({'type': 'node', 'id': 3, 'lon': -72.5, 'lat': -51.7, 'tags': {'waterway': 'waterfall'}}))
            with patch.dict('os.environ', test_r2.ENV | {'OSM_CELLS': 'true'}, clear=True), patch.object(r2, 'connect', bucket.open), \
                    patch.object(publish.urllib.request, 'urlopen', bucket.http), \
                    patch.object(publish, 'time', SimpleNamespace(sleep=bucket.sleep, monotonic=lambda: bucket.clock)):
                for name, dams in [('one', 1000), ('two', 950)]:
                    W.upload_world(build(name, dams))
                    found = publish.candidate('https://r2.example/polku-water-world', first=True)
                    publish.promote_candidate(found['release'], found['sha256'], folder / f'saved-{name}', W.WORLD_FOLDER)
                self.assertRaisesRegex(ValueError, 'waterway=dam: 500 elements', W.upload_world, build('three', 500))
                saved, = (folder / 'saved-two').glob('rollback-*.json')  # back to the first at once: its files are still there
                publish.rollback(saved, found['release'], W.WORLD_FOLDER)
            live = json.loads(bucket.objects['polku-water-world/current.json'][0])
        self.assertEqual(live['release'], '20261201T000000Z')


class Chord(unittest.TestCase):
    def test_a_weir_closes_the_river_bank_to_bank(self):
        # a river 40 cells across, running east-west through four zoom-14 tiles
        data = tile(water=[(3, {'class': 'river'}, [square(0, 1600, 4096, 2240)])])
        get = lambda x, y: data if y == 0 and 0 <= x <= 3 else None
        base = W.water_cells(get, 0, 0, 1024, 256)
        x, y = 600.0, 120.0  # in the river, off its middle
        with patch.object(W, 'latitude', return_value=60.0):
            shapes = W.chord(get, x, y)
        self.assertEqual(len(shapes), 2)
        closed = W.rasterize([(s, 1) for s in shapes], base.shape, dtype='uint8')
        wet = (base != W.LAND) & (closed == 0)
        self.assertTrue(joined(base != W.LAND, (120, 500), (120, 700)))
        self.assertFalse(joined(wet, (120, 500), (120, 700)))
        self.assertLess(closed.sum(), 40 * 12)  # a band across the river, not the river

    def test_a_point_off_the_water_is_only_a_disc(self):
        get = lambda x, y: None
        with patch.object(W, 'latitude', return_value=60.0):
            self.assertEqual(len(W.chord(get, 100.0, 100.0)), 1)


class Format(unittest.TestCase):
    def test_round_trip_leaves_empty_planes_out(self):
        rng = np.random.default_rng(1)
        planes = {'water': rng.integers(0, 3, (512, 512)).astype(np.uint8),
                  'fair': rng.integers(0, 5, (512, 512)).astype(np.uint8),
                  'clear': (rng.random((512, 512)) < 0.1).astype(np.uint8),
                  'reeds': np.zeros((512, 512), np.uint8)}
        coverage = W.coverage_bits(openfreemap=W.WHOLE, osm=W.PART)
        data = W.encode(planes, coverage)
        got_coverage, got = W.decode(data)
        self.assertEqual(got_coverage, coverage)
        self.assertEqual((W.covered(got_coverage, 'openfreemap'), W.covered(got_coverage, 'osm')), (W.WHOLE, W.PART))
        self.assertEqual(sorted(got), ['clear', 'fair', 'water'])
        for name in got:
            self.assertTrue((got[name] == planes[name]).all(), name)
        self.assertEqual(data[:4], b'PWAT')

    def test_the_header_as_documented(self):
        data = W.encode({'water': np.ones((512, 512), np.uint8)}, 2)
        self.assertEqual(data[4:10], bytes([1]) + (512).to_bytes(2, 'little') + (2).to_bytes(2, 'little') + bytes([1]))
        plane_id, bits = data[10], data[11]
        self.assertEqual((plane_id, bits), (1, 2))
        self.assertEqual(int.from_bytes(data[12:16], 'little'), len(data) - 16)

    def test_a_value_too_large_for_its_plane_is_refused(self):
        with self.assertRaises(ValueError):
            W.encode({'water': np.full((512, 512), 3, np.uint8) * 2}, 0)


class Coarse(unittest.TestCase):
    def test_water_if_any_costs_if_all_cheaper_if_any_fairway_the_least(self):
        land = np.zeros((512, 512), np.uint8)
        water = land.copy()
        water[0, 0] = W.WATER  # one water cell in the first coarse cell
        water[8:16, 0:8] = W.WATER  # the second row's first coarse cell all water
        water[16, 0] = W.STREAM  # the third: only a stream
        clear = land.copy()
        clear[0, 0] = 1  # all the first coarse cell's water: kept
        clear[8, 0] = 1  # one of 64 in the second: not kept
        portage = land.copy()
        portage[8, 8] = 1  # on land, one cell: kept
        fair = land.copy()
        fair[8:16, 0:8] = 4
        fair[9, 3] = 2
        out = W.coarser({(0, 0): {'water': water, 'clear': clear, 'portage': portage, 'fair': fair}})
        self.assertEqual(out['water'][:3, 0].tolist(), [W.WATER, W.WATER, W.STREAM])
        self.assertEqual(out['water'][0, 1], W.LAND)
        self.assertEqual(out['clear'][:2, 0].tolist(), [1, 0])
        self.assertEqual(out['portage'][1, 1], 1)
        self.assertEqual(out['fair'][1, 0], 2)
        self.assertEqual(out['fair'][0, 0], 0)
        self.assertEqual(out['water'].shape, (512, 512))


class Build(unittest.TestCase):
    def test_a_small_release_and_its_check_against_a_recorded_grid(self):
        lake = tile(water=[(3, {'class': 'lake'}, [square(-64, 2048, 4160, 4160)])],
                    waterway=[(2, {'class': 'river'}, [[(2048, 0), (2048, 2048)]])])
        land = tile(transportation=[(2, {'class': 'track'}, [[(0, 0), (9, 9)]])])
        x10, y10 = 584, 290  # a zoom-10 block wholly in Finland, by Lahti
        with tempfile.TemporaryDirectory() as work:
            sources = Path(work) / 'water-sources'
            sources.mkdir()
            with open(sources / 'ofm-14.pmtiles', 'wb') as stream:
                writer = Writer(stream)
                for tile_id in sorted(zxy_to_tileid(14, x10 * 16 + i, y10 * 16 + j) for j in range(16) for i in range(16)):
                    writer.write_tile(tile_id, lake if tile_id % 3 else land)
                writer.finalize({'tile_type': TileType.MVT, 'tile_compression': Compression.GZIP,
                                 'min_lon_e7': 0, 'min_lat_e7': 0, 'max_lon_e7': 0, 'max_lat_e7': 0}, {})
            (sources / 'ofm-14.json').write_text(json.dumps({'version': 'test'}))
            cover = W.shapely.box(x10 * 4096 + 10, y10 * 4096 + 10, x10 * 4096 + 20, y10 * 4096 + 20)
            (sources / 'osm').mkdir()  # an OSM release with all of Finland's products, and nothing in this block
            (sources / 'osm' / 'release.json').write_text(json.dumps({'release': 'test', 'countries': ['finland']}))
            with patch.object(W, 'SOURCES', sources):
                manifest = W.make(Path(work) / 'release', cover)
            self.assertEqual(manifest['datasets']['water-13']['tiles'], 64)
            self.assertEqual(manifest['datasets']['water-10']['tiles'], 1)
            self.assertEqual(manifest['license'], 'ODbL')
            reader = W.Local(Path(work) / 'release' / 'water-13.pmtiles')
            coverage, planes = W.decode(reader.get(13, x10 * 8, y10 * 8))
            self.assertEqual(W.covered(coverage, 'osm'), W.WHOLE)  # looked at, and nothing found
            self.assertEqual(W.covered(coverage, 'openfreemap'), W.WHOLE)
            self.assertIn('water', planes)
            water = planes['water']
            ys, xs = np.nonzero(water == W.WATER)
            ends = [((x10 * 8 * 512 + xs[k] + 0.5) / W.CELLS * 360 - 180, W.latitude(y10 * 8 * 512 + ys[k] + 0.5))
                    for k in (0, -1)]
            grids = Path(work) / 'grids'
            grids.mkdir()
            record = lambda name, plane, x: (grids / f'{name}.bin.gz').write_bytes(gzip.compress(
                (lambda head: struct.pack('<I', len(head)) + head + plane.astype(np.uint8).tobytes())(json.dumps({
                    'W': 512, 'H': 512, 'res': 5, 'place': name, 'from': ends[0], 'to': ends[1],
                    'merc': [x * 512 / W.CELLS, y10 * 8 * 512 / W.CELLS, (x + 1) * 512 / W.CELLS, (y10 * 8 + 1) * 512 / W.CELLS],
                    'planes': {'type': [0, 512 * 512]}}).encode())))
            record('same', water, x10 * 8)
            record('far', water, 0)  # a window at the antimeridian, outside the release
            W.check(Path(work) / 'release', grids)
            record('wrong', 1 - (water != W.LAND), x10 * 8)  # land and water swapped
            with self.assertRaisesRegex(ValueError, 'wrong'):
                W.check(Path(work) / 'release', grids)
            host = RoutingHost()  # the upload, in cells, to a host with polku-water installed
            host.dirs.add(SITE + '/polku-water')
            host.files[SITE + '/polku-water/.htaccess'] = b'installed'
            with patch.dict('os.environ', ENV | {'OSM_CELLS': 'true'}, clear=True), \
                    patch.object(publish, 'open_sftp', host.ftp), patch.object(publish.urllib.request, 'urlopen', host.http):
                publish.require_covers(W.FOLDER, publish.validate(json.loads((Path(work) / 'release' / 'manifest.json').read_bytes())))
                publish.upload(Path(work) / 'release', folder=W.FOLDER, budget=W.BUDGET)
                uploaded = json.loads(host.files[SITE + '/polku-water/candidates/current.json'])
            self.assertEqual(sorted(uploaded['datasets']), ['water-10', 'water-13'])
            self.assertEqual({d['format'] for d in uploaded['datasets'].values()}, {publish.CELLS})


class FetchOSM(unittest.TestCase):
    def test_a_new_fetch_replaces_the_last_release_rather_than_mixing_them(self):
        body = b'cell'
        sha = __import__('hashlib').sha256(body).hexdigest()
        manifest = {'release': 'new', 'datasets': {f'{c}-{k}': {'kind': k, 'country': c, 'format': W.publish.CELLS,
                                                               'url': f'{c}/{k}.cells.json', 'bytes': 1, 'sha256': 'x'}
                                                   for c in ('finland', 'estonia') for k in W.PRODUCTS}}
        get = lambda url, *rest: json.dumps(manifest).encode() if url.endswith('current.json') else body
        cell = {'path': 'a.pmtiles', 'bytes': len(body), 'sha256': sha}
        with tempfile.TemporaryDirectory() as work, patch.object(W, 'SOURCES', Path(work)), \
                patch.object(W.publish, 'get', get), patch.object(W.publish, 'cells_of', lambda *a: [cell]):
            stale = Path(work) / 'osm' / 'sweden' / 'hazards' / 'old.pmtiles'
            stale.parent.mkdir(parents=True)
            stale.write_bytes(b'old')
            W.fetch_osm('https://example.org/polku-osm')
            self.assertFalse(stale.exists())
            self.assertEqual(len(list((Path(work) / 'osm').glob('*/*/*.pmtiles'))), 6)
            record = json.loads((Path(work) / 'osm' / 'release.json').read_text())
            self.assertEqual((record['release'], record['countries']), ('new', ['estonia', 'finland']))


if __name__ == '__main__':
    unittest.main()
