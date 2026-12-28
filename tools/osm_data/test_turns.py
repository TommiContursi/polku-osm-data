"""The turn files' build, with the engine's steps stood in for, and their upload to an in-memory R2."""

from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import lzma
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools.osm_data import publish, r2, test_r2, turns
from tools.osm_data.test_routing import square

WEEKS = ['20261202T050000Z', '20261209T050000Z', '20261216T050000Z', '20261223T050000Z']
T0 = datetime(2026, 12, 16, 5, tzinfo=timezone.utc)


class TurnsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.engine = self.tmp / 'decrypted.jar'
        self.engine.write_bytes(b'local test generator')
        self.bucket = test_r2.Bucket()
        self.dearer, self.builds = 0, 0
        clock = type('Clock', (), {'sleep': self.bucket.sleep, 'monotonic': lambda: self.bucket.clock})
        for change in (patch.dict('os.environ', test_r2.ENV, clear=True), patch.object(r2, 'connect', self.bucket.open),
                       patch.object(publish.urllib.request, 'urlopen', self.bucket.http), patch.object(turns, 'run', self.step),
                       patch.object(publish, 'time', clock), patch.object(turns, 'time', clock)):
            change.start()
            self.addCleanup(change.stop)
        out = redirect_stdout(io.StringIO())
        out.__enter__()
        self.addCleanup(out.__exit__, None, None, None)

    def routing(self, week, *pointers):
        """The mirror names a week's release, whose one square differs from the other weeks'."""
        body = square(WEEKS.index(week), T0)
        entry = publish.share({'path': 'E20_N70.rd5', 'bytes': len(body), 'sha256': hashlib.sha256(body).hexdigest(), 'md5': '0' * 32,
                               'version': 11, 'created': '2026-12-16T02:00:00Z', 'downloaded': '2026-12-16T02:00:00Z'})
        raw = json.dumps({'schema': 1, 'release': week, 'built_at': week, 'attribution': 'OpenStreetMap, Sonny', 'squares': [entry]}).encode()
        self.put('polku-routing/' + publish.shared_path(entry), body)
        for pointer in pointers:
            self.put('polku-routing/' + pointer, raw)
        self.bucket.edge.clear()

    def put(self, key, body):
        kept = r2.headers(key)
        self.bucket.objects[key] = body, {'Content-Type': kept['ContentType'], 'Cache-Control': kept['CacheControl']}

    def step(self, steps, name, command, **options):
        """What the engine and xz leave behind."""
        files = next((Path(c) for c in command if str(c).endswith('/files')), None)
        if name in ('build', 'check', 'compare', 'brouter'):
            paths = [str(self.engine), 'brouter.jar']
            self.assertEqual(command[3].split(os.pathsep), paths[::-1] if name == 'brouter' else paths)
        if name == 'build':
            self.builds += 1
            data = (files.parent / 'segments/E20_N70.rd5').read_bytes()
            (files / 'shape.bin').write_bytes(data * 3)
            for i in range(len((turns.ENGINE / 'styles').read_text().split())):
                (files / f'style-{i}.bin').write_bytes(data + bytes([i, self.builds]))
        if name == 'pack':
            for f in (Path(c) for c in command if str(c).endswith('.bin')):
                f.with_name(f.name + '.xz').write_bytes(lzma.compress(f.read_bytes()))
        if name == 'compare':
            turns.require(not self.dearer, 'compare failed (1)')
            return json.dumps({'routes': 140, 'compared': 140, 'equal': 137, 'cheaper': 3, 'dearer': 0}).encode()

    def build(self):
        work = self.tmp / str(len(list(self.tmp.iterdir())))
        return turns.build('brouter.jar', self.engine, work, '20,70,24,74', 'pairs-test.tsv'), work / 'release'

    def publish(self, release=None):
        with publish.connection(publish.settings(to_r2=True)) as ftp:
            ftp.cwd('/polku-turns')
            if release:
                turns.upload(ftp, release)
            turns.prune(ftp)

    def there(self):
        """The releases with turn files, each checked as the routing server reads it, and that no other file is there."""
        kept = {key.removeprefix('polku-turns/'): body for key, (body, _) in self.bucket.objects.items() if key.startswith('polku-turns/')}
        releases, named = [], set()
        for key in sorted(k for k in kept if k.endswith('/current.json')):
            manifest = json.loads(kept[key])
            self.assertEqual(key, f"releases/{manifest['release']}/current.json")
            releases.append(manifest['release'])
            for f in manifest['files']:
                packed = kept[f"files/{f['packed']['sha256']}.xz"]
                named |= {f"files/{f['packed']['sha256']}.xz"}
                self.assertEqual((len(packed), hashlib.sha256(packed).hexdigest()), (f['packed']['bytes'], f['packed']['sha256']))
                body = lzma.decompress(packed)
                self.assertEqual((len(body), hashlib.sha256(body).hexdigest()), (f['bytes'], f['sha256']))
        self.assertEqual(set(kept), named | {f'releases/{r}/current.json' for r in releases})
        return releases

    def test_only_the_encrypted_engine_counts_towards_a_release(self):
        self.assertTrue((turns.ENGINE / 'engine.jar.age').read_bytes().startswith(b'age-encryption.org/v1\n'))
        self.assertFalse(list(turns.ENGINE.rglob('*.jar')))
        self.routing(WEEKS[0], 'current.json', 'candidates/current.json')
        digest = turns.engine_sha256()
        manifest, release = self.build()
        self.engine.unlink()
        self.assertEqual(manifest['engine']['sha256'], digest)
        self.assertEqual(turns.engine_sha256(), digest)
        self.assertEqual({f.name for f in release.iterdir()}, {'manifest.json'} | {f['path'] + '.xz' for f in manifest['files']})

    def test_only_the_main_build_gets_the_generator_key(self):
        workflow = (test_r2.WORKFLOWS / 'turns-data.yml').read_text()
        self.assertEqual(workflow.count('secrets.TURN_ENGINE_IDENTITY'), 1)
        job, step = next((job, step) for job, step in test_r2.steps('turns-data') if 'secrets.TURN_ENGINE_IDENTITY' in step)
        self.assertIn('environment: turns-engine', job)
        self.assertIn("github.ref == 'refs/heads/main'", job)
        self.assertNotIn('secrets.R2_', job)
        self.assertIn('unset TURN_ENGINE_IDENTITY', step.split('python tools/osm_data/turns.py build')[0])
        self.assertIn('path: turns/release/', job)

    def test_engine_must_stay_out_of_the_checkout_and_the_build(self):
        for engine in (turns.ENGINE / 'engine.jar.age', Path(__file__), self.engine, self.tmp / 'missing.jar'):
            with self.assertRaisesRegex(ValueError, 'temporary engine'):
                turns.build('brouter.jar', engine, self.tmp, '20,70,24,74', 'pairs-test.tsv')

    def test_the_finnish_region_needs_sixteen_squares(self):
        region = (turns.ENGINE / 'region').read_text().strip()
        self.assertEqual(sorted(turns.squares(region)), sorted(f'E{lon}_N{lat}.rd5' for lon in (15, 20, 25, 30) for lat in (55, 60, 65, 70)))
        self.assertEqual(turns.squares('-6,-6,-5,-5'), ['W10_S10.rd5', 'W10_S5.rd5', 'W5_S10.rd5', 'W5_S5.rd5'])

    def test_each_week_replaces_the_one_before_once_it_is_live(self):
        self.routing(WEEKS[0], 'current.json', 'candidates/current.json')
        self.assertEqual(turns.wanted(), WEEKS[0])
        manifest, release = self.build()
        self.assertEqual({k: manifest[k] for k in ('release', 'attribution', 'engine')},
                         {'release': WEEKS[0], 'attribution': 'OpenStreetMap, Sonny',
                          'engine': {'brouter': '1.7.10', 'sha256': turns.engine_sha256()}})
        self.publish(release)
        self.assertEqual(self.there(), WEEKS[:1])
        self.assertIsNone(turns.wanted())
        self.routing(WEEKS[1], 'candidates/current.json')
        self.assertEqual(turns.wanted(), WEEKS[1])
        self.publish(self.build()[1])
        self.assertEqual(self.there(), WEEKS[:2], 'the live week is still in use')
        self.routing(WEEKS[1], 'current.json')
        self.publish()
        self.assertEqual(self.there(), WEEKS[1:2])

    def test_weeks_without_turn_files_keep_the_newest_older_ones(self):
        self.routing(WEEKS[0], 'current.json', 'candidates/current.json')
        self.publish(self.build()[1])
        for week in WEEKS[1:3]:
            self.routing(week, 'current.json', 'candidates/current.json')
            self.publish()
            self.assertEqual(self.there(), WEEKS[:1])

    def test_another_engine_makes_a_release_again(self):
        self.routing(WEEKS[0], 'current.json', 'candidates/current.json')
        self.publish(self.build()[1])
        with patch.object(turns, 'engine_sha256', lambda: 'another'):
            self.assertEqual(turns.wanted(), WEEKS[0])
            self.publish(self.build()[1])
            self.assertIsNone(turns.wanted())
        self.assertEqual(self.there(), WEEKS[:1])

    def test_nothing_is_built_from_a_damaged_square_or_kept_with_a_dearer_route(self):
        self.routing(WEEKS[0], 'current.json', 'candidates/current.json')
        key = next(k for k in self.bucket.objects if k.endswith('.rd5'))
        whole = self.bucket.objects[key]
        for body in (whole[0][:-1], whole[0][:-1] + b'x'):
            self.put(key, body)
            self.bucket.edge.clear()
            with self.assertRaisesRegex(RuntimeError, 'No whole E20_N70.rd5'):
                self.build()
        self.bucket.objects[key] = whole
        self.bucket.edge.clear()
        self.dearer = 1
        with self.assertRaisesRegex(ValueError, 'compare failed'):
            self.build()
        self.assertFalse(list(self.tmp.glob('*/release/*')), 'nothing to upload')
        with self.assertRaisesRegex(ValueError, 'has no E25_N70.rd5'):
            turns.build('brouter.jar', self.engine, self.tmp / 'wider', '20,70,25,74', 'pairs-test.tsv')

    def test_an_upload_stopped_anywhere_leaves_last_weeks_whole_and_the_next_one_finishes(self):
        self.routing(WEEKS[0], 'current.json', 'candidates/current.json')
        self.publish(self.build()[1])
        self.routing(WEEKS[1], 'candidates/current.json')
        release = self.build()[1]
        before, self.bucket.requests = dict(self.bucket.objects), 0
        self.publish(release)
        total = self.bucket.requests
        self.assertGreater(total, 20)
        for stop in range(total):
            with self.subTest(stop=stop):
                self.bucket.objects, self.bucket.requests, self.bucket.stop_after = dict(before), 0, stop
                self.bucket.edge.clear()
                with self.assertRaisesRegex(RuntimeError, 'stopped'):
                    self.publish(release)
                self.bucket.stop_after = None
                manifest = json.loads(self.bucket.objects[f'polku-turns/releases/{WEEKS[0]}/current.json'][0])
                self.assertTrue(all(f'polku-turns/{path}' in self.bucket.objects for path in turns.packed(manifest)))
                self.bucket.edge.clear()
                self.publish(release)
                for key in [k for k in self.bucket.objects if k.endswith('.tmp')]:
                    del self.bucket.objects[key]
                self.assertEqual(self.there(), WEEKS[:2])

    def test_a_file_damaged_before_or_on_its_way_is_never_named(self):
        self.routing(WEEKS[0], 'current.json', 'candidates/current.json')
        release = self.build()[1]
        put = self.bucket.put

        def damaged(key, query, headers, body):
            return put(key, query, headers, b'damaged' if key.endswith('.xz') else body)
        with patch.object(self.bucket, 'put', damaged), self.assertRaisesRegex(RuntimeError, 'size differs'):
            self.publish(release)
        (release / 'style-0.bin.xz').write_bytes(b'damaged')
        with self.assertRaisesRegex(RuntimeError, 'Built file differs: style-0.bin.xz'):
            self.publish(release)
        self.assertNotIn(f'polku-turns/releases/{WEEKS[0]}/current.json', self.bucket.objects)


if __name__ == '__main__':
    unittest.main()
