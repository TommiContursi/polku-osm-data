import gzip
import tempfile
import unittest
from pathlib import Path

from tools.osm_data import nls_surface as N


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


def line_tile(lines, layer=b'liikenne'):
    """A vector tile with one layer of lines: [(props, [(x, y), ...]), ...]."""
    keys, values, features = [], [], b''
    for props, points in lines:
        tags = []
        for k, v in props.items():
            keys.append(k) if k not in keys else None
            values.append(v) if v not in values else None
            tags += [keys.index(k), values.index(v)]
        geometry, cx, cy = [1 | 1 << 3], 0, 0
        for i, (x, y) in enumerate(points):
            if i == 1:
                geometry.append(2 | (len(points) - 1) << 3)
            geometry += [zig(x - cx), zig(y - cy)]
            cx, cy = x, y
        features += field(2, field(2, b''.join(map(varint, tags))) + field(3, 2) + field(4, b''.join(map(varint, geometry))))
    body = (field(1, layer) + features + b''.join(field(3, k.encode()) for k in keys) +
            b''.join(field(4, field(1, v.encode()) if isinstance(v, str) else field(5, v)) for v in values) + field(5, 4096))
    return field(3, body)


class Roads(unittest.TestCase):
    def test_reads_liikenne_lines_in_world_units(self):
        tile = line_tile([({'mtk_id': 7, 'kohdeluokka': 12141, 'paallyste': 1}, [(0, 10), (100, 10), (100, 50)]),
                          ({'mtk_id': 8, 'kohdeluokka': 12151}, [(0, 0), (5, 5)])])  # a ferry has no paallyste
        self.assertEqual(list(N.roads(tile, 2, 3)), [(7, 12141, 1, [(8192, 12298), (8292, 12298), (8292, 12338)])])

    def test_other_layers_are_left_alone(self):
        tile = line_tile([({'kohdeluokka': 12141, 'paallyste': 2}, [(0, 0), (9, 9)])], layer=b'maasto_viiva')
        self.assertEqual(list(N.roads(tile, 0, 0)), [])


class Decide(unittest.TestCase):
    # At y = 0.29 of the world (about 60°N) one unit is about 0.3 m.
    Y = 0.29 * N.UNITS

    def sample(self, way=1, x=1000.0, dy=0.0):
        return (x, self.Y + dy, 0.0, way)

    def test_nearest_road_line_gives_its_value(self):
        mtk = [(5, 12141, 1, 0, self.Y + 10, 2000, self.Y + 10)]
        self.assertEqual(N.decide([self.sample()], mtk, []), [1])

    def test_line_beyond_reach_or_across_gives_nothing(self):
        far = [(5, 12141, 1, 0, self.Y + 60, 2000, self.Y + 60)]  # about 17 m off
        across = [(5, 12141, 1, 1000, self.Y - 500, 1000, self.Y + 500)]
        self.assertEqual(N.decide([self.sample()], far, []), ['none'])
        self.assertEqual(N.decide([self.sample()], across, []), ['none'])

    def test_a_line_with_the_other_value_just_beyond_reach_still_makes_it_ambiguous(self):
        mtk = [(5, 12141, 1, 0, self.Y + 47, 2000, self.Y + 47), (6, 12131, 2, 0, self.Y - 60, 2000, self.Y - 60)]  # 14 m, 18 m
        self.assertEqual(N.decide([self.sample()], mtk, []), ['ambiguous'])

    def test_two_lines_that_disagree_close_together_are_ambiguous(self):
        mtk = [(5, 12141, 1, 0, self.Y + 5, 2000, self.Y + 5), (6, 12131, 2, 0, self.Y - 10, 2000, self.Y - 10)]
        self.assertEqual(N.decide([self.sample()], mtk, []), ['ambiguous'])

    def test_paths_never_give_a_value_and_ajopolku_only_to_tracks(self):
        path = [(5, 12313, 1, 0, self.Y, 2000, self.Y)]
        ajopolku = [(5, 12316, 1, 0, self.Y, 2000, self.Y)]
        self.assertEqual(N.decide([self.sample()], path, []), ['class'])
        self.assertEqual(N.decide([self.sample()], ajopolku, []), ['class'])
        self.assertEqual(N.decide([self.sample()], ajopolku, [], tracks={1}), [1])

    def test_a_parallel_osm_way_nearer_the_line_owns_it(self):
        mtk = [(5, 12141, 2, 0, self.Y + 40, 2000, self.Y + 40)]
        osm = [(2, 0, self.Y + 41, 2000, self.Y + 41)]  # way 2 runs on the line, way 1 is 12 m away
        self.assertEqual(N.decide([self.sample()], mtk, osm), ['stolen'])
        self.assertEqual(N.decide([self.sample(way=2, dy=41)], mtk, osm), [2])


class Verdict(unittest.TestCase):
    def test_needs_most_samples_matched_and_agreeing(self):
        self.assertEqual(N.verdict([1] * 7 + ['none'] * 3), 'unpaved')
        self.assertIsNone(N.verdict([1] * 6 + ['none'] * 4))
        self.assertEqual(N.verdict([2] * 9 + [1]), 'paved')
        self.assertIsNone(N.verdict([2] * 8 + [1] * 2))


class Sidecar(unittest.TestCase):
    def test_read_gives_rows_and_credit(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'nls-surface.tsv.gz'
            with gzip.open(path, 'wt') as stream:
                stream.write(f'{N.FORMAT}\n# © NLS\nway\tnodes\tsurface\n12\tabcd\tunpaved\n')
            self.assertEqual(N.read(path), ({12: ('abcd', 'unpaved')}, '© NLS'))

    def test_hash_follows_the_nodes_and_their_places(self):
        way = [(1, 24.5, 60.3), (2, 24.5001, 60.3), (3, 24.5002, 60.3001)]
        self.assertEqual(N.node_hash(way), N.node_hash(list(way)))
        self.assertNotEqual(N.node_hash(way), N.node_hash([way[0], way[2], way[1]]))
        self.assertNotEqual(N.node_hash(way), N.node_hash(way[:2] + [(3, 24.5002, 60.30011)]), 'a moved node changes it')


if __name__ == '__main__':
    unittest.main()
