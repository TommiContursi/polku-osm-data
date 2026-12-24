"""An archive cut into cells: plain PMTiles files of at most 1 MiB, by a quadtree, and an index naming each cell by its
SHA-256. A cell's bytes depend only on its tiles and its quadrant, so it keeps its name while they don't change, and
an upload sends only the cells that changed. The index is split into pages too, by a quadtree, so a reader needs only
the pages of the places it shows (Polku #1388)."""

import base64
from contextlib import contextmanager
import gzip
import hashlib
import io
import json
import math

from pmtiles.reader import MemorySource, MmapSource, Reader
from pmtiles.tile import Compression, TileType, deserialize_directory, deserialize_header, tileid_to_zxy
from pmtiles.writer import Writer

from tools.osm_data.publish import require

TARGET = 1 << 20
KINDS = {(TileType.UNKNOWN, Compression.GZIP), (TileType.MVT, Compression.GZIP), (TileType.WEBP, Compression.NONE),
         (TileType.PNG, Compression.NONE), (TileType.UNKNOWN, Compression.NONE)}  # (the last: water.py's planes)
KEPT = ('name', 'format', 'schema', 'attribution', 'license')  # the metadata that doesn't change from week to week
# cells a page of the index names at most: in the largest indexes, a view's pages and the list of pages in the pointer
# came to the fewest bytes together at 128 (Polku #1388)
PAGE = 128
# and in the vector tiles' indexes (the trails', lit ways' and uphill grades'): the map reads a page before its first trail, so on a slow connection a short page
# counts for more than a short list of pages (Polku #1894)
TRAIL_PAGE = 16


def directory(get_bytes, header):
    """Every tile's place in the archive, {tile id: (offset, length)}, from its directories alone."""
    tiles = {}
    def walk(offset, length):
        for entry in deserialize_directory(get_bytes(offset, length)):
            if entry.run_length:
                for i in range(entry.run_length):
                    tiles[entry.tile_id + i] = (header['tile_data_offset'] + entry.offset, entry.length)
            else:
                walk(header['leaf_directory_offset'] + entry.offset, entry.length)
    walk(header['root_offset'], header['root_length'])
    return tiles


def quadrants(tiles, zoom, target, root=(0, 0, 0)):
    """{(z, x, y): [tile ids]}: a quadrant splits in four while its tiles hold more than target bytes, a tile the
    archive stores once for several places counting once, as in the cell."""
    cut, stack = {}, [(*root, sorted(tiles))]
    while stack:
        z, x, y, group = stack.pop()
        if z < zoom and sum(length for _, length in {tiles[t] for t in group}) > target:
            parts = {}
            for t in group:
                _, tx, ty = tileid_to_zxy(t)
                shift = zoom - z - 1
                parts.setdefault(((tx >> shift) & 1, (ty >> shift) & 1), []).append(t)
            stack += [(z + 1, 2 * x + dx, 2 * y + dy, part) for (dx, dy), part in parts.items()]
        else:
            cut[(z, x, y)] = group
    return cut


def latitude(row, z):
    return math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * row / 2 ** z))))


def bounds(z, x, y):
    """A quadrant's west, south, east and north, in 1e-7 degrees."""
    return [round(v * 1e7) for v in (x / 2 ** z * 360 - 180, latitude(y + 1, z), (x + 1) / 2 ** z * 360 - 180,
                                     latitude(y, z))]


@contextmanager
def archive(path):
    """The archive's header, its metadata, its tiles' places and a reader of its bytes."""
    with open(path, 'rb') as stream:
        get_bytes = MmapSource(stream)
        reader = Reader(get_bytes)
        header = reader.header()
        require(header['min_zoom'] == header['max_zoom'] and (header['tile_type'], header['tile_compression']) in KINDS,
                f'{path} is not a one-zoom archive of gzipped JSON or MVT, of WebP or PNG, or of water planes')
        yield header, reader.metadata(), directory(get_bytes, header), get_bytes


