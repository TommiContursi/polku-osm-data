#!/usr/bin/env python3
"""Traficom's charted depth contours, Finland's sea's and its charted lakes', for Polku's map (Polku #1736): each line of its
WFS with its depth in whole metres (`d`), as GeoJSONSeq for lake-depths.yml's tippecanoe.

    python -m tools.osm_data.charted_depths OUT.geojsonl"""

import json
import lzma
from pathlib import Path
import sys
import tempfile

from tools.osm_data import wfs
from tools.osm_data.publish import require

LABEL, SRS, PAGE, PAUSE, BACK_OFF = 'Traficom', 'EPSG:4326', 50000, 5, 60
SOURCE = 'https://julkinen.traficom.fi/inspirepalvelu/rajoitettu/wfs'
DATASETS = {'contours': ('rajoitettu:DepthContour_L', None, 'IDENTIFIER')}
FEWEST = 190000  # there were 201,767 on 2026-12-31


def element(_, feature):
    """The line with its depth. One the map can't show stops the build: a contour left out would look like deep water."""
    shape, depth = feature['geometry'], feature['properties']['VALDCO']
    require(shape and shape['type'] in ('LineString', 'MultiLineString'), f'{feature["id"]} is no line')
    require(depth is not None and depth == int(depth) and 0 < depth < 1000, f'{feature["id"]} has the depth {depth}')
    for line in [shape['coordinates']] if shape['type'] == 'LineString' else shape['coordinates']:
        require(all(18 < p[0] < 33 and 59 < p[1] < 71 for p in line), f'{feature["id"]} is outside Finland')
    return {'type': 'Feature', 'properties': {'d': int(depth)}, 'geometry': shape}


def main(out):
    with tempfile.TemporaryDirectory() as folder:
        wfs.fetch(sys.modules[__name__], 'contours', folder)  # (every line once, as many as the WFS says it has)
        with lzma.open(Path(folder) / 'contours.jsonl.xz') as lines, open(out, 'w') as file:
            count = 0
            for count, line in enumerate(lines, 1):
                file.write(json.dumps(element('contours', json.loads(line)), separators=(',', ':')) + '\n')
    require(count >= FEWEST, f"Only {count} contours of about 201,767: Traficom's data isn't whole")


if __name__ == '__main__':
    main(sys.argv[1])
