#!/usr/bin/env python3
"""The sea's depths far out for Polku's map (Polku #1736), the whole world's at zooms 0–7: bands of depth (`areas`, `d` the
least depth in m) and lines (`lines`, `d` their depth), as GeoJSONSeq for lake-depths.yml's tippecanoe.

    sea_depths.py grid HEIGHTS.npy GEBCO.tif... -- EMODNET.tif...   the heights averaged on one grid of 1/120°
    sea_depths.py cut HEIGHTS.npy WATER.shp OUT.geojsonl            the bands and lines, cut to OpenStreetMap's water

GEBCO's grid is the world's, and EMODnet's takes its place in Europe's seas. OpenStreetMap's water polygons cut the shore,
so no depth lies on land; a lake has none here."""

import json
import math
import sys
from concurrent.futures import ProcessPoolExecutor

import contourpy
import numpy as np
import pyogrio
import rasterio
import shapely
from rasterio.enums import Resampling
from scipy import ndimage

CELL = 120  # the grid's cells in a degree
# the zooms, how many of the grid's cells go into one there, the degrees cut at a time, and the depths of its lines
DEPTHS = [10, 20, 50, 100, 200, 500, 1000, 2000, 3000, 4000, 5000, 6000]
TIERS = [((0, 2), 24, 40, [20, 200, 1000, 2000, 4000, 6000]), ((3, 4), 8, 40, [20, 50, 200, 1000, 2000, 4000, 6000]), ((5, 6), 2, 20, DEPTHS), ((7, 7), 1, 20, DEPTHS)]
PAD = 24  # a cut's extra cells on every side, past what the smoothing reaches
NORTH = 85  # (the squares' first edge; web Mercator's end, HALF, is a little past it)
HALF = 20037508.342789244  # m from the map's middle to its edge
K = HALF / 180
SQUARE = HALF / 64  # OpenStreetMap's water is split on 128 × 128 of these


def mercator(xy):
    return np.column_stack([xy[:, 0] * K, np.degrees(np.log(np.tan(np.pi / 4 + np.radians(np.clip(xy[:, 1], -86, 86)) / 2))) * K])


def degrees(xy):
    return np.column_stack([xy[:, 0] / K, np.degrees(2 * np.arctan(np.exp(np.radians(xy[:, 1] / K))) - np.pi / 2)])


