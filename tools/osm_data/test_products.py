"""The hosted products must match the existing Overpass consumers, including non-highways."""
import gzip
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from pmtiles.reader import MemorySource, Reader
from tools.osm_data import builder, cells
from tools.osm_data.test_builder import OSM

EXTRA = '''
<node id="4" lon="0.005" lat="-0.005"><tag k="barrier" v="gate"/><tag k="locked" v="yes"/></node>
<node id="5" lon="0.006" lat="-0.005"><tag k="ford" v="yes"/></node>
<node id="6" lon="0.007" lat="-0.005"><tag k="natural" v="rock"/></node>
<node id="7" lon="0.008" lat="-0.005"><tag k="tourism" v="camp_site"/><tag k="name" v="Camp"/></node>
<node id="8" lon="0.009" lat="-0.005"><tag k="ford" v="no"/></node>
<node id="12" lon="0.010" lat="-0.005"><tag k="waterway" v="rapids"/></node>
<node id="13" lon="0.011" lat="-0.005"><tag k="hazard" v="thin_ice"/></node>
<node id="14" lon="0.012" lat="-0.005"><tag k="waterway" v="dam"/><tag k="name" v="Dam"/></node>
<node id="15" lon="0.013" lat="-0.005"><tag k="waterway" v="lock_gate"/></node>
<node id="16" lon="0.014" lat="-0.005"><tag k="waterway" v="portage"/></node>
'''
WAYS = '''
<way id="20"><nd ref="1"/><nd ref="2"/><tag k="barrier" v="fence"/></way>
<way id="21"><nd ref="1"/><nd ref="2"/><tag k="piste:type" v="nordic"/><tag k="piste:grooming" v="classic"/></way>
<way id="22"><nd ref="1"/><nd ref="2"/><tag k="natural" v="reef"/></way>
<way id="23"><nd ref="1"/><nd ref="2"/><tag k="tourism" v="wilderness_hut"/></way>
<way id="24"><nd ref="1"/><nd ref="2"/><tag k="highway" v="track"/><tag k="snowplowing" v="no"/><tag k="access" v="private"/></way>
<way id="25"><nd ref="1"/><nd ref="2"/><tag k="highway" v="track"/></way>
<way id="28"><nd ref="1"/><nd ref="2"/><tag k="waterway" v="rapids"/></way>
<way id="29"><nd ref="1"/><nd ref="2"/><tag k="highway" v="cycleway"/></way>
<way id="30"><nd ref="1"/><nd ref="2"/><tag k="ice_road" v="yes"/></way>
<way id="31"><nd ref="1"/><nd ref="2"/><tag k="winter_road" v="yes"/></way>
<way id="32"><nd ref="1"/><nd ref="2"/><tag k="hazard" v="thin_ice"/></way>
<way id="33"><nd ref="1"/><nd ref="2"/><tag k="ice_road" v="no"/></way>
<way id="34"><nd ref="1"/><nd ref="2"/><tag k="barrier" v="retaining_wall"/></way>
<way id="35"><nd ref="1"/><nd ref="2"/><tag k="natural" v="tree_row"/></way>
<way id="36"><nd ref="1"/><nd ref="2"/><tag k="waterway" v="weir"/></way>
<way id="37"><nd ref="1"/><nd ref="2"/><tag k="waterway" v="canal"/><tag k="lock" v="yes"/></way>
<way id="38"><nd ref="1"/><nd ref="2"/><tag k="canoe" v="portage"/></way>
<way id="39"><nd ref="1"/><nd ref="2"/><tag k="lock" v="yes"/></way>
'''
REL = '''<relation id="200"><member type="way" ref="23" role="outer"/>
<tag k="tourism" v="camp_site"/><tag k="custom:tag" v="full tags"/></relation>'''


