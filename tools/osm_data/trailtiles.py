"""The trails products' ways as vector tiles for Polku's map (Polku #1828): one layer, `trails`, zooms 10-14, made by
tippecanoe from the four countries' ways once each, as one archive a zoom (`trailtiles-<z>.pmtiles`), so the upload cuts
each into cells. Each way carries only what Polku's style and hover read; the rest stays in the trails product."""

import gzip
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time

from pmtiles.reader import MmapSource, Reader, all_tiles
from pmtiles.tile import Compression, TileType, zxy_to_tileid
from pmtiles.writer import Writer

from tools.osm_data.publish import require

ZOOMS = range(10, 15)
LAYER = 'trails'
MAX_TILE = 2 * 1024**2  # gzip bytes: a tile above it fails the build rather than lose ways
# Tracks from zoom 10; paths, cycle paths and the rest from 10 too, thinned there by length so a forest keeps its paths
# and a town loses its short pieces (the long from 10, the shorter from 11, the shortest and steps from 12); fences,
# walls and tree rows at 14 only, as Polku's style draws them
TRACK_ZOOM, WAY_ZOOM, FENCE_ZOOM = 10, 12, 14
EARLY = [(300, 10), (100, 11)]  # metres a way needs to be in from that zoom
TIPPECANOE = ['-r1', '--no-feature-limit', '--no-tile-size-limit',  # every way at every zoom it's given
              '--simplify-only-low-zooms',  # the last zoom keeps every node: the map overzooms it to 18
              '--no-progress-indicator', '--quiet', '--force']

# Polku's js/trails.js, wayFeature() and fenceFeature(): the same properties from the same tags
VIS = {'excellent': 0, 'good': 0, 'intermediate': 1, 'medium': 1, 'moderate': 1, 'bad': 2, 'poor': 2, 'low': 2,
       'horrible': 3, 'very_bad': 3, 'no': 3}
HALO_W = [0.62, 1, 1.32, 1.6]
CENTRE_W = [0.8, 1, 1.35, 1.6]
FENCE = {'city_wall': 'wall', 'retaining_wall': 'retaining'}


def metres(value):
    """Metres from "0.5", "0,5", "50 cm", "1 m", "0.3-0.5" (the first number), else None."""
    if value is None:
        return None
    s = str(value).replace(',', '.', 1)
    found = re.search(r'\d+(\.\d+)?', s)
    if not found:
        return None
    x = float(found[0])
    return x / 100 if 'cm' in s else x / 1000 if 'mm' in s else x / 100 if x > 15 else x


def width_class(tags):
    m = metres(tags.get('width'))
    return 1 if m is None else 0 if m < 0.6 else 1 if m < 0.9 else 2 if m < 1.8 else 3


def mtb_class(value):
    raw = '' if value is None else str(value)
    return '0-' if raw == '0-' else int(raw[0]) if re.fullmatch(r'[0-6][+-]?', raw) else -1


def length(coords):
    """Metres along the line, on a sphere's local flat approximation (as Polku's geo.js dist())."""
    out = 0
    for (x1, y1), (x2, y2) in zip(coords, coords[1:]):
        k = math.cos(math.radians((y1 + y2) / 2))
        out += 6371008.8 * math.radians(math.hypot((x2 - x1) * k, y2 - y1))
    return out


def way_zoom(highway, coords):
    if highway == 'track':
        return TRACK_ZOOM
    if highway != 'steps':
        metres = length(coords)
        for least, z in EARLY:
            if metres >= least:
                return z
    return WAY_ZOOM


def way_properties(way_id, t, every_cycleway):
    yes = lambda k: t.get(k) is not None and t[k] != 'no'
    o = str(t.get('obstacle') or '').lower()
    w = width_class(t)
    h = t['highway']
    track = h == 'track'
    p = {'class': 'track' if track else 'path', 'subclass': h, 'mtb_scale': t.get('mtb:scale'), 'sac': t.get('sac_scale'), 'surface': t.get('surface'),
         'bicycle': t.get('bicycle'), 'foot': t.get('foot'), 'access': t.get('access'),
         'brunnel': 'bridge' if yes('bridge') else 'tunnel' if yes('tunnel') else None,
         'osm': way_id, 'trail': h in ('path', 'bridleway') or h in ('footway', 'steps') and t.get('mtb:scale') is not None,
         'mtb': mtb_class(t.get('mtb:scale')), 'w': w, 'vis': VIS.get(str(t.get('trail_visibility') or '').lower(), 0),
         'wf': 1 if track else HALO_W[w], 'cf': CENTRE_W[w],
         'veg': 'vegetation' in o, 'mud': t.get('surface') == 'mud' or 'mud' in o,
         'tree': re.search(r'fallen.?trees?', o) is not None, 'wayford': yes('ford'), 'boardwalk': t.get('bridge') == 'boardwalk',
         'cw': every_cycleway and h == 'cycleway', 'width': t.get('width')}
    # a flag only where it's true, a tag only where it's tagged: the style tests them with `== true` and `has`
    return {k: v for k, v in p.items() if v is not None and v is not False}


