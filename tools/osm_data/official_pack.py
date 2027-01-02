"""The official routes' format (README.md, "Official routes"): routes put in pages by where they are, and each page packed,
the facts as JSON and the lines as steps in a range coder. official_check.py reads it with code of its own."""

from collections import defaultdict
import json
import math
import zlib

MAX = 8_000  # bytes a page should have at most, so a view reads few of them and little beside it
LONG = 0.6  # degrees of latitude's length: a route over it has a page of its own, so that its neighbours' box stays small
WITHIN, STEP = 3.6, 3.75  # m from the line its kept points may be; their steps' unit
END = 42_330  # the mark after the last route
METRES, TURN = 111_319.49, 2 * math.pi  # in a degree of latitude; a whole turn


def rounded(v):
    return math.floor(v + .5)  # as JavaScript's Math.round, unlike Python's


class Enc:
    """A range coder (its carry as LZMA's) whose bits' models learn at two speeds."""

    def __init__(self):
        self.low, self.range, self.cache, self.held, self.out = 0, 0xffffffff, 0, 1, bytearray()

    def shift(self):
        if self.low < 0xff000000 or self.low >> 32:
            carry = self.low >> 32
            self.out.append(self.cache + carry & 255)
            self.out += bytes([255 + carry & 255]) * (self.held - 1)
            self.held, self.cache = 0, self.low >> 24 & 255
        self.held += 1
        self.low = (self.low & 0xffffff) << 8

    def narrow(self):
        while self.range < 1 << 24:
            self.range <<= 8
            self.shift()

    def bit(self, models, i, b):
        fast, slow = models[i]
        bound = (self.range >> 16) * (fast + slow >> 1)
        if b:
            self.low += bound
            self.range -= bound
            models[i] = fast - (fast >> 4), slow - (slow >> 7)
        else:
            self.range = bound
            models[i] = fast + (65535 - fast >> 4), slow + (65535 - slow >> 7)
        self.narrow()

    def uni(self, v, m):
        if m > 1:
            self.range //= m
            self.low += v * self.range
            self.narrow()

    def end(self):
        for _ in range(5):
            self.shift()
        return bytes(self.out[1:]).rstrip(b'\0')


