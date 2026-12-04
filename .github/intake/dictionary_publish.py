"""Protected, maintainer-triggered publication of merged dictionary submissions.

All release writers must share the workflow concurrency lock xh-release-publisher.
Issue workflows cannot invoke this publisher. The latest manifest is fetched at
publication time; package references are pinned to their original release.
"""
from copy import deepcopy
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import re
import tempfile
from urllib.parse import quote, unquote, urlencode, urlparse
from urllib.request import Request, build_opener
import zipfile

import dictionary_intake as intake

protocol = intake.protocol
REPO = intake.REPO
MAX_SHARED = 64 * 1024 * 1024


def release_url(tag, name):
    return 'https://github.com/' + REPO + '/releases/download/' + quote(tag, safe='') + '/' + quote(name, safe='')


def pinned_url(value, tag):
    if not isinstance(value, str):
        raise ValueError('Invalid package reference')
    if re.fullmatch(r'[A-Za-z0-9_.-]+', value) and value not in ('.', '..'):
        return release_url(tag, value)
    parsed = urlparse(value)
    prefix = '/' + REPO + '/releases/download/'
    decoded = unquote(parsed.path)
    tail = decoded[len(prefix):].split('/') if decoded.startswith(prefix) else []
    if (parsed.scheme != 'https' or parsed.netloc != 'github.com'
            or not parsed.path.startswith(prefix) or parsed.query or parsed.fragment
            or len(tail) != 2 or any(not part or part in ('.', '..') or '\\' in part for part in tail)):
        raise ValueError('Package reference is not an immutable release in this repository')
    return value


def pinned_manifest(manifest, release):
    result = deepcopy(manifest)
    if (result.get('schema') != 1 or not isinstance(result.get('plugins'), list)
            or not result.get('manager') or not result.get('source') or not result.get('shared')):
        raise ValueError('Latest manifest is incomplete; no release will be published')
    for item in result['plugins'] + [result[key] for key in ('manager', 'source', 'shared')]:
        if not re.fullmatch('[0-9a-f]{64}', item.get('sha256', '')):
            raise ValueError('Latest manifest has an invalid package checksum')
        item['url'] = pinned_url(item.get('url'), release['tag_name'])
    return result


def read_published(release, tmp):
    asset = next((item for item in release.get('assets', []) if item['name'] == 'manifest.json'), None)
    if not asset:
        raise ValueError('Latest release has no manifest.json')
    manifest_path = Path(tmp) / 'manifest.json'
    intake.safe_download(pinned_url(asset['browser_download_url'], release['tag_name']), manifest_path, 2 * 1024 * 1024)
    raw = manifest_path.read_bytes()
    if asset.get('digest') and asset['digest'] != 'sha256:' + protocol.sha(raw):
        raise ValueError('Latest manifest asset checksum mismatch')
    manifest = pinned_manifest(json.loads(raw), release)
    shared_path = Path(tmp) / 'shared.zip'
    intake.safe_download(manifest['shared']['url'], shared_path, MAX_SHARED)
    if protocol.sha(shared_path.read_bytes()) != manifest['shared']['sha256']:
        raise ValueError('Latest shared archive checksum mismatch')
    with zipfile.ZipFile(shared_path) as archive:
        infos = archive.infolist()
        names = [info.filename for info in infos]
        if (len(names) != len(set(names)) or not {'User.csv', 'LongText.csv'} <= set(names)
                or set(names) - {'User.csv', 'LongText.csv', 'README.md', 'curation-report.json'}
                or sum(info.file_size for info in infos) > MAX_SHARED
                or any(info.flag_bits & 1 or (info.external_attr >> 16) & 0o170000 == 0o120000
                       or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED) for info in infos)):
            raise ValueError('Latest shared archive layout is invalid')
        baseline = {name: protocol.read_rows(archive.read(name), maximum=intake.MAX_BASELINE_ROWS)
                    for name in ('User.csv', 'LongText.csv')}
    return manifest, baseline


def merge_submissions(root, baseline, allowlist):
    """Published choices win, including over older local/bootstrap choices."""
    rows = baseline['User.csv'] + baseline['LongText.csv']
    kinds = {protocol.identity(row): name for name in ('User.csv', 'LongText.csv') for row in baseline[name]}
    summary = {'added': 0, 'duplicates': 0, 'conflicts': 0, 'excluded': 0, 'submissions': 0}
    local = intake.load_baseline(root)
    for name in ('User.csv', 'LongText.csv'):
        rows, report = protocol.merge_rows(rows, local[name], allowlist)
        for row in local[name]:
            kinds.setdefault(protocol.identity(row), name)
        summary['added'] += report['added']
        summary['conflicts'] += len(report['conflicts'])
    for record in intake.submission_records(root, allowlist):
        summary['submissions'] += 1
        submitted = record['terms'] + record['long_texts']
        rows, report = protocol.merge_rows(rows, submitted, allowlist)
        for name, field in (('User.csv', 'terms'), ('LongText.csv', 'long_texts')):
            for row in record[field]:
                kinds.setdefault(protocol.identity(row), name)
        summary['added'] += report['added']
        summary['duplicates'] += report['duplicates']
        summary['conflicts'] += len(report['conflicts'])
        summary['excluded'] += sum(report['excluded'].values())
    output = {name: [row for row in rows if kinds[protocol.identity(row)] == name]
              for name in ('User.csv', 'LongText.csv')}
    return output, summary


