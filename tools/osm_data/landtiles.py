"""The land's details as vector tiles for Polku's map (Polku #1330): one layer, `land`, zooms 11-14, whose features say
what they are in `kind`. What the base map's own tiles lack: names of bogs, capes, valleys and other places of the
terrain, power lines and pylons, masts, dams, rapids, stones and shoals, and car parks. Not the wetlands' shapes, which
the base map has: Sweden's 980,000 were 97 % of the bytes, for one word each. The countries' own copies carry an object
once each (`land.jsonl.gz`, beside the release's identities); the bundle tiles them together. Finland is left out: its
map draws the National Land Survey's."""

import gzip
import json
import math
from pathlib import Path
import re
import tempfile
import unicodedata

import osmium

from tools.osm_data import trailtiles

ZOOMS = range(11, 15)
LAYER = 'land'
FILE = 'land.jsonl.gz'
OUTLINE = Path(__file__).resolve().parents[2] / 'data/finland-land.geojson'  # Finland's border, to 100 m
KEYS = ('natural', 'power', 'man_made', 'waterway', 'amenity', 'place', 'landuse', 'leisure', 'seamark:type', 'whitewater:section_grade', 'whitewater:rapid_grade')

# A name's first zoom by how far its area reaches, metres; a point has no size, so its kind says
REACH = [(5000, 11), (1200, 12)]
NAMED = [('place', {'islet': 13}),  # (before the rock or the wood that it is)
         ('natural', {'wetland': 13, 'cape': 12, 'peninsula': 11, 'isthmus': 12, 'valley': 11, 'gorge': 12, 'hill': 12, 'ridge': 12, 'arete': 12,
                      'cliff': 13, 'rock': 13, 'stone': 13, 'bare_rock': 13, 'scree': 13, 'beach': 13, 'shoal': 13, 'reef': 13, 'wood': 13, 'heath': 13,
                      'fell': 12, 'moor': 13, 'plateau': 11, 'mountain_range': 11, 'massif': 11, 'sand': 13, 'dune': 13, 'grassland': 13, 'glacier': 11,
                      'shingle': 13, 'cirque': 12, 'couloir': 13, 'sinkhole': 13, 'crevasse': 13}),
         ('landuse', {'forest': 13}), ('place', {'locality': 13})]
# Names the base map's own tiles write (it has no islets): kept in the countries' copies as `written`, so that none is written twice
WRITTEN = {'place': {'island', 'isolated_dwelling', 'hamlet', 'neighbourhood', 'village', 'suburb', 'quarter', 'town'},
           'natural': {'bay', 'peak', 'saddle'}, 'leisure': {'swimming_area'}}
DAMS = {('waterway', 'dam'): 'dam', ('waterway', 'weir'): 'dam', ('waterway', 'lock_gate'): 'lock_gate',
        ('man_made', 'breakwater'): 'breakwater', ('man_made', 'groyne'): 'breakwater'}
MASTS = {'mast': 'mast', 'communications_tower': 'mast', 'antenna': 'mast', 'tower': 'tower',  # (a tower for telecoms is a mast)
         'chimney': 'chimney', 'water_tower': 'water_tower', 'silo': 'silo',
         'cairn': 'cairn', 'survey_point': 'survey_point', 'lighthouse': 'lighthouse', 'cross': 'cross'}
AWASH = {None: 'rock_water', 'covers': 'rock_awash', 'awash': 'rock_awash', 'floods': 'rock_awash', 'dry': 'rock_dry', 'always_dry': 'rock_dry', 'always_under_water': 'rock_under', 'submerged': 'rock_under'}


OPEN = {None, 'yes', 'public', 'permissive', 'destination', 'designated', 'unknown'}  # a car park's access that's nothing to say
SAMI = ('name:se', 'name:smj', 'name:sma', 'name:smn', 'name:sms')
SAME = 1000  # metres: a name again this near is the same place, mapped twice (a bog and its locality)
STRETCH = 3000  # metres: a river tagged as rapids for longer is a river that has some
WHITE = re.compile('[2-6]|II|IV|V')  # a stretch graded 1 is flat or nearly so


def number(value, most):
    """The first number of a tag as metres or kilovolts, None where it says none or one that can't be."""
    found = re.match(r"\s*(\d+(?:[.,]\d+)?)\s*(ft|')?", value or '')
    n = float(found[1].replace(',', '.')) * (0.3048 if found[2] else 1) if found else 0
    return (int(n) if n == int(n) else round(n, 1)) if 0 < n <= most else None


