#!/usr/bin/env python3
"""Finland's bus and tram timetables: every publisher's GTFS package read, the same trips from two of them joined, and
packed (transit_pack.py) as the whole country and as cells of one request each. transit_check.py compares the result
with the packages. A publisher that fails keeps its last timetable, under that day's date."""

import argparse
from bisect import bisect_left
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
import json
import math
import multiprocessing
import os
from pathlib import Path
import re
import shutil
import sys
import time
import urllib.request
from urllib.parse import urlsplit
import zipfile
import zlib
from zoneinfo import ZoneInfo

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.osm_data import maintenance, publish, transit_pack
from tools.osm_data.publish import require
from tools.osm_data.routing import stamp

FOLDER = 'polku-transit'
AGENT = 'polku-osm-data/1.0 (+https://github.com/TommiContursi/polku-osm-data)'
WALTTI = {203: 'Hämeenlinna', 207: 'Joensuu', 209: 'Jyväskylä', 211: 'Kajaani', 217: 'Kotka', 219: 'Kouvola', 221: 'Kuopio',
          223: 'Lahti', 225: 'Lappeenranta', 227: 'Mikkeli', 229: 'Oulu', 231: 'Pori', 232: 'Raasepori', 237: 'Rovaniemi',
          239: 'Salo', 249: 'Vaasa'}
# {name: address}, the ones that publish their own first: a trip already there isn't taken again from the ones after it.
# The national package lacks some of the towns' trips, and has every other operator's.
SOURCES = {
    'HSL': 'https://infopalvelut.storage.hsldev.com/gtfs/hsl.zip',
    'Föli': 'https://data.foli.fi/gtfs/gtfs.zip',
    'Nysse': 'https://data.itsfactory.fi/journeys/files/gtfs/latest/gtfs_tampere.zip',
    **{f'Waltti {town}': f'https://tvv.fra1.digitaloceanspaces.com/{n}.zip' for n, town in WALTTI.items()},
    **{f'Matkahuolto {n}': f'https://minfoapi.matkahuolto.fi/gtfs/{n}/gtfs.zip' for n in ('036', '177', '198', '458')},
    'Fintraffic': 'https://mobility.mobility-database.fintraffic.fi/static/finland_gtfs.zip',
}
LEFT_OUT = re.compile('flixbus', re.IGNORECASE)  # agencies whose trips aren't open data
WAITS = (0, 60, 300)  # seconds before each try of a download
NIGHTS = 2  # service days kept from before today: a trip can run past its day's second midnight
SAME = 150  # m between two packages' places for one stop
POLE = 40  # m: with a stop this near that has departures, one without any isn't kept
MINUTES, DRIFT = 2, 10  # apart in one trip's two timetables, and at a few of its stops
SHRUNK, TRUST = 0.5, 7  # an agency with under half of its last departures keeps the last timetable, for 7 days
AHEAD, COUNTED = 14, 60  # days compared for that, and days the report counts
# The cut (transit_pack.Cells), made with `cut` from the timetable of 2026-12-26; another cut needs another live name
CUT = Path(__file__).with_name('transit_cells.txt').read_text().strip()
LIVE = 'live-1.dat'
MARGIN = 60  # m round a cell: how far a stop's place on a map can be from its timetable's
SLOT = 9_600  # bytes, so an answer with its headers stays within 10 kB
KEEP = 7  # releases


def today_in_finland():
    return datetime.now(ZoneInfo('Europe/Helsinki')).date()


def number(day):
    return (day - date(1970, 1, 1)).days


def monday(day):
    """The day that every number of days counts from: the Monday of the first service day kept."""
    first = day - timedelta(NIGHTS)
    return first - timedelta(first.weekday())


# Reading


def fetch(name, url, target):
    failure = None
    for wait in WAITS:
        time.sleep(wait)
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent': AGENT}), timeout=120) as answer, \
                    open(target, 'wb') as body:
                shutil.copyfileobj(answer, body, 1 << 20)
            require(zipfile.is_zipfile(target), 'not a zip file')
            return
        except (OSError, RuntimeError, ValueError) as error:
            failure = error
            print(f'{name}: {error}', flush=True)
    target.unlink(missing_ok=True)
    raise RuntimeError(f'no download: {failure}')


