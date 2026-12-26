"""Assemble four independently built country archives without concatenating duplicate OSM objects."""
import argparse
from datetime import datetime, timezone
import hashlib
import heapq
import json
import os
from pathlib import Path
import tempfile
import time

from tools.osm_data.builder import COUNTRIES, PRODUCT_ZOOMS, LICENSE_TEXT, nls_license, beside, file_record, json_bytes, identity_rows, source_kind
from tools.osm_data.publish import local_release, validate
from tools.osm_data.geometry_source import load_inputs, input_receipt
from tools.osm_data import landtiles, littiles, trailtiles
from pmtiles.reader import Reader, MmapSource
from pmtiles.tile import Compression, TileType



def bundle(releases, output, *, geometry=None, terrain=None):
    started=time.monotonic()
    output=Path(output)
    if output.exists():raise FileExistsError(output)
    inputs={};kinds=set()
    for path in map(Path,releases):
        _,m=local_release(path)
        country=m.get('country')
        if country not in COUNTRIES:raise ValueError('Unsupported country')
        if country in inputs:raise ValueError('Duplicate country')
        kinds.add(source_kind(m['source'],country))
        # Finland's NLS surface estimates are there only when the build had a sidecar (builder.py, Polku #1799)
        if set(m['datasets'])-({'nls'} if country=='finland' else set())!={'ways','lit',*PRODUCT_ZOOMS}:raise ValueError('Country product set is incomplete')
        inputs[country]=(path,m)
    if set(inputs)!=set(COUNTRIES):raise ValueError('Exactly the four supported countries are required')
    stamps={m['source']['timestamp'] for _,m in inputs.values()}
    if len(stamps)!=1:raise ValueError('Country source timestamps differ; build one consistent OSM epoch')
    if len(kinds)!=1:raise ValueError('Countries come from different sources; build one consistent OSM epoch')
    stamp=next(iter(stamps))
    if not datetime.fromisoformat(stamp.replace('Z','+00:00')).tzinfo:raise ValueError('Invalid source timestamp')
    shared = None
    if geometry is not None:
        geo_root = Path(geometry)
        _,geo = local_release(geo_root)
        expected_inputs = load_inputs([p for p,_ in inputs.values()])
        expected_coverage = {'type':'GeometryCollection','geometries':[inputs[c][1]['coverage'] for c in COUNTRIES]}
        d = geo.get('datasets',{}).get('geometry',{})
        # Geofabrik's Europe export, or the mirror's byte-identical copy of it: either serves either country source
        source_kind(geo['source'],'europe')
        if (set(geo.get('datasets',{}))!={'geometry'} or geo.get('inputs')!=input_receipt(expected_inputs) or
            geo['source']['timestamp']!=stamp or
            d.get('kind')!='geometry' or d.get('format')!='pmtiles-json' or d.get('schema')!=2 or d.get('zoom')!=13 or
            d.get('source')!=geo['source'] or d.get('coverage')!=expected_coverage or geo.get('coverage')!=expected_coverage or
            d.get('areas_complete') is not True or type(d.get('nearby_complete')) is not bool):
            raise ValueError('Geometry does not match the complete same-epoch country inputs')
        with (geo_root/d['url']).open('rb') as stream:
            reader = Reader(MmapSource(stream));header=reader.header();metadata=reader.metadata()
            if (header['min_zoom']!=13 or header['max_zoom']!=13 or header['tile_type']!=TileType.UNKNOWN or
                header['tile_compression']!=Compression.GZIP or header['addressed_tiles_count']!=d.get('tiles') or
                metadata.get('schema')!=2 or metadata.get('source')!=geo['source']):
                raise ValueError('Invalid geometry archive header or provenance')
        shared = geo_root,geo
    overlap={'unique':0,'duplicates':0,'pairs':{}}
    previous=None
    for key,digest,country in heapq.merge(*(identity_rows(inputs[c][0]/'identities.jsonl.gz',c) for c in COUNTRIES)):
        if previous and previous[0]==key:
            if previous[1]!=digest:raise ValueError(f'Conflicting OSM object {key[0]}/{key[1]} in {previous[2]} and {country}')
            overlap['duplicates']+=1
            pair='/'.join(sorted([previous[2],country]))
            overlap['pairs'][pair]=overlap['pairs'].get(pair,0)+1
        else:overlap['unique']+=1
        previous=(key,digest,country)
    output.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.'+output.name+'-',dir=output.parent) as tmp:
        stage=Path(tmp)/'release';stage.mkdir()
        datasets={};sources=[]
        for country in COUNTRIES:
            root,m=inputs[country]
            if not m.get('coverage'):raise ValueError('Country clipping coverage is required')
            sources.append({'country':country,**m['source']})
            for record in m['files']:
                if record['path'] in {'identities.jsonl.gz','geometry-roots.jsonl.gz','routes.jsonl.gz','LICENSE.txt',landtiles.FILE}:continue
                # Inputs and output live on one CI filesystem; links avoid a second archive-sized copy.
                os.link(root/record['path'],stage/(country+'-'+record['path']))
            for name,d in m['datasets'].items():
                key=name if country=='finland' else country+'-'+name
                datasets[key]={**d,'url':country+'-'+d['url'],'kind':name,'country':country,
                               'bounds':m['bounds'],'coverage':m['coverage'],'source':m['source']}
        if shared:
            geo_root,geo = shared
            d = geo['datasets']['geometry']
            os.link(geo_root/d['url'],stage/'geometry.pmtiles')
            os.link(geo_root/'measurements.json',stage/'geometry-measurements.json')
            datasets['geometry'] = {**d,'url':'geometry.pmtiles'}
        tiled = vector_tiles(inputs, stage, datasets, terrain)
        reference = ('\nLocal schema 2 geometry contains original fragments and containment seeds. Reference source: '+shared[1]['source']['url']+'\n') if shared else ''
        (stage/'LICENSE.txt').write_text(LICENSE_TEXT+nls_license(datasets)+'\nSources:\n'+'\n'.join(s['url'] for s in sources)+'\n'+reference)
        (stage/'measurements.json').write_bytes(json_bytes({'bundle_seconds':time.monotonic()-started,
            'overlap':overlap,**tiled,'archive_bytes':sum(d['bytes'] for d in datasets.values()),
            'countries':{c:json.loads((p/'measurements.json').read_bytes()) if (p/'measurements.json').exists() else {} for c,(p,_) in inputs.items()}})+b'\n')
        finland=inputs['finland'][1]
        digest=hashlib.sha256(json_bytes({'datasets':datasets,'sources':sources})).hexdigest()
        m={'schema':1,'release':stamp.replace('-','').replace(':','')+'-four-'+digest[:16],
           'built_at':datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00','Z'),
           'source':finland['source'],'sources':sources,'bounds':finland['bounds'],'coverage':finland['coverage'],
           'datasets':datasets,'overlap':overlap,'attribution':finland['attribution'],'license':finland['license'],
           'files':[file_record(p) for p in sorted(stage.iterdir())]}
        if shared:m['geometry_inputs']=shared[1]['inputs']
        validate(m)
        (stage/'manifest.json').write_bytes(json_bytes(m)+b'\n')
        os.rename(stage,output)
    return m


