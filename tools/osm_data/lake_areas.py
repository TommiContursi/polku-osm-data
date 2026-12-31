#!/usr/bin/env python3
"""Depth areas for Polku's map from a lake's surveyed contours (Polku #2005): each lake in Finland's four bands (`c`: 1 under 1.5 m,
2 1.5–3 m, 3 3–10 m, 4 deeper), by the least depth the survey gives there, as a chart's depth area. Inside a contour the water is
at least as deep as it says; inside one round a shoal, as the next one up. Nothing between two contours is guessed, so a lake
whose first contour is at 3 m is all of band 1 outside it. The shore, drawn apart from the contours, only cuts the edges."""

import json
import sys

import numpy as np
import shapely
from shapely.geometry import MultiLineString, MultiPolygon, shape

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


def rings(lines, depths):
    """The contours as polygons and their depths. One that doesn't close is left out."""
    polygons, found = [], []
    for depth in np.unique(depths):
        for line in joined(lines[depths == depth]):
            c = shapely.get_coordinates(line)
            if len(c) < 4 or np.hypot(*(c[0] - c[-1])) > SHARE * shapely.length(line):
                continue
            for part in shapely.get_parts(shapely.make_valid(shapely.polygons(np.vstack([c, c[:1]])))):
                if part.geom_type == 'Polygon' and part.area > 0:
                    polygons.append(part)
                    found.append(depth)
    order = np.argsort([-p.area for p in polygons], kind='stable')
    return np.array(polygons, dtype=object)[order], np.array(found)[order]


def least(polygons, found, depths):
    """Each ring's least depth and the smallest ring round it (-1: none), for rings from the largest."""
    levels, parent = np.r_[0.0, np.unique(depths)], np.full(len(polygons), -1)
    inner, outer = shapely.STRtree(polygons).query(shapely.point_on_surface(polygons), predicate='within')
    np.maximum.at(parent, inner[outer < inner], outer[outer < inner])
    round_it = np.where(parent >= 0, found[parent], 0)
    return np.where(found > round_it, found, levels[np.searchsorted(levels, found) - 1]), parent


def flat(area):
    """The polygons alone: a cut leaves lines and points at its edges, on which the next cut can fail."""
    return MultiPolygon([p for p in shapely.get_parts(shapely.get_parts(area)) if p.geom_type == 'Polygon'])


def bands(outline, lines, depths):
    """The lake's area in each band, none over another; where contours cross, the shallower."""
    polygons, found = rings(lines, depths)
    if not len(polygons):
        return {}  # (contours that say nothing of an area: the lake stays without, not all of it shallow)
    low, parent = least(polygons, found, depths)
    band = np.searchsorted(LIMITS, low, side='right') + 1
    # only the rings where the band changes: most of a deep lake's are in one band
    kept = np.zeros(len(polygons), dtype=bool)
    for n, up in enumerate(parent):
        if up >= 0 and not kept[up]:
            parent[n] = up = parent[up]
        kept[n] = band[n] != (band[up] if up >= 0 else 1)
    polygons, band, parent = polygons[kept], band[kept], np.where(parent >= 0, np.cumsum(kept)[parent] - 1, -1)[kept]
    own = [flat(shapely.difference(p, shapely.union_all(polygons[parent == n]))) if (parent == n).any() else p for n, p in enumerate(polygons)]
    areas, over = {}, flat(shapely.union_all([p for p, c in zip(own, band) if c == 1]))
    for c in (2, 3, 4):
        here = flat(shapely.union_all([p for p, k in zip(own, band) if k == c]))
        areas[c] = flat(shapely.intersection(flat(shapely.difference(here, over)), outline))
        over = flat(shapely.union(over, here))
    areas[1] = flat(shapely.difference(outline, flat(shapely.union_all(list(areas.values())))))
    return {c: area for c, area in areas.items() if not area.is_empty}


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
