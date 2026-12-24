"""The publisher on R2: boto3's own requests answered from memory, and the public address as Cloudflare serves it."""

from contextlib import ExitStack, redirect_stdout
from datetime import timedelta
import gzip
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, unquote, urlsplit
from xml.sax.saxutils import escape

from botocore.awsrequest import AWSResponse
from botocore.exceptions import EndpointConnectionError

from tools.osm_data import cells, publish, r2, routing, test_publish as sftp, test_routing
from tools.osm_data.test_cells import tile

PUBLIC = 'https://r2.example/polku-osm'
FOLDER = 'polku-terrain'
ENV = {'OSM_PUBLIC_URL': PUBLIC, 'R2_PUBLIC_URL': PUBLIC, 'R2_ACCOUNT_ID': 'ab' * 16, 'R2_BUCKET': 'bucket',
       'R2_ACCESS_KEY_ID': 'key-private', 'R2_SECRET_ACCESS_KEY': 'secret-private', 'OSM_ALLOW_PUBLISH': 'true'}
CONNECT = r2.connect
POINTER = 'public, max-age=0, s-maxage=60'
IMMUTABLE = 'public, max-age=31536000, immutable'
WORKFLOWS = Path(__file__).resolve().parents[2] / '.github/workflows'
# The product whose copy each workflow writes or reads, as R2_PRODUCTS names it; the base map's has none
PRODUCTS = {'osm-data': 'osm', 'routing-data': 'routing', 'search-data': 'search', 'terrain-data': 'terrain', 'mml-data': 'mml',
            'nls-surface': 'mml', 'digiroad-data': 'digiroad', 'lipas-data': 'lipas', 'forest-data': 'forest',
            'water-data': 'water', 'water-world': 'water', 'turns-data': 'routing'}


def steps(workflow):
    """(its job, the step) for each step of a workflow, as text."""
    jobs = (WORKFLOWS / f'{workflow}.yml').read_text().split('\njobs:\n', 1)[1]
    return [(job, step) for job in re.split(r'\n(?=  [a-z0-9-]+:\n)', jobs) for step in job.split('\n      - ')[1:]]


class Variables(dict):
    __getattr__ = dict.get


def address(step, variables, operation=None):
    """The step's OSM_PUBLIC_URL as GitHub evaluates it with these repository variables."""
    expression = step.split('OSM_PUBLIC_URL: ${{', 1)[1].split('}}', 1)[0].replace('&&', 'and').replace('||', 'or')
    return eval(expression.strip(), {'inputs': SimpleNamespace(operation=operation), 'vars': Variables(variables),
                                     'fromJSON': json.loads, 'contains': lambda values, value: value.lower() in [v.lower() for v in values]})


class Raw(io.BytesIO):
    def stream(self, amt=65536, **kwargs):
        while chunk := self.read(amt):
            yield chunk


