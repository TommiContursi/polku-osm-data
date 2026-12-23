"""The planet's reader, on a small planet of its own: each part read once, from the end."""

import gzip
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import osmium
from osmium.osm import mutable as new

from tools.osm_data import planet


class Planet(unittest.TestCase):
    def test_a_node_a_way_and_a_relation_come_with_their_places(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'planet.osm.pbf'
            with osmium.SimpleWriter(str(path)) as out:
                for number, lon, lat, tags in ((1, 10.0, 50.0, {'waterway': 'rapids', 'name': 'x'}), (2, 10.001, 50.0, {}), (3, 10.001, 50.001, {}),
                                               (4, -60.0, -3.0, {}), (5, -60.0, -3.01, {}), (6, -60.01, -3.0, {}), (7, 1, 1, {'natural': 'tree'})):
                    out.add_node(new.Node(id=number, location=(lon, lat), tags=tags))
                out.add_way(new.Way(id=10, nodes=[2, 3, 99], tags={'waterway': 'dam'}))  # (99: deleted)
                out.add_way(new.Way(id=11, nodes=[4, 5, 6, 4], tags={}))
                out.add_way(new.Way(id=12, nodes=[1, 2], tags={'highway': 'path'}))
                out.add_relation(new.Relation(id=20, members=[('w', 11, 'outer')], tags={'type': 'multipolygon', 'natural': 'reef'}))
                out.add_relation(new.Relation(id=21, members=[('w', 12, '')], tags={'type': 'route'}))
            body = path.read_bytes()
            with patch.object(planet, 'read', lambda url, start, length: body[start:start + length]):
                planet.extract('planet', len(body), Path(folder) / 'out')
            got = {p.name[:-9]: [json.loads(line) for line in gzip.open(p)] for p in (Path(folder) / 'out').glob('*.jsonl.gz')}
        self.assertEqual(got, {
            '8-5': [{'type': 'node', 'id': 1, 'tags': {'waterway': 'rapids', 'name': 'x'}, 'lon': 10.0, 'lat': 50.0},
                    {'type': 'way', 'id': 10, 'tags': {'waterway': 'dam'}, 'geometry': [{'lon': 10.001, 'lat': 50.0}, {'lon': 10.001, 'lat': 50.001}]}],
            '5-8': [{'type': 'relation', 'id': 20, 'tags': {'natural': 'reef'}, 'members': [{'type': 'way', 'role': 'outer', 'geometry': [
                {'lon': -60.0, 'lat': -3.0}, {'lon': -60.0, 'lat': -3.01}, {'lon': -60.01, 'lat': -3.0}, {'lon': -60.0, 'lat': -3.0}]}]}]})


if __name__ == '__main__':
    unittest.main()
