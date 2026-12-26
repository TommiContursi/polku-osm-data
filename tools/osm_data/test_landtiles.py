"""The land's details: what an object is, the extract's pass, and the tiles of two countries' copies."""
import gzip
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from tools.osm_data import landtiles

OSM = '''<?xml version='1.0' encoding='UTF-8'?><osm version="0.6">
<node id="1" version="1" lat="62.0" lon="12.0"/><node id="2" version="1" lat="62.0" lon="12.04"/>
<node id="3" version="1" lat="62.02" lon="12.04"/><node id="4" version="1" lat="62.02" lon="12.0"/>
<node id="5" version="1" lat="62.005" lon="12.01"/><node id="6" version="1" lat="62.005" lon="12.03"/><node id="7" version="1" lat="62.015" lon="12.02"/>
<node id="10" version="1" lat="62.1" lon="12.1"><tag k="natural" v="cape"/><tag k="name" v="Näset"/><tag k="name:fi" v="Niemi"/></node>
<node id="11" version="1" lat="62.1" lon="12.2"><tag k="power" v="tower"/></node>
<node id="12" version="1" lat="62.1" lon="12.3"><tag k="man_made" v="mast"/><tag k="height" v="85.5 m"/></node>
<node id="13" version="1" lat="62.1" lon="12.4"><tag k="natural" v="tree"/><tag k="name" v="An oak"/></node>
<node id="14" version="1" lat="62.1" lon="12.5"><tag k="leisure" v="swimming_area"/><tag k="name" v="Badet"/></node>
<way id="20" version="1"><nd ref="1"/><nd ref="2"/><nd ref="3"/><nd ref="4"/><nd ref="1"/></way>
<way id="21" version="1"><nd ref="5"/><nd ref="6"/><nd ref="7"/><nd ref="5"/></way>
<way id="22" version="1"><nd ref="1"/><nd ref="3"/><tag k="power" v="line"/><tag k="voltage" v="400000;110000"/></way>
<way id="23" version="1"><nd ref="5"/><nd ref="6"/><nd ref="7"/><nd ref="5"/><tag k="amenity" v="parking"/></way>
<way id="24" version="1"><nd ref="5"/><nd ref="6"/><nd ref="7"/><nd ref="5"/><tag k="building" v="yes"/></way>
<way id="25" version="1"><nd ref="1"/><nd ref="2"/><tag k="power" v="line"/><tag k="location" v="underground"/></way>
<relation id="30" version="1"><member type="way" ref="20" role="outer"/><member type="way" ref="21" role="inner"/>
<tag k="type" v="multipolygon"/><tag k="natural" v="wetland"/><tag k="wetland" v="bog"/><tag k="name" v="Stormyren"/></relation>
<relation id="31" version="1"><member type="way" ref="20" role="outer"/><member type="way" ref="999" role="outer"/>
<tag k="type" v="multipolygon"/><tag k="natural" v="wetland"/><tag k="name" v="Cut at the edge"/></relation>
</osm>'''


