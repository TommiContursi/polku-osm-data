#!/usr/bin/env python3
"""Copies a product's folder from the SFTP host to R2, until R2 holds the same shared files, releases, publication
records and pointers. A stopped copy is run again and goes on; a later one sends only what's new."""

import argparse
import hashlib
import io
from itertools import chain
import json
import os
from pathlib import Path
import re
import sys
import tempfile

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.osm_data import maintenance, publish, routing
from tools.osm_data.publish import require

PRODUCTS = ('osm', 'routing', 'mml', 'terrain', 'search', 'digiroad', 'lipas', 'forest', 'water')  # as R2_PRODUCTS names them
POINTERS = ('candidates/current.json', 'current.json')  # written last, in this order
RECORD = re.compile(r'releases/[^/]+/(_upload|manifest)\.json|maintenance/[pr]-[^/]+\.json')
BATCH = 256  # files a set of channels copies: after a channel's error only the rest of its batch goes one by one


def state(source):
    """The host's pointers, and {path: bytes} of its other files."""
    pointers = {path: read(source, path) for path in POINTERS}
    for path, raw in pointers.items():
        require(raw is not None, 'The host has no ' + path)
    return pointers, listing(source)


def listing(files):
    """{path: bytes} of the folder's shared files, releases and publication records."""
    result, root = maintenance.shared_files(files), maintenance.children(files)
    bases = ['releases/' + name for name in maintenance.children(files, 'releases')] if 'releases' in root else []
    for base in bases + ['maintenance'] * ('maintenance' in root):
        result |= {f'{base}/{name}': size for name, (kind, size) in files.attributes(base).items() if kind == 'file'}
    return result


def named_files(folder, raw):
    """A release's manifest, and the files it names itself."""
    if folder == 'polku-routing':
        manifest = routing.validate(json.loads(raw))
        return manifest, [f for square in manifest['squares'] for f in (square, square.get('change')) if f]
    manifest = publish.validate(json.loads(raw))
    return manifest, manifest['files']


def read(files, path):
    """A small file's bytes, or None where there is none: a promotion removes records while the copy runs."""
    try:
        return publish.retrieve(files, path)
    except FileNotFoundError:
        return None


def send_missing(source, target, folder, pointers, there):
    """Every file of the host's listing that R2 lacks, each checked by its SHA-256 before it's sent, so whatever R2 holds
    is whole. Returns the paths R2 then has from the host: a release's files that no manifest names aren't copied."""
    paths = [path for path in there if RECORD.fullmatch(path)]
    records = {path: raw for path, raw in zip(paths, publish.at_once(source, paths, read)) if raw is not None}
    # (a shared file's name is its SHA-256, or an index page's the start of it)
    digests = {path: path.removeprefix(publish.SHARED + '/').split('.')[0] for path in there if path.startswith(publish.SHARED + '/')}
    for path, raw in records.items():
        if path.startswith('maintenance/'):
            receipt = json.loads(raw)
            manifest = records.get(f"releases/{receipt['release']}/manifest.json")
            require(manifest is None or hashlib.sha256(manifest).hexdigest() == receipt['manifest_sha256'],
                    f"Damaged on the host: {receipt['release']}'s manifest differs from its receipt")
        elif path.endswith('/manifest.json'):
            manifest, entries = named_files(folder, raw)
            own = {publish.place(manifest['release'], f): f['sha256'] for f in entries if 'url' not in f}
            digests |= {place: digest for place, digest in own.items() if place in there}
    # A candidate has no receipt yet, and routing has none: its pointer says what the manifest is
    for pointer, raw in pointers.items():
        named = json.loads(raw)
        manifest = records.get(f"releases/{named['release']}/manifest.json")
        whole = folder == 'polku-routing' or pointer != 'current.json'  # the pointer is the manifest's own bytes
        require(manifest is None or (manifest == raw if whole else publish.current(json.loads(manifest)) == named),
                f"Damaged on the host: {pointer} differs from {named['release']}'s manifest")

    def send(channel, path):
        sha = hashlib.sha256()
        with tempfile.TemporaryFile() as body:
            def take(chunk):
                sha.update(chunk)
                body.write(chunk)
            channel.retrbinary('RETR ' + path, take)
            require(len(digests[path]) in (publish.PAGE_NAME, 64) and sha.hexdigest().startswith(digests[path]),
                    'Damaged on the host: ' + path)
            body.seek(0)
            target.storbinary('STOR ' + path, body)
    have = listing(target)
    missing = [path for path in digests if have.get(path) != there[path]]
    print(f'Send {len(missing)} of {len(digests)} files, {sum(there[path] for path in missing)} bytes; R2 holds the rest', flush=True)
    for start in range(0, len(missing), BATCH):
        publish.at_once(source, missing[start:start + BATCH], send)
    # The releases' records, each one's manifest last, then those in maintenance/
    for path in sorted(records, key=lambda path: (path.startswith('maintenance/'), path)):
        if read(target, path) != records[path]:
            target.storbinary('STOR ' + path, io.BytesIO(records[path]))
    return digests.keys() | records.keys()


