"""Opt-in, read-only Confluence Data Center snapshots for fixed ETX jobs."""

import base64
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import time
from urllib.parse import quote, unquote, urlsplit
import zlib

from session_protocol import canonical, digest, require, Rejected, strict_json

KIND = 'confluence_read_page'
PAGE_MAX = 8 * 1024 * 1024
DELTA_MAX = 16 * 1024 * 1024
PART = 192 * 1024
INLINE = 110 * 1024
MEDIA = {'.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png',
         '.gif': 'image/gif', '.svg': 'image/svg+xml'}


def page_id(value):
    return isinstance(value, str) and re.fullmatch(r'[1-9][0-9]{0,17}', value) is not None


def _private(path, limit):
    try:
        require(not any(p.is_symlink() for p in path.parents), 'CONFLUENCE_PRIVATE_PATH')
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
            st = os.fstat(stream.fileno())
            require(stat.S_ISREG(st.st_mode) and st.st_uid == os.geteuid()
                    and stat.S_IMODE(st.st_mode) == 0o600 and st.st_nlink == 1
                    and 0 < st.st_size <= limit, 'CONFLUENCE_PRIVATE_FILE')
            data = stream.read(limit + 1)
            after = os.fstat(stream.fileno())
            require(len(data) == st.st_size == after.st_size and st.st_mtime_ns == after.st_mtime_ns,
                    'CONFLUENCE_PRIVATE_CHANGED')
            return data
    except OSError:
        raise Rejected('CONFLUENCE_PRIVATE_UNAVAILABLE') from None


def policy(install, config):
    folder = Path(install) / '.private'
    path = folder / 'confluence.json'
    require(path.is_file(), 'CONFLUENCE_DISABLED')
    require(not any(folder.is_relative_to(Path(root)) or Path(root).is_relative_to(folder)
                    for root in config['allowed_roots'] + config['write_roots']),
            'CONFLUENCE_PRIVATE_SCOPE')
    try:
        doc = strict_json(_private(path, 65536))
    except Rejected as exc:
        if exc.code.startswith('CONFLUENCE_PRIVATE_'):
            raise
        raise Rejected('CONFLUENCE_POLICY_INVALID') from None
    require(type(doc) is dict and set(doc) == {'base_url', 'page_ids'}, 'CONFLUENCE_POLICY_INVALID')
    url, pages = doc['base_url'], doc['page_ids']
    require(isinstance(url, str) and len(url) <= 512 and re.fullmatch(
        r'https://[A-Za-z0-9][A-Za-z0-9.-]*(?::[1-9][0-9]{0,4})?(?:/[A-Za-z0-9_-]+)*', url)
        and '..' not in url and type(pages) is list and 1 <= len(pages) <= 1000
        and all(page_id(x) for x in pages) and len(set(pages)) == len(pages),
        'CONFLUENCE_POLICY_INVALID')
    return doc


def capability(install, config):
    try:
        return {'version': 2, 'scope': digest(canonical(policy(install, config)))}
    except (Rejected, OSError):
        return None


def authorize(options, install, config):
    doc = policy(install, config)
    require(type(options) is dict and set(options) == {'scope', 'page_id', 'cached_sha256', 'images'}
            and page_id(options['page_id']) and options['page_id'] in doc['page_ids']
            and options['scope'] == digest(canonical(doc)), 'CONFLUENCE_SCOPE_REJECTED')
    cached, images = options['cached_sha256'], options['images']
    require((cached is None or isinstance(cached, str) and re.fullmatch('[0-9a-f]{64}', cached))
            and type(images) is list and len(images) <= 100 and all(
                isinstance(x, str) and re.fullmatch('[A-Za-z0-9_-]{43}', x) for x in images)
            and len(set(images)) == len(images), 'CONFLUENCE_CACHE_OPTIONS')
    return doc['base_url']