def thing(tags, form):
    """What the map can draw or name of an object's `form` ('point', 'line' or 'area'): (properties, first zoom) or None."""
    g = tags.get
    if g('location') in ('underground', 'underwater') or 'yes' in (g('tunnel'), g('abandoned'), g('disused')):
        return None
    natural, man_made, power, waterway = g('natural'), g('man_made'), g('power'), g('waterway')
    if form == 'line':
        if power in ('line', 'minor_line'):
            kv = max((number(v, 2e6) or 0 for v in (g('voltage') or '').split(';')), default=0) / 1000
            return {'kind': 'power', 'minor': power == 'minor_line' or None, 'kv': round(kv) or None}, 13
        if waterway == 'rapids' or waterway in ('river', 'stream') and (g('rapids') == 'yes' or WHITE.search(g('whitewater:section_grade') or '')):
            return {'kind': 'rapids', 'grade': g('whitewater:section_grade') or g('whitewater:rapid_grade')}, 11
        for (key, value), kind in DAMS.items():
            if g(key) == value:
                return {'kind': kind}, 14
        return None
    if form == 'point':
        if power in ('tower', 'portal'):
            return {'kind': 'pylon'}, 14
        if power == 'generator' and g('generator:source') == 'wind':
            return {'kind': 'turbine', 'height': number(g('height:hub') or g('height'), 400)}, 13
        if waterway == 'rapids' or g('whitewater:rapid_grade'):
            return {'kind': 'rapids', 'grade': g('whitewater:rapid_grade')}, 13
        if waterway == 'lock_gate':
            return {'kind': 'lock_gate'}, 14
        if g('seamark:type') == 'rock':
            return {'kind': AWASH.get(g('seamark:rock:water_level'), 'rock_water')}, 14
        if natural in ('stone', 'rock'):
            return {'kind': 'stone'}, 14
    if form == 'area':
        if g('amenity') == 'parking' and g('parking') not in ('underground', 'multi-storey', 'rooftop', 'street_side', 'lane'):
            access = g('access')
            return {'kind': 'parking', 'access': None if access in OPEN else access if access in ('customers', 'permit') else 'private'}, 14
        if natural in ('shoal', 'reef'):
            return {'kind': 'shoal'}, 13
        if waterway in ('dam', 'weir') or man_made in ('breakwater', 'groyne'):
            return {'kind': 'dam' if waterway in ('dam', 'weir') else 'breakwater'}, 14
    # (a point or its outline; one to look out from is a place on the map already, and a mast for lamps isn't one to find your way by)
    if man_made in MASTS and g('tower:type') not in ('observation', 'watchtower', 'lighting'):
        return {'kind': 'mast' if g('tower:type') == 'communication' else MASTS[man_made], 'height': number(g('height'), 700)}, 14
    return None


def names(tags):
    """An object's names: its own, the Finnish and the Sámi one where they differ, and one in Latin letters where its own
    has none."""
    name = tags.get('name')
    if not name:
        return {}
    others = {k: v for k, v in (('name:fi', tags.get('name:fi')), ('name:sami', next(filter(None, map(tags.get, SAMI)), None))) if v and v != name}
    if not any(unicodedata.name(c, '').startswith('LATIN') for c in name):
        others['name:latin'] = next((v for k in ('name:et', 'name:no', 'name:sv', 'name:fi', 'int_name', 'name:en') if (v := tags.get(k))), None)
    return {'name': name, **others}


def named(tags):
    """The kind of terrain a name is of and a point's first zoom, or None: the base map's own tiles name the rest."""
    return next(((tags.get(k), zooms[tags.get(k)]) for k, zooms in NAMED if tags.get(k) in zooms), None) if tags.get('name') else None


def written(tags):
    """Whether the base map writes the object's name."""
    return bool(tags.get('name')) and any(tags.get(k) in values for k, values in WRITTEN.items())


def reach(ring):
    """The longer side of a ring's box, metres."""
    (w, e), (s, n) = ((min(c), max(c)) for c in zip(*ring))
    return max((e - w) * math.cos(math.radians((s + n) / 2)), n - s) * 111195