def vector_tiles(inputs, stage, datasets, terrain):
    """The four countries' trail ways, lit ways and, with the terrain copy, uphill grades as vector tiles, and the land's
    details beyond Finland: `trailtiles-<z>`, `littiles-<z>`, `uptiles-<z>` and `landtiles-<z>` beside their products:
    over the union of those countries' coverage, from the same epoch. The builds' measurements, by kind."""
    ms=[inputs[c][1] for c in COUNTRIES]
    credit=ms[0]['attribution']
    archives=lambda product:[inputs[c][0]/m['datasets'][product]['url'] for c,m in zip(COUNTRIES,ms)]
    cycleways=[m['datasets']['trails'].get('cycleways') is True for m in ms]
    abroad=[c for c in COUNTRIES if c!='finland']  # (Finland's map draws its survey's: landtiles.py)
    kinds={'trailtiles':(trailtiles.LAYER,{'cycleways':all(cycleways)},trailtiles.build(list(zip(archives('trails'),cycleways)),stage,attribution=credit)),
           'littiles':(littiles.LAYER,{},littiles.build(archives('lit'),stage,attribution=credit))}
    land=[path for c in abroad if (path:=inputs[c][0]/landtiles.FILE).exists()]
    if len(land)==len(abroad):  # (none where a country's build left them out, or is from before 2026-12-26)
        made=beside('land details',stage,'landtiles-*',lambda:landtiles.build(land,stage,attribution=credit))
        if made:kinds['landtiles']=(landtiles.LAYER,{},made)
    if terrain:
        from tools.osm_data import uphill  # (numpy and rasterio are needed only here)
        kinds['uptiles']=(uphill.LAYER,{},uphill.build(archives('trails'),stage,attribution=credit,terrain=terrain))
    polygons=lambda c:[c['coordinates']] if c['type']=='Polygon' else c['coordinates']
    covers=lambda countries:{'type':'MultiPolygon','coordinates':[p for c in countries for p in polygons(inputs[c][1]['coverage'])]}
    parts=[inputs[c][0]/'routes.jsonl.gz' for c in COUNTRIES]
    took={}
    if all(p.exists() for p in parts):  # (a country built before them has none)
        since=time.monotonic()
        from tools.osm_data import routes  # (shapely, and numpy for the climbs, only here)
        name=stage/'routes.pmtiles'
        found=beside('marked routes',stage,name.name,lambda:routes.build(parts,name,ms[0]['source'],covers(COUNTRIES),credit,ms[0]['license'],terrain))
        if found:datasets['routes']={**found,'url':name.name,**{k:v for k,v in file_record(name).items() if k!='path'}}
        took={'routes':{'seconds':round(time.monotonic()-since)}}
    bounds=[min(m['bounds'][0] for m in ms),min(m['bounds'][1] for m in ms),max(m['bounds'][2] for m in ms),max(m['bounds'][3] for m in ms)]
    for kind,(layer,more,(counts,_)) in kinds.items():
        for z,(name,tiles) in counts.items():
            record=file_record(stage/name)
            datasets[name.removesuffix('.pmtiles')]={'url':name,'bytes':record['bytes'],'sha256':record['sha256'],'format':'pmtiles-mvt',
                'schema':1,'zoom':z,'tiles':tiles,'kind':kind,'layer':layer,'coverage':covers(abroad if kind=='landtiles' else COUNTRIES),**more,'bounds':bounds,'source':ms[0]['source']}
    return {**{kind:measured for kind,(_,_,(_,measured)) in kinds.items()},**took}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output',type=Path)
    parser.add_argument('releases',nargs=4,type=Path)
    parser.add_argument('--geometry',type=Path,help='same-epoch verified shared geometry release')
    parser.add_argument('--terrain',help="the terrain copy's current.json, for the uphill grades (uphill.py): none without it")
    args=parser.parse_args()
    m=bundle(args.releases,args.output,geometry=args.geometry,terrain=args.terrain)
    print(json.dumps({'release':m['release'],'overlap':m['overlap'],'datasets':{k:{'bytes':d['bytes'],'country':d.get('country')} for k,d in m['datasets'].items()}},indent=2))


if __name__=='__main__':main()