class Reader:
    """GET only. No redirect, token in argv, response text or remote error in diagnostics."""
    def __init__(self, install, config, options):
        self.base = authorize(options, install, config)
        self.page = options['page_id']
        self.api = '/rest/api/content/' + self.page
        self.deadline = time.monotonic() + 120
        token = _private(Path(install) / '.private/confluence.pat', 4096).removesuffix(b'\n').removesuffix(b'\r')
        require(re.fullmatch(rb'[!-~]{1,4096}', token), 'CONFLUENCE_TOKEN_FORMAT')
        header = 'Authorization: Bearer ' + token.decode('ascii')
        self.headers = ('header = ' + json.dumps(header) + '\n').encode('ascii')

    def get(self, suffix, limit, mime='application/json'):
        timeout = min(15, int(self.deadline - time.monotonic()))
        require(timeout > 0, 'CONFLUENCE_TIMEOUT')
        command = ['/usr/bin/curl', '--disable', '--config', '-', '--silent', '--proto', '=https',
                   '--globoff', '--max-redirs', '0', '--connect-timeout', '5', '--max-time', str(timeout),
                   '--max-filesize', str(limit), '--request', 'GET', '--write-out',
                   '\n%{http_code} %{content_type}', '--url', self.base + suffix]
        try:
            with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL) as process:
                try:
                    process.stdin.write(self.headers)
                    process.stdin.close()
                    raw = process.stdout.read(limit + 513)
                    require(len(raw) <= limit + 512, 'CONFLUENCE_SIZE_LIMIT')
                    code = process.wait(timeout=2)
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            raise Rejected('CONFLUENCE_GET_FAILED') from None
        require(code == 0, {28: 'CONFLUENCE_TIMEOUT', 63: 'CONFLUENCE_SIZE_LIMIT'}.get(
            code, 'CONFLUENCE_GET_FAILED'))
        data, separator, trailer = raw.rpartition(b'\n')
        status, _, media = trailer.partition(b' ')
        require(separator and len(data) <= limit and re.fullmatch(rb'[1-5][0-9]{2}', status),
                'CONFLUENCE_RESPONSE_INVALID')
        require(status == b'200', 'CONFLUENCE_HTTP_' + status.decode('ascii'))
        require(media.split(b';')[0].strip().lower() == mime.encode('ascii'), 'CONFLUENCE_CONTENT_TYPE')
        if mime != 'application/json':
            return data
        try:
            return json.loads(data)
        except (ValueError, RecursionError):
            raise Rejected('CONFLUENCE_JSON_INVALID') from None

    def snapshot(self):
        return snapshot(self.get(self.api + '?expand=body.storage,version,space', PAGE_MAX), self.page)

    def select(self, titles):
        listing = self.get(self.api + '/child/attachment?limit=100&expand=version,extensions', PAGE_MAX)
        require(isinstance(listing, dict) and isinstance(listing.get('results'), list)
                and not listing.get('_links', {}).get('next') and len(listing['results']) <= 100,
                'CONFLUENCE_ATTACHMENT_LIMIT')
        result = []
        for title in titles:
            matches = [i for i in listing['results'] if i.get('title') == title]
            require(len(matches) == 1, 'CONFLUENCE_IMAGE_NOT_UNIQUE')
            item = matches[0]
            ext = item['extensions']
            size, media = ext['fileSize'], ext['mediaType']
            version = item['version']['number']
            url = item['_links']['download']
            link = urlsplit(url)
            path = '/download/attachments/' + self.page + '/' + title
            require(item['type'] == 'attachment' and item.get('status', 'current') == 'current'
                    and page_id(item['id']) and type(version) is int and version > 0
                    and type(size) is int and 0 < size <= DELTA_MAX
                    and media and MEDIA.get(Path(title).suffix.lower()) == media
                    and url.startswith('/') and not url.startswith('//') and not link.netloc
                    and not link.scheme and not link.fragment and not re.search(r'[\x00-\x20\\]', url)
                    and unquote(link.path) in (path, urlsplit(self.base).path + path),
                    'CONFLUENCE_IMAGE_METADATA_INVALID')
            result.append(dict(title=title, id=item['id'], version=version,
                               media_type=media, file_bytes=size))
        require(len({row['id'] for row in result}) == len(result), 'CONFLUENCE_IMAGE_ID_CONFLICT')
        return result

    def download(self, row):
        # Reconstruct the trusted same-page path. Never follow a link from the response.
        path = '/download/attachments/' + self.page + '/' + quote(row['title'], safe='')
        data = self.get(path + '?version=' + str(row['version']), row['file_bytes'], row['media_type'])
        require(len(data) == row['file_bytes'], 'CONFLUENCE_IMAGE_LENGTH')
        return data


