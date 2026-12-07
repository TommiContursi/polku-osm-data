"""The copy from the SFTP host to R2, between the two in-memory hosts of test_publish.py and test_r2.py."""

from contextlib import ExitStack, redirect_stdout
from datetime import timedelta
import hashlib
import io
import json
import re
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools.osm_data import cells, copy_to_r2, publish, r2, routing, test_publish as sftp, test_r2
from tools.osm_data.test_cells import tile
from tools.osm_data.test_routing import fake_brouter, RoutingHost, SITE, square, T0

FOLDER = 'polku-terrain'
ENV = test_r2.ENV | sftp.ENV | {'OSM_CELLS': 'true'}  # the public address is the SFTP host's


class CopyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = SimpleNamespace(name=tmp.name)
        self.tiles = {(14, 9100 + n % 5, 4600 + n // 5): tile(n) for n in range(30)}
        self.host, self.bucket = RoutingHost(), test_r2.Bucket()
        for folder in (FOLDER, 'polku-routing'):
            self.host.dirs.add(f'{SITE}/{folder}')
            self.host.files[f'{SITE}/{folder}/.htaccess'] = b'installed'
        patches = ExitStack()
        self.addCleanup(patches.close)
        self.said = patches.enter_context(redirect_stdout(io.StringIO()))
        for patcher in (patch.object(cells, 'TARGET', 512), patch.dict('os.environ', ENV, clear=True),
                        patch.object(publish, 'open_sftp', self.host.ftp), patch.object(r2, 'connect', self.bucket.open),
                        patch.object(publish.urllib.request, 'urlopen', self.host.http), patch('time.sleep')):
            patches.enter_context(patcher)

    build = sftp.CellsTests.build

    def release(self, name, day, changed=None, folder=FOLDER, promoted=True):
        """A release on the SFTP host, a few of its cells its own, as the candidate or live."""
        directory = self.build(name, self.tiles | ({(14, 9100, 4600): changed} if changed else {}), f'2026-11-{day}T00:00:00Z')
        publish.upload(directory, folder=folder)
        if promoted:
            self.promote(directory, folder)
        return directory

    def promote(self, directory, folder=FOLDER):
        raw, hosted = publish.hosted(directory)
        publish.promote_candidate(hosted['release'], hashlib.sha256(raw).hexdigest(), directory, folder)

    def there(self, folder=FOLDER):
        base = f'{SITE}/{folder}/'
        return {path.removeprefix(base): body for path, body in self.host.files.items()
                if path.startswith(base) and not path.endswith('.htaccess')}

    def here(self, folder=FOLDER):
        return {key.removeprefix(folder + '/'): body for key, (body, _) in self.bucket.objects.items() if key.startswith(folder + '/')}

    def test_a_folder_arrives_as_it_is_with_r2s_headers_and_without_what_is_only_the_hosts(self):
        for folder in (None, FOLDER):
            with self.subTest(folder=folder):
                self.release('first-release', 20, folder=folder)
                self.release('second-release', 27, b'changed', folder)
                self.release('third-release', 28, b'again', folder, promoted=False)
                name = folder or 'polku-osm'
                whole = self.there(name)
                for extra in ('.upload-x-' + 'a' * 32 + '/ways.pmtiles', 'staging/_run.json', 'current.abc.tmp', 'maintenance/r-x.json.abc.tmp'):
                    self.host.files[f'{SITE}/{name}/{extra}'] = b'{}'
                copy_to_r2.copy(name)
                self.assertEqual(self.here(name), whole)
                self.assertEqual(json.loads(whole['current.json'])['release'], 'second-release')
                for key, (_, headers) in self.bucket.objects.items():
                    self.assertEqual(headers['Cache-Control'], test_r2.POINTER if key.endswith('/current.json') else test_r2.IMMUTABLE, key)

    def sent(self, folder=FOLDER):
        """The paths a copy writes to R2, but for a pointer's temporary name."""
        before = dict(self.bucket.objects)
        with patch.object(self.bucket, 'put', wraps=self.bucket.put) as put:
            copy_to_r2.copy(folder)
        written = {call.args[0] for call in put.call_args_list if not call.args[0].endswith('.tmp')}
        self.assertEqual({key for key, value in self.bucket.objects.items() if value != before.get(key)}, written, 'nothing is sent as it was')
        return {key.removeprefix(folder + '/') for key in written}

    def require_whole(self):
        """Each pointer on R2 names a release whose manifest, files and cells are there."""
        here = self.here()
        for pointer in ('current.json', 'candidates/current.json'):
            if pointer not in here:
                continue
            value = json.loads(here[pointer])
            self.assertIn(f"releases/{value['release']}/manifest.json", here)
            for entry in value['files']:
                path = entry['url'].removeprefix('../../')
                self.assertEqual(hashlib.sha256(here[path]).hexdigest(), entry['sha256'])
                if entry['path'].endswith('.cells.json'):
                    for row in json.loads(here[path])['cells']:
                        self.assertEqual(len(here[f'files/{row[4]}.pmtiles']), row[3])

    def test_a_second_run_sends_nothing_and_one_after_a_new_release_sends_what_is_new_and_the_pointers(self):
        self.release('first-release', 20)
        copy_to_r2.copy(FOLDER)
        self.assertEqual(self.sent(), set())
        first = self.there()
        second = self.release('second-release', 27, b'changed', promoted=False)
        new = self.there().keys() - first.keys()
        self.assertLess(len(new), 6, 'a cell, its index and the release')
        self.assertEqual(self.sent(), new | {'candidates/current.json'})
        self.promote(second)
        self.assertEqual(self.sent(), {'maintenance/r-second-release.json', 'current.json'})
        self.assertEqual(self.here(), self.there())
        self.assertEqual(self.sent(), set())

    def test_a_record_that_changed_at_its_size_is_sent(self):
        self.release('first-release', 20)
        copy_to_r2.copy(FOLDER)
        path = f'{SITE}/{FOLDER}/maintenance/r-first-release.json'
        self.host.files[path] = self.host.files[path].replace(b'"published_at": "20', b'"published_at": "19')
        self.assertEqual(self.sent(), {'maintenance/r-first-release.json'})

    def test_a_damaged_file_stops_the_copy_before_the_pointers_and_never_reaches_r2(self):
        self.release('first-release', 20)
        copy_to_r2.copy(FOLDER)
        before, objects = self.here(), dict(self.bucket.objects)
        with patch.dict('os.environ', {'OSM_CELLS': ''}):  # its files in its own folder, as before the shared files
            self.release('own-files', 25)
        self.release('second-release', 27, b'changed')
        whole = self.there()
        damaged = [next(path for path in whole.keys() - before.keys() if path.startswith('files/') and path.endswith('.pmtiles')),
                   'releases/own-files/ways.pmtiles', 'releases/own-files/LICENSE.txt', 'releases/own-files/manifest.json']
        for path in damaged:
            with self.subTest(path=path):
                self.bucket.objects, body = dict(objects), whole[path]
                self.host.files[f'{SITE}/{FOLDER}/{path}'] = (
                    body.replace(b'2026-11-25', b'2026-11-26') if path.endswith('.json') else body[:-1] + bytes([body[-1] ^ 1]))
                self.assertNotEqual(self.host.files[f'{SITE}/{FOLDER}/{path}'], body)
                for attempt in (1, 2):  # the next run finds it too
                    with self.assertRaisesRegex(RuntimeError, 'Damaged'):
                        copy_to_r2.copy(FOLDER)
                    self.assertNotIn(path, self.here())
                    for pointer in copy_to_r2.POINTERS:
                        self.assertEqual(self.here()[pointer], before[pointer])
                self.host.files[f'{SITE}/{FOLDER}/{path}'] = body
        copy_to_r2.copy(FOLDER)
        self.assertEqual(self.here(), whole)

    def test_a_damaged_manifest_without_a_receipt_never_replaces_r2s(self):
        """A candidate has no receipt yet, and routing has none at all: the pointer says what the manifest is."""
        self.release('first-release', 20)
        self.release('second-release', 27, b'changed', promoted=False)
        self.host.publish_square('E20_N60.rd5', square(1, T0))
        self.host.publish_square('E25_N70.rd5', square(2, T0, size=1000))
        routing.mirror(None, True, T0, routing.Source(lambda _: None), fake_brouter)
        site = f'{SITE}/polku-routing/'
        self.host.files[site + 'current.json'] = self.host.files[site + 'candidates/current.json']
        for folder in (FOLDER, 'polku-routing'):
            copy_to_r2.copy(folder)
            before = self.here(folder)
            path = f"releases/{json.loads(before['candidates/current.json'])['release']}/manifest.json"
            for copied in (True, False):
                with self.subTest(folder=folder, copied=copied):
                    if not copied:
                        del self.bucket.objects[f'{folder}/{path}']
                        before = self.here(folder)
                    self.host.files[f'{SITE}/{folder}/{path}'] = self.there(folder)['candidates/current.json'] + b' '
                    with self.assertRaisesRegex(RuntimeError, 'Damaged on the host: candidates/current.json'):
                        copy_to_r2.copy(folder)
                    self.assertEqual(self.here(folder), before)

    def test_a_pointer_the_host_lacks_is_named(self):
        self.release('first-release', 20)
        del self.host.files[f'{SITE}/{FOLDER}/candidates/current.json']
        with self.assertRaisesRegex(RuntimeError, 'The host has no candidates/current.json'):
            copy_to_r2.copy(FOLDER)
        self.assertEqual(self.here(), {})

    def test_a_copy_stopped_after_any_request_leaves_whole_releases_and_the_next_run_finishes(self):
        self.tiles = dict(list(self.tiles.items())[:8])
        self.release('first-release', 20)
        copy_to_r2.copy(FOLDER)
        before = dict(self.bucket.objects)
        self.release('second-release', 27, b'changed')
        self.release('third-release', 28, b'again')  # the first is gone from the host
        self.release('fourth-release', 29, b'and again', promoted=False)
        self.bucket.requests = 0
        copy_to_r2.copy(FOLDER)
        total = self.bucket.requests
        self.assertGreater(total, 40)
        for stop in range(total):
            with self.subTest(stop=stop):
                self.bucket.objects, self.bucket.requests, self.bucket.stop_after = dict(before), 0, stop
                with self.assertRaisesRegex(RuntimeError, 'stopped'):
                    copy_to_r2.copy(FOLDER)
                self.require_whole()
                self.bucket.stop_after = None
                copy_to_r2.copy(FOLDER)
                self.assertEqual({path: body for path, body in self.here().items() if not path.endswith('.tmp')}, self.there())

    def during(self, change, when='files/'):
        """Runs change() once, as the copy first reads such a file from the host."""
        real, changes = self.host.ftp, iter([change])

        def ftp(*args):
            connection = real(*args)

            class Watched(type(connection)):
                def retrbinary(self, command, callback):
                    if when in command:
                        next(changes, lambda: None)()
                    super().retrbinary(command, callback)

                def channel(self):
                    other = super().channel()
                    other.__class__ = Watched
                    return other
            connection.__class__ = Watched
            return connection
        return patch.object(publish, 'open_sftp', ftp)

    def test_a_promotion_during_the_copy_ends_with_the_hosts_pointers_and_records(self):
        self.release('first-release', 20)
        second = self.release('second-release', 27, b'changed', promoted=False)

        def promote():
            with patch.object(publish, 'open_sftp', self.host.ftp):
                self.promote(second)
        for when in ('files/', 'releases/second-release/_upload.json', 'current.json'):
            with self.subTest(when=when):
                self.bucket.objects, files = {}, dict(self.host.files)
                with self.during(promote, when):
                    copy_to_r2.copy(FOLDER)
                self.assertEqual(json.loads(self.here()['current.json'])['release'], 'second-release')
                self.assertEqual(self.here(), self.there())
                self.host.files = files

    def test_a_pointer_whose_release_is_not_whole_is_never_written(self):
        self.release('first-release', 20)
        copy_to_r2.copy(FOLDER)
        before = self.here()
        self.release('second-release', 27, b'changed')
        whole = dict(self.host.files)
        new = [path for path in self.there().keys() - before.keys() if path.startswith('files/')]
        for path in [*new, 'releases/second-release/manifest.json']:
            for held in (False, True):  # R2 may still hold what the host lost; the next clean-up there would remove it
                with self.subTest(path=path, held=held):
                    self.bucket.objects = {f'{FOLDER}/{name}': (body, {}) for name, body in before.items()}
                    if held:
                        self.bucket.objects[f'{FOLDER}/{path}'] = whole[f'{SITE}/{FOLDER}/{path}'], {}
                    self.host.files = {name: body for name, body in whole.items() if name != f'{SITE}/{FOLDER}/{path}'}
                    with self.assertRaisesRegex(RuntimeError, 'lacks'):
                        copy_to_r2.copy(FOLDER)
                    for pointer in copy_to_r2.POINTERS:
                        self.assertEqual(self.here()[pointer], before[pointer])
                    self.require_whole()

    def test_r2_then_takes_the_next_release_and_its_own_retention(self):
        self.release('first-release', 20)
        self.release('second-release', 27, b'changed')
        copy_to_r2.copy(FOLDER)
        clock = SimpleNamespace(sleep=self.bucket.sleep, monotonic=lambda: self.bucket.clock)
        with patch.dict('os.environ', {'OSM_PUBLIC_URL': test_r2.PUBLIC}), patch.object(publish, 'time', clock), \
                patch.object(publish.urllib.request, 'urlopen', self.bucket.http):
            self.release('third-release', 28, b'again')
            self.release('fourth-release', 29, b'and again', promoted=False)
        self.assertEqual(json.loads(self.here()['current.json'])['release'], 'third-release')
        self.assertEqual({path.split('/')[1] for path in self.here() if path.startswith('releases/')},
                         {'second-release', 'third-release', 'fourth-release'}, 'the first, copied, went by its copied receipt')
        self.require_whole()

    def test_the_routing_data_is_copied_by_its_own_manifests_and_stays_within_its_budget(self):
        self.host.publish_square('E20_N60.rd5', old := square(1, T0))
        self.host.publish_square('E25_N70.rd5', square(2, T0, size=1000))

        def mirror(week):
            routing.mirror(None, week == 0, T0 + timedelta(days=7 * week), routing.Source(lambda _: None), fake_brouter)
        mirror(0)
        raw = self.there('polku-routing')['candidates/current.json']
        self.host.files[f'{SITE}/polku-routing/current.json'] = raw
        copy_to_r2.copy('polku-routing')
        self.assertEqual(self.here('polku-routing'), self.there('polku-routing'))
        with patch.object(routing, 'SMALL', 3000):
            self.host.publish_square('E20_N60.rd5', square(1, T0 + timedelta(days=7), size=5100), previous=[old])
            mirror(1)
        self.assertIn('change', self.there('polku-routing')['candidates/current.json'].decode())
        self.host.files[f'{SITE}/polku-routing/current.json'] = self.there('polku-routing')['candidates/current.json']
        mirror(2)  # the first release and its squares are gone from the host
        copy_to_r2.copy('polku-routing')
        self.assertEqual(self.here('polku-routing'), self.there('polku-routing'))
        self.assertEqual(self.sent('polku-routing'), set())
        name = next(path for path in self.there('polku-routing') if path.endswith('.df5'))
        del self.host.files[f'{SITE}/polku-routing/{name}']
        with self.assertRaisesRegex(RuntimeError, 'lacks'):
            copy_to_r2.copy('polku-routing')
        self.assertIn(name, self.here('polku-routing'))

    def test_a_connection_dropped_on_either_side_reconnects_and_goes_on(self):
        self.release('first-release', 20)

        def drop():
            self.host.dropped = True

        def refuse():  # longer than boto3's 5 tries on each of the 4 channels
            self.bucket.answers = [503] * 25
        for change in (drop, refuse):
            with self.subTest(change=change.__name__):
                self.bucket.objects, self.host.connections = {}, 0
                with self.during(change, '.pmtiles'):
                    copy_to_r2.copy(FOLDER)
                self.assertGreater(self.host.connections, 1)
                self.assertEqual(self.bucket.answers, [])
                self.assertEqual(self.here(), self.there())

    def test_one_failed_channel_slows_only_its_batch(self):
        self.release('first-release', 20)
        self.assertGreater(len([path for path in self.there() if path.startswith('files/')]), 8)
        self.host.channels = 0

        def fail():
            raise OSError('channel failed')
        with patch.object(copy_to_r2, 'BATCH', 4), self.during(fail, '.pmtiles'):
            copy_to_r2.copy(FOLDER)
        self.assertGreaterEqual(self.host.channels, 8)
        self.assertEqual(self.here(), self.there())

    def test_it_refuses_a_product_already_on_r2_or_staying_and_a_run_without_approval(self):
        self.release('first-release', 20)
        self.host.connections = 0
        for env, folder, message in [({'R2_PRODUCTS': '["lipas", "terrain"]'}, FOLDER, 'already on R2'),
                                     ({'R2_PRODUCTS': '["Terrain"]'}, FOLDER, 'already on R2'),  # (GitHub's contains() ignores case)
                                     ({}, 'polku-basemap', 'No such product'), ({'OSM_ALLOW_PUBLISH': ''}, FOLDER, 'approved')]:
            with self.subTest(folder=folder, env=env), patch.dict('os.environ', env), self.assertRaisesRegex(ValueError, message):
                copy_to_r2.copy(folder)
        self.assertEqual((self.host.connections, self.bucket.requests), (0, 0))
        with patch.dict('os.environ', {'R2_PRODUCTS': '["lipas"]'}):
            copy_to_r2.copy(FOLDER)

    def test_an_error_names_neither_hosts_login(self):
        self.release('first-release', 20)
        private = [ENV[name] for name in ('OSM_FTP_USER', 'OSM_FTP_PASSWORD', 'R2_ACCESS_KEY_ID', 'R2_SECRET_ACCESS_KEY')]

        def fail():
            raise ValueError(' '.join(private))
        with self.during(fail), self.assertRaises(RuntimeError) as raised:
            copy_to_r2.copy(FOLDER)
        self.assertEqual(str(raised.exception), ' '.join(['[redacted]'] * 4))

    def test_the_workflow_takes_every_product_and_waits_for_its_updates(self):
        workflow = (test_r2.WORKFLOWS / 'r2-copy.yml').read_text()
        self.assertIn(f"options: [{', '.join(copy_to_r2.PRODUCTS)}]", workflow)
        self.assertIn('group: ${{ inputs.product }}-data\n', workflow)
        for product in copy_to_r2.PRODUCTS:
            self.assertEqual(test_r2.PRODUCTS[product + '-data'], product)
            group = re.search(r'\n  group: (.*)', (test_r2.WORKFLOWS / f'{product}-data.yml').read_text())[1]
            self.assertTrue(group == product + '-data' or group.endswith(f"|| '{product}-data' }}}}"), group)


if __name__ == '__main__':
    unittest.main()
