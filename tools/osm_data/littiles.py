"""The lighting products' ways as vector tiles for Polku's map (Polku #2134): one layer, `lit`, whose lines carry only
`lit`, 1 or 0. A way whose tag says neither has no line: unknown isn't unlit. Tiles of their own, not a property of the
trail tiles: those lack 70 % of Finland's lit kilometres (the streets), and with them a city's trail tile at zoom 10
grew from 103 to 907 KB."""

import gzip
import json
from collections import defaultdict

from pmtiles.reader import MmapSource, all_tiles

from tools.osm_data import trailtiles

# Zoom 13 keeps every node (0.6 m a step in Finland), so the map overzooms it to 18
ZOOMS = range(9, 14)
LAYER = 'lit'
# As Polku's js/lit.js: any other value counts as no tag
LIT = {'yes', '24/7', 'automatic', 'sunset-sunrise', 'limited', 'interval'}
UNLIT = {'no', 'disused'}
# Below zoom 13 a step of the grid is half a pixel, and a tile's lines of one kind are one feature: nobody taps one
OPTIONS = ['--low-detail=10', '--coalesce', '--reorder']


def state(tags):
    """1 lit, 0 unlit, None where OpenStreetMap doesn't say."""
    return 1 if tags.get('lit') in LIT else 0 if tags.get('lit') in UNLIT else None


def stitch(lines):
    """The lines, those that meet end to end with no third there joined into one: fewer points, and dashes that run on."""
    ends = defaultdict(list)
    for i, line in enumerate(lines):
        ends[line[0]].append(i)
        ends[line[-1]].append(i)
    used = [False] * len(lines)

    def grow(line):
        while len(meet := ends[line[-1]]) == 2 and (after := next((i for i in meet if not used[i]), None)) is not None:
            used[after] = True
            add = lines[after]
            line += add[1:] if add[0] == line[-1] else add[-2::-1]
        return line

    for i, line in enumerate(lines):
        if not used[i]:
            used[i] = True
            yield grow(grow(list(line))[::-1])


def features(archives):
    """The ways of the lighting archives as lines with their state, a way in several tiles or countries once."""
    seen, lines = set(), ([], [])
    for path in archives:
        with open(path, 'rb') as stream:
            for _, data in all_tiles(MmapSource(stream)):
                for e in json.loads(gzip.decompress(data))['elements']:
                    if e['type'] != 'way' or e['id'] in seen:
                        continue
                    seen.add(e['id'])
                    lit = state(e['tags'])
                    if lit is not None and len(e['geometry']) > 1:
                        lines[lit].append([(p['lon'], p['lat']) for p in e['geometry']])
    for lit in (0, 1):
        for line in stitch(lines[lit]):
            yield {'type': 'Feature', 'properties': {'lit': lit}, 'geometry': {'type': 'LineString', 'coordinates': line}}


def build(archives, output, *, attribution):
    """`littiles-<z>.pmtiles` in the folder output (trailtiles.tile())."""
    return trailtiles.tile(features(archives), output, 'littiles', LAYER, ZOOMS, OPTIONS, attribution=attribution)
