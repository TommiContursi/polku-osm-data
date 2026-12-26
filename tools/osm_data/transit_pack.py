"""The timetable pages' format (README.md, Timetables): some stops and every departure from them, in columns of
varints, deflated. The country is one page; a cell is a page of the stops in and just round it."""

from collections import defaultdict
import math
import zlib

VERSION = 1
HEAD = 'base', 'made', 'first', 'last', 'more'
SCALE_LAT, SCALE_LON = 50_000, 25_000  # about 2 m each way at 60° N
EARTH = 40_075_016.686


class Out:
    def __init__(self):
        self.bytes = bytearray()

    def number(self, n):
        while n > 127:
            self.bytes.append(n & 127 | 128)
            n >>= 7
        self.bytes.append(n)  # (a negative one is refused here)

    def signed(self, n):
        self.number(n * 2 if n >= 0 else -2 * n - 1)

    def text(self, value):
        value = value.encode()
        self.number(len(value))
        self.bytes += value

    def runs(self, values):
        runs = []
        for value in values:
            if runs and runs[-1][0] == value:
                runs[-1][1] += 1
            else:
                runs.append([value, 1])
        self.number(len(runs))
        for value, count in runs:
            self.number(value)
            self.number(count)

    def deltas(self, values):
        last = 0
        for value in values:
            self.signed(value - last)
            last = value


class In:
    def __init__(self, raw):
        self.raw, self.at = raw, 0

    def number(self):
        n = shift = 0
        while True:
            byte = self.raw[self.at]
            self.at += 1
            n |= (byte & 127) << shift
            if byte < 128:
                return n
            shift += 7

    def signed(self):
        n = self.number()
        return -(n + 1) // 2 if n & 1 else n // 2

    def text(self):
        size = self.number()
        self.at += size
        return self.raw[self.at - size:self.at].decode()

    def runs(self):
        result = []
        for _ in range(self.number()):
            value = self.number()
            result += [value] * self.number()
        return result

    def deltas(self, count):
        result, last = [], 0
        for _ in range(count):
            last += self.signed()
            result.append(last)
        return result


class Index:
    """A number for each thing, in the order they're first asked for."""

    def __init__(self):
        self.of = {}

    def __call__(self, thing):
        return self.of.setdefault(thing, len(self.of))


def place(lat, lon):
    """A place as a page keeps it."""
    return round(lat * SCALE_LAT), round(lon * SCALE_LON)


def near_order(stop):
    """Stops near each other in the world near each other in the list: a place's two numbers with their bits interleaved."""
    x, y = stop[4] // 2 + (1 << 22), stop[3] // 2 + (1 << 22)
    return sum(((x >> i) & 1) << (2 * i) | ((y >> i) & 1) << (2 * i + 1) for i in range(23)), stop


def week_numbers(mask):
    weeks = []
    while mask:
        weeks.append(mask & 127)
        mask >>= 7
    return weeks


def encode(head, publishers, stops, trips):
    """head: base (days since 1970, a Monday); made, first, last (days from base: when it was made, and the days it's
    whole for); more (1 if another page has the days after last); release.
    publishers: (source, agency, day of its data). stops: (name, code, platform, lat, lon), the places as place() gives
    them. trips: (stops, pickups, headsigns, line, type, publisher, minutes, days), a departure for each of its stops,
    the days a number whose bit n is the day base + n."""
    order = sorted(range(len(stops)), key=lambda i: near_order(stops[i]))
    new = {old: i for i, old in enumerate(order)}
    stops = [stops[i] for i in order]
    names, pubs, lines, signs, patterns, profiles, masks = (Index() for _ in range(7))
    rows = sorted((patterns((ss, ps, hs, line, kind, pub)), days, ms) for ss, ps, hs, line, kind, pub, ms, days in
                  sorted(trips, key=lambda t: (t[5], t[3], t[4], [new[s] for s in t[0]], t[2], t[1])))
    out = Out()
    for n in (VERSION, *(head[name] for name in HEAD)):
        out.number(n)
    out.text(head['release'])
    stop_names = [names(s[0]) for s in stops]
    out.number(len(names.of))
    for name in names.of:
        out.text(name)
    out.number(len(stops))
    out.deltas(s[3] for s in stops)
    out.deltas(s[4] for s in stops)
    out.deltas(stop_names)
    for s in stops:
        out.text(s[1])
        out.text(s[2])
    out.number(len(patterns.of))
    for ss, _, _, line, kind, pub in patterns.of:
        for n in (pubs(pub), kind, lines(line), len(ss)):
            out.number(n)
    for ss, *_ in patterns.of:
        out.deltas(new[s] for s in ss)
    for _, ps, *_ in patterns.of:
        out.runs(ps)
    for _, _, hs, *_ in patterns.of:
        out.runs([signs(h) for h in hs])
    out.number(len(pubs.of))
    for pub in pubs.of:
        source, agency, day = publishers[pub]
        out.text(source)
        out.text(agency)
        out.signed(day)
    for texts in (lines.of, signs.of):
        out.number(len(texts))
        for text in texts:
            out.text(text)
    profile = [profiles(tuple(b - a for a, b in zip(ms, ms[1:]))) for _, _, ms in rows]
    out.number(len(profiles.of))
    for steps in profiles.of:
        out.number(len(steps))
        for step in steps:
            out.signed(step)
    mask = [masks(days) for _, days, _ in rows]
    out.number(len(masks.of))
    for days in masks.of:
        out.runs(week_numbers(days))
    out.number(len(rows))
    out.deltas(r[0] for r in rows)
    out.deltas(mask)
    out.deltas(r[2][0] for r in rows)
    out.deltas(profile)
    return bytes(out.bytes)


