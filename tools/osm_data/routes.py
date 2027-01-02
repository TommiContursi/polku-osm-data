"""Marked routes (Polku #2540): OSM's route relations, each whole in every tile it passes: its line as strands, its sign,
who looks after it, its grades, its climb and what's missing of it. One over LONG has in a tile the strands that pass it
(`part`, and `at`: every tile it passes). collect() reads one country's source; build() joins the countries' parts, as a route crosses borders, into one
archive."""

from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from functools import partial
import gzip
import json
import math
from multiprocessing import get_context
import os

import osmium
from pmtiles.tile import Compression, TileType, zxy_to_tileid
from pmtiles.writer import Writer

ZOOM = 10
KINDS = ('hiking', 'foot', 'running', 'fitness_trail', 'mtb', 'bicycle', 'canoe')
SAME = {'paddling': 'canoe', 'walking': 'foot', 'nordic_walking': 'foot'}
TAGS = ('name', 'name:fi', 'name:sv', 'name:en', 'name:se', 'ref', 'network', 'osmc:symbol', 'colour', 'operator', 'from', 'to',
        'website', 'state')
NOT_NOW = ('disused', 'abandoned', 'razed', 'removed', 'demolished', 'proposed', 'construction')
WAY_TAGS = {'highway', 'sac_scale', 'mtb:scale', 'access', 'foot', 'bicycle', 'canoe', 'disused', 'abandoned', 'route', *(f'{k}:highway' for k in NOT_NOW)}
LONG = 100_000  # metres: a longer route isn't whole in every tile
TOLERANCE = 2  # metres a drawn line may leave the mapped one
OWN = 1000  # metres of a trail's line that none of its stages has, for it to be a route beside them
CLIMBING = 45 * 60  # seconds at most for all the climbs: the bundle has two hours, and took 35 minutes without them
BESIDE = 60  # metres apart at most: the two ways of a stretch that's one-way each way
SIDE = {'alternative', 'alternate', 'variant', 'excursion', 'approach', 'connection', 'link', 'detour', 'shortcut', 'access', 'spur'}
GONE = {'proposed', 'disused', 'abandoned', 'construction', 'removed', 'closed'}
SAC = ['hiking', 'mountain_hiking', 'demanding_mountain_hiking', 'alpine_hiking', 'demanding_alpine_hiking', 'difficult_alpine_hiking']
RADIUS = 6371008.8


def kinds(tags):
    found = (SAME.get(k, k) for k in (v.strip() for v in tags.get('route', '').split(';')))
    return [k for k in dict.fromkeys(found) if k in KINDS]


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()


def collect(read, output):
    """One country's routes and their ways, a JSON row each. `read(entity)`: what osmium reads that entity from, in turn."""
    routes, wanted = [], set()
    for source in read(osmium.osm.RELATION):
        for r in osmium.FileProcessor(source, osmium.osm.RELATION).with_filter(osmium.filter.KeyFilter('route')):
            tags = dict(r.tags)
            if tags.get('type') not in ('route', 'superroute') or not kinds(tags):
                continue
            members = [[m.type, m.ref, m.role] for m in r.members if m.type in 'wr']
            routes.append(['r', r.id, {k: tags[k] for k in (*TAGS, 'route') if k in tags}, members])
            wanted.update(ref for kind, ref, _ in members if kind == 'w')
    ways, nodes = {}, set()
    only = osmium.filter.IdFilter(wanted)
    for source in read(osmium.osm.WAY):
        for w in osmium.FileProcessor(source, osmium.osm.WAY).with_filter(only):
            ways[w.id] = [{k: v for k, v in dict(w.tags).items() if k in WAY_TAGS}, [n.ref for n in w.nodes]]
            nodes.update(ways[w.id][1])
    at, only = {}, osmium.filter.IdFilter(nodes)
    for source in read(osmium.osm.NODE):
        for n in osmium.FileProcessor(source, osmium.osm.NODE).with_filter(only):
            at[n.id] = [round(n.lon * 1e7), round(n.lat * 1e7)]
    with open(output, 'wb') as raw, gzip.GzipFile(filename='', mode='wb', fileobj=raw, mtime=0) as out:
        for row in routes:
            out.write(encoded(row) + b'\n')
        for ref, (tags, refs) in sorted(ways.items()):
            out.write(encoded(['w', ref, tags, [at[n] for n in refs if n in at]]) + b'\n')
    return {'routes': len(routes), 'ways': len(ways), 'ways_not_here': len(wanted) - len(ways)}


