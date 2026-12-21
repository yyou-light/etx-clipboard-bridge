"""Restore a verified Confluence delta without interpreting storage as browser HTML."""

import base64
from html import escape
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import uuid
import zlib

import etx_cli as etx
from confluence import (DELTA_MAX, PAGE_MAX, PART, MEDIA, image_key, image_titles,
                        page_id, snapshot)


class OfflineBody(HTMLParser):
    """Render ordinary text, tables and verified local images. Never copy active markup."""
    tags = frozenset('p div h1 h2 h3 h4 h5 h6 ol li ul pre code strong em i b u s blockquote '
                     'table thead tbody tr td th sub sup'.split())

    def __init__(self, images):
        super().__init__()
        self.images = images
        self.parts = []
        self.hidden = 0
        self.image = False

    def handle_starttag(self, tag, attrs):
        if tag in ('ac:parameter', 'script', 'style'):
            self.hidden += 1
        if self.hidden:
            return
        if tag == 'ac:image':
            self.image = True
        elif tag == 'ri:attachment' and self.image:
            name = dict(attrs).get('ri:filename')
            if name in self.images:
                self.parts.append(f'<img src="{escape(self.images[name])}" alt="{escape(name)}">')
        elif tag == 'br':
            self.parts.append('<br>')
        elif tag == 'time':
            self.parts.append(escape(dict(attrs).get('datetime') or ''))
        elif tag in self.tags:
            kept = ''.join(f' {k}="{v}"' for k, v in attrs if tag in ('td', 'th') and k in
                           ('rowspan', 'colspan') and re.fullmatch(r'[1-9][0-9]{0,2}', v or ''))
            self.parts.append(f'<{tag}{kept}>')

    def handle_endtag(self, tag):
        if tag in ('ac:parameter', 'script', 'style'):
            self.hidden = max(0, self.hidden - 1)
        elif tag == 'ac:image':
            self.image = False
        elif tag in self.tags and not self.hidden:
            self.parts.append(f'</{tag}>')

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(escape(data))

    def unknown_decl(self, data):
        if data.startswith('CDATA[') and not self.hidden:
            self.parts.append('<pre>' + escape(data[6:]) + '</pre>')


def preview(client, page, images):
    paths = {r['title']: '../../confluence/images/' + blob(client.root, r).name for r in images}
    body = OfflineBody(paths)
    body.feed(page['body']['storage']['value'])
    body.close()
    title = escape(page['title'])
    markup = f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src 'self' file:; style-src 'unsafe-inline'">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{title}</title>
