#!/usr/bin/env python3
"""Lake depth contours for Polku's map (Polku #2005): each line of a GeoJSONSeq (lon/lat, `depth_abs_m`) with the zoom
it shows `from`, which lake-depths.yml's tippecanoe and the app read. A lake drawn every metre is a dark mass from afar,
so there the lines between 2, 5, 10, 15 m… wait for zoom 16; a lake with fewer keeps them all from zoom 12."""

import json
import sys

import numpy as np
import shapely

DENSE = 1.3  # m of depth a line, below which a lake is thinned


def lakes(boxes):
    """A number for each box [west, south, east, north]: the same for those that touch, one by one."""
    parent = list(range(len(boxes)))

    def root(i):
        while parent[i] != i:
            parent[i] = i = parent[parent[i]]
        return i

    found = shapely.box(*np.asarray(boxes, float).T)
    for a, b in shapely.STRtree(found).query(found).T.tolist():
        parent[root(a)] = root(b)
    return [root(i) for i in range(len(boxes))]


def near(depth, step):
    return abs(depth - step * round(depth / step)) < 0.06  # (the depths are rounded to 0.1 m: 30 ft is 9.1)


def zooms(depths, lake):
    """The zoom each line shows from."""
    steps = {}
    for depth, i in zip(depths, lake):
        steps.setdefault(i, set()).add(depth)
    dense = {i for i, found in steps.items() if max(found) / len(found) < DENSE}
    return [10 if near(d, 10) or near(d, 9.144) else 12 if i not in dense or d == 2 or near(d, 5) else 16
            for d, i in zip(depths, lake)]


def main(source, output):
    features = [json.loads(line) for line in source]
    boxes = [(*c.min(0), *c.max(0)) for c in (np.array(f['geometry']['coordinates']) for f in features)]
    depths = [f['properties']['depth_abs_m'] for f in features]
    lake = lakes(boxes)
    for f, zoom in zip(features, zooms(depths, lake)):
        f['properties']['from'] = zoom
        output.write(json.dumps(f, separators=(',', ':')) + '\n')
    print(f'{len(features)} contours, {len(set(lake))} lakes', file=sys.stderr)


if __name__ == '__main__':
    main(sys.stdin, sys.stdout)