def feature(element, every_cycleway):
    """The way as a GeoJSON feature with tippecanoe's zoom range, or None for a node."""
    if element['type'] != 'way':
        return None
    t = element['tags']
    coords = [[p['lon'], p['lat']] for p in element['geometry']]
    if 'highway' in t:
        props, low = way_properties(element['id'], t, every_cycleway), way_zoom(t['highway'], coords)
    else:
        props = {'osm': element['id'], 'fence': 'treerow' if t.get('natural') == 'tree_row' else FENCE.get(t.get('barrier'), t.get('barrier'))}
        low = FENCE_ZOOM
    return {'type': 'Feature', 'id': element['id'], 'tippecanoe': {'minzoom': low},
            'geometry': {'type': 'LineString', 'coordinates': coords}, 'properties': props}


def ways(archives):
    """Each way of the trails archives ([archive path, cycleways flag]) once, as a feature, in the archives' and their
    tiles' order: a way lies whole in every z13 tile it crosses, and in each country it crosses."""
    seen = set()
    for path, every_cycleway in archives:
        with open(path, 'rb') as stream:
            for _, data in all_tiles(MmapSource(stream)):
                for e in json.loads(gzip.decompress(data))['elements']:
                    if e['type'] == 'way' and e['id'] not in seen:
                        seen.add(e['id'])
                        yield feature(e, every_cycleway)


def build(archives, output, *, attribution, tool='tippecanoe'):
    """`trailtiles-<z>.pmtiles` in the folder output, one zoom each: {z: (file name, tiles)}, and the build's
    measurements."""
    return tile(ways(archives), output, 'trailtiles', LAYER, ZOOMS, ['--preserve-input-order'], attribution=attribution, tool=tool)


def tile(features, output, name, layer, zooms, options, *, attribution, tool='tippecanoe'):
    """The features as vector tiles, one layer, `<name>-<z>.pmtiles` in the folder output: {z: (file name, tiles)}, and
    the build's measurements."""
    started = time.monotonic()
    output = Path(output)
    require(shutil.which(tool), f'{tool} is needed for the vector tiles')
    with tempfile.TemporaryDirectory(dir=output) as tmp:
        lines = Path(tmp) / 'ways.geojsonl'
        count = 0
        with open(lines, 'w') as stream:
            for f in features:
                stream.write(json.dumps(f, separators=(',', ':')) + '\n')
                count += 1
        read = time.monotonic()
        whole = Path(tmp) / 'all.pmtiles'
        if count:  # (tippecanoe fails on none, as in a small test extract)
            subprocess.run([tool, *TIPPECANOE, *options, '-l', layer, '-Z', str(zooms[0]), '-z', str(zooms[-1]),
                            '-n', f'Polku {layer}', '-A', attribution, '-o', str(whole), str(lines)], check=True)
        tiled = time.monotonic()
        counts, sizes = split(whole, output, name, layer, zooms, attribution) if count else ({}, {})
    return counts, {'ways': count, 'read_seconds': read - started, 'tippecanoe_seconds': tiled - read,
                    'seconds': time.monotonic() - started, 'tile_gzip_bytes': sizes}


def split(whole, output, name, layer, zooms, attribution):
    """The archive's zooms as one-zoom archives in output: {z: (file name, tiles)} and each zoom's tile sizes."""
    by_zoom = {z: [] for z in zooms}
    with open(whole, 'rb') as stream:
        for (z, x, y), data in all_tiles(MmapSource(stream)):
            require(len(data) <= MAX_TILE, f'{name} {z}/{x}/{y} is {len(data)} bytes')
            by_zoom[z].append((zxy_to_tileid(z, x, y), data))
        header = Reader(MmapSource(stream)).header()
    counts, sizes = {}, {}
    for z, tiles in by_zoom.items():
        if not tiles:  # (a zoom with no ways, as in a small test extract: no archive, and readers find no tiles there)
            continue
        path = f'{name}-{z}.pmtiles'
        with open(output / path, 'wb') as stream:
            writer = Writer(stream)
            for t, data in sorted(tiles):
                writer.write_tile(t, data)
            writer.finalize({'tile_type': TileType.MVT, 'tile_compression': Compression.GZIP,
                             **{k: header[k] for k in ('min_lon_e7', 'min_lat_e7', 'max_lon_e7', 'max_lat_e7')}},
                            {'name': f'Polku {layer}, zoom {z}', 'attribution': attribution,
                             'vector_layers': [{'id': layer, 'minzoom': z, 'maxzoom': z}]})
        counts[z] = (path, len(tiles))
        ordered = sorted(len(d) for _, d in tiles)
        sizes[z] = {'tiles': len(ordered), 'bytes': sum(ordered), 'p50': ordered[len(ordered) // 2],
                    'p99': ordered[len(ordered) * 99 // 100], 'max': ordered[-1]}
    return counts, sizes


if __name__ == '__main__':  # measuring by hand: trailtiles.py OUTPUT TRAILS.pmtiles...
    import sys
    out = Path(sys.argv[1])
    out.mkdir(parents=True)
    print(json.dumps(build([(p, True) for p in sys.argv[2:]], out, attribution='© OpenStreetMap contributors')[1], indent=1))