def fetch_all(folder):
    """Every package into folder, one at a time from each host. {name: what stopped it}."""
    hosts, failed = defaultdict(list), {}
    for name, url in SOURCES.items():
        hosts[urlsplit(url).hostname].append((name, url))

    def one_host(packages):
        for name, url in packages:
            try:
                fetch(name, url, folder / f'{name}.zip')
            except RuntimeError as error:
                failed[name] = str(error)
    with ThreadPoolExecutor(len(hosts)) as threads:
        list(threads.map(one_host, hosts.values()))
    return failed


COLUMNS = {'agency': ('agency_id', 'agency_name'), 'routes': ('route_id', 'agency_id', 'route_short_name', 'route_type'),
           'trips': ('trip_id', 'route_id', 'service_id', 'trip_headsign'),
           'stops': ('stop_id', 'stop_name', 'stop_code', 'platform_code', 'stop_lat', 'stop_lon'),
           'stop_times': ('trip_id', 'stop_id', 'stop_sequence', 'departure_time', 'arrival_time', 'pickup_type', 'stop_headsign'),
           'calendar': ('service_id', 'start_date', 'end_date', *'monday tuesday wednesday thursday friday saturday sunday'.split()),
           'calendar_dates': ('service_id', 'date', 'exception_type'), 'frequencies': ('trip_id',)}
OPTIONAL = {'calendar', 'calendar_dates', 'frequencies'}


def days_of(calendar, dates, base, first):
    """{service: its days from first on, a number whose bit n is base + n}."""
    days, start = defaultdict(int), (first - base).days
    offset = lambda text: (date(int(text[:4]), int(text[4:6]), int(text[6:])) - base).days
    for service, begins, ends, *week in calendar:
        for n in range(max(offset(begins), start), offset(ends) + 1):
            if week[n % 7] == '1':
                days[service] |= 1 << n
    for service, day, kind in dates:
        n = offset(day)
        if n >= start:
            days[service] = days[service] | 1 << n if kind == '1' else days[service] & ~(1 << n)
    return days


