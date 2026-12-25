"""Temporary (Polku #1330): the land details' bytes, whole and a kind at a time, each country."""
import collections, gzip, json, sys, tempfile
from pathlib import Path
from tools.osm_data import landtiles, trailtiles

names = ('sweden', 'norway', 'estonia')
paths = [Path(sys.argv[1]) / f'osm-{c}-land' / landtiles.FILE for c in names]
finland = landtiles.Border()
out = Path(sys.argv[2]); out.mkdir()
counts, measured = landtiles.build(paths, out, attribution='© OpenStreetMap contributors')
print('ALL', json.dumps(measured))
for name, path in zip(names, paths):
    groups = collections.defaultdict(list)
    for f in landtiles.land([path], finland):
        p = f['properties']
        groups['name' if p.get('name') and f['geometry']['type'] == 'Point' and p['kind'] not in ('pylon', 'mast', 'tower', 'turbine') else p['kind']].append(f)
    everything = [f for g in groups.values() for f in g]
    for kind, some in [('*', everything), ('* but wetland areas', [f for f in everything if not (f['properties']['kind'] == 'wetland' and f['geometry']['type'] != 'Point')]), *sorted(groups.items())]:
        with tempfile.TemporaryDirectory() as tmp:
            _, m = trailtiles.tile(some, tmp, 'x', 'land', landtiles.ZOOMS, ['--preserve-input-order'], attribution='x')
        print(name, kind, len(some), ' '.join(f"z{z}:{s['tiles']}t/{s['bytes']}b/p50={s['p50']}/p99={s['p99']}/max={s['max']}" for z, s in m['tile_gzip_bytes'].items()), flush=True)
    print(name, 'names by kind', dict(collections.Counter(f['properties']['kind'] for f in groups['name']).most_common(30)))
