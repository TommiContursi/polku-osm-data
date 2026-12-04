"""Run with the pinned tools/osm_data/requirements.txt dependencies."""

import gzip
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pmtiles.reader import MemorySource, Reader, all_tiles

from tools.osm_data import builder


OSM = '''<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="Polku test">
  <node id="1" lon="-0.01" lat="-0.01"/>
  <node id="2" lon="0.06" lat="-0.01"/>
  <node id="3" lon="0.065" lat="-0.015"/>
  <way id="10"><nd ref="1"/><nd ref="2"/>
    <tag k="highway" v="path"/><tag k="name" v="Ääkköset"/>
    <tag k="custom:tag" v="keep me"/>
  </way>
  <way id="11"><nd ref="2"/><nd ref="3"/>
    <tag k="highway" v="residential_link"/>
  </way>
  <way id="12"><nd ref="1"/><nd ref="3"/>
    <tag k="highway" v="motorway"/>
  </way>
  <relation id="100">
    <member type="way" ref="10" role="forward"/>
    <member type="way" ref="11" role="backward"/>
    <member type="way" ref="999" role=""/>
    <member type="node" ref="1" role="start"/>
    <tag k="type" v="route"/><tag k="route" v="hiking"/>
    <tag k="name" v="Shared route"/>
  </relation>
  <relation id="101">
    <member type="way" ref="10" role="from"/>
    <member type="node" ref="2" role="via"/>
    <member type="way" ref="11" role="to"/>
    <tag k="type" v="restriction"/>
    <tag k="restriction" v="no_right_turn"/>
  </relation>
</osm>'''


