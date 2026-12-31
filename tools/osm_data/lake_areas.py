#!/usr/bin/env python3
"""Depth areas for Polku's map from a lake's surveyed contours (Polku #2005): each lake in Finland's four bands (`c`: 1 under 1.5 m,
2 1.5–3 m, 3 3–10 m, 4 deeper), by the least depth the survey gives there, as a chart's depth area. Inside a contour the water is
at least as deep as it says; inside one round a shoal, as the next one up. Nothing between two contours is guessed, so a lake
whose first contour is at 3 m is all of band 1 outside it; with a deeper first one, that water is left out. On a steep shore a
contour ends at the shore and goes on along it. The shore, drawn apart from the contours, cuts the edges."""

import json
import sys

import numpy as np
import shapely
from shapely.geometry import MultiLineString, MultiPolygon, shape
from shapely.ops import substring

from tools.osm_data.lake_depths import lakes

LIMITS = (1.45, 2.95, 10)  # m (the depths are rounded to 0.1 m: 5 ft is 1.5)
GAP, SHARE = 0.0006, 0.05  # ends this near, in degrees, are joined; and a contour's own, of its length


def joined(lines):
    """One depth's lines with their ends joined to the nearest, each once: a survey's sheets cut them a few metres apart."""
    lines = shapely.get_parts(shapely.line_merge(shapely.multilinestrings(lines)))
    lines = lines[~shapely.is_closed(lines)], lines[shapely.is_closed(lines)]
    ends = np.concatenate([shapely.get_point(lines[0], 0), shapely.get_point(lines[0], -1)])
    a, b = shapely.STRtree(ends).query(ends, predicate='dwithin', distance=GAP)
    a, b = a[a < b], b[a < b]
    free, links = np.ones(len(ends), dtype=bool), []
    for n in np.argsort(shapely.distance(ends[a], ends[b]), kind='stable'):
        if free[a[n]] and free[b[n]]:
            free[a[n]] = free[b[n]] = False
            links.append(shapely.linestrings(shapely.get_coordinates([ends[a[n]], ends[b[n]]])))
    return np.concatenate([shapely.get_parts(shapely.line_merge(MultiLineString([*lines[0], *links]))), lines[1]])


def flat(area):
    """The polygons alone: a cut leaves lines and points at its edges, on which the next cut can fail."""
    return MultiPolygon([p for p in shapely.get_parts(shapely.get_parts(area)) if p.geom_type == 'Polygon'])


def strips(arcs, lake):
    """The areas that contours ending at the shore cut off, the smaller side of each; one from an island goes on past it."""
    shores, part = shapely.get_rings(shapely.get_parts(lake), return_index=True)  # (each part's outer shore, then its islands)
    away = shapely.distance(shapely.get_point(arcs, [[0], [-1]])[..., None], shores)
    met = (away.min(axis=2) <= GAP).all(axis=0)
    arcs, at = arcs[met], away.argmin(axis=2)[:, met]
    across, links = arcs[at[0] != at[1]], []
    ends, on = shapely.get_point(across, [[0], [-1]]).ravel(), at[:, at[0] != at[1]].ravel()
    for n in (n for n in np.unique(on) if n and part[n] == part[n - 1]):
        here = ends[on == n][np.argsort(shapely.line_locate_point(shores[n], ends[on == n]))]
        links += [shapely.linestrings(shapely.get_coordinates(pair)) for pair in zip(here[::2], here[1::2])]
    joint = shapely.get_parts(shapely.line_merge(MultiLineString([*across, *links])))
    for arc, n in [*zip(arcs[at[0] == at[1]], at[0][at[0] == at[1]]), *((line, shapely.distance(shapely.get_point(line, 0), shores).argmin()) for line in joint)]:
        ends = shapely.get_point(arc, [0, -1])
        if (shapely.distance(ends, shores[n]) > GAP).any():
            continue
        (a, b), c = shapely.line_locate_point(shores[n], ends), shapely.get_coordinates(arc)
        way, whole = shapely.get_coordinates(substring(shores[n], a, b)), shapely.get_coordinates(shores[n])
        rest = np.vstack([shapely.get_coordinates(substring(shores[n], max(a, b), shapely.length(shores[n]))), shapely.get_coordinates(substring(shores[n], 0, min(a, b)))])
        sides = [np.vstack([c, way[::-1]]), np.vstack([c, rest if b > a else rest[::-1]])]
        yield min((flat(shapely.make_valid(shapely.polygons(np.vstack([side, side[:1]])))) for side in sides), key=shapely.area)


def ashore(polygons, lake):
    """Which areas run along the shore on one side only: shallows by it, drawn closed. Not one with half of the lake in it."""
    c, ring = shapely.get_coordinates(shapely.get_rings(shapely.get_parts(lake)), return_index=True)
    edges = shapely.STRtree(shapely.linestrings(np.stack([c[:-1], c[1:]], axis=1)[ring[:-1] == ring[1:]]))
    points = shapely.line_interpolate_point(shapely.boundary(polygons)[:, None], np.arange(60) / 60, normalized=True)
    near = np.zeros(points.size)
    (i, _), away = edges.query_nearest(points.ravel(), return_distance=True, all_matches=False)
    near[i] = away
    near = near.reshape(points.shape)
    return ((near < GAP / 6).mean(axis=1) > 1 / 3) & ((near > GAP).mean(axis=1) > 1 / 3) & (shapely.area(polygons) < shapely.area(lake) / 2)


