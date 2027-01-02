"""The timetables: small packages written here, read, joined, packed and compared by the check that shares no code with
the build; and the check itself, with one mistake at a time put into a release it passed."""

from contextlib import redirect_stdout
from datetime import date, timedelta
import http.client
import io
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch
import zipfile
import zlib

from tools.osm_data import publish, r2, test_r2, transit, transit_check, transit_pack

TODAY = date(2027, 1, 13)  # a Wednesday
LAT, LON = 61.0, 25.0
STOPS = {'A': ('Tori', '1001', '', LAT, LON), 'B': ('Koulu', '1002', '', LAT + .004, LON), 'C': ('Silta', '', '2', LAT + .008, LON),
         'D': ('Ranta', '', '', LAT + .012, LON), 'E': ('Asema', '', '', LAT + .016, LON)}


def package(path, trips, agencies=('Linja Oy',), stops=STOPS, dates=(), extra=None):
    """A GTFS zip. trips: (line, agency's number, days of the week as '1111100', headsign, [(stop, 'H:MM'[, pickup_type])])."""
    files = {'agency.txt': ['agency_id,agency_name', *(f'{i},"{name}"' for i, name in enumerate(agencies))],
             'stops.txt': ['stop_id,stop_name,stop_code,platform_code,stop_lat,stop_lon', *(f'{key},"{n}",{c},{p},{la},{lo}' for key, (n, c, p, la, lo) in stops.items())],
             'routes.txt': ['route_id,agency_id,route_short_name,route_type'], 'trips.txt': ['route_id,service_id,trip_id,trip_headsign'],
             'calendar.txt': ['service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date'],
             'calendar_dates.txt': ['service_id,date,exception_type', *dates],
             'stop_times.txt': ['trip_id,arrival_time,departure_time,stop_id,stop_sequence,pickup_type']}
    for i, (line, agency, week, sign, calls) in enumerate(trips):
        files['routes.txt'].append(f'r{i},{agency},{line},3')
        files['trips.txt'].append(f'r{i},s{i},t{i},"{sign}"')
        files['calendar.txt'].append(f's{i},{",".join(week)},20270101,20270331')
        for q, (stop, at, *pickup) in enumerate(calls):
            files['stop_times.txt'].append(f't{i},{at}:30,{at}:30,{stop},{q * 5},{pickup[0] if pickup else ""}')
    files |= extra or {}
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, 'w') as archive:
        for name, lines in files.items():
            archive.writestr(name, '\n'.join(lines) + '\n')


def run(hour, *stops, step=3):
    return [(s, f'{hour}:{step * i:02}') for i, s in enumerate(stops)]


