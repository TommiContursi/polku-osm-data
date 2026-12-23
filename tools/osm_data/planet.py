#!/usr/bin/env python3
"""The world's water hazards, river barriers, locks, portages and reedbeds, from OpenStreetMap's weekly planet on AWS's
open data, with nothing kept on disk. A planet lists nodes, ways and relations in that order: read from its end, each
part once, so a relation's ways and a way's nodes are known before they come by.

  planet.py OUT     OUT/<x>-<y>.jsonl.gz: the elements over each zoom-4 tile, as the OSM products have them; OUT/planet.json"""

from array import array
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import gzip
import json
import math
import multiprocessing
import os
from pathlib import Path
import re
import struct
import sys
import tempfile
import threading
import time
import urllib.request
import zlib

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import numpy as np
import osmium

from tools.osm_data import builder, mml
from tools.osm_data.publish import require

BUCKET = 'https://osm-planet-eu-central-1.s3.dualstack.eu-central-1.amazonaws.com/'
CHUNK, AT_ONCE, ATTEMPTS = 32 * 1024**2, 8, 5
SHARD = 4  # the zoom of the tiles the elements are kept by
TAGS = [('waterway', v) for v in ('dam', 'weir', 'waterfall', 'lock_gate', 'portage', 'rapids')] + [
    ('lock', 'yes'), ('canoe', 'portage'), ('portage', 'yes'), ('wetland', 'reedbed'), ('natural', 'rock'),
    ('natural', 'reef'), ('natural', 'shoal'), ('seamark:type', 'rock'), ('seamark:type', 'obstruction'),
    ('seamark:type', 'wreck')]  # what builder.products() and is_reedbed() take, for libosmium to leave out the rest
KEEP = {'waterway', 'lock', 'canoe', 'portage', 'natural', 'wetland', 'seamark:type', 'seamark:rock:water_level',
        'seamark:obstruction:water_level'}
FORK = multiprocessing.get_context('fork')


def latest():
    """The newest planet's URL and size."""
    year, found = time.gmtime().tm_year, []
    for y in (year, year - 1):
        with urllib.request.urlopen(f'{BUCKET}?list-type=2&prefix=planet/pbf/{y}/&max-keys=1000', timeout=60) as r:
            found += re.findall(r'<Key>([^<]*/planet-\d{6}\.osm\.pbf)</Key>.*?<Size>(\d+)</Size>', r.read().decode())
        if found:
            break
    require(found, 'No planet found')
    key, size = max(found)
    return BUCKET + key, int(size)


def read(url, start, length):
    for attempt in range(1, ATTEMPTS + 1):
        try:
            asked = urllib.request.Request(url, headers={'Range': f'bytes={start}-{start + length - 1}', 'User-Agent': mml.AGENT})
            with urllib.request.urlopen(asked, timeout=120) as response:
                body = response.read()
            require(response.status == 206 and len(body) == length, f'{url}: {len(body)} of {length} bytes')
            return body
        except (OSError, ValueError) as error:
            if attempt == ATTEMPTS:
                raise
            print(f'{url} at {start}: {error}; again', flush=True)
            time.sleep(5 * 2 ** attempt)


def blob(url, at, size, span=1 << 19):
    """The first data blob at or after `at`: where it starts, and whether it holds nodes (1), ways (2) or relations (3)."""
    body = read(url, at, min(span, size - at))
    mark = body.find(b'\x0a\x07OSMData')
    head = struct.unpack('>I', body[mark - 4:mark])[0] if mark >= 4 else 0
    length = dict(mml.fields(body[mark:mark + head])).get(3, 0) if mark >= 4 else 0
    if mark < 4 or mark + head + length > len(body):
        require(at + span < size, 'No blob found')
        return blob(url, at, size, span * 4)
    data = zlib.decompress(dict(mml.fields(body[mark + head:mark + head + length]))[3])
    group = next(v for n, v in mml.fields(data) if n == 2)
    return at + mark - 4, {1: 1, 2: 1, 3: 2, 4: 3}[next(n for n, _ in mml.fields(group))]


def begins(url, size, kind):
    """Where the blobs of `kind` begin."""
    low, high = 0, size - (1 << 22)
    while high - low > 1 << 21:
        middle = (low + high) // 2
        low, high = (low, middle) if blob(url, middle, size)[1] >= kind else (middle, high)
    at, found = blob(url, low, size)
    while found < kind:
        at, found = blob(url, at + 8, size)
    return at


def write(pipe, body):
    view = memoryview(body)
    while view:
        view = view[pipe.write(view):]


def stream(url, head, start, end, paths):
    """The planet's bytes from start to end, after its header, into each pipe: several reads at once, in order."""
    pipes = [open(p, 'wb', buffering=0) for p in paths]
    def put(body):  # (each reader at its own pace, none ahead of another by more than a read)
        threads = [threading.Thread(target=write, args=(p, body)) for p in pipes]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    put(head)
    with ThreadPoolExecutor(AT_ONCE) as pool:
        waiting, at = deque(), start
        while at < end or waiting:
            while at < end and len(waiting) < AT_ONCE:
                n = min(CHUNK, end - at)
                waiting.append(pool.submit(read, url, at, n))
                at += n
            put(waiting.popleft().result())
    for p in pipes:
        p.close()


def taken(kind, tags):
    return builder.is_reedbed(tags) or bool({'hazards', 'barriers'} & set(builder.products(kind, tags)))


def tags_of(o):
    return {t.k: t.v for t in o.tags if t.k in KEEP}


def members(o):
    return [(m.ref, m.role) for m in o.members if m.type == 'w']


IDS = np.empty(0, np.int64)  # the ones scan() looks for, shared with its readers rather than sent to them


