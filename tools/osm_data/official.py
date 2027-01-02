#!/usr/bin/env python3
"""The official walking, cycling and paddling routes of New Zealand and of the island of Ireland: each register's service
read whole, its routes put in one shape, and packed (official_pack.py) as a file for each of the two regions, in pages of
one request each. official_check.py compares the result with what the services gave."""

import argparse
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from http.client import HTTPException
import json
import math
import os
from pathlib import Path
import re
import sys
import time
import unicodedata
from urllib.parse import quote, urlencode
import urllib.request

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.osm_data import maintenance, official_pack, publish, transit
from tools.osm_data.publish import require
from tools.osm_data.routing import stamp

FOLDER = 'polku-official-routes'
PAGE, PAUSE, BACK_OFF = 500, 2, 300  # features a request, and seconds between requests and before the one retry
NZ = 'https://services1.arcgis.com/3JjYDyG3oajxU6HO/arcgis/rest/services/'
# {name: (layer, fields, lines or only their facts, fewest features)}: under the fewest, the service isn't whole. Only the
# fields used are asked for, never who made or edited a row. (1,463, 205, 1,349, 198, 1,199, 1,194 and 732 on 2027-01-02)
SOURCES = {
    'nz-walk': (NZ + 'DOC_WebsiteWalkingandTrampingLns_DTO/FeatureServer/0', 'DIFFICULTY,EPISERVERGUID', True, 1300),
    'nz-bike': (NZ + 'DOC_WebsiteMountainBikingLns_DTO/FeatureServer/0', 'DIFFICULTY,EPISERVERGUID', True, 180),
    'nz-names': (NZ + 'DOC_Walking_Experiences/FeatureServer/1', 'name,completionTime,walkingAndTrampingWebPage,Shape__Length', False, 1200),
    'nz-bike-names': (NZ + 'DOC_Mountain_Bike_Tracks/FeatureServer/1', 'name,bikingTime,mountainBikingTrackWebPage,Shape__Length', False, 175),
    'ie': ('https://services-eu1.arcgis.com/z1y55jruXrgzzpdi/arcgis/rest/services/NTR_ITM_AIP_View/FeatureServer/0',
           'Trail_ID,Trail_Name,Trail_Type,Grade,Format,Dogs,Ascent,URL,Short_Description,Description_of_Route', True, 1080),
    'ie-times': ('https://services-eu1.arcgis.com/CltcWyRoZmdwaB7T/arcgis/rest/services/GetIrelandActiveTrailRoutes/FeatureServer/0',
                 'TrailID,TrailActivity,TimeToComplete,Website', False, 1070),
    'ni': ('https://services7.arcgis.com/rVwbcvflURVxkV6s/arcgis/rest/services/Trails_020322_view/FeatureServer/0',
           'TrailID,Name,Type,Category_Name,TrailCategory,Difficulty,Shape_Name,DogInformation,Terrain,SmartLink,NumericDistance,County_Name', True, 650),
}
REGIONS = {'nz': ('nz-walk', 'nz-bike', 'nz-names', 'nz-bike-names'), 'ie': ('ie', 'ie-times', 'ni')}
NAMELESS = 200  # New Zealand's routes without a name (117 on 2027-01-02): the names are in layers DOC no longer keeps up

# LIPAS's numbers for a route's kind, as Polku has them
WALK, HIKE, MTB, BIKE, PADDLE = 4403, 4404, 4411, 4412, 4451
# DOC's own word for a route's difficulty: its kind, and the word its website has for it
DOC_WALK = {'Easiest': (WALK, 'Easy'), 'Easy Access': (WALK, 'Easy Access'), 'Moderate': (WALK, 'Moderate'), 'Intermediate': (HIKE, 'Intermediate'),
            'Advanced': (HIKE, 'Advanced'), 'Expert': (HIKE, 'Expert'), '': (HIKE, None), 'Kayaking': (PADDLE, None)}
DOC_BIKE = {'Easiest': (BIKE, 'Easiest'), 'Easy': (BIKE, 'Easy'), 'Intermediate': (MTB, 'Intermediate'), 'Advanced': (MTB, 'Advanced'),
            'Expert': (MTB, 'Expert'), '': (MTB, None)}
IRISH = {'Walking Trail': WALK, 'Long Distance Waymarked Way': HIKE, 'Pilgrim Path': HIKE, 'Road Cycling Trail': BIKE, 'Off Road Cycling Trail': BIKE,
         'Mountain Biking Trail': MTB, 'Paddling Trail': PADDLE, 'Snorkelling Trail': None, 'Horse Riding Trail': None}