def cell(get_bytes, tiles, quadrant, metadata, kind):
    """One cell's bytes: its tiles under a header and metadata that depend only on its quadrant and the tiles' kind,
    (type, compression)."""
    out = io.BytesIO()
    writer = Writer(out)
    for tile in sorted(tiles):
        writer.write_tile(tile, get_bytes(*tiles[tile]))
    west, south, east, north = bounds(*quadrant)
    writer.finalize({'tile_type': kind[0], 'tile_compression': kind[1],
                     'min_lon_e7': west, 'min_lat_e7': south, 'max_lon_e7': east, 'max_lat_e7': north,
                     'center_zoom': quadrant[0], 'center_lon_e7': (west + east) // 2,
                     'center_lat_e7': (south + north) // 2}, metadata)
    return out.getvalue()


def cut(header, metadata, tiles, get_bytes, target, root=(0, 0, 0)):
    """Each cell of an opened archive in index order, (quadrant, bytes), each read back tile for tile."""
    # The writer gzips its directories and metadata: with a timestamp in them, every cell would change every run
    require(gzip.compress(b'')[4:8] == bytes(4), 'Cells need gzip without timestamps, as in Python 3.14')
    kept = {key: metadata[key] for key in KEPT if key in metadata}
    for quadrant, group in sorted(quadrants(tiles, header['min_zoom'], target or TARGET, root).items()):
        data = cell(get_bytes, {t: tiles[t] for t in group}, quadrant, kept, (header['tile_type'], header['tile_compression']))
        source = MemorySource(data)
        back = directory(source, Reader(source).header())
        require(back.keys() == set(group) and all(source(*back[t]) == get_bytes(*tiles[t]) for t in group),
                f'Cell {quadrant} differs from its archive')
        yield quadrant, data


def cells(path, target=None, root=(0, 0, 0)):
    """Each cell of the archive in index order, (quadrant, bytes). `root`: the quadrant all its tiles lie in, for an
    archive that is one part of a whole (water.py's world), so no cell reaches into another part."""
    with archive(path) as opened:
        yield from cut(*opened, target, root)


def head(data):
    """A cell's header and root directory: what a reader needs of it before its tiles."""
    header = deserialize_header(data[:127])
    require(header['root_offset'] == 127, 'A cell\'s root directory follows its header')
    return data[:127 + header['root_length']]


def pages(rows, size=None):
    """An index's rows by page, {(z, x, y): rows}: a quadrant splits in four while it names more than size cells (or
    PAGE), so each cell is in the one page whose quadrant holds it, as each tile is in one cell."""
    out, stack = {}, [(0, 0, 0, rows)]
    while stack:
        z, x, y, group = stack.pop()
        if len(group) > (size or PAGE):  # (cells don't overlap: a quadrant with two or more has none as large as itself)
            parts = {}
            for row in group:
                shift = row[0] - z - 1
                parts.setdefault(((row[1] >> shift) & 1, (row[2] >> shift) & 1), []).append(row)
            stack += [(z + 1, 2 * x + dx, 2 * y + dy, part) for (dx, dy), part in parts.items()]
        else:
            out[(z, x, y)] = group
    return dict(sorted(out.items()))


def index(path, target=None, page=None):
    """The archive's index, its zoom and each cell as [z, x, y, bytes, sha256], and its pages, {quadrant: page}: each
    an index of the cells in its quadrant whose rows add the cell's head in base64, so a reader that has the page reads
    a tile in one Range read. The cells lie beside them, as <sha256>.pmtiles."""
    with archive(path) as opened:
        rows = [[*quadrant, len(data), hashlib.sha256(data).hexdigest(), base64.b64encode(head(data)).decode()]
                for quadrant, data in cut(*opened, target)]
    return paged(rows, opened[0]['min_zoom'], page)


def paged(rows, zoom, page=None):
    """The index and its pages, as index() has them, of cells given as their rows with their heads."""
    return ({'schema': 1, 'zoom': zoom, 'cells': [row[:5] for row in rows]},
            {q: {'schema': 1, 'zoom': zoom, 'cells': group} for q, group in pages(rows, page).items()})


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()
