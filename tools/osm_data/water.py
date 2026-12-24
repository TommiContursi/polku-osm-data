#!/usr/bin/env python3
"""Polku's water tiles (Polku #2005): what the paddling router reads, drawn ahead as 512-cell planes at zoom 13
(about 5 m a cell at 60° N) and a coarse level at zoom 10, one PMTiles archive a zoom, uploaded in cells as a
candidate in polku-water. This is the OpenStreetMap archive (ODbL): the water from OpenFreeMap's zoom-14 tiles, as
Polku's hidden map draws it, and the hazards, rapids, river barriers, locks, portages and reedbeds of Polku's OSM data;
and beside it, from Kartverket (CC BY 4.0), Norway's shoals under half a metre.

  fetch [--places]       OpenFreeMap's zoom-14 tiles under the blocks to build, into water-sources/ofm-14.pmtiles
  fetch-osm              the live OSM release's hazards, barriers and wetlands, into water-sources/osm/
  fetch-shoals           Norway's shoals under half a metre, from Kartverket, into water-sources/shoals.json
  build RELEASE          the tiles from water-sources/, and the manifest
  places RELEASE         the same for the recorded places' windows only, anywhere (fetch --places first)
  check RELEASE          the release against the grids today's router drew (tools/fixtures/water-grids/)
and the copies' install-hosting, upload, candidate, promote and restore (extract.py)."""

import argparse
import base64
from datetime import datetime, timezone
import gzip
import hashlib
import http.client
import json
import math
import multiprocessing
import os
import shutil
from pathlib import Path
import struct
import sys
import time
from urllib.parse import urlencode
import urllib.request
from xml.etree import ElementTree
import zlib

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import numpy as np
from pmtiles.reader import MmapSource, all_tiles
from pmtiles.tile import Compression, TileType, deserialize_directory, deserialize_header, find_tile, zxy_to_tileid
from pmtiles.writer import Writer
from rasterio.features import rasterize
from rasterio.transform import Affine
import shapely

from tools.osm_data import basemap, cells as cells_module, extract, mml, publish
from tools.osm_data.publish import require
from tools.osm_data.routing import stamp

DATA = Path(__file__).resolve().parents[2] / 'data'
FIXTURES = Path(__file__).resolve().parents[1] / 'fixtures'
SOURCES = Path('water-sources')  # ofm-14.pmtiles, and the OSM release's cells in osm/<country>/<kind>/
COUNTRIES = ('finland', 'sweden', 'norway', 'estonia')
FOLDER = 'polku-water'
BUDGET = 3 * 1024**3
WORLD_FOLDER = 'polku-water-world'  # the whole world's (gather()), beside the four countries' weekly one
WORLD_BUDGET = 28 * 1024**3  # three releases of 8.6 GB: the live one, the one before it and a candidate
Z, COARSE, SIZE = 13, 10, 512
CELLS = SIZE << Z  # cells across the world at zoom 13
EXTENT = 4096
EARTH = 40075016.686  # m round the equator
LAND, WATER, STREAM = 0, 1, 2  # the water plane, as js/water.js draws it: a stream is paddleable sometimes

# planes: id, bits a cell. A plane is what js/water-search.js's rasteriseCosts() draws, as drawn: the router keeps
# rapids, barriers and locks on the water only, and portages on land, as it does now
PLANES = {'water': (1, 2), 'clear': (2, 1), 'fair': (3, 4), 'restrict': (4, 1), 'reeds': (5, 1), 'rapids': (6, 1),
          'barrier': (7, 1), 'locks': (8, 1), 'portage': (9, 1), 'shallow': (10, 1), 'surveyed': (11, 1)}
NAMES = {plane_id: name for name, (plane_id, _) in PLANES.items()}
CHEAPER = {'portage', 'surveyed'}  # a coarse cell has these if any of its cells has; the costlier ones only if all do
# what each pair of coverage bits says, a pair per source: the source wasn't looked at in the tile, in part of it, all
NONE, PART, WHOLE = 0, 1, 2
SOURCE_BITS = {'openfreemap': 0, 'osm': 1, 'kartverket': 2}

# metres, as js/water-search.js draws them
CLEAR_POINT, CLEAR_ABOVE, CLEAR_EDGE = 25, 15, 15
SHALLOW_M, SHALLOW_DEPTH, FEWEST_SHOALS = 20, 0.5, 70_000  # round a shoal under half a metre, as Polku draws Syke's soundings in Finland
RAPIDS_M, BARRIER_M, LOCK_M, PORTAGE_M, CHORD_M = 40, 8, 25, 12, 400
BARRIER_KINDS = {'dam', 'weir', 'waterfall'}

MAGIC, VERSION = b'PWAT', 1
CREDIT = 'OpenFreeMap © OpenMapTiles Data from OpenStreetMap'
KARTVERKET = '© Kartverket'
LICENSE = '''Polku's water tiles, OpenStreetMap archive: made by polku-osm-data from OpenStreetMap data, drawn as cells.

The water: OpenFreeMap's vector tiles (https://openfreemap.org), its build {ofm}, zoom 14, drawn as js/water.js's
hidden map draws them. The hazards, rapids, river barriers, locks, canoe portages and reedbeds: Polku's OpenStreetMap
data, release {osm}.

The data is © OpenStreetMap contributors, under the Open Database License: https://www.openstreetmap.org/copyright
OpenFreeMap's tiles follow the OpenMapTiles schema, © OpenMapTiles, CC BY 4.0: https://www.openmaptiles.org/
'''
SHOALS_LICENSE = '''
The `shallow` plane: made from Kartverket's Sjøkart - Dybdedata, its shoals under half a metre at chart datum, drawn as
cells. © Kartverket, CC BY 4.0: https://creativecommons.org/licenses/by/4.0/. Not approved for navigation.
'''


def world(lon, lat):
    """A point's place in zoom-13 cells from the world's top left."""
    return ((lon + 180) / 360 * CELLS,
            (1 - math.asinh(math.tan(math.radians(max(-85.05, min(85.05, lat))))) / math.pi) / 2 * CELLS)


def latitude(y):
    return math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / CELLS))))


def cells(metres, y):
    """metres in cells at row y."""
    return metres / (EARTH * math.cos(math.radians(latitude(y))) / CELLS)


# The water plane, from OpenFreeMap's vector tiles

def mvt(data, wanted):
    """A vector tile's features in the layers wanted: {layer: [(type, props, [[(x, y), ...], ...])]} in tile units
    of EXTENT (rings and lines as the tile's MoveTo starts them)."""
    if data[:2] == b'\x1f\x8b':
        data = gzip.decompress(data)
    out = {name: [] for name in wanted}
    for number, layer in mml.fields(data):
        if number != 3:
            continue
        name = next(v for n, v in mml.fields(layer) if n == 1).decode()  # (the name comes first: the rest isn't read)
        if name not in out or name == 'transportation' and b'pier' not in layer:  # (only its piers are drawn)
            continue
        parts = list(mml.fields(layer))
        keys = [v.decode() for n, v in parts if n == 3]
        values = []
        for n, v in parts:
            if n == 4:
                kind, value = next(mml.fields(v))
                values.append(value.decode() if kind == 1 else (value >> 1) ^ -(value & 1) if kind == 6 else value)
        scale = EXTENT / next((v for n, v in parts if n == 5), EXTENT)
        for n, feature in parts:
            if n != 2:
                continue
            f = dict(mml.fields(feature))
            t = packed(f.get(2, b''))
            props = {keys[t[i]]: values[t[i + 1]] for i in range(0, len(t), 2)}
            g, i, x, y, lines = packed(f.get(4, b'')), 0, 0, 0, []
            while i < len(g):
                command, count = g[i] & 7, g[i] >> 3
                i += 1
                if command == 7:
                    continue
                for _ in range(count):
                    x += (g[i] >> 1) ^ -(g[i] & 1)
                    y += (g[i + 1] >> 1) ^ -(g[i + 1] & 1)
                    i += 2
                    if command == 1:
                        lines.append([])
                    lines[-1].append((x * scale, y * scale))
            out[name].append((f.get(3), props, lines))
    return out