# A greenway is in the register twice, once to walk and once to cycle, and only Get Ireland Active says which is which. It
# lacks the South Kerry one: of the same manager's two others, the one with the manager's number is the one to cycle
GREENWAY = {1943: 'Cycling', 1944: 'Walking'}
NORTHERN = {'WALK': WALK, 'CYCLE': BIKE, 'MBIKE': MTB, 'CANOE': PADDLE, 'HRIDING': None, '': None}
PARKS = {'Pump Track', 'Skills Course', 'Jumps Track'}  # not routes
DONEGAL = {808, 873, 874}  # its trails that the Irish register lacks; no other trail has their numbers

TIME = re.compile(r'(\d+(?:\.\d+)?)\s*\+?\s*h(?:(?:ou)?rs?)?\b(?:\s*(\d+)\b)?|(?<!\d)(\d{1,2})\s*m(?:in\w*)?\b|(\d+(?:\.\d+)?)\+?\s*days?', re.I)
CUT_TIME, CUT_GROUND = 50, 32  # characters the registers cut those texts at, often in the middle of a word
FASTEST = 7  # km/h on foot, 30 otherwise: a time that needs more is a mistake
ACCESS = re.compile(r'\bclosed\b|(?<!risk of )\bclosure|detour|diver(?:sion|ted)|re-?rout|no access|harvesting|storm damage|recent storms|collapse|'
                    r'falling rocks|impassable|being upgraded|poor underfoot|currently open', re.I)
REOPENED = re.compile(r'\b(?:has|have)\s+(?:now\s+|fully\s+)*reop', re.I)
MONTHS = 'jan feb mar apr may jun jul aug sep oct nov dec'.split()
DAYS = 'mon tue wed thu fri sat sun'.split()
ONE_DAY = re.compile(r'(?<!from )(?<!since )\b(mon|tues|wednes|thurs|fri|satur|sun)day,? (\d{1,2})(?:st|nd|rd|th)? ([a-z]{3})[a-z]*\b(?!,? 20\d\d)', re.I)


def ask(layer, **query):
    """One answer of an ArcGIS layer, whose errors come with a 200. One retry, after a long wait."""
    request = urllib.request.Request(f'{layer}/query?{urlencode({"where": "1=1", **query})}', headers={'User-Agent': transit.AGENT})
    for wait in (BACK_OFF, None):
        try:
            with urllib.request.urlopen(request, timeout=120) as answer:
                body = json.load(answer)
            require('error' not in body, f"the service answered {body.get('error')}")
            return body
        except (OSError, HTTPException, ValueError) as error:
            if wait is None:
                raise
            print(f'{layer}: {error}; one retry in {wait} s', flush=True)
            time.sleep(wait)


def fetch(name, folder):
    """A source's features, whole: as many as the service counts, each once."""
    layer, fields, lines, fewest = SOURCES[name]
    count = ask(layer, returnCountOnly='true', f='json')['count']
    require(count >= fewest, f'{name} has {count} features, under {fewest}')
    found = {}
    while len(found) < count:
        time.sleep(PAUSE)
        page = ask(layer, outFields='OBJECTID,' + fields, orderByFields='OBJECTID', resultOffset=len(found), resultRecordCount=PAGE, f='geojson',
                   returnGeometry=str(lines).lower(), outSR=4326, geometryPrecision=6)['features']
        new = {f['properties']['OBJECTID']: f for f in page}
        require(new and len(new) == len(page) and not new.keys() & found.keys(), f'{name}: {len(found)} of {count} features came')
        found |= new
    require(len(found) == count, f'{name}: {len(found)} features, not {count}')
    (folder / f'{name}.json').write_text(json.dumps([*found.values()], ensure_ascii=False))
    print(f'{name}: {count}', flush=True)


# The registers' routes in one shape


def text(v):
    """A register's words, or None where there are none ("-", " ")."""
    v = unicodedata.normalize('NFC', ' '.join(str(v or '').split()))
    return v if any(c.isalnum() for c in v) else None


def parts_of(feature):
    shape = feature['geometry'] or {'type': '', 'coordinates': []}
    return official_pack.parts_of([shape['coordinates']] if shape['type'] == 'LineString' else shape['coordinates'])


def km(parts):
    return sum(math.hypot((a[0] - b[0]) * math.cos(math.radians(a[1])), a[1] - b[1]) for part in parts for a, b in zip(part, part[1:])) * 111.31949


