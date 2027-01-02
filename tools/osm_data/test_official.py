import contextlib
from datetime import date, datetime, timezone
import io
import json
import math
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tools.osm_data import official, official_check, official_pack, publish, r2, test_r2

DAY = date(2027, 1, 2)
GUID = 'EBCD19A9-0000-4000-8000-00000000000{}'


def feature(number, line, **words):
    parts = line if isinstance(line[0][0], list) else [line]
    return {'type': 'Feature', 'properties': {'OBJECTID': number, **words}, 'geometry': {'type': 'MultiLineString', 'coordinates': parts}}


def winding(lon, lat, n=60, step=.0004):
    """A path of n points that turns as paths do."""
    return [[round(lon + step * i, 6), round(lat + step * 2 * math.sin(i / 3) + step * math.sin(i * 1.7), 6)] for i in range(n)]


def walk(n, line, difficulty='Advanced'):
    return feature(n, line, DIFFICULTY=difficulty, EPISERVERGUID=GUID.format(n).replace('EBCD19A9', f'EBCD19{n:02X}'))


def irish(n, line, **words):
    return feature(n, line, **{'Trail_ID': n, 'Trail_Name': f'Trail {n}', 'Trail_Type': 'Walking Trail', 'Grade': 'Easy', 'Format': 'Loop', 'Dogs': 'No', 'Ascent': '120',
                               'URL': f'https://example.com/{n}', 'Short_Description': None, 'Description_of_Route': None} | words)


def named(n, line, name, time, share=1):
    """What the names' layer has for a walk() on this line: its whole length, of which the line is a share."""
    return {'properties': {'name': name, 'completionTime': time, 'walkingAndTrampingWebPage': f'https://www.doc.govt.nz/link/ebcd19{n:02x}00004000800000000000000{n}.aspx',
                           'Shape__Length': official.km([line]) * 1000 / share}}


def northern(n, line, **words):
    return feature(n, line, **{'TrailID': str(n), 'Name': f'Trail {n}', 'Type': 'WALK', 'Category_Name': 'Short Walks (up to 5 miles)', 'TrailCategory': 'Standard',
                               'Difficulty': None, 'Shape_Name': 'Linear', 'DogInformation': ' ', 'Terrain': '-', 'SmartLink': f'trail-{n}', 'NumericDistance': 1, 'County_Name': 'Down'} | words)


def sources():
    """A few routes of each register, among them the kinds of thing that have gone wrong."""
    shared = winding(168.6, -45.0)
    return {
        'nz-walk': [walk(1, shared, 'Moderate'), walk(2, shared[:40] + winding(168.62, -45.1, 30)), walk(3, winding(-176.5, -43.9), ''), walk(4, [winding(175, -39), winding(175.1, -39)], 'Kayaking'),
                    walk(5, winding(168.7, -44.8), 'Easiest'), walk(6, winding(168.7, -44.9))],
        'nz-bike': [walk(1, shared[::-1], 'Easy'), walk(6, winding(168.7, -44.9), 'Easy')],
        'nz-names': [named(1, shared, ' Moke  Lake Track', '2–3 hr'), named(5, winding(168.7, -44.8), 'Short Walk', None, .6), named(6, winding(168.7, -44.9), 'Circuit', '12 hr', .4)],
        'nz-bike-names': [],
        'ie': [irish(7, [winding(-9.9, 52.1), winding(-9.8, 52.2)], Short_Description='The trail is closed\r\nuntil further notice'),
               irish(8, winding(-9.9, 52.1, 20), Grade='Strenuous', Ascent='Minimal', URL='0', Short_Description='A new bridge.', Description_of_Route='**NOTE** Part of the trail is closed until further notice. From the car park'),
               irish(9, winding(-6.2, 53.1), Trail_Type='Greenway', Ascent='0'), irish(10, winding(-6.2, 53.1), Trail_Type='Greenway'), irish(11, winding(-6.3, 53.1), Trail_Type='Snorkelling Trail'),
               irish(12, winding(-6.3, 53.2), Trail_Type='Greenway')],
        'ie-times': [{'properties': {'TrailID': 8, 'TrailActivity': 'Walking', 'TimeToComplete': '1 minute', 'Website': 'https://example.com/eight'}},
                     {'properties': {'TrailID': 9, 'TrailActivity': 'Walking', 'TimeToComplete': '1 hour', 'Website': None}},
                     {'properties': {'TrailID': 10, 'TrailActivity': 'Cycling Off Road', 'TimeToComplete': '1 hour', 'Website': None}}],
        'ni': [northern(519, winding(-6.1, 54.1), Type='CYCLE'), northern(519, winding(-6.0, 54.1), Type='CYCLE'), northern(817, winding(-6.2, 54.2), TrailID='817 ', SmartLink='bog-&-tom’s'),
               northern(817, winding(-8.2, 54.7), County_Name='Donegal'), northern(873, winding(-8.7, 54.6), County_Name='Donegal', SmartLink='-'),
               northern(20, winding(-6.3, 54.2), Type='CYCLE', NumericDistance=300), northern(21, winding(-6.3, 54.3), Category_Name='Long Walks (over 20 miles)'),
               northern(22, winding(-6.3, 54.3), Type='MBIKE', Difficulty='Pump Track'), northern(23, winding(-6.3, 54.3), Type='HRIDING')],
    }