class Lines:
    """One page's lines. Its models start anew, so a page is read on its own."""

    def __init__(self):
        self.io, self.nums, self.turns, self.flags = Enc(), [(32768, 32768)] * (40 * 256), [(32768, 32768)] * (64 * 32), [(32768, 32768)] * 2
        self.last, self.pieces = (0, 0), {}

    def tree(self, models, at, v):
        t = 1
        for i in range(4, -1, -1):
            b = v >> i & 1
            self.io.bit(models, at + t, b)
            t = 2 * t + b

    def num(self, context, n):
        at, size = 256 * context, n.bit_length()
        self.tree(self.nums, at, size)
        for i in range(size - 2, -1, -1):
            b, place = n >> i & 1, size - 2 - i
            if place < 2:
                self.io.bit(self.nums, at + 32 + size * 6 + (2 + (n >> i + 1 & 1) if place else 0), b)
            else:
                self.io.uni(b, 2)

    def signed(self, context, n):
        self.num(context, -2 * n - 1 if n < 0 else 2 * n)

    def line(self, points):
        """Steps to each of the points, metres from the start; gives the points as they're read back."""
        self.num(0, len(points))
        out, x, y, heading, size, turned = [], 0.0, 0.0, 0.0, 0, 7
        for px, py in points:
            d = max(1, rounded(math.hypot(px - x, py - y) / STEP))
            self.num(1 + min(size, 9), d)
            size = d.bit_length()
            ways = max(8, rounded(TURN * d * .8))
            way = (rounded((math.atan2(py - y, px - x) - heading) / TURN * ways) + (ways >> 1)) % ways
            sector = way * 32 // ways
            self.tree(self.turns, (min(size, 7) * 8 + turned) * 32, sector)
            low, high = -(-sector * ways // 32), -(-(sector + 1) * ways // 32)
            self.io.uni(way - low, high - low)
            turn = (way - (ways >> 1)) / ways * TURN
            heading += turn
            x += d * STEP * math.cos(heading)
            y += d * STEP * math.sin(heading)
            out.append((x, y))
            much = abs(turn)
            turned = 0 if much < .12 else (1 if much < .5 else 2 if much < 1.2 else 3) + (3 if turn < 0 else 0)
        return out

    def piece(self, points, at):
        """A stretch of a part, from `at`, where the one before it ended; gives its points as they're read back. One that
        came before in the page, either way round, is only named."""
        before = self.pieces.get(points) or self.pieces.get(points[::-1])
        self.io.bit(self.flags, 0, bool(before))
        if before:
            number, read = before
            back = points not in self.pieces
            self.num(25, len(self.pieces) - number)
            self.io.bit(self.flags, 1, back)
            return read[::-1] if back else read
        if at is None:
            start = tuple(rounded(v * 1e5) for v in points[0])
            for context, v, last in zip((21, 22), start, self.last):
                self.signed(context, v - last)
            self.last, at = start, tuple(v / 1e5 for v in start)
        kx = METRES * math.cos(math.radians(at[1]))
        kept = simple([((x - at[0]) * kx, (y - at[1]) * METRES) for x, y in points], WITHIN)[1:]
        read = [at, *((at[0] + x / kx, at[1] + y / METRES) for x, y in self.line(kept))]
        self.pieces[points] = len(self.pieces), read
        return read

    def routes(self, routes):
        """Each route's parts, cut where other routes join or leave them, so a shared stretch is there once."""
        uses = defaultdict(list)
        for i, parts in enumerate(routes):
            for part in parts:
                for pair in zip(part, part[1:]):
                    who = uses[min(pair), max(pair)]
                    if i not in who[-1:]:
                        who.append(i)
        self.num(20, len(routes))
        for parts in routes:
            self.num(23, len(parts))
            for part in parts:
                users = [uses[min(pair), max(pair)] for pair in zip(part, part[1:])]
                cuts = [0, *(i for i in range(1, len(users)) if users[i] != users[i - 1]), len(part) - 1]
                self.num(24, len(cuts) - 1)
                first = last = None
                for a, b in zip(cuts, cuts[1:]):
                    read = self.piece(part[a:b + 1], last)
                    first, last = first or read[0], read[-1]
                for context, true, seen in ((26, part[-1], last), (28, part[0], first)):  # a route is ridden by joining its parts' ends: to the metre
                    self.signed(context, rounded(true[0] * 1e5) - rounded(seen[0] * 1e5))
                    self.signed(context + 1, rounded(true[1] * 1e5) - rounded(seen[1] * 1e5))
        self.io.uni(END, 65536)
        return self.io.end()


def parts_of(lines):
    """A register's lines as parts: no point twice in a row, none without a length, and one that goes on from the last one's
    end joined to it. A part is a tuple of (longitude, latitude)."""
    out = []
    for line in lines:
        line = [tuple(p[:2]) for p in line]
        line = [p for p, before in zip(line, [None, *line]) if p != before]
        if len(line) < 2:
            continue
        end = out[-1][-1] if out else None
        if end == line[-1] and end != line[0]:
            line.reverse()
        if end == line[0]:
            out[-1] += line[1:]
        else:
            out.append(line)
    return [tuple(line) for line in out]


def simple(points, within):
    """The fewest of a line's points that stay within `within` m of it: the shortest way over the shortcuts allowed, which
    from each point are the ones inside the wedge that the points passed leave open (Imai and Iri)."""
    n = len(points)
    steps, came, off = [n] * n, [0] * n, [math.inf] * n
    steps[0] = off[0] = 0
    for i in range(n - 1):
        low, high, base, far = -math.inf, math.inf, None, 0
        x, y = points[i]
        for j in range(i + 1, min(n, i + 400)):
            dx, dy = points[j][0] - x, points[j][1] - y
            d, a = math.hypot(dx, dy), math.atan2(dy, dx)
            if base is None and d > within:
                base = a
            if base is not None:
                a -= base
                a -= rounded(a / TURN) * TURN
            if (base is None or low <= a <= high) and d >= far - within / 2 and (steps[i] + 1, off[i]) < (steps[j], off[j]):
                steps[j], came[j], off[j] = steps[i] + 1, i, off[i]
            if d > within:
                wedge = math.asin(within / d)
                low, high = max(low, a - wedge), min(high, a + wedge)
                if low > high:
                    break
            far = max(far, d)
    out, i = [points[-1]], n - 1
    while i:
        i = came[i]
        out.append(points[i])
    return out[::-1]


def box_of(routes):
    points = [p for route in routes for part in route['parts'] for p in part]
    xs, ys = zip(*points)
    return min(xs), min(ys), max(xs), max(ys)


def facts_of(routes, made):
    rows = [[route['type'], route['id'], *route['facts']] for route in routes]
    for row in rows:
        while row[-1] is None:
            row.pop()
    return zlib.compress(json.dumps({'made': made, 'rows': rows}, ensure_ascii=False, separators=(',', ':')).encode(), 9)


def split(routes, made):
    """Pages of neighbours: a group too large for one is cut across its longer side, at the widest gap in its middle half."""
    facts, one = facts_of(routes, made), len(routes) == 1
    if len(facts) < MAX or one:
        body = bytes([1]) + len(facts).to_bytes(2, 'big') + facts + Lines().routes([route['parts'] for route in routes])
        if len(body) + 4 <= MAX or one:
            return [(len(body).to_bytes(4, 'big') + body, routes)]
    boxes = [box_of([route]) for route in routes]
    kx = math.cos(math.radians(boxes[0][1]))
    places = [((w + e) / 2 * kx, (s + n) / 2) for w, s, e, n in boxes]
    spread = [max(v) - min(v) for v in zip(*places)]
    side = 0 if spread[0] > spread[1] else 1
    order = sorted(range(len(routes)), key=lambda i: places[i][side])
    middle = range(max(1, len(order) // 4), min(len(order) - 1, math.ceil(len(order) * .75)) + 1)
    at = max(middle, key=lambda i: places[order[i]][side] - places[order[i - 1]][side])
    return [found for half in (order[:at], order[at:]) for found in split([routes[i] for i in half], made)]


def pack(routes, made):
    """A region's file, and its pages for the manifest: [bytes, west, south, east, north, type, type…]."""
    groups = defaultdict(list)
    for route in routes:
        w, s, e, n = box_of([route])
        # (a long line's walk and bike ride share a page; the Chathams are across the 180° line from the rest of New Zealand)
        groups[tuple(route['parts']) if max((e - w) * math.cos(math.radians(s)), n - s) >= LONG else w < 0].append(route)
    body, pages = [], []
    for group in groups.values():
        for packed, its in split(group, made):
            w, s, e, n = box_of(its)
            body.append(packed)
            pages.append([len(packed), *(math.floor(v * 100) / 100 for v in (w, s)), *(math.ceil(v * 100) / 100 for v in (e, n)), *sorted({r['type'] for r in its})])
    return b''.join(body), pages