def duration(raw, parts, kind):
    """A time in the register's words, or None: where it says no time, was cut, or can't be walked in."""
    hours = [float(d) * 24 if d else float(m) / 60 if m else float(h) + int(more or 0) / 60 for h, more, m, d in TIME.findall(raw or '')]
    if not hours or len(raw) == CUT_TIME or km(parts) > (FASTEST if kind in (WALK, HIKE) else 30) * max(hours):
        return None
    return text(raw)


def notice(raw, today):
    """The register's text, whole, where more of it is about access than that something has reopened, and it still holds. An event
    on a weekday and a date without a year is of the nearest year where they fit, and its text goes the day after."""
    words = text(raw)
    found = ' '.join(s for s in re.split(r'(?<=[.!?])\s+', words or '') if not REOPENED.search(s))
    if not ACCESS.search(found):
        return None
    for weekday, day, month in () if 'until further notice' in found.lower() else ONE_DAY.findall(found):
        fits = []
        for year in range(today.year - 11, today.year + 12):
            try:
                that = date(year, MONTHS.index(month.lower()) + 1, int(day))
            except ValueError:
                continue
            if that.weekday() == DAYS.index(weekday[:3].lower()):
                fits.append(that)
        if fits and min(fits, key=lambda that: abs(that - today)) < today:
            return None
    return words


def doc(sources, today, left):
    """New Zealand's, by the Department of Conservation. Its lines have only a page's GUID, which the names have too."""
    facts = {}
    for name, page, its_time in (('nz-names', 'walkingAndTrampingWebPage', 'completionTime'), ('nz-bike-names', 'mountainBikingTrackWebPage', 'bikingTime')):
        for row in (f['properties'] for f in sources[name]):
            guid = re.search(r'/link/([0-9a-f]{32})\.aspx', row[page] or '', re.I)
            if guid:
                facts[name, guid[1].lower()] = text(row['name']), row[its_time], row['Shape__Length']
    for source, kinds, names in (('nz-walk', DOC_WALK, ('nz-names', 'nz-bike-names')), ('nz-bike', DOC_BIKE, ('nz-bike-names', 'nz-names'))):
        for feature in sources[source]:
            row, parts = feature['properties'], parts_of(feature)
            guid = row['EPISERVERGUID'].replace('-', '').lower()
            require(re.fullmatch('[0-9a-f]{32}', guid), f'{source}: {guid!r} is no GUID')
            kind, grade = kinds[row['DIFFICULTY'] or '']
            mine, other = (facts.get((name, guid), (None, None, None)) for name in names)
            number, name = 10_000_000_000 + int(guid[:8], 16) + (5_000_000_000 if source == 'nz-bike' else 0), mine[0] or other[0]
            if (mine[2] or other[2] or 0) > 2000 * km(parts):
                left['under half of it drawn'].append(f'{number} {name}')
                continue
            yield {'type': kind, 'id': number, 'parts': parts, 'facts': [
                name, grade, duration(mine[1], parts, kind), None, None, None, None, f'https://www.doc.govt.nz/link/{guid}.aspx', None]}


def sport_ireland(sources, today, left):
    """The National Trails Register's, with the times and the greenways' kinds of Get Ireland Active."""
    more = {int(f['properties']['TrailID']): f['properties'] for f in sources['ie-times']}
    for feature in sources['ie']:
        row, parts = feature['properties'], parts_of(feature)
        number, name, grade = row['Trail_ID'], text(row['Trail_Name']), text(row['Grade'])
        its = more.get(number, {})
        if row['Trail_Type'] == 'Greenway':
            activity = its.get('TrailActivity') or GREENWAY.get(number)
            if not activity:
                left['a greenway, to walk or to cycle unknown'].append(f'{number} {name}')
                continue
            kind = WALK if activity == 'Walking' else BIKE
        else:
            kind = IRISH[row['Trail_Type']]
        if not kind:
            left[row['Trail_Type']].append(f'{number} {name}')
            continue
        if kind == WALK and grade in ('Strenuous', 'Very Difficult'):
            kind = HIKE
        note = re.search(r'\*\*NOTE\*\*([^.]*\.)', row['Description_of_Route'] or '')  # one trail's closure is only there
        said = notice(row['Short_Description'], today) or notice(note and note[1], today)
        page = next((v for v in (row['URL'], its.get('Website')) if v and v.startswith('http')), None)
        if not said and ACCESS.search(row['Short_Description'] or ''):
            left['a notice that no longer holds'].append(f'{number} {name}')
        ascent = text(row['Ascent'])
        yield {'type': kind, 'id': 20_000_000_000 + number, 'parts': parts, 'facts': [
            name, grade, duration(its.get('TimeToComplete'), parts, kind), text(row['Dogs']), text(row['Format']),
            int(ascent) or None if ascent and ascent.isdecimal() else None, None, page, said]}


