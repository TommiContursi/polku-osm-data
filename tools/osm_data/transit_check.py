#!/usr/bin/env python3
"""Compares a timetable release with the publishers' own packages: every departure from every stop on every day, both
ways. Written from the GTFS reference and from the format's description (README.md, Timetables) with Python's own library
alone, and shares no code with transit.py or transit_pack.py, so a mistake there isn't repeated here."""

import argparse
import bisect
import collections
import csv
import datetime
import io
import json
import math
import multiprocessing
from pathlib import Path
import re
import sys
import time
import zipfile
import zlib

csv.field_size_limit(1 << 24)
EPOCH = datetime.date(1970, 1, 1)
NEAR = 150  # m: a departure an earlier package has may be at its own place for the stop
CLOSE, FAR = 2, 10  # minutes between two packages' times for one departure; the ones over CLOSE are counted
FAR_SHARE = 0.005  # of a package's departures may be FAR
TWICE_SHARE = 0.005  # of the release may be there from two packages: 0.2 % is, second buses among them
SHARE = 120 * 1024**2  # bytes of a package compared by one process
SHOWN = 20  # differences written out


# The release, from the format's description


def page(body):
    """A page's (head, publishers, stops, trips)."""
    raw = memoryview(zlib.decompress(body))
    position = 0

    def u():
        nonlocal position
        value = scale = 0
        while raw[position] & 0x80:
            value += (raw[position] & 0x7F) << scale
            scale += 7
            position += 1
        value += raw[position] << scale
        position += 1
        return value

    def i():
        value = u()
        return value >> 1 if value % 2 == 0 else -(value >> 1) - 1

    def string():
        nonlocal position
        length = u()
        position += length
        return str(raw[position - length:position], 'utf-8')

    def running(count):
        total, values = 0, []
        for _ in range(count):
            total += i()
            values.append(total)
        return values

    def repeated():
        values = []
        for _ in range(u()):
            value, times = u(), u()
            values.extend([value] * times)
        return values
    assert u() == 1, 'format version'
    head = dict(zip(('base', 'made', 'first', 'last', 'more'), (u() for _ in range(5))))
    head['release'] = string()
    names = [string() for _ in range(u())]
    total = u()
    lat, lon, name = running(total), running(total), running(total)
    stops = [(names[name[n]], string(), string(), lat[n], lon[n]) for n in range(total)]
    shapes = [(u(), u(), u(), u()) for _ in range(u())]
    calls = [running(shape[3]) for shape in shapes]
    pickups = [repeated() for _ in shapes]
    heads = [repeated() for _ in shapes]
    publishers = [(string(), string(), i()) for _ in range(u())]
    lines = [string() for _ in range(u())]
    signs = [string() for _ in range(u())]
    gaps = [[i() for _ in range(u())] for _ in range(u())]
    days = []
    for _ in range(u()):
        value = 0
        for week in reversed(repeated()):
            value = value * 128 + week
        days.append(value)
    total = u()
    trips = []
    for shape, day, start, gap in zip(running(total), running(total), running(total), running(total)):
        times = [start]
        for step in gaps[gap]:
            times.append(times[-1] + step)
        publisher, kind, line, count = shapes[shape]
        assert len(times) == count == len(pickups[shape]) == len(heads[shape]), 'columns of one length'
        trips.append((publisher, kind, lines[line], days[day], [
            (calls[shape][k], times[k], pickups[shape][k], signs[heads[shape][k]]) for k in range(count)]))
    assert position == len(raw), 'nothing after the last column'
    return head, publishers, stops, trips


def cell_places(bits):
    """The cells as (west, south, east, north), from the hexadecimal digits of the cut: 1 is a square cut in four,
    north-west, north-east, south-west, south-east."""
    flags = ''.join(format(int(digit, 16), '04b') for digit in bits)
    cells, square, used = [], [(0.0, 0.0, 1.0)], 0
    while square:
        x, y, size = square.pop()
        used += 1
        if flags[used - 1] == '0':
            cells.append((x, y, size))
        else:
            half = size / 2
            square += [(x + half, y + half, half), (x, y + half, half), (x + half, y, half), (x, y, half)]
    assert '1' not in flags[used:] and len(flags) - used < 4, 'the whole cut is used'
    return cells