def metres(a, b):
    k = math.cos(math.radians((a[1] + b[1]) / 2e7))
    return RADIUS * math.radians(math.hypot((b[0] - a[0]) * k, b[1] - a[1]) / 1e7)


def length(line):
    return sum(map(metres, line, line[1:]))


def strands(ways):
    """{way id: points} as lines from junction to junction, [(id, points)]: a strand is named by its lowest way, whose
    direction it has, so a mapper's edit elsewhere keeps its name. A way another one ends on is cut there."""
    ends = {tuple(p) for pts in ways.values() for p in (pts[0], pts[-1])}
    pieces = []
    for ref, pts in sorted(ways.items()):
        pts, start = [tuple(p) for p in pts], 0
        for i in range(1, len(pts)):
            if i == len(pts) - 1 or pts[i] in ends:
                if i > start:
                    pieces.append((ref, pts[start:i + 1]))
                start = i
    at = defaultdict(list)
    for i, (_, pts) in enumerate(pieces):
        at[pts[0]].append(i)
        at[pts[-1]].append(i)
    out, used, named = [], set(), Counter()
    for i, (ref, pts) in enumerate(pieces):  # (in the ways' order, so the first of a strand is its lowest)
        if i in used:
            continue
        used.add(i)
        line = list(pts)
        for forward in (True, False):
            while len(there := at[line[-1 if forward else 0]]) == 2 and (free := [j for j in there if j not in used]):
                used.add(free[0])
                more = pieces[free[0]][1]
                if forward:
                    line += (more if more[0] == line[-1] else more[::-1])[1:]
                else:
                    line = (more if more[-1] == line[0] else more[::-1])[:-1] + line
        out.append((f'{ref}_{named[ref]}' if named[ref] else str(ref), line))
        named[ref] += 1
    return out


def polyline(points):
    """Google's encoded polyline at five decimals (Polku's decodePolyline())."""
    out, was = [], (0, 0)
    for lon, lat in points:
        here = round(lat / 100), round(lon / 100)
        for v in (here[0] - was[0], here[1] - was[1]):
            v = ~(v << 1) if v < 0 else v << 1
            while v >= 32:
                out.append(chr((32 | v & 31) + 63))
                v >>= 5
            out.append(chr(v + 63))
        was = here
    return ''.join(out)


def simplified(points, tolerance):
    from shapely import LineString  # (the bundle's requirements, not each country's)
    k = math.cos(math.radians(points[0][1] / 1e7))
    unit = tolerance / (RADIUS * math.radians(1e-7))
    line = LineString([(x * k, y) for x, y in points]).simplify(unit, preserve_topology=False)
    return [(round(x / k), round(y)) for x, y in line.coords]


def members(relations, ref, seen=()):
    """The relation's ways in order, those of the relations inside it too: (way, role), whether it has any inside, and how
    many of those aren't here."""
    out, inside, lost = [], False, 0
    for kind, child, role in relations[ref][2]:
        if kind == 'w':
            out.append((child, role))
        elif child not in relations:
            lost += 1
        elif child != ref and child not in seen:
            inside = True
            more, _, gone = members(relations, child, (*seen, ref))
            out += [(w, r or role) for w, r in more]
            lost += gone
    return out, inside, lost


def one_each(lines, roles):
    """Where the route goes one way out and another back beside it, the shorter of the two: the route is walked once.
    (A forward or backward role alone says nothing of it: it's by the way's own direction, and a one-way loop has both.)"""
    from shapely import LineString  # (the bundle's requirements, not each country's)
    def flat(line):
        k = math.cos(math.radians(line[0][1] / 1e7)) * math.radians(1e-7) * RADIUS
        return LineString([(x * k, y * math.radians(1e-7) * RADIUS) for x, y in line])
    kept, at = [], defaultdict(list)
    for strand in sorted(lines, key=lambda s: length(s[1])):
        rid, line = strand
        ends = frozenset((line[0], line[-1]))
        directed = roles.get(int(rid.split('_')[0])) in ('forward', 'backward')
        if directed and len(ends) == 2 and any(flat(line).hausdorff_distance(flat(o)) < BESIDE for o in at[ends]):
            continue
        if directed:
            at[ends].append(line)
        kept.append(strand)
    return kept