def found(path, kind, by_id):
    """What one reading of the pipe finds: the tagged elements, or those of IDS."""
    entity = {'node': osmium.osm.NODE, 'way': osmium.osm.WAY, 'relation': osmium.osm.RELATION}[kind]
    seen = osmium.FileProcessor(osmium.io.File(path, 'pbf'), entity)
    if by_id:
        seen = seen.with_filter(osmium.filter.IdFilter(map(int, IDS)))
        if kind == 'way':
            return [(o.id, array('q', (n.ref for n in o.nodes))) for o in seen]
        numbers, places = array('q'), array('i')
        for o in seen:
            numbers.append(o.id)
            places.extend((o.location.x, o.location.y))
        return numbers, places
    seen, out = seen.with_filter(osmium.filter.TagFilter(*TAGS)), []
    for o in seen:
        if not taken('way' if kind == 'relation' else kind, dict(o.tags)):
            continue
        out.append((o.id, tags_of(o), (o.location.x, o.location.y) if kind == 'node' else
                    array('q', (n.ref for n in o.nodes)) if kind == 'way' else members(o)))
    return out


def scan(url, head, start, end, kind, ids=None):
    """The kind's tagged elements between two places in the planet, and, of the ids, theirs."""
    global IDS
    began, IDS = time.time(), IDS if ids is None else ids
    with tempfile.TemporaryDirectory() as folder, FORK.Pool(2) as pool:
        pipes = [f'{folder}/{k}' for k in range(1 if ids is None else 2)]
        for p in pipes:
            os.mkfifo(p)
        answers = [pool.apply_async(found, (p, kind, k == 1)) for k, p in enumerate(pipes)]
        stream(url, head, start, end, pipes)
        out = [a.get() for a in answers]
    print(f'{kind}s: {end - start:,} bytes in {time.time() - began:.0f} s, {len(out[0]):,} tagged', flush=True)
    return out


def shards(west, south, east, north):
    n = 1 << SHARD
    row = lambda lat: min(n - 1, max(0, int((0.5 - math.asinh(math.tan(math.radians(max(-85.05, min(85.05, lat))))) / (2 * math.pi)) * n)))
    column = lambda lon: min(n - 1, max(0, int((lon + 180) / 360 * n)))
    m = 0.05  # degrees: a shape's keep-clear zone, and a river's chord, reach past it
    return [(x, y) for x in range(column(west - m), column(east + m) + 1) for y in range(row(north + m), row(south - m) + 1)]


def extract(url, size, out):
    head = read(url, 0, 1 << 20)
    first = struct.unpack('>I', head[:4])[0]
    head = head[:4 + first + dict(mml.fields(head[4:4 + first]))[3]]
    ways, relations = begins(url, size, 2), begins(url, size, 3)
    print(f'{url}: {size:,} bytes, ways from {ways:,}, relations from {relations:,}', flush=True)
    rels, = scan(url, head, relations, size, 'relation')
    tagged, parts = scan(url, head, ways, relations, 'way', np.array(sorted({ref for _, _, m in rels for ref, _ in m}), np.int64))
    parts = dict(parts)
    wanted = np.unique(np.concatenate([np.frombuffer(r, np.int64) for r in [*(w[2] for w in tagged), *parts.values()] if len(r)]))
    nodes, (numbers, places) = scan(url, head, len(head), ways, 'node', wanted)
    numbers, places = np.frombuffer(numbers, np.int64), np.frombuffer(places, np.int32).reshape(-1, 2) / 1e7
    order = np.argsort(numbers)
    numbers, places = numbers[order], places[order]

    def line(refs):
        refs = np.frombuffer(refs, np.int64)
        at = np.minimum(np.searchsorted(numbers, refs), len(numbers) - 1)
        return places[at[numbers[at] == refs]].round(6).tolist()  # (a deleted node: left out)

    geometry = lambda points: [{'lon': x, 'lat': y} for x, y in points]
    files, count = {}, {}
    out.mkdir(parents=True)

    def keep(element, points):
        if not points:
            return
        xs, ys = [p[0] for p in points], [p[1] for p in points]
        body = json.dumps(element, separators=(',', ':'), ensure_ascii=False).encode() + b'\n'
        for x, y in shards(min(xs), min(ys), max(xs), max(ys)):
            if (x, y) not in files:
                files[x, y] = gzip.open(out / f'{x}-{y}.jsonl.gz', 'wb', 6)
            files[x, y].write(body)
        for k, v in element['tags'].items():
            count[f'{k}={v}'] = count.get(f'{k}={v}', 0) + 1

    for number, tags, (x, y) in nodes:
        keep({'type': 'node', 'id': number, 'tags': tags, 'lon': round(x / 1e7, 6), 'lat': round(y / 1e7, 6)}, [(x / 1e7, y / 1e7)])
    for number, tags, refs in tagged:
        points = line(refs)
        keep({'type': 'way', 'id': number, 'tags': tags, 'geometry': geometry(points)}, points)
    for number, tags, m in rels:
        lines = [(role, line(parts[ref])) for ref, role in m if ref in parts]
        keep({'type': 'relation', 'id': number, 'tags': tags, 'members': [
            {'type': 'way', 'role': role, 'geometry': geometry(points)} for role, points in lines]}, [p for _, points in lines for p in points])
    for f in files.values():
        f.close()
    counts = {'nodes': len(nodes), 'ways': len(tagged), 'relations': len(rels)}
    record = {'url': url, 'bytes': size, 'elements': counts, 'tags': {k: v for k, v in sorted(count.items()) if tuple(k.split('=', 1)) in TAGS}}
    (out / 'planet.json').write_text(json.dumps(record, sort_keys=True))
    print(json.dumps(record), flush=True)


if __name__ == '__main__':
    extract(*latest(), Path(sys.argv[1]))