def on_square(lat, lon):
    s = math.sin(math.radians(lat))
    return lon / 360 + 0.5, 0.5 - math.log((1 + s) / (1 - s)) / (4 * math.pi)


# A package, from the GTFS reference


def rows(archive, name):
    if name not in archive.namelist():
        return
    with archive.open(name) as body:
        yield from csv.DictReader(io.TextIOWrapper(body, 'utf-8-sig', newline=''))


def service_days(archive, base, first):
    """{service: days}, from calendar.txt with calendar_dates.txt's exceptions, as numbers whose bit n is base + n."""
    when = lambda text: (datetime.datetime.strptime(text.strip(), '%Y%m%d').date() - base).days
    names = ('monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday')
    runs = collections.defaultdict(set)
    for row in rows(archive, 'calendar.txt'):
        begin, end = max(first, when(row['start_date'])), when(row['end_date'])
        runs[row['service_id']].update(day for day in range(begin, end + 1) if row[names[(base + datetime.timedelta(day)).weekday()]] == '1')
    for row in rows(archive, 'calendar_dates.txt'):
        day = when(row['date'])
        if day >= first:
            (runs[row['service_id']].add if row['exception_type'].strip() == '1' else runs[row['service_id']].discard)(day)
    return {service: sum(1 << day for day in days) for service, days in runs.items() if days}


def mine(share, agency, line):
    """Is a line, whoever drives it, in this share, (which, of how many), of a large package?"""
    return zlib.crc32((letters(line) or '@' + letters(agency)).encode()) % share[1] == share[0]


def package_trips(path, base, first, share):
    """Every trip of a share's lines that runs, as (agency, kind, line, days, its calls with a departure, its call after the last of them)
    with the stops as (name, code, platform, lat, lon)."""
    with zipfile.ZipFile(path) as archive:
        agencies = {row.get('agency_id', ''): row['agency_name'] for row in rows(archive, 'agency.txt')}
        only = next(iter(agencies.values())) if agencies else ''
        routes = {}
        for row in rows(archive, 'routes.txt'):
            kind = int(row['route_type'] or -1)
            if kind in (0, 3, 11) or 700 <= kind < 1000:
                route = agencies.get(row.get('agency_id') or '', only), kind, (row.get('route_short_name') or '').strip()
                if mine(share, route[0], route[2]):
                    routes[row['route_id']] = route
        days = service_days(archive, base, first)
        trips = {row['trip_id']: (*routes[row['route_id']], days[row['service_id']], (row.get('trip_headsign') or '').strip())
                 for row in rows(archive, 'trips.txt') if row['route_id'] in routes and row['service_id'] in days}
        stops = {row['stop_id']: ((row.get('stop_name') or '').strip(), (row.get('stop_code') or '').strip(), (row.get('platform_code') or '').strip(),
                                  float(row['stop_lat'] or 'nan'), float(row['stop_lon'] or 'nan')) for row in rows(archive, 'stops.txt')}
        calls = collections.defaultdict(list)
        with archive.open('stop_times.txt') as body:
            table = csv.reader(io.TextIOWrapper(body, 'utf-8-sig', newline=''))
            header = [name.strip() for name in next(table)]
            where = [header.index(name) if name in header else None for name in
                     ('trip_id', 'stop_sequence', 'stop_id', 'departure_time', 'arrival_time', 'pickup_type', 'stop_headsign')]
            trip, order, stop, leaves, comes, pickup, sign = where
            for row in table:
                if row and row[trip] in trips:
                    at = row[leaves] or row[comes]
                    hour, minute = at.split(':')[:2]
                    calls[row[trip]].append((int(row[order]), row[stop], int(hour) * 60 + int(minute),
                                             (row[pickup] if pickup is not None else '') or '0', (row[sign].strip() if sign is not None else '')))
    for trip, visited in calls.items():
        visited.sort()
        agency, kind, line, runs, headsign = trips[trip]
        last = next((stops[stop][0] for _, stop, *_ in reversed(visited) if stop in stops and stops[stop][0]), '')
        yield agency, kind, line, runs, [(stops[stop], minute, int(pickup), sign or headsign or last)
                                         for _, stop, minute, pickup, sign in visited[:-1] if pickup != '1' and stop in stops and not math.isnan(stops[stop][3] + stops[stop][4])]