class Bucket:
    """Keys and nothing else: no folders, no rename, 1,000 names a page. The public address keeps each answer at the
    edge as the tests of 2026-12-07 found: a 404 for 3 minutes, a file for as long as its own Cache-Control says."""
    def __init__(self):
        self.objects, self.parts, self.edge = {}, {}, {}
        self.clock = self.requests = 0
        self.largest_copy = 5 * 1024**3
        self.lock = threading.Lock()
        self.stop_after = None  # the run stops once this many requests have been answered
        self.answers = []  # statuses that answer the next requests instead

    def open(self, *args):
        files = CONNECT(*args)
        files.client.meta.events.register('before-send.s3', self.s3)
        return files

    def s3(self, request, **kwargs):
        with self.lock:  # the channels' threads ask at once
            return self.answer(request)

    def answer(self, request):
        if self.requests == self.stop_after:
            raise RuntimeError('stopped')
        self.requests += 1
        url = urlsplit(request.url)
        bucket, _, key = unquote(url.path).lstrip('/').partition('/')
        assert (url.hostname, bucket) == ('ab' * 16 + '.r2.cloudflarestorage.com', 'bucket'), request.url
        query = {name: values[0] for name, values in parse_qs(url.query, keep_blank_values=True).items()}
        headers = {name.lower(): value.decode() if isinstance(value, bytes) else value for name, value in request.headers.items()}
        status, answer, body = (self.answers.pop(0), {}, b'') if self.answers else \
            getattr(self, request.method.lower())(key, query, headers, request.body)
        return AWSResponse(request.url, status, {'Content-Length': str(len(body))} | answer,
                           Raw(b'' if request.method == 'HEAD' else body))

    def error(self, status, code):
        return status, {}, f'<Error><Code>{code}</Code><Message>{code}</Message></Error>'.encode()

    def get(self, key, query, headers, _):
        if key:
            if key not in self.objects:
                return self.error(404, 'NoSuchKey')
            body, kept = self.objects[key]
            return 200, kept, body
        prefix, names = query.get('prefix', ''), {}
        for name in self.objects:
            if name.startswith(prefix):
                head, slash, _ = name[len(prefix):].partition(query.get('delimiter') or '\0')
                names[prefix + head + slash] = None if slash else len(self.objects[name][0])
        after = sorted(name for name in names if name > query.get('continuation-token', ''))
        page = after[:min(1000, int(query.get('max-keys', 1000)))]
        return 200, {}, ('<ListBucketResult>' + ''.join(
            f'<CommonPrefixes><Prefix>{escape(name)}</Prefix></CommonPrefixes>' if names[name] is None else
            f'<Contents><Key>{escape(name)}</Key><Size>{names[name]}</Size></Contents>' for name in page)
            + f'<KeyCount>{len(page)}</KeyCount><IsTruncated>{str(len(after) > len(page)).lower()}</IsTruncated>'
            + (f'<NextContinuationToken>{escape(page[-1])}</NextContinuationToken>' if len(after) > len(page) else '')
            + '</ListBucketResult>').encode()

    head = get

    def put(self, key, query, headers, body):
        body = body.read() if hasattr(body, 'read') else body or b''
        if 'uploadId' in query and 'x-amz-copy-source' in headers:
            start, end = map(int, headers['x-amz-copy-source-range'].removeprefix('bytes=').split('-'))
            source = self.objects[unquote(headers['x-amz-copy-source']).removeprefix('bucket/')][0]
            self.parts[query['uploadId']][int(query['partNumber'])] = source[start:end + 1]
            return 200, {}, b'<CopyPartResult><ETag>"part"</ETag></CopyPartResult>'
        if 'uploadId' in query:
            self.parts[query['uploadId']][int(query['partNumber'])] = body
            return 200, {'ETag': '"part"'}, b''
        kept = {name: headers[name.lower()] for name in ('Cache-Control', 'Content-Type', 'Content-Encoding') if name.lower() in headers}
        if source := headers.get('x-amz-copy-source'):
            source = unquote(source).removeprefix('bucket/')
            if source not in self.objects:
                return self.error(404, 'NoSuchKey')
            body, old = self.objects[source]
            if len(body) > self.largest_copy:
                return self.error(400, 'EntityTooLarge')
            self.objects[key] = body, kept if headers.get('x-amz-metadata-directive') == 'REPLACE' else old
            return 200, {}, b'<CopyObjectResult><ETag>"copy"</ETag></CopyObjectResult>'
        self.objects[key] = body, kept
        return 200, {'ETag': '"whole"'}, b''

    def post(self, key, query, headers, _):
        if 'uploads' in query:
            self.parts[key] = {}
            self.parts[key, 'headers'] = {name: headers[name.lower()] for name in ('Cache-Control', 'Content-Type')}
            return 200, {}, f'<InitiateMultipartUploadResult><UploadId>{key}</UploadId></InitiateMultipartUploadResult>'.encode()
        parts = [data for _, data in sorted(self.parts.pop(key).items())]
        if len({len(data) for data in parts[:-1]}) > 1:
            return self.error(400, 'InvalidPart')
        self.objects[key] = b''.join(parts), self.parts.pop((key, 'headers'))
        return 200, {}, b'<CompleteMultipartUploadResult><ETag>"parts"</ETag></CompleteMultipartUploadResult>'

    def delete(self, key, *_):
        self.objects.pop(key, None)
        return 204, {}, b''

    def http(self, request, **kwargs):
        key = urlsplit(request.full_url).path[1:]
        until, found = self.edge.get(key, (0, None))
        if self.clock >= until:
            found = self.objects.get(key)
            cache = found[1].get('Cache-Control', '') if found else ''
            self.edge[key] = self.clock + (180 if not found else 60 if cache == POINTER else 31536000), found
        if not found:
            raise HTTPError(request.full_url, 404, 'missing', {}, None)
        body, headers = found[0], found[1] | {
            'Access-Control-Allow-Origin': '*',  # (and no Accept-Ranges: Cloudflare's 206 goes without)
            'Access-Control-Expose-Headers': 'ETag, Content-Length, Content-Range, Accept-Ranges'}
        if span := request.get_header('Range'):
            start, end = map(int, span.removeprefix('bytes=').split('-'))
            return sftp.Response(body[start:end + 1], 206, headers | {
                'Content-Range': f'bytes {start}-{end}/{len(body)}', 'Content-Length': str(end - start + 1)})
        if headers.get('Content-Type') == 'application/json' and 'gzip' in request.get_header('Accept-encoding', ''):
            return sftp.Response(gzip.compress(body), headers=headers | {'Content-Encoding': 'gzip'})
        return sftp.Response(body, headers=headers)

    def sleep(self, seconds):
        self.clock += seconds