def next_version(current, now=None):
    parts = str(current).split('.')
    if not 3 <= len(parts) <= 4 or any(not part.isdigit() for part in parts):
        raise ValueError('Current shared version cannot be incremented safely')
    today = (now or datetime.now(timezone.utc)).date()
    day = (today.year, today.month, today.day)
    prior = tuple(int(part) for part in parts[:3])
    serial = (int(parts[3]) if len(parts) == 4 else 0) + 1 if day <= prior else 1
    day = max(day, prior)
    return '.'.join(str(part) for part in (*day, serial))


def shared_archive(rows, summary, version):
    files = {name: protocol.encode_rows(rows[name]) for name in ('User.csv', 'LongText.csv')}
    files['curation-report.json'] = protocol.canonical({'schema': 1, 'version': version,
        'terms': len(rows['User.csv']), 'long_texts': len(rows['LongText.csv']),
        'source': 'maintainer-reviewed engine dictionary contributions', 'intake': summary})
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name in sorted(files):
            info = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, files[name])
    return stream.getvalue()


def upload(release, name, payload):
    base = release['upload_url'].split('{')[0]
    parsed = urlparse(base)
    if (parsed.scheme != 'https' or parsed.netloc != 'uploads.github.com'
            or parsed.path != '/repos/' + REPO + '/releases/' + str(release['id']) + '/assets'):
        raise ValueError('Untrusted release upload URL')
    assets = intake.api('repos/' + REPO + '/releases/' + str(release['id']) + '/assets?per_page=100')
    expected = 'sha256:' + protocol.sha(payload)
    existing = next((item for item in assets if item['name'] == name), None)
    if existing:
        if existing.get('digest') != expected:
            raise ValueError('Existing release asset differs; nothing will be overwritten')
        return
    request = Request(base + '?' + urlencode({'name': name}), data=payload, method='POST', headers={
        'Authorization': 'Bearer ' + os.environ['GH_TOKEN'], 'User-Agent': 'XH-Dictionary-Publisher',
        'Content-Type': 'application/octet-stream'})
    with build_opener(intake.NoRedirect()).open(request, timeout=90) as response:
        asset = json.load(response)
    if asset.get('digest') != expected:
        raise ValueError('Uploaded release asset checksum mismatch')


def publish(root):
    if (os.environ.get('XH_DICTIONARY_PUBLISH_ENABLED') != 'true'
            or os.environ.get('XH_RELEASE_LOCK_CONFIRMED') != 'true'):
        raise ValueError('Maintainer must enable protected publication and the common release lock')
    route = 'repos/' + REPO + '/releases'
    latest = intake.api(route + '/latest')
    with tempfile.TemporaryDirectory(prefix='xh-shared-release-') as tmp:
        manifest, baseline = read_published(latest, tmp)
    allowlist = intake.load_allowlist(root)
    rows, summary = merge_submissions(root, baseline, allowlist)
    if summary['added'] == 0:
        return {'published': False, 'reason': 'no_new_translations', 'report': summary}
    version = next_version(manifest['shared']['version'])
    archive = shared_archive(rows, summary, version)
    checksum = protocol.sha(archive)
    tag = 'shared-v' + version + '-r' + str(latest['id']) + '-' + checksum[:12]
    archive_name = 'XHShared-' + version + '.zip'
    manifest['shared'] = {'version': version, 'url': release_url(tag, archive_name), 'sha256': checksum,
                          'terms': len(rows['User.csv']), 'long_texts': len(rows['LongText.csv'])}
    release = intake.maybe(route + '/tags/' + tag)
    if release and not release.get('draft'):
        # A completed run is immutable. Do not re-promote an older shared release.
        return {'published': True, 'duplicate': True, 'url': release['html_url'], 'report': summary}
    if not release:
        release = intake.api(route, 'POST', {'tag_name': tag, 'name': '共享词库 ' + version,
            'body': '共享词条与长文本去重更新。插件、管理器与源码仍使用原发布包。',
            'draft': True, 'prerelease': False, 'make_latest': 'false'})
    payload = protocol.canonical(manifest) + b'\n'
    upload(release, archive_name, archive)
    upload(release, 'manifest.json', payload)
    upload(release, 'SHA256SUMS.txt', (checksum + '  ' + archive_name + '\n'
        + protocol.sha(payload) + '  manifest.json\n').encode('ascii'))
    # Any newer manager/plugin release invalidates our snapshot. The draft stays
    # private and a retry will preserve the newer package URLs and hashes.
    if intake.api(route + '/latest')['id'] != latest['id']:
        raise ValueError('Latest release changed while preparing shared data; retry without publishing this draft')
    release = intake.api(route + '/' + str(release['id']), 'PATCH',
                         {'draft': False, 'prerelease': False, 'make_latest': 'true'})
    return {'published': True, 'duplicate': False, 'url': release['html_url'], 'report': summary}


if __name__ == '__main__':
    if os.environ.get('GITHUB_REPOSITORY') != REPO:
        raise ValueError('Unexpected repository')
    print(json.dumps(publish(Path.cwd()), ensure_ascii=False))