# Comparing


def kept_place(stop):
    return *stop[:3], round(stop[3] * 50000), round(stop[4] * 25000)


def metres(a, b):
    """From a kept place to another, east and north."""
    return ((b[1] - a[1]) / 25000 * 111320 * math.cos(math.radians(a[0] / 50000)), (b[0] - a[0]) / 50000 * 111320)


def direction(places, k):
    pair = places[k:k + 2] if k + 1 < len(places) else places[-2:]
    return metres(pair[0], pair[1]) if len(pair) == 2 else (0, 0)


def letters(text):
    return ''.join(c for c in text.lower() if c.isalnum())


def tally(sets):
    """[the days in at least one of these sets, in at least two, and so on]."""
    levels = []
    for days in sets:
        for n, level in enumerate(levels):
            levels[n], days = level | days, level & days
        if days:
            levels.append(days)
    return levels


HAVE = None


def index(release):
    """The release's departures: each one exactly, the lines by stop, and the stops by place."""
    head, publishers, stops, trips = release
    exact, own = collections.defaultdict(int), collections.defaultdict(list)
    by_line, squares = collections.defaultdict(list), collections.defaultdict(set)
    for number, (publisher, kind, line, days, calls) in enumerate(trips):
        source, agency, _ = publishers[publisher]
        places = [stops[call[0]][3:] for call in calls]
        for k, (stop, minute, pickup, sign) in enumerate(calls):
            exact[source, agency, kind, line, stops[stop], minute, pickup, sign] |= days
            entry = minute, number, direction(places, k)
            by_line[places[k], letters(line)].append(entry)
            by_line[places[k], '@' + letters(agency)].append(entry)
            squares[places[k][0] // 200, places[k][1] // 200].add(places[k])  # over 153 m each way as far as 72° N
    for entries in by_line.values():
        entries.sort()
    for (*who, stop, minute, pickup, sign), days in exact.items():
        own[*who, minute, pickup, sign].append((stop[3:], days))
    return exact, own, by_line, squares, [(days, len(calls), publishers[publisher][0]) for publisher, _, _, days, calls in trips]


def twice(by_line, trips, publishers):
    """How many departures have another of their line within CLOSE minutes at the same place, from another package."""
    count, source = 0, [publishers[publisher][0] for publisher, *_ in trips]
    for (_, line), entries in by_line.items():
        if not line or line[0] == '@':
            continue
        for n, (minute, number, _) in enumerate(entries):
            for later, other, _ in entries[n + 1:]:
                if later > minute + CLOSE:
                    break
                if source[number] != source[other]:
                    count += (trips[number][3] & trips[other][3]).bit_count()
    return count


def compare(job):
    """compare_package(), and what it stumbled on as a difference: (source, counts, differences)."""
    try:
        return compare_package(job)
    except Exception as error:
        return job[0], collections.Counter(), [f'{job[0]}: {type(error).__name__}: {error}']


def compare_package(job):
    """One package against the release: (source, counts, differences)."""
    source, path, base, first, order, skipped, share = job
    exact, own, by_line, squares, there = HAVE
    counts, wrong = collections.Counter(), []
    folded, keys = collections.defaultdict(int), {}  # trips alike but for their days; and a stop as the release keeps it
    for agency, kind, line, runs, calls in package_trips(path, base, first, share):
        if 'flixbus' in agency.lower():
            counts['left out'] += len(calls) * runs.bit_count()
        elif agency not in skipped and calls:
            folded[agency, kind, line, tuple(calls)] |= runs

    def beside(place):
        return [spot for a in (-1, 0, 1) for b in (-1, 0, 1) for spot in squares.get((place[0] // 200 + a, place[1] // 200 + b), ())
                if math.hypot(*metres(place, spot)) <= NEAR + 3]
    around, ours = {}, collections.defaultdict(int)
    leaving, elsewhere = collections.defaultdict(lambda: collections.defaultdict(int)), set()  # {a place and a line: {minute: days}}
    for (agency, kind, line, calls), runs in folded.items():
        places = [keys.setdefault(call[0], kept_place(call[0])) for call in calls]
        left = []
        for k, (_, minute, pickup, sign) in enumerate(calls):
            key = source, agency, kind, line, places[k], minute, pickup, sign
            ours[key] |= runs
            days = runs & ~exact.get(key, 0)
            counts['departures'] += runs.bit_count()
            counts['the same'] += (runs & ~days).bit_count()
            if days:  # its own, at the place another package has for the stop
                for spot, its in own.get((source, agency, kind, line, minute, pickup, sign), ()):
                    if days & its and math.hypot(*metres(places[k][3:], spot)) <= NEAR + 3:
                        counts['at another package\'s stop'] += (days & its).bit_count()
                        days &= ~its
            left.append(days)
        spots, name = [place[3:] for place in places], letters(line) or '@' + letters(agency)
        if not any(left):
            for place, call in zip(spots, calls):
                leaving[place, name][call[1]] |= runs
            continue
        # The ones that aren't there: another package's trip has them, one that shares three stops or is wholly in this one
        shared, drifted = collections.defaultdict(dict), [0] * len(calls)
        for k, place in enumerate(spots):
            if place not in around:
                around[place] = beside(place)
            east, north = direction(spots, k)
            for spot in around[place]:
                entries = by_line.get((spot, name), ())
                for n in range(bisect.bisect_left(entries, (calls[k][1] - FAR,)), len(entries)):
                    minute, number, (x, y) = entries[n]
                    if minute > calls[k][1] + FAR:
                        break
                    if east * x + north * y >= 0 and there[number][0] & runs and order[there[number][2]] < order[source]:
                        off = abs(minute - calls[k][1])
                        if off < shared[number].get(k, 99):
                            shared[number][k] = off
        for number, stops in shared.items():
            days, size, _ = there[number]
            near = sum(off <= CLOSE for off in stops.values())
            if near >= min(3, len(calls), size) and (near >= 3 or not any(off for off in stops.values() if off <= CLOSE)):
                for k, off in stops.items():
                    counts['in another package' if off <= CLOSE else 'in another package, minutes off'] += (left[k] & days).bit_count()
                    if off > CLOSE:
                        drifted[k] |= left[k] & days
                    elif left[k] & days:
                        elsewhere.add((spots[k], name))
                    left[k] &= ~days
        for k, place in enumerate(spots):
            leaving[place, name][calls[k][1]] |= runs & ~drifted[k] & ~left[k]
        for k, days in enumerate(left):
            if days:
                counts['missing'] += days.bit_count()
                if len(wrong) < SHOWN:
                    wrong.append(f'missing: {source}, {agency}, line {line!r}, {places[k]}, {calls[k][1] // 60}:{calls[k][1] % 60:02}, {calls[k][3]!r}, '
                                 f'first on day {(days & -days).bit_length() - 1}')
    # As many as there are: another package's one departure isn't two of these, minutes apart
    for place, name in elsewhere:
        its, here = sorted(leaving[place, name].items()), [entry for spot in around[place] for entry in by_line.get((spot, name), ())]
        for i, (start, _) in enumerate(its):
            for j in range(i + 1, len(its)):
                end = its[j][0]
                if end > start + 2 * CLOSE:
                    break
                many = tally(days for _, days in its[i:j + 1])
                if len(many) < 2:
                    continue
                there_are = tally(there[number][0] for minute, number, _ in here
                                  if start - CLOSE <= minute <= end + CLOSE and order[there[number][2]] <= order[source])
                fewer = 0
                for n, days in enumerate(many):
                    fewer |= days & ~(there_are[n] if n < len(there_are) else 0)
                if fewer:
                    counts['fewer'] += fewer.bit_count()
                    if len(wrong) < SHOWN:
                        wrong.append(f'fewer: {source}, {name!r}, {place}, {start // 60}:{start % 60:02}-{end // 60}:{end % 60:02}, first on day {(fewer & -fewer).bit_length() - 1}')
    # and nothing in the release that the package doesn't have, at that stop or, where that's another package's, beside it
    extras = [(key, runs & ~ours.get(key, 0)) for key, runs in exact.items() if key[0] == source and key[1] not in skipped and mine(share, key[1], key[3])]
    extras = [(key, runs) for key, runs in extras if runs]
    beside_it = collections.defaultdict(list)
    for (_, agency, kind, line, place, minute, pickup, sign), days in ours.items() if extras else ():
        beside_it[agency, kind, line, minute, pickup, sign].append((place[3:], days))
    for key, runs in extras:
        _, agency, kind, line, place, minute, pickup, sign = key
        for spot, days in beside_it.get((agency, kind, line, minute, pickup, sign), ()):
            if runs & days and math.hypot(*metres(place[3:], spot)) <= NEAR + 3:
                runs &= ~days
        if runs:
            counts['extra'] += runs.bit_count()
            if len(wrong) < 2 * SHOWN:
                wrong.append(f'extra: {key}, first on day {(runs & -runs).bit_length() - 1}')
    return source, counts, wrong


WHOLE = None


def compare_cell(job):
    """One cell against the country: the stops in it and round it, each with exactly the departures it has there."""
    cell, (x, y, size), bodies = job
    head, publishers, stops, whole, at, grid, margin = WHOLE
    metre = lambda lat: 1 / (40075016.686 * math.cos(math.radians(lat)))
    reach = margin * metre(72)  # the most that the margin is here; each stop's own below
    if size < 1 / 16:
        across = range(int((x - reach) * 4096), int((x + size + reach) * 4096) + 1)
        down = range(int((y - reach) * 4096), int((y + size + reach) * 4096) + 1)
        near = [n for a in across for b in down for n in grid.get((a, b), ())]
    else:
        near = range(len(stops))
    must, inside = set(), 0
    for n in near:
        own = (margin - 1) * metre(stops[n][3] / 50000)
        if x - own < at[n][0] < x + size + own and y - own < at[n][1] < y + size + own:
            must.add(n)
        inside += x <= at[n][0] < x + size and y <= at[n][1] < y + size
    if not bodies:
        return inside, [f'cell {cell} is empty, with {len(must)} stops'] if must else []
    wrong, upto, numbers = [], head['first'] - 1, {stops[n]: n for n in near}
    for part, body in enumerate(bodies):
        its, its_publishers, its_stops, its_trips = page(body)
        if any(its[name] != head[name] for name in ('release', 'base', 'made')):
            wrong.append(f'cell {cell} is of another release')
        if its['first'] != upto + 1 or its['more'] != (part + 1 < len(bodies)):
            wrong.append(f'cell {cell}: its pages\' days don\'t follow')
        upto = its['last']
        known = [numbers.get(stop) for stop in its_stops]
        if None in known or not must <= set(known):
            wrong.append(f'cell {cell} has other stops')
            continue
        mine = [collections.defaultdict(int) for _ in its_stops]
        for publisher, kind, line, days, calls in its_trips:
            for stop, minute, pickup, sign in calls:
                mine[stop][its_publishers[publisher], kind, line, minute, pickup, sign] |= days
        # its own days', the two evenings' before that can run into them, and the day's after, as the clocks can change
        window = (1 << its['last'] + 2) - (1 << its['first'] - 2)
        for n, found in zip(known, mine):
            if {key: days & window for key, days in whole[n].items() if days & window} != found:
                wrong.append(f'cell {cell}: other departures at {stops[n]}')
    if upto != head['last']:
        wrong.append(f'cell {cell} ends on day {upto}, not {head["last"]}')
    return inside, wrong


def compare_cells(folder, release, cut, slot, margin):
    global WHOLE
    head, publishers, stops, trips = release
    whole = [collections.defaultdict(int) for _ in stops]
    for publisher, kind, line, days, calls in trips:
        for stop, minute, pickup, sign in calls:
            whole[stop][publishers[publisher], kind, line, minute, pickup, sign] |= days
    cells = cell_places(cut)
    levels = [(folder / f'cells-{n}.dat').read_bytes() for n in range(1, len(list(folder.glob('cells-*.dat'))) + 1)]
    if any(len(level) != slot * len(cells) for level in levels):
        return ['the cells\' files aren\'t a slot for each cell'], {}
    at = [on_square(stop[3] / 50000, stop[4] / 25000) for stop in stops]
    grid = collections.defaultdict(list)
    for n, (x, y) in enumerate(at):
        grid[int(x * 4096), int(y * 4096)].append(n)
    jobs, largest = [], 0
    for cell, place in enumerate(cells):
        bodies = []
        for level in levels:
            length = int.from_bytes(level[cell * slot:cell * slot + 2], 'big')
            if length:
                bodies.append(level[cell * slot + 2:cell * slot + 2 + length])
                largest = max(largest, length + 2)
        jobs.append((cell, place, bodies))
    WHOLE = head, publishers, stops, whole, at, grid, margin
    with multiprocessing.get_context('fork').Pool(4) as pool:
        result = pool.map(compare_cell, jobs, chunksize=16)
    inside = sum(count for count, _ in result)
    wrong = [sentence for _, sentences in result for sentence in sentences]
    if inside != len(stops):
        wrong.append(f'{inside} of {len(stops)} stops lie in a cell')
    return wrong, {'cells': len(cells), 'largest_answer': largest, 'stops_in_a_cell': inside}


def check(folder, packages, cut, last=None, today=None, slot=9600, margin=60, doubts=None):
    """The differences, as sentences. last: the folder of the release before, for the publishers that kept theirs.
    doubts: a list that gets the sources to blame, if all of the differences are some package's."""
    global HAVE
    started = time.monotonic()
    report = json.loads((folder / 'report.json').read_text())
    release = page((folder / 'country.dat').read_bytes())
    head, publishers, stops, trips = release
    today = today or datetime.date.fromisoformat(report['day'])
    base = EPOCH + datetime.timedelta(head['base'])
    first = (today - base).days - 2
    wrong = []
    if base.weekday() or (today - base).days != head['made'] or head['first'] != head['made'] or first < 0 or head['more']:
        wrong.append('the days don\'t start as they should')
    if any(days & ((1 << first) - 1) for *_, days, _ in trips):
        wrong.append('a trip before the first day')
    order = {source: n for n, source in enumerate(report['order'])}
    sources = {source for source, _, _ in publishers}
    kept = collections.defaultdict(set)  # publishers whose last timetable is in
    for entry in report['publishers']:
        if entry['day'] != (today - EPOCH).days:
            kept[entry['source']].add(entry['agency'])
    for source, agency, day in publishers:
        if (day != (today - EPOCH).days) != (agency in kept[source]):
            wrong.append(f'{source}, {agency}: another day than in the report')
    HAVE = index(release)
    jobs = []
    for source in order:
        if source not in report['failed']:
            path = packages / f'{source}.zip'
            shares = path.stat().st_size // SHARE + 1
            jobs += [(source, path, base, first, order, kept[source], (n, shares)) for n in range(shares)]
    jobs.sort(key=lambda job: -job[1].stat().st_size)
    result, blamed, others = collections.defaultdict(collections.Counter), set(), len(wrong)
    with multiprocessing.get_context('fork').Pool(4) as pool:
        for source, counts, differences in pool.imap_unordered(compare, jobs):
            result[source] += counts
            wrong += differences
            if differences:
                blamed.add(source)
    for source, counts in result.items():
        off = counts['in another package, minutes off']
        if off > FAR_SHARE * counts['departures']:
            wrong.append(f'{source}: {off} departures {CLOSE + 1} to {FAR} minutes off')
            blamed.add(source)
    of_packages = len(wrong) - others
    missing_source = sources - set(order)
    if missing_source:
        wrong.append(f'unknown sources: {missing_source}')
    if any(kept.values()):
        wrong += compare_kept(release, last, kept, base, first) if last else ['publishers kept, and no release before this one']
    differences, taps = compare_cells(folder, release, cut, slot, margin)
    wrong += differences
    again, whole = twice(HAVE[2], trips, publishers), sum(len(calls) * days.bit_count() for *_, days, calls in trips)
    if again > TWICE_SHARE * whole:
        wrong.append(f'{again} of {whole} departures are there from two packages')
    if len({stop for *_, calls in trips for stop, *_ in calls}) != report['stops_with_departures']:
        wrong.append('another number of stops than in the report')
    if doubts is not None and len(wrong) == of_packages:
        doubts += sorted(blamed)
    totals = collections.Counter()
    for counts in result.values():
        totals.update(counts)
    print(json.dumps({'packages': result, 'all': totals, 'taps': taps, 'there from two packages': again, 'differences': len(wrong), 'seconds': round(time.monotonic() - started)}, indent=1, ensure_ascii=False))
    return wrong


def compare_kept(release, last, kept, base, first):
    """A publisher that kept its last timetable: nothing in it but what the last release had."""
    head, publishers, stops, trips = page((last / 'country.dat').read_bytes())
    shift = (base - EPOCH).days - head['base']
    before = collections.defaultdict(int)
    dates = {}
    for publisher, kind, line, days, calls in trips:
        source, agency, day = publishers[publisher]
        dates[source, agency] = day
        for stop, minute, pickup, sign in calls:
            before[source, agency, kind, line, minute, pickup, sign, stops[stop]] |= days >> shift if shift >= 0 else days << -shift
    wrong, now = [], collections.defaultdict(int)
    for publisher, kind, line, days, calls in release[3]:
        source, agency, day = release[1][publisher]
        if agency in kept[source]:
            if dates.get((source, agency)) != day:
                wrong.append(f'{source}, {agency}: its last timetable has another date')
            for stop, minute, pickup, sign in calls:
                now[source, agency, kind, line, minute, pickup, sign, release[2][stop]] |= days
    for key, days in now.items():
        if days & ~before.get(key, 0):
            wrong.append(f'not in the last release: {key}')
    # What isn't there any more, another one has: the line at that stop, by its name, at about that minute, or at any if it
    # is of the same source and hadn't the line there before (an operator's new name, or a line's new operator)
    alive = -1 << first
    had = {(source, agency, letters(line), stop[0]) for source, agency, _, line, _, _, _, stop in before}
    around, new = collections.defaultdict(list), set()
    for publisher, kind, line, days, calls in release[3]:
        source, agency, _ = release[1][publisher]
        for stop, minute, _, _ in calls:
            name = release[2][stop][0]
            around[letters(line), name].append((minute, days))
            if agency not in kept[source] and (source, agency, letters(line), name) not in had:
                new.add((source, letters(line), name))
    gone = total = 0
    for (source, agency, kind, line, minute, pickup, sign, stop), days in before.items():
        if agency in kept[source]:
            total += (days & alive).bit_count()
            left = days & alive & ~now.get((source, agency, kind, line, minute, pickup, sign, stop), 0)
            if left and (source, letters(line), stop[0]) not in new:
                for other, its in around[letters(line), stop[0]]:
                    if abs(other - minute) <= FAR:
                        left &= ~its
                gone += left.bit_count()
    print(f'Kept: {total} departures of the last release, {gone} of them gone')
    if gone > 0.01 * total:
        wrong.append(f'{gone} of {total} kept departures are gone')
    return wrong[:SHOWN]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('work', type=Path, help='the folder with packages/ and release/')
    parser.add_argument('--last', type=Path, help="the last release's folder")
    parser.add_argument('--doubts', type=Path, help='a file for the list of the sources to build again without, if that can help')
    args = parser.parse_args()
    cut = Path(__file__).with_name('transit_cells.txt').read_text().strip()
    doubts = []
    wrong = check(args.work / 'release', args.work / 'packages', cut, args.last, doubts=doubts)
    if args.doubts and doubts:
        args.doubts.write_text(json.dumps(doubts, ensure_ascii=False))
    if wrong:
        sys.exit('\n'.join([f'{len(wrong)} differences', *wrong[:3 * SHOWN]]))
    print('Every departure is as its publisher has it')


if __name__ == '__main__':
    main()