def northern_ireland(sources, today, left):
    """Outdoor Recreation NI's. Some of its trails are in Donegal, most of them under numbers that others have or in the
    Irish register too: only the three that are neither are taken."""
    trails = defaultdict(list)
    for feature in sources['ni']:
        row = feature['properties']
        number, kind = int(row['TrailID']), NORTHERN[row['Type'] or '']
        elsewhere = row['County_Name'] == 'Donegal' and number not in DONEGAL
        why = 'in Donegal' if elsewhere else row['Type'] or 'no kind' if not kind else row['Difficulty'] if row['Difficulty'] in PARKS else None
        if why:
            left[f'Northern Ireland: {why}'].append(f"{number} {text(row['Name'])}")
        else:
            trails[number].append(feature)
    for number, pieces in trails.items():
        row, parts = pieces[0]['properties'], [part for piece in pieces for part in parts_of(piece)]
        name, kind = text(row['Name']), NORTHERN[row['Type']]
        require(len({(f['properties']['Name'], f['properties']['Type']) for f in pieces}) == 1, f'Northern Ireland has two trails {number}')
        if kind == BIKE and sum(f['properties']['NumericDistance'] or 0 for f in pieces) * 1.609344 > 2 * km(parts):
            left['Northern Ireland: under half of it drawn'].append(f'{number} {name}')
            continue
        if kind == WALK and (row['TrailCategory'] == 'Link Section' or (row['Category_Name'] or '').startswith('Long Walks')):
            kind = HIKE
        ground = row['Terrain'] if len(row['Terrain'] or '') != CUT_GROUND else None
        yield {'type': kind, 'id': 30_000_000_000 + number, 'parts': parts, 'facts': [
            name, text(row['Difficulty']) if kind == MTB else None, None, text(row['DogInformation']), text(row['Shape_Name']), None, text(ground),
            text(row['SmartLink']) and 'https://outmoreni.com/trail/' + quote(row['SmartLink']), None]}


def routes(region, sources, today):
    """A region's routes, [{type, id, facts, parts}] with the facts in the page's order (README.md), and {why: what was left
    out}. `sources` are the services' features by name. A register's word that isn't known here stops the build."""
    left = defaultdict(list)
    found = [route for register in ((doc,) if region == 'nz' else (sport_ireland, northern_ireland)) for route in register(sources, today, left)]
    left['no line'] += [f"{route['id']} {route['facts'][0]}" for route in found if not route['parts']]
    found = [route for route in found if route['parts']]
    twice = [number for number, n in Counter(route['id'] for route in found).items() if n > 1]
    require(not twice, f'{region} has routes with one number: {twice}')
    return found, {why: what for why, what in left.items() if what}


# A release


def read(work, region):
    """A region's sources in work/sources, and the day they were read."""
    files = {name: work / 'sources' / f'{name}.json' for name in REGIONS[region]}
    day = datetime.fromtimestamp(min(path.stat().st_mtime for path in files.values()), timezone.utc).date()
    return {name: json.loads(path.read_text()) for name, path in files.items()}, day


def last_numbers():
    """{region: the live release's routes' numbers}, where there is one."""
    url = publish.product_url(publish.public_url(os.environ['R2_PUBLIC_URL']), FOLDER) if os.environ.get('R2_PUBLIC_URL') else None
    raw = url and publish.found(f'{url}/current.json')
    return json.loads(publish.get(f"{url}/releases/{json.loads(raw)['release']}/report.json"))['numbers'] if raw else {}


