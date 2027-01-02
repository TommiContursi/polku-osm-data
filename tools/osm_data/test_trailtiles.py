"""The trail tiles: the properties Polku's style reads, every way at its zooms, and the same bytes each build."""
import gzip
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from pmtiles.reader import MmapSource, Reader
from pmtiles.tile import Compression, TileType, zxy_to_tileid
from pmtiles.writer import Writer

from tools.osm_data import trailtiles


def way(i, tags, coords):
    return {'type': 'way', 'id': i, 'tags': tags, 'nodes': list(range(len(coords))),
            'geometry': [{'lon': x, 'lat': y} for x, y in coords]}


# a track, a narrow faint path with fallen trees on a bridge, a cycleway, a footway with no MTB grade, and a fence
WAYS = [way(1, {'highway': 'track', 'mtb:scale': '1', 'bicycle': 'no'}, [[0.1, 0.1], [0.12, 0.11]]),
        way(2, {'highway': 'path', 'width': '50 cm', 'trail_visibility': 'bad', 'sac_scale': 'mountain_hiking', 'obstacle': 'fallen_tree;vegetation',
                'bridge': 'boardwalk', 'surface': 'mud'}, [[0.1, 0.1], [0.1004, 0.1003]]),
        way(3, {'highway': 'cycleway', 'surface': 'asphalt'}, [[0.11, 0.1], [0.11, 0.11]]),
        way(4, {'highway': 'footway', 'ford': 'yes'}, [[0.1, 0.12], [0.101, 0.12]]),
        way(5, {'barrier': 'retaining_wall'}, [[0.1, 0.1], [0.1, 0.101]])]


def trails_archive(elements=WAYS):
    """A trails product of one z13 tile holding the elements, as the builder writes it."""
    out = io.BytesIO()
    writer = Writer(out)
    writer.write_tile(zxy_to_tileid(13, 4098, 4093), gzip.compress(json.dumps({'schema': 1, 'elements': elements}).encode(), mtime=0))
    writer.finalize({'tile_type': TileType.UNKNOWN, 'tile_compression': Compression.GZIP}, {'name': 'trails'})
    return out.getvalue()


class TrailTileTests(unittest.TestCase):
    def test_properties_follow_polku(self):
        # Polku's js/trails.js, wayFeature(): its worked values for these tags
        f = {w['id']: trailtiles.feature(w, True) for w in WAYS}
        self.assertEqual(f[1]['properties'], {'class': 'track', 'subclass': 'track', 'mtb_scale': '1', 'bicycle': 'no', 'osm': 1,
                                              'mtb': 1, 'w': 1, 'vis': 0, 'wf': 1, 'cf': 1})
        self.assertEqual(f[1]['tippecanoe'], {'minzoom': 10})
        self.assertEqual(f[2]['properties'], {'class': 'path', 'subclass': 'path', 'sac': 'mountain_hiking', 'surface': 'mud', 'brunnel': 'bridge', 'osm': 2,
                                              'trail': True, 'mtb': -1, 'w': 0, 'vis': 2, 'wf': 0.62, 'cf': 0.8, 'veg': True,
                                              'mud': True, 'tree': True, 'boardwalk': True, 'width': '50 cm'})
        self.assertEqual(f[2]['tippecanoe'], {'minzoom': 12})
        self.assertTrue(f[3]['properties']['cw'])
        # thinned below 12 by length: the cycleway (1.1 km) from 10, the footway (111 m) from 11, the path (55 m) and steps from 12
        self.assertEqual([f[3]['tippecanoe'], f[4]['tippecanoe']], [{'minzoom': 10}, {'minzoom': 11}])
        self.assertEqual(trailtiles.way_zoom('steps', [[0.1, 0.1], [0.1, 0.11]]), 12)
        self.assertNotIn('cw', trailtiles.feature(WAYS[2], False)['properties'], 'a release without every cycleway claims none')
        self.assertNotIn('trail', f[4]['properties'])
        self.assertTrue(f[4]['properties']['wayford'])
        self.assertEqual((f[5]['properties'], f[5]['tippecanoe']), ({'osm': 5, 'fence': 'retaining'}, {'minzoom': 14}))
        self.assertEqual([trailtiles.width_class({'width': v}) for v in ['0,5', '50 cm', '1.2 m', '2', '120', None]], [0, 0, 2, 3, 2, 1])
        self.assertEqual([trailtiles.mtb_class(v) for v in ['0-', '3+', '6', '7', None]], ['0-', 3, 6, -1, -1])

    def build(self, root, archives):
        root.mkdir()
        return trailtiles.build(archives, root, attribution='© OpenStreetMap contributors')

    def test_every_way_at_its_zooms_once_and_the_same_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / 'trails.pmtiles'
            src.write_bytes(trails_archive())
            again = Path(tmp) / 'again.pmtiles'  # the same ways in a second country: drawn once
            again.write_bytes(trails_archive())
            counts, measured = self.build(Path(tmp) / 'a', [(src, True), (again, True)])
            self.assertEqual(measured['ways'], 5)
            self.assertEqual(sorted(counts), list(trailtiles.ZOOMS))
            only_paths = Path(tmp) / 'paths.pmtiles'
            only_paths.write_bytes(trails_archive(WAYS[1:2]))
            self.assertEqual(sorted(self.build(Path(tmp) / 'c', [(only_paths, True)])[0]), [12, 13, 14], 'no archive for a zoom with no ways')
            for z, (name, _) in counts.items():
                with open(Path(tmp) / 'a' / name, 'rb') as stream:
                    reader = Reader(MmapSource(stream))
                    h = reader.header()
                    self.assertEqual((h['min_zoom'], h['max_zoom'], h['tile_type'], h['tile_compression']), (z, z, TileType.MVT, Compression.GZIP))
                decoded = json.loads(subprocess.run(['tippecanoe-decode', str(Path(tmp) / 'a' / name)], check=True, capture_output=True).stdout)
                ids = sorted({f['properties']['osm'] for tile in decoded['features'] for layer in tile['features'] for f in layer['features']})  # (a way in each tile it crosses)
                self.assertEqual(ids, {10: [1, 3], 11: [1, 3, 4]}.get(z, [1, 2, 3, 4] if z < 14 else [1, 2, 3, 4, 5]), z)
            self.build(Path(tmp) / 'b', [(src, True), (again, True)])
            for name, _ in counts.values():
                self.assertEqual((Path(tmp) / 'a' / name).read_bytes(), (Path(tmp) / 'b' / name).read_bytes(), 'same ways, same cells')


if __name__ == '__main__':
    unittest.main()
