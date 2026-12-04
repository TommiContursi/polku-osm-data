#!/usr/bin/env python3
"""Paved or unpaved from the National Land Survey of Finland (MTK's road lines) for Finnish roads and tracks that
OpenStreetMap leaves without a surface (Polku #1799). The match runs by hand after polku-mml's copy updates: it reads
the copy's z14 tiles (their `liikenne` layer: mtk_id, kohdeluokka, paallyste) and a Finnish OSM extract, and writes a
sidecar of way id, a hash of the way's node ids and the value. The weekly OSM build keeps a row only while its way is
still silent and its nodes unchanged (builder.py, --nls-surface), so an edited way goes back to unknown.

The match samples each silent way every 10 m. A sample takes the value of the nearest MTK road line within 15 m and
30 degrees of its direction, unless a line with the other value is within 5 m more, or another OSM highway lies nearer
to that line (a parallel road or path owns it). A way gets the value when 70 % of its samples matched and 90 % of those
agree. Measured on Nuuksio, Espoo and central Finland on 2026-12-04: Polku #1799."""

import argparse
from collections import Counter, defaultdict
import gzip
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import sys
import tempfile

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import osmium
from pmtiles.reader import MmapSource, all_tiles
from pmtiles.tile import zxy_to_tileid
from tools.osm_data import mml, publish
from tools.osm_data.builder import segment_tiles
from tools.osm_data.publish import require

Z, EXTENT = 14, 4096
UNITS = 2 ** Z * EXTENT  # the world's width in z14 vector-tile units
SCOPE = {'secondary', 'secondary_link', 'tertiary', 'tertiary_link', 'unclassified', 'residential', 'service', 'track'}
SILENT = ('surface', 'smoothness', 'tracktype', 'mtb:scale')
ROADS = {12111, 12112, 12121, 12122, 12131, 12132, 12141}  # autotie Ia-IIIb and ajotie
AJOPOLKU = 12316  # gives a track its value, never a road
STEP, NEAR, SLACK, ANGLE, STEAL = 10.0, 15.0, 5.0, 30.0, 1.0  # metres and degrees
MIN_MATCHED, MIN_AGREE = 0.7, 0.9
VALUES = {1: 'unpaved', 2: 'paved'}
FORMAT = '# polku nls-surface 1'


def node_hash(nodes):
    """A way's fingerprint from its (node id, lon, lat), coordinates rounded to 7 decimals: a node moved since the
    match changes it too."""
    return hashlib.sha256(','.join(f'{ref}:{round(lon, 7):.7f}:{round(lat, 7):.7f}' for ref, lon, lat in nodes)
                          .encode()).hexdigest()[:16]


def silent(tags):
    return tags.get('highway') in SCOPE and tags.get('area') != 'yes' and not any(k in tags for k in SILENT)


def metres(y):
    """Metres in one z14 unit at the unit row y."""
    lat = math.atan(math.sinh(math.pi * (1 - 2 * y / UNITS)))
    return 40075016.686 * math.cos(lat) / UNITS