class BuilderTests(unittest.TestCase):
    def test_sample_validation_reads_locations_without_overwriting_them(self):
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/'source.osm';source.write_text(OSM);out=Path(tmp)/'release'
            m=builder.build_dataset(source,out,self.source_info(source))
            locations={'Known road':(0.025,-0.01),'Missing road':(10,10)}
            result=builder.validate_archive(out/'ways.pmtiles',m['datasets']['ways']['tiles'],samples=locations)
            self.assertEqual(set(result),set(locations))
            self.assertEqual(result['Known road']['ways'],2)
            self.assertEqual(result['Missing road']['ways'],0)
            self.assertEqual(locations,{'Known road':(0.025,-0.01),'Missing road':(10,10)})

    def test_full_country_rejects_missing_required_sample_roads(self):
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/'source.osm'
            source.write_text(OSM.replace('<tag k="highway" v="path"/>','<tag k="highway" v="path"/><tag k="lit" v="yes"/>'))
            with patch.object(builder,'check_finland'),self.assertRaisesRegex(ValueError,'missing sample roads'):
                builder.build_dataset(source,Path(tmp)/'release',self.source_info(source),full_country=True)

    def test_supercover_keeps_segment_interiors_and_corner_neighbors(self):
        self.assertEqual(
            builder.segment_tiles((8191.5, 8192.5), (8194.5, 8192.5)),
            {(8191, 8192), (8192, 8192), (8193, 8192), (8194, 8192)},
        )
        self.assertEqual(
            builder.segment_tiles((10.5, 10.5), (12.5, 12.5)),
            {(10, 10), (11, 10), (10, 11), (11, 11),
             (12, 11), (11, 12), (12, 12)},
        )
        self.assertEqual(
            builder.segment_tiles((10, 10.25), (10, 11.75)),
            {(9, 10), (10, 10), (9, 11), (10, 11)},
        )

    def test_complete_ways_tags_and_relation_members_survive_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'source.osm'
            source.write_text(OSM, encoding='utf-8')
            out = Path(tmp) / 'release'
            builder.build_dataset(source, out, self.source_info(source))
            reader = Reader(MemorySource((out / 'ways.pmtiles').read_bytes()))
            tile = json.loads(gzip.decompress(reader.get(14, 8192, 8192)))
            self.assertEqual(tile['schema'], 1)
            way, motorway, route, restriction = tile['elements']
            self.assertEqual(motorway['tags'], {'highway': 'motorway'})  # (for speed limits, Polku#1750)
            self.assertEqual(way, {
                'type': 'way', 'id': 10, 'nodes': [1, 2],
                'geometry': [{'lon': -0.01, 'lat': -0.01},
                             {'lon': 0.06, 'lat': -0.01}],
                'tags': {'highway': 'path', 'name': 'Ääkköset',
                         'custom:tag': 'keep me'},
            })
            self.assertEqual(route['id'], 100)
            self.assertEqual(route['member_count'], 4)
            self.assertEqual(route['members'], [
                {'type': 'way', 'ref': 10, 'role': 'forward', 'index': 0},
            ])
            self.assertEqual(restriction['members'], [
                {'type': 'way', 'ref': 10, 'role': 'from', 'index': 0},
            ])
            end = json.loads(gzip.decompress(reader.get(14, 8194, 8192)))
            self.assertEqual([e['id'] for e in end['elements']], [10, 11, 12, 100, 101])
            self.assertEqual(end['elements'][1]['nodes'][0], way['nodes'][1])
            self.assertEqual(end['elements'][3]['members'][1],
                             {'type': 'way', 'ref': 11, 'role': 'backward', 'index': 1})
            self.assertEqual(len(list(all_tiles(MemorySource(
                (out / 'ways.pmtiles').read_bytes())))), 4)
            manifest = json.loads((out / 'manifest.json').read_text())
            self.assertEqual(manifest['source'], self.source_info(source))
            self.assertEqual(manifest['datasets']['ways']['tiles'], 4)
            self.assertEqual(manifest['datasets']['ways']['sha256'],
                             hashlib.sha256((out / 'ways.pmtiles').read_bytes()).hexdigest())
            self.assertIn('OpenStreetMap', (out / 'LICENSE.txt').read_text())

    def test_archive_is_deterministic_and_existing_release_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'source.osm'
            source.write_text(OSM, encoding='utf-8')
            one, two = Path(tmp) / 'one', Path(tmp) / 'two'
            builder.build_dataset(source, one, self.source_info(source))
            builder.build_dataset(source, two, self.source_info(source))
            self.assertEqual((one / 'ways.pmtiles').read_bytes(),
                             (two / 'ways.pmtiles').read_bytes())
            before = (one / 'ways.pmtiles').read_bytes()
            with self.assertRaises(FileExistsError):
                builder.build_dataset(source, one, self.source_info(source))
            self.assertEqual((one / 'ways.pmtiles').read_bytes(), before)

    def test_lighting_keeps_highways_outside_ways_and_original_values_and_changes_release_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'source.osm'
            # (a raceway: a highway the ways leave out, so a lighting-only change leaves ways.pmtiles as it was)
            original = OSM.replace('<tag k="highway" v="motorway"/>',
                                   '<tag k="highway" v="raceway"/><tag k="lit" v="automatic"/>')
            source.write_text(original)
            info = self.source_info(source)
            one, two, changed = [Path(tmp) / p for p in ('one', 'two', 'changed')]
            a = builder.build_dataset(source, one, info)
            b = builder.build_dataset(source, two, info)
            self.assertEqual(a['release'], b['release'])
            self.assertEqual((one / 'lit.pmtiles').read_bytes(), (two / 'lit.pmtiles').read_bytes())
            reader = Reader(MemorySource((one / 'lit.pmtiles').read_bytes()))
            self.assertEqual(reader.header()['min_zoom'], 13)
            self.assertEqual(reader.header()['max_zoom'], 13)
            tiles = [json.loads(gzip.decompress(data)) for _, data in all_tiles(MemorySource((one / 'lit.pmtiles').read_bytes()))]
            way = tiles[0]['elements'][0]
            self.assertEqual(way['id'], 12)
            self.assertEqual(way['nodes'], [1, 3])
            self.assertEqual(way['tags'], {'highway': 'raceway', 'lit': 'automatic'})
            self.assertEqual(a['datasets']['lit']['zoom'], 13)
            self.assertEqual(json.loads((one / 'measurements.json').read_bytes())['ways'], 2)
            source.write_text(original.replace('v="automatic"', 'v="no"'))
            c = builder.build_dataset(source, changed, info)
            self.assertEqual((one / 'ways.pmtiles').read_bytes(), (changed / 'ways.pmtiles').read_bytes())
            self.assertNotEqual(a['release'], c['release'], 'lighting-only changes need a new immutable release')

    def test_missing_geometry_refuses_release_and_cleans_staging(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'source.osm'
            source.write_text(OSM.replace('<nd ref="2"/>', '<nd ref="9999"/>', 1))
            out = Path(tmp) / 'release'
            with self.assertRaisesRegex(ValueError, 'geometry'):
                builder.build_dataset(source, out, self.source_info(source))
            self.assertFalse(out.exists())
            self.assertEqual([p.name for p in Path(tmp).iterdir()], ['source.osm'])

    def test_checksum_mismatch_stops_before_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'source.osm'
            source.write_text(OSM)
            checksum = Path(tmp) / 'source.md5'
            checksum.write_text('0' * 32 + '  source.osm\n')
            out = Path(tmp) / 'release'
            with self.assertRaisesRegex(ValueError, 'MD5'):
                builder.build_release(source, out, checksum)
            self.assertFalse(out.exists())

    def test_nls_surface_estimates_go_beside_still_silent_unchanged_ways(self):
        from tools.osm_data import nls_surface
        osm = OSM.replace('</osm>', '''  <way id="13"><nd ref="1"/><nd ref="3"/><tag k="highway" v="residential"/></way>
  <way id="14"><nd ref="2"/><nd ref="3"/><tag k="highway" v="track"/><tag k="surface" v="gravel"/></way>
  <way id="15"><nd ref="1"/><nd ref="2"/><tag k="highway" v="service"/></way>
  <way id="16"><nd ref="1"/><nd ref="3"/><tag k="highway" v="unclassified"/></way>
</osm>''')
        credit = '© Maanmittauslaitos, National Land Survey of Finland, CC BY 4.0; polku-mml fixture'
        at = {1: (-0.01, -0.01), 2: (0.06, -0.01), 3: (0.065, -0.015)}
        nodes = lambda *refs: nls_surface.node_hash((r, *at[r]) for r in refs)
        rows = [(13, nodes(1, 3), 'unpaved'), (14, nodes(2, 3), 'paved'),
                (15, nodes(2, 1), 'paved'),  # 14 has a surface, 15's nodes have changed
                (16, nls_surface.node_hash([(1, -0.01, -0.01), (3, 0.065, -0.016)]), 'paved')]  # 16's node 3 has moved
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'source.osm'
            source.write_text(osm)
            sidecar = Path(tmp) / 'nls-surface.tsv.gz'
            sidecar.write_bytes(gzip.compress((f'{nls_surface.FORMAT}\n# {credit}\nway\tnodes\tsurface\n' +
                                               ''.join(f'{w}\t{h}\t{v}\n' for w, h, v in rows)).encode()))
            out = Path(tmp) / 'release'
            m = builder.build_dataset(source, out, self.source_info(source), nls_surface=sidecar)
            d = m['datasets']['nls']
            self.assertEqual((d['zoom'], d['features'], d['attribution'], d['license']), (12, 1, credit, builder.NLS_LICENSE))
            archive = (out / 'nls.pmtiles').read_bytes()
            self.assertEqual(Reader(MemorySource(archive)).metadata()['attribution'], credit)
            elements = {json.dumps(e, sort_keys=True) for _, data in all_tiles(MemorySource(archive))
                        for e in json.loads(gzip.decompress(data))['elements']}
            self.assertEqual(elements, {json.dumps({'type': 'nls', 'id': 13, 'surface': 'unpaved'}, sort_keys=True)})
            ways = [e for _, data in all_tiles(MemorySource((out / 'ways.pmtiles').read_bytes()))
                    for e in json.loads(gzip.decompress(data))['elements'] if e['id'] == 13]
            self.assertTrue(ways and all(w['tags'] == {'highway': 'residential'} for w in ways), 'the OSM way stays as OSM has it')
            measured = json.loads((out / 'measurements.json').read_bytes())['products']['nls']
            self.assertEqual((measured['sidecar_rows'], measured['stale']), (4, 2))
            self.assertIn(credit, (out / 'LICENSE.txt').read_text())
            for name, body in [('missing', None), ('broken', b'not a sidecar')]:
                with self.subTest(sidecar=name):
                    path = Path(tmp) / name
                    if body:
                        path.write_bytes(body)
                    m = builder.build_dataset(source, Path(tmp) / f'release-{name}', self.source_info(source), nls_surface=path)
                    self.assertNotIn('nls', m['datasets'])
                    self.assertFalse((Path(tmp) / f'release-{name}' / 'nls.pmtiles').exists())
            with self.assertRaisesRegex(ValueError, 'Finland only'):
                builder.build_dataset(source, Path(tmp) / 'sweden', self.source_info(source), country='sweden', nls_surface=sidecar)

    @staticmethod
    def source_info(source):
        return {
            'url': 'https://download.geofabrik.de/europe/finland-latest.osm.pbf',
            'timestamp': '2026-11-01T01:00:00Z',
            'sha256': hashlib.sha256(source.read_bytes()).hexdigest(),
            'bytes': source.stat().st_size,
        }


if __name__ == '__main__':
    unittest.main()