def grid(out, gebco, emodnet):
    """Every source's heights averaged on one grid from 180° W, 90° N; the first ones cover the world."""
    g = np.lib.format.open_memmap(out, 'w+', 'f2', (180 * CELL, 360 * CELL))
    g[:] = np.nan
    for name in [*gebco, *emodnet]:
        with rasterio.open(name) as f:
            b = f.bounds
            # the grid's cells that lie whole in the file
            x0, x1 = math.ceil((b.left + 180) * CELL - 1e-3), math.floor((b.right + 180) * CELL + 1e-3)
            y0, y1 = math.ceil((90 - b.top) * CELL - 1e-3), math.floor((90 - b.bottom) * CELL + 1e-3)
            for y in range(y0, y1, 1200):  # (a file at once would be 3.7 GB)
                to = min(y + 1200, y1)
                window = rasterio.windows.from_bounds(x0 / CELL - 180, 90 - to / CELL, x1 / CELL - 180, 90 - y / CELL, f.transform)
                v = f.read(1, window=window, out_shape=(to - y, x1 - x0), resampling=Resampling.average, masked=True).astype('f4').filled(np.nan)
                ok = np.isfinite(v) if name in gebco else v < 0  # (EMODnet's land isn't all there)
                g[y:to, x0:x1][ok] = v[ok]
    if np.isnan(g[:: CELL // 4, :: CELL // 4]).any():
        raise SystemExit('The grid has gaps: a part of GEBCO is missing')


def smoothed(heights, fine):
    """Depths in m from `heights`, land included: it takes the nearest sea's, so a band runs on under the shore, which the
    water polygons cut. The deep sea is smoothed more: its small hills are noise from afar."""
    land = ~(heights < 0)
    if land.all():
        return None
    nearest = ndimage.distance_transform_edt(land, return_distances=False, return_indices=True)
    d = np.log(np.maximum(-heights[tuple(nearest)], 1))
    near, far = ndimage.gaussian_filter(d, 0.8), ndimage.gaussian_filter(d, 5 if fine else 3)
    deep = np.clip((far - math.log(300)) / math.log(5), 0, 1)
    return np.exp(near * (1 - deep) + far * deep)


def pieces(water, box):
    """OpenStreetMap's water in `box`, each place once: its pieces overlap by some 100 m, which would show twice as dark,
    so each is cut to its own square."""
    b = shapely.bounds(water)
    i, j = (np.floor((b[:, a] + b[:, a + 2]) / 2 / SQUARE) for a in (0, 1))
    own = shapely.intersection(shapely.make_valid(water), shapely.box(i * SQUARE, j * SQUARE, (i + 1) * SQUARE, (j + 1) * SQUARE))
    return shapely.make_valid(shapely.intersection(shapely.make_valid(own), box))


def shapes(depths, west, north, step, water, box, lines, pixel):
    """The bands and lines of `depths`, a grid of `step` degrees from `west`, `north`, on `water` inside `box` (web
    Mercator): (layer, d, shape) each. What's under a `pixel` or a few across is left out."""
    ny, nx = depths.shape
    found = contourpy.contour_generator(west + (np.arange(nx) + 0.5) * step, north - (np.arange(ny) + 0.5) * step, depths, fill_type='OuterOffset')
    water = pieces(water, box)
    tree = shapely.STRtree(water)
    for low, high in zip([0, *lines], [*lines, 99999]):
        bands = [shapely.Polygon(p[o[0]:o[1]], [p[a:b] for a, b in zip(o[1:], o[2:])]) for p, o in zip(*found.filled(low, high))]
        if bands:
            bands = shapely.make_valid(shapely.transform(np.array(bands), mercator))
            a, b = tree.query(bands, predicate='intersects')
            # (whole again: the water's squares would be most of a far tile's bytes)
            for p in shapely.get_parts(shapely.union_all(shapely.intersection(bands[a], water[b]))):
                if p.geom_type == 'Polygon' and p.area > pixel * pixel:
                    yield 'areas', low, p
    for depth in lines:
        its = [shapely.LineString(l) for l in found.lines(depth) if len(l) > 1]
        if its:
            its = shapely.transform(np.array(its), mercator)
            a, b = tree.query(its, predicate='intersects')
            for p in shapely.get_parts(shapely.line_merge(shapely.union_all(shapely.intersection(its[a], water[b])))):
                if p.geom_type == 'LineString' and p.length > pixel * (40 if p.is_ring else 12):
                    yield 'lines', depth, p


def cut(job):
    """One tier's square of the world as GeoJSONSeq text."""
    heights, source, (zooms, by, side, lines), w, n = job
    s, step = max(n - side, -NORTH), by / CELL
    g = np.load(heights, mmap_mode='r')
    rows = np.arange(round((90 - n) * CELL) - PAD * by, round((90 - s) * CELL) + PAD * by).clip(0, len(g) - 1)
    # (round the world across 180°)
    part = np.take(g[rows[0]:rows[-1] + 1], np.arange((w + 180) * CELL - PAD * by, (w + side + 180) * CELL + PAD * by), axis=1, mode='wrap').astype('f4')
    part = part[rows - rows[0]]
    part = part.reshape(part.shape[0] // by, by, part.shape[1] // by, by).mean(axis=(1, 3))
    (x0, y0), (x1, y1) = mercator(np.array([[w, s], [min(w + side, 180), n]], float))
    if n == NORTH:
        y1 = HALF  # (MapLibre draws on over the pole only what reaches the tiles' own edge)
    water = shapely.from_wkb(pyogrio.raw.read(source, bbox=(x0, y0, x1, y1), columns=[])[2])
    depths = smoothed(part, by == 1)
    if depths is None or not len(water):
        return ''
    pixel = 2 * HALF / (2 ** zooms[1] * 512)
    return ''.join(json.dumps({
        'type': 'Feature', 'tippecanoe': {'layer': layer, 'minzoom': zooms[0], 'maxzoom': zooms[1]}, 'properties': {'d': d},
        'geometry': json.loads(shapely.to_geojson(shapely.set_precision(shapely.transform(shape, degrees), 1e-6, mode='pointwise'))),
    }) + '\n' for layer, d, shape in shapes(depths, w - PAD * step, n + PAD * step, step, water, shapely.box(x0, y0, x1, y1), lines, pixel))


def main():
    what, heights, *rest = sys.argv[1:]
    if what == 'grid':
        at = rest.index('--')
        return grid(heights, rest[:at], rest[at + 1:])
    source, out = rest
    x0, _, x1, _ = pyogrio.read_bounds(source)[1]
    if abs((x1 - x0).max() / SQUARE - 1) > 0.01:
        raise SystemExit("OpenStreetMap's water is split on other squares than SQUARE: its pieces would overlap")
    jobs = [(heights, source, tier, w, n) for tier in TIERS for n in range(NORTH, -NORTH, -tier[2]) for w in range(-180, 180, tier[2])]
    with ProcessPoolExecutor() as pool, open(out, 'w') as f:
        for done in pool.map(cut, jobs):
            f.write(done)


if __name__ == '__main__':
    main()
