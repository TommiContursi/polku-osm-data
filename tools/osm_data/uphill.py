"""Uphill difficulty as vector tiles for Polku's map (Polku #1828): the trails cut into pieces of about 25 m, each graded
from Polku's terrain copy and pointing uphill, so every trail has one grade at every zoom and the phone works nothing out.
OSM's mtb:scale:uphill wins where it's tagged. The same grading as Polku's js/uphill.js (grade()), js/dem.js and
js/analysis.js; the terrain at zoom 12, the copy's last, where the phone reads 13 and 14."""

from collections import OrderedDict
from functools import partial
import gzip
import http.client
import json
import math
from multiprocessing import get_context
import os
import re
import time
import urllib.request

import numpy as np
from pmtiles.reader import MemorySource, MmapSource, Reader, all_tiles
from rasterio.io import MemoryFile

from tools.osm_data import trailtiles
from tools.osm_data.mml import AGENT

ZOOMS = range(12, 14)
LAYER = 'uphill'
OPTIONS = ['--low-detail=11', '--coalesce', '--reorder']
TERRAIN = 'https://data.polkumap.com/polku-terrain/current.json'
TERRAIN_ZOOM = 12
STEP, SMOOTH, PIECE, SHORTEST = 8, 24, 25, 8  # metres: between samples, smoothed over, a piece, the shortest piece graded
RADIUS = 6371008.8
LIMITS = [10, 15, 20, 25, 30]  # percent, where difficulties 1-5 start
LOOSE = {'gravel', 'sand', 'rock', 'pebblestone', 'ground', 'dirt', 'earth', 'mud', 'grass', 'unpaved', 'wood', 'roots'}
UNPAVED = LOOSE | {'compacted', 'fine_gravel', 'grass_paver', 'gravel_turf', 'ice', 'salt', 'snow', 'woodchips'}  # (OpenMapTiles')


class Terrain:
    """The terrain copy's heights at TERRAIN_ZOOM, read a cell (1 MiB at most) at a time."""

    def __init__(self, pointer=TERRAIN):
        self.base = pointer.rsplit('/', 1)[0] + '/'
        dataset = json.loads(self.get(pointer))['datasets'][f'terrain-{TERRAIN_ZOOM}']
        self.cells = {tuple(c[:3]): c[4] for c in json.loads(self.get(self.base + dataset['url']))['cells']}
        self.readers, self.tiles = OrderedDict(), OrderedDict()

    @staticmethod
    def get(url):
        for wait in (5, 20, 60, 180, None):  # (a break in the line doesn't cost the week's release)
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent': AGENT}), timeout=60) as response:
                    return response.read()
            except (OSError, http.client.HTTPException) as error:  # (URLError and timeouts are OSErrors)
                if wait is None or getattr(error, 'code', 500) < 500 and error.code != 429:  # (429: asked too often, so later)
                    raise OSError(f'{url}: {error}') from None  # (an HTTPError can't leave a worker process)
                time.sleep(wait)

    def kept(self, cache, key, most, make):
        if key not in cache:
            cache[key] = make()
            if len(cache) > most:
                cache.popitem(last=False)
        cache.move_to_end(key)
        return cache[key]

    def webp(self, x, y):
        """The tile's image, or None where the copy has none."""
        for z in range(TERRAIN_ZOOM, -1, -1):
            name = self.cells.get((z, x >> TERRAIN_ZOOM - z, y >> TERRAIN_ZOOM - z))
            if name:
                reader = self.kept(self.readers, name, 24, lambda: Reader(MemorySource(self.get(f'{self.base}files/{name}.pmtiles'))))
                return reader.get(TERRAIN_ZOOM, x, y)
        return None

    def heights(self, x, y):
        def decode():
            data = self.webp(x, y)
            if data is None:
                return None
            with MemoryFile(data) as file, file.open() as image:
                r, g, b = image.read((1, 2, 3)).astype(np.float32)
            return r * 256 + g + b / 256 - 32768
        return self.kept(self.tiles, (x, y), 48, decode)

    def sample(self, lon, lat):
        """Metres at each point, NaN where there's no terrain (js/dem.js, sample())."""
        n = 2 ** TERRAIN_ZOOM
        fx, fy = (lon + 180) / 360 * n, (1 - np.arcsinh(np.tan(np.radians(lat))) / np.pi) / 2 * n
        tx, ty = fx.astype(int), fy.astype(int)
        out = np.full(len(lon), np.nan)
        for x, y in {*zip(tx.tolist(), ty.tolist())}:
            el = self.heights(x, y)
            if el is None:
                continue
            at = (tx == x) & (ty == y)
            h, w = el.shape
            px, py = np.clip((fx[at] - x) * w - 0.5, 0, w - 1.001), np.clip((fy[at] - y) * h - 0.5, 0, h - 1.001)
            i, j = px.astype(int), py.astype(int)
            u, v = px - i, py - j
            out[at] = (el[j, i] * (1 - u) + el[j, i + 1] * u) * (1 - v) + (el[j + 1, i] * (1 - u) + el[j + 1, i + 1] * u) * v
        out[out <= -500] = np.nan
        return out


def graded(t):
    """Whether the trail colours cover the way (js/uphill.js's filter): no town pavements."""
    h = t.get('highway')
    return h in ('track', 'path', 'bridleway', 'steps') or h is not None and (
        'mtb:scale' in t or t.get('surface') in UNPAVED or forced(t) is not None)


def forced(t):
    """The way's own mtb:scale:uphill, 0-5, or None."""
    found = re.match(r'\s*(\d+)', str(t.get('mtb:scale:uphill') or ''))
    return min(5, int(found[1])) if found else None


