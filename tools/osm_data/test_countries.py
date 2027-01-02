"""Country assembly must prove object consistency rather than concatenate overlapping extracts."""
import gzip
import hashlib
import importlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from tools.osm_data import builder, landtiles
from tools.osm_data.test_builder import OSM
from tools.osm_data.test_trailtiles import trails_archive, way

COUNTRIES = ['finland','sweden','norway','estonia']
COVERAGE = {'type':'Polygon','coordinates':[[[-1,-1],[1,-1],[1,1],[-1,1],[-1,-1]]]}

class CountryTests(unittest.TestCase):
    def test_builder_records_original_object_digests_for_cross_country_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            src=Path(tmp)/'source.osm';src.write_text(OSM);out=Path(tmp)/'release'
            info={'url':builder.SOURCE_URL,'timestamp':'2026-11-01T00:00:00Z','sha256':'a'*64,'bytes':src.stat().st_size}
            builder.build_dataset(src,out,info)
            self.assertTrue((out/'identities.jsonl.gz').exists(),'overlap validation requires original object identities')
            rows=[json.loads(s) for s in gzip.decompress((out/'identities.jsonl.gz').read_bytes()).splitlines()]
            self.assertEqual([(r[0],r[1]) for r in rows],[('relation',100),('relation',101),('way',10),('way',11),('way',12)])

    def test_poly_coverage_retains_holes_and_disconnected_regions(self):
        self.assertTrue(hasattr(builder,'parse_poly'),'country clipping polygon parser is required')
        poly='none\n1\n0 0\n4 0\n4 4\n0 4\n0 0\nEND\n2\n10 10\n12 10\n12 12\n10 12\n10 10\nEND\n!hole\n1 1\n2 1\n2 2\n1 2\n1 1\nEND\nEND\n'
        result=builder.parse_poly(poly)
        self.assertEqual(result['type'],'MultiPolygon')
        self.assertEqual(len(result['coordinates'][0]),2)
        self.assertEqual(len(result['coordinates'][1]),1)
        with self.assertRaises(ValueError):builder.parse_poly('none\n1\nnan 2\nEND\nEND')

    def inputs(self,root,*,conflict=False,mixed=False,mirror=False,mixed_source=False,nls=None,marked=True):
        paths=[]
        for i,country in enumerate(COUNTRIES):
            p=root/country;p.mkdir();paths.append(p)
            files={'ways.pmtiles':b'fixture archive', 'LICENSE.txt':b'OpenStreetMap ODbL',
                   'identities.jsonl.gz':gzip.compress(json.dumps(['way',10,('b' if conflict and i==1 else 'a')*64]).encode()+b'\n',mtime=0)}
            zooms={'ways':14,'lit':13,'trails':13,'winter':12,'hazards':11,'barriers':11,'places':12,'inspection':14,'wetlands':12,'points':12,'eateries':12,'signals':12,'districts':12}
            if nls==country:zooms['nls']=12
            files['trails.pmtiles']=trails_archive()  # (the bundle makes the trail tiles from it)
            files['lit.pmtiles']=trails_archive([way(7,{'highway':'footway','lit':'yes'},[[0.09,0.10],[0.11,0.10]])])  # (and the lit tiles)
            if country!='finland':  # (and the land's details beyond Finland)
                files[landtiles.FILE]=gzip.compress(json.dumps(['node',i,[landtiles.feature('Point',[0.1,0.1],{'kind':'mast'},14)]]).encode())
            if marked:  # (and the marked routes: one over the border, a way of it in each country)
                files['routes.jsonl.gz']=gzip.compress(b'\n'.join(json.dumps(r).encode() for r in (
                    ['r',5,{'route':'hiking','name':'Border'},[['w',20+j,''] for j in range(4)]],['w',20+i,{'highway':'path'},[[1000000+i*10000,1000000],[1010000+i*10000,1000000]]])))
            for name in zooms:
                files.setdefault(name+'.pmtiles',('fixture '+name).encode())
            records=[]
            for name,body in files.items():
                (p/name).write_bytes(body);records.append({'path':name,'bytes':len(body),'sha256':hashlib.sha256(body).hexdigest()})
            archive=records[0]
            source={'url':f'https://download.geofabrik.de/europe/{country}-latest.osm.pbf'}
            if mirror or (mixed_source and i==1):
                source={'url':builder.MIRROR+'europe-latest.osm.pbf',
                        'clipped':{'with':'osmium 1.16.0 extract --strategy complete_ways'}}
            manifest={'schema':1,'country':country,'release':country+'-fixture','source':{**source,'timestamp':'2026-11-0'+('2' if mixed and i==1 else '1')+'T00:00:00Z','sha256':str(i)*64,'bytes':100},'bounds':[-1,-1,1,1],'coverage':COVERAGE,'files':records,'attribution':'© OpenStreetMap contributors','license':builder.LICENSE,'datasets':{name:{'format':'pmtiles-json','schema':1,'zoom':z,'url':name+'.pmtiles','bytes':len(files[name+'.pmtiles']),'sha256':hashlib.sha256(files[name+'.pmtiles']).hexdigest()} for name,z in zooms.items()}}
            if nls==country:manifest['datasets']['nls'].update(attribution='© NLS fixture',license=builder.NLS_LICENSE)
            manifest['datasets']['points']['kinds']=['spring','toilets'][:i+1]  # (each country's own, Polku #121)
            (p/'manifest.json').write_text(json.dumps(manifest))
        return paths

    def module(self):
        self.assertIsNotNone(importlib.util.find_spec('tools.osm_data.bundle'),'country bundle implementation is required')
        return importlib.import_module('tools.osm_data.bundle')

    def test_bundle_keeps_legacy_finland_keys_and_country_provenance(self):
        module=self.module()
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);paths=self.inputs(root);out=root/'bundle'
            m=module.bundle(paths,out)
            self.assertEqual(m['datasets']['ways']['country'],'finland')
            self.assertEqual(m['datasets']['sweden-ways']['kind'],'ways')
            self.assertEqual(m['datasets']['sweden-ways']['coverage'],COVERAGE)
            self.assertEqual(len(m['sources']),4)
            self.assertEqual(m['overlap']['duplicates'],3)
            tiles=m['datasets']['trailtiles-14']
            self.assertEqual((tiles['kind'],tiles['zoom'],tiles['format'],tiles['source'],tiles['coverage']['coordinates']),
                             ('trailtiles',14,'pmtiles-mvt',m['source'],[COVERAGE['coordinates']]*4),'one tileset over the four countries')
            lit=m['datasets']['littiles-13']
            self.assertEqual((lit['kind'],lit['layer'],lit['coverage'],lit['source']),('littiles','lit',tiles['coverage'],m['source']))
            land=m['datasets']['landtiles-14']
            self.assertEqual((land['kind'],land['layer'],land['coverage']['coordinates']),('landtiles','land',[COVERAGE['coordinates']]*3),'none in Finland')
            marked=m['datasets']['routes']
            self.assertEqual((marked['kind'],marked['format'],marked['zoom'],marked['tiles'],marked['source']),('routes','pmtiles-json',10,1,m['source']),'one archive, a route over the borders in it once')
            self.assertFalse(any(d.get('kind')=='uptiles' for d in m['datasets'].values()),'no uphill grades without the terrain copy')
            self.assertEqual(tiles['cycleways'],all(m['datasets'][f'{c}trails'].get('cycleways') is True for c in ['','sweden-','norway-','estonia-']))
            self.assertEqual(json.loads((out/'measurements.json').read_bytes())['trailtiles']['ways'],5,'a way in two countries is drawn once')
            self.assertEqual(module.bundle(paths,root/'second-bundle')['release'],m['release'],'assembly timing does not change immutable data identity')
            self.assertFalse(any(f['path'].endswith('jsonl.gz') for f in m['files']),'identity reports are build evidence, not browser downloads')
            from tools.osm_data.publish import local_release,current,validate
            local_release(out);validate(current(m),pointed=True)
            self.assertEqual([current(m)['datasets'][k+'points']['kinds'] for k in ('','sweden-')],[['spring'],['spring','toilets']],'each country keeps its kinds of place')

    def test_country_builds_from_before_the_land_details_bundle_without_them(self):
        module=self.module()
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);paths=self.inputs(root)
            def drop(p):
                (p/landtiles.FILE).unlink();m=json.loads((p/'manifest.json').read_text())
                m['files']=[f for f in m['files'] if f['path']!=landtiles.FILE];(p/'manifest.json').write_text(json.dumps(m))
            for out,gone in (('one gone',paths[1:2]),('none',paths[2:])):
                for p in gone:drop(p)
                self.assertFalse(any(d.get('kind')=='landtiles' for d in module.bundle(paths,root/out)['datasets'].values()),out)

    def test_a_new_product_that_fails_is_left_out_and_the_release_is_whole(self):
        module=self.module()
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);paths=self.inputs(root)
            whole=module.bundle(paths,root/'whole')
            def half(land,stage,**more):
                (stage/'landtiles-11.pmtiles').write_bytes(b'half');raise OSError('tippecanoe was killed')
            from tools.osm_data import routes
            from tools.osm_data.publish import current,local_release,validate
            with patch.object(module.landtiles,'build',half),patch.object(routes,'build',side_effect=OSError('HTTP 429')):m=module.bundle(paths,root/'without')
            self.assertEqual(set(whole['datasets'])-set(m['datasets']),{'landtiles-14','routes'})
            self.assertFalse(any(f['path'].startswith(('landtiles','routes')) for f in m['files']))
            local_release(root/'without');validate(current(m),pointed=True)

    def test_a_country_whose_new_product_fails_builds_the_rest(self):
        with tempfile.TemporaryDirectory() as tmp:
            src=Path(tmp)/'source.osm';src.write_text(OSM);out=Path(tmp)/'sweden'
            info={'url':builder.SOURCE_URL.replace('finland','sweden'),'timestamp':'2026-11-01T00:00:00Z','sha256':'a'*64,'bytes':src.stat().st_size}
            def half(source,output):
                Path(output).write_bytes(b'half');raise ValueError('an outline that crosses itself')
            with patch.object(landtiles,'extract',half):m=builder.build_dataset(src,out,info,country='sweden',coverage=COVERAGE)
            self.assertIn('ways',m['datasets'])
            self.assertNotIn(landtiles.FILE,{f['path'] for f in m['files']})
            self.assertFalse((out/landtiles.FILE).exists())

    def test_only_finland_may_bring_nls_surface_estimates(self):
        module=self.module()
        geometry=importlib.import_module('tools.osm_data.geometry_source')
        from tools.osm_data.test_geometry_source import GeometrySourceTests
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/'fi';root.mkdir();paths=self.inputs(root,nls='finland')
            m=module.bundle(paths,root/'bundle')
            self.assertEqual((m['datasets']['nls']['country'],m['datasets']['nls']['url']),('finland','finland-nls.pmtiles'))
            self.assertNotIn('sweden-nls',m['datasets'])
            self.assertIn('finland-nls.pmtiles: paved or unpaved estimated from © NLS fixture',(root/'bundle'/'LICENSE.txt').read_text())
            for name in ('geo-fi','geo-se','se'):(Path(tmp)/name).mkdir()
            geometry.load_inputs(GeometrySourceTests().inputs(Path(tmp)/'geo-fi',nls='finland'))
            paths=self.inputs(Path(tmp)/'se',nls='sweden')
            with self.assertRaisesRegex(ValueError,'incomplete'):module.bundle(paths,Path(tmp)/'se'/'bundle')
            with self.assertRaisesRegex(ValueError,'Incomplete'):geometry.load_inputs(GeometrySourceTests().inputs(Path(tmp)/'geo-se',nls='sweden'))

    def test_conflicting_ids_or_mixed_epochs_cannot_be_promoted(self):
        module=self.module()
        for mode in ['conflict','mixed']:
            with self.subTest(mode=mode),tempfile.TemporaryDirectory() as tmp:
                root=Path(tmp);paths=self.inputs(root,**{mode:True});out=root/'bundle'
                with self.assertRaisesRegex(ValueError,'Conflicting|timestamp'):module.bundle(paths,out)
                self.assertFalse(out.exists())

    def test_missing_country_cannot_advertise_four_country_coverage(self):
        module=self.module()
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);paths=self.inputs(root)
            with self.assertRaisesRegex(ValueError,'four|countries'):module.bundle(paths[:3],root/'bundle')

    def test_countries_clipped_from_the_mirror_name_that_source(self):
        """When Geofabrik refuses the runners, the countries come from the mirror's Europe export, clipped here (#1)."""
        module=self.module()
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);paths=self.inputs(root,mirror=True)
            m=module.bundle(paths,root/'bundle')
            self.assertEqual(m['sources'][0]['url'],builder.MIRROR+'europe-latest.osm.pbf')
            self.assertEqual(m['sources'][0]['clipped']['with'],'osmium 1.16.0 extract --strategy complete_ways')
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);paths=self.inputs(root,mixed_source=True);out=root/'bundle'
            with self.assertRaisesRegex(ValueError,'different sources'):module.bundle(paths,out)
            self.assertFalse(out.exists())

    def test_source_names_either_geofabrik_or_the_mirror_clipped_here(self):
        clipped={'with':'osmium 1.16.0 extract --strategy complete_ways'}
        mirror=builder.MIRROR+'europe-261122.osm.pbf'
        for url,country,extra,expected in [
            ('https://download.geofabrik.de/europe/finland-261122.osm.pbf','finland',{},'geofabrik'),
            ('https://download.geofabrik.de/europe-261122.osm.pbf','europe',{},'geofabrik'),
            (mirror,'finland',{'clipped':clipped},'mirror'),
            (mirror,'europe',{},'mirror'),
            (mirror,'finland',{},None),
            (mirror,'finland',{'clipped':{'with':''}},None),
            (mirror,'finland',{'clipped':{**clipped,'polygon':'data/finland.poly'}},None),
            (mirror,'europe',{'clipped':clipped},None),
            ('https://download.geofabrik.de/europe/finland-261122.osm.pbf','finland',{'clipped':clipped},None),
            ('https://example.com/europe-261122.osm.pbf','europe',{},None),
            (builder.MIRROR+'europe-26112.osm.pbf','europe',{},None)]:
            with self.subTest(url=url,country=country,clipped=bool(extra)):
                info={'url':url,**extra}
                if expected is None:
                    with self.assertRaisesRegex(ValueError,'Mislabeled'):builder.source_kind(info,country)
                else:
                    self.assertEqual(builder.source_kind(info,country),expected)

    def test_checked_in_clipping_polygons_are_geofabrik_s(self):
        """Every build clips and declares its extent with these, so none waits on Geofabrik for them (#1)."""
        # Geofabrik's polygons as of 2026-11-23; Estonia's is the one the 2026-11-19 build recorded
        expected={'finland':'c7d7dce360d2ef3d9b78658b76647410ca59219d6eaa85fa111c638655d8c4e8',
                  'sweden':'e43c9b349c79aefc5b561dea6f591118cf78a2e890945fa27f5122d03417d3d1',
                  'norway':'bf08b7f9f070e62d1b64b8950c05dbefaa77bba7c0637394acecb4a959d493b4',
                  'estonia':'b3b3cd600b60c5321b1fd2090ecd3266f7a9002e5ec3f3ff9281b9759d71d6ca'}
        for country in COUNTRIES:
            with self.subTest(country=country):
                body=(Path(__file__).resolve().parents[2]/f'data/{country}.poly').read_bytes()
                self.assertEqual(hashlib.sha256(body).hexdigest(),expected[country])
                builder.parse_poly(body.decode())

    def test_missing_product_or_mislabeled_source_cannot_claim_complete_coverage(self):
        module=self.module()
        for mode in ['product','source']:
            with self.subTest(mode=mode),tempfile.TemporaryDirectory() as tmp:
                root=Path(tmp);paths=self.inputs(root)
                file=paths[1]/'manifest.json';m=json.loads(file.read_text())
                if mode=='product':del m['datasets']['winter']
                else:m['source']['url']='https://download.geofabrik.de/europe/finland-latest.osm.pbf'
                file.write_text(json.dumps(m))
                with self.assertRaisesRegex(ValueError,'product|source'):module.bundle(paths,root/'bundle')

    def test_original_geometry_changes_are_visible_in_overlap_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);rows=[]
            for i,text in enumerate([OSM,OSM.replace('lon="0.06"','lon="0.061"')]):
                src=root/f'source-{i}.osm';src.write_text(text);out=root/f'release-{i}'
                info={'url':builder.SOURCE_URL,'timestamp':'2026-11-01T00:00:00Z','sha256':'a'*64,'bytes':src.stat().st_size}
                builder.build_dataset(src,out,info)
                rows.append({(k,ref):digest for k,ref,digest in map(json.loads,gzip.decompress((out/'identities.jsonl.gz').read_bytes()).splitlines())})
            self.assertNotEqual(rows[0]['way',10],rows[1]['way',10])
            self.assertEqual(rows[0]['relation',100],rows[1]['relation',100],'unchanged original memberships do not change with an unrelated encoding/source digest')

    def test_archive_zoom_must_match_the_declared_product(self):
        with tempfile.TemporaryDirectory() as tmp:
            src=Path(tmp)/'source.osm';src.write_text(OSM);out=Path(tmp)/'release'
            info={'url':builder.SOURCE_URL,'timestamp':'2026-11-01T00:00:00Z','sha256':'a'*64,'bytes':src.stat().st_size}
            builder.build_dataset(src,out,info)
            with self.assertRaisesRegex(ValueError,'header'):
                builder.validate_archive(out/'ways.pmtiles',4,zoom=13)