def read(package, today):
    """A package's bus and tram timetable: its stops (name, code, platform, lat, lon), its trips as transit_pack has them
    with the agency's name for the publisher, and the stops where these buses only let people off."""
    import duckdb  # only where packages are read
    work = Path(package).with_suffix('')
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir()
    db = duckdb.connect()
    db.execute("SET threads = 4; SET preserve_insertion_order = false; SET enable_progress_bar = false")
    with zipfile.ZipFile(package) as archive:
        for table, wanted in COLUMNS.items():
            columns = ', '.join(f'{c} VARCHAR' for c in wanted)
            db.execute(f'CREATE TABLE {table} ({columns})')
            if f'{table}.txt' not in archive.namelist():
                require(table in OPTIONAL, f'no {table}.txt')
                continue
            text = archive.extract(f'{table}.txt', work)
            source = f"read_csv('{text.replace(chr(39), chr(39) * 2)}', all_varchar = true, header = true, delim = ',', quote = '\"', escape = '\"')"
            there = {row[0] for row in db.execute(f'DESCRIBE SELECT * FROM {source}').fetchall()}
            db.execute(f'INSERT INTO {table} BY NAME SELECT {", ".join(c for c in wanted if c in there)} FROM {source}')
            os.remove(text)
    work.rmdir()
    base = monday(today)
    days = days_of(db.execute('FROM calendar').fetchall(), db.execute('FROM calendar_dates').fetchall(), base, today - timedelta(NIGHTS))
    db.execute("""
        CREATE TABLE ours AS SELECT trip_id, service_id, coalesce(trim(route_short_name), '') AS line, route_type::INT AS kind,
            coalesce(a.agency_name, (SELECT any_value(agency_name) FROM agency)) AS agency, nullif(trim(trip_headsign), '') AS sign
        FROM trips JOIN routes r USING (route_id) LEFT JOIN agency a ON a.agency_id = r.agency_id
        WHERE route_type::INT IN (0, 3, 11) OR route_type::INT BETWEEN 700 AND 999;
        CREATE TABLE places AS SELECT row_number() OVER (ORDER BY stop_id) - 1 AS n, stop_id, coalesce(trim(stop_name), '') AS name,
            coalesce(trim(stop_code), '') AS code, coalesce(trim(platform_code), '') AS platform, stop_lat::DOUBLE AS lat, stop_lon::DOUBLE AS lon
        FROM stops""")
    require(not db.execute('SELECT count(*) FROM frequencies SEMI JOIN ours USING (trip_id)').fetchone()[0],
            'trips that run at intervals (frequencies.txt)')
    db.execute("""
        CREATE TABLE calls AS SELECT trip_id, stop_sequence::INT AS q, n, coalesce(pickup_type::INT, 0) AS pickup, nullif(trim(stop_headsign), '') AS sign,
            string_split(trim(coalesce(departure_time, arrival_time)), ':') AS t, t[1]::INT * 60 + t[2]::INT AS minute
        FROM stop_times SEMI JOIN ours USING (trip_id) JOIN places USING (stop_id)""")
    require(not db.execute('SELECT count(*) FROM calls WHERE minute IS NULL').fetchone()[0], 'a stop without a time')
    # one row for all the trips that differ by their days alone; a trip's last stop has no departure
    rows = db.execute("""
        WITH ends AS (SELECT trip_id, max(q) AS last, arg_max(name, q) AS name FROM calls JOIN places USING (n) GROUP BY trip_id),
        whole AS (SELECT any_value(service_id) AS service, any_value(line) AS line, any_value(kind) AS kind, any_value(agency) AS agency,
                list(c.n ORDER BY q) AS ss, list(pickup ORDER BY q) AS ps, list(coalesce(c.sign, o.sign, ends.name) ORDER BY q) AS hs, list(minute ORDER BY q) AS ms
            FROM calls c JOIN ends USING (trip_id) JOIN ours o USING (trip_id) WHERE q < last AND pickup <> 1 GROUP BY trip_id)
        SELECT ss, ps, hs, line, kind, agency, ms, list(DISTINCT service) FROM whole GROUP BY ALL""").fetchall()
    trips = []
    for ss, ps, hs, line, kind, agency, ms, services in rows:
        runs = 0
        for service in services:
            runs |= days.get(service, 0)
        if runs and not LEFT_OUT.search(agency):
            trips.append((tuple(ss), tuple(ps), tuple(hs), line, kind, agency, tuple(ms), runs))
    stops = [tuple(row) for row in db.execute('SELECT name, code, platform, lat, lon FROM places ORDER BY n').fetchall()]
    running = {service for service, runs in days.items() if runs}
    called = {n for n, service, agency in db.execute('SELECT DISTINCT n, service_id, agency FROM calls JOIN ours USING (trip_id)').fetchall()
              if service in running and not LEFT_OUT.search(agency)}
    return stops, trips, called - {s for t in trips for s in t[0]}


# Yesterday's timetable, for a publisher that fails


def departures(trips, base):
    """{agency: its departures on each day the report counts, from base's first day}."""
    folded = defaultdict(int)
    for t in trips:
        folded[t[5], t[7]] += len(t[0])
    counts = defaultdict(lambda: [0] * (COUNTED + 7))
    for (agency, runs), n in folded.items():
        for day in range(COUNTED + 7):
            if runs >> day & 1:
                counts[agency][day] += n
    return {agency: {'base': number(base), 'departures': days} for agency, days in counts.items()}


def shrunk(old, new, today):
    """Under half of the departures it had for the same coming days?"""
    span = range(number(today), number(today) + AHEAD)
    count = lambda entry: sum(entry['departures'][d - entry['base']] for d in span if 0 <= d - entry['base'] < len(entry['departures'])) if entry else 0
    return count(new) < SHRUNK * count(old)


def carried(last, source, agencies, today):
    """The last release's trips from a source's agencies, as read() gives them: (stops, trips, set())."""
    head, publishers, stops, trips = last['page']
    shift, gone = number(monday(today)) - head['base'], number(today - timedelta(NIGHTS)) - number(monday(today))
    kept = []
    for t in trips:
        name, agency, _ = publishers[t[5]]
        runs = t[7] >> shift >> gone << gone
        if name == source and agency in agencies and runs:
            kept.append((*t[:5], agency, t[6], runs))
    used = {s: i for i, s in enumerate(sorted({s for t in kept for s in t[0]}))}
    places = [(*stops[s][:3], stops[s][3] / transit_pack.SCALE_LAT, stops[s][4] / transit_pack.SCALE_LON) for s in used]
    return places, [(tuple(used[s] for s in t[0]), *t[1:]) for t in kept], set()