class Case(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.work = Path(folder.name)
        quiet = contextlib.redirect_stdout(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)
        for change in (patch.dict(os.environ, clear=True), patch.object(official.time, 'sleep', lambda seconds: None)):
            change.start()
            self.addCleanup(change.stop)

    def build(self, name, its=None):
        """A release of these sources, in a folder of its own."""
        work = self.work / name
        (work / 'sources').mkdir(parents=True)
        self.write(work, its or sources())
        official.build(work)
        return work

    def write(self, work, its, day=DAY):
        for name, features in its.items():
            path = work / 'sources' / f'{name}.json'
            path.write_text(json.dumps(features))
            os.utime(path, (datetime(day.year, day.month, day.day, 12, tzinfo=timezone.utc).timestamp(),) * 2)


class Reading(Case):
    def service(self, n, **lies):
        def answer(layer, **query):
            if 'returnCountOnly' in query:
                return {'count': lies.get('count', n)}
            start = 0 if lies.get('same') else query['resultOffset']
            return {'features': [{'properties': {'OBJECTID': i}} for i in range(start, min(n, start + query['resultRecordCount']))]}
        return patch.object(official, 'ask', answer)

    def test_a_service_that_isnt_whole_stops_the_build(self):
        with self.service(1500):
            official.fetch('nz-walk', self.work)
        self.assertEqual(len(json.loads((self.work / 'nz-walk.json').read_text())), 1500)
        for service in (self.service(1000), self.service(1500, count=1600), self.service(1500, count=1400), self.service(1500, same=True)):
            with service, self.assertRaises(ValueError):
                official.fetch('nz-walk', self.work)

    def test_an_error_that_comes_as_an_answer_is_asked_again_once(self):
        answers = [b'{"error": {"code": 500}}', b'{"count": 3}', b'{"error": {"code": 500}}', b'<html>']
        with patch.object(official.urllib.request, 'urlopen', lambda *_, **__: io.BytesIO(answers.pop(0))):
            self.assertEqual(official.ask('https://example.com')['count'], 3)
            with self.assertRaises(ValueError):
                official.ask('https://example.com')
        self.assertEqual(answers, [])


class Facts(unittest.TestCase):
    def found(self, region, its=None):
        routes, left = official.routes(region, its or sources(), DAY)
        return {route['id']: (route['type'], *route['facts']) for route in routes}, left

    def test_new_zealands(self):
        found, left = self.found('nz')
        page = 'https://www.doc.govt.nz/link/ebcd19{0:02}00004000800000000000000{0}.aspx'.format
        first = 10_000_000_000 + 0xebcd1901
        self.assertEqual(found, {
            first: (4403, 'Moke Lake Track', 'Moderate', '2–3 hr', None, None, None, None, page(1), None),
            first + 1: (4404, None, 'Advanced', None, None, None, None, None, page(2), None),
            first + 2: (4404, None, None, None, None, None, None, None, page(3), None),
            first + 3: (4451, None, None, None, None, None, None, None, page(4), None),
            first + 4: (4403, 'Short Walk', 'Easy', None, None, None, None, None, page(5), None),  # (DOC's data says "Easiest" where its website says "Easy")
            first + 5_000_000_000: (4412, 'Moke Lake Track', 'Easy', None, None, None, None, None, page(1), None)})
        self.assertEqual(left, {'under half of it drawn': [f'{first + 5} Circuit', f'{first + 5_000_000_005} Circuit']})

    def test_irelands_and_northern_irelands(self):
        found, left = self.found('ie')
        ie, ni = 20_000_000_000, 30_000_000_000
        self.assertEqual(found, {
            ie + 7: (4403, 'Trail 7', 'Easy', None, 'No', 'Loop', 120, None, 'https://example.com/7', 'The trail is closed until further notice'),
            ie + 8: (4404, 'Trail 8', 'Strenuous', None, 'No', 'Loop', None, None, 'https://example.com/eight', 'Part of the trail is closed until further notice.'),
            ie + 9: (4403, 'Trail 9', 'Easy', '1 hour', 'No', 'Loop', None, None, 'https://example.com/9', None),
            ie + 10: (4412, 'Trail 10', 'Easy', '1 hour', 'No', 'Loop', 120, None, 'https://example.com/10', None),
            ni + 519: (4412, 'Trail 519', None, None, None, 'Linear', None, None, 'https://outmoreni.com/trail/trail-519', None),
            ni + 817: (4403, 'Trail 817', None, None, None, 'Linear', None, None, 'https://outmoreni.com/trail/bog-%26-tom%E2%80%99s', None),
            ni + 873: (4403, 'Trail 873', None, None, None, 'Linear', None, None, None, None),
            ni + 21: (4404, 'Trail 21', None, None, None, 'Linear', None, None, 'https://outmoreni.com/trail/trail-21', None)})
        self.assertEqual(left, {
            'Snorkelling Trail': ['11 Trail 11'], 'a greenway, to walk or to cycle unknown': ['12 Trail 12'], 'Northern Ireland: in Donegal': ['817 Trail 817'],
            'Northern Ireland: under half of it drawn': ['20 Trail 20'], 'Northern Ireland: Pump Track': ['22 Trail 22'], 'Northern Ireland: HRIDING': ['23 Trail 23']})
        self.assertEqual([len(route['parts']) for route in official.routes('ie', sources(), DAY)[0] if route['id'] == ni + 519], [2])

    def test_what_isnt_understood_stops_the_build(self):
        for region, name, number, words in (('nz', 'nz-walk', 0, {'DIFFICULTY': 'Hard'}), ('ie', 'ie', 0, {'Trail_Type': 'Running Trail'}), ('ie', 'ni', 0, {'Type': 'RUN'}),
                                            ('ie', 'ie', 0, {'Trail_ID': 8}), ('ie', 'ni', 0, {'TrailID': '817'}), ('nz', 'nz-walk', 1, {'EPISERVERGUID': GUID.format(5).replace('EBCD19A9', 'EBCD1901')})):
            its = sources()
            its[name][number]['properties'] |= words
            with self.subTest(words), self.assertRaises((KeyError, ValueError)):
                self.found(region, its)

    def test_times(self):
        line = (((0, 0), (0, .09)),)  # 10 km
        for raw, kind, shown in (('1 hr 30 min one way', 4403, True), ('1 hr', 4403, False), ('1 hr', 4412, True), ('15 min', 4412, False),
                                 ('1 hour to 2 hours', 4404, True), ('2 days', 4404, True), ('900 m', 4412, False),
                                 ('At your leisure', 4403, False), (None, 4403, False), ('2 hr or 5 hr via Gailbraith\'s Track or 4.5 hr via ', 4404, False)):
            with self.subTest(raw):
                self.assertEqual(official.duration(raw, line, kind), raw if shown else None)

    def test_irelands_notices(self):
        rally = 'Please note that several trails in the Slieve Bloom mountains will be closed to public access on SUNDAY 4th OCTBOBER to facilitate the Laois  Forestry Rally.'
        shown = ['NOTE - CLOSED between Carrick-on-Suir and Piltown until further notice due to a collapsed bridge',
                 'the route will be closed for one day on the third Thursday of December each year', 'the route will be closed for one day on the 28th February each year',
                 'It is expected to be fully reopened the end of January 2027. The trail is temporarily closed.', 'We will provide an update once it has been reopened. It is in poor underfoot condition',
                 'closed to the general public from Thursday August 22nd, 2024 for trail safety works', 'PLEASE NOTE: A diversion is currently in place on the Cavan Way until further notice']
        hidden = ['The trail has fully reopened as of February 2026.', 'PLEASE NOTE: The closed trail has now reopended as of 13th April 2026.', 'Car parking fee of €4', None, ' ',
                  'Dogs off leash here are putting the trail at risk of closure', rally]
        for raw in shown:
            self.assertEqual(official.notice(raw, DAY), raw)
        for raw in hidden:
            self.assertIsNone(official.notice(raw, DAY))
        for raw in ('The bridge at A has reopened. The section between B and C remains closed until further notice.', 'It was closed for repairs. It has reopened.'):
            self.assertEqual(official.notice(raw, DAY), raw)  # (never the closure without what its keeper says after it)
        self.assertEqual(official.notice('\r\nClosed\xa0 today ', DAY), 'Closed today')
        for day, there in ((date(2026, 9, 1), True), (date(2026, 10, 4), True), (date(2026, 10, 5), False), (date(2028, 1, 1), False)):  # 2026-10-04 is a Sunday
            self.assertEqual(bool(official.notice(rally, day)), there, day)
        for raw, last in (('From Monday 11th January the trail will be closed for tree felling until further notice.', None),
                          ('As of Monday 11 January the trail is closed until further notice', None),
                          ('Closed from Monday 11 January until Friday 12 February', date(2027, 2, 12)),
                          ('Closed on Sunday 31st January', date(2027, 1, 31))):
            for day in (date(2027, 1, 9), date(2027, 1, 16), date(2027, 1, 31), date(2027, 2, 1), date(2027, 2, 12), date(2027, 2, 13)):
                self.assertEqual(bool(official.notice(raw, day)), not last or day <= last, (raw, day))


class Packing(Case):
    def test_rounding_is_javascripts(self):
        self.assertEqual([official_pack.rounded(v) for v in (.5, 1.5, 2.5, -.5, -1.5, -2.5)], [1, 2, 3, 0, -1, -2])

    def test_parts(self):
        a, b, c = [1, 1], [2, 2], [3, 3]
        self.assertEqual(official_pack.parts_of([[a, a, b], [c, b], [a, a], [b, a]]), [((1, 1), (2, 2), (3, 3)), ((2, 2), (1, 1))])

    def test_a_release_reads_back_as_the_registers_gave_it(self):
        self.assertEqual(official_check.check(self.build('a')), [])

    def test_pages_hold_neighbours_and_long_routes_alone(self):
        its = sources()
        del its['nz-walk'][3]
        its['nz-walk'] += [walk(n, winding(168 + n % 16 / 10, -45 + n // 16 / 10)) for n in range(5, 200)] + [walk(200 + n, winding(170, -44, 200, .01)) for n in range(2)]
        its['nz-bike'] = [walk(200, winding(170, -44, 200, .01), 'Easy')]
        for i, f in enumerate(its['nz-walk']):
            f['properties']['EPISERVERGUID'] = f'{i:08x}' + '0' * 24
        its['nz-bike'][0]['properties']['EPISERVERGUID'] = f'{9999:08x}' + '0' * 24
        with patch.object(official, 'NAMELESS', 999):
            work = self.build('a', its)
        self.assertEqual(official_check.check(work), [])
        pages = json.loads((work / 'release/manifest.json').read_text())['regions']['nz']['pages']
        self.assertTrue(len(pages) > 3 and all(page[0] <= official_pack.MAX for page in pages), pages)
        self.assertEqual(len([page for page in pages if page[3] - page[1] > 1.9]), 1)  # three routes on one long line, and no other
        self.assertEqual([page[1] < 0 for page in pages].count(True), 1)  # the Chathams
        self.assertEqual(len([page for page in pages if page[1] < 0 < page[3]]), 0)

    def test_each_mistake_is_found(self):
        clean = self.build('a')

        def after(change):  # the registers say something else than when the release was made
            work = self.work / 'b'
            shutil.copytree(clean, work)
            its = sources()
            change(its, work / 'release')
            self.write(work, its)
            wrong = official_check.check(work)
            shutil.rmtree(work)
            return '\n'.join(wrong)

        def words(name, number, **its_words):
            return lambda its, release: its[name][number]['properties'].update(its_words)

        def line(name, number, part, point, degrees):
            def change(its, release):
                at = its[name][number]['geometry']['coordinates'][part]
                at[point] = [at[point][0], at[point][1] + degrees]
            return change

        def page(change):
            def edit(its, release):
                manifest = json.loads((release / 'manifest.json').read_text())
                data = bytearray((release / 'nz.dat').read_bytes())
                data = change(manifest['regions']['nz']['pages'], data) or data
                (release / 'nz.dat').write_bytes(data)
                manifest['files'] = [{'path': 'nz.dat', 'bytes': len(data), 'sha256': official_check.hashlib.sha256(data).hexdigest()}]
                (release / 'manifest.json').write_text(json.dumps(manifest))
            return edit

        def flip(pages, data):
            data[pages[0][0] * 2 // 3] ^= 64

        def cut(pages, data):
            size = pages[0][0]
            pages[0][0] -= 2
            return (size - 6).to_bytes(4, 'big') + data[4:size - 2] + data[size:]

        def twice(pages, data):
            pages.append(pages[0])
            return data + data[:pages[0][0]]

        def added(its, release):
            its['ie'].append(irish(77, winding(-9, 52)))
        cases = {
            "'Trail 7'": words('ie', 0, Trail_Name='Another'), 'instead of 4404': words('ie', 0, Grade='Strenuous'), '20000000077 is missing': added,
            "20000000007 Trail 7: 2 parts, not 1": lambda its, release: its['ie'][0]['geometry']['coordinates'].pop(), "20000000010 isn't the register's": lambda its, release: its['ie'].pop(3),
            "the register's line is": line('ie', 0, 1, 30, .0004), 'the line strays': lambda its, release: its['ie'][0]['geometry']['coordinates'][0].__delitem__(slice(10, 40)),
            'an end of part 1 is 2.2 m': line('ie', 0, 1, 0, .00002), 'an end of part 1 is 3.6 m': line('ie', 0, 1, -1, .00003),
            "isn't inside its page's box": page(lambda pages, data: pages[0].__setitem__(4, -45.5)), 'other types than the manifest': page(lambda pages, data: pages[0].append(4499)),
            'page 0 cannot be read': page(flip), 'no end mark': page(cut), 'is there twice': page(twice),
            'its file': page(lambda pages, data: data + b'x'),
            "ie.dat isn't the file": lambda its, release: (release / 'ie.dat').write_bytes((release / 'ie.dat').read_bytes()[:-1]),
        }
        for wanted, change in cases.items():
            with self.subTest(wanted):
                self.assertIn(wanted, after(change))
        self.write(clean, sources(), date(2027, 1, 3))
        self.assertIn('nz page 0 is of 2027-01-02, not 2027-01-03', official_check.check(clean))


class Hosting(Case):
    def setUp(self):
        super().setUp()
        self.bucket = test_r2.Bucket()
        clock = type('Clock', (), {'sleep': self.bucket.sleep, 'monotonic': lambda: self.bucket.clock})
        for change in (patch.dict(os.environ, test_r2.ENV, clear=True), patch.object(r2, 'connect', self.bucket.open),
                       patch.object(publish.urllib.request, 'urlopen', self.bucket.http), patch.object(publish, 'time', clock)):
            change.start()
            self.addCleanup(change.stop)

    def release(self, day, its=None):
        with patch.object(official, 'stamp', lambda now: f'2027-01-{day:02}T04:00:00Z'):
            return self.build(str(day), its) / 'release'

    def command(self, *words):
        with patch('sys.argv', ['official.py', *map(str, words)]), contextlib.redirect_stderr(io.StringIO()):
            official.main()

    def live(self):
        return json.loads(self.bucket.objects['polku-official-routes/current.json'][0])['release'][6:8]

    def test_a_release_goes_live_an_earlier_one_comes_back_and_old_ones_go(self):
        for day in range(1, 11):
            self.command('publish', self.release(day))
        with self.assertRaises(SystemExit):  # last week's run, started again
            self.command('publish', self.work / '9/release')
        self.assertEqual(self.live(), '10')
        self.command('live', '20270104T040000Z')
        self.assertEqual(self.live(), '04')
        names = [name.split('/') for name in self.bucket.objects if '/releases/' in name]
        self.assertEqual(sorted({name[2][6:8] for name in names}), ['04', '05', '06', '07', '08', '09', '10'])
        self.assertEqual({name[3] for name in names}, {'nz.dat', 'ie.dat', 'report.json', 'manifest.json'})

    def test_the_report_names_the_routes_that_are_gone(self):
        self.command('publish', self.release(1))
        self.bucket.edge.clear()
        its = sources()
        its['ie'].pop(0)
        report = json.loads((self.release(2, its) / 'report.json').read_text())
        self.assertEqual([report['regions'][region]['gone_since_the_last_release'] for region in ('nz', 'ie')], [[], [20_000_000_007]])

    def test_a_file_that_changes_on_its_way_doesnt_go_live(self):
        self.command('publish', self.release(1))
        folder, store = self.release(2), self.bucket.put

        def damaged(key, query, headers, body):
            answer = store(key, query, headers, body)
            if key.endswith('/ie.dat'):
                self.bucket.objects[key] = b'y' + self.bucket.objects[key][0][1:], self.bucket.objects[key][1]
            return answer
        with patch.object(self.bucket, 'put', damaged), self.assertRaises(SystemExit):
            self.command('publish', folder)
        self.assertEqual(self.live(), '01')

    def test_a_file_that_cant_be_read_publicly_doesnt_go_live(self):
        self.command('publish', self.release(1))
        folder, get = self.release(2), publish.get

        def refused(url, *rest, **words):
            publish.require(not url.endswith('/nz.dat'), 'Public response needs wildcard CORS')
            return get(url, *rest, **words)
        with patch.object(publish, 'get', refused), self.assertRaises(SystemExit):
            self.command('publish', folder)
        self.assertEqual(self.live(), '01')

    def test_nothing_is_written_without_the_operators_word(self):
        folder = self.release(1)
        with patch.dict(os.environ, {'OSM_ALLOW_PUBLISH': ''}), self.assertRaises(SystemExit):
            self.command('publish', folder)
        self.assertEqual(self.bucket.objects, {})


if __name__ == '__main__':
    unittest.main()
