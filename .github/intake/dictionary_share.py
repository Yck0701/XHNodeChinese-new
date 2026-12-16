"""Data-only personal translation contributions and shared-dictionary merging.

This module also runs in the public repository's intake workflow. Nothing in a
contribution is imported, evaluated, or executed. ``prepare`` is the only part
which depends on the editor plugin and it never makes a network request.
"""
import csv
from collections import Counter
import hashlib
import io
import json
from pathlib import Path
import re
import unicodedata
from urllib.parse import urlencode
import uuid
import zipfile

REPO = 'Yck0701/XHNodeChinese-new'
FIELDS = ('Source', 'Translation', 'Namespace', 'Key', 'Category')
SCOPES = FIELDS[2:]
MAX_ARCHIVE = 8 * 1024 * 1024
MAX_EXPANDED = 16 * 1024 * 1024
MAX_ROWS = 20000
MAX_TEXT = 32000
MEMBERS = {'submission.json', 'Terms.csv', 'LongText.csv'}
CONSENT = '- [x] 我确认有权公开分享本次词库译文，并同意接入公共共享词库。'
TRUSTED_DICTIONARIES = ('Base.csv', 'UI.csv', 'Graph.csv', 'Descriptions.csv',
                        'Shared.csv', 'SharedLongText.csv')
SOURCE_INDEX = Path(__file__).with_name('dictionary-sources.json')