def unit(lon, lat):
    return ((lon + 180) / 360 * UNITS, (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * UNITS)


def heading(ax, ay, bx, by):
    return math.degrees(math.atan2(by - ay, bx - ax)) % 180


def turn(a, b):
    d = abs(a - b) % 180
    return min(d, 180 - d)


def foot(px, py, ax, ay, bx, by):
    """The nearest point of segment ab to p, and its distance."""
    dx, dy = bx - ax, by - ay
    t = 0.0 if dx == dy == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
    fx, fy = ax + t * dx, ay + t * dy
    return fx, fy, math.hypot(px - fx, py - fy)


def packed(data):
    i, out = 0, []
    while i < len(data):
        value, i = mml.varint(data, i)
        out.append(value)
    return out


def roads(tile, x, y):
    """MTK's road lines in a z14 vector tile's `liikenne` layer: (mtk_id, kohdeluokka, paallyste, [(ux, uy), ...]) in
    world z14 units. A line without paallyste (a ferry, a road under construction) is left out."""
    for number, layer in mml.fields(tile):
        if number != 3:
            continue
        parts = list(mml.fields(layer))
        if next(v for n, v in parts if n == 1) != b'liikenne':
            continue
        keys = [v.decode() for n, v in parts if n == 3]
        values = []
        for n, v in parts:
            if n == 4:
                kind, value = next(mml.fields(v))
                values.append(value.decode() if kind == 1 else (value >> 1) ^ -(value & 1) if kind == 6 else value)
        extent = next((v for n, v in parts if n == 5), EXTENT)
        scale = EXTENT / extent
        for n, feature in parts:
            if n != 2:
                continue
            f = dict(mml.fields(feature))
            if f.get(3) != 2:  # LineString
                continue
            t = packed(f.get(2, b''))
            props = {keys[t[i]]: values[t[i + 1]] for i in range(0, len(t), 2)}
            if props.get('paallyste') not in VALUES or 'kohdeluokka' not in props:
                continue
            cursor, line, lines, g, i = [0, 0], [], [], packed(f.get(4, b'')), 0
            while i < len(g):
                command, count = g[i] & 7, g[i] >> 3
                i += 1
                for _ in range(count):
                    if command == 7:
                        break
                    cursor[0] += (g[i] >> 1) ^ -(g[i] & 1)
                    cursor[1] += (g[i + 1] >> 1) ^ -(g[i + 1] & 1)
                    i += 2
                    point = (x * EXTENT + cursor[0] * scale, y * EXTENT + cursor[1] * scale)
                    if command == 1:
                        line = [point]
                        lines.append(line)
                    else:
                        line.append(point)
            for line in lines:
                if len(line) > 1:
                    yield props.get('mtk_id'), props['kohdeluokka'], props['paallyste'], line


class Highways(osmium.SimpleHandler):
    """Every highway's segments by z14 tile (the mutual check), and each silent way's samples."""
    def __init__(self, db):
        super().__init__()
        self.db, self.silent = db, 0

    def way(self, way):
        tags = way.tags
        if 'highway' not in tags or tags.get('area') == 'yes':
            return
        try:
            points = [unit(n.lon, n.lat) for n in way.nodes]
        except osmium.InvalidLocationError:
            return
        if len(points) < 2:
            return
        self.db.executemany('INSERT INTO osm VALUES (?,?,?,?,?,?)',
                            [(x << 20 | y, way.id, ax, ay, bx, by) for (ax, ay), (bx, by) in zip(points, points[1:])
                             if (ax, ay) != (bx, by) for x, y in segment_tiles((ax / EXTENT, ay / EXTENT), (bx / EXTENT, by / EXTENT))])
        if not silent(tags):
            return
        self.silent += 1
        samples = []
        lengths = [math.hypot(bx - ax, by - ay) * metres((ay + by) / 2) for (ax, ay), (bx, by) in zip(points, points[1:])]
        total = sum(lengths)
        n = max(1, int(total // STEP))
        done, k = 0.0, 0
        for j in range(n):
            at = (j + 0.5) * total / n
            while k < len(lengths) - 1 and done + lengths[k] < at:
                done, k = done + lengths[k], k + 1
            (ax, ay), (bx, by) = points[k], points[k + 1]
            t = (at - done) / lengths[k] if lengths[k] else 0.0
            px, py = ax + t * (bx - ax), ay + t * (by - ay)
            samples.append((tile(px, py), way.id, px, py, heading(ax, ay, bx, by)))
        self.db.executemany('INSERT INTO samples VALUES (?,?,?,?,?)', samples)
        self.db.execute('INSERT INTO ways VALUES (?,?,?,?)', (way.id, node_hash((n.ref, n.lon, n.lat) for n in way.nodes), len(samples),
                                                             tags['highway'] == 'track'))


def tile(ux, uy):
    return int(ux // EXTENT) << 20 | int(uy // EXTENT)


def near(db, table, key):
    x, y = key >> 20, key & 0xFFFFF
    keys = [(x + dx) << 20 | (y + dy) for dx in (-1, 0, 1) for dy in (-1, 0, 1)]
    return db.execute(f'SELECT * FROM {table} WHERE tile IN ({",".join("?" * 9)})', keys).fetchall()


CELL = 128  # z14 units in a grid cell, about 38 m in southern Finland: more than NEAR + SLACK anywhere in it


def grid(rows, at):
    """rows by the grid cells their segment's box touches; at gives a row's (ax, ay, bx, by)."""
    cells = defaultdict(list)
    for row in rows:
        ax, ay, bx, by = at(row)
        for cx in range(int(min(ax, bx) // CELL), int(max(ax, bx) // CELL) + 1):
            for cy in range(int(min(ay, by) // CELL), int(max(ay, by) // CELL) + 1):
                cells[cx, cy].append(row)
    return cells


def around(cells, x, y):
    cx, cy = int(x // CELL), int(y // CELL)
    return {id(r): r for dx in (-1, 0, 1) for dy in (-1, 0, 1) for r in cells.get((cx + dx, cy + dy), ())}.values()


def decide(samples, mtk, osm, tracks=()):
    """Each sample's result: 1 or 2 (MTK's paallyste), or why not. samples are (x, y, heading, way); mtk rows are
    (gid, class, paallyste, ax, ay, bx, by); osm rows (way, ax, ay, bx, by); tracks the ways that are tracks. Units are
    z14 units."""
    mtk_cells, osm_cells = grid(mtk, lambda r: r[3:]), grid(osm, lambda r: r[1:])
    out = []
    for px, py, h, way in samples:
        m = metres(py)
        found = []  # out to NEAR + SLACK: a line with the other value just beyond NEAR still makes it ambiguous
        for gid, cls, pav, ax, ay, bx, by in around(mtk_cells, px, py):
            fx, fy, d = foot(px, py, ax, ay, bx, by)
            if d <= (NEAR + SLACK) / m and turn(h, heading(ax, ay, bx, by)) <= ANGLE:
                found.append((d, gid, cls, pav, fx, fy, heading(ax, ay, bx, by)))
        if not found or min(found)[0] > NEAR / m:
            out.append('none')
            continue
        d, gid, cls, pav, fx, fy, mh = min(found)
        if any(g != gid and p != pav and e <= d + SLACK / m for e, g, _, p, *_ in found):
            out.append('ambiguous')
        elif not (cls in ROADS or way in tracks and cls == AJOPOLKU):
            out.append('class')
        elif any(w != way and turn(mh, heading(ax, ay, bx, by)) <= ANGLE and foot(fx, fy, ax, ay, bx, by)[2] + STEAL / m < d
                 for w, ax, ay, bx, by in around(osm_cells, fx, fy)):
            out.append('stolen')
        else:
            out.append(pav)
    return out


def verdict(results):
    """A way's value from its samples' results, or None."""
    counts = Counter(results)
    got = counts[1] + counts[2]
    if not results or got / len(results) < MIN_MATCHED:
        return None
    value = max((1, 2), key=lambda v: counts[v])
    return VALUES[value] if counts[value] / got >= MIN_AGREE else None


def mtk_tiles(base):
    """(tile, x, y, bytes) for every z14 tile of polku-mml's live release, a cell at a time; each cell is removed once
    read, so the 4.7 GB never lie on disk at once."""
    dataset = base.manifest['datasets']['taustakartta-14']
    require(dataset.get('format') == publish.CELLS, 'polku-mml keeps zoom 14 in cells')
    index = json.loads(base.file(dataset).read_bytes())
    for cz, cx, cy, size, sha in index['cells']:
        path = base.file({'url': publish.shared_path({'path': sha + '.pmtiles', 'sha256': sha}), 'bytes': size, 'sha256': sha})
        with open(path, 'rb') as stream:
            for (z, x, y), data in all_tiles(MmapSource(stream)):
                if z == Z:
                    yield x, y, gzip.decompress(data)
        path.unlink()


def match(source, tiles, out, work, credit):
    """Writes the sidecar for the OSM extract source and MTK tiles ((x, y, bytes), ...) to out."""
    db = sqlite3.connect(Path(work) / 'match.sqlite')
    db.executescript('''PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF; PRAGMA cache_size=-262144;
        CREATE TABLE osm (tile INTEGER, way INTEGER, ax REAL, ay REAL, bx REAL, by REAL);
        CREATE TABLE samples (tile INTEGER, way INTEGER, x REAL, y REAL, h REAL);
        CREATE TABLE ways (way INTEGER PRIMARY KEY, hash TEXT, n INTEGER, track INTEGER);
        CREATE TABLE mtk (tile INTEGER, gid INTEGER, cls INTEGER, pav INTEGER, ax REAL, ay REAL, bx REAL, by REAL);''')
    highways = Highways(db)
    highways.apply_file(str(source), locations=True, idx=f'sparse_file_array,{Path(work) / "nodes.idx"}')
    for x, y, data in tiles:
        rows = [(tile(min(ax, bx), min(ay, by)), gid, cls, pav, ax, ay, bx, by)
                for gid, cls, pav, line in roads(data, x, y) for (ax, ay), (bx, by) in zip(line, line[1:])]
        db.executemany('INSERT INTO mtk VALUES (?,?,?,?,?,?,?,?)', rows)
    for table in ('osm', 'samples', 'mtk'):
        db.execute(f'CREATE INDEX {table}_tile ON {table}(tile)')
    tracks = {w for (w,) in db.execute('SELECT way FROM ways WHERE track')}
    results = defaultdict(list)
    for (key,) in db.execute('SELECT DISTINCT tile FROM samples').fetchall():
        samples = db.execute('SELECT x, y, h, way FROM samples WHERE tile=? ORDER BY way, rowid', (key,)).fetchall()
        mtk = [r[1:] for r in near(db, 'mtk', key)]
        osm = [r[1:] for r in near(db, 'osm', key)]
        for (x, y, h, way), result in zip(samples, decide(samples, mtk, osm, tracks)):
            results[way].append(result)
    written, kinds = 0, Counter()
    with gzip.open(out, 'wt', compresslevel=9) as stream:
        stream.write(f'{FORMAT}\n# {credit}\nway\tnodes\tsurface\n')
        for way, hashed, n in db.execute('SELECT way, hash, n FROM ways ORDER BY way'):
            value = verdict(results[way])
            kinds[value] += 1
            if value:
                stream.write(f'{way}\t{hashed}\t{value}\n')
                written += 1
    stats = {'silent_ways': highways.silent, 'filled': written, 'paved': kinds['paved'], 'unpaved': kinds['unpaved']}
    db.close()
    return stats


def read(path):
    """The sidecar as {way id: (node hash, surface)} and its credit line."""
    with gzip.open(path, 'rt') as stream:
        require(stream.readline().rstrip('\n') == FORMAT, f'{path} is not an NLS surface sidecar')
        credit = stream.readline().removeprefix('# ').rstrip('\n')
        require(stream.readline() == 'way\tnodes\tsurface\n', f'{path} has no header')
        rows = {}
        for line in stream:
            way, hashed, surface = line.rstrip('\n').split('\t')
            require(surface in VALUES.values(), f'{path}: unknown surface {surface!r}')
            rows[int(way)] = (hashed, surface)
    return rows, credit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path, help="Finland's OSM extract")
    parser.add_argument('out', type=Path, help='the sidecar, nls-surface.tsv.gz')
    parser.add_argument('--work', type=Path, help='a folder with room for the copy\'s cells and the match (default: a temporary one)')
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(dir=args.work) as work:
        base = mml.Base.live(Path(work) / 'mml')
        credit = f"{base.manifest['attribution']}, National Land Survey of Finland, CC BY 4.0; polku-mml {base.manifest['release']}"
        stats = match(args.source, mtk_tiles(base), args.out, work, credit)
    print(json.dumps(stats | {'credit': credit}), flush=True)


if __name__ == '__main__':
    main()