def shut(tags, kind):
    """Whether the way is closed to who the route is for, or isn't there."""
    own = tags.get({'mtb': 'bicycle', 'bicycle': 'bicycle', 'canoe': 'canoe'}.get(kind, 'foot'))
    return (tags.get('highway') in ('construction', 'proposed') or 'highway' not in tags and any(f'{k}:highway' in tags for k in NOT_NOW) or 'yes' in (tags.get('disused'), tags.get('abandoned'))
            or own in ('no', 'private') or own is None and tags.get('access') in ('no', 'private'))


def element(ref, relations, ways, above):
    """A route's facts and its strands, or None for one with no line, or that isn't there."""
    kind, tags, own = relations[ref]
    if tags.get('state') in GONE or len(own) == 1 and own[0][0] == 'r' and own[0][1] in relations:  # (one stage: that's the route)
        return None
    listed, inside, lost = members(relations, ref)
    main = [(w, r) for w, r in listed if r.split(':')[0] not in SIDE] or listed
    order = {w: i for i, (w, _) in reversed(list(enumerate(main)))}
    here = {w: ways[w] for w in order if w in ways and len(ways[w][1]) > 1}
    if not here:
        return None
    lens = {w: length(pts) for w, (_, pts) in here.items()}
    if inside and sum(lens.values()) > LONG:  # a trail of stages: each of them is a route of its own, but for a line only it has
        staged = {w for k, child, _ in own if k == 'r' and child in relations for w, _ in members(relations, child, (ref,))[0]}
        if sum(m for w, m in lens.items() if w not in staged) < OWN:
            return None
    first = lambda strand: order[int(strand[0].split('_')[0])]
    lines = sorted(one_each(strands({w: pts for w, (_, pts) in here.items()}), dict(main)), key=first)
    far = sum(length(line) for _, line in lines)
    drawn = {frozenset(p) for _, line in lines for p in zip(line, line[1:])}  # (not the other way of a stretch that's one-way each way)
    walked = {w: sum(metres(p, q) for p, q in zip(pts, pts[1:]) if frozenset((tuple(p), tuple(q))) in drawn) for w, (_, pts) in here.items()}
    along = lambda test: round(sum(m for w, m in walked.items() if test(here[w][0])))
    sac, mtb = Counter(), Counter()
    for w, m in walked.items():
        t = here[w][0]
        if t.get('sac_scale') in SAC:
            sac[SAC.index(t['sac_scale']) + 1] += m
        if t.get('mtb:scale', '')[:1] in {*'0123456'}:
            mtb[int(t['mtb:scale'][0])] += m
    facts = {'name': tags.get('name'), 'names': {k[5:]: v for k, v in tags.items() if k.startswith('name:') and v != tags.get('name')},
             'ref': tags.get('ref'), 'net': tags.get('network'), 'sign': tags.get('osmc:symbol'), 'colour': tags.get('colour'),
             'by': tags.get('operator'), 'from': tags.get('from'), 'to': tags.get('to'), 'web': tags.get('website'),
             'of': [n for n in dict.fromkeys(above.get(ref, ())) if n != tags.get('name')],
             'miss': len({w for w in order if w not in here}) + lost, 'shut': along(lambda t: shut(t, kind[0])),
             'boat': along(lambda t: t.get('route') == 'ferry'),
             'sac': {k: round(v) for k, v in sorted(sac.items()) if v}, 'mtb': {k: round(v) for k, v in sorted(mtb.items()) if v}}
    return {'type': 'route', 'id': ref, 'kinds': kind, 'm': round(far), **{k: v for k, v in facts.items() if v}}, lines


def read(parts):
    """The countries' rows joined: {relation: (kinds, tags, members)} and {way: (tags, points)}."""
    relations, ways = {}, {}
    for path in parts:
        with gzip.open(path) as rows:
            for row in map(json.loads, rows):
                if row[0] == 'r':
                    relations[row[1]] = kinds(row[2]), row[2], row[3]
                elif row[1] not in ways or len(row[3]) > len(ways[row[1]][1]):
                    ways[row[1]] = row[2], row[3]
    return relations, ways


def climbs(lines, terrain):
    """Each line's metres up and down in its own direction, None without terrain: Polku's count (js/trip.js's climbedTo())."""
    import numpy as np
    from tools.osm_data import uphill
    dense = [uphill.densify([(x / 1e7, y / 1e7) for x, y in line]) for line in lines]
    every = np.vstack([pts for pts, _ in dense])
    heights, at, out = terrain.sample(every[:, 0], every[:, 1]), 0, []
    for pts, along in dense:
        ele, at = uphill.smooth(heights[at:at + len(pts)], along), at + len(pts)
        if not np.isfinite(ele).all():
            out.append(None)
            continue
        out.append([round(m) for m in up_and_down(ele.tolist())])
    return out


