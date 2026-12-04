"""Data-only dictionary intake. Issue authors never receive repository credentials.

Deploy this file and dictionary_share.py in .github/intake on the trusted default
branch. A validated contribution becomes an immutable PR, not an executable job
or an immediate modification of the public download manifest.
"""
import base64
import json
import os
from pathlib import Path
import re
import tempfile
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlparse, urljoin
from urllib.request import Request, HTTPRedirectHandler, build_opener
import zipfile

try:
    import dictionary_share as protocol
except ImportError:  # Local development; deployed intake always has a sibling copy.
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] /
                         'output/XHNodeChinese/Content/Python/xh_node_chinese'))
    import dictionary_share as protocol

REPO = 'Yck0701/XHNodeChinese-new'
PREFIX = '[词库投稿]'
BASELINE = 'catalog/shared-dictionaries'
SUBMISSIONS = 'catalog/dictionary-submissions'
ALLOWLIST = 'catalog/dictionary-sources.json'
MAX_BASELINE_ROWS = 250000
MAX_RESPONSE = 16 * 1024 * 1024


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def api(path, method='GET', data=None):
    if not path.startswith('repos/' + REPO + '/'):
        raise ValueError('Unexpected repository API route')
    headers = {'Accept': 'application/vnd.github+json',
               'User-Agent': 'XH-Dictionary-Intake',
               'Authorization': 'Bearer ' + os.environ['GH_TOKEN']}
    if data is not None:
        headers['Content-Type'] = 'application/json'
    request = Request('https://api.github.com/' + path, method=method,
                      headers=headers,
                      data=None if data is None else protocol.canonical(data))
    with build_opener(NoRedirect()).open(request, timeout=45) as response:
        raw = response.read(MAX_RESPONSE + 1)
    if len(raw) > MAX_RESPONSE:
        raise ValueError('GitHub API response exceeds the limit')
    return json.loads(raw) if raw else None


def maybe(path):
    try:
        return api(path)
    except HTTPError as error:
        if error.code == 404:
            return None
        raise


def safe_download(url, dest, limit):
    """No authenticated request, local/network host, arbitrary redirect or overwrite."""
    opener = build_opener(NoRedirect())
    for _ in range(7):
        parsed = urlparse(url)
        host = parsed.hostname or ''
        if (parsed.scheme != 'https' or parsed.username or parsed.password
                or parsed.port not in (None, 443)
                or (host not in ('github.com', 'objects.githubusercontent.com',
                                 'release-assets.githubusercontent.com')
                    and not re.fullmatch(r'github-production-user-asset-[a-z0-9-]+\.s3\.amazonaws\.com', host))):
            raise ValueError('Untrusted download origin')
        try:
            response = opener.open(Request(url, headers={'User-Agent': 'XH-Dictionary-Intake'}), timeout=45)
        except HTTPError as error:
            if error.code in (301, 302, 303, 307, 308):
                redirect = error.headers['Location']
                error.close()
                url = urljoin(url, redirect)
                continue
            raise
        total = 0
        with response, Path(dest).open('xb') as target:
            while True:
                chunk = response.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > limit:
                    raise ValueError('Download exceeds the limit')
                target.write(chunk)
        return
    raise ValueError('Too many redirects')


def attachment(body):
    if not isinstance(body, str) or len(body) > 65536:
        raise ValueError('Invalid issue body')
    # A checked, standalone line is intentional publication consent. An unchecked
    # example or a quote of the line does not count.
    expression = re.escape(protocol.CONSENT).replace(r'\[x\]', r'\[[xX]\]')
    if not re.search(r'^' + expression + r'\s*$', body, re.M):
        raise ValueError('Explicit publication consent is required')
    hashes = re.findall(r'<!-- XH-DICTIONARY-SHA256:([0-9a-f]{64}) -->', body)
    urls = re.findall(r'https://github\.com/user-attachments/files/[0-9]+/[A-Za-z0-9_.-]+\.zip(?=[\s)\]>]|$)', body)
    if len(hashes) != 1 or len(set(urls)) != 1:
        raise ValueError('Exactly one checksum and one GitHub ZIP attachment are required')
    return urls[0], hashes[0]


def load_allowlist(root):
    data = json.loads((Path(root) / ALLOWLIST).read_text(encoding='utf-8'))
    if (not isinstance(data, dict) or data.get('schema') != 1
            or set(data) != {'schema', 'sources', 'scoped_identities'}):
        raise ValueError('Invalid engine source allowlist')
    for field in ('sources', 'scoped_identities'):
        if (not isinstance(data[field], list) or len(data[field]) > 1000000
                or any(not isinstance(v, str) or not re.fullmatch('[0-9a-f]{64}', v) for v in data[field])):
            raise ValueError('Invalid engine source hashes')
        data[field] = set(data[field])
    return protocol.compiled_allowlist(data)