def settle(source, fresh, last, today):
    """What a source goes in with, as [(stops, trips, arrivals, {agency: its day})], and its report's entries. Its
    agencies that shrank keep their last timetable for a while, and all of them do if nothing came."""
    base = monday(today)
    old = {agency: entry for name, agency, entry in ((p['source'], p['agency'], p) for p in last['report']['publishers']) if name == source} if last else {}
    if fresh is None:
        require(old, f'{source}: no timetable today and none from before')
        keep, parts, entries = set(old), [], {}
    else:
        stops, trips, arrivals = fresh
        entries = departures(trips, base)
        keep = {agency for agency, entry in old.items()
                if number(today) - entry['day'] < TRUST and shrunk(entry, entries.get(agency), today)}
        trips = [t for t in trips if t[5] not in keep]
        entries = {agency: entry for agency, entry in entries.items() if agency not in keep}
        parts = [(stops, trips, arrivals, {agency: number(today) for agency in entries})]
    if keep:
        parts.append((*carried(last, source, keep, today), {agency: old[agency]['day'] for agency in keep}))
    report = [{'source': source, 'agency': agency, 'day': number(today), **entry} for agency, entry in entries.items()]
    report += [{k: old[agency][k] for k in ('source', 'agency', 'day', 'base', 'departures')} for agency in keep]
    return parts, report


# Joining


def plain(text):
    return re.sub(r'[\W_]+', '', text.lower())


def apart(a, b):
    """Metres east and north from a place (lat, lon) to another near it."""
    return (b[1] - a[1]) * 111_320 * math.cos(math.radians(a[0])), (b[0] - a[0]) * 111_320