def inside(rings):
    """A point well inside a polygon: the middle of its widest stretch on five lines across it."""
    lats = [p[1] for p in rings[0]]
    south, north = min(lats), max(lats)
    best = (0, *rings[0][0])
    for part in (0.5, 0.35, 0.65, 0.2, 0.8):
        y = south + (north - south) * part
        xs = sorted(a[0] + (y - a[1]) / (b[1] - a[1]) * (b[0] - a[0]) for ring in rings for a, b in zip(ring, ring[1:]) if (a[1] > y) != (b[1] > y))
        best = max([best, *((b - a, (a + b) / 2, y) for a, b in zip(xs[::2], xs[1::2]))], key=lambda x: x[0])  # (none in one as flat as a line)
    return [round(best[1], 6), round(best[2], 6)]


def feature(geometry, coordinates, properties, zoom):
    return {'type': 'Feature', 'tippecanoe': {'minzoom': zoom}, 'geometry': {'type': geometry, 'coordinates': coordinates},
            'properties': {k: v for k, v in properties.items() if v is not None}}


def features(tags, form, coordinates):
    """An object's features: what it is, and its name as a point (`label`), one feature where it's a point itself."""
    what, name = thing(tags, form), named(tags)
    if written(tags):
        at = coordinates if form == 'point' else coordinates[len(coordinates) // 2] if form == 'line' else inside(max(coordinates, key=lambda r: reach(r[0])))
        yield feature('Point', at, {'kind': 'written', 'name': tags['name']}, 0)
    if form == 'point':
        if what or name:
            kind = what or ({'kind': name[0]}, name[1])
            label = {**names(tags), 'label': True if name or what[0]['kind'] == 'rapids' and tags.get('name') else None}
            yield feature('Point', coordinates, {**kind[0], **(label if kind[0]['kind'] != 'pylon' else {})}, kind[1])
        return
    if form == 'line' and what and what[0]['kind'] == 'rapids' and tags.get('waterway') in ('river', 'stream'):
        # (rapids on a river's own line: its name is the river's)
        tags, name = {'name': tags.get('whitewater:section_name')}, None
        if reach(coordinates) > STRETCH:
            return
    if what and what[0]['kind'] in MASTS.values():
        yield feature('Point', inside(max(coordinates, key=lambda r: reach(r[0]))), {**what[0], **names(tags)}, what[1])
    elif what:
        yield feature('LineString' if form == 'line' else 'MultiPolygon', coordinates, {**what[0], **names(tags)}, what[1])
    if name or what and tags.get('name') and what[0]['kind'] in ('rapids', 'dam', 'breakwater'):
        if form == 'line':
            at, ring = coordinates[len(coordinates) // 2], coordinates
        else:
            rings = max(coordinates, key=lambda r: reach(r[0]))
            at, ring = inside(rings), rings[0]
        far = reach(ring)
        yield feature('Point', at, {'kind': name[0] if name else what[0]['kind'], **names(tags), 'label': True, 'size': int(round(far, -2)) or None},
                      next((z for least, z in REACH if far >= least), 13 if name else 14))


def wanted(source):
    """The extract's objects with something to draw or name, as (type, id)."""
    for o in osmium.FileProcessor(str(source)).with_filter(osmium.filter.KeyFilter(*KEYS)):
        tags = dict(o.tags)
        forms = ('point',) if o.is_node() else ('line', 'area') if o.is_way() else ('area',)
        if (o.is_relation() and tags.get('type') != 'multipolygon') or not (named(tags) or written(tags) or any(thing(tags, f) for f in forms)):
            continue
        yield 'node' if o.is_node() else 'way' if o.is_way() else 'relation', o.id


def objects(source):
    """Those objects' features: [type, id, features], nodes, ways and areas in the file's own order."""
    from tools.osm_data.geometry_source import reference_subset
    point = lambda n: [round(n.lon, 6), round(n.lat, 6)]
    with tempfile.TemporaryDirectory(dir=Path(source).parent) as tmp:
        roots, small = set(wanted(source)), Path(tmp) / 'land.osm.pbf'
        reference_subset(source, roots, small)
        for o in osmium.FileProcessor(str(small)).with_areas():
            if o.is_node():
                key, form, coordinates = ('node', o.id), 'point', o.location.valid() and point(o.location)
            elif o.is_way():
                # (a closed way is an area too: a line only where that's what its kind is drawn as)
                key, form, coordinates = ('way', o.id), 'line', [point(n) for n in o.nodes if n.location.valid()]
                if len(coordinates) < 2 or o.is_closed() and thing(dict(o.tags), 'area') or o.is_closed() and not thing(dict(o.tags), 'line'):
                    continue
            elif o.is_area():
                key, form = ('way' if o.from_way() else 'relation', o.orig_id()), 'area'
                coordinates = [[[point(n) for n in ring] for ring in (outer, *o.inner_rings(outer))] for outer in o.outer_rings()]
            else:
                continue
            if key in roots and coordinates and (made := list(features(dict(o.tags), form, coordinates))):
                yield [*key, made]


def extract(source, output):
    """The country's own copy, `land.jsonl.gz`, and how many features of each kind it has."""
    counts = {}
    with open(output, 'wb') as raw, gzip.GzipFile(filename='', mode='wb', fileobj=raw, mtime=0) as out:
        for row in objects(source):
            for f in row[2]:
                k = f"{f['properties']['kind']} {f['geometry']['type']}"
                counts[k] = counts.get(k, 0) + 1
            out.write(json.dumps(row, separators=(',', ':'), ensure_ascii=False).encode() + b'\n')
    return dict(sorted(counts.items()))


class Border:
    """Whether a spot is in Finland, by the edges of its outline that cross the spot's latitude."""
    def __init__(self, path=OUTLINE):
        geometry = json.loads(Path(path).read_bytes())
        self.rows = {}
        for polygon in geometry['coordinates']:
            for ring in polygon:
                for a, b in zip(ring, ring[1:]):
                    low, high = sorted((a[1], b[1]))
                    for row in range(math.floor(low * 100), math.floor(high * 100) + 1):
                        self.rows.setdefault(row, []).append((a, b))

    def __contains__(self, spot):
        x, y = spot
        return sum((a[1] > y) != (b[1] > y) and x < a[0] + (y - a[1]) / (b[1] - a[1]) * (b[0] - a[0]) for a, b in self.rows.get(math.floor(y * 100), ())) % 2 == 1


def abroad(f, finland):
    """The feature's part outside Finland: a line is cut at the border, an area is all there if any of its edge is."""
    kind, c = f['geometry']['type'], f['geometry']['coordinates']
    if kind == 'Point':
        return None if c in finland else f
    if kind == 'MultiPolygon':
        return f if any(p not in finland for polygon in c for p in polygon[0]) else None
    out = [p not in finland for p in c]
    if all(out):
        return f
    runs = []
    for i, p in enumerate(c):  # (with the point over the border at each end)
        if any(out[max(0, i - 1):i + 2]):
            if not runs or not any(out[i - 1:i + 1]):
                runs.append([])
            runs[-1].append(p)
    runs = [r for r in runs if len(r) > 1]
    return {**f, 'geometry': {'type': 'MultiLineString', 'coordinates': runs}} if runs else None


def copies(paths):
    """Every object of the countries' copies once."""
    seen = set()
    for path in paths:
        with gzip.open(path) as rows:
            for row in rows:
                kind, ref, made = json.loads(row)
                if (kind, ref) not in seen:
                    seen.add((kind, ref))
                    yield (kind, ref), made


def twice(paths, finland):
    """The objects whose name is on the map already within SAME of them: the base map's own, one that shows from further
    out, or a larger one."""
    spots, again = {}, set()
    for key, made in copies(paths):
        for f in made:
            if (f['properties'].get('label') or f['properties']['kind'] == 'written') and f['geometry']['coordinates'] not in finland:
                spots.setdefault(f['properties']['name'], []).append(((f['tippecanoe']['minzoom'], -f['properties'].get('size', 0)), key, f['geometry']['coordinates']))
    for near in spots.values():
        kept = []
        for (zoom, _), key, at in sorted(near):
            if zoom and any(reach([at, there]) < SAME for there in kept):
                again.add(key)
            else:
                kept.append(at)
    return again


def land(paths, finland):
    """The objects' features outside Finland, a name once where a place has it twice."""
    again = twice(paths, finland)
    for key, made in copies(paths):
        for f in made:
            if key in again:
                f['properties'].pop('label', None)
            if f['properties']['kind'] != 'written' and (f := abroad(f, finland)):
                yield f


def build(paths, output, *, attribution):
    """`landtiles-<z>.pmtiles` in the folder output (trailtiles.tile())."""
    return trailtiles.tile(land(paths, Border()), output, 'landtiles', LAYER, ZOOMS, ['--preserve-input-order'], attribution=attribution)