def load_baseline(root):
    output = {}
    for name in ('User.csv', 'LongText.csv'):
        path = Path(root) / BASELINE / name
        output[name] = protocol.read_rows(path.read_bytes(), maximum=MAX_BASELINE_ROWS) if path.exists() else []
    return output


def submission_records(root, allowlist):
    records = []
    for path in sorted((Path(root) / SUBMISSIONS).glob('*.json')):
        if path.is_symlink() or path.stat().st_size > protocol.MAX_EXPANDED:
            raise ValueError('Invalid stored contribution')
        record = json.loads(path.read_text(encoding='utf-8'))
        validate_record(record, allowlist)
        records.append(record)
    records.sort(key=lambda r: (r['issue'], r['submission_id']))
    return records


def validate_record(record, allowlist):
    try:
        valid_id = (isinstance(record, dict) and isinstance(record.get('submission_id'), str)
                    and str(protocol.uuid.UUID(record['submission_id'])) == record['submission_id'])
    except (ValueError, TypeError, AttributeError):
        valid_id = False
    if (not isinstance(record, dict)
            or set(record) != {'schema', 'submission_id', 'issue', 'archive_sha256', 'terms', 'long_texts'}
            or type(record['schema']) is not int or record['schema'] != 1 or not valid_id
            or type(record['issue']) is not int or record['issue'] < 1
            or not isinstance(record['archive_sha256'], str)
            or not re.fullmatch('[0-9a-f]{64}', record['archive_sha256'])
            or not isinstance(record['terms'], list) or not isinstance(record['long_texts'], list)
            or not 0 < len(record['terms']) + len(record['long_texts']) <= protocol.MAX_ROWS):
        raise ValueError('Invalid stored contribution fields')
    seen = set()
    for row in record['terms'] + record['long_texts']:
        if protocol.rejected_reason(row) or not protocol.allowed(row, allowlist):
            raise ValueError('Stored contribution contains an unverified translation')
        key = protocol.identity(row)
        if key in seen:
            raise ValueError('Duplicate stored contribution identity')
        seen.add(key)


def existing_rows(root, allowlist):
    baseline = load_baseline(root)
    rows = baseline['User.csv'] + baseline['LongText.csv']
    for record in submission_records(root, allowlist):
        rows, _ = protocol.merge_rows(rows, record['terms'] + record['long_texts'], allowlist)
    return rows


def prepare_record(path, root, issue_number, archive_sha256):
    allowlist = load_allowlist(root)
    rows, meta, kinds = protocol.validate_bundle(path, allowlist)
    prior_path = Path(root) / SUBMISSIONS / (meta['submission_id'] + '.json')
    if prior_path.exists():
        previous = json.loads(prior_path.read_text(encoding='utf-8'))
        validate_record(previous, allowlist)
        if previous['archive_sha256'] != archive_sha256:
            raise ValueError('A merged submission ID cannot be reused for another archive')
    known = existing_rows(root, allowlist)
    merged, report = protocol.merge_rows(known, rows, allowlist)
    prior = {protocol.identity(row) for row in known}
    added = [row for row in merged if protocol.identity(row) not in prior]
    if not added:
        return None, report
    record = {'schema': 1, 'submission_id': meta['submission_id'],
              'issue': issue_number, 'archive_sha256': archive_sha256,
              'terms': [row for row in added if kinds[protocol.identity(row)] == 'Terms.csv'],
              'long_texts': [row for row in added if kinds[protocol.identity(row)] == 'LongText.csv']}
    validate_record(record, allowlist)
    return record, report