class Joined:
    """The country's stops and trips, a source at a time. A trip is an earlier source's trip on the days both run when
    they have the same line, or neither a name for it and the same operator, and leave at least three stops, and half of
    the ones between the first and the last of those, within MINUTES (without a line's name: at the same minute) and SAME
    metres, going the same way. Then what it adds is the stops the other doesn't have."""

    def __init__(self):
        self.stops, self.numbers, self.places = [], {}, []  # places: (lat, lon)
        self.publishers, self.trips, self.arrivals, self.report = [], [], [], defaultdict(Counter)
        # earlier sources' trips whole, their stops by square, and their departures by stop and line
        self.whole, self.near, self.lines = [], defaultdict(list), {}
        self.same = {}  # a stop that is an earlier source's, by the trips they share

    def stop(self, name, code, platform, lat, lon):
        key = name, code, platform, *transit_pack.place(lat, lon)
        if key not in self.numbers:
            self.numbers[key] = len(self.stops)
            self.stops.append(key)
            self.places.append((key[3] / transit_pack.SCALE_LAT, key[4] / transit_pack.SCALE_LON))
        return self.numbers[key]

    def square(self, s):
        return int(self.places[s][0] // 0.002), int(self.places[s][1] // 0.005)  # over SAME metres each way up to 73° N

    def around(self, s):
        i, j = self.square(s)
        return [g for a in (i - 1, i, i + 1) for b in (j - 1, j, j + 1) for g in self.near.get((a, b), ())
                if math.hypot(*apart(self.places[s], self.places[g])) <= SAME]

    def way(self, ss, j):
        """Which way a trip goes from its stop j: to its next stop, or from the one before at its end."""
        a, b = (j, j + 1) if j + 1 < len(ss) else (max(j - 1, 0), j)
        return apart(self.places[ss[a]], self.places[ss[b]])

    def add(self, source, parts):
        whole, new, votes = [], [], defaultdict(Counter)
        for stops, trips, only_arrivals, days in parts:
            numbers = {s: self.stop(*stops[s]) for s in {s for t in trips for s in t[0]} | only_arrivals}
            publisher = {}
            for agency, day in days.items():
                publisher[agency] = len(self.publishers)
                self.publishers.append((source, agency, day))
            around = {g: self.around(g) for g in numbers.values()} if self.lines else {}
            self.arrivals += [numbers[s] for s in only_arrivals]
            for ss, ps, hs, line, kind, agency, ms, runs in trips:
                ss = tuple(numbers[s] for s in ss)
                left = self.missing(ss, line, agency, ms, runs, around, votes) if around else [runs] * len(ss)
                whole.append((ss, ms, runs, line, agency))
                self.report[source]['departures'] += len(ss) * runs.bit_count()
                self.report[source]['kept'] += sum(m.bit_count() for m in left)
                for days_left in set(left) - {0}:
                    js = [j for j in range(len(ss)) if left[j] == days_left]
                    new.append((tuple(ss[j] for j in js), tuple(ps[j] for j in js), tuple(hs[j] for j in js), line, kind, publisher[agency],
                                tuple(ms[j] for j in js), days_left))
        for s, counts in votes.items():
            (best, most), = counts.most_common(1)
            if best != s and most >= 0.8 * counts.total():
                self.same[s] = self.same.get(best, best)
        self.trips += [(tuple(self.same.get(s, s) for s in t[0]), *t[1:]) for t in new]
        if source == list(SOURCES)[-1]:
            return
        lines = defaultdict(list)  # only now, so that a source's trips are never compared with each other
        for ss, ms, runs, line, agency in whole:
            for j, s in enumerate(ss):
                for key in {plain(line), '@' + plain(agency)}:
                    lines[s, key].append((ms[j], len(self.whole), *self.way(ss, j)))
            self.whole.append((ss, ms, runs))
        for place, entries in lines.items():
            self.lines[place] = sorted(self.lines.get(place, []) + entries)
        for s in {s for s, _ in lines}:
            if s not in self.near[self.square(s)]:
                self.near[self.square(s)].append(s)

    def missing(self, ss, line, agency, ms, runs, around, votes):
        """The days on which each of a trip's departures isn't there yet."""
        key, minutes = (plain(line), MINUTES) if plain(line) else ('@' + plain(agency), 0)
        found = defaultdict(dict)  # {an earlier trip: {a stop of this one's: that one's stop}}
        for j, s in enumerate(ss):
            for g in around[s]:
                entries = self.lines.get((g, key))
                if not entries:
                    continue
                dx, dy = self.way(ss, j)
                for i in range(bisect_left(entries, (ms[j] - minutes,)), len(entries)):
                    minute, trip, x, y = entries[i]
                    if minute > ms[j] + minutes:
                        break
                    if self.whole[trip][2] & runs and (dx * x + dy * y > 0 or not (dx or dy) or not (x or y)):
                        found[trip].setdefault(j, g)
        left = [runs] * len(ss)
        for trip, stops in sorted(found.items(), key=lambda item: -len(item[1])):
            if len(stops) < min(3, len(ss)) or 2 * len(stops) < max(stops) - min(stops) + 1:
                continue
            its_stops, its_minutes, its_runs = self.whole[trip]
            days = its_runs & runs
            if len(stops) < len(ss):  # the same trip, so the same departure where its other timetable is some minutes off
                times = defaultdict(list)
                for i, (s, minute) in enumerate(zip(its_stops, its_minutes)):
                    times[s].append((minute, i))
                for j in set(range(len(ss))) - set(stops):
                    dx, dy = self.way(ss, j)
                    for off, i, g in sorted((abs(minute - ms[j]), i, g) for g in around[ss[j]] for minute, i in times.get(g, ())):
                        x, y = self.way(its_stops, i)
                        if off <= DRIFT and dx * x + dy * y > 0:
                            stops[j] = g
                            break
            for j, g in stops.items():
                votes[ss[j]][g] += (left[j] & days).bit_count()
                left[j] &= ~days
        return left

    def country(self):
        """(publishers, stops, trips), with the stops where buses only let people off, unless another stop is beside."""
        used, beside = {s for t in self.trips for s in t[0]}, defaultdict(list)
        for s in used:
            beside[self.square(s)].append(s)
        alone = []
        for s in dict.fromkeys(self.arrivals):
            i, j = self.square(s)
            if s not in used and all(math.hypot(*apart(self.places[s], self.places[g])) > POLE
                                     for a in (i - 1, i, i + 1) for b in (j - 1, j, j + 1) for g in beside.get((a, b), ())):
                alone.append(s)
        numbers = {s: i for i, s in enumerate([*sorted(used), *alone])}
        return self.publishers, [self.stops[s] for s in numbers], [(tuple(numbers[s] for s in t[0]), *t[1:]) for t in self.trips]


# Packing


SHARED = None  # what every cell is cut from, for write_cells()'s processes


def cell_pages(members):
    """A cell's pages: one, or as many as it takes with SLOT bytes each and the days in order."""
    head, publishers, stops, trips, at = SHARED
    pages, first = [], head['first']

    def page(last):
        # A day needs its own service day, the ones whose night runs into it, and the next: clocks can change
        service_days = (1 << last + 2) - (1 << first - NIGHTS)
        return transit_pack.pack(transit_pack.encode(
            head | {'first': first, 'last': last, 'more': int(last < head['last'])}, publishers,
            [stops[s] for s in members], transit_pack.part(members, trips, service_days, at)))
    while members and first <= head['last']:
        last, body = head['last'], page(head['last'])
        if len(body) + 2 > SLOT:
            last, too_many, body = first - 1, last, None
            while too_many - last > 1:
                middle = (last + too_many) // 2
                tried = page(middle)
                if len(tried) + 2 <= SLOT:
                    last, body = middle, tried
                else:
                    too_many = middle
            require(body, 'a cell has no room for one day')
        pages.append((last, body))
        first = last + 1
    return pages


def write_cells(folder, head, country, cells):
    """cells-1.dat: a slot of SLOT bytes for each cell, its page's length in two bytes, the page, and zeros; cells-2.dat
    in the same way with the days that didn't fit there, and so on."""
    global SHARED
    publishers, stops, trips = country
    members = cells.members(((i, (s[3] / transit_pack.SCALE_LAT, s[4] / transit_pack.SCALE_LON)) for i, s in enumerate(stops)), MARGIN)
    SHARED = head, publishers, stops, trips, transit_pack.index(trips)
    with multiprocessing.get_context('fork').Pool(4) as pool:
        pages = pool.map(cell_pages, members, chunksize=8)
    SHARED = None
    for level in range(max(map(len, pages))):
        with open(folder / f'cells-{level + 1}.dat', 'wb') as out:
            for mine in pages:
                body = mine[level][1] if level < len(mine) else b''
                out.write((len(body).to_bytes(2, 'big') + body).ljust(SLOT, b'\0'))
    cut = [mine[0][0] - head['first'] + 1 for mine in pages if len(mine) > 1]
    return {'cells': len(pages), 'slot': SLOT, 'largest_page': max(len(body) for mine in pages for _, body in mine),
            'cells_in_parts': len(cut), 'fewest_days_first': min(cut, default=None), 'parts': max(map(len, pages))}


# A release


def last_release():
    """The live release: its report, and its country page read. None before the first one."""
    url = publish.product_url(publish.public_url(os.environ.get('R2_PUBLIC_URL', '')), FOLDER)
    raw = publish.found(f'{url}/current.json')
    if raw is None:
        return None
    live = json.loads(raw)
    folder = Path(os.environ.get('RUNNER_TEMP', '/tmp')) / 'last-timetables'
    folder.mkdir(parents=True, exist_ok=True)
    for name in ('country.dat', 'report.json'):
        with urllib.request.urlopen(urllib.request.Request(f"{url}/releases/{live['release']}/{name}", headers={'User-Agent': 'Mozilla/5.0'}), timeout=120) as answer:
            (folder / name).write_bytes(answer.read())
        require(publish.digest_file(folder / name) == next(f['sha256'] for f in live['files'] if f['path'] == name), f'The live {name} differs')
    return folder


def opened(folder):
    return {'report': json.loads((folder / 'report.json').read_text()), 'page': transit_pack.decode(zlib.decompress((folder / 'country.dat').read_bytes()))}


def try_read(package, today):
    try:
        return read(package, today), None
    except Exception as error:  # one publisher's broken package never stops the others
        return None, f'{type(error).__name__}: {error}'[:300]


def build(work, last=None, today=None):
    """work/release from the packages in work/packages, fetched if the folder isn't there; last: a release's folder."""
    started, today = time.monotonic(), today or today_in_finland()
    packages, folder = work / 'packages', work / 'release'
    folder.mkdir(parents=True)
    failed = {}
    if not packages.exists():
        packages.mkdir()
        failed = fetch_all(packages)
    before = opened(last) if last else None
    there = [name for name in SOURCES if (packages / f'{name}.zip').exists()]
    failed |= {name: 'no package' for name in SOURCES if name not in there and name not in failed}
    with ProcessPoolExecutor(3, multiprocessing.get_context('fork')) as pool:  # the largest first, beside the small ones
        reading = {name: pool.submit(try_read, packages / f'{name}.zip', today)
                   for name in sorted(there, key=lambda n: -(packages / f'{n}.zip').stat().st_size)}
    joined, publishers = Joined(), []
    for source in SOURCES:
        fresh, error = reading.pop(source).result() if source in reading else (None, failed[source])
        if error:
            failed[source] = error
            print(f'{source} keeps its last timetable: {error}', flush=True)
        parts, entries = settle(source, fresh, before, today)
        joined.add(source, parts)
        publishers += entries
    country = joined.country()
    base = monday(today)
    release = stamp(datetime.now(timezone.utc)).replace('-', '').replace(':', '')
    head = {'base': number(base), 'made': (today - base).days, 'first': (today - base).days,
            'last': max(t[7].bit_length() for t in country[2]) - 1, 'more': 0, 'release': release}
    whole = transit_pack.pack(transit_pack.encode(head, *country))
    (folder / 'country.dat').write_bytes(whole)
    cells = write_cells(folder, head, country, transit_pack.Cells(CUT))
    report = {'release': release, 'day': today.isoformat(), 'stops': len(country[1]), 'stops_with_departures': len({s for t in country[2] for s in t[0]}),
              'trips': len(country[2]), 'departures': sum(len(t[0]) * t[7].bit_count() for t in country[2]), 'country_bytes': len(whole), **cells,
              'order': list(SOURCES), 'sources': {name: dict(counts) for name, counts in joined.report.items()}, 'failed': failed, 'seconds': round(time.monotonic() - started),
              'publishers': publishers}
    (folder / 'report.json').write_text(json.dumps(report, ensure_ascii=False, sort_keys=True))
    print(json.dumps({k: v for k, v in report.items() if k != 'publishers'}, indent=1, ensure_ascii=False), flush=True)
    return report


def make_cut(folder, size, deepest=19):
    """A cut whose cells hold about the same amount, from a built release."""
    head, publishers, stops, trips = opened(folder)['page']
    at, bits = transit_pack.index(trips), []
    square = {i: transit_pack.square(s[3] / transit_pack.SCALE_LAT, s[4] / transit_pack.SCALE_LON) for i, s in enumerate(stops)}

    def cut(z, i, j, around):
        w = 2.0**-z
        here = [s for s in around if i * w - MARGIN * square[s][2] <= square[s][0] < (i + 1) * w + MARGIN * square[s][2]
                and j * w - MARGIN * square[s][2] <= square[s][1] < (j + 1) * w + MARGIN * square[s][2]]
        split = z < deepest and (len(here) > 400 or bool(here) and len(transit_pack.pack(transit_pack.encode(
            head, publishers, [stops[s] for s in here], transit_pack.part(here, trips, at=at)))) > size)
        bits.append('1' if split else '0')
        for n in range(4 if split else 0):
            cut(z + 1, 2 * i + n % 2, 2 * j + n // 2, here)
    cut(0, 0, 0, list(square))
    text = ''.join(bits)
    text += '0' * (-len(text) % 4)
    return f'{int("1" + text, 2):x}'.removeprefix('1')


# The host


def upload(ftp, folder):
    """A checked release into releases/<release>/, each file read back whole, its manifest last. It isn't live yet."""
    report = json.loads((folder / 'report.json').read_text())
    release = report['release']
    require(publish.NAME.fullmatch(release), 'Unsafe release name')
    files = [{'path': f.name, 'bytes': f.stat().st_size, 'sha256': publish.digest_file(f)} for f in sorted(folder.iterdir()) if f.name != 'manifest.json']
    raw = json.dumps({'schema': 1, 'release': release, 'day': report['day'], 'cells': LIVE, 'slot': SLOT, 'files': files}, separators=(',', ':')).encode()
    for entry in files:
        with open(folder / entry['path'], 'rb') as body:
            ftp.storbinary(f"STOR releases/{release}/{entry['path']}", body)
        publish.verify_file(ftp, f"releases/{release}/{entry['path']}", entry)
    publish.replace_pointer(ftp, raw, f'releases/{release}/manifest.json')
    print(f'Uploaded {release}', flush=True)
    return release


def go_live(ftp, release):
    """A release that's on the host, today's or an earlier one, made the live one: its cells copied over the live file,
    then current.json. A cells' page says which release it is of, so the moment between them does no harm."""
    base = f'releases/{release}'
    require(publish.NAME.fullmatch(release), 'Unsafe release name')
    raw = publish.retrieve(ftp, f'{base}/manifest.json')
    manifest = json.loads(raw)
    require(manifest['release'] == release and (manifest['cells'], manifest['slot']) == (LIVE, SLOT), 'Another cut of the cells')
    files = {f['path']: f for f in manifest['files']}
    for name, entry in files.items():
        require(ftp.size(f'{base}/{name}') == entry['bytes'], f'{name} has another size')
    ftp.copy(f'{base}/cells-1.dat', LIVE)
    publish.verify_file(ftp, LIVE, files['cells-1.dat'])
    publish.replace_pointer(ftp, raw)
    url = publish.product_url(publish.public_url(os.environ.get('R2_PUBLIC_URL', '')), FOLDER)
    publish.settle(f'{url}/current.json', raw, publish.SETTLE)
    size = files['cells-1.dat']['bytes']
    for start in (0, size // SLOT // 2 * SLOT, size - SLOT):
        publish.get(f'{url}/{LIVE}', (start, start + SLOT, size))
    print(f'{release} is live', flush=True)


def prune(ftp):
    """Keeps the live release and the KEEP newest whole ones."""
    live = json.loads(publish.retrieve(ftp, 'current.json'))['release'] if 'current.json' in maintenance.children(ftp) else None
    there = {release: maintenance.children(ftp, f'releases/{release}') for release in maintenance.children(ftp, 'releases')}
    keep = {live, *sorted(release for release, names in there.items() if 'manifest.json' in names)[-KEEP:]}
    for release in sorted(there.keys() - keep):
        for name in sorted(there[release], key=lambda name: name != 'manifest.json'):  # (without its manifest first, it can't go live)
            ftp.remove(f'releases/{release}/{name}')
        print('Removed', release, flush=True)


def stale(report):
    """The publishers whose timetable is over three days old."""
    today = number(date.fromisoformat(report['day']))
    return [f"{p['source']}, {p['agency']}: {today - p['day']} days old" for p in report['publishers'] if today - p['day'] > 3]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('last', help="the live release's timetable, for the next build: prints its folder")
    making = commands.add_parser('build', help="work/release from the publishers' packages, which stay in work/packages")
    making.add_argument('work', type=Path)
    making.add_argument('--last', type=Path, help="the live release's folder")
    sending = commands.add_parser('publish', help='upload a checked release and make it live')
    sending.add_argument('release', type=Path)
    back = commands.add_parser('live', help='make a release that is on the host the live one: how to go back')
    back.add_argument('name')
    cutting = commands.add_parser('cut', help='print a cut of the cells, made from a release')
    cutting.add_argument('release', type=Path)
    cutting.add_argument('--size', type=int, default=7_600, help='bytes a cell should hold at most, under SLOT so that it can grow')
    aging = commands.add_parser('stale', help='fail if a publisher has kept its last timetable for over three days')
    aging.add_argument('release', type=Path)
    args = parser.parse_args()
    try:
        if args.command == 'last':
            print(last_release() or '')
        elif args.command == 'build':
            build(args.work, args.last)
        elif args.command == 'cut':
            print(make_cut(args.release, args.size))
        elif args.command == 'stale':
            old = stale(json.loads((args.release / 'report.json').read_text()))
            require(not old, '\n'.join(old))
        else:
            require(os.environ.get('OSM_ALLOW_PUBLISH') == 'true', 'Publication requires approved OSM_ALLOW_PUBLISH=true')
            with publish.connection(publish.settings(to_r2=True)) as ftp:
                ftp.cwd('/' + FOLDER)
                go_live(ftp, args.name if args.command == 'live' else upload(ftp, args.release))
                prune(ftp)
    except Exception as error:
        parser.exit(1, f'{args.command} failed: {error}\n')


if __name__ == '__main__':
    main()
