#!/usr/bin/env python3
"""Turn files for Polku's routing server, made from each routing release (polku-routing) with the engine in
tools/turns_engine, compared with BRouter's own routes, packed, and kept on R2 in polku-turns."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import urllib.request

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.osm_data import maintenance, publish, routing
from tools.osm_data.publish import require

ROOT = Path(__file__).resolve().parents[2]
ENGINE = ROOT / 'tools' / 'turns_engine'
FOLDER = 'polku-turns'
WAITS = (0, 30, 120)  # seconds before each try of a download
BUDGET = 12 * 1024**3  # two releases while one replaces the other, 2.9 GB each
HEAP = {'build': '-Xmx10g', 'check': '-Xmx256m', 'brouter': '-Xmx12g', 'compare': '-Xmx12g'}  # of the runner's 16 GB; check as on the server


def engine_sha256(folder=ENGINE):
    """The engine, the route styles, the region and the test routes as one: another makes a release's files again."""
    files = [f for f in sorted(folder.rglob('*')) if f.is_file()]
    return hashlib.sha256(''.join(f'{publish.digest_file(f)}  {f.relative_to(folder)}\n' for f in files).encode()).hexdigest()


def squares(region):
    """The 5° squares of a region: its 1° parts' edges, west, south, east, north."""
    west, south, east, north = map(int, region.split(','))
    return [f"{'E' if lon >= 0 else 'W'}{abs(lon)}_{'N' if lat >= 0 else 'S'}{abs(lat)}.rd5"
            for lon in range(west // 5 * 5, east + 1, 5) for lat in range(south // 5 * 5, north + 1, 5)]


def routing_release(name='candidates/current.json'):
    return routing.validate(json.loads(publish.get(f'{routing.public_folder()}/{name}')))


def store():
    return publish.product_url(publish.public_url(os.environ.get('R2_PUBLIC_URL', '')), FOLDER)


def wanted():
    """The routing candidate's release, while it has no turn files from this engine."""
    release = routing_release()['release']
    made = publish.found(f'{store()}/releases/{release}/current.json')
    return None if made and json.loads(made)['engine']['sha256'] == engine_sha256() else release


def download(url, target, entry):
    for wait in WAITS:
        time.sleep(wait)
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'}), timeout=60) as answer, \
                    open(target, 'wb') as body:
                shutil.copyfileobj(answer, body, 1 << 20)
            require(target.stat().st_size == entry['bytes'] and publish.digest_file(target) == entry['sha256'], 'Download differs: ' + entry['path'])
            return
        except (OSError, ValueError) as error:
            failure = error
            print(f"{entry['path']}: {error}", flush=True)
    raise RuntimeError(f"No whole {entry['path']}: {failure}")


def run(steps, name, command, **options):
    """Runs a step and records its time and its largest memory."""
    started = time.monotonic()
    process = subprocess.Popen(list(map(str, command)), **options)
    output = process.stdout.read() if process.stdout else b''
    _, status, usage = os.wait4(process.pid, 0)
    process.returncode = os.waitstatus_to_exitcode(status)
    steps[name] = {'seconds': round(time.monotonic() - started), 'peak_mb': round(usage.ru_maxrss / 1024)}  # (KiB on Linux)
    print(name, json.dumps(steps[name]), output.decode(), flush=True)
    require(process.returncode == 0, f'{name} failed ({process.returncode})')
    return output


def build(jar, engine, work, region, pairs):
    """The release's files in work/release, packed, with their manifest, only once none of the routes is dearer than BRouter's."""
    require(engine.is_file() and not any(engine.resolve().is_relative_to(root.resolve()) for root in (ROOT, work)),
            'Use a temporary engine outside the checkout and build folders')
    source = routing_release()
    release, entries = source['release'], {s['path']: s for s in source['squares']}
    for folder in ('segments', 'files', 'release'):
        (work / folder).mkdir(parents=True)
    for name in squares(region):
        require(name in entries, f'The routing release has no {name}')
        download(f"{routing.public_folder()}/{publish.place(release, entries[name])}", work / 'segments' / name, entries[name])
    steps, free = {}, [shutil.disk_usage(work).free]
    profiles, styles, pairs = ENGINE / 'profiles', ENGINE / 'styles', ENGINE / pairs
    made = [region, release, profiles, styles, work / 'files']

    def turns(command):
        # BRouter's own search comes from its own jar, so that's first then
        jars = [jar, engine] if command == 'brouter' else [engine, jar]
        return ['java', HEAP[command], '-cp', os.pathsep.join(map(str, jars)), 'polku.prepared.TurnFiles', command]
    run(steps, 'build', [*turns('build'), *made, work / 'segments'])
    run(steps, 'check', [*turns('check'), *made])
    run(steps, 'brouter', [*turns('brouter'), region, work / 'segments', profiles, styles, pairs, work / 'costs'])
    compared = json.loads(run(steps, 'compare', [*turns('compare'), *made, work / 'segments', pairs, work / 'costs'], stdout=subprocess.PIPE))
    files = [{'path': f.name, 'bytes': f.stat().st_size, 'sha256': publish.digest_file(f)} for f in sorted((work / 'files').glob('*.bin'))]
    require(len(files) == 1 + len(styles.read_text().split()), 'A file for the shape and for each style')
    free.append(shutil.disk_usage(work).free)
    run(steps, 'pack', ['xz', '-T0', '-6', '--keep', *(work / 'files' / f['path'] for f in files)])
    free.append(shutil.disk_usage(work).free)
    for f in files:
        packed = work / 'files' / (f['path'] + '.xz')
        entry = {'path': packed.name, 'bytes': packed.stat().st_size, 'sha256': publish.digest_file(packed)}
        packed.rename(work / 'release' / packed.name)
        f['packed'] = {k: v for k, v in publish.share(entry).items() if k != 'path'}
    manifest = {'schema': 1, 'release': release, 'built_at': routing.stamp(datetime.now(timezone.utc)),
                'engine': {'brouter': '1.7.10', 'sha256': engine_sha256()}, 'attribution': source['attribution'], 'region': region,
                'styles': styles.read_text().split(), 'compared': compared, 'files': files}
    (work / 'release' / 'manifest.json').write_text(json.dumps(manifest, sort_keys=True, separators=(',', ':')))
    report = {'release': release, 'compared': compared, 'steps': steps, 'bytes': sum(f['bytes'] for f in files),
              'packed_bytes': sum(f['packed']['bytes'] for f in files), 'disk_gb': round((free[0] - min(free)) / 1e9, 1)}
    summary = json.dumps(report, indent=1)
    print(summary, flush=True)
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as out:
            out.write(f'### Turn files\n\n```json\n{summary}\n```\n')
    return manifest


def packed(manifest):
    """A manifest's files as they lie in the store: {path: entry}."""
    result = {}
    for f in manifest['files']:
        entry = {'path': f['path'] + '.xz'} | f['packed']
        result[publish.place(manifest['release'], entry)] = entry
    return result


def upload(ftp, folder):
    """Every file read back whole before the release's manifest names it. The server asks for its own release's."""
    raw = (folder / 'manifest.json').read_bytes()
    manifest = json.loads(raw)
    release, have = manifest['release'], maintenance.shared_files(ftp)
    require(publish.NAME.fullmatch(release) and manifest['compared']['dearer'] == 0, 'Not a checked release')
    files = packed(manifest)
    for entry in files.values():
        local = folder / entry['path']
        require(local.stat().st_size == entry['bytes'] and publish.digest_file(local) == entry['sha256'], 'Built file differs: ' + entry['path'])
    require(sum(have.values()) + sum(e['bytes'] for path, e in files.items() if path not in have) <= BUDGET, 'Turn file storage budget exceeded (12 GiB)')
    for path, entry in files.items():
        if have.get(path) != entry['bytes']:
            with open(folder / entry['path'], 'rb') as body:
                ftp.storbinary('STOR ' + path, body)
        publish.verify_file(ftp, path, entry)
    pointer = f'releases/{release}/current.json'
    publish.replace_pointer(ftp, raw, pointer)
    publish.settle(f'{store()}/{pointer}', raw, publish.SETTLE)
    for path, entry in files.items():
        publish.get(f'{store()}/{path}', (0, 100, entry['bytes']), True)
    print(f'Turn files of {release}: {len(files)} files', flush=True)


def prune(ftp):
    """Keeps the live routing release's files and the candidate's; while the live one has none, the newest older ones too."""
    live, candidate = routing_release('current.json')['release'], routing_release()['release']
    there = maintenance.children(ftp, 'releases')
    whole = {r for r in there if 'current.json' in maintenance.children(ftp, f'releases/{r}')}
    keep = {live, candidate} & whole
    if live not in keep:
        keep |= set(sorted(r for r in whole if r < live)[-1:])
    named = {path for r in keep for path in packed(json.loads(publish.retrieve(ftp, f'releases/{r}/current.json')))}
    for release in sorted(set(there) - keep):
        for name in maintenance.children(ftp, f'releases/{release}'):
            ftp.remove(f'releases/{release}/{name}')
        print('Removed the turn files of', release, flush=True)
    for path in sorted(maintenance.shared_files(ftp).keys() - named):
        ftp.remove(path)
    print('Kept:', ', '.join(sorted(keep)) or 'none', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('wanted', help='the routing candidate that has no turn files from this engine yet')
    making = commands.add_parser('build')
    making.add_argument('work', type=Path, help='a new folder')
    making.add_argument('--jar', type=Path, required=True, help="BRouter 1.7.10's brouter-1.7.10-all.jar")
    making.add_argument('--engine', type=Path, required=True, help='temporary turn generator')
    making.add_argument('--region', default=(ENGINE / 'region').read_text().strip())
    making.add_argument('--pairs', default='pairs.tsv')
    sending = commands.add_parser('publish', help="upload a built release, if there is one, and remove the ones no longer needed")
    sending.add_argument('release', type=Path, nargs='?')
    args = parser.parse_args()
    try:
        if args.command == 'wanted':
            print(wanted() or '')
        elif args.command == 'build':
            build(args.jar, args.engine, args.work, args.region, args.pairs)
        else:
            require(os.environ.get('OSM_ALLOW_PUBLISH') == 'true', 'Publication requires approved OSM_ALLOW_PUBLISH=true')
            with publish.connection(publish.settings(to_r2=True)) as ftp:
                ftp.cwd('/' + FOLDER)
                if args.release:
                    upload(ftp, args.release)
                prune(ftp)
    except Exception as error:
        parser.exit(1, f'{args.command} failed: {error}\n')


if __name__ == '__main__':
    main()