def open_pull(record, report, default_branch):
    """Create one immutable submission commit/PR. Never overwrite a stale branch."""
    suffix = str(record['issue']) + '-' + record['archive_sha256'][:12]
    branch = 'dictionary-intake/' + suffix
    filename = SUBMISSIONS + '/' + record['submission_id'] + '.json'
    payload = protocol.canonical(record) + b'\n'
    route = 'repos/' + REPO + '/'
    refpath = route + 'git/ref/heads/' + branch
    ref = maybe(refpath)
    if ref:
        saved = maybe(route + 'contents/' + filename + '?' + urlencode({'ref': branch}))
        if not saved or base64.b64decode(saved['content'], validate=False) != payload:
            raise ValueError('Existing submission branch differs; maintainer review required')
    else:
        base = api(route + 'git/ref/heads/' + quote(default_branch, safe='/'))['object']['sha']
        parent = api(route + 'git/commits/' + base)
        blob = api(route + 'git/blobs', 'POST', {'encoding': 'base64', 'content': base64.b64encode(payload).decode('ascii')})
        tree = api(route + 'git/trees', 'POST', {'base_tree': parent['tree']['sha'], 'tree': [
            {'path': filename, 'mode': '100644', 'type': 'blob', 'sha': blob['sha']}]})
        commit = api(route + 'git/commits', 'POST', {'message': 'Review dictionary contribution #' + str(record['issue']),
            'tree': tree['sha'], 'parents': [base]})
        api(route + 'git/refs', 'POST', {'ref': 'refs/heads/' + branch, 'sha': commit['sha']})
    pulls = api(route + 'pulls?' + urlencode({'state': 'all', 'head': REPO.split('/')[0] + ':' + branch, 'per_page': 100}))
    if pulls:
        return pulls[0]['html_url']
    text = ('本投稿已通过数据格式、引擎来源白名单和隐私字段检查。\n\n'
            '新增 ' + str(report['added']) + ' 条，同译文重复 ' + str(report['duplicates'])
            + ' 条，冲突 ' + str(len(report['conflicts'])) + ' 条。冲突不覆盖现有共享译文。\n\n'
            '来源：#' + str(record['issue']) + '\n\n'
            '本 PR 仅包含审核后的数据。合并后运行 Publish shared dictionaries，生成共享词库更新。')
    pull = api(route + 'pulls', 'POST', {'title': '共享词库投稿 #' + str(record['issue']), 'body': text,
                                        'head': branch, 'base': default_branch, 'maintainer_can_modify': False})
    return pull['html_url']


def comment(number, text):
    prefix = '<!-- xh-dictionary-intake -->\n'
    route = 'repos/' + REPO + '/issues/' + str(number) + '/comments'
    previous = api(route + '?per_page=100')
    own = next((entry for entry in previous if entry.get('user', {}).get('login') == 'github-actions[bot]'
                and entry.get('body', '').startswith(prefix)), None)
    if own:
        api('repos/' + REPO + '/issues/comments/' + str(own['id']), 'PATCH', {'body': prefix + text})
    else:
        api(route, 'POST', {'body': prefix + text})


def main():
    event = json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_text(encoding='utf-8'))
    issue = event.get('issue') or {}
    if issue.get('pull_request') or not issue.get('title', '').startswith(PREFIX):
        return
    if event.get('repository', {}).get('full_name') != REPO:
        raise ValueError('Unexpected repository')
    number = issue['number']
    if type(number) is not int or number < 1:
        raise ValueError('Invalid issue number')
    try:
        url, checksum = attachment(issue.get('body') or '')
        with tempfile.TemporaryDirectory(prefix='xh-dictionary-intake-') as tmp:
            bundle = Path(tmp) / 'dictionary.zip'
            safe_download(url, bundle, protocol.MAX_ARCHIVE)
            if protocol.sha(bundle.read_bytes()) != checksum:
                raise ValueError('Attachment checksum mismatch')
            record, report = prepare_record(bundle, Path.cwd(), number, checksum)
        if not record:
            text = ('检查完成：没有可新增的共享词条。同译文重复 ' + str(report['duplicates'])
                    + ' 条，冲突 ' + str(len(report['conflicts'])) + ' 条。已有共享译文已保留。')
        else:
            review = Path('.github/intake-output')
            review.mkdir(parents=True, exist_ok=True)
            (review / 'dictionary-review.json').write_bytes(protocol.canonical(record))
            (review / 'dictionary-report.json').write_bytes(protocol.canonical(report))
            try:
                url = open_pull(record, report, event['repository']['default_branch'])
            except HTTPError as error:
                if error.code in (403, 422, 429):
                    comment(number, '词库已通过数据校验，但机器人暂时无法创建投稿 PR，尚未并入共享词库。'
                                    '请维护者检查 Actions 的“允许创建拉取请求”权限、分支规则或限流状态。'
                                    '本次运行保留了审核数据附件，维护者也可手工接入。')
                raise
            text = ('已校验并去重，新增 ' + str(report['added']) + ' 条，等待维护者审核。\n\n'
                    '[查看词库投稿](' + url + ')\n\n审核合并并发布后，用户可通过管理器更新共享词库。')
        comment(number, text)
    except (ValueError, KeyError, TypeError, UnicodeError, zipfile.BadZipFile):
        comment(number, '词库投稿未通过校验。请重新生成投稿包，保留校验标记，只上传一个 ZIP，'
                        '并在确认有权公开分享后勾选同意。不会修改你本机的个人词库。')
        raise ValueError('Dictionary contribution validation failed') from None


if __name__ == '__main__':
    main()