def snapshot(page, page_id):
    """Only the requested current page, with no response headers or user data."""
    try:
        number = page['version']['number']
        when = page['version']['when']
        title = page['title']
        space = page['space']['key']
        body = page['body']['storage']['value']
        if (page['id'] != page_id or page['type'] != 'page' or page['status'] != 'current'
                or type(number) is not int or number < 1 or not isinstance(body, str)
                or not all(isinstance(x, str) and 0 < len(x) <= 1024 for x in (when, title, space))):
            raise ValueError
    except (TypeError, KeyError, ValueError):
        raise Rejected('CONFLUENCE_READ_PAGE_MISMATCH') from None
    return {'id': page_id, 'type': 'page', 'status': 'current', 'title': title,
            'space': {'key': space}, 'version': {'number': number, 'when': when},
            'body': {'storage': {'representation': 'storage', 'value': body}}}


def image_titles(storage):
    """Only ri:attachment inside ac:image. No URL, link or other page lookups."""
    from html.parser import HTMLParser
    if '<ac:image' not in storage.lower():
        return []

    class Images(HTMLParser):
        def __init__(self):
            super().__init__()
            self.active = False
            self.titles = []

        def handle_starttag(self, tag, attrs):
            if tag == 'ac:image':
                if self.active:
                    raise Rejected('CONFLUENCE_IMAGE_NESTED')
                self.active = True
            elif self.active and tag in ('ri:page', 'ri:space', 'ri:content-entity'):
                raise Rejected('CONFLUENCE_IMAGE_CROSS_PAGE')
            elif self.active and tag == 'ri:attachment':
                names = [v for k, v in attrs if k == 'ri:filename']
                if (len(names) != 1 or not names[0] or len(names[0]) > 1024 or names[0] in (".", "..")
                        or re.search(r'[/\\\x00-\x1f\x7f]', names[0])
                        or any(k in ('ri:content-id', 'ri:version', 'ri:space-key', 'ri:content-title')
                               for k, _ in attrs)):
                    raise Rejected('CONFLUENCE_IMAGE_REFERENCE_INVALID')
                if names[0] not in self.titles:
                    self.titles.append(names[0])
                if len(self.titles) > 100:
                    raise Rejected('CONFLUENCE_IMAGE_COUNT_LIMIT')

        def handle_endtag(self, tag):
            if tag == 'ac:image':
                self.active = False

    parser = Images()
    parser.feed(storage)
    parser.close()
    if parser.active:
        raise Rejected('CONFLUENCE_IMAGE_INCOMPLETE')
    return parser.titles


def image_key(page_id, row):
    fields = [page_id] + [row[k] for k in ('id', 'version', 'title', 'media_type', 'file_bytes')]
    return base64.urlsafe_b64encode(bytes.fromhex(digest(canonical(fields)))).decode().rstrip('=')


def task(install, config, options, request_id, output):
    reader = Reader(install, config, options)
    page = reader.snapshot()
    raw = canonical(page)
    require(len(raw) <= PAGE_MAX, 'CONFLUENCE_PAGE_LIMIT')
    titles = image_titles(page['body']['storage']['value'])
    rows = reader.select(titles) if titles else []
    require(len(raw) + sum(row['file_bytes'] for row in rows) <= DELTA_MAX, 'CONFLUENCE_SNAPSHOT_LIMIT')
    meta = dict(request_id=request_id, page_id=reader.page, options_sha256=digest(canonical(options)),
                sha256=digest(raw), version=page['version']['number'])
    delta = dict(meta, images=[])
    needed = 0
    if options['cached_sha256'] != meta['sha256']:
        delta['page_zlib'] = base64.b64encode(zlib.compress(raw, 3)).decode('ascii')
        needed += len(raw)
    for row in rows:
        item = dict(row)
        if image_key(reader.page, row) not in options['images']:
            data = reader.download(row)
            item.update(sha256=digest(data), data=base64.b64encode(data).decode('ascii'))
            needed += len(data)
        delta['images'].append(item)
    if titles:
        require(reader.snapshot() == page and reader.select(titles) == rows, 'CONFLUENCE_SNAPSHOT_CHANGED')
    wire = json.dumps(delta, sort_keys=True, ensure_ascii=True, separators=(',', ':')).encode('ascii')
    require(len(wire) <= DELTA_MAX, 'CONFLUENCE_DELTA_LIMIT')
    result = dict(meta, kind=KIND, result='PASS', transfer_bytes=needed, delta_bytes=len(wire),
                  delta_sha256=digest(wire))
    if len(wire) <= INLINE:
        result['inline_delta'] = delta
    else:
        # Only the final task receipt makes these chunks available for retrieval.
        for offset in range(0, len(wire), PART):
            with (output / ('page-%08d.part' % offset)).open('xb') as stream:
                stream.write(wire[offset:offset + PART])
    return result