class ThingTest(unittest.TestCase):
    def test_kinds(self):
        for tags, form, want in [
                ({'power': 'line', 'voltage': '400000;110000'}, 'line', {'kind': 'power', 'minor': None, 'kv': 400}),
                ({'power': 'minor_line'}, 'line', {'kind': 'power', 'minor': True, 'kv': None}),
                ({'man_made': 'tower', 'height': '40'}, 'point', {'kind': 'tower', 'height': 40}),
                ({'man_made': 'tower', 'tower:type': 'communication', 'height': '300 ft'}, 'area', {'kind': 'mast', 'height': 91.4}),
                ({'man_made': 'mast', 'height': 'tall'}, 'point', {'kind': 'mast', 'height': None}),
                ({'seamark:type': 'rock'}, 'point', {'kind': 'rock_water'}),
                ({'waterway': 'dam', 'man_made': 'embankment'}, 'area', {'kind': 'dam'}),
                ({'amenity': 'parking', 'access': 'residents'}, 'area', {'kind': 'parking', 'access': 'private'}),
                ({'amenity': 'parking', 'access': 'permissive'}, 'area', {'kind': 'parking', 'access': None}),
                ({'seamark:type': 'rock', 'seamark:rock:water_level': 'covers'}, 'point', {'kind': 'rock_awash'}),
                ({'amenity': 'parking', 'access': 'private'}, 'area', {'kind': 'parking', 'access': 'private'}),
                ({'waterway': 'stream', 'whitewater:section_grade': '2'}, 'line', {'kind': 'rapids', 'grade': '2'})]:
            self.assertEqual(landtiles.thing(tags, form)[0], want)
        for tags, form in [({'man_made': 'tower', 'tower:type': 'observation'}, 'point'), ({'amenity': 'parking', 'parking': 'underground'}, 'area'),
                           ({'power': 'line', 'location': 'underground'}, 'line'), ({'power': 'line', 'abandoned': 'yes'}, 'line'),
                           ({'man_made': 'mast', 'tower:type': 'lighting'}, 'point'), ({'waterway': 'stream'}, 'line'), ({'waterway': 'river', 'whitewater:section_grade': '1'}, 'line'), ({'power': 'pole'}, 'point'), ({'natural': 'wetland'}, 'area')]:
            self.assertIsNone(landtiles.thing(tags, form))

    def test_a_name_in_latin_letters(self):
        self.assertEqual(landtiles.names({'name': 'Näset', 'name:en': 'Cape'}), {'name': 'Näset'})
        self.assertEqual(landtiles.names({'name': 'Мыс', 'name:et': 'Neem', 'name:en': 'Cape'}), {'name': 'Мыс', 'name:latin': 'Neem'})
        self.assertEqual(landtiles.names({'name': 'Kvikkjokk', 'name:smj': 'Huhttán'}), {'name': 'Kvikkjokk', 'name:sami': 'Huhttán'})

    def test_a_rapids_name_is_its_own_not_its_rivers(self):
        made = lambda tags, *line: [(f['geometry']['type'], f['properties'].get('name')) for f in landtiles.features(tags, 'line', [list(p) for p in line])]
        here, far = ((16.0, 65.0), (16.01, 65.0)), ((16.0, 65.0), (16.0, 65.1))
        self.assertEqual(made({'waterway': 'rapids', 'name': 'Renforsen'}, *here), [('LineString', 'Renforsen'), ('Point', 'Renforsen')])
        self.assertEqual(made({'waterway': 'river', 'rapids': 'yes', 'name': 'Vindelälven'}, *here), [('LineString', None)])
        self.assertEqual(made({'waterway': 'river', 'rapids': 'yes', 'natural': 'valley', 'name': 'Dalen'}, *here), [('LineString', None)])
        self.assertEqual(made({'waterway': 'river', 'rapids': 'yes', 'name': 'Figgjo'}, *far), [])

    def test_a_river_that_is_an_area_is_what_else_it_is(self):
        ring = [[[[16.0, 65.0], [16.01, 65.0], [16.01, 65.01], [16.0, 65.0]]]]
        for tags, want in [({'waterway': 'river', 'natural': 'shoal', 'name': 'X'}, ['MultiPolygon', 'Point']), ({'waterway': 'stream', 'amenity': 'parking'}, ['MultiPolygon'])]:
            self.assertEqual([f['geometry']['type'] for f in landtiles.features(tags, 'area', ring)], want)

    def test_a_chimney_with_an_outline_is_a_point(self):
        made, = landtiles.features({'man_made': 'chimney', 'height': '60'}, 'area', [[[[0, 0], [2, 0], [2, 2], [0, 2], [0, 0]]]])
        self.assertEqual((made['geometry'], made['properties']), ({'type': 'Point', 'coordinates': [1.0, 1.0]}, {'kind': 'chimney', 'height': 60}))

    def test_a_label_lies_inside_its_area(self):
        # a horseshoe: the middle of its box is outside it
        shoe = [[0, 0], [10, 0], [10, 10], [8, 10], [8, 2], [2, 2], [2, 10], [0, 10], [0, 0]]
        x, y = landtiles.inside([shoe])
        self.assertTrue(0 < y < 2 or x < 2 or x > 8, (x, y))
        # and never in a hole
        x, y = landtiles.inside([[[0, 0], [10, 0], [10, 10], [0, 10], [0, 0]], [[3, 1], [9, 1], [9, 9], [3, 9], [3, 1]]])
        self.assertTrue(x < 3 or x > 9 or y < 1 or y > 9, (x, y))
        # and one as flat as a line has one too
        self.assertEqual(landtiles.inside([[[0, 5], [10, 5], [4, 5], [0, 5]]]), [0, 5])