class Case(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.work = Path(folder.name) / 'today'
        self.sources = patch.object(transit, 'SOURCES', {'Town': 'https://town.example/a.zip', 'Country': 'https://country.example/b.zip'})
        # four cells across the test's stops, and the rest of the world in the others
        # (and a second bus is a large share of so few departures)
        for change in (self.sources, patch.object(transit, 'CUT', self.cut()), patch.object(transit_check, 'TWICE_SHARE', 1)):
            change.start()
            self.addCleanup(change.stop)
        out = redirect_stdout(io.StringIO())
        out.__enter__()
        self.addCleanup(out.__exit__, None, None, None)

    @staticmethod
    def cut(depth=14):
        """Squares cut in four on the way to the test's stops."""
        x, y, _ = transit_pack.square(LAT + .006, LON)

        def bits(z, i, j):
            if z < depth and (int(x * 2**z), int(y * 2**z)) == (i, j):
                return '1' + ''.join(bits(z + 1, 2 * i + n % 2, 2 * j + n // 2) for n in range(4))
            return '0'
        text = bits(0, 0, 0)
        text += '0' * (-len(text) % 4)
        return f'{int("1" + text, 2):x}'[1:]

    def packages(self, town, country=None, work=None, **options):
        folder = (work or self.work) / 'packages'
        package(folder / 'Town.zip', town, **options)
        if country is not None:
            package(folder / 'Country.zip', country)

    def build(self, last=None, today=TODAY, work=None):
        return transit.build(work or self.work, last, today)

    def differences(self, last=None, work=None):
        work = work or self.work
        return transit_check.check(work / 'release', work / 'packages', transit.CUT, last, slot=transit.SLOT)

    def country(self, work=None):
        return transit_pack.decode(zlib.decompress(((work or self.work) / 'release/country.dat').read_bytes()))

    def board(self, stop, day=TODAY, work=None):
        """A stop's departures as a person reads them: [(time, line, headsign)]."""
        head, _, stops, trips = self.country(work)
        bit = transit.number(day) - head['base']
        return sorted({(f'{ms[j] // 60}:{ms[j] % 60:02}', line, hs[j]) for ss, _, hs, line, _, _, ms, days in trips
                       for j, s in enumerate(ss) if stops[s][0] == stop and days >> bit & 1})


class Building(Case):
    def test_a_stops_departures(self):
        self.packages([('5', 0, '1111100', 'Ranta', run(7, 'A', 'B', 'C', 'D')), ('5', 0, '0000011', 'Ranta', run(9, 'A', 'B', 'C', 'D'))],
                      [('', 0, '1111111', '', run(12, 'C', 'D', 'E'))])
        report = self.build()
        self.assertEqual(self.board('Koulu'), [('7:03', '5', 'Ranta')])
        self.assertEqual(self.board('Koulu', date(2027, 1, 16)), [('9:03', '5', 'Ranta')])
        self.assertEqual(self.board('Silta'), [('12:00', '', 'Asema'), ('7:06', '5', 'Ranta')])  # (no headsign: where it ends)
        self.assertEqual(self.board('Asema'), [])  # a trip's last stop has no departure
        self.assertEqual((report['stops'], report['stops_with_departures']), (5, 4))
        self.assertEqual(self.differences(), [])

    def test_an_operator_that_starts_after_the_counted_days_is_there(self):
        self.packages([('5', 0, '1111100', 'Ranta', run(7, 'A', 'B', 'C')), ('9', 1, '0000000', 'Ranta', run(8, 'A', 'B', 'C'))], [],
                      agencies=('Linja Oy', 'Kesälinja Oy'), dates=['s1,20270601,1'])
        self.build()
        self.assertEqual(self.board('Tori', date(2027, 6, 1)), [('8:00', '9', 'Ranta')])
        self.assertEqual(self.differences(), [])

    def test_days_added_and_taken_away(self):
        self.packages([('5', 0, '1111100', 'Ranta', run(7, 'A', 'B', 'C'))], [], dates=['s0,20270113,2', 's0,20270117,1'])
        self.build()
        self.assertEqual(self.board('Tori'), [])
        self.assertEqual(self.board('Tori', date(2027, 1, 17)), [('7:00', '5', 'Ranta')])
        self.assertEqual(self.differences(), [])

    def test_the_night_before_is_there(self):
        self.packages([('N', 0, '0100000', 'Ranta', [('A', '23:50'), ('B', '24:10'), ('C', '25:00')])], [])
        self.build()  # on Wednesday, Tuesday's night bus still runs
        self.assertEqual(self.board('Koulu', date(2027, 1, 12)), [('24:10', 'N', 'Ranta')])
        self.assertEqual(self.differences(), [])

    def test_only_letting_off_isnt_a_departure_and_on_request_is_kept(self):
        self.packages([('5', 0, '1111111', 'Ranta', [('A', '7:00', 0), ('B', '7:05', 1), ('C', '7:10', 2), ('D', '7:15', 0)])], [])
        self.build()
        _, _, stops, trips = self.country()
        self.assertEqual(self.board('Koulu'), [])
        self.assertIn('Koulu', [s[0] for s in stops])  # the buses do stop there
        self.assertEqual({p for t in trips for p in t[1]}, {0, 2})
        self.assertEqual(self.differences(), [])

    def test_flixbus_is_left_out(self):
        self.packages([('5', 0, '1111111', 'Ranta', run(7, 'A', 'B', 'C')), ('1', 1, '1111111', 'Oulu', run(8, 'A', 'B', 'C'))], [], agencies=('Linja Oy', 'FlixBus Finland Oy'))
        self.build()
        self.assertEqual(self.board('Tori'), [('7:00', '5', 'Ranta')])
        self.assertEqual(self.differences(), [])

    def test_a_stop_without_a_place_is_passed_over(self):
        self.packages([('5', 0, '1111111', '', run(h, 'A', 'B', 'C', 'D')) for h in range(6, 8)], [], stops=STOPS | {'B': ('Koulu', '', '', '', ''), 'D': ('Ranta', '', '', '', '')})
        with patch.object(transit, 'PLACELESS', 0.5):
            self.build()
        self.assertEqual(self.board('Silta'), [('6:06', '5', 'Ranta'), ('7:06', '5', 'Ranta')])  # (still not the trip's last)
        self.assertEqual(self.board('Koulu'), [])
        self.assertEqual(self.differences(), [])

    def test_a_page_reads_back_as_it_was(self):
        head = {'base': 20_000, 'made': 3, 'first': 3, 'last': 400, 'more': 0, 'release': '20270113T000000Z'}
        publishers = [('Town', 'Linja Oy', 20_003), ('Country', 'Ä & "Ö"', -1)]
        stops = [('Tori', 'E1', '2', 3_050_000, 625_000), ('Ranta', '', '', 2_990_000, 480_000), ('Tori', '', '', 3_500_000, 760_000)]
        trips = [((0, 1, 0), (0, 2, 0), ('X', 'X', 'Y'), '5K', 3, 0, (1439, 1440, 2900), 1 << 400 | 5), ((2,), (3,), ('',), '', 0, 1, (0,), 8)]
        got_head, got_publishers, got_stops, got_trips = transit_pack.decode(transit_pack.encode(head, publishers, stops, trips))
        self.assertEqual(got_head, head)
        named = lambda pubs, places, them: {(tuple(places[s] for s in t[0]), *t[1:5], pubs[t[5]], *t[6:]) for t in them}
        self.assertEqual(named(got_publishers, got_stops, got_trips), named(publishers, stops, trips))
        self.assertEqual(sorted(got_stops), sorted(stops))


class Joining(Case):
    TOWN = [('5', 0, '1111111', 'Ranta', run(7, 'A', 'B', 'C', 'D'))]

    def test_the_same_trip_from_two_publishers_shows_once(self):
        moved = {k: (*v[:3], v[3] + .0002, v[4] + .0004) for k, v in STOPS.items()}  # 30 m away, another package's place
        self.packages(self.TOWN, [])
        package(self.work / 'packages/Country.zip', [('5', 0, '1111111', 'Ranta', [('A', '7:01'), ('B', '7:03'), ('C', '7:06'), ('D', '7:09'), ('E', '7:20')])], stops=moved)
        self.build()
        self.assertEqual(self.board('Tori'), [('7:00', '5', 'Ranta')])
        self.assertEqual(self.board('Ranta'), [('7:09', '5', 'Ranta')])  # where only the second goes on
        self.assertEqual(sorted(s[0] for s in self.country()[2]), ['Asema', 'Koulu', 'Ranta', 'Silta', 'Tori'])  # each stop once
        self.assertEqual(self.differences(), [])

    def test_a_coach_with_a_town_lines_number_isnt_that_line(self):
        far = STOPS | {'K': ('Kuusamo', '', '', LAT + .3, LON)}
        self.packages(self.TOWN, [])
        package(self.work / 'packages/Country.zip', [('5', 0, '1111111', 'Kuusamo', [('A', '7:01'), ('K', '9:00'), ('E', '11:00'), ('B', '12:00')])], stops=far)
        self.build()
        self.assertEqual(self.board('Tori'), [('7:00', '5', 'Ranta'), ('7:01', '5', 'Kuusamo')])
        self.assertEqual(self.differences(), [])

    def test_the_other_way_at_the_same_time_isnt_the_same_trip(self):
        self.packages(self.TOWN, [('5', 0, '1111111', 'Tori', [('D', '6:59'), ('C', '7:02'), ('B', '7:05'), ('A', '7:08')])])
        self.build()
        self.assertEqual(self.board('Silta'), [('7:02', '5', 'Tori'), ('7:06', '5', 'Ranta')])
        self.assertEqual(self.differences(), [])

    def test_only_on_the_days_both_have_it(self):
        self.packages([('5', 0, '1111100', 'Ranta', run(7, 'A', 'B', 'C', 'D'))], self.TOWN)
        self.build()
        self.assertEqual(self.board('Tori'), [('7:00', '5', 'Ranta')])
        self.assertEqual(self.board('Tori', date(2027, 1, 16)), [('7:00', '5', 'Ranta')])
        _, publishers, _, trips = self.country()
        self.assertEqual({(publishers[t[5]][0], (t[7] >> 14 & 127)) for t in trips}, {('Town', 31), ('Country', 96)})
        self.assertEqual(self.differences(), [])

    def test_without_a_lines_name_the_operator_tells(self):
        self.packages(self.TOWN, [('', 0, '1111111', 'Ranta', run(7, 'A', 'B', 'C', 'D')), ('', 0, '1111111', 'Ranta', run(8, 'A', 'B', 'C', 'D'))])
        self.build()
        self.assertEqual(self.board('Tori'), [('7:00', '5', 'Ranta'), ('8:00', '', 'Ranta')])
        self.assertEqual(self.differences(), [])


    def test_a_second_bus_right_after_the_first_stays(self):
        self.packages(self.TOWN, [('5', 0, '1111111', 'Ranta', [(s, f'7:{3 * i + late:02}') for i, s in enumerate('ABCD')]) for late in (1, 0)])
        self.build()
        self.assertEqual(self.board('Tori'), [('7:00', '5', 'Ranta'), ('7:01', '5', 'Ranta')])
        self.assertEqual(self.differences(), [])
        with patch.object(transit_check, 'TWICE_SHARE', .005):  # many of them, and it's the joining that went wrong
            self.assertRegex(self.differences()[0], 'from two packages')

    def test_the_check_finds_a_second_bus_that_was_joined_away(self):
        self.packages(self.TOWN, [('5', 0, '1111111', 'Ranta', [(s, f'7:{3 * i + late:02}') for i, s in enumerate('ABCD')]) for late in (0, 1)])
        self.build()
        head, publishers, stops, trips = self.country()
        trips = [t for t in trips if t[6][0] != 421]
        folder = self.work / 'release'
        (folder / 'country.dat').write_bytes(transit_pack.pack(transit_pack.encode(head, publishers, stops, trips)))
        transit.write_cells(folder, head, (publishers, stops, trips), transit_pack.Cells(transit.CUT))
        self.assertRegex(self.differences()[0], 'fewer')

    def test_a_coach_that_meets_a_local_bus_for_three_stops_isnt_it(self):
        far = {f'S{n}': (f'Pysäkki {n}', '', '', LAT + .004 * n, LON) for n in range(12)}
        slow = ('22', 3, '1111111', 'Sairaala', [(f'S{n}', f'7:{20 + n + 2 * max(0, n - 2)}') for n in range(12)])
        first = ('', 0, '1111111', 'Asema', [(f'S{n}', f'7:{19 + n}') for n in range(12)])
        second = ('', 0, '1111111', 'Keskusta', [(f'S{n}', f'7:{20 + n}') for n in range(12)])
        self.packages([slow, first], stops=STOPS | far)
        package(self.work / 'packages/Country.zip', [first, second], stops=STOPS | far)
        self.build()
        self.assertEqual([at for at, *_ in self.board('Pysäkki 5')], ['7:24', '7:25', '7:31'])
        self.assertEqual(self.differences(), [])

    def test_stops_close_together_a_minute_apart_are_there_once(self):
        close = {f'C{n}': (f'Katu {n}', '', '', LAT + .001 * n, LON) for n in range(8)}
        trip = ('5', 3, '1111111', 'Tori', [(f'C{n}', f'7:{20 + n}') for n in range(8)])
        self.packages([trip], stops=STOPS | close)
        package(self.work / 'packages/Country.zip', [trip], stops=STOPS | close)
        self.assertEqual(self.build()['sources']['Country']['kept'], 0)
        self.assertEqual(self.differences(), [])

    def test_a_coach_that_runs_beside_a_local_bus_isnt_it(self):
        # the same operator's, without a line's name: at the same minute at three stops, and a minute or more apart at the others
        far = {'Z': ('Kaukana', '', '', LAT - .3, LON)}
        for n in range(8):
            far[f'S{n}'] = (f'Pysäkki {n}', '', '', LAT + .004 * n, LON)
        local = [(f'S{n}', f'7:{20 + 2 * n}') for n in range(8)]
        coach = [('Z', '6:50'), *((f'S{n}', f'7:{20 + 2 * n + max(0, 4 - n)}') for n in range(8))]
        self.packages([('', 0, '1111111', 'Asema', local)], stops=STOPS | far)
        package(self.work / 'packages/Country.zip', [('', 0, '1111111', 'Keskusta', coach), ('', 0, '1111111', 'Asema', local)], stops=STOPS | far)
        self.build()
        for n in range(4):
            self.assertEqual([at for at, *_ in self.board(f'Pysäkki {n}')], [f'7:{20 + 2 * n}', f'7:{24 + n}'])
        self.assertEqual(self.differences(), [])

    def test_a_coach_with_one_departure_here_and_a_town_lines_number(self):
        self.packages(self.TOWN)
        package(self.work / 'packages/Country.zip', [('5', 0, '1111111', 'Kaukana', [('A', '7:02'), ('K', '7:30')])], agencies=('Kaukoliikenne Oy',), stops=STOPS | {'K': ('Kaukana', '', '', LAT + .5, LON)})
        self.build()
        self.assertEqual(self.board('Tori'), [('7:00', '5', 'Ranta'), ('7:02', '5', 'Kaukana')])
        self.assertEqual(self.differences(), [])


class Failing(Case):
    """A publisher whose package doesn't come, is broken or shrinks: the others go on, and its last timetable stays."""
    TOWN = [('5', 0, '1111111', 'Ranta', run(h, 'A', 'B', 'C')) for h in range(6, 20)]
    COUNTRY = [('90', 0, '1111111', 'Asema', run(h, 'C', 'D', 'E')) for h in range(6, 20)]

    def setUp(self):
        super().setUp()
        self.packages(self.TOWN, self.COUNTRY)
        self.build()
        self.next = self.work.with_name('next')
        self.last = self.work / 'release'

    def tomorrow(self, days=1):
        self.build(self.last, TODAY + timedelta(days), self.next)
        return {(source, agency): day - transit.number(TODAY) for source, agency, day in self.country(self.next)[1]}

    def test_no_package(self):
        self.packages(self.TOWN, work=self.next)
        self.assertEqual(self.tomorrow(), {('Town', 'Linja Oy'): 1, ('Country', 'Linja Oy'): 0})
        self.assertEqual(len(self.board('Ranta', TODAY + timedelta(1), self.next)), 14)
        self.assertEqual(self.differences(self.last, self.next), [])

    def test_a_broken_package(self):
        for body in (b'<html>', (self.work / 'packages/Country.zip').read_bytes()[:900]):
            with self.subTest(body[:5]):
                shutil.rmtree(self.next, ignore_errors=True)
                self.packages(self.TOWN, work=self.next)
                (self.next / 'packages/Country.zip').write_bytes(body)
                self.assertEqual(self.tomorrow()['Country', 'Linja Oy'], 0)
                self.assertEqual(self.differences(self.last, self.next), [])

    def test_a_package_with_no_timetable_in_it(self):
        self.packages(self.TOWN, self.COUNTRY[:2], work=self.next)
        self.assertEqual(self.tomorrow()['Country', 'Linja Oy'], 0)
        self.assertEqual(len(self.board('Ranta', TODAY + timedelta(1), self.next)), 14)
        self.assertEqual(self.differences(self.last, self.next), [])

    def test_a_smaller_timetable_is_believed_after_a_week(self):
        self.packages(self.TOWN, self.COUNTRY[:2], work=self.next)
        self.assertEqual(self.tomorrow(7)['Country', 'Linja Oy'], 7)
        self.assertEqual(len(self.board('Ranta', TODAY + timedelta(7), self.next)), 2)
        self.assertEqual(self.differences(self.last, self.next), [])

    def test_kept_from_a_release_that_kept_it_too(self):
        self.packages(self.TOWN, work=self.next)
        self.tomorrow()
        third = self.work.with_name('third')
        self.packages(self.TOWN, work=third)
        self.build(self.next / 'release', TODAY + timedelta(9), third)
        self.assertEqual(self.board('Ranta', TODAY + timedelta(9), third), self.board('Ranta', TODAY))
        self.assertEqual([day - transit.number(TODAY) for source, _, day in self.country(third)[1] if source == 'Country'], [0])
        self.assertEqual(self.differences(self.next / 'release', third), [])

    def test_an_empty_package_isnt_believed(self):
        last = self.last
        for days in (1, 8, 15):
            work = self.work.with_name(f'day{days}')
            self.packages(self.TOWN, [], work=work)
            report = self.build(last, TODAY + timedelta(days), work)
            self.assertEqual(len(self.board('Ranta', TODAY + timedelta(days), work)), 14)
            self.assertEqual(self.differences(last, work), [])
            last = work / 'release'
        self.assertEqual(transit.stale(report), ['Country, Linja Oy: 15 days old'])

    def test_a_timetable_that_ran_out_is_told_and_stops_nobody(self):
        last, ends = self.last, (date(2027, 3, 31) - TODAY).days
        for days in (ends, ends + 3, ends + 4):
            work = self.work.with_name(f'day{days}')
            package(work / 'packages/Town.zip', self.TOWN, extra={'calendar.txt': [
                'service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date', *(f's{i},1,1,1,1,1,1,1,20270101,20270930' for i in range(14))]})
            if days < ends + 4:
                package(work / 'packages/Country.zip', self.COUNTRY)
            report = self.build(last, TODAY + timedelta(days), work)
            self.assertEqual(self.differences(last, work), [])
            last = work / 'release'
        self.assertIn('Country', '\n'.join(transit.stale(report)))
        self.assertEqual(len(self.board('Tori', TODAY + timedelta(days), work)), 14)

    def test_an_operator_with_a_new_name_shows_once(self):
        self.packages(self.TOWN, work=self.next)
        package(self.next / 'packages/Country.zip', self.COUNTRY, agencies=('Linja Ab',))
        self.assertNotIn(('Country', 'Linja Oy'), self.tomorrow())
        _, _, stops, trips = self.country(self.next)
        self.assertEqual(sum(stops[s][0] == 'Ranta' for t in trips for s in t[0]), 14)
        self.assertEqual(self.differences(self.last, self.next), [])

    def test_a_line_that_another_operator_takes_over_isnt_kept_beside_it(self):
        self.packages(self.TOWN, work=self.next)
        later = [('90', 0, '1111111', 'Asema', [(s, f'{h}:{20 + 3 * i}') for i, s in enumerate('CDE')]) for h in range(6, 20)]
        package(self.next / 'packages/Country.zip', later, agencies=('Uusi Oy',))
        self.tomorrow()
        self.assertEqual({at.split(':')[1] for at, *_ in self.board('Ranta', TODAY + timedelta(1), self.next)}, {'23'})
        self.assertEqual(self.differences(self.last, self.next), [])

    def test_a_kept_timetable_that_an_earlier_package_has_again(self):
        whole = [('5', 0, '1111111', 'Ranta', run(h, 'A', 'B', 'C', 'D')) for h in range(6, 20)]
        first = self.work.with_name('first')
        self.packages(whole[:10], whole + self.COUNTRY[:2], work=first)
        self.build(None, TODAY, first)
        self.packages(whole, work=self.next)
        self.build(first / 'release', TODAY + timedelta(1), self.next)
        self.assertEqual(self.differences(first / 'release', self.next), [])

    def test_a_kept_timetable_stays_at_its_stops(self):
        # an earlier package has the line on weekdays now, and its own place for a stop: the weekends' kept trips don't move there
        stops = STOPS | {'D': ('Ranta', '9', '', LAT + .0121, LON)}
        package(self.next / 'packages/Town.zip', self.TOWN + [('90', 0, '1111100', 'Asema', calls) for *_, calls in self.COUNTRY], stops=stops)
        self.tomorrow()
        self.assertEqual(self.differences(self.last, self.next), [])

    def test_a_package_that_takes_its_process_down(self):
        self.packages(self.TOWN, self.COUNTRY, work=self.next)
        real = transit.read

        def read(package, today):
            return os._exit(137) if 'Country' in str(package) else real(package, today)
        with patch.object(transit, 'read', read):
            self.assertEqual(self.tomorrow(), {('Town', 'Linja Oy'): 1, ('Country', 'Linja Oy'): 0})
        self.assertEqual(self.differences(self.last, self.next), [])

    def test_a_host_that_is_down_takes_minutes_and_not_hours(self):
        slept, many = [], {f'P{n}': f'https://one.example/{n}.zip' for n in range(16)}
        with patch.object(transit, 'SOURCES', many), patch.object(transit.time, 'sleep', slept.append), \
                patch.object(transit.urllib.request, 'urlopen', side_effect=http.client.IncompleteRead(b'')):
            self.assertEqual(set(transit.fetch_all(self.work)), set(many))
        self.assertLessEqual(sum(slept), 360)

    def test_what_the_check_doubts_keeps_its_last_timetable(self):
        self.packages(self.TOWN, self.COUNTRY, work=self.next)
        self.tomorrow()
        doubts = self.next / 'doubts.json'
        (self.next / 'cut.txt').write_text(transit.CUT)
        real = transit_check.package_trips
        with patch.object(transit_check, 'package_trips', lambda path, *rest: 1 / 0 if 'Country' in str(path) else real(path, *rest)), \
                patch('pathlib.Path.with_name', lambda path, name: self.next / 'cut.txt' if name == 'transit_cells.txt' else Path(path.parent, name)), \
                patch('sys.argv', ['', str(self.next), '--last', str(self.last), '--doubts', str(doubts)]), self.assertRaises(SystemExit):
            transit_check.main()
        self.assertEqual(json.loads(doubts.read_text()), ['Country'])
        shutil.rmtree(self.next / 'release')
        transit.build(self.next, self.last, TODAY + timedelta(1), json.loads(doubts.read_text()))
        self.assertEqual({(source, day - transit.number(TODAY)) for source, _, day in self.country(self.next)[1]}, {('Town', 1), ('Country', 0)})
        self.assertEqual(self.differences(self.last, self.next), [])

    def test_the_first_build_needs_every_package(self):
        self.packages(self.TOWN, work=self.next)
        with self.assertRaisesRegex(ValueError, 'Country: no timetable'):
            self.build(None, TODAY, self.next)

    def test_trips_at_intervals_are_refused(self):
        self.packages(self.TOWN, work=self.next)
        package(self.next / 'packages/Country.zip', self.COUNTRY, extra={'frequencies.txt': ['trip_id,start_time,end_time,headway_secs', 't0,6:00:00,9:00:00,600']})
        self.assertEqual(self.tomorrow()['Country', 'Linja Oy'], 0)


class Cells(Case):
    def test_a_full_cell_goes_on_in_the_next_file(self):
        signs = [f'{n * 7919 % 100_003:05}' for n in range(400)]
        trips = [('5', 0, ''.join('01'[n >> i & 1] for i in range(7)), signs[n], run(6 + n % 14, 'A', 'B', 'C', step=1 + n % 17)) for n in range(1, 120)]
        dates = [f's{n},202702{(n * 5 + d) % 28 + 1:02},{1 + d % 2}' for n in range(119) for d in range(6)]
        self.packages(trips, [], dates=dates)
        size = self.build()['largest_page']
        shutil.rmtree(self.work / 'release')
        with patch.object(transit, 'SLOT', size * 2 // 3):
            report = self.build()
            self.assertGreater(report['cells_in_parts'], 0)
            self.assertGreater(report['fewest_days_first'], 1)
            self.assertEqual(self.differences(), [])

    def test_a_places_cell_has_the_stops_round_it(self):
        cells = transit_pack.Cells(self.cut())
        lat, lon = STOPS['B'][3:]
        members = cells.members([('B', (lat, lon))], transit.MARGIN)
        for east, north in ((0, 0), (50, 0), (-50, 0), (0, 50), (0, -50)):
            self.assertIn('B', members[cells.of(lat + north / 111_320, lon + east / 54_000)])
        self.assertLess(sum(map(len, members)), 5)


class TheCheck(Case):
    """The check finds each mistake on its own: a release it passed, with one thing changed."""

    def setUp(self):
        super().setUp()
        self.packages([('5', 0, '1111100', 'Ranta', run(h, 'A', 'B', 'C', 'D')) for h in range(6, 12)], [('90', 0, '1111111', 'Asema', run(14, 'C', 'D', 'E'))])
        self.build()
        self.page = self.country()

    def planted(self, change=lambda head, publishers, stops, trips: None, cells=True):
        head, publishers, stops, trips = self.page
        head, publishers, stops, trips = dict(head), list(publishers), list(stops), [list(t) for t in trips]
        change(head, publishers, stops, trips)
        folder, trips = self.work / 'release', [tuple(t) for t in trips]
        (folder / 'country.dat').write_bytes(transit_pack.pack(transit_pack.encode(head, publishers, stops, trips)))
        if cells:
            transit.write_cells(folder, head, (publishers, stops, trips), transit_pack.Cells(transit.CUT))
        return self.differences()

    def test_nothing_planted(self):
        self.assertEqual(self.planted(), [])

    def test_a_large_package_in_shares(self):
        def change(head, publishers, stops, trips):
            trips[0][7] &= ~(1 << 30)
        with patch.object(transit_check, 'SHARE', 300):
            self.assertEqual(self.planted(), [])
            self.assertEqual(len(self.planted(change)), 3)  # each stop's departure, once

    def test_one_departure_missing(self):
        def change(head, publishers, stops, trips):
            t = trips[0]
            for i in (0, 1, 2, 6):
                t[i] = t[i][:-1]
        self.assertIn('missing', self.planted(change)[0])

    def test_a_trip_two_minutes_after_the_same_lines(self):
        shutil.rmtree(self.work / 'release')
        self.packages([('5', 0, '1111100', 'Ranta', [(s, f'7:{3 * i + late:02}') for i, s in enumerate('ABCD')]) for late in (0, 2)], [])
        self.build()
        self.page = self.country()
        self.assertEqual(self.planted(), [])
        self.assertIn('missing', self.planted(lambda head, publishers, stops, trips: trips.remove(next(t for t in trips if t[6][0] == 422)))[0])

    def test_one_day_missing(self):
        def change(head, publishers, stops, trips):
            trips[0][7] &= ~(1 << 30)
        self.assertRegex(self.planted(change)[0], 'missing.*day 30')

    def test_one_day_more(self):
        def change(head, publishers, stops, trips):
            trips[0][7] |= 1 << 5 | 1 << 12
        self.assertIn('extra', self.planted(change)[0])

    def test_one_trip_more(self):
        self.assertIn('extra', self.planted(lambda head, publishers, stops, trips: trips.append([*trips[0][:6], tuple(m + 200 for m in trips[0][6]), trips[0][7]]))[0])

    def test_one_minute_off(self):
        def change(head, publishers, stops, trips):
            ms = trips[0][6]
            trips[0][6] = (ms[0], ms[1] + 1, *ms[2:])
        found = self.planted(change)
        self.assertTrue(any('extra' in line for line in found), found)

    def test_another_headsign(self):
        def change(head, publishers, stops, trips):
            trips[0][2] = ('Tori',) * len(trips[0][2])
        self.assertTrue(self.planted(change))

    def test_another_stops_departures(self):
        def change(head, publishers, stops, trips):
            stops[0], stops[1] = stops[1], stops[0]
        self.assertTrue(self.planted(change))

    def test_another_day_of_the_data(self):
        def change(head, publishers, stops, trips):
            publishers[0] = (*publishers[0][:2], publishers[0][2] - 1)
        self.assertIn('another day', self.planted(change)[0])

    def test_a_cell_that_differs_from_the_country(self):
        def change(head, publishers, stops, trips):
            trips.pop(0)
        self.planted(change)
        head, publishers, stops, trips = self.page
        (self.work / 'release/country.dat').write_bytes(transit_pack.pack(transit_pack.encode(head, publishers, stops, trips)))
        found = self.differences()
        self.assertTrue(found and all(line.startswith('cell') for line in found), found)

    def test_a_damaged_cell(self):
        path = self.work / 'release/cells-1.dat'
        body = bytearray(path.read_bytes())
        body[next(i for i, b in enumerate(body) if b) + 40] ^= 1
        path.write_bytes(body)
        with self.assertRaises(zlib.error):
            self.differences()


class Hosting(Case):
    def setUp(self):
        super().setUp()
        self.bucket = test_r2.Bucket()
        clock = type('Clock', (), {'sleep': self.bucket.sleep, 'monotonic': lambda: self.bucket.clock})
        for change in (patch.dict('os.environ', test_r2.ENV | {'RUNNER_TEMP': str(self.work.parent)}, clear=True), patch.object(r2, 'connect', self.bucket.open),
                       patch.object(publish.urllib.request, 'urlopen', self.bucket.http), patch.object(publish, 'time', clock)):
            change.start()
            self.addCleanup(change.stop)
        self.packages([('5', 0, '1111111', 'Ranta', run(7, 'A', 'B', 'C'))], [])
        self.report = self.build()

    def release(self, day):
        """The same release under another day's name."""
        folder = self.work.parent / f'r{day}'
        shutil.copytree(self.work / 'release', folder)
        (folder / 'report.json').write_text(json.dumps(self.report | {'release': f'202701{day:02}T040000Z'}))
        (folder / 'cells-1.dat').write_bytes((folder / 'cells-1.dat').read_bytes()[:-1] + bytes([day]))
        return folder

    def command(self, *words):
        with patch('sys.argv', ['transit.py', *map(str, words)]):
            transit.main()

    def live(self):
        return json.loads(self.bucket.objects['polku-transit/current.json'][0])['release'][6:8], self.bucket.objects['polku-transit/live-1.dat'][0][-1]

    def test_a_release_goes_live_and_an_earlier_one_comes_back(self):
        self.command('publish', self.release(13))
        self.command('publish', self.release(14))
        self.assertEqual(self.live(), ('14', 14))
        with self.assertRaises(SystemExit):  # yesterday's run, started again
            self.command('publish', self.work.parent / 'r13')
        self.assertEqual(self.live(), ('14', 14))
        self.command('live', '20270113T040000Z')
        self.assertEqual(self.live(), ('13', 13))
        caching = {name.split('/')[-1]: headers['Cache-Control'] for name, (_, headers) in self.bucket.objects.items() if name.count('/') == 1}
        self.assertEqual(caching, {'current.json': test_r2.POINTER, 'live-1.dat': test_r2.POINTER})

    def test_the_next_build_reads_the_live_release(self):
        self.assertIsNone(transit.last_release())
        self.bucket.edge.clear()
        self.command('publish', self.release(13))
        self.bucket.edge.clear()
        self.assertEqual(transit.opened(transit.last_release())['page'][0]['release'], self.report['release'])

    def test_old_releases_go_and_the_live_one_stays(self):
        for day in range(1, 11):
            self.command('publish', self.release(day))
        self.command('live', '20270104T040000Z')
        releases = {name.split('/')[2][6:8] for name in self.bucket.objects if '/releases/' in name}
        self.assertEqual(sorted(releases), ['04', '05', '06', '07', '08', '09', '10'])

    def test_a_file_that_changes_on_its_way_doesnt_go_live(self):
        self.command('publish', self.release(13))
        folder, store = self.release(14), self.bucket.put

        def damaged(key, query, headers, body):
            answer = store(key, query, headers, body)
            if key.endswith('/country.dat'):
                kept = self.bucket.objects[key]
                self.bucket.objects[key] = b'y' + kept[0][1:], kept[1]
            return answer
        with patch.object(self.bucket, 'put', damaged), self.assertRaises(SystemExit):
            self.command('publish', folder)
        self.assertEqual(self.live(), ('13', 13))

    def test_another_cut_needs_another_live_name(self):
        self.command('publish', self.release(13))
        with patch.object(transit, 'CUT', '0'), self.assertRaises(SystemExit):
            self.command('publish', self.release(14))
        self.assertEqual(self.live(), ('13', 13))

    def test_nothing_is_written_without_the_operators_word(self):
        with patch.dict('os.environ', {'OSM_ALLOW_PUBLISH': ''}), self.assertRaises(SystemExit):
            self.command('publish', self.release(13))
        self.assertEqual(self.bucket.objects, {})

    def test_a_timetable_over_three_days_old_is_reported(self):
        day = transit.number(TODAY)
        report = {'day': TODAY.isoformat(), 'order': ['Town', 'Country'], 'publishers': [{'source': 'Town', 'agency': 'Linja Oy', 'day': day - n} for n in (3, 4)]}
        self.assertEqual(transit.stale(report), ['Town, Linja Oy: 4 days old', 'Country: no timetable'])


if __name__ == '__main__':
    unittest.main()