def build(work):
    """work/release from the sources in work/sources, fetched if the folder isn't there."""
    started, folder = time.monotonic(), work / 'release'
    folder.mkdir(parents=True)
    if not (work / 'sources').exists():
        (work / 'sources').mkdir()
        for name in SOURCES:
            fetch(name, work / 'sources')
    release, before = stamp(datetime.now(timezone.utc)).replace('-', '').replace(':', ''), last_numbers()
    report, pages = {'release': release, 'regions': {}, 'numbers': {}}, {}
    for region in REGIONS:
        sources, day = read(work, region)
        found, left = routes(region, sources, day)
        nameless = sum(not route['facts'][0] for route in found)
        require(nameless <= NAMELESS, f'{region} has {nameless} routes without a name')
        body, pages[region] = official_pack.pack(found, day.isoformat())
        (folder / f'{region}.dat').write_bytes(body)
        numbers = report['numbers'][region] = sorted(route['id'] for route in found)
        report['regions'][region] = {
            'made': day.isoformat(), 'routes': len(found), 'types': Counter(route['type'] for route in found), 'nameless': nameless,
            'times': sum(bool(route['facts'][2]) for route in found), 'notices': sum(bool(route['facts'][8]) for route in found),
            'pages': len(pages[region]), 'bytes': len(body), 'largest_page': max(p[0] for p in pages[region]), 'left_out': left,
            'gone_since_the_last_release': sorted({*before.get(region, ())} - {*numbers})}
    report['seconds'] = round(time.monotonic() - started)
    (folder / 'report.json').write_text(json.dumps(report, ensure_ascii=False))
    files = [{'path': f.name, 'bytes': f.stat().st_size, 'sha256': publish.digest_file(f)} for f in sorted(folder.iterdir())]
    (folder / 'manifest.json').write_text(json.dumps(
        {'schema': 1, 'release': release, 'regions': {region: {'pages': its} for region, its in pages.items()}, 'files': files}, separators=(',', ':')))
    print(json.dumps({k: v for k, v in report.items() if k != 'numbers'}, indent=1, ensure_ascii=False), flush=True)


# The host


def upload(ftp, folder):
    """A checked release into releases/<release>/, each file read back whole, its manifest last. It isn't live yet."""
    raw = (folder / 'manifest.json').read_bytes()
    manifest = json.loads(raw)
    base = f"releases/{manifest['release']}"
    require(publish.NAME.fullmatch(manifest['release']), 'Unsafe release name')
    for entry in manifest['files']:
        with open(folder / entry['path'], 'rb') as body:
            ftp.storbinary(f"STOR {base}/{entry['path']}", body)
        publish.verify_file(ftp, f"{base}/{entry['path']}", entry)
    publish.replace_pointer(ftp, raw, f'{base}/manifest.json')
    print(f"Uploaded {manifest['release']}", flush=True)
    return manifest['release']


def go_live(ftp, release):
    """A release that's on the host, this week's or an earlier one, made the live one: its manifest becomes current.json."""
    require(publish.NAME.fullmatch(release), 'Unsafe release name')
    raw = publish.retrieve(ftp, f'releases/{release}/manifest.json')
    manifest = json.loads(raw)
    sizes = {entry['path']: entry['bytes'] for entry in manifest['files']}
    for name, size in sizes.items():
        require(ftp.size(f'releases/{release}/{name}') == size, f'{name} has another size')
    url = publish.product_url(publish.public_url(os.environ.get('R2_PUBLIC_URL', '')), FOLDER)
    for region, its in manifest['regions'].items():
        publish.get(f'{url}/releases/{release}/{region}.dat', (0, its['pages'][0][0], sizes[f'{region}.dat']), immutable=True)
    publish.replace_pointer(ftp, raw)
    publish.settle(f'{url}/current.json', raw, publish.SETTLE)
    print(f'{release} is live', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('build', help='work/release from the services, whose answers stay in work/sources').add_argument('work', type=Path)
    commands.add_parser('publish', help='upload a checked release and make it live').add_argument('release', type=Path)
    commands.add_parser('live', help='make a release that is on the host the live one: how to go back').add_argument('name')
    args = parser.parse_args()
    try:
        if args.command == 'build':
            build(args.work)
            return
        require(os.environ.get('OSM_ALLOW_PUBLISH') == 'true', 'Publication requires approved OSM_ALLOW_PUBLISH=true')
        with publish.connection(publish.settings(to_r2=True)) as ftp:
            ftp.cwd('/' + FOLDER)
            if args.command == 'publish' and 'current.json' in maintenance.children(ftp):
                now, new = (json.loads(raw)['release'] for raw in (publish.retrieve(ftp, 'current.json'), (args.release / 'manifest.json').read_bytes()))
                require(now <= new, f'{now} is live, and newer than {new}')  # an old run started again; `live` goes back on purpose
            go_live(ftp, args.name if args.command == 'live' else upload(ftp, args.release))
            transit.prune(ftp)
    except Exception as error:
        parser.exit(1, f'{args.command} failed: {error}\n')


if __name__ == '__main__':
    main()