<style>body{{max-width:1150px;margin:3rem auto;padding:0 2rem;color:#17324a;font:16px/1.65 'Segoe UI',sans-serif}}
header{{border-bottom:3px solid #007f79;margin-bottom:2rem}}small{{color:#436070}}
table{{display:block;overflow:auto;border-collapse:collapse;font-size:14px;margin:1rem 0}}
td,th{{padding:.4rem .75rem;border:1px solid #c8d6df;vertical-align:top}}th{{background:#e7f3f4}}
td p,th p{{margin:0}}img{{max-width:100%;height:auto}}pre{{white-space:pre-wrap;overflow-wrap:anywhere}}
h1,h2,h3{{line-height:1.3}}h2{{color:#006d69}}</style>
<header><small>{escape(page['space']['key'])} · v{page['version']['number']} · {len(images)} 张内嵌图片 · 离线预览</small>
<h1>{title}</h1></header><main>{''.join(body.parts)}</main></html>"""
    path = etx.under(client.project.result / 'index.html', client.project.result)
    etx.save_bytes(path, markup.encode('utf-8'))
    return str(path)


def blob(root, row):
    suffix = Path(row['title']).suffix.lower()
    etx.check(suffix in MEDIA and MEDIA[suffix] == row['media_type'] and
              re.fullmatch('[a-f0-9]{64}', row['sha256']), 'CONFLUENCE_IMAGE_TYPE')
    return etx.under(root / '.work/x11/confluence/images' / (row['sha256'] + suffix), root)


def image_file(root, row):
    path = blob(root, row)
    etx.check(path.is_file() and 0 < path.stat().st_size == row['file_bytes'] <= DELTA_MAX,
              'CONFLUENCE_IMAGE_LENGTH')
    etx.check(etx.sha(path.read_bytes()) == row['sha256'], 'CONFLUENCE_IMAGE_HASH')
    return path


def verified_images(root, page_id, snapshot, manifest_sha, strict=False):
    if not manifest_sha:
        return {}
    path = etx.under(snapshot.with_name('images.json'), root)
    etx.check(path.stat().st_size <= 1024 * 1024, 'CONFLUENCE_MANIFEST_LIMIT')
    raw = path.read_bytes()
    etx.check(etx.sha(raw) == manifest_sha, 'CONFLUENCE_MANIFEST_HASH')
    manifest = json.loads(raw)
    etx.check(manifest['page_id'] == page_id and manifest['request_id'] == snapshot.parent.name
              and len(manifest['images']) <= 100, 'CONFLUENCE_MANIFEST_ID')
    result = {}
    for row in manifest['images']:
        try:
            image_file(root, row)
            result[image_key(page_id, row)] = row
        except (OSError, etx.Failure):
            if strict:
                raise
    return result


def _parts(client, meta):
    """Each chunk is bound to a finished read job and the exact delta SHA."""
    project = client.project
    size, digest = meta['delta_bytes'], meta['delta_sha256']
    chunks = {}
    missing = []

    def validate(part, offset):
        raw = part['data'].encode('ascii')
        etx.check((part['request_id'], part['offset'], part['total'], part['delta_sha256']) ==
                  (client.id, offset, size, digest) and len(raw) == min(size - offset, PART)
                  and etx.sha(raw) == part['sha256'], 'CONFLUENCE_PART_MISMATCH')
        chunks[offset] = raw

    def checkpoint(offset):
        return etx.under(project.result / ('image-part-%08d.json' % offset), project.result)

    for offset in range(0, size, PART):
        path = checkpoint(offset)
        if path.exists():
            try:
                etx.check(path.stat().st_size <= PART * 3, 'CONFLUENCE_CHECKPOINT_SIZE')
                validate(etx.read_json(path), offset)
                continue
            except (etx.Failure, ValueError, TypeError, KeyError, AttributeError):
                pass  # Re-fetch only the damaged checkpoint under the original job.
        missing.append(offset)
    for start in range(0, len(missing), 5):
        offsets = missing[start:start+5]
        batch = [{'op': 'task_result', 'args': {'request_id': client.id,
                  'confluence_part': offset, 'delta_sha256': digest}} for offset in offsets]
        results = project.rpc_batch(batch, 'images-' + uuid.uuid4().hex)['items']
        etx.check(len(results) == len(offsets), 'CONFLUENCE_BATCH_LENGTH')
        for offset, item in zip(offsets, results):
            if item.get('ok'):
                validate(item['result'], offset)
                etx.save(checkpoint(offset), item['result'])
        etx.check(all(i in chunks for i in offsets), 'CONFLUENCE_PART_PENDING')
    return b''.join(chunks[k] for k in sorted(chunks))


def receive_delta(client, meta):
    size, digest = meta['delta_bytes'], meta['delta_sha256']
    etx.check(type(size) is int and 0 < size <= DELTA_MAX
              and re.fullmatch('[a-f0-9]{64}', digest), 'CONFLUENCE_DELTA_LIMIT')
    if 'inline_delta' in meta:
        raw = json.dumps(meta['inline_delta'], ensure_ascii=True, sort_keys=True,
                         separators=(',', ':')).encode('ascii')
    else:
        client.update(state='delta_pending', delta_meta=meta)
        raw = _parts(client, meta)
    etx.check(len(raw) == size and etx.sha(raw) == digest, 'CONFLUENCE_DELTA_HASH')
    delta = json.loads(raw)
    etx.check(delta['sha256'] == meta['sha256'] and delta['version'] == meta['version'],
              'CONFLUENCE_DELTA_VERSION')
    restore(client, delta, meta['transfer_bytes'])


def restore(client, delta, expected_bytes):
    record = client.record
    options = record['options']
    etx.check(delta['request_id'] == client.id and delta['page_id'] == client.page and
              delta['options_sha256'] == etx.sha(etx.json_bytes(options)), 'CONFLUENCE_DELTA_ID')
    cached = 'page_zlib' not in delta
    if cached:
        etx.check(delta['sha256'] == options['cached_sha256'], 'CONFLUENCE_BODY_CACHE_INVALID')
        raw = client.cached_page(record['previous_id'], delta['sha256'])
    else:
        decoder = zlib.decompressobj()
        raw = decoder.decompress(base64.b64decode(delta['page_zlib'], validate=True), PAGE_MAX + 1)
        etx.check(decoder.eof and not decoder.unused_data, 'CONFLUENCE_PAGE_ENCODING')
    etx.check(len(raw) <= PAGE_MAX and etx.sha(raw) == delta['sha256'], 'CONFLUENCE_BODY_HASH')
    page = snapshot(json.loads(raw), client.page)
    etx.check(etx.json_bytes(page) == raw, 'CONFLUENCE_SNAPSHOT_INVALID')
    rows = delta['images']
    names = image_titles(page['body']['storage']['value'])
    etx.check(page['version']['number'] == delta['version'] and len(rows) == len(names)
              and [r['title'] for r in rows] == names and len({r['id'] for r in rows}) == len(rows),
              'CONFLUENCE_IMAGE_REFERENCES_CHANGED')
    required = 0 if cached else len(raw)
    previous = record.get('known_images', {})
    verified = []
    hits = 0
    for source in rows:
        row = {k: source[k] for k in ('id', 'title', 'media_type', 'version', 'file_bytes')}
        etx.check(page_id(row['id']) and row['media_type'].lower().startswith('image/')
                  and type(row['version']) is int and row['version'] > 0 and type(row['file_bytes']) is int
                  and 0 < row['file_bytes'] <= DELTA_MAX, 'CONFLUENCE_IMAGE_FIELDS')
        key = image_key(client.page, row)
        if 'data' in source:
            data = base64.b64decode(source['data'], validate=True)
            row['sha256'] = etx.sha(data)
            etx.check(row['sha256'] == source['sha256'] and len(data) == row['file_bytes'],
                      'CONFLUENCE_IMAGE_INVALID')
            path = blob(client.root, row)
            path.parent.mkdir(parents=True, exist_ok=True)
            etx.save_bytes(path, data)
            required += len(data)
        else:
            etx.check(key in previous and key in options['images'], 'CONFLUENCE_IMAGE_CACHE_MISSING')
            row['sha256'] = previous[key]
            hits += 1
        row['local'] = str(image_file(client.root, row))
        verified.append(row)
    etx.check(required == expected_bytes, 'CONFLUENCE_TRANSFER_SIZE')
    manifest = etx.under(client.project.result / 'images.json', client.project.result)
    document = dict(page_id=client.page, request_id=client.id, version=delta['version'],
                    page_sha256=delta['sha256'], images=verified)
    etx.save(manifest, document)
    digest = etx.sha(etx.json_bytes(document))
    etx.check(etx.sha(manifest.read_bytes()) == digest, 'CONFLUENCE_MANIFEST_HASH')
    client.update(image_count=len(rows), image_cache_hits=hits, image_manifest=str(manifest),
                  preview=preview(client, page, verified),
                  image_manifest_sha256=digest, transfer_bytes=required, data_transport="x11")
    client.complete(raw, cached, page['version']['number'])