def rings(lake, lines, depths):
    """The areas the contours enclose, their depths and whether the shore closes them, from the largest."""
    polygons, found, shore = [], [], []
    for depth in np.unique(depths):
        parts = joined(lines[depths == depth])
        closed = shapely.distance(shapely.get_point(parts, 0), shapely.get_point(parts, -1)) <= SHARE * shapely.length(parts)
        for line in parts[closed]:
            c = shapely.get_coordinates(line)
            if len(c) > 3:
                polygons.append(flat(shapely.make_valid(shapely.polygons(np.vstack([c, c[:1]])))))
        shore += [False] * (len(polygons) - len(shore))
        if not closed.all():
            polygons += strips(parts[~closed], lake)
        shore += [True] * (len(polygons) - len(shore))
        found += [depth] * (len(polygons) - len(found))
    order = [n for n in np.argsort([-p.area for p in polygons], kind='stable') if polygons[n].area > 0]
    polygons, found, shore = np.array(polygons, dtype=object)[order], np.array(found)[order], np.array(shore, dtype=bool)[order]
    return polygons, found, shore | ashore(polygons, lake) if len(polygons) else shore


def least(lake, polygons, found, shore, depths):
    """Each area's least depth and the smallest area round it (-1: none), and the least depth outside them all."""
    levels, parent = np.r_[0.0, np.unique(depths)], np.full(len(polygons), -1)
    inner, outer = shapely.STRtree(polygons).query(shapely.point_on_surface(polygons), predicate='within')
    np.maximum.at(parent, inner[outer < inner], outer[outer < inner])
    # an area is deeper than its contour if most of the contours right inside it are; one with none, by what is round it
    inside = parent >= 0
    told = np.bincount(parent[inside], (shapely.length(polygons) * np.sign(found - found[parent]))[inside], len(polygons))
    shoal = shore & (told <= 0.2 * shapely.length(polygons))  # (a small hollow in the shallows by the shore doesn't make them deep)
    top = parent < 0
    # shallows tell how deep the water past them is where they run along most of its shore (their edge is there and back)
    size = shapely.length(polygons)
    past = lambda shallows, round_it, pick: pick(found[shallows]) if size[shallows].sum() > round_it / 2 else 0
    outside = past(top & shoal, shapely.length(lake), min) if (top & shoal & (told < 0)).any() else 0
    if (found[top & ~shoal & (told > 0)] <= outside).any():
        outside = 0
    low = np.zeros(len(polygons))
    for n, up in enumerate(parent):
        if shoal[n]:  # (between it and the shore: as deep as the next contour there, if there is one)
            low[n] = past((parent == n) & shoal & (found < found[n]), size[n], max)
        else:
            above, at = np.searchsorted(levels, low[up] if up >= 0 else outside), np.searchsorted(levels, found[n])
            deep = at == above + 1 or at > above and told[n] > 0  # (with contours missing between them, a ring with none in it may be a hump too)
            low[n] = levels[at if deep else at - 1]
    return low, parent, outside


def bands(outline, lines, depths):
    """The lake's area in each band, none over another; where contours cross, the shallower."""
    polygons, found, shore = rings(outline, lines, depths)
    if not len(polygons):
        return {}  # (contours that say nothing of an area: the lake stays without, not all of it shallow)
    low, parent, outside = least(outline, polygons, found, shore, depths)
    band, rest = np.searchsorted(LIMITS, low, side='right') + 1, np.searchsorted(LIMITS, outside, side='right') + 1
    # only the rings where the band changes: most of a deep lake's are in one band
    kept = np.zeros(len(polygons), dtype=bool)
    for n, up in enumerate(parent):
        if up >= 0 and not kept[up]:
            parent[n] = up = parent[up]
        kept[n] = band[n] != (band[up] if up >= 0 else rest)
    polygons, band, parent = polygons[kept], band[kept], np.where(parent >= 0, np.cumsum(kept)[parent] - 1, -1)[kept]
    own = [flat(shapely.difference(p, shapely.union_all(polygons[parent == n]))) if (parent == n).any() else p for n, p in enumerate(polygons)]
    areas, over = {}, MultiPolygon()
    for c in (1, 2, 3, 4):
        here = flat(shapely.union_all([p for p, k in zip(own, band) if k == c]))
        areas[c] = flat(shapely.intersection(flat(shapely.difference(here, over)), outline))
        over = flat(shapely.union(over, here))
    areas[rest] = flat(shapely.union(areas[rest], flat(shapely.difference(outline, over))))
    return {c: area for c, area in areas.items() if not area.is_empty and (c > 1 or depths.min() <= 3.1)}  # (3.1: 10 ft, rounded)


def main(index, source, output):
    with open(index) as file:
        outlines = [flat(shapely.make_valid(shape(f['geometry']))) for line in file for f in json.loads(line)['features'] if f['geometry']]
    features = [json.loads(line) for line in source]
    lines = np.array([shapely.linestrings(f['geometry']['coordinates']) for f in features], dtype=object)
    depths = np.array([f['properties']['depth_abs_m'] for f in features])
    lake = np.array([-1 if i is None else i for i in lakes(shapely.line_interpolate_point(lines, 0.5, normalized=True), outlines)])
    drawn = 0
    for i, outline in enumerate(outlines):
        mine = lake == i
        areas = bands(outline, lines[mine], depths[mine]) if mine.any() else {}
        drawn += bool(areas)
        for c, area in sorted(areas.items()):
            output.write(f'{{"type":"Feature","properties":{{"c":{c}}},"geometry":{shapely.to_geojson(area)}}}\n')
    print(f'{drawn} lakes with depth areas, of {len(outlines)}', file=sys.stderr)


if __name__ == '__main__':
    main(sys.argv[1], sys.stdin, sys.stdout)