def require_whole(target, folder, pointer, raw, held):
    """The pointer's release is on R2 with every file it names, its indexes' too."""
    path = f"releases/{json.loads(raw)['release']}/manifest.json"
    require(path in held, f'{pointer} needs {path}, which the host or R2 lacks')
    manifest, entries = named_files(folder, publish.retrieve(target, path))
    # (the indexes are read once they're found to be there)
    for entry in chain(entries, () if folder == 'polku-routing' else publish.hosted_named(target, manifest)):
        path = publish.place(manifest['release'], entry)
        require(held.get(path) == entry['bytes'], f'{pointer} needs {path}, which the host or R2 lacks')


def copy_once(folder):
    # The SFTP host inside: its connection knows its own drop, and the other one passes a drop on
    with publish.connection(publish.settings(True)) as target, publish.connection(publish.settings(False)) as source:
        for files in (target, source):
            files.cwd('../' + folder)
        found, before = state(source), None
        while found != before:  # a promotion can switch the pointer meanwhile: Polku's jobs don't wait for this one
            copied = send_missing(source, target, folder, *found)
            before, found = found, state(source)
        pointers, have = found[0], listing(target)
        held = {path: size for path, size in have.items() if path in copied}
        for path, raw in pointers.items():
            require_whole(target, folder, path, raw, held)
        for path, raw in pointers.items():
            if read(target, path) != raw:
                publish.replace_pointer(target, raw, path)
        # What the host has removed goes too, or weeks of copies would pass the product's budget. Releases first, their
        # manifests last, then the shared files, so a stopped run leaves no release without its files
        gone = have.keys() - held.keys()
        shared = {path for path in gone if path.startswith(publish.SHARED + '/')}
        for path in sorted(gone - shared, key=lambda path: path.endswith('/manifest.json')):
            target.remove(path)
        publish.at_once(target, shared, lambda channel, path: channel.remove(path))
        print(f"{folder} on R2: {len(held)} files, live {json.loads(pointers['current.json'])['release']}; {len(gone)} removed", flush=True)


def copy(folder):
    require(os.environ.get('OSM_ALLOW_PUBLISH') == 'true', 'Publication requires approved OSM_ALLOW_PUBLISH=true')
    product = folder.removeprefix('polku-')
    require(product in PRODUCTS and folder != product, 'No such product folder: ' + folder)
    # Its updates go to R2 then, and the SFTP host's older pointer would replace theirs. (GitHub's contains() ignores case)
    require(product not in json.loads((os.environ.get('R2_PRODUCTS') or '[]').lower()), f'{product} is already on R2 (R2_PRODUCTS)')
    publish.reconnecting(lambda attempt: copy_once(folder))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', help='such as polku-digiroad')
    args = parser.parse_args()
    try:
        copy(args.folder)
    except Exception as error:
        parser.exit(1, f'copy failed: {error}\n')


if __name__ == '__main__':
    main()