def up_and_down(ele, rise=2):
    """Metres up and down: a rise or a fall of more than `rise` counts whole, from its lowest point to its highest."""
    up = down = way = 0
    lo = hi = ele[0]
    for e in ele:
        if way <= 0 and e - lo > rise:
            up, hi, way = up + e - lo, e, 1
        elif way >= 0 and hi - e > rise:
            down, lo, way = down + hi - e, e, -1
        elif way >= 0 and e > hi:
            up, hi = up + (e - hi if way else 0), e
        elif way <= 0 and e < lo:
            down, lo = down + (lo - e if way else 0), e
    return up, down


def on_grid(point):
    """A point in tiles from the grid's corner."""
    lon, lat = point[0] / 1e7, math.radians(point[1] / 1e7)
    return (lon + 180) / 360 * 2 ** ZOOM, (1 - math.asinh(math.tan(lat)) / math.pi) / 2 * 2 ** ZOOM


def tile_of(point):
    return tuple(map(math.floor, on_grid(point)))


def tiles_of(line):
    """Every tile the line passes: a long straight leg crosses some it has no point in."""
    at = [on_grid(p) for p in line]
    out = {(math.floor(x), math.floor(y)) for x, y in at}
    for p, q in zip(at, at[1:]):
        # (how far along the leg it crosses each of the grid's lines; between two of them it's in one tile)
        cuts = sorted([0, 1, *((v - a) / (b - a) for a, b in zip(p, q) for v in range(math.floor(min(a, b)) + 1, math.floor(max(a, b)) + 1))])
        if len(cuts) > 3:
            out |= {tuple(math.floor(a + (b - a) * (s + t) / 2) for a, b in zip(p, q)) for s, t in zip(cuts, cuts[1:])}
    return out


_terrain = None


def _batch(pointer, routes):
    from tools.osm_data.uphill import Terrain
    global _terrain
    _terrain = _terrain or Terrain(pointer)  # (as uphill.py's: not in the pool's initializer)
    return [climbs(lines, _terrain) for lines in routes]


def climbed(pointer, routes, size=20):
    """climbs() of each route's lines in turn, worked out by several processes: the terrain is read over the network."""
    with ProcessPoolExecutor(2 * os.cpu_count(), mp_context=get_context('spawn')) as pool:  # (one that's killed is an error, not a wait for ever)
        try:
            for part in pool.map(partial(_batch, pointer), (routes[i:i + size] for i in range(0, len(routes), size)), timeout=CLIMBING):
                yield from part
        except BaseException:
            pool.terminate_workers()  # (leaving it would wait for the reads under way)
            raise


def climbs_of(terrain, routes):
    """climbed()'s, up to where the terrain stops answering or the time runs out: a route without its climb is better than a week without routes."""
    out = []
    try:
        for ups in climbed(terrain, routes) if terrain and routes else ():
            out.append(ups)
    except Exception as error:
        print(f'::warning::{len(routes) - len(out)} of {len(routes)} marked routes have no climb: {error!r}', flush=True)
    return out + [[None] * len(lines) for lines in routes[len(out):]]


def one_stage(relations):
    """A trail of one stage is that stage (element()), which has the trail's name and the rest where it has none itself."""
    more = True
    while more:  # (a trail's one stage may be a trail of one stage too)
        more = False
        for kind, tags, own in relations.values():
            stage = relations.get(own[0][1]) if len(own) == 1 and own[0][0] == 'r' else None
            if stage and tags.get('state') not in GONE and set(kind) & set(stage[0]):
                new = {k: tags[k] for k in TAGS if k in tags and k not in stage[1] and k not in ('from', 'to', 'state') and not (k.startswith('name:') and 'name' in stage[1])}
                stage[1].update(new)
                more = more or bool(new)