class R2Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = SimpleNamespace(name=tmp.name)
        self.tiles = {(14, 9100 + n % 20, 4600 + n // 20): tile(n) for n in range(100)}
        patches = ExitStack()
        self.addCleanup(patches.close)
        patches.enter_context(patch.object(cells, 'TARGET', 2048))
        patches.enter_context(redirect_stdout(io.StringIO()))
        self.use(Bucket())

    build = sftp.CellsTests.build

    def use(self, bucket):
        """The publisher on this bucket from here on."""
        self.bucket = bucket
        for patcher in (patch.dict('os.environ', ENV | {'OSM_CELLS': 'true'}, clear=True),
                        patch.object(r2, 'connect', bucket.open),
                        patch.object(publish.urllib.request, 'urlopen', bucket.http),
                        patch.object(publish, 'time', SimpleNamespace(sleep=bucket.sleep, monotonic=lambda: bucket.clock))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def promote(self, directory, folder=None):
        publish.upload(directory, folder=folder)
        raw, hosted = publish.hosted(directory)
        publish.promote_candidate(hosted['release'], hashlib.sha256(raw).hexdigest(), directory, folder)

    def test_a_release_uploaded_promoted_and_rolled_back_leaves_the_same_paths_as_over_sftp(self):
        first = self.build('first-release', self.tiles)
        second = self.build('second-release', self.tiles | {(14, 9100, 4600): b'changed'}, '2026-11-27T00:00:00Z')

        def weeks(folder):
            self.promote(first, folder)
            self.promote(second, folder)
            saved = next(p for p in second.glob('rollback-*.json') if json.loads(p.read_bytes())['release'] == 'first-release')
            publish.rollback(saved, 'second-release', folder)
            for path in [*first.glob('rollback-*.json'), *second.glob('rollback-*.json')]:
                path.unlink()
        for folder in (None, FOLDER):
            with self.subTest(folder=folder):
                weeks(folder)
                host, base = test_routing.RoutingHost(), f"{test_routing.SITE}/{folder or 'polku-osm'}/"
                if folder:
                    host.dirs.add(base[:-1])
                    host.files[base + '.htaccess'] = b'installed'
                with patch.dict('os.environ', sftp.ENV | {'OSM_CELLS': 'true'}, clear=True), \
                        patch.object(publish, 'open_sftp', host.ftp), patch.object(publish.urllib.request, 'urlopen', host.http):
                    weeks(folder)
                here = {key.partition('/')[2]: body for key, (body, _) in self.bucket.objects.items()
                        if key.startswith((folder or 'polku-osm') + '/')}
                there = {path.removeprefix(base): body for path, body in host.files.items() if path.startswith(base)}
                there.pop('.htaccess', None)
                self.assertEqual(sorted(here), sorted(there))
                self.assertEqual(here['current.json'], there['current.json'])
                self.assertEqual(json.loads(here['current.json'])['release'], 'first-release')

    def test_the_world_goes_up_built_as_cells_and_a_build_that_lost_a_tenth_does_not(self):
        from pmtiles.tile import zxy_to_tileid
        from tools.osm_data import water as W  # (with rasterio, which only this test needs)
        with tempfile.TemporaryDirectory() as work:
            folder, clock = Path(work), iter(range(1, 9))

            def build(name, dams):
                rows, out = {}, folder / name
                out.mkdir()
                for z in (10, 13):
                    W.write(folder / 'z.pmtiles', z, {zxy_to_tileid(z, 5, 5): name.encode() * 9}, W.WORLD)
                    rows[z] = []
                    for quadrant, data in cells.cells(folder / 'z.pmtiles'):
                        rows[z].append([*quadrant, len(data), W.hashlib.sha256(data).hexdigest(), 'aGVhZA=='])
                        (out / f'{rows[z][-1][4]}.pmtiles').write_bytes(data)
                (folder / 'rows-0.json').write_text(json.dumps({'source': 's', 'timestamp': 't', 'quadrants': 1024, 'rows': rows}))
                (folder / 'planet.json').write_text(json.dumps({'url': 'p', 'tags': {'waterway=dam': dams}}))
                W.gather(folder, folder, out, W.datetime(2026, 12, next(clock), tzinfo=W.timezone.utc))
                return out

            with gzip.open(folder / '4-10.jsonl.gz', 'wt') as lines:
                lines.write(json.dumps({'type': 'node', 'id': 3, 'lon': -72.5, 'lat': -51.7, 'tags': {'waterway': 'waterfall'}}))
            for name, dams in [('one', 1000), ('two', 950)]:
                W.upload_world(build(name, dams))
                found = publish.candidate('https://r2.example/polku-water-world', first=True)
                publish.promote_candidate(found['release'], found['sha256'], folder / f'saved-{name}', W.WORLD_FOLDER)
            self.assertRaisesRegex(ValueError, 'waterway=dam: 500 elements', W.upload_world, build('three', 500))
            saved, = (folder / 'saved-two').glob('rollback-*.json')  # back to the first at once: its files are still there
            publish.rollback(saved, found['release'], W.WORLD_FOLDER)
            live = json.loads(self.bucket.objects['polku-water-world/current.json'][0])
        self.assertEqual(live['release'], '20261201T000000Z')

    def test_r2_takes_32_files_at_once(self):
        together = threading.Barrier(32, timeout=10)  # (broken unless all 32 are on their way together)
        with publish.connection(publish.settings()) as files:
            self.assertEqual(len(set(publish.at_once(files, range(32), lambda channel, _: together.wait()))), 32)

    def test_a_rollback_reads_the_shared_files_sizes_from_one_listing(self):
        first = self.build('first-release', self.tiles)
        self.promote(first)
        self.promote(self.build('second-release', self.tiles | {(14, 9100, 4600): b'changed'}, '2026-11-27T00:00:00Z'))
        saved = first / 'back.json'
        saved.write_text(json.dumps(publish.current(publish.hosted(first)[1])))
        asked, head = [], self.bucket.head
        with patch.object(self.bucket, 'head', lambda key, *args: asked.append(key) or head(key, *args)):
            publish.rollback(saved, 'second-release')
        self.assertEqual([key for key in asked if '/files/' in key], [])
        self.assertEqual(json.loads(self.bucket.objects['polku-osm/current.json'][0])['release'], 'first-release')

    def test_gzipped_json_is_unpacked_within_the_size_limit_and_a_gzipped_range_is_refused(self):
        headers = self.store('polku-osm/releases/x/manifest.json', b'{"a": 1}')
        url = PUBLIC + '/releases/x/manifest.json'
        self.assertEqual(publish.get(url, immutable=True), b'{"a": 1}')
        for size, accepted in [(publish.MAX_JSON, True), (publish.MAX_JSON + 1, False)]:  # a few kB on the way
            self.bucket.edge.clear()
            self.store('polku-osm/releases/x/manifest.json', b' ' * size)
            if accepted:
                self.assertEqual(len(publish.get(url)), size)
            else:
                with self.assertRaisesRegex(ValueError, 'exceeds size limit'):
                    publish.get(url)
        for encoding, span in [('br', None), ('gzip', (0, 4, 8))]:
            answer = sftp.Response(b'1234', 206 if span else 200, headers | {
                'Access-Control-Allow-Origin': '*', 'Content-Encoding': encoding, 'Content-Range': 'bytes 0-3/8',
                'Access-Control-Expose-Headers': '*', 'Accept-Ranges': 'bytes', 'Content-Length': '4'})
            with self.subTest(encoding=encoding), patch.object(publish.urllib.request, 'urlopen', return_value=answer), \
                    self.assertRaisesRegex(ValueError, 'Content-Encoding'):
                publish.get(url, span)

    def test_test_host_passes_on_r2_and_leaves_nothing(self):
        with patch.object(self.bucket, 'post', wraps=self.bucket.post) as parts:
            result = publish.test_host()
        self.assertEqual(self.bucket.objects, {})
        self.assertEqual(parts.call_count, 2, 'one file in parts: begun and completed')
        self.assertEqual(result['seconds_until_public'], {'written_after_404': 180, 'removed': 60})

    def test_every_file_has_its_own_headers_and_the_pointers_revalidate_though_written_under_another_name(self):
        self.promote(self.build('first-release', self.tiles))
        kept = {key.removeprefix('polku-osm/'): headers for key, (_, headers) in self.bucket.objects.items()}
        for pointer in ('current.json', 'candidates/current.json'):
            self.assertEqual(kept.pop(pointer), {'Cache-Control': POINTER, 'Content-Type': 'application/json'})
        types = {'.json': 'application/json', '.txt': 'text/plain', '.pmtiles': 'application/octet-stream'}
        self.assertEqual({Path(name).suffix for name in kept}, set(types))
        for name, headers in kept.items():
            self.assertEqual(headers, {'Cache-Control': IMMUTABLE, 'Content-Type': types[Path(name).suffix]}, name)

    def test_an_upload_stopped_after_any_request_keeps_the_live_pointer_and_the_next_run_finishes(self):
        self.tiles = {(14, 9100 + n % 5, 4600 + n // 5): tile(n) for n in range(30)}
        self.promote(self.build('first-release', self.tiles))
        before, live = dict(self.bucket.objects), self.bucket.objects['polku-osm/current.json']
        second = self.build('second-release', self.tiles | {(14, 9100, 4600): b'changed'}, '2026-11-27T00:00:00Z')
        self.bucket.requests = 0
        publish.upload(second)
        whole, total = self.bucket.objects, self.bucket.requests
        self.assertGreater(total, 50)
        for stop in range(total):
            with self.subTest(stop=stop):
                bucket = Bucket()
                self.use(bucket)
                bucket.objects, bucket.stop_after = dict(before), stop
                with self.assertRaisesRegex(RuntimeError, 'stopped'):
                    publish.upload(second)
                self.assertEqual(bucket.objects['polku-osm/current.json'], live)
                named = json.loads(bucket.objects['polku-osm/candidates/current.json'][0])['release']
                self.assertIn(f'polku-osm/releases/{named}/manifest.json', bucket.objects)
                bucket.stop_after = None
                # The operator's next run: a release or a stage that's there is resumed, as docs/OPERATIONS.md says
                with publish.connection(publish.settings()) as files:
                    resume = bool(publish.recovery_candidates(files, 'second-release'))
                publish.upload(second, resume=resume)
                left = {key for key in bucket.objects if '/.upload-' not in key and not key.endswith('.tmp')}
                self.assertEqual(left, set(whole))
                self.assertEqual(bucket.objects['polku-osm/current.json'], live)
                # What the stopped run left in its stage is retention's: it has its upload record
                for key in bucket.objects.keys() - left:
                    if '/.upload-' in key:
                        self.assertIn(key.rpartition('/')[0] + '/_upload.json', bucket.objects)

    def test_a_folder_stopped_on_its_way_has_its_upload_record_and_its_manifest_only_once_it_is_whole(self):
        names = {'LICENSE.txt', '_upload.json', 'manifest.json', 'ways.pmtiles'}
        for stop in range(16):
            bucket = Bucket()
            self.use(bucket)
            for name in names:
                self.store('polku-osm/.upload-x/' + name, name.encode())
            bucket.stop_after = stop
            try:
                with publish.connection(publish.settings()) as files:
                    files.rename('.upload-x', 'releases/x')
            except RuntimeError:
                pass
            old, new = ({key.rpartition('/')[2] for key in bucket.objects if folder in key} for folder in ('.upload-x/', 'releases/x/'))
            with self.subTest(stop=stop, old=old, new=new):
                self.assertTrue(old == names or new == names, 'one of them is whole')
                self.assertTrue(new == names or 'manifest.json' not in new)
                for folder in (old, new):
                    self.assertTrue(not folder or '_upload.json' in folder, 'retention removes only what has its record')
        self.assertEqual((old, new), (set(), names))

    def test_a_listing_of_2500_files_is_read_in_full(self):
        for n in range(2500):
            self.store(f'polku-osm/files/{n:064x}.json', b'{}')
        with publish.connection(publish.settings()) as files:
            self.assertEqual(len(publish.maintenance.shared_files(files)), 2500)
            self.assertEqual(files.nlst(), ['files'])
            self.assertEqual(publish.maintenance.usage(files), 5000)

    def test_a_dropped_connection_reconnects_and_goes_on_and_a_busy_key_is_tried_again(self):
        directory = self.build('first-release', self.tiles)
        sent, real = [], self.bucket.put

        def put(key, *args):
            if key.endswith('.pmtiles') and '/.upload-' in key:
                sent.append(key.rpartition('/')[2])
                if len(sent) == 6:  # boto3's 5 tries on each of the 4 channels, and then on the connection itself
                    self.bucket.answers = [503] * 25
            return real(key, *args)
        with patch.object(self.bucket, 'put', put), patch('time.sleep'), patch.object(r2.R2Files, 'CHANNELS', 4), \
                redirect_stdout(io.StringIO()) as said:
            publish.upload(directory)
        self.assertIn('The connection dropped (R2 answered 503', said.getvalue())
        self.assertEqual(self.bucket.answers, [])
        self.assertLess(len(sent) - len(set(sent)), 5, 'a file moved among the shared files is not sent again')
        self.assertEqual(json.loads(self.bucket.objects['polku-osm/candidates/current.json'][0])['release'], 'first-release')
        self.bucket.answers = [429, 429]  # R2 takes one write a second to a key
        with publish.connection(publish.settings()) as files, patch('time.sleep'):
            files.storbinary('STOR x.json', io.BytesIO(b'{}'))
        self.assertEqual(self.bucket.objects['polku-osm/x.json'][0], b'{}')

    def refuse(self, method, refused):
        """R2 answers 503 to each such request that refused(key, headers) picks, and answers the rest."""
        real = getattr(self.bucket, method)
        return patch.object(self.bucket, method, lambda key, query, headers, body: self.bucket.error(503, 'ServiceUnavailable')
                            if refused(key, headers) else real(key, query, headers, body))

    def test_a_move_r2_keeps_refusing_is_a_drop_too(self):
        said = io.StringIO()  # (refused on every channel, and then on the connection itself, until it counts as dropped)
        with self.refuse('put', lambda key, headers: '/files/' in key and key.endswith('.pmtiles')
                         and 'The connection dropped' not in said.getvalue()), patch('time.sleep'), redirect_stdout(said):
            publish.upload(self.build('first-release', self.tiles))
        self.assertIn('The connection dropped (R2 answered 503', said.getvalue())
        self.assertIn('polku-osm/candidates/current.json', self.bucket.objects)

    def test_an_upload_r2_keeps_refusing_is_a_dropped_connection_whole_or_in_parts(self):
        for size in (10, 20_000_000):
            with self.subTest(size=size), self.refuse('put', lambda key, headers: True), patch('time.sleep'), \
                    self.assertRaisesRegex(publish.Dropped, 'R2 answered 503'), publish.connection(publish.settings()) as files:
                files.storbinary('STOR files/x.rd5', io.BytesIO(bytes(size)))

    def test_a_switched_pointer_counts_though_its_temporary_file_stays(self):
        with self.refuse('delete', lambda key, headers: key.endswith('.tmp') and '/current.' in key), patch('time.sleep'):
            self.promote(self.build('first-release', self.tiles))
        self.assertEqual(json.loads(self.bucket.objects['polku-osm/current.json'][0])['release'], 'first-release')
        self.assertIn('polku-osm/maintenance/r-first-release.json', self.bucket.objects, 'the promotion went on to its end')

    def test_an_error_is_not_retried_as_a_drop_and_names_no_key_or_account(self):
        for answer in (403, EndpointConnectionError(endpoint_url='https://' + 'ab' * 16 + '.r2.cloudflarestorage.com/bucket')):
            def s3(request, **kwargs):
                if isinstance(answer, int):
                    return AWSResponse(request.url, answer, {}, Raw(b'<Error><Code>key-private secret-private</Code></Error>'))
                raise answer
            with self.subTest(answer=answer), patch.object(self.bucket, 's3', s3), patch('time.sleep'), \
                    self.assertRaises(RuntimeError) as raised, publish.connection(publish.settings()) as files:
                files.nlst()
            self.assertEqual(isinstance(raised.exception, publish.Dropped), answer != 403)
            for private in ('key-private', 'secret-private', 'ab' * 16):
                self.assertNotIn(private, str(raised.exception))

    def test_a_missing_path_is_a_missing_file_and_a_folder_just_made_is_a_folder(self):
        with publish.connection(publish.settings()) as files:
            for ask in (files.size, files.kind, lambda path: publish.retrieve(files, path), lambda path: files.rename(path, 'y')):
                with self.assertRaises(FileNotFoundError):
                    ask('x')
            files.mkd('x')
            self.assertEqual(files.kind('x'), 'directory')

    def test_a_file_large_enough_for_parts_arrives_whole_with_its_headers_and_a_resumed_one_is_sent_again(self):
        data = bytes(range(256)) * 80_000  # 20 MB: boto3 sends 8 MiB parts
        with publish.connection(publish.settings()) as files:
            body = io.BytesIO(data)
            body.seek(5000)
            files.storbinary('STOR files/x.rd5', body, rest=5000)
        self.assertEqual(self.bucket.objects['polku-osm/files/x.rd5'],
                         (data, {'Cache-Control': IMMUTABLE, 'Content-Type': 'application/octet-stream'}))

    def test_a_file_too_large_for_one_copy_is_moved_in_parts_with_its_headers(self):
        data = bytes(range(256)) * 170_000  # 43.5 MB, with 5 MiB for 512 and 40 MiB for 4 GiB
        self.bucket.largest_copy = 41 * 1024**2
        self.store('polku-osm/.upload-x/a.pmtiles', data)
        with patch.object(r2, 'COPY_PART', 5 * 1024**2), publish.connection(publish.settings()) as files:
            files.rename('.upload-x/a.pmtiles', 'files/a.pmtiles')
        self.assertEqual(self.bucket.objects, {'polku-osm/files/a.pmtiles': (
            data, {'Cache-Control': IMMUTABLE, 'Content-Type': 'application/octet-stream'})})

    def test_r2_is_used_only_when_the_public_address_is_its_own_and_every_setting_is_there(self):
        for name in ('R2_ACCOUNT_ID', 'R2_BUCKET', 'R2_ACCESS_KEY_ID', 'R2_SECRET_ACCESS_KEY'):
            with self.subTest(missing=name), patch.dict('os.environ', {name: ''}), self.assertRaisesRegex(ValueError, 'Missing R2'):
                publish.settings()
        with patch.dict('os.environ', {'R2_PUBLIC_URL': PUBLIC + '/'}):
            self.assertEqual(publish.settings()[4], PUBLIC)
        for other in ({'OSM_PUBLIC_URL': ''}, {'OSM_PUBLIC_URL': '', 'R2_PUBLIC_URL': ''}, {'OSM_PUBLIC_URL': sftp.PUBLIC}):
            with self.subTest(other=other), patch.dict('os.environ', other), self.assertRaisesRegex(ValueError, 'Missing SFTP'):
                publish.settings()

    def test_the_workflows_host_tests_never_fall_back_to_the_other_host(self):
        step, = (step for _, step in steps('osm-data') if 'publish.py test-host' in step)
        for addresses in ({'OSM_PUBLIC_URL': sftp.PUBLIC, 'R2_PUBLIC_URL': PUBLIC}, {'OSM_PUBLIC_URL': sftp.PUBLIC, 'R2_PUBLIC_URL': ''},
                          {'OSM_PUBLIC_URL': '', 'R2_PUBLIC_URL': PUBLIC}):
            for operation, name in [('test-host', 'OSM_PUBLIC_URL'), ('test-r2', 'R2_PUBLIC_URL')]:
                self.assertEqual(address(step, addresses, operation), addresses[name])

    def test_each_workflow_uses_r2_only_once_r2_products_names_its_product(self):
        """Without the variable every step has the SFTP host's address, as before R2. With a product named, its own steps
        and those that read its copy have R2's, or none where R2_PUBLIC_URL isn't set: never the other host's."""
        everything = json.dumps([*PRODUCTS.values(), 'basemap'])
        for workflow in [path.stem for path in WORKFLOWS.glob('*.yml')]:
            product = PRODUCTS.get(workflow)
            self.assertEqual(sum('OSM_PUBLIC_URL:' in step for _, step in steps(workflow)),
                             (WORKFLOWS / f'{workflow}.yml').read_text().count('OSM_PUBLIC_URL:'), 'no job or workflow sets one for its steps')
            for job, step in steps(workflow):
                if 'OSM_PUBLIC_URL:' not in step or 'publish.py test-host' in step:
                    continue
                stays = product is None or 'install-hosting' in step
                for listed, r2_url, expected in [
                        (None, PUBLIC, sftp.PUBLIC), ('', PUBLIC, sftp.PUBLIC), ('[]', PUBLIC, sftp.PUBLIC), (None, '', sftp.PUBLIC),
                        (json.dumps([name for name in PRODUCTS.values() if name != product]), PUBLIC, sftp.PUBLIC),
                        (json.dumps([product]), PUBLIC, sftp.PUBLIC if stays else PUBLIC),
                        (everything, PUBLIC, sftp.PUBLIC if stays else PUBLIC), (everything, '', sftp.PUBLIC if stays else '')]:
                    with self.subTest(workflow=workflow, step=step.split('\n')[0], listed=listed, r2=r2_url):
                        variables = {'OSM_PUBLIC_URL': sftp.PUBLIC, 'R2_PUBLIC_URL': r2_url, 'R2_PRODUCTS': listed}
                        self.assertEqual(address(step, variables), expected)
                if stays and workflow != 'r2-copy':
                    self.assertNotIn('R2_', step)
                    continue
                with self.subTest(workflow=workflow, step=step.split('\n')[0]):
                    self.assertIn('R2_PUBLIC_URL: ${{ vars.R2_PUBLIC_URL }}', step)
                    login = 'OSM_FTP_PASSWORD' in step or workflow in ('turns-data', 'water-world') and 'OSM_ALLOW_PUBLISH' in step  # (R2 alone)
                    for line in ('R2_BUCKET: ${{ vars.R2_BUCKET }}', *('%s: ${{ secrets.%s }}' % (name, name) for name in (
                            'R2_ACCOUNT_ID', 'R2_ACCESS_KEY_ID', 'R2_SECRET_ACCESS_KEY'))):
                        self.assertEqual(line in step, login, line)
                    self.assertTrue(not login or 'r2-requirements.txt' in job, 'a job that can write to R2 has boto3')

    def test_the_sftp_jobs_run_without_boto3(self):
        code = ("import sys; sys.modules['boto3'] = sys.modules['botocore'] = None\n"
                'from tools.osm_data import publish, routing, mml, search\n'
                'publish.connection(publish.settings()).__enter__()')
        with patch.dict('os.environ', sftp.ENV | {'OSM_FTP_HOST': '256.0.0.1'}):
            run = subprocess.run([sys.executable, '-c', code], cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True)
        self.assertNotIn('boto', run.stderr)
        self.assertIn('RuntimeError', run.stderr, 'it went as far as the SFTP host')

    def test_the_routing_mirror_updates_its_candidate_without_hosting(self):
        host = test_routing.RoutingHost()
        for seed, name in enumerate(('E20_N55.rd5', 'E20_N60.rd5')):
            host.publish_square(name, test_routing.square(seed, test_routing.T0))

        def http(request, **kwargs):
            return (host if request.full_url.startswith(routing.SOURCE) else self.bucket).http(request, **kwargs)
        with patch.object(routing.urllib.request, 'urlopen', http):
            for week in (0, 7):
                now = test_routing.T0 + timedelta(days=week)
                report = routing.mirror(None, week == 0, now, routing.Source(self.bucket.sleep), test_routing.fake_brouter)
                candidate = json.loads(self.bucket.objects['polku-routing/candidates/current.json'][0])
                self.assertEqual((candidate['release'], len(candidate['squares'])), (report['release'], 2))
        self.assertEqual(sorted(key.split('/')[1] for key in self.bucket.objects), ['candidates', 'files', 'files', 'releases'])

    def store(self, key, body):
        headers = {'Cache-Control': IMMUTABLE, 'Content-Type': 'application/json'}
        self.bucket.objects[key] = body, headers
        return headers


if __name__ == '__main__':
    unittest.main()