def difficulty(grade, t):
    """0-5 (js/analysis.js: uphillClass() with techBump(), a way that isn't a track graded as a path)."""
    c = sum(grade >= least for least in LIMITS)
    if grade >= 6:
        scale = trailtiles.mtb_class(t.get('mtb:scale'))
        scale = 0 if scale == '0-' else scale
        surface = t.get('surface') or ('unpaved' if t['highway'] == 'track' else 'ground')
        if scale >= 3:
            c += 2
        elif scale == 2 or grade >= 10 and surface in LOOSE:
            c += 1
    return min(5, c)


def densify(coords):
    """Points every STEP metres at most, the line's own among them, and each one's metres along it."""
    c = np.asarray(coords, dtype=float)
    k = np.cos(np.radians((c[1:, 1] + c[:-1, 1]) / 2))
    d = RADIUS * np.radians(np.hypot((c[1:, 0] - c[:-1, 0]) * k, c[1:, 1] - c[:-1, 1]))
    n = np.where(d > 0, np.maximum(1, np.ceil(d / STEP)), 0).astype(int)
    leg = np.repeat(np.arange(len(d)), n)
    t = (np.arange(len(leg)) - np.repeat(np.cumsum(n) - n, n) + 1) / n[leg]
    pts = np.vstack([c[:1], c[leg] + (c[leg + 1] - c[leg]) * t[:, None]])
    return pts, np.concatenate([[0.0], (np.cumsum(d) - d)[leg] + d[leg] * t])


def smooth(ele, along):
    """A centred moving average over SMOOTH metres (js/dem.js)."""
    known = np.isfinite(ele)
    total, count = np.concatenate([[0], np.cumsum(np.where(known, ele, 0))]), np.concatenate([[0], np.cumsum(known)])
    lo, hi = np.searchsorted(along, along - SMOOTH / 2, 'left'), np.searchsorted(along, along + SMOOTH / 2, 'right')
    n = count[hi] - count[lo]
    return np.where(n > 0, (total[hi] - total[lo]) / np.maximum(n, 1), np.nan)


def pieces(t, pts, along, ele):
    """The way's pieces, neighbours of one class and direction joined, as (class, steepest %, points uphill)."""
    own, out, i = forced(t), [], 0
    ele, stops = smooth(ele, along).tolist(), along.tolist()
    last = len(stops) - 1
    while i < last:
        j = i + 1
        while j < last and stops[j] - stops[i] < PIECE:
            j += 1
        d, dh = stops[j] - stops[i], ele[j] - ele[i]
        if d >= SHORTEST and math.isfinite(dh):
            g = abs(dh / d) * 100
            c = 5 if t['highway'] == 'steps' else own if own is not None and g >= 4 else difficulty(g, t)
            up = dh >= 0
            if out and out[-1][0] == c and out[-1][2] == up and out[-1][4] == i:
                out[-1][1], out[-1][4] = max(out[-1][1], g), j
            else:
                out.append([c, g, up, i, j])
        i = j
    for c, g, up, i, j in out:
        line = np.round(pts[i:j + 1], 6).tolist()
        yield c, int(g + 0.5), line if up else line[::-1]


def features(ways, terrain):
    """The pieces of the ways ([tags, coordinates]) as features with what Polku's style and hover read."""
    dense = [densify(coords) for _, coords in ways]
    if not dense:
        return
    every = np.vstack([pts for pts, _ in dense])
    heights, at = terrain.sample(every[:, 0], every[:, 1]), 0
    for (t, _), (pts, along) in zip(ways, dense):
        ele, at = heights[at:at + len(pts)], at + len(pts)
        # the band follows the trail's width, as the difficulty band does (Polku #147)
        wide = {} if t['highway'] == 'track' or (wf := trailtiles.HALO_W[trailtiles.width_class(t)]) == 1 else {'wf': wf}
        for c, g, line in pieces(t, pts, along, ele):
            yield {'type': 'Feature', 'properties': {'cls': c, 'grade': g, **wide, **({'osm': True} if forced(t) is not None else {})},
                   'geometry': {'type': 'LineString', 'coordinates': line}}


def batches(archives, size=400):
    """The graded ways of the trails archives once each, in lists of neighbours."""
    seen, batch = set(), []
    for path in archives:
        with open(path, 'rb') as stream:
            for _, data in all_tiles(MmapSource(stream)):
                for e in json.loads(gzip.decompress(data))['elements']:
                    if e['type'] == 'way' and e['id'] not in seen and graded(e['tags']) and len(e['geometry']) > 1:
                        seen.add(e['id'])
                        batch.append((e['tags'], [(p['lon'], p['lat']) for p in e['geometry']]))
                if len(batch) >= size:
                    yield batch
                    batch = []
    if batch:
        yield batch


_terrain = None


def _batch(pointer, ways):
    global _terrain
    _terrain = _terrain or Terrain(pointer)  # (not in the pool's initializer: one that fails is started again for ever)
    return list(features(ways, _terrain))


def build(archives, output, *, attribution, terrain=TERRAIN, workers=2 * os.cpu_count()):
    """`uptiles-<z>.pmtiles` in the folder output (trailtiles.tile())."""
    with get_context('spawn').Pool(workers) as pool:
        rows = (f for part in pool.imap(partial(_batch, terrain), batches(archives), chunksize=1) for f in part)
        return trailtiles.tile(rows, output, 'uptiles', LAYER, ZOOMS, OPTIONS, attribution=attribution)