def packed(data):
    i, values = 0, []
    while i < len(data):
        value, i = mml.varint(data, i)
        values.append(value)
    return values


def polygons(rings):
    """A vector tile's polygon rings as GeoJSON polygons: a ring of positive area (clockwise, y down) starts one and
    each ring of negative area after it is one of its holes."""
    out = []
    for ring in rings:
        if len(ring) < 3:
            continue
        area = sum(ax * by - bx * ay for (ax, ay), (bx, by) in zip(ring, ring[1:] + ring[:1]))
        if area > 0:
            out.append([ring + ring[:1]])
        elif area < 0 and out:
            out[-1].append(ring + ring[:1])
    return [{'type': 'Polygon', 'coordinates': p} for p in out]


def band(lines, width, cap='flat', join='mitre'):
    """Lines as one shape width cells across: MapLibre's butt caps and mitred joins, or the canvas's round ones."""
    shapes = [shapely.LineString(line) for line in lines if len(line) > 1]
    if not shapes:
        return None
    return shapely.buffer(shapely.MultiLineString(shapes), width / 2, cap_style=cap, join_style=join, mitre_limit=2)


def water_cells(get, x0, y0, width, height):
    """The water plane over cells [x0, x0 + width) × [y0, y0 + height) of zoom 13 from the zoom-14 vector tiles under
    it (`get(x, y)`: a tile's bytes, or None where there is none): land, water and streams, as js/water.js's
    waterStyle() draws them. A zoom-14 tile is 256 cells a side."""
    fills, rivers, streams, piers, decks = [], [], [], [], []
    s = 256 / EXTENT
    for ty in range(y0 // 256, (y0 + height - 1) // 256 + 1):
        for tx in range(x0 // 256, (x0 + width - 1) // 256 + 1):
            data = get(tx, ty)
            if not data:
                continue
            dx, dy = tx * 256 - x0, ty * 256 - y0
            at = lambda line: [(dx + x * s, dy + y * s) for x, y in line]
            layers = mvt(data, ('water', 'waterway', 'transportation'))
            for kind, props, lines in layers['water']:
                if kind == 3 and props.get('class') != 'swimming_pool':
                    fills.extend(polygons([at(r) for r in lines]))
            for kind, props, lines in layers['waterway']:
                if kind != 2 or props.get('brunnel') == 'tunnel':
                    continue
                if props.get('class') in ('river', 'canal'):
                    rivers.extend(at(line) for line in lines)
                elif props.get('class') == 'stream' and props.get('intermittent') != 1:
                    streams.extend(at(line) for line in lines)
            for kind, props, lines in layers['transportation']:
                if props.get('class') == 'pier':
                    # a line, or an area's rings, closed (the tile leaves out the last point): MapLibre strokes both
                    piers.extend(at(line + line[:1] if kind == 3 else line) for line in lines)
                    if kind == 3:
                        decks.extend(polygons([at(r) for r in lines]))  # and the area itself: no way through a marina's deck
    shape = (height, width)
    out = np.zeros(shape, np.uint8)
    shapes = [(g, WATER) for g in fills] + [(g, WATER) for g in [band(rivers, 3)] if g is not None]
    if shapes:
        out = rasterize(shapes, shape, dtype='uint8')
    if streams:
        s = rasterize([(band(streams, 2), 1)], shape, dtype='uint8')
        out[(s == 1) & (out == LAND)] = STREAM  # (the hidden map draws a stream over a lake too: here the lake stays)
    if piers:
        out[rasterize([(band(piers, 2), 1)] + [(g, 1) for g in decks], shape, dtype='uint8') == 1] = LAND
    return out


# The other planes, from Polku's OSM data (the release's hazards, barriers and wetlands products)

def elements(paths):
    """Every element in the archives, once: an element crossing tiles, or in two countries' releases, is in several."""
    seen = {}
    for path in paths:
        with open(path, 'rb') as stream:
            for _, data in all_tiles(MmapSource(stream)):
                for element in json.loads(gzip.decompress(data))['elements']:
                    seen[element['type'], element['id']] = element
    return list(seen.values())


def line_of(element):
    return [world(p['lon'], p['lat']) for p in element.get('geometry') or []]


def closed(line):
    return len(line) > 3 and line[0] == line[-1]


def disc(x, y, metres):
    return shapely.Point(x, y).buffer(max(1.5, cells(metres, y)), 16)


def outlined(line, metres, fill=True, cap='round'):
    """A way as the canvas draws it: filled when closed (and fill), and stroked metres either side."""
    width = 2 * max(1.5, cells(metres, line[0][1]))
    shape = band([line], width, cap, 'round')
    if fill and closed(line):
        shape = shapely.union(shape, shapely.Polygon(line).buffer(0))
    return shape


def stitch(ways):
    """Ways joined into closed rings, as js/waterdata.js's reedTile() joins a reedbed's members."""
    rings, open_ = [], []
    for way in ways:
        if len(way) >= 4 and way[0] == way[-1]:
            rings.append(way)
        elif len(way) > 1:
            open_.append(list(way))
    while open_:
        ring = open_.pop(0)
        while not (len(ring) >= 4 and ring[0] == ring[-1]):
            k = next((k for k, s in enumerate(open_) if ring[-1] in (s[0], s[-1]) or ring[0] in (s[0], s[-1])), None)
            if k is None:
                break
            s = open_.pop(k)
            if s[0] == ring[-1]:
                ring += s[1:]
            elif s[-1] == ring[-1]:
                ring += s[-2::-1]
            elif s[-1] == ring[0]:
                ring = s[:-1] + ring
            else:
                ring = s[:0:-1] + ring
        if len(ring) >= 4 and ring[0] == ring[-1]:
            rings.append(ring)
    return rings


def evenodd(rings):
    """Rings, outer and inner mixed as a reedbed's are, filled even-odd as the canvas fills them."""
    shape = None
    for ring in rings:
        p = shapely.Polygon(ring).buffer(0)
        shape = p if shape is None else shapely.symmetric_difference(shape, p)
    return shape


def hazard_shapes(found):
    """The hazards product's elements as keep-clear and rapids shapes, as js/waterdata.js's hazTile() reads them."""
    clear, rapids = [], []
    for el in found:
        t = el.get('tags', {})
        dry = (t.get('seamark:rock:water_level') or t.get('seamark:obstruction:water_level') or '') in ('dry', 'always_dry')
        kind = 'rapids' if t.get('waterway') == 'rapids' else 'above' if dry else 'hazard'
        if el['type'] == 'node':
            x, y = world(el['lon'], el['lat'])
            if kind == 'rapids':
                rapids.append(disc(x, y, RAPIDS_M))
            else:
                clear.append(disc(x, y, CLEAR_ABOVE if kind == 'above' else CLEAR_POINT))
            continue
        if el['type'] == 'relation':  # (the planet's: a reef or shoal of several ways)
            shape = relation_area(el)
            if shape is not None and not shape.is_empty:
                y = shape.bounds[1]
                (rapids if kind == 'rapids' else clear).append(shape.buffer(0 if kind == 'rapids' else max(1.5, cells(CLEAR_EDGE, y))))
            continue
        line = line_of(el)
        if len(line) < 2:
            continue
        if kind == 'rapids':
            rapids.append(band([line], 2 * max(1.5, cells(RAPIDS_M, line[0][1])), 'round', 'round'))
        else:
            clear.append(outlined(line, CLEAR_EDGE, cap='flat'))
    return clear, rapids


def barrier_kind(t):
    w = t.get('waterway', '')
    if w in BARRIER_KINDS:
        return w
    if w == 'lock_gate' or t.get('lock') == 'yes' and w:
        return 'lock'
    if t.get('canoe') == 'portage' or t.get('portage') == 'yes' or w == 'portage':
        return 'portage'
    return ''


def barrier_shapes(found):
    """The barriers product's elements: river barriers (their points kept for the chords across the river), locks
    and portages, as js/waterdata.js's barriersTile() reads them."""
    points, barrier, locks, portage = [], [], [], []
    for el in found:
        kind = barrier_kind(el.get('tags', {}))
        if not kind:
            continue
        if el['type'] == 'node':
            x, y = world(el['lon'], el['lat'])
            if kind in BARRIER_KINDS:
                points.append((x, y))
            elif kind == 'lock':
                locks.append(disc(x, y, LOCK_M))
            continue
        if el['type'] == 'relation':
            shape = relation_area(el)
            if shape is not None and not shape.is_empty and kind != 'portage':
                metres = BARRIER_M if kind in BARRIER_KINDS else LOCK_M
                (barrier if kind in BARRIER_KINDS else locks).append(shape.buffer(max(1.5, cells(metres, shape.bounds[1]))))
            continue
        line = line_of(el)
        if len(line) < 2:
            continue
        if kind in BARRIER_KINDS:
            barrier.append(outlined(line, BARRIER_M))
        elif kind == 'lock':
            locks.append(outlined(line, LOCK_M))
        else:
            portage.append(band([line], 2 * max(1.5, cells(PORTAGE_M, line[0][1])), 'round', 'round'))
    return points, barrier, locks, portage


def relation_area(el):
    """A multipolygon's area from its member ways, or None."""
    ways = [m for m in el.get('members', []) if m.get('type') == 'way']
    outers = stitch([line_of(m) for m in ways if m.get('role') != 'inner'])
    return evenodd(outers + stitch([line_of(m) for m in ways if m.get('role') == 'inner'])) if outers else None


def reed_shapes(found):
    """The wetlands product's reedbeds as areas, as js/waterdata.js's reedTile() reads them."""
    out = []
    for el in found:
        t = el.get('tags', {})
        if t.get('wetland') != 'reedbed' and t.get('natural') != 'reedbed':
            continue
        if el.get('area'):
            for polygon in el['area']:
                shape = evenodd([[world(lon, lat) for lon, lat in ring] for ring in polygon])
                if shape is not None:
                    out.append(shape)
        elif el['type'] == 'way':
            rings = stitch([line_of(el)])
            if rings:
                out.append(evenodd(rings))
        elif el['type'] == 'relation':
            out.append(relation_area(el))
    return [s for s in out if s is not None and not s.is_empty]


def chord(get, x, y, metres=BARRIER_M):
    """A river barrier at a point, as js/water-search.js's riverChord() draws it: a disc, and the narrowest line
    across the river within CHORD_M either way, bank to bank, metres wide."""
    shapes = [disc(x, y, metres)]
    far, snap = cells(CHORD_M, y), math.ceil(cells(20, y))
    half = int(far) + snap + 2  # (a reach from a snapped point stays in the window, up to Svalbard)
    x0, y0 = int(x) - half, int(y) - half
    water = water_cells(get, x0, y0, 2 * half, 2 * half) != LAND
    u, v = x - x0, y - y0
    n = 2 * half
    inside = lambda a, b: 0 <= a < n and 0 <= b < n
    wet = lambda a, b: inside(a, b) and water[int(b), int(a)]
    eight = ((0, -1), (1, -1), (1, 0), (1, 1), (0, 1), (-1, 1), (-1, 0), (-1, -1))

    def clearance(a, b, cap):
        if not wet(a, b):
            return 0
        best = cap
        for dx, dy in eight:
            t = 1
            while t < best and wet(a + dx * t, b + dy * t):
                t += 1
            best = min(best, t)
        return best

    cu, cv = u, v
    if clearance(cu, cv, 3) < 3:
        best = (0, math.inf)
        for b in range(max(0, math.floor(v - snap)), min(n - 1, math.ceil(v + snap)) + 1):
            for a in range(max(0, math.floor(u - snap)), min(n - 1, math.ceil(u + snap)) + 1):
                d2 = (a - u) ** 2 + (b - v) ** 2
                if d2 > snap * snap or not water[b, a]:
                    continue
                c = clearance(a, b, snap)
                if c > best[0] or c == best[0] and d2 < best[1]:
                    best, cu, cv = (c, d2), a + 0.5, b + 0.5
        if not best[0]:
            return shapes

    def reach(dx, dy):
        t = 0
        while t < far and inside(cu + dx * t, cv + dy * t) and wet(cu + dx * t, cv + dy * t):
            t += 0.5
        return t if t < far and inside(cu + dx * t, cv + dy * t) else math.inf

    found, fallback = None, None
    for k in range(12):
        dx, dy = math.cos(k * math.pi / 12), math.sin(k * math.pi / 12)
        a, b = reach(dx, dy), reach(-dx, -dy)
        if math.isinf(a + b):
            continue
        line = (a + b, (cu + dx * (a + 1.5), cv + dy * (a + 1.5)), (cu - dx * (b + 1.5), cv - dy * (b + 1.5)))
        if not fallback or line[0] < fallback[0]:
            fallback = line
        if a >= 1.5 and b >= 1.5 and (not found or line[0] < found[0]):
            found = line
    line = found or fallback
    if line:
        ends = [(x0 + p[0], y0 + p[1]) for p in line[1:]]
        shapes.append(band([ends], 2 * max(1.5, cells(metres, y))))
    return shapes


# The tiles

def encode(planes, coverage):
    """A tile: MAGIC, VERSION, its side (u16), its coverage (u16: two bits a source, SOURCE_BITS), the count of planes,
    then each plane's id, bits a cell and length (u32), then the planes, each zlib-compressed on its own: its rows, each
    XORed with the row above it (the top row as it is), packed (the first cell in the highest bits). A plane with no
    cells set is left out: it reads as none."""
    heads, bodies = [], []
    for name in sorted(planes, key=lambda k: PLANES[k][0]):
        cells_ = planes[name]
        if not cells_.any():
            continue
        plane_id, bits = PLANES[name]
        require(int(cells_.max()) < 1 << bits, f'{name} holds {int(cells_.max())}, more than {bits} bits')
        per = 8 // bits
        rows = cells_.astype(np.uint8)
        rows[1:] ^= cells_[:-1].astype(np.uint8)  # (the shapes' edges, mostly the same as the row above: 7 % smaller)
        flat = rows.reshape(-1, per)
        packed_ = np.zeros(len(flat), np.uint8)
        for k in range(per):
            packed_ |= flat[:, k] << (8 - bits * (k + 1))
        body = zlib.compress(packed_.tobytes(), 9)
        heads.append(struct.pack('<BBI', plane_id, bits, len(body)))
        bodies.append(body)
    side = next(iter(planes.values())).shape[0]
    return MAGIC + struct.pack('<BHHB', VERSION, side, coverage, len(heads)) + b''.join(heads) + b''.join(bodies)


def decode(data):
    """A tile's coverage and its planes, {name: side × side cells}."""
    require(data[:4] == MAGIC, 'Not a water tile')
    version, side, coverage, count = struct.unpack_from('<BHHB', data, 4)
    require(version == VERSION, f'Water tile version {version}')
    at, heads = 10 + 6 * count, [struct.unpack_from('<BBI', data, 10 + 6 * k) for k in range(count)]
    planes = {}
    for plane_id, bits, length in heads:
        raw = np.frombuffer(zlib.decompress(data[at:at + length]), np.uint8)
        at += length
        per = 8 // bits
        unpacked = np.stack([(raw >> (8 - bits * (k + 1))) & ((1 << bits) - 1) for k in range(per)], 1)
        planes[NAMES[plane_id]] = np.bitwise_xor.accumulate(unpacked.reshape(side, side), 0)
    return coverage, planes


def coverage_bits(**sources):
    return sum(level << (2 * SOURCE_BITS[name]) for name, level in sources.items())


def covered(coverage, source):
    return coverage >> (2 * SOURCE_BITS[source]) & 3


def coarser(children):
    """A zoom-10 tile's planes from its 8 × 8 zoom-13 tiles' ({(dx, dy): planes}, a tile not built left out): each
    coarse cell the 8 × 8 cells under it. Water if any of them is (a stream if any is and none is water), so a narrow
    strait stays open; a costlier plane only where all their water has it, a cheaper one where any cell has it, and
    the fairway the least class of their water's, so a coarse cell never costs more than the cheapest way through."""
    k = SIZE // 8  # coarse cells a child gives
    out = {}
    for (dx, dy), planes in children.items():
        water = planes['water'].reshape(k, 8, k, 8).transpose(0, 2, 1, 3).reshape(k, k, 64)
        wet = water != LAND
        part = {'water': np.where(wet.any(2) & (water == WATER).any(2), WATER, np.where(wet.any(2), STREAM, LAND))}
        for name, cells_ in planes.items():
            if name == 'water':
                continue
            c = cells_.reshape(k, 8, k, 8).transpose(0, 2, 1, 3).reshape(k, k, 64)
            if name in CHEAPER:
                part[name] = c.max(2)
            elif name == 'fair':
                part[name] = np.where(wet, c, 255).min(2) % 255  # (no water under it: none)
            else:
                part[name] = (np.where(wet, c, 1).min(2) * wet.any(2)).astype(np.uint8)
        for name, cells_ in part.items():
            out.setdefault(name, np.zeros((SIZE, SIZE), np.uint8))[dy * k:(dy + 1) * k, dx * k:(dx + 1) * k] = cells_
    return out


class Shapes:
    """A plane's shapes in zoom-13 world cells, found by the box they cross."""
    def __init__(self, shapes):
        self.shapes = np.array([s for s in shapes if s is not None and not s.is_empty], dtype=object)
        self.tree = shapely.STRtree(self.shapes)

    def crossing(self, x0, y0, side):
        return self.tree.query(shapely.box(x0, y0, x0 + side, y0 + side))

    def burn(self, x0, y0, side):
        hits = self.crossing(x0, y0, side)
        if not len(hits):
            return None
        return rasterize([(s, 1) for s in self.shapes[hits]], (side, side), transform=Affine.translation(x0, y0),
                         dtype='uint8')


STATE = {}  # what a worker holds: the OpenFreeMap archive, the planes' shapes and the tiles' coverage


class Local:
    """A local archive's tiles by z, x, y, its leaf directories read once each (pmtiles' Reader reads them every
    time); None where it has none."""
    def __init__(self, path):
        self.source = MmapSource(open(path, 'rb'))
        self.header = deserialize_header(self.source(0, 127))
        self.leaves = {}

    def directory(self, offset, length):
        key = offset, length
        if key not in self.leaves:
            if len(self.leaves) > 256:
                self.leaves.clear()
            self.leaves[key] = deserialize_directory(self.source(offset, length))
        return self.leaves[key]

    def get(self, z, x, y):
        h, tile = self.header, zxy_to_tileid(z, x, y)
        directory = self.directory(h['root_offset'], h['root_length'])
        for _ in range(4):
            entry = find_tile(directory, tile)
            if entry is None:
                return None
            if entry.run_length:
                return self.source(h['tile_data_offset'] + entry.offset, entry.length)
            directory = self.directory(h['leaf_directory_offset'] + entry.offset, entry.length)
        raise ValueError('Leaves nested deeper than 4')


def open_state(ofm, shapes, osm_cover, whole=('openfreemap',)):
    STATE.clear()
    STATE['whole'] = dict.fromkeys(whole, WHOLE)  # the sources looked at for every tile
    STATE['ofm'] = Local(ofm)
    STATE['shapes'], STATE['osm'] = shapes, osm_cover
    STATE['memo'] = {}


def ofm_tile(x, y):
    return STATE['ofm'].get(14, x, y)


def tile_planes(x, y):
    """Tile x, y's planes at zoom 13."""
    kids = tuple(ofm_tile(2 * x + i, 2 * y + j) for j in (0, 1) for i in (0, 1))
    memo = STATE['memo']
    key = hash(kids)  # the open sea's tiles are the same bytes: drawn once
    if key not in memo:
        if len(memo) > 4096:
            memo.clear()
        memo[key] = water_cells(ofm_tile, x * SIZE, y * SIZE, SIZE, SIZE)
    planes = {'water': memo[key]}
    for name, shapes in STATE['shapes'].items():
        burnt = shapes.burn(x * SIZE, y * SIZE, SIZE)
        if burnt is not None:
            planes[name] = burnt
    return planes


def block(args):
    """A zoom-10 block: its 64 zoom-13 tiles and its coarse tile, as [(z, x, y, bytes)]."""
    x10, y10 = args
    done, children = [], {}
    osm = STATE['osm']
    # nothing but open sea, or land with no water: drawn and packed once for all such blocks
    alike = {ofm_tile(x10 * 16 + i, y10 * 16 + j) for j in range(16) for i in range(16)}
    seen = {osm.get((x10 * 8 + dx, y10 * 8 + dy), NONE) for dy in range(8) for dx in range(8)}
    key = 'block', *alike, *seen
    if len(key) == 3 and not any(len(s.crossing(x10 * SIZE * 8, y10 * SIZE * 8, SIZE * 8)) for s in STATE['shapes'].values()):
        if key not in STATE['memo']:
            planes = {'water': water_cells(ofm_tile, x10 * 8 * SIZE, y10 * 8 * SIZE, SIZE, SIZE)}
            STATE['memo'][key] = [encode(p, coverage_bits(**STATE['whole'], osm=key[2])) for p in (
                planes, coarser({(dx, dy): planes for dy in range(8) for dx in range(8)}))]
        fine, coarse = STATE['memo'][key]
        return [(Z, x10 * 8 + dx, y10 * 8 + dy, fine) for dy in range(8) for dx in range(8)] + [(COARSE, x10, y10, coarse)]
    for dy in range(8):
        for dx in range(8):
            x, y = x10 * 8 + dx, y10 * 8 + dy
            planes = tile_planes(x, y)
            children[dx, dy] = planes
            done.append((Z, x, y, encode(planes, coverage_bits(**STATE['whole'], osm=osm.get((x, y), NONE)))))
    levels = [osm.get((x10 * 8 + dx, y10 * 8 + dy), NONE) for dy in range(8) for dx in range(8)]
    level = WHOLE if min(levels) == WHOLE else PART if max(levels) else NONE
    done.append((COARSE, x10, y10, encode(coarser(children), coverage_bits(**STATE['whole'], osm=level))))
    return done


def chord_job(point):
    return chord(ofm_tile, *point)


# What to build

def outlines(countries=COUNTRIES):
    """The countries' coverage polygons (data/<country>-coverage.geojson), as the OSM data's, in world cells."""
    shapes = []
    for country in countries:
        shape = shapely.geometry.shape(json.loads((DATA / f'{country}-coverage.geojson').read_bytes()))
        shapes.append(shapely.transform(shape, lambda c: np.array([world(lon, lat) for lon, lat in c])))
    return shapely.union_all(shapes)


def boxed(box):
    """A box in degrees (west, south, east, north) in world cells."""
    return shapely.box(*world(box[0], box[3]), *world(box[2], box[1]))


def blocks(cover):
    """The zoom-10 blocks the area (in world cells) touches, sorted."""
    step = SIZE * 8
    x0, y0, x1, y1 = cover.bounds
    shapely.prepare(cover)
    return sorted((bx, by) for by in range(int(y0 // step), int(y1 // step) + 1)
                  for bx in range(int(x0 // step), int(x1 // step) + 1)
                  if cover.intersects(shapely.box(bx * step, by * step, (bx + 1) * step, (by + 1) * step)))


def levels(found, outline):
    """Each zoom-13 tile's coverage by the OSM data, whose countries' outline is given: WHOLE, or PART where the
    outline's edge crosses it (a tile outside it isn't listed)."""
    shapely.prepare(outline)
    level = {}
    for bx, by in found:
        tiles = [(bx * 8 + dx, by * 8 + dy) for dy in range(8) for dx in range(8)]
        boxes = shapely.box(*np.array([(x * SIZE, y * SIZE, (x + 1) * SIZE, (y + 1) * SIZE) for x, y in tiles]).T)
        whole, part = shapely.contains(outline, boxes), shapely.intersects(outline, boxes)
        level.update({t: WHOLE if w else PART for t, w, p in zip(tiles, whole, part) if p})
    return level


def children(found):
    """The zoom-14 tile IDs under the blocks, sorted."""
    return sorted(zxy_to_tileid(14, bx * 16 + i, by * 16 + j) for bx, by in found for j in range(16) for i in range(16))


def corner(x, y, z=COARSE):
    n = 2 ** z
    return x / n * 360 - 180, math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / n))))


def bounds(found):
    """The blocks' bounds in degrees, west, south, east, north."""
    west, north = corner(min(b[0] for b in found), min(b[1] for b in found))
    east, south = corner(max(b[0] for b in found) + 1, max(b[1] for b in found) + 1)
    return west, south, east, north


def fetch(cover, remote=None):
    """OpenFreeMap's zoom-14 tiles under the blocks the area (world cells) touches, into SOURCES/ofm-14.pmtiles, and
    beside it which build they are."""
    found = blocks(cover)
    require(found, 'No blocks to build')
    version = basemap.version()
    remote = remote or extract.Remote(basemap.PLANET.format(version=version))
    out = SOURCES / 'ofm-14.pmtiles'
    out.parent.mkdir(parents=True, exist_ok=True)
    count = extract.extract(remote, bounds(found), 14, out, {'name': 'OpenFreeMap, zoom 14', 'attribution': CREDIT},
                            children(found))
    out.with_suffix('.json').write_text(json.dumps({'version': version, 'url': remote.url, 'tiles': count,
                                                    'timestamp': remote.modified()}, sort_keys=True))
    print(f'{count} zoom-14 tiles under {len(found)} blocks', flush=True)


OSM = 'https://data.polkumap.com/polku-osm'  # Polku's live OSM data, whose hazards, barriers and reedbeds the app reads
PRODUCTS = ('hazards', 'barriers', 'wetlands')


def fetch_osm(base=OSM):
    """The live OSM release's hazards, barriers and wetlands, each country's cells into SOURCES/osm/<country>/<kind>/,
    and the release's name and the countries it has all three for (the ones its planes say were looked at) into
    SOURCES/osm/release.json."""
    manifest = json.loads(publish.get(f'{base}/current.json'))
    folder, count, seen = SOURCES / 'osm.new', 0, set()  # (in place of the last fetch only once this one is whole)
    shutil.rmtree(folder, ignore_errors=True)
    for dataset in manifest['datasets'].values():
        if dataset.get('kind') not in PRODUCTS:
            continue
        require(dataset.get('format') == publish.CELLS, f"{dataset['kind']} isn't in cells")
        entry = publish.index_entry(dataset)
        out = folder / dataset['country'] / dataset['kind']
        out.mkdir(parents=True, exist_ok=True)
        for cell in publish.cells_of(publish.get(f"{base}/{entry['path']}"), entry):
            body = publish.get(f"{base}/{publish.shared_path(cell)}", (0, cell["bytes"], cell["bytes"]))
            require(hashlib.sha256(body).hexdigest() == cell["sha256"], f"{cell['path']} differs from its index")
            (out / f"{cell['sha256']}.pmtiles").write_bytes(body)
            count += 1
            seen.add((dataset['country'], dataset['kind']))
    countries = sorted(c for c in COUNTRIES if all((c, kind) in seen for kind in PRODUCTS))
    require(countries, f"No country has all of {', '.join(PRODUCTS)} in OSM release {manifest['release']}")
    (folder / 'release.json').write_text(json.dumps({'release': manifest['release'], 'url': f'{base}/current.json',
                                                     'countries': countries}))
    shutil.rmtree(SOURCES / 'osm', ignore_errors=True)
    folder.rename(SOURCES / 'osm')
    print(f"{count} cells of OSM release {manifest['release']}, all of it for {', '.join(countries)}", flush=True)


def osm_shapes(folder=None):
    """The planes' shapes from the OSM release's cells in folder (SOURCES/osm/), the barriers' points, and the
    release's record (its name and its countries), or None where there is none."""
    folder = Path(folder or SOURCES / 'osm')
    found = {kind: sorted(folder.glob(f'*/{kind}/*.pmtiles')) for kind in PRODUCTS}
    release = json.loads((folder / 'release.json').read_text()) if (folder / 'release.json').exists() else None
    return *plane_shapes(*(elements(found[kind]) for kind in PRODUCTS)), release


WFS = 'https://wfs.geonorge.no/skwms1/wfs.dybdedata'  # Kartverket's Sjøkart - Dybdedata: Norway's sea, Svalbard's too
DYBDEDATA = 'http://skjema.geonorge.no/SOSI/produktspesifikasjon/Dybdedata/20201001'


def fetch_shoals():
    """Norway's shoals (Grunne) under SHALLOW_DEPTH at chart datum, as [longitude, latitude], into SOURCES/shoals.json."""
    query = {'service': 'WFS', 'version': '2.0.0', 'request': 'GetFeature', 'typeNames': 'app:Grunne',
             'srsName': 'urn:ogc:def:crs:EPSG::4258', 'count': 1_000_000,
             'filter': f'<fes:Filter xmlns:fes="http://www.opengis.net/fes/2.0" xmlns:app="{DYBDEDATA}"><fes:PropertyIsLessThan>'
                       f'<fes:ValueReference>app:dybde</fes:ValueReference><fes:Literal>{SHALLOW_DEPTH}</fes:Literal>'
                       '</fes:PropertyIsLessThan></fes:Filter>'}

    def ask(kind, tries=2):
        try:
            with urllib.request.urlopen(f'{WFS}?{urlencode({**query, "resultType": kind})}', timeout=120) as answer:
                return ElementTree.parse(answer).getroot()
        except (OSError, http.client.HTTPException, ElementTree.ParseError) as error:
            if tries == 1:
                raise
            print(f'Kartverket: {error}; one retry in a minute', flush=True)
            time.sleep(60)
            return ask(kind, tries - 1)

    there = int(ask('hits').get('numberMatched'))  # (the answer itself doesn't say how many there should be)
    points = [[float(v) for v in reversed(pos.text.split())]
              for pos in ask('results').iter('{http://www.opengis.net/gml/3.2}pos')]
    require(len(points) == there >= FEWEST_SHOALS, f'{len(points)} of {there} shoals came')
    west, south, east, north = BOX
    require(all(west < lon < east and south < lat < north for lon, lat in points), 'A shoal lies outside Norway')
    SOURCES.mkdir(exist_ok=True)
    (SOURCES / 'shoals.json').write_text(json.dumps(points))
    print(f'{len(points)} shoals in Norway', flush=True)


def shoal_shapes(points):
    return [disc(*world(lon, lat), SHALLOW_M) for lon, lat in points]


def plane_shapes(hazards, barriers, wetlands):
    """The planes' shapes from the products' elements, and the barriers' points."""
    clear, rapids = hazard_shapes(hazards)
    points, barrier, locks, portage = barrier_shapes(barriers)
    return {'clear': clear, 'rapids': rapids, 'barrier': barrier, 'locks': locks, 'portage': portage,
            'reeds': reed_shapes(wetlands)}, points


FORK = multiprocessing.get_context('fork')  # the workers share the shapes rather than each pickling them


def draw(ofm, found, shapes, points, level):
    """The blocks' tiles, {zoom: {tile id: bytes}}, from OpenFreeMap's archive and the planes' shapes, the barriers'
    points drawn bank to bank. `level`: the OSM data's coverage of each tile."""
    open_state(ofm, {}, {})
    with FORK.Pool(os.cpu_count()) as pool:
        for k, drawn in enumerate(pool.imap_unordered(chord_job, points, 64), 1):
            shapes['barrier'].extend(drawn)
            if k % 2000 == 0:
                print(f'{k} of {len(points)} barriers across their rivers', flush=True)
    open_state(ofm, {name: Shapes(s) for name, s in shapes.items() if s}, level,
               ('openfreemap', 'kartverket') if 'shallow' in shapes else ('openfreemap',))
    tiles = {Z: {}, COARSE: {}}
    with FORK.Pool(os.cpu_count()) as pool:
        for k, done in enumerate(pool.imap_unordered(block, found, 4), 1):
            for z, x, y, data in done:
                tiles[z][zxy_to_tileid(z, x, y)] = data
            if k % 200 == 0:
                print(f'{k} of {len(found)} blocks', flush=True)
    return tiles


def write(path, z, tiles, box, compression=Compression.NONE, attribution=CREDIT):
    west, south, east, north = box
    with open(path, 'wb') as stream:
        writer = Writer(stream)
        for tile_id in sorted(tiles):
            writer.write_tile(tile_id, tiles[tile_id])
        writer.finalize({'tile_type': TileType.UNKNOWN, 'tile_compression': compression,
                         'min_lon_e7': round(west * 1e7), 'min_lat_e7': round(south * 1e7),
                         'max_lon_e7': round(east * 1e7), 'max_lat_e7': round(north * 1e7)},
                        {'name': f'Water, zoom {z}', 'attribution': attribution})


def make(output, cover, now=None):
    """The release of the area (world cells) from SOURCES: an archive a zoom (13 and the coarse 10), the licence and
    the manifest. The OSM data's planes are drawn where its countries' outlines cover a tile, and say so."""
    output = Path(output)
    require(not output.exists(), 'The release folder exists')
    ofm = SOURCES / 'ofm-14.pmtiles'
    require(ofm.exists(), f'{ofm} is missing: run fetch first')
    source = json.loads(ofm.with_suffix('.json').read_text())
    found = blocks(cover)
    require(found, 'No blocks to build')
    shapes, points, release = osm_shapes()
    shapes['shallow'] = shoal_shapes(json.loads((SOURCES / 'shoals.json').read_text()))
    built = set(found)
    points = [p for p in points if (int(p[0] // (SIZE * 8)), int(p[1] // (SIZE * 8))) in built]
    level = levels(found, outlines(release['countries'])) if release else {}  # (no OSM data: its planes weren't looked at)
    tiles = draw(ofm, found, shapes, points, level)
    output.mkdir(parents=True)
    west, south, east, north = bounds(found)
    counts, attribution = {}, f'{CREDIT} {KARTVERKET}'
    for z in (COARSE, Z):
        write(output / f'water-{z}.pmtiles', z, tiles[z], (west, south, east, north), attribution=attribution)
        counts[z] = len(tiles[z])
    fields = {'source': {'openfreemap': source, 'osm': release, 'shoals': WFS}, 'attribution': attribution, 'license': 'ODbL',
              'planes': {name: {'id': i, 'bits': b} for name, (i, b) in PLANES.items()}, 'sources': SOURCE_BITS,
              'tile_size': SIZE, 'format': VERSION}
    licence = LICENSE.format(ofm=source['version'], osm=release or 'none') + SHOALS_LICENSE
    return extract.manifest(output, 'water', counts, {'LICENSE.txt': licence.encode()}, fields,
                            (west, south, east, north), now or datetime.now(timezone.utc))


def area(box):
    """What a build of the box covers: the countries' coverage inside it."""
    return shapely.intersection(outlines(), boxed(box))


def build(output, box):
    return make(output, area(box))


def places(folder=None):
    """The recorded places' windows (tools/fixtures/water-grids/), in world cells."""
    return shapely.union_all([shapely.box(*(v * CELLS for v in recorded(path)[0]['merc']))
                              for path in sorted(Path(folder or FIXTURES / 'water-grids').glob('*.bin.gz'))])


# The world: every zoom-10 block there is, a part at a time (water-world.yml), its OSM planes from the planet (planet.py)

ROOT, WORLD = 5, (-180, -85.0511, 180, 85.0511)  # a part is whole zoom-5 quadrants


class Everywhere:
    """levels() of the planet: it covers every tile whole."""
    def get(self, *_):
        return WHOLE


def planet_shapes(folder, qx, qy):
    """The planes' shapes, and the barriers' points, over a quadrant and a little round it."""
    from tools.osm_data import builder  # (it needs osmium, which the four countries' jobs don't install)
    path = Path(folder) / f'{qx >> ROOT - 4}-{qy >> ROOT - 4}.jsonl.gz'
    (west, north), (east, south) = corner(qx, qy, ROOT), corner(qx + 1, qy + 1, ROOT)
    near, found = 0.05, []
    if path.exists():
        with gzip.open(path) as lines:
            for el in map(json.loads, lines):
                at = [el] if el['type'] == 'node' else el.get('geometry') or [p for m in el['members'] for p in m['geometry']]
                if min(p['lon'] for p in at) < east + near and max(p['lon'] for p in at) > west - near and \
                        min(p['lat'] for p in at) < north + near and max(p['lat'] for p in at) > south - near:
                    found.append(el)
    kinds = [builder.products('node' if el['type'] == 'node' else 'way', el['tags']) for el in found]
    return plane_shapes(*([el for el, k in zip(found, kinds) if kind in k] for kind in ('hazards', 'barriers')),
                        [el for el in found if builder.is_reedbed(el['tags'])])


def world_part(output, part, parts, planet):
    """The part-th of `parts` of the world: its cells in output/files/, by their SHA-256, and in output/rows-<part>.json
    each zoom's rows of the index, with the cells' heads."""
    require((Path(planet) / 'planet.json').exists(), f'{planet} has no planet.json: run planet.py first')
    remote = extract.Remote(basemap.PLANET.format(version=basemap.version()))
    files, rows, ofm = output / 'files', {COARSE: [], Z: []}, output / 'ofm.pmtiles'
    files.mkdir(parents=True)
    count = {'quadrants': 0, 'tiles': 0, 'seconds': 0}
    for qx, qy in [(i % 32, i // 32) for i in range(part, 4 ** ROOT, parts)]:
        began, span = time.time(), 1 << 14 - ROOT
        found = sorted((qx * 32 + dx, qy * 32 + dy) for dy in range(32) for dx in range(32))
        # (a tile more all round, so a river's barrier at the edge is drawn whole)
        wanted = sorted(zxy_to_tileid(14, x, y) for y in range(max(0, qy * span - 1), min(1 << 14, (qy + 1) * span + 1))
                        for x in range(max(0, qx * span - 1), min(1 << 14, (qx + 1) * span + 1)))
        count['quadrants'] += 1
        try:
            extract.extract(remote, bounds(found), 14, ofm, {}, wanted)
        except extract.NoTiles:  # the middle of Antarctica: no cells, as there's no map
            continue
        fetched = time.time()
        shapes, points = planet_shapes(planet, qx, qy)
        x0, y0, side = qx * SIZE * 256, qy * SIZE * 256, SIZE * 256
        points = [p for p in points if x0 <= p[0] < x0 + side and y0 <= p[1] < y0 + side]
        tiles = draw(ofm, found, shapes, points, Everywhere())
        for z in rows:
            path = output / f'water-{z}.pmtiles'
            write(path, z, tiles[z], bounds(found))
            for quadrant, data in cells_module.cells(path, root=(ROOT, qx, qy)):
                name = hashlib.sha256(data).hexdigest()
                (files / f'{name}.pmtiles').write_bytes(data)
                rows[z].append([*quadrant, len(data), name, base64.b64encode(cells_module.head(data)).decode()])
            path.unlink()
            count['tiles'] += len(tiles[z])
        count['seconds'] = round(count['seconds'] + time.time() - began)
        print(f'{qx},{qy}: fetched {ofm.stat().st_size / 1e6:.0f} MB in {fetched - began:.0f} s, built in {time.time() - fetched:.0f} s; '
              f'{sum(r[3] for z in rows for r in rows[z]) / 1e6:.0f} MB so far', flush=True)
        ofm.unlink()
    (output / f'rows-{part}.json').write_text(json.dumps({'rows': rows, 'source': remote.url, 'timestamp': remote.modified(), **count}))


# cells a page of the world's indexes: a phone's first leg waits for a page of each zoom, 45 kB rather than 180
WORLD_PAGE = 32
NAMED = 11  # the zoom of the river barriers' own tiles


def barrier_tiles(planet):
    """The planet's river barriers, locks and portages with their kinds and names, for the app to name those on a
    route: {tile: gzipped JSON}, as js/waterdata.js's barriersTile() keeps them, a tile only where there are some."""
    tiles, seen = {}, set()
    for path in sorted(Path(planet).glob('*.jsonl.gz')):
        with gzip.open(path) as lines:
            for el in map(json.loads, lines):
                kind, name = barrier_kind(el['tags']), el['tags'].get('name', '')
                if not kind or (el['type'], el['id']) in seen or el['type'] == 'node' and kind == 'portage':
                    continue
                seen.add((el['type'], el['id']))  # (an element is in every file it reaches)
                for line in [[el]] if el['type'] == 'node' else [el['geometry']] if el['type'] == 'way' else [
                        m['geometry'] for m in el['members'] if m['role'] != 'inner']:
                    if len(line) < 2 and el['type'] != 'node':
                        continue
                    at = [(x / SIZE / 2 ** (Z - NAMED), y / SIZE / 2 ** (Z - NAMED)) for x, y in (world(p['lon'], p['lat']) for p in line)]
                    xs, ys = [int(x) for x, _ in at], [int(y) for _, y in at]
                    for x in range(min(xs), max(xs) + 1):
                        for y in range(min(ys), max(ys) + 1):
                            tile = tiles.setdefault((x, y), {'points': [], 'areas': []})
                            if el['type'] == 'node':
                                tile['points'].append([el['lon'], el['lat'], kind, *([name] if name else [])])
                            else:
                                tile['areas'].append({'kind': kind, **({'name': name} if name else {}), 'coords': [[p['lon'], p['lat']] for p in line]})
    return {zxy_to_tileid(NAMED, x, y): gzip.compress(json.dumps(tile, ensure_ascii=False, separators=(',', ':')).encode(), mtime=0)
            for (x, y), tile in tiles.items()}


def gather(folder, planet, output, now=None):
    """The world's release from its parts' rows-*.json in folder and planet.py's folder: the river barriers' cells, each
    dataset's index and its pages, and the manifest. The upload finds the cells the parts made beside them, in output."""
    parts = [json.loads(p.read_text()) for p in sorted(Path(folder).glob('rows-*.json'))]
    require(sum(p['quadrants'] for p in parts) == 4 ** ROOT and len({p['source'] for p in parts}) == 1, 'Parts are missing, or of two builds')
    source = json.loads((Path(planet) / 'planet.json').read_text())
    now = now or datetime.now(timezone.utc)
    release, files, datasets = now.strftime('%Y%m%dT%H%M%SZ'), Path(output), {}
    files.mkdir(parents=True, exist_ok=True)

    def keep(path, body):
        (files / path).write_bytes(body)
        return {'path': path, 'bytes': len(body), 'sha256': hashlib.sha256(body).hexdigest()}

    listed = [keep('LICENSE.txt', LICENSE.format(ofm=parts[0]['source'], osm=source['url']).encode())]
    named, archive, rows = barrier_tiles(planet), files / 'barriers.pmtiles', []
    write(archive, NAMED, named, WORLD, Compression.GZIP)
    for quadrant, data in cells_module.cells(archive):
        rows.append([*quadrant, len(data), hashlib.sha256(data).hexdigest(), base64.b64encode(cells_module.head(data)).decode()])
        (files / f'{rows[-1][4]}.pmtiles').write_bytes(data)
    archive.unlink()
    sets = {('barriers', NAMED): (rows, len(named))} | {
        ('water', z): (sorted(r for p in parts for r in p['rows'][str(z)]), 4 ** z) for z in (COARSE, Z)}
    for (name, z), (rows, count) in sets.items():
        index, pages = cells_module.paged(rows, z, WORLD_PAGE)
        listed.append(keep(f'{name}-{z}{publish.INDEX}', cells_module.encoded(index)))
        listing = []
        for quadrant, page in pages.items():
            body = cells_module.encoded(page)
            listing.append([*quadrant, len(body), hashlib.sha256(body).hexdigest()[:publish.PAGE_NAME]])
            (files / f'{listing[-1][4]}.json').write_bytes(body)
        entry = listed[-1]
        datasets[f'{name}-{z}'] = {'url': entry['path'], 'bytes': entry['bytes'], 'sha256': entry['sha256'], 'zoom': z,
                                  'tiles': count, 'format': publish.CELLS, 'pages': listing}
        print(f'{name}-{z}: {len(rows):,} cells, {sum(r[3] for r in rows):,} bytes, {len(pages)} pages', flush=True)
    result = publish.validate({
        'schema': 1, 'release': release, 'built_at': stamp(now), 'zooms': [COARSE, Z], 'bounds': list(WORLD), 'datasets': datasets,
        'files': listed, 'source': {'openfreemap': {'url': parts[0]['source'], 'timestamp': parts[0]['timestamp']}, 'osm': source},
        'attribution': CREDIT, 'license': 'ODbL', 'planes': {name: {'id': i, 'bits': b} for name, (i, b) in PLANES.items()},
        'sources': SOURCE_BITS, 'tile_size': SIZE, 'format': VERSION})
    (files / 'manifest.json').write_bytes(cells_module.encoded(result))
    return result


def like_live(manifest, live):
    """A build that lost a tenth of a zoom's cells or of a tag's elements since the live release isn't a change in the
    world but a source that came back in part: it isn't uploaded."""
    for name, dataset in live['datasets'].items():  # (an index's bytes go by its cells)
        require(manifest['datasets'].get(name, {}).get('bytes', 0) >= 0.9 * dataset['bytes'], f'{name} is much smaller than the live release\'s')
    tags = manifest['source']['osm']['tags']
    for tag, count in live['source']['osm']['tags'].items():
        require(tags.get(tag, 0) >= 0.9 * count - 10, f'{tag}: {tags.get(tag, 0):,} elements, {count:,} in the live release')


def upload_world(directory):
    """The world's release, its cells beside it, as the candidate in its own folder."""
    require(os.environ.get('OSM_CELLS') == 'true', 'The tiles go up in cells: set OSM_CELLS=true')
    url = publish.product_url(publish.public_url(os.environ.get('OSM_PUBLIC_URL', '')), WORLD_FOLDER)
    live = publish.found(url + '/current.json')
    if live:
        like_live(json.loads((directory / 'manifest.json').read_bytes()), json.loads(live))
    publish.upload(directory, folder=WORLD_FOLDER, budget=WORLD_BUDGET)


# The check: the release against the grids today's router drew

AGREE = 0.99  # of a place's window's cells: water or not, as today's grid


def recorded(path):
    """A grid tools/water_probe.py --record wrote in Polku: its head and its water plane."""
    body = gzip.decompress(Path(path).read_bytes())
    n = struct.unpack('<I', body[:4])[0]
    head = json.loads(body[4:4 + n])
    at, length = head['planes']['type']
    return head, np.frombuffer(body[4 + n + at:4 + n + at + length], np.uint8).reshape(head['H'], head['W'])


def mosaic(reader, x0, y0, x1, y1):
    """The water plane over tiles x0..x1, y0..y1 at zoom 13 from the archive; None if a tile is missing."""
    out = np.zeros(((y1 - y0 + 1) * SIZE, (x1 - x0 + 1) * SIZE), np.uint8)
    for y in range(y0, y1 + 1):
        for x in range(x0, x1 + 1):
            data = reader.get(Z, x, y)
            if data is None:
                return None
            out[(y - y0) * SIZE:(y - y0 + 1) * SIZE, (x - x0) * SIZE:(x - x0 + 1) * SIZE] = decode(data)[1].get(
                'water', 0)
    return out


def joined(water, a, b):
    """Whether cells a and b (row, column; each snapped to water within 20 cells) are joined by water, as A* steps:
    to any of the eight cells round."""
    from rasterio.features import shapes as traced
    ends = []
    for r, c in (a, b):
        r0, c0 = max(0, r - 20), max(0, c - 20)
        near = np.argwhere(water[r0:r + 21, c0:c + 21] != LAND)
        if not len(near):
            return False
        best = near[np.argmin(((near + (r0, c0) - (r, c)) ** 2).sum(1))]
        ends.append(shapely.Point(best[1] + c0 + 0.5, best[0] + r0 + 0.5))
    wet = (water != LAND).astype(np.uint8)
    for geom, _ in traced(wet, mask=wet.astype(bool), connectivity=8):
        g = shapely.geometry.shape(geom)
        if g.covers(ends[0]):
            return g.covers(ends[1])
    return False


def check(release, folder=FIXTURES / 'water-grids'):
    """Each recorded place inside the release's bounds: its window's cells agree with today's grid on water at least AGREE of
    the time (each of today's cells read at its middle), and the leg's ends are joined by water in the tiles at 5 m
    wherever today's grid joins them. Printed as Markdown; ValueError if a place fails."""
    reader = Local(Path(release) / f'water-{Z}.pmtiles')
    bounds = json.loads((Path(release) / 'manifest.json').read_text())['bounds']
    print('| Place | Today\'s cells | Agree | Water today | Water here | Joined today | Joined here |')
    print('|---|---|---|---|---|---|---|')
    failed, seen = [], 0
    for path in sorted(Path(folder).glob('*.bin.gz')):
        head, today = recorded(path)
        mx0, my0, mx1, my1 = (v * CELLS for v in head['merc'])
        tx0, ty0, tx1, ty1 = int(mx0 // SIZE), int(my0 // SIZE), int(mx1 // SIZE), int(my1 // SIZE)
        here = mosaic(reader, tx0, ty0, tx1, ty1)
        if here is None:  # a place outside the release is left out; one inside it with tiles missing fails
            lon, lat, (w, s, e, n) = (mx0 + mx1) / 2 / CELLS * 360 - 180, latitude((my0 + my1) / 2), bounds
            inside = w <= lon <= e and s <= lat <= n  # (the window's middle)
            print(f"| {head['place']} | {'tiles missing' if inside else 'outside the release'} | | | | | |")
            failed += [head['place']] if inside else []
            continue
        seen += 1
        H, W = today.shape
        cols = ((mx0 + (np.arange(W) + 0.5) * (mx1 - mx0) / W) - tx0 * SIZE).astype(int)
        rows = ((my0 + (np.arange(H) + 0.5) * (my1 - my0) / H) - ty0 * SIZE).astype(int)
        sampled = here[rows[:, None], cols[None, :]]
        agree = ((sampled != LAND) == (today != LAND)).mean()
        cell = lambda ll, w, h, sx, sy: (int((world(*ll)[1] - sy) * h), int((world(*ll)[0] - sx) * w))
        ends_today = [cell(p, W / (mx1 - mx0), H / (my1 - my0), mx0, my0) for p in (head['from'], head['to'])]
        ends_here = [cell(p, 1, 1, tx0 * SIZE, ty0 * SIZE) for p in (head['from'], head['to'])]
        was, now = joined(today, *ends_today), joined(here, *ends_here)
        print(f"| {head['place']} | {W} × {H} at {head['res']:.1f} m | {agree:.2%} | {(today != LAND).mean():.1%} | "
              f"{(sampled != LAND).mean():.1%} | {'yes' if was else 'no'} | {'yes' if now else 'no'} |", flush=True)
        if agree < AGREE or was and not now:
            failed.append(head['place'])
    require(seen, f'No recorded place lies inside {release}')
    require(not failed, f'Failed against today\'s grids: {", ".join(failed)}')


BOX = (-11.4, 54.5, 35.6, 81.1)  # west, south, east, north: the four countries' coverage, Svalbard and Jan Mayen too
OWN = {'fetch', 'fetch-osm', 'fetch-shoals', 'places', 'check', 'world', 'gather', 'upload-world'}

if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] in OWN:
        parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
        commands = parser.add_subparsers(dest='command', required=True)
        fetching = commands.add_parser('fetch')
        fetching.add_argument('--box', default=','.join(map(str, BOX)), help='west,south,east,north in degrees')
        fetching.add_argument('--places', action='store_true', help="the recorded places' windows, anywhere")
        commands.add_parser('fetch-osm', help="the live OSM release's hazards, barriers and wetlands")
        commands.add_parser('fetch-shoals', help="Norway's shoals under half a metre, from Kartverket")
        commands.add_parser('places', help="build the recorded places' windows, anywhere").add_argument('output', type=Path)
        checking = commands.add_parser('check')
        checking.add_argument('release', type=Path)
        part = commands.add_parser('world', help="one part of the world's cells, the OSM planes from planet.py's folder")
        part.add_argument('output', type=Path)
        part.add_argument('--part', required=True, help='which part of how many: 0/20 is the first of twenty')
        part.add_argument('--planet', type=Path, required=True)
        gathering = commands.add_parser('gather', help="the world's index and manifest from its parts' rows and planet.py's folder")
        gathering.add_argument('parts', type=Path)
        gathering.add_argument('planet', type=Path)
        gathering.add_argument('output', type=Path)
        commands.add_parser('upload-world', help="upload gather's release as the candidate").add_argument('directory', type=Path)
        args = parser.parse_args()
        try:
            if args.command == 'fetch':
                box = tuple(float(value) for value in args.box.split(','))
                require(len(box) == 4 and box[0] < box[2] and box[1] < box[3], 'The box is west,south,east,north')
                fetch(places() if args.places else area(box))
            elif args.command == 'fetch-osm':
                fetch_osm()
            elif args.command == 'fetch-shoals':
                fetch_shoals()
            elif args.command == 'places':
                make(args.output, places())
            elif args.command == 'world':
                world_part(args.output, *map(int, args.part.split('/')), args.planet)
            elif args.command == 'gather':
                gather(args.parts, args.planet, args.output)
            elif args.command == 'upload-world':
                upload_world(args.directory)
            else:
                check(args.release)
        except Exception as error:
            parser.exit(1, f'{args.command} failed: {error}\n')
        print(f'{args.command}: done')
    else:
        extract.main(__doc__, FOLDER, BUDGET, BOX, build)