class ExtractTest(unittest.TestCase):
    def test_nodes_ways_and_multipolygons_once_each_and_the_same_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, one, two = Path(tmp) / 'source.osm', Path(tmp) / 'one.gz', Path(tmp) / 'two.gz'
            source.write_text(OSM)
            counts = landtiles.extract(source, one)
            landtiles.extract(source, two)
            self.assertEqual(one.read_bytes(), two.read_bytes())
            rows = {(k, ref): made for k, ref, made in map(json.loads, gzip.open(one))}
        self.assertEqual(set(rows), {('node', 10), ('node', 11), ('node', 12), ('node', 14), ('way', 22), ('way', 23), ('relation', 30)})
        self.assertEqual(counts, {'cape Point': 1, 'mast Point': 1, 'parking MultiPolygon': 1, 'power LineString': 1, 'pylon Point': 1,
                                  'wetland Point': 1, 'written Point': 1})
        self.assertEqual(rows['node', 10][0]['properties'], {'kind': 'cape', 'name': 'Näset', 'name:fi': 'Niemi', 'label': True})
        label, = rows['relation', 30]
        self.assertEqual(label['properties'], {'kind': 'wetland', 'name': 'Stormyren', 'label': True, 'size': 2200})
        self.assertEqual(label['tippecanoe'], {'minzoom': 12})  # (2.2 km long)


class BorderTest(unittest.TestCase):
    def setUp(self):
        self.finland = landtiles.Border()

    def test_a_spot_on_each_side(self):
        for spot, there in [([24.94, 60.17], True), ([20.80, 69.04], True), ([19.94, 60.10], True), ([24.15, 65.84], True),
                            ([18.07, 59.33], False), ([20.55, 69.20], False), ([24.75, 59.44], False), ([24.12, 65.83], False)]:
            self.assertEqual(spot in self.finland, there, spot)

    def test_a_line_is_cut_at_the_border(self):
        line = lambda *lons: {'geometry': {'type': 'LineString', 'coordinates': [[lon, 65.0] for lon in lons]}, 'properties': {}}
        cut = landtiles.abroad(line(20, 21, 26, 27, 28), self.finland)
        self.assertEqual(cut['geometry']['coordinates'], [[[20, 65.0], [21, 65.0], [26, 65.0]]])
        self.assertIsNone(landtiles.abroad(line(26, 27), self.finland))
        whole = line(20, 21)
        self.assertIs(landtiles.abroad(whole, self.finland), whole)