def tiles(relations, ways, terrain=None, where=None):
    """{tile: [elements]}. `terrain`: the climbs' (the terrain copy's current.json); `where`: the only tiles made, any
    without it. A strand that passes none of them, beyond the countries, is in each of its route's."""
    one_stage(relations)
    above = defaultdict(list)
    for _, tags, listed in relations.values():
        if tags.get('name'):
            for kind, child, _ in listed:
                if kind == 'r':
                    above[child].append(tags['name'])
    out, found = defaultdict(list), []
    # (routes near each other in turn, so the terrain is read once for them)
    starts = {ref: min((w for kind, w, _ in listed if kind == 'w' and w in ways and ways[w][1]), default=None) for ref, (_, _, listed) in relations.items()}
    near = lambda ref: (tile_of(ways[starts[ref]][1][0]) if starts[ref] else (0, 0), ref)
    for ref in sorted(relations, key=near):
        got = element(ref, relations, ways, above)
        if not got:
            continue
        facts, lines = got
        by_line = [tiles_of(line) for _, line in lines]
        passes = set().union(*by_line)
        if where is not None:
            passes &= where
            by_line = [on & where or passes for on in by_line]
        if not passes:
            continue
        found.append((ref, facts, lines, by_line, passes))
    ups_of = iter(climbs_of(terrain, [[line for _, line in lines] for _, facts, lines, _, _ in found if facts['kinds'][0] != 'canoe']))
    for ref, facts, lines, by_line, passes in found:
        ups = next(ups_of) if facts['kinds'][0] != 'canoe' else [None] * len(lines)
        packed = [[rid, polyline(simplified(line, TOLERANCE)), *(up or ())] for (rid, line), up in zip(lines, ups)]
        whole = facts['m'] <= LONG and encoded({**facts, 'lines': packed})
        at = [v for t in sorted(passes) for v in t]
        for t in passes:
            out[t].append((ref, whole or encoded({**facts, 'part': 1, 'at': at, 'lines': [p for p, on in zip(packed, by_line) if t in on]})))
    return {t: [e for _, e in sorted(found)] for t, found in out.items()}


def write(tiles, output, source, bounds, attribution, license):
    """The archive, as the other products': gzipped JSON tiles of whole elements."""
    sizes = []
    with open(output, 'wb') as stream:
        writer = Writer(stream)
        for tile, x, y in sorted((zxy_to_tileid(ZOOM, x, y), x, y) for x, y in tiles):
            data = gzip.compress(b'{"schema":1,"elements":[' + b','.join(tiles[x, y]) + b']}', compresslevel=9, mtime=0)
            writer.write_tile(tile, data)
            sizes.append(len(data))
        w, s, e, n = (round(v * 1e7) for v in bounds)
        writer.finalize({'tile_type': TileType.UNKNOWN, 'tile_compression': Compression.GZIP, 'min_lon_e7': w, 'min_lat_e7': s, 'max_lon_e7': e, 'max_lat_e7': n},
                        {'name': 'Polku OSM routes', 'format': 'json', 'schema': 1, 'attribution': attribution, 'license': license, 'source': source})
    return sizes


def border(coverage):
    """The tiles that meet the countries, and the same as one coverage: a tile on the border has every route the countries know there."""
    from shapely import box
    from shapely.geometry import mapping, shape
    from shapely.ops import unary_union
    from shapely.prepared import prep
    area = shape(coverage).buffer(0)
    near, (w, s, e, n) = prep(area), area.bounds
    side = 2 ** ZOOM
    lon = lambda x: x / side * 360 - 180
    lat = lambda y: math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / side))))
    (x0, y0), (x1, y1) = tile_of((w * 1e7, n * 1e7)), tile_of((e * 1e7, s * 1e7))
    cells = {(x, y): c for x in range(x0, x1 + 1) for y in range(y0, y1 + 1)
             if near.intersects(c := box(lon(x) - 1e-5, lat(y + 1) - 1e-5, lon(x + 1) + 1e-5, lat(y) + 1e-5))}
    joined = unary_union([*cells.values()]).simplify(0)
    rings = lambda p: [[[round(v, 5) for v in c] for c in r] for r in p]
    polygons = [joined] if joined.geom_type == 'Polygon' else joined.geoms
    return set(cells), {'type': 'MultiPolygon', 'coordinates': [rings(mapping(p)['coordinates']) for p in polygons]}


def build(parts, output, source, coverage, attribution, license, terrain=None):
    """The countries' parts as one archive, and its record for the manifest but for the file's own; None with no routes at all."""
    here, around = border(coverage)
    found = tiles(*read(parts), terrain, here)
    if not found:
        return None
    points = [c for p in around['coordinates'] for c in p[0]]
    bounds = [f(c[i] for c in points) for f, i in ((min, 0), (min, 1), (max, 0), (max, 1))]
    sizes = write(found, output, source, bounds, attribution, license)
    return {'format': 'pmtiles-json', 'schema': 1, 'zoom': ZOOM, 'tiles': len(sizes), 'kind': 'routes', 'coverage': around, 'bounds': bounds, 'source': source}
