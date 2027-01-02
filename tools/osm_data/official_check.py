#!/usr/bin/env python3
"""Reads an official routes release (official.py) as Polku does, with a decoder of its own (README.md, "Official routes"),
and compares every route with what its register's service gave: one difference stops the release."""

import argparse
from collections import defaultdict
import hashlib
import json
import math
from pathlib import Path
import sys
import zlib

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.osm_data import official

AWAY, END = 7, 1.5  # m a line may be from the register's, and a part's end
MOST = 100_000
DEGREE = 111_319.49  # m


class Damaged(ValueError):
    pass


class Bits:
    def __init__(self, data):
        self.data, self.at, self.span, self.code = data, 4, 0xffffffff, int.from_bytes(data[:4].ljust(4, b'\0'), 'big')
        self.odds = {}

    def more(self):
        while self.span < 0x1000000:
            self.code = self.code << 8 | (self.data[self.at] if self.at < len(self.data) else 0)
            self.span <<= 8
            self.at += 1
            if self.at > len(self.data) + 16:
                raise Damaged('it ends too soon')  # or nonsense could go on for hours

    def bit(self, *place):
        a, b = self.odds.get(place, (32768, 32768))
        zero = (self.span >> 16) * ((a + b) // 2)
        one = self.code >= zero
        if one:
            self.code -= zero
            self.span -= zero
            self.odds[place] = a - a // 16, b - b // 128
        else:
            self.span = zero
            self.odds[place] = a + (65535 - a) // 16, b + (65535 - b) // 128
        self.more()
        return int(one)

    def plain(self, m):
        if m < 2:
            return 0
        self.span //= m
        v = min(m - 1, self.code // self.span)
        self.code -= v * self.span
        self.more()
        return v

    def five(self, *place):
        t = 1
        while t < 32:
            t = t * 2 + self.bit(*place, t)
        return t - 32

    def num(self, context):
        size = self.five('n', context)
        if size < 2:
            return size
        second = self.bit('n', context, size, 'second')
        v = 2 + second
        if size > 2:
            v = v * 2 + self.bit('n', context, size, 'third', second)
        for _ in range(size - 3):
            v = v * 2 + self.plain(2)
        return v

    def signed(self, context):
        v = self.num(context)
        return -(v + 1) // 2 if v % 2 else v // 2

    def count(self, context):
        v = self.num(context)
        if v > MOST:
            raise Damaged(f'a count of {v}')
        return v


def near(v):
    return math.floor(v + .5)


def steps(bits):
    x = y = heading = 0
    before, turned = 0, 7
    for _ in range(bits.count(0)):
        d = bits.num(1 + min(before, 9))
        before = d.bit_length()
        ways = max(8, near(2 * math.pi * d * .8))
        sector = bits.five('t', min(before, 7), turned)
        low, high = math.ceil(sector * ways / 32), math.ceil((sector + 1) * ways / 32)
        turn = (low + bits.plain(high - low) - ways // 2) / ways * 2 * math.pi
        heading += turn
        x += 3.75 * d * math.cos(heading)
        y += 3.75 * d * math.sin(heading)
        size = next((i for i, limit in enumerate((.12, .5, 1.2)) if abs(turn) < limit), 3)
        turned = size + 3 if size and turn < 0 else size
        yield x, y


def lines(data, routes):
    """A page's lines: a list of parts for each of its routes."""
    bits, start, pieces, out = Bits(data), [0, 0], [], []
    if bits.count(20) != routes:
        raise Damaged('another number of routes than of rows')
    for _ in range(routes):
        parts = []
        for _ in range(bits.count(23)):
            part = []
            for _ in range(bits.count(24)):
                if bits.bit('f', 0):
                    back = bits.num(25)
                    if not 1 <= back <= len(pieces):
                        raise Damaged('a piece from before the first')
                    piece = pieces[-back]
                    if bits.bit('f', 1):
                        piece = piece[::-1]
                else:
                    if part:
                        x0, y0 = part[-1]
                    else:
                        start = [start[0] + bits.signed(21), start[1] + bits.signed(22)]
                        x0, y0 = start[0] / 1e5, start[1] / 1e5
                    east = DEGREE * math.cos(y0 * math.pi / 180)
                    piece = [(x0, y0)] + [(x0 + x / east, y0 + y / DEGREE) for x, y in steps(bits)]
                    pieces.append(piece)
                part += piece[1:] if part else piece
            if len(part) < 2:
                raise Damaged('a part without a line')
            ends = [(near(v[0] * 1e5), near(v[1] * 1e5)) for v in (part[-1], part[0])]
            last, first = [((x + bits.signed(c)) / 1e5, (y + bits.signed(c + 1)) / 1e5) for (x, y), c in zip(ends, (26, 28))]
            parts.append([first, *part[1:-1], last])
        out.append(parts)
    if bits.plain(65536) != 42330:
        raise Damaged('no end mark')
    return out


def read_page(data):
    """A page's day, and its routes: (its row, its parts)."""
    if len(data) < 7 or int.from_bytes(data[:4], 'big') != len(data) - 4 or data[4] != 1:
        raise Damaged('another length or format')
    size = int.from_bytes(data[5:7], 'big')
    facts = json.loads(zlib.decompress(data[7:7 + size]))
    return facts['made'], list(zip(facts['rows'], lines(data[7 + size:], len(facts['rows']))))


def farthest(points, line):
    """The most metres one of the points is from the line: infinite where the line isn't in the 50 m squares round it."""
    cos = math.cos(math.radians(sum(y for _, y in line) / len(line)))
    flat = [(x * cos * DEGREE, y * DEGREE) for x, y in line]
    squares = defaultdict(set)
    for i, ((x1, y1), (x2, y2)) in enumerate(zip(flat, flat[1:])):
        pieces = int(math.hypot(x2 - x1, y2 - y1) / 25) + 1
        for k in range(pieces + 1):
            squares[(x1 + (x2 - x1) * k / pieces) // 50, (y1 + (y2 - y1) * k / pieces) // 50].add(i)

    def off(x, y, i):
        (x1, y1), (x2, y2) = flat[i], flat[i + 1]
        dx, dy = x2 - x1, y2 - y1
        along = ((x - x1) * dx + (y - y1) * dy) / (dx * dx + dy * dy) if dx or dy else 0
        along = min(1, max(0, along))
        return math.hypot(x - x1 - along * dx, y - y1 - along * dy)
    worst = 0
    for lon, lat in points:
        x, y = lon * cos * DEGREE, lat * DEGREE
        here = set().union(*(squares.get((x // 50 + i, y // 50 + j), ()) for i in (-1, 0, 1) for j in (-1, 0, 1)))
        worst = max(worst, min((off(x, y, i) for i in here), default=math.inf))
    return worst


def compare(region, found, its):
    """What differs between a route as the register gave it and as the page has it: (row, parts)."""
    row, parts = its
    name = f"{region} {found['id']} {found['facts'][0]}"
    if row[2:] + [None] * (11 - len(row)) != found['facts'] or row[0] != found['type']:
        yield f"{name}: {row} instead of {found['type']}, {found['facts']}"
    if len(parts) != len(found['parts']):
        yield f"{name}: {len(parts)} parts, not {len(found['parts'])}"
        return
    for i, (true, read) in enumerate(zip(found['parts'], parts)):
        for a, b in ((true[0], read[0]), (true[-1], read[-1])):
            off = math.hypot((a[0] - b[0]) * math.cos(math.radians(a[1])), a[1] - b[1]) * DEGREE
            if off > END:
                yield f'{name}: an end of part {i} is {off:.1f} m away'
        for what, d in (("the register's line is", farthest(true, read)), ('the line strays', farthest(read, true))):
            if d > AWAY:
                yield f'{name}: part {i}, {what} {d:.1f} m away'


def check(work):
    """Every difference between work/release and work/sources, a sentence each."""
    release, wrong = work / 'release', []
    manifest = json.loads((release / 'manifest.json').read_text())
    for entry in manifest['files']:
        data = (release / entry['path']).read_bytes()
        if (len(data), hashlib.sha256(data).hexdigest()) != (entry['bytes'], entry['sha256']):
            wrong.append(f"{entry['path']} isn't the file the manifest names")
    for region in official.REGIONS:
        sources, day = official.read(work, region)
        found = {route['id']: route for route in official.routes(region, sources, day)[0]}
        data, at, there = (release / f'{region}.dat').read_bytes(), 0, {}
        for number, (size, w, s, e, n, *types) in enumerate(manifest['regions'][region]['pages']):
            try:
                made, its = read_page(data[at:at + size])
            except (Damaged, ValueError, IndexError, ArithmeticError, zlib.error) as error:
                wrong.append(f'{region} page {number} cannot be read: {error}')
                continue
            finally:
                at += size
            if made != day.isoformat():
                wrong.append(f'{region} page {number} is of {made}, not {day}')
            if types != sorted({row[0] for row, _ in its}):
                wrong.append(f'{region} page {number} has other types than the manifest')
            for row, parts in its:
                if row[1] in there:
                    wrong.append(f'{region} {row[1]} is there twice')
                there[row[1]] = row, parts
                if not all(w <= x <= e and s <= y <= n for part in found.get(row[1], {}).get('parts', ()) for x, y in part):
                    wrong.append(f"{region} {row[1]} isn't inside its page's box")
        if at != len(data):
            wrong.append(f'the pages of {region} are {at} bytes, its file {len(data)}')
        wrong += [f'{region} {number} is missing' for number in found.keys() - there.keys()]
        wrong += [f"{region} {number} isn't the register's" for number in there.keys() - found.keys()]
        for number in found.keys() & there.keys():
            wrong += compare(region, found[number], there[number])
        print(f'{region}: {len(there)} routes read from {len(manifest["regions"][region]["pages"])} pages and compared', flush=True)
    return wrong


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('work', type=Path, help="official.py's folder")
    wrong = check(parser.parse_args().work)
    print('\n'.join(wrong[:200]) or 'No difference', flush=True)
    sys.exit(bool(wrong))


if __name__ == '__main__':
    main()
