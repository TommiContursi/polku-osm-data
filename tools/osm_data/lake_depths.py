#!/usr/bin/env python3
"""Lake depth contours for Polku's map (Polku #2005): each line of a GeoJSONSeq (lon/lat, `depth_abs_m`) with the zoom
it shows `from`, which lake-depths.yml's tippecanoe and the app read. A lake drawn every metre is a dark mass from afar,
so of its lines only those nearest 2, 5, 10, 15 m… show from zoom 12 and the rest wait for zoom 16; a lake with fewer
keeps them all. The lakes are Ontario's own, from its Bathymetry Index (a GeoJSON)."""

import json
import sys

import numpy as np
import shapely
from shapely.geometry import shape

DENSE = 1.3  # m between a lake's depths, below which it is thinned
SHORE = 0.0003  # degrees, about 30 m: a line this near a lake is its own (the index's shores are simplified)


def lakes(points, outlines):
    """The outline each point is in, or by the shore of; None where there's none, as on the Great Lakes."""
    found = [None] * len(points)
    line, outline = shapely.STRtree(outlines).query_nearest(points, max_distance=SHORE, all_matches=False)
    for i, k in zip(line.tolist(), outline.tolist()):
        found[i] = k
    return found


def shown(depths):
    """The depths of a lake that show from zoom 12, by its own depths alone."""
    depths = sorted(depths)
    if len(depths) < 2 or (depths[-1] - depths[0]) / (len(depths) - 1) >= DENSE:
        return set(depths)
    return {min(depths, key=lambda d: abs(d - at)) for at in (2, *range(5, int(depths[-1] + 2.5) + 1, 5))}


def near(depth, step):
    return abs(depth - step * round(depth / step)) < 0.06  # (the depths are rounded to 0.1 m: 30 ft is 9.1)


def zooms(depths, lake):
    """The zoom each line shows from. A line in no lake of the index isn't thinned. A lake with no line at 10 m or 30 ft
    has the middle one of its depths from zoom 10, or it would look unsurveyed there."""
    own = {}
    for depth, i in zip(depths, lake):
        own.setdefault(i, set()).add(depth)
    keep = {i: shown(found) for i, found in own.items() if i is not None}
    far = {i: {d for d in found if near(d, 10) or near(d, 9.144)} for i, found in own.items()}
    for i, some in keep.items():
        far[i] = far[i] or {sorted(some)[len(some) // 2]}
    return [10 if d in far[i] else 12 if i is None or d in keep[i] else 16 for d, i in zip(depths, lake)]


def main(index, source, output):
    with open(index) as file:
        outlines = [shapely.make_valid(shape(f['geometry'])) for f in json.load(file)['features']]
    features = [json.loads(line) for line in source]
    lines = [f['geometry']['coordinates'] for f in features]
    lake = lakes(shapely.points(np.array([line[len(line) // 2] for line in lines])), outlines)
    found = zooms([f['properties']['depth_abs_m'] for f in features], lake)
    for f, zoom in zip(features, found):
        f['properties']['from'] = zoom
        output.write(json.dumps(f, separators=(',', ':')) + '\n')
    print(f'{len(features)} contours, {found.count(16)} of them from zoom 16; {len(set(lake) - {None})} lakes, '
          f'and {lake.count(None)} contours in none', file=sys.stderr)


if __name__ == '__main__':
    main(sys.argv[1], sys.stdin, sys.stdout)