def decode(raw):
    """encode() read back: (head, publishers, stops, trips)."""
    data = In(raw)
    if data.number() != VERSION:
        raise ValueError('Another timetable format')
    head = {name: data.number() for name in HEAD}
    head['release'] = data.text()
    names = [data.text() for _ in range(data.number())]
    count = data.number()
    lats, lons, named = (data.deltas(count) for _ in range(3))
    stops = [(names[named[i]], data.text(), data.text(), lats[i], lons[i]) for i in range(count)]
    patterns = [[data.number() for _ in range(4)] for _ in range(data.number())]
    at = [data.deltas(p[3]) for p in patterns]
    pickups = [data.runs() for _ in patterns]
    signed = [data.runs() for _ in patterns]
    publishers = [(data.text(), data.text(), data.signed()) for _ in range(data.number())]
    lines = [data.text() for _ in range(data.number())]
    signs = [data.text() for _ in range(data.number())]
    profiles = [[data.signed() for _ in range(data.number())] for _ in range(data.number())]
    masks = [sum(week << 7 * i for i, week in enumerate(data.runs())) for _ in range(data.number())]
    count = data.number()
    columns = [data.deltas(count) for _ in range(4)]
    if data.at != len(raw):
        raise ValueError('A timetable page with bytes left over')
    trips = []
    for pattern, days, minute, profile in zip(*columns):
        pub, kind, line, _ = patterns[pattern]
        minutes = [minute]
        for step in profiles[profile]:
            minutes.append(minutes[-1] + step)
        trips.append((tuple(at[pattern]), tuple(pickups[pattern]), tuple(signs[h] for h in signed[pattern]), lines[line],
                      kind, pub, tuple(minutes), masks[days]))
    return head, publishers, stops, trips


def pack(raw):
    """Deflated in zlib's own wrapping, whose checksum finds a page that isn't whole."""
    return zlib.compress(raw, 9)


def part(stops, trips, days=-1, at=None):
    """The trips' departures from some of the stops on some of the days, the same trips once. at: {stop: [(trip, its
    place in the trip)]}, for many parts of one list."""
    at = at or index(trips)
    places = defaultdict(list)
    for s in stops:
        for trip, j in at.get(s, ()):
            places[trip].append(j)
    found = defaultdict(int)
    for trip, js in places.items():
        ss, ps, hs, line, kind, pub, ms, mask = trips[trip]
        if mask & days:
            js.sort()
            found[tuple(ss[j] for j in js), tuple(ps[j] for j in js), tuple(hs[j] for j in js), line, kind, pub,
                  tuple(ms[j] for j in js)] |= mask & days
    number = {s: i for i, s in enumerate(stops)}
    return [(tuple(number[s] for s in key[0]), *key[1:], mask) for key, mask in found.items()]


def index(trips):
    at = defaultdict(list)
    for trip, t in enumerate(trips):
        for j, s in enumerate(t[0]):
            at[s].append((trip, j))
    return at


def square(lat, lon):
    """A place on the web map's square, 0–1 east and south, and a metre there."""
    lat = math.radians(lat)
    return (lon + 180) / 360, (1 - math.asinh(math.tan(lat)) / math.pi) / 2, 1 / (EARTH * math.cos(lat))


class Cells:
    """The country cut into cells that hold about the same amount: a square cut in four while its bit is 1, kept as those
    bits in hex. The same cut every day, so a place gives its cell with nothing read first."""

    def __init__(self, bits):
        self.bits = bin(int('1' + bits, 16))[2:].removeprefix('1')  # ('1' keeps the zeros in front)
        self.leaves, self.below = [], {}
        end = self._read(0, 0, 0, 0)
        if '1' in self.bits[end:]:
            raise ValueError('The cells have bits left over')

    def _read(self, at, z, x, y):
        split = self.bits[at] == '1'
        at += 1
        if not split:
            self.below[z, x, y] = len(self.leaves)
            self.leaves.append((z, x, y))
            return at
        for i in range(4):
            at = self._read(at, z + 1, 2 * x + i % 2, 2 * y + i // 2)
        return at

    def of(self, lat, lon):
        x, y, _ = square(lat, lon)
        z = 0
        while (z, int(x * 2**z), int(y * 2**z)) not in self.below:
            z += 1
        return self.below[z, int(x * 2**z), int(y * 2**z)]

    def members(self, stops, margin):
        """Each cell's stops: the ones in it, and the ones up to margin metres outside it."""
        result = [[] for _ in self.leaves]
        for s, (lat, lon) in stops:
            x, y, metre = square(lat, lon)
            m = margin * metre
            todo = [(0, 0, 0)]
            while todo:
                z, i, j = todo.pop()
                w = 2.0**-z
                if i * w - m <= x < (i + 1) * w + m and j * w - m <= y < (j + 1) * w + m:
                    if (z, i, j) in self.below:
                        result[self.below[z, i, j]].append(s)
                    else:
                        todo += [(z + 1, 2 * i + a, 2 * j + b) for a in (0, 1) for b in (0, 1)]
        return result