def canonical(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


def sha(data):
    return hashlib.sha256(data).hexdigest()


def normalized(value):
    return unicodedata.normalize('NFC', value.replace('\r\n', '\n').replace('\r', '\n')).strip()


def identity(row):
    # Case and internal whitespace can be meaningful in technical identifiers.
    return tuple(normalized(row.get(key, '')) for key in ('Source', *SCOPES))


def placeholders(value):
    braces = re.findall(r'(?<!\{)\{[A-Za-z_0-9]+\}(?!\})', value)
    printf = []
    pattern = r'(?<!%)%(?:\d+\$)?[-+ #0]*(?:\d+|\*)?(?:\.(?:\d+|\*))?(?:ll|[hlL])?[diuoxXfFeEgGaAcsp]'
    for match in re.finditer(pattern, value):
        offset = match.start()
        if (offset and value[offset - 1].isdigit()
                and re.match(r'\s+[A-Za-z]{2,}\b', value[offset + 1:])):
            continue
        printf.append(match.group())
    return Counter(braces + printf)


def long_text(source):
    return len(source) >= 100 and len(re.findall('[A-Za-z]+', source)) >= 12


def rejected_reason(row):
    if not isinstance(row, dict) or set(row) - set(FIELDS):
        return 'invalid_fields'
    if any(not isinstance(row.get(k, ''), str) for k in FIELDS):
        return 'invalid_fields'
    source, translated = row.get('Source', ''), row.get('Translation', '')
    if not source.strip() or not translated.strip():
        return 'empty'
    if max(len(source), len(translated)) > MAX_TEXT or any(len(row.get(k, '')) > 1024 for k in SCOPES):
        return 'too_long'
    joined = '\n'.join(row.get(k, '') for k in FIELDS)
    if any(ord(c) < 32 and c not in '\r\n\t' for c in joined):
        return 'control_character'
    # Chinese characters count as Unicode word characters. Restrict only
    # the boundary to ASCII so adjacent paths and credentials remain visible.
    if (re.search(r'(?i)(?:(?a:\b)[A-Z]:[\\/]|\\\\[^\\\s]+\\|/(?:Game|Users|home|private|tmp)(?:/|(?a:\b)))', joined)
            or re.search(r'(?a:\b)(?:NS|NE|MI|M|BP|T|SM|SK|FX|DA|DT|MPC|MF|Lvl)_[\w\u3400-\u9fff]+', joined)):
        return 'project_or_personal_path'
    if (re.search(r'(?i)(?a:\b)(?:sk-|ak-|ghp_|github_pat_)[A-Za-z0-9_-]{12,}', joined)
            or re.search(r'(?i)(?:api[_ -]?key|access[_ -]?token|password)\s*[:=]\s*[^\s,;]{6,}', joined)
            or re.search(r'(?i)(?a:\b)Bearer\s+[A-Za-z0-9._-]{12,}', joined)
            or re.search(r'-----BEGIN [A-Z ]*PRIVATE KEY-----', joined)
            or re.search(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}', joined)):
        return 'possible_private_data'
    if row.get('Category', '') not in ('', 'Niagara', 'Material', 'Blueprint'):
        return 'unsupported_scope'
    if not re.search('[A-Za-z]{2}', source) or not re.search('[\u3400-\u9fff]', translated):
        return 'not_translation'
    if placeholders(source) != placeholders(translated):
        return 'placeholder_mismatch'
    # Preserve resource/property paths and all explicit numbers in shared prose.
    for token in re.findall(r'/(?:[A-Za-z0-9_]+/)+[A-Za-z0-9_.]+|\b[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+\b', source):
        if token not in translated:
            return 'identifier_mismatch'
    numbers = re.findall(r'(?<![\w])\d+(?:\.\d+)?(?![\w])', source)
    for number in set(numbers):
        if len(re.findall(r'(?<![\d.])' + re.escape(number) + r'(?![\d.])', translated)) < numbers.count(number):
            return 'number_mismatch'
    return None


def encode_rows(rows):
    stream = io.StringIO(newline='')
    writer = csv.writer(stream, quoting=csv.QUOTE_ALL)
    writer.writerow(FIELDS)
    for row in rows:
        writer.writerow([row.get(k, '') for k in FIELDS])
    return stream.getvalue().encode('utf-8-sig')


def read_rows(payload, maximum=MAX_ROWS):
    if not isinstance(payload, bytes) or len(payload) > MAX_EXPANDED:
        raise ValueError('词库文件大小无效。')
    try:
        stream = io.StringIO(payload.decode('utf-8-sig'), newline='')
        reader = csv.reader(stream, strict=True)
        header = next(reader, None)
        if header not in (list(FIELDS), ['Key', 'Value']):
            raise ValueError('词库列名无效。')
        output = []
        for values in reader:
            if not values:
                continue
            if len(values) != len(header) or len(output) >= maximum:
                raise ValueError('词库行数或列数无效。')
            row = dict(zip(FIELDS if len(header) == 5 else FIELDS[:2], values))
            output.append({k: row.get(k, '') for k in FIELDS})
    except (UnicodeError, csv.Error) as error:
        raise ValueError('词库必须是有效的 UTF-8 CSV。') from error
    return output


def make_allowlist(catalogue=(), shared=()):
    sources, scopes = set(), set()
    for item in catalogue:
        row = {name: str(item.get(name.lower(), item.get(name, '')) or '') for name in FIELDS}
        if not row['Source']:
            continue
        sources.add(sha(normalized(row['Source']).encode('utf-8')))
        scopes.add(sha(canonical(identity(row))))
    for row in shared:
        if not row.get('Source'):
            continue
        sources.add(sha(normalized(row['Source']).encode('utf-8')))
        scopes.add(sha(canonical(identity(row))))
    return {'schema': 1, 'sources': sorted(sources), 'scoped_identities': sorted(scopes)}


def allowed(row, allowlist):
    if allowlist.get('schema') != 1:
        raise ValueError('引擎来源白名单无效。')
    source_ids = allowlist['sources']
    scoped_ids = allowlist['scoped_identities']
    if sha(normalized(row['Source']).encode('utf-8')) not in source_ids:
        return False
    return not any(row.get(k) for k in SCOPES) or sha(canonical(identity(row))) in scoped_ids


def compiled_allowlist(allowlist):
    """Validate trusted configuration once, then use constant-time lookups."""
    if not isinstance(allowlist, dict) or type(allowlist.get('schema')) is not int or allowlist['schema'] != 1:
        raise ValueError('引擎来源白名单无效。')
    result = {'schema': 1}
    for name in ('sources', 'scoped_identities'):
        values = allowlist.get(name)
        if (not isinstance(values, (list, tuple, set, frozenset))
                or any(not isinstance(v, str) or not re.fullmatch('[0-9a-f]{64}', v) for v in values)):
            raise ValueError('引擎来源白名单无效。')
        result[name] = set(values)
    return result


def load_source_index():
    """The release ships the intake's exact hashes, independent of project assets."""
    try:
        if SOURCE_INDEX.stat().st_size > 32 * 1024 * 1024:
            raise ValueError
        data = json.loads(SOURCE_INDEX.read_bytes())
        if (not isinstance(data, dict) or set(data) != {'schema', 'sources', 'scoped_identities'}
                or not data.get('sources')):
            raise ValueError
        return compiled_allowlist(data)
    except (OSError, ValueError) as error:
        raise ValueError('共享词库来源索引缺失或损坏，请重新安装完整插件后再试。') from error


def merge_rows(existing, submitted, allowlist, pending=None):
    """Existing shared choices always win; duplicates never cause rewrites."""
    allowlist = compiled_allowlist(allowlist)
    result, known = [], {}
    for row in existing:
        key = identity(row)
        if key not in known:
            known[key] = row
            result.append(dict(row))
    report = {'submitted': len(submitted), 'added': 0, 'duplicates': 0, 'conflicts': [], 'excluded': {}}
    excluded = Counter()
    for original in submitted:
        reason = rejected_reason(original)
        if reason:
            excluded[reason] += 1
            continue
        row = {k: original.get(k, '') for k in FIELDS}
        key = identity(row)
        prior = known.get(key)
        if prior:
            if normalized(prior['Translation']) == normalized(row['Translation']):
                report['duplicates'] += 1
            else:
                report['conflicts'].append({'source': row['Source'], 'namespace': row['Namespace'],
                    'key': row['Key'], 'category': row['Category'],
                    'shared': prior['Translation'], 'submitted': row['Translation']})
            continue
        # An existing local translation can be compared without publishing it.
        # Every new identity still needs an exact match in the intake index.
        if not allowed(row, allowlist):
            excluded['unverified_engine_source'] += 1
            if pending is not None:
                pending.append(key)
            continue
        known[key] = row
        result.append(row)
        report['added'] += 1
    report['excluded'] = dict(excluded)
    return result, report


def validate_bundle(path, allowlist):
    allowlist = compiled_allowlist(allowlist)
    path = Path(path)
    if not path.is_file() or path.stat().st_size > MAX_ARCHIVE:
        raise ValueError('投稿包超过大小限制。')
    with zipfile.ZipFile(path) as archive:
        infos = archive.infolist()
        if len(infos) != 3 or {i.filename for i in infos} != MEMBERS:
            raise ValueError('投稿包只能包含指定的数据文件。')
        total = 0
        for info in infos:
            mode = info.external_attr >> 16
            if (info.flag_bits & 1 or (mode & 0o170000) == 0o120000
                    or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                    or info.file_size > MAX_EXPANDED or info.file_size < 0):
                raise ValueError('投稿包含不允许的文件。')
            total += info.file_size
        if total > MAX_EXPANDED or archive.getinfo('submission.json').file_size > 16384:
            raise ValueError('投稿解压后过大。')
        meta = json.loads(archive.read('submission.json').decode('utf-8'))
        if (not isinstance(meta, dict) or set(meta) != {'schema', 'submission_id', 'files'}
                or type(meta['schema']) is not int or meta['schema'] != 1
                or not isinstance(meta['submission_id'], str)
                or not isinstance(meta['files'], dict) or set(meta['files']) != {'Terms.csv', 'LongText.csv'}):
            raise ValueError('投稿元数据无效。')
        try:
            if str(uuid.UUID(meta['submission_id'])) != meta['submission_id']:
                raise ValueError('投稿 ID 必须使用标准格式。')
        except (AttributeError, TypeError, ValueError) as error:
            raise ValueError('投稿元数据无效。') from error
        all_rows = []
        kinds = {}
        seen = set()
        for name in ('Terms.csv', 'LongText.csv'):
            payload = archive.read(name)
            if meta['files'][name] != sha(payload):
                raise ValueError('词库校验失败。')
            rows = read_rows(payload)
            for row in rows:
                if rejected_reason(row) or not allowed(row, allowlist):
                    raise ValueError('词条不是可共享的已验证引擎译文。')
                key = identity(row)
                if key in seen:
                    raise ValueError('投稿包包含重复词条。')
                seen.add(key)
                kinds[key] = name
            all_rows.extend(rows)
        if not all_rows or len(all_rows) > MAX_ROWS:
            raise ValueError('投稿条目数量无效。')
        return all_rows, meta, kinds


def issue_body(archive_hash, count):
    return ('虚幻翻译插件个人词库投稿，共 ' + str(count) + ' 条候选译文。\n\n'
            '请将插件生成的 XH-dictionary-*.zip 拖到下方，等待上传完成后提交。\n'
            '云端会再次过滤非引擎内容、按原文和作用域去重；已有共享译文保留，冲突单独记录。\n\n'
            '<!-- XH-DICTIONARY-SHA256:' + archive_hash + ' -->\n\n'
            + CONSENT.replace('[x]', '[ ]') + '\n\n附件：\n')


def review_summary(report):
    excluded = report['excluded']
    private = excluded.get('project_or_personal_path', 0) + excluded.get('possible_private_data', 0)
    empty = excluded.get('empty', 0)
    limit = excluded.get('batch_row_limit', 0)
    other = sum(excluded.values()) - private - empty - limit - report['pending_verification']
    lines = [
        f"读入 {report['input_rows']} 行，本地新增 {report['local_new']} 条",
        f"可提交 {report['added']} 条 · 来源待核实 {report['pending_verification']} 条",
        f"个人重复 {report['personal_duplicate_rows']} 行 · 已收录 {report['duplicates']} 条 · 冲突 {len(report['conflicts'])} 条",
        f"路径或隐私 {private} 条 · 空白 {empty} 条 · 其他无效 {other} 条",
    ]
    if limit:
        lines.append(f"超出单包上限 {limit} 条，本次未打包。")
    if report['pending_verification']:
        lines.append('来源待核实的词条仍可在本机使用，未放入 ZIP。更新来源索引后可重新检查。')
    return '\n'.join(lines)


def prepare(plugin, save, known_shared=None, catalogue=None):
    """Prepare a local review bundle; the caller opens the returned issue URL."""
    from . import core
    plugin, save = Path(plugin), Path(save)
    core.no_links(plugin)
    core.no_links(plugin/'Dictionaries')
    core.no_links(save)
    approved = [r for name in TRUSTED_DICTIONARIES
                for r in core.load_dictionary(plugin/'Dictionaries'/name)]
    existing = approved
    if known_shared is not None:
        if isinstance(known_shared, dict):
            extra = [{**{k: '' for k in FIELDS}, 'Source': s, 'Translation': t}
                     for s, t in known_shared.items()]
        else:
            extra = list(known_shared)
        existing = approved + extra
    # Bundled files have the same last-wins precedence as the live resolver;
    # the cloud merger itself still keeps its current published choices.
    existing = list({identity(r): r for r in existing}.values())
    # Older editor sessions pass a filtered catalogue. Keep the argument for
    # compatibility, but never infer publication eligibility from local assets.
    trusted = load_source_index()
    # Match personal-dictionary precedence without changing the user's files.
    last, locations, count = {}, {}, 0
    for path in (plugin/'Dictionaries/User.csv', save/'LongText.csv'):
        for number, row in enumerate(core.load_dictionary(path, include_empty=True), 1):
            count += 1
            key = identity(row)
            if not row['Translation'] and key in last:
                continue
            last[key] = row
            locations[key] = (path.name, number)
    # Restrict repeated validation to hashes present in this user's input.
    requested = make_allowlist(shared=last.values())
    trusted = {'schema': 1, **{k: set(requested[k]).intersection(trusted[k])
                              for k in ('sources', 'scoped_identities')}}
    pending = []
    merged, report = merge_rows(existing, list(last.values()), trusted, pending)
    records = {}
    for key in pending:
        filename, number = locations[key]
        records.setdefault(filename, []).append(number)
    report.update(input_rows=count, personal_duplicate_rows=count-len(last),
                  approved_existing=len(existing), local_new=report['added']+len(pending),
                  pending_verification=len(pending), pending_records=records,
                  public_destination='https://github.com/'+REPO,
                  uploaded=False)
    new = merged[len(existing):]
    if len(new) > MAX_ROWS:
        report['excluded']['batch_row_limit'] = len(new)-MAX_ROWS
        new = new[:MAX_ROWS]
        report['added'] = len(new)
    folder = save/'DictionaryContributions'/str(uuid.uuid4())
    core.no_links(folder)
    folder.mkdir(parents=True, exist_ok=True)
    report_path = folder/'ReviewReport.json'
    output = dict(archive=None, report=report, report_path=str(report_path), issue_url=None, body_path=None)
    if new:
        files = {'Terms.csv': encode_rows([r for r in new if not long_text(r['Source'])]),
                 'LongText.csv': encode_rows([r for r in new if long_text(r['Source'])])}
        meta = {'schema': 1, 'submission_id': folder.name, 'files': {n: sha(d) for n, d in files.items()}}
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, 'w', zipfile.ZIP_DEFLATED) as archive:
            archive.writestr('submission.json', canonical(meta))
            for name, payload in files.items():
                archive.writestr(name, payload)
        payload = stream.getvalue()
        if len(payload) > MAX_ARCHIVE or sum(map(len, files.values())) > MAX_EXPANDED:
            raise ValueError('候选词库过大，请分批整理后提交。')
        archive_path = folder/('XH-dictionary-'+folder.name+'.zip')
        core.atomic_write(archive_path, payload)
        validate_bundle(archive_path, trusted)
        body = issue_body(sha(payload), len(new))
        body_path = folder/'投稿说明.txt'
        core.atomic_write(body_path, body.encode('utf-8'))
        url = 'https://github.com/'+REPO+'/issues/new?'+urlencode({'title':'[词库投稿] '+str(len(new))+' 条引擎译文', 'body':body})
        output.update(archive=str(archive_path), issue_url=url, body_path=str(body_path))
    preview = folder/'本地审阅.txt'
    lines = [review_summary(report), '', '可提交的译文（请核对后仅上传 ZIP）']
    for row in new:
        scope = ', '.join(f'{k}={row[k]}' for k in SCOPES if row[k])
        prefix = f'[{scope}] ' if scope else ''
        lines.append(f"{prefix}{row['Source']} → {row['Translation']}")
    if records:
        lines.extend(['', '来源待核实（仅列出原文件中的词条序号，从 1 开始，不计表头、注释和空行）'])
        for filename, numbers in records.items():
            lines.append(filename + '  ' + ', '.join(map(str, sorted(numbers))))
    core.atomic_write(preview, ('\n'.join(lines)+'\n').encode('utf-8-sig'))
    output['preview_path'] = str(preview)
    core.write_json(report_path, report)
    return output