class ProductTests(unittest.TestCase):
    def build(self, text):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        source, out = Path(tmp.name) / 'source.osm', Path(tmp.name) / 'release'
        source.write_text(text)
        manifest = builder.build_dataset(source, out, {'url':builder.SOURCE_URL, 'timestamp':'2026-11-01T01:00:00Z', 'sha256':hashlib.sha256(source.read_bytes()).hexdigest(), 'bytes':source.stat().st_size})
        return out, manifest

    @staticmethod
    def tile(out, name, z):
        return json.loads(gzip.decompress(Reader(MemorySource(
            (out / f'{name}.pmtiles').read_bytes())).get(z, 2 ** (z-1), 2 ** (z-1))))['elements']

    def test_nodes_non_highway_barriers_winter_hazards_and_stays_survive(self):
        text = OSM.replace('  <way id="10">', EXTRA + '  <way id="10">')
        text = text.replace('  <relation id="100">', WAYS + '  <relation id="100">').replace('</osm>', REL + '</osm>')
        out, manifest = self.build(text)
        for name, zoom, ids in [('trails', 13, [4, 5, 10, 20, 24, 25, 29, 34, 35]), ('winter', 12, [21, 24, 30, 31, 32]),
                                ('hazards', 11, [6, 12, 22, 28]), ('barriers', 11, [14, 15, 36, 37, 38]), ('places', 12, [7, 23, 200])]:
            self.assertIn(name, manifest['datasets'])
            self.assertEqual(manifest['datasets'][name]['zoom'], zoom)
            els = self.tile(out, name, zoom)
            self.assertEqual(sorted(e['id'] for e in els), ids)
            if name == 'trails':
                self.assertEqual(next(e for e in els if e['id'] == 4)['tags']['locked'], 'yes')
                # every cycleway, with nothing else to show, and the record says so
                self.assertIs(manifest['datasets'][name]['cycleways'], True)
            if name == 'winter':
                self.assertEqual(next(e for e in els if e['id'] == 24)['tags']['access'], 'private')
            if name == 'places':
                rel = next(e for e in els if e['type'] == 'relation')
                self.assertEqual(rel['center'], {'lon': 0.025, 'lat': -0.01})
                self.assertEqual(rel['tags']['custom:tag'], 'full tags')

    def test_empty_products_are_declared_without_claiming_failed_extraction(self):
        out, manifest = self.build(OSM)
        for name in ['winter', 'hazards', 'barriers', 'places']:
            self.assertIn(name, manifest['datasets'])
            self.assertEqual(manifest['datasets'][name]['features'], 0)

    def test_a_place_cut_at_the_extract_edge_is_left_out_and_counted(self):
        # Norway's clip cut camp site relation 19954900 this way: some outer ways inside, one outside.
        rel = ('<relation id="210"><member type="way" ref="10" role="outer"/><member type="way" ref="999" role="outer"/>'
               '<tag k="tourism" v="camp_site"/></relation>')
        out, manifest = self.build(OSM.replace('</osm>', rel + '</osm>'))
        self.assertEqual(manifest['datasets']['places']['features'], 0)
        measured = json.loads((out / 'measurements.json').read_bytes())['products']
        self.assertEqual(measured['places']['incomplete_left_out'], 1)
        e = next(e for e in self.tile(out, 'inspection', 14) if e['id'] == 210)
        self.assertTrue(e['incomplete'])
        self.assertFalse(manifest['datasets']['inspection']['nearby_complete'])

    def test_inspection_keeps_all_highways_and_full_place_tags(self):
        node = '<node id="9" lon="0.005" lat="-0.005"><tag k="amenity" v="toilets"/><tag k="custom:tag" v="original"/></node>'
        rel = '<relation id="210"><member type="way" ref="10" role="outer"/><tag k="boundary" v="protected_area"/><tag k="leisure" v="nature_reserve"/></relation>'
        out, manifest = self.build(OSM.replace('  <way id="10">', node+'  <way id="10">').replace('</osm>',rel+'</osm>'))
        self.assertIn('inspection',manifest['datasets'])
        els = self.tile(out,'inspection',14)
        self.assertEqual(sorted(e['id'] for e in els),[9,10,12,210])
        self.assertEqual(next(e for e in els if e['id']==9)['tags']['custom:tag'],'original')
        self.assertEqual(next(e for e in els if e['id']==12)['tags']['highway'],'motorway')
        self.assertTrue(manifest['datasets']['inspection']['nearby_complete'])

    def test_partial_inspection_relation_keeps_exact_tags_but_does_not_claim_nearby_completeness(self):
        rel = '<relation id="210"><member type="way" ref="10" role="outer"/><member type="way" ref="999" role="outer"/><tag k="leisure" v="nature_reserve"/></relation>'
        out, manifest = self.build(OSM.replace('</osm>',rel+'</osm>'))
        self.assertIn('inspection',manifest['datasets'])
        self.assertFalse(manifest['datasets']['inspection']['nearby_complete'])
        e = next(e for e in self.tile(out,'inspection',14) if e['id']==210)
        self.assertTrue(e['incomplete'])
        self.assertEqual(e['members'][1]['ref'],999)

    def test_untagged_node_members_still_locate_overnight_relations(self):
        rel='<relation id="220"><member type="node" ref="1" role=""/><tag k="tourism" v="camp_site"/></relation>'
        out,_=self.build(OSM.replace('</osm>',rel+'</osm>'))
        from pmtiles.reader import all_tiles
        els=[e for _,data in all_tiles(MemorySource((out/'places.pmtiles').read_bytes())) for e in json.loads(gzip.decompress(data))['elements']]
        self.assertEqual(els[0]['center'],{'lon':-0.01,'lat':-0.01})

    def test_wetlands_are_assembled_reedbeds_beside_their_inspection_records(self):
        nodes = ''.join(f'<node id="{i}" lon="{lon}" lat="{lat}"/>' for i, lon, lat in [
            (30, 0.01, -0.01), (31, 0.02, -0.01), (32, 0.02, -0.02), (33, 0.01, -0.02),
            (34, 0.013, -0.013), (35, 0.017, -0.013), (36, 0.017, -0.017), (37, 0.013, -0.017),
            (38, 0.03, -0.01), (39, 0.031, -0.01), (40, 0.031, -0.011)])
        reed = '<tag k="natural" v="wetland"/><tag k="wetland" v="reedbed"/>'
        ring = lambda i, refs, tags='': f'<way id="{i}">' + ''.join(f'<nd ref="{r}"/>' for r in refs) + tags + '</way>'
        ways = (ring(40, [30, 31, 32, 33, 30], reed)  # a reedbed way: also kept whole for inspection
                + ring(41, [30, 31, 32]) + ring(42, [32, 33, 30]) + ring(43, [34, 35, 36, 37, 34])
                + ring(44, [30, 31, 32, 33, 30], '<tag k="natural" v="wetland"/><tag k="wetland" v="bog"/>')
                + ring(45, [38, 39, 40], reed))  # not closed: osmium can't make an area of it
        rel = ('<relation id="300"><member type="way" ref="41" role="outer"/><member type="way" ref="42" role="outer"/>'
               '<member type="way" ref="43" role="inner"/><tag k="type" v="multipolygon"/>' + reed + '</relation>')
        out, manifest = self.build(OSM.replace('  <way id="10">', nodes + ways + '  <way id="10">').replace('</osm>', rel + '</osm>'))
        self.assertEqual(manifest['datasets']['wetlands']['zoom'], 12)
        els = {(e['type'], e['id']): e for e in self.tile(out, 'wetlands', 12)}
        self.assertEqual(sorted(els), [('relation', 300), ('way', 40)])
        self.assertEqual(els['way', 40]['tags'], {'wetland': 'reedbed'})
        # osmium's rings: outer anticlockwise, closed
        self.assertEqual(els['way', 40]['area'], [[[[0.01, -0.02], [0.02, -0.02], [0.02, -0.01], [0.01, -0.01], [0.01, -0.02]]]])
        hole = els['relation', 300]['area']
        self.assertEqual((len(hole), len(hole[0]), len(hole[0][1])), (1, 2, 5))
        self.assertEqual(next(e for e in self.tile(out, 'inspection', 14) if e['id'] == 40)['nodes'], [30, 31, 32, 33, 30])
        measured = json.loads((out / 'measurements.json').read_bytes())['products']['wetlands']
        self.assertEqual((measured['features'], measured['unassembled']), (2, 0))

    def test_thin_ice_multipolygons_go_into_the_winter_product_as_their_rings(self):
        # Polku #1348: a route through thin ice mapped as a relation warns as one through an area does
        nodes = ''.join(f'<node id="{i}" lon="{lon}" lat="{lat}"/>' for i, lon, lat in [
            (30, 0.01, -0.01), (31, 0.02, -0.01), (32, 0.02, -0.02), (33, 0.01, -0.02),
            (34, 0.013, -0.013), (35, 0.017, -0.013), (36, 0.017, -0.017), (37, 0.013, -0.017)])
        ring = lambda i, refs, tags='': f'<way id="{i}">' + ''.join(f'<nd ref="{r}"/>' for r in refs) + tags + '</way>'
        ways = ring(41, [30, 31, 32]) + ring(42, [32, 33, 30]) + ring(43, [34, 35, 36, 37, 34])
        rel = ('<relation id="300"><member type="way" ref="41" role="outer"/><member type="way" ref="42" role="outer"/>'
               '<member type="way" ref="43" role="inner"/><tag k="type" v="multipolygon"/><tag k="hazard" v="thin_ice"/></relation>'
               # a reedbed that's thin ice too: in both products, and counted as a reedbed built
               '<relation id="301"><member type="way" ref="41" role="outer"/><member type="way" ref="42" role="outer"/><tag k="type" v="multipolygon"/>'
               '<tag k="hazard" v="thin_ice"/><tag k="natural" v="wetland"/><tag k="wetland" v="reedbed"/></relation>')
        out, _ = self.build(OSM.replace('  <way id="10">', nodes + ways + '  <way id="10">').replace('</osm>', rel + '</osm>'))
        els = {(e['type'], e['id']): e for e in self.tile(out, 'winter', 12)}
        self.assertEqual(els['relation', 300]['tags'], {'hazard': 'thin_ice'})
        area = els['relation', 300]['area']
        self.assertEqual((len(area), len(area[0]), len(area[0][0]), len(area[0][1])), (1, 2, 5, 5))
        self.assertIn(('relation', 301), els)
        wet = {(e['type'], e['id']) for e in self.tile(out, 'wetlands', 12)}
        self.assertEqual(wet, {('relation', 301)})  # 300 is no reedbed
        self.assertEqual(json.loads((out / 'measurements.json').read_bytes())['products']['wetlands']['unassembled'], 0)

    def test_a_reedbed_goes_into_every_tile_its_bounds_touch(self):
        # 0.1° wide: three z12 tiles (about 0.088° each) along the equator's south side
        nodes = ''.join(f'<node id="{i}" lon="{lon}" lat="{lat}"/>' for i, lon, lat in [
            (30, 0.001, -0.001), (31, 0.17, -0.001), (32, 0.001, -0.002)])
        way = '<way id="40"><nd ref="30"/><nd ref="31"/><nd ref="32"/><nd ref="30"/><tag k="natural" v="wetland"/><tag k="wetland" v="reedbed"/></way>'
        out, _ = self.build(OSM.replace('  <way id="10">', nodes + way + '  <way id="10">'))
        reader = Reader(MemorySource((out / 'wetlands.pmtiles').read_bytes()))
        self.assertEqual([bool(reader.get(12, 2048 + i, 2048)) for i in range(3)], [True, True, False])

    def test_districts_are_label_points_where_the_map_names_none(self):
        # four 0.01° squares side by side, each a district of its own ways, and one whose way is missing
        nodes = ''.join(f'<node id="{30 + i}" lon="{0.01 * i}" lat="-0.01"/><node id="{40 + i}" lon="{0.01 * i}" lat="-0.02"/>' for i in range(5))
        place = lambda i, lon, kind, name: f'<node id="{i}" lon="{lon}" lat="-0.015"><tag k="place" v="{kind}"/><tag k="name" v="{name}"/></node>'
        nodes += (place(60, 0.005, 'suburb', 'Kuokkala') + place(61, 0.025, 'farm', 'Harju')  # a farm's name the map doesn't draw
                  + place(62, 0.005, 'quarter', 'Mäki'))  # a place point of Mäki, but in Kuokkala
        ways = ''.join(f'<way id="{50 + i}"><nd ref="{30 + i}"/><nd ref="{31 + i}"/><nd ref="{41 + i}"/><nd ref="{40 + i}"/><nd ref="{30 + i}"/></way>' for i in range(4))
        district = lambda i, way, level, *tags: (f'<relation id="{i}"><member type="way" ref="{way}" role="outer"/><tag k="type" v="boundary"/>'
            f'<tag k="boundary" v="administrative"/><tag k="admin_level" v="{level}"/>' + ''.join(f'<tag k="{k}" v="{v}"/>' for k, v in tags) + '</relation>')
        rels = (district(300, 50, 9, ('name', 'Kuokkala')) + district(301, 51, 10, ('name', '1. kaupunginosa'), ('name:sv', '1. stadsdel'))
                + district(302, 52, 10, ('name', 'Harju'), ('name:sv', 'Ås')) + district(303, 53, 10, ('name', 'VI Mäki'))
                + district(304, 999, 10, ('name', 'Cut')))
        out, manifest = self.build(OSM.replace('  <way id="10">', nodes + ways + '  <way id="10">').replace('</osm>', rels + '</osm>'))
        self.assertEqual(manifest['datasets']['districts']['zoom'], 12)
        els = {e['id']: e for e in self.tile(out, 'districts', 12)}
        self.assertEqual(sorted(els), [302, 303])
        self.assertEqual(els[302], {'type': 'district', 'id': 302, 'lon': 0.025, 'lat': -0.015, 'level': 10, 'name': 'Harju', 'name:sv': 'Ås'})
        self.assertEqual(els[303]['name'], 'Mäki')
        measured = json.loads((out / 'measurements.json').read_bytes())['products']['districts']
        self.assertEqual({k: measured[k] for k in ('features', 'named_by_the_map', 'numbered', 'unassembled')},
                         {'features': 2, 'named_by_the_map': 1, 'numbered': 1, 'unassembled': 1})

    def test_eateries_are_a_product_of_their_own_and_an_object_is_in_one_of_the_two(self):
        node = lambda i, *tags: f'<node id="{i}" lon="{0.001 * (i - 49)}" lat="-0.005">' + ''.join(f'<tag k="{k}" v="{v}"/>' for k, v in tags) + '</node>'
        nodes = (node(50, ('amenity', 'cafe'), ('name', 'Kahvila'), ('opening_hours', 'Mo-Fr 08:00-16:00'), ('website', 'https://example.com'), ('cuisine', 'coffee_shop'), ('socket:schuko', '1'))
                 + node(51, ('amenity', 'fast_food'), ('access', 'customers')) + node(52, ('amenity', 'pub'), ('seasonal', 'summer'))
                 + node(53, ('amenity', 'restaurant'), ('access', 'private')) + node(54, ('amenity', 'cafe'), ('shop', 'bakery')) + node(55, ('amenity', 'toilets')))
        way = '<way id="60"><nd ref="1"/><nd ref="2"/><nd ref="3"/><nd ref="1"/><tag k="building" v="yes"/><tag k="amenity" v="restaurant"/></way>'
        rel = '<relation id="201"><member type="way" ref="60" role="outer"/><tag k="type" v="multipolygon"/><tag k="amenity" v="bar"/></relation>'
        cut = '<relation id="202"><member type="way" ref="999" role="outer"/><tag k="type" v="multipolygon"/><tag k="amenity" v="cafe"/></relation>'
        out, manifest = self.build(OSM.replace('  <way id="10">', nodes + way + '  <way id="10">').replace('</osm>', rel + cut + '</osm>'))
        self.assertEqual((manifest['datasets']['eateries']['zoom'], manifest['datasets']['eateries']['kinds']), (12, ['cafe', 'restaurant', 'bar']))
        self.assertFalse({'cafe', 'restaurant', 'bar'} & set(manifest['datasets']['points']['kinds']))
        els = {e['id']: e for e in self.tile(out, 'eateries', 12)}
        self.assertEqual({i: e['kind'] for i, e in els.items()}, {50: 'cafe', 51: 'restaurant', 52: 'bar', 60: 'restaurant', 201: 'bar'})  # not the private one (53)
        self.assertEqual(els[50], {'type': 'node', 'id': 50, 'kind': 'cafe', 'lon': 0.001, 'lat': -0.005, 'tags': {'name': 'Kahvila', 'opening_hours': 'Mo-Fr 08:00-16:00'}})
        self.assertEqual((els[51]['tags'], els[52]['tags']), ({'access': 'customers'}, {'seasonal': 'summer'}))
        self.assertEqual({e['id']: e['kind'] for e in self.tile(out, 'points', 12)}, {54: 'groceries', 55: 'toilets'})  # a bakery with a café is a shop, once
        inspected = {(e['type'], e['id']): e for e in self.tile(out, 'inspection', 14)}
        self.assertEqual(inspected['node', 50]['tags']['website'], 'https://example.com')
        measured = json.loads((out / 'measurements.json').read_bytes())['products']
        self.assertEqual((measured['eateries']['incomplete_left_out'], measured['points']['incomplete_left_out']), (1, 0))  # 202, cut at the extract's edge
        self.assertEqual((measured['eateries']['kinds'], measured['points']['kinds']), ({'bar': 2, 'cafe': 1, 'restaurant': 2}, {'groceries': 1, 'toilets': 1}))

    def test_fuel_keeps_the_shop_tag_only_where_mapped(self):
        for shop in ('no', 'car_parts', 'yes', None, 'convenience'):
            tags = {'amenity': 'fuel', 'opening_hours': 'Mo-Fr 08:00-20:00'}
            if shop is not None:
                tags['shop'] = shop
            kind = builder.point_kind(tags)
            point = builder.point_record({'type': 'node', 'id': 1, 'tags': tags}, kind, 0, 0)
            self.assertEqual(kind, 'groceries' if shop == 'convenience' else 'fuel')
            expected = {'opening_hours': tags['opening_hours']}
            if shop is not None and kind == 'fuel':
                expected['shop'] = shop
            self.assertEqual(point['tags'], expected)

    def test_signals_are_the_traffic_lights_without_tags(self):
        node = lambda i, *tags: f'<node id="{i}" lon="{0.001 * (i - 49)}" lat="-0.005">' + ''.join(f'<tag k="{k}" v="{v}"/>' for k, v in tags) + '</node>'
        nodes = (node(50, ('highway', 'traffic_signals'), ('traffic_signals', 'signal')) + node(51, ('highway', 'crossing'), ('crossing', 'traffic_signals'))
                 + node(52, ('highway', 'crossing'), ('crossing', 'uncontrolled')) + node(53, ('amenity', 'toilets')))
        out, manifest = self.build(OSM.replace('  <way id="10">', nodes + '  <way id="10">'))
        self.assertEqual((manifest['datasets']['signals']['zoom'], manifest['datasets']['signals']['kinds']), (12, ['traffic_signals']))
        self.assertEqual(sorted(self.tile(out, 'signals', 12), key=lambda e: e['id']),
                         [{'type': 'node', 'id': i, 'kind': 'traffic_signals', 'lon': lon, 'lat': -0.005, 'tags': {}} for i, lon in ((50, 0.001), (51, 0.002))])
        self.assertEqual([e['id'] for e in self.tile(out, 'points', 12)], [53])
        self.assertIn(50, [e['id'] for e in self.tile(out, 'inspection', 14) if e['type'] == 'node'])

    def test_points_are_places_by_kind_each_one_point_with_the_tags_its_card_reads(self):
        node = lambda i, lon, *tags: f'<node id="{i}" lon="{lon}" lat="-0.005">' + ''.join(f'<tag k="{k}" v="{v}"/>' for k, v in tags) + '</node>'
        nodes = (node(50, 0.001, ('leisure', 'firepit')) + node(51, 0.002, ('amenity', 'bbq')) + node(52, 0.003, ('natural', 'spring'), ('drinking_water', 'yes'))
                 + node(53, 0.004, ('natural', 'cave_entrance')) + node(54, 0.005, ('amenity', 'drinking_water'), ('drinking_water', 'no'))
                 + node(55, 0.006, ('amenity', 'toilets'), ('access', 'private')) + node(56, 0.007, ('amenity', 'shelter'), ('shelter_type', 'lean_to'), ('fireplace', 'yes'))
                 + node(57, 0.008, ('man_made', 'water_well')) + node(58, 0.009, ('natural', 'peak')) + node(59, 0.010, ('amenity', 'bench'), ('backrest', 'yes'))
                 + node(61, 0.011, ('shop', 'bicycle'), ('service:bicycle:pump', 'yes'), ('service:bicycle:repair', 'yes')) + node(62, 0.012, ('natural', 'tree'))
                 + node(63, 0.013, ('healthcare', 'hospital'), ('emergency', 'yes'), ('name', 'Sairaala'), ('name:de', 'Krankenhaus'), ('source', 'survey'))
                 + node(64, 0.014, ('shop', 'clothes')) + node(65, 0.015, ('amenity', 'cafe')) + node(66, 0.016, ('amenity', 'shelter'), ('shelter_type', 'public_transport'))
                 + node(67, -0.000001, ('amenity', 'toilets')))  # (rounds to 0: into the tile east of the line, where its point is)
        way = '<way id="60"><nd ref="1"/><nd ref="2"/><nd ref="3"/><nd ref="1"/><tag k="military" v="bunker"/><tag k="building" v="bunker"/></way>'
        rel = ('<relation id="201"><member type="way" ref="60" role="outer"/><tag k="type" v="multipolygon"/><tag k="tourism" v="camp_site"/></relation>'
               '<relation id="202"><member type="way" ref="999" role="outer"/><tag k="type" v="multipolygon"/><tag k="amenity" v="hospital"/></relation>'
               '<relation id="203"><member type="way" ref="60" role="outer"/><tag k="type" v="multipolygon"/><tag k="shop" v="supermarket"/><tag k="brand" v="Lähikauppa"/></relation>')
        out, manifest = self.build(OSM.replace('  <way id="10">', nodes + way + '  <way id="10">').replace('</osm>', rel + '</osm>'))
        record = manifest['datasets']['points']
        self.assertEqual((record['zoom'], record['kinds']), (12, [kind for kind, _ in builder.POINT_KINDS]))
        els = {e['id']: e for e in self.tile(out, 'points', 12)}
        # no undrinkable drinking water (54), private toilets (55), peak, tree (Polku #1577), clothes shop (the base map's), café (the eateries'), bus shelter (66)
        self.assertEqual({i: e['kind'] for i, e in els.items()},
                         {50: 'firepit', 51: 'firepit', 52: 'spring', 53: 'cave', 56: 'lean_to', 57: 'well_or_tap', 59: 'bench',
                          61: 'bike_shop', 63: 'hospital', 60: 'bunker', 201: 'campsite', 203: 'groceries', 67: 'toilets'})
        self.assertEqual(els[52]['tags'], {'drinking_water': 'yes'})
        self.assertEqual(els[61]['tags'], {'service:bicycle:pump': 'yes', 'service:bicycle:repair': 'yes'})
        self.assertEqual(els[63]['tags'], {'emergency': 'yes', 'name': 'Sairaala'})  # what its card reads; inspection keeps all
        self.assertEqual(els[59]['tags'], {})
        for i in (60, 201):  # a way and a relation: their centre, no geometry
            self.assertEqual(set(els[i]), {'type', 'id', 'kind', 'lon', 'lat', 'tags'})
        self.assertEqual((els[60]['type'], els[201]['type']), ('way', 'relation'))
        inspected = {(e['type'], e['id']): e for e in self.tile(out, 'inspection', 14)}
        self.assertEqual(inspected['node', 63]['tags']['source'], 'survey')
        self.assertEqual(inspected['relation', 203]['tags']['brand'], 'Lähikauppa')  # a place no other key makes inspectable
        measured = json.loads((out / 'measurements.json').read_bytes())['products']['points']
        self.assertEqual((measured['kinds']['firepit'], measured['incomplete_left_out']), (2, 1))  # 202 is cut at the extract's edge
        cut = cells.index(out / record['url'])[0]  # goes up in cells as every product does
        self.assertEqual((cut['zoom'], len(cut['cells'])), (12, 1))
