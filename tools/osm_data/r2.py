"""Cloudflare R2 with SFTPFiles' methods (publish.py), so that the publisher's steps are the same on either host."""

from contextlib import contextmanager
import posixpath

from tools.osm_data import maintenance

HOST = '.r2.cloudflarestorage.com'  # after the account's ID
COPY_PART = 512 * 1024**2  # a file of 8 parts (4 GiB) or more is copied in parts: one request copies at most 5 GB
TYPES = {'.json': 'application/json', '.txt': 'text/plain'}


def headers(key):
    """An object's type and caching by its name, which R2 keeps with it. A pointer, and a live file that's written over,
    stays at the edge for a minute."""
    return {'ContentType': TYPES.get(posixpath.splitext(key)[1], 'application/octet-stream'),
            'CacheControl': 'public, max-age=0, s-maxage=60' if posixpath.basename(key) == 'current.json' or posixpath.basename(key).startswith('live-')
            else 'public, max-age=31536000, immutable'}


@contextmanager
def plain_errors(path):
    """boto3's errors as the ones the publisher expects of SFTP: a missing file, a dropped connection (also when R2 is
    too busy), or an OSError. Without botocore's own text, which can name the account."""
    from botocore import exceptions
    try:
        yield
    except exceptions.ClientError as error:
        status = error.response['ResponseMetadata']['HTTPStatusCode']
        kind = FileNotFoundError if status == 404 else ConnectionError if status == 429 or status >= 500 else OSError
        raise kind(f"R2 answered {status} ({error.response['Error'].get('Code')}): {path}") from None
    except (exceptions.HTTPClientError, exceptions.ConnectionError, exceptions.IncompleteReadError) as error:
        raise ConnectionError(f'R2 connection failed ({type(error).__name__}): {path}') from None


class R2Files:
    """A bucket has keys, not folders: a path is its key, and a folder is there while a key is under it."""
    CHANNELS = 32  # files at once: over 4 each took about a second, 4 hours for the OSM data's 14,209 on 2026-12-21

    def __init__(self, client, bucket, path='/', made=None):
        self.client, self.bucket, self.path = client, bucket, path
        self.made = set() if made is None else made  # folders made on this connection, though nothing is in them yet

    def key(self, path):
        return posixpath.normpath(posixpath.join(self.path, path)).lstrip('/')

    def cwd(self, path):
        self.path = '/' + self.key(path)

    def pages(self, path, **options):
        key = self.key(path)
        prefix = key and key + '/'
        with plain_errors(path):
            for page in self.client.get_paginator('list_objects_v2').paginate(Bucket=self.bucket, Prefix=prefix, **options):
                yield len(prefix), page

    def attributes(self, path='.'):
        """{name: (kind, size)} for a folder."""
        result = {}
        for start, page in self.pages(path, Delimiter='/'):
            result |= {entry['Key'][start:]: ('file', entry['Size']) for entry in page.get('Contents', [])}
            result |= {entry['Prefix'][start:-1]: ('directory', 0) for entry in page.get('CommonPrefixes', [])}
        return result

    def nlst(self, path='.'):
        return list(self.attributes(path))

    def mkd(self, path):
        self.made.add(self.key(path))

    def rmd(self, path):
        self.made.discard(self.key(path))

    def size(self, path):
        with plain_errors(path):
            return self.client.head_object(Bucket=self.bucket, Key=self.key(path))['ContentLength']

    def kind(self, path):
        try:
            self.size(path)
            return 'file'
        except FileNotFoundError:
            if self.key(path) in self.made or any(page.get('Contents') for _, page in self.pages(path, PaginationConfig={'PageSize': 1})):
                return 'directory'
            raise

    def remove(self, path):
        with plain_errors(path):
            self.client.delete_object(Bucket=self.bucket, Key=self.key(path))

    def storbinary(self, command, body, rest=None):
        path = command.removeprefix('STOR ')
        if rest is not None:
            body.seek(0)  # R2 has no partial objects to go on from
        print(f'Upload {path}', flush=True)
        with plain_errors(path):
            self.client.upload_fileobj(body, self.bucket, self.key(path), ExtraArgs=headers(self.key(path)))

    def retrbinary(self, command, callback):
        path = command.removeprefix('RETR ')
        with plain_errors(path):
            for chunk in self.client.get_object(Bucket=self.bucket, Key=self.key(path))['Body'].iter_chunks(1024 * 1024):
                callback(chunk)

    def copy(self, old, new):
        from boto3.s3.transfer import TransferConfig
        with plain_errors(old):
            self.client.copy({'Bucket': self.bucket, 'Key': self.key(old)}, self.bucket, self.key(new),
                             ExtraArgs={'MetadataDirective': 'REPLACE'} | headers(self.key(new)),
                             Config=TransferConfig(multipart_threshold=8 * COPY_PART, multipart_chunksize=COPY_PART))

    def rename(self, old, new):
        """Copied with the new name's headers, then deleted. A folder: every file is copied before any is deleted. Its
        manifest is copied last, so a release with one is whole; its upload record is copied first and deleted last, so
        retention can remove what a stopped move leaves in either place."""
        try:
            self.copy(old, new)
        except FileNotFoundError:
            names = sorted(self.nlst(old), key=lambda name: (name == 'manifest.json', name != maintenance.UPLOAD))
            if not names:
                raise
            for name in names:
                self.copy(f'{old}/{name}', f'{new}/{name}')
            for name in reversed(names):
                self.remove(f'{old}/{name}')
        else:
            self.remove(old)

    def replace(self, old, new):
        """A pointer is switched once it's copied, so a temporary file that can't be deleted doesn't stop the run."""
        self.copy(old, new)
        try:
            self.remove(old)
        except OSError as error:
            print(f'Left {old} behind: {error}', flush=True)

    def channel(self):
        """For at_once(): a boto3 client is safe to share between threads, so only the folder is its own."""
        return R2Files(self.client, self.bucket, self.path, self.made)

    def close_channel(self):
        pass

    def closed(self):
        return False  # each request stands alone, and a lost one is a ConnectionError

    def close(self):
        self.client.close()


def connect(host, key_id, secret, bucket):
    import boto3  # only where R2 is used: the other jobs install SFTP's packages alone
    from botocore.config import Config
    # Checksums only where S3 needs them: the publisher reads every file back and hashes it
    config = Config(request_checksum_calculation='when_required', response_checksum_validation='when_required',
                    max_pool_connections=R2Files.CHANNELS)
    return R2Files(boto3.client('s3', endpoint_url='https://' + host, region_name='auto', aws_access_key_id=key_id,
                                aws_secret_access_key=secret, config=config), bucket)