class TilesTest(unittest.TestCase):
    def test_a_name_twice_in_one_place_is_on_the_map_once(self):
        at = lambda ref, lon, **more: ['way', ref, [landtiles.feature('Point', [lon, 62.1], {'kind': 'wetland', 'name': 'Stormyren', 'label': True, **more}, 14)]]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'sweden.gz'
            path.write_bytes(gzip.compress(b''.join(json.dumps(r).encode() + b'\n' for r in (at(1, 12.3), at(2, 12.31, size=1500), at(3, 12.4)))))
            labels = [f['geometry']['coordinates'][0] for f in landtiles.land([path], landtiles.Border()) if 'label' in f['properties']]
        self.assertEqual(labels, [12.31, 12.4])  # (the larger, and one 5 km away)

    def test_the_one_kept_shows_first_and_lies_outside_finland(self):
        at = lambda ref, lon, zoom=14, **more: ['node', ref, [landtiles.feature('Point', [lon, 62.1], {'kind': 'hill', 'name': 'Berget', 'label': True, **more}, zoom)]]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'sweden.gz'
            kept = lambda rows, finland: (path.write_bytes(gzip.compress(b''.join(json.dumps(r).encode() + b'\n' for r in rows))),
                                          [f['geometry']['coordinates'][0] for f in landtiles.land([path], finland) if 'label' in f['properties']])[1]
            self.assertEqual(kept([at(1, 12.3), at(2, 12.31, 13)], landtiles.Border()), [12.31])
            class East:
                def __contains__(self, spot): return spot[0] > 12.305
            self.assertEqual(kept([at(1, 12.3), at(2, 12.31, 13)], East()), [12.3])

    def test_a_name_the_base_map_writes_there_is_not_written_again(self):
        ring = [[[[12.3, 62.1], [12.32, 62.1], [12.32, 62.11], [12.3, 62.11], [12.3, 62.1]]]]
        made = lambda ref, tags, form='area', at=ring: ['way', ref, list(landtiles.features(tags, form, at))]
        rows = [made(1, {'place': 'island', 'name': 'Bråtö', 'natural': 'bare_rock'}),  # the island itself is rock
                made(2, {'natural': 'wetland', 'name': 'Dalen'}), made(3, {'place': 'hamlet', 'name': 'Dalen'}, 'point', [12.315, 62.105]),
                made(4, {'natural': 'wetland', 'name': 'Holmen'}), made(5, {'place': 'island', 'name': 'Holmen'}, 'point', [12.4, 62.105]),  # 5 km away
                made(6, {'place': 'islet', 'name': 'Kobben'}, 'point', [12.5, 62.105])]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'sweden.gz'
            path.write_bytes(gzip.compress(b''.join(json.dumps(r).encode() + b'\n' for r in rows)))
            found = [f['properties'] for f in landtiles.land([path], landtiles.Border())]
        self.assertEqual([p['name'] for p in found if 'label' in p], ['Holmen', 'Kobben'])
        self.assertNotIn('written', {p['kind'] for p in found})

    def test_two_countries_copies_make_one_map(self):
        at = lambda ref, lon, zoom=12, **more: ['node', ref, [landtiles.feature('Point', [lon, 62.1], {'kind': 'cape', 'name': f'Cape {ref}', **more}, zoom)]]
        with tempfile.TemporaryDirectory() as tmp:
            paths = [Path(tmp) / n for n in ('sweden.gz', 'norway.gz')]
            for path, rows in zip(paths, ([at(1, 12.3), at(2, 12.31, 14)], [at(1, 12.3), at(3, 26.0)])):  # (3 is in Finland)
                path.write_bytes(gzip.compress(b''.join(json.dumps(r).encode() + b'\n' for r in rows)))
            counts, measured = landtiles.build(paths, tmp, attribution='© OpenStreetMap contributors')
            self.assertEqual(measured['ways'], 2)
            self.assertEqual(sorted(counts), [12, 13, 14])
            found = subprocess.run(['tippecanoe-decode', str(Path(tmp) / 'landtiles-14.pmtiles')], check=True, capture_output=True, text=True).stdout
        self.assertEqual(found.count('Cape 1'), 1)
        self.assertEqual(found.count('Cape 2'), 1)
        self.assertNotIn('Cape 3', found)


if __name__ == '__main__':
    unittest.main()
