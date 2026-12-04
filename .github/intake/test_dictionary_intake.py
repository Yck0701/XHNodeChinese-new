"""Synthetic, offline tests for dictionary intake and protected publication."""
import base64
import copy
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
import uuid
import zipfile

import dictionary_intake as intake
import dictionary_publish as publisher

p = intake.protocol


def row(source='Sprite Size', translated='精灵尺寸', **scope):
    result = {key: '' for key in p.FIELDS}
    result.update(Source=source, Translation=translated, **scope)
    return result


def record(rows=None, number=1, identity=None):
    return {'schema': 1, 'submission_id': identity or str(uuid.uuid4()), 'issue': number,
            'archive_sha256': 'a' * 64, 'terms': rows or [row()], 'long_texts': []}


def manifest():
    package = {'version': '1.0.20', 'sha256': 'a' * 64, 'url': 'Manager.zip'}
    return {'schema': 1, 'manager_version': '1.0.20', 'manager': package,
            'source': {'version': '0.2.17', 'source_revision': 1, 'url': 'Source.zip', 'sha256': 'b' * 64},
            'plugins': [{'url': 'Official.zip', 'sha256': 'c' * 64, 'engine': {'version': '5.8.3'}},
                        {'url': 'Custom.zip', 'sha256': 'd' * 64, 'engine': {'version': '5.8.3'}}],
            'shared': {'url': 'Shared.zip', 'sha256': 'e' * 64, 'version': '2026.10.12.3'},
            'documentation': 'https://example.invalid/instructions'}


class DictionaryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.base = self.root / intake.BASELINE
        self.base.mkdir(parents=True)
        (self.base / 'User.csv').write_bytes(p.encode_rows([]))
        (self.base / 'LongText.csv').write_bytes(p.encode_rows([]))
        self.entries = [row(), row('Particle Lifetime', '粒子寿命'), row('Emitter State', '发射器状态')]
        self.allowlist = p.make_allowlist(shared=self.entries)
        (self.root / intake.ALLOWLIST).write_bytes(p.canonical(self.allowlist))

    def body(self, consent=None, url=None):
        return ((consent or p.CONSENT) + '\n<!-- XH-DICTIONARY-SHA256:' + 'a' * 64 + ' -->\n'
                + (url or 'https://github.com/user-attachments/files/123/XH-dictionary-test.zip'))

    def bundle(self, rows=None, texts=None, submission_id=None):
        files = {'Terms.csv': p.encode_rows(rows or [row()]), 'LongText.csv': p.encode_rows(texts or [])}
        meta = {'schema': 1, 'submission_id': submission_id or str(uuid.uuid4()),
                'files': {name: p.sha(data) for name, data in files.items()}}
        path = self.root / 'bundle.zip'
        with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
            archive.writestr('submission.json', p.canonical(meta))
            for name, data in files.items():
                archive.writestr(name, data)
        return path, meta

    def stored(self, value):
        path = self.root / intake.SUBMISSIONS / (value['submission_id'] + '.json')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(p.canonical(value))
        return path

    def test_attachment_requires_explicit_standalone_consent(self):
        self.assertEqual(intake.attachment(self.body())[1], 'a' * 64)
        self.assertEqual(intake.attachment(self.body(p.CONSENT.replace('[x]', '[X]')))[1], 'a' * 64)
        for consent in (p.CONSENT.replace('[x]', '[ ]'), '> ' + p.CONSENT, 'example: ' + p.CONSENT):
            with self.subTest(consent=consent), self.assertRaises(ValueError):
                intake.attachment(self.body(consent))

    def test_attachment_rejects_multiple_hashes_urls_and_untrusted_origin(self):
        for body in (self.body() + '\n<!-- XH-DICTIONARY-SHA256:' + 'a' * 64 + ' -->',
                     self.body() + '\nhttps://github.com/user-attachments/files/124/other.zip',
                     self.body(url='https://127.0.0.1/test.zip')):
            with self.assertRaises(ValueError):
                intake.attachment(body)

    def test_download_origin_rejected_before_network(self):
        for url in ('http://github.com/file.zip', 'https://127.0.0.1/a.zip',
                    'https://github.com.evil.invalid/a.zip', 'https://user@github.com/a.zip',
                    'https://github.com:8443/a.zip', 'file:///etc/passwd'):
            with patch.object(intake, 'build_opener') as opener, self.assertRaises(ValueError):
                intake.safe_download(url, self.root / 'download.zip', 100)
            opener.return_value.open.assert_not_called()

    def test_download_redirect_cannot_escape_allowed_hosts(self):
        error = HTTPError('https://github.com/a.zip', 302, 'moved', {'Location': 'http://169.254.169.254/'}, None)
        with patch.object(intake, 'build_opener') as opener, self.assertRaises(ValueError):
            opener.return_value.open.side_effect = error
            intake.safe_download('https://github.com/a.zip', self.root / 'download.zip', 100)
        self.assertEqual(opener.return_value.open.call_count, 1)

    def test_download_stream_limit_and_no_overwrite(self):
        path = self.root / 'download.zip'
        with patch.object(intake, 'build_opener') as opener, self.assertRaises(ValueError):
            opener.return_value.open.return_value = io.BytesIO(b'x' * 101)
            intake.safe_download('https://github.com/a.zip', path, 100)
        path.write_bytes(b'previous')
        with patch.object(intake, 'build_opener') as opener, self.assertRaises(FileExistsError):
            opener.return_value.open.return_value = io.BytesIO(b'new')
            intake.safe_download('https://github.com/a.zip', path, 100)
        self.assertEqual(path.read_bytes(), b'previous')

    def test_prepare_deduplicates_and_preserves_shared_choice(self):
        (self.base / 'User.csv').write_bytes(p.encode_rows([row()]))
        path, _ = self.bundle([row(), row('Sprite Size', '精灵大小'), row('Particle Lifetime', '粒子寿命')])
        # Duplicate identities inside a bundle are intentionally rejected; test
        # duplicate and conflict cases independently, as generated client bundles do.
        with self.assertRaises(ValueError):
            intake.prepare_record(path, self.root, 1, 'a' * 64)
        path, _ = self.bundle([row('Sprite Size', '精灵大小'), row('Particle Lifetime', '粒子寿命')])
        value, report = intake.prepare_record(path, self.root, 1, 'a' * 64)
        self.assertEqual(value['terms'], [row('Particle Lifetime', '粒子寿命')])
        self.assertEqual(report['added'], 1)
        self.assertEqual(len(report['conflicts']), 1)
        self.assertEqual(p.read_rows((self.base / 'User.csv').read_bytes()), [row()])
        path, _ = self.bundle([row()])
        value, report = intake.prepare_record(path, self.root, 2, 'a' * 64)
        self.assertIsNone(value)
        self.assertEqual(report['duplicates'], 1)

    def test_already_merged_submission_dedup_and_uuid_immutable(self):
        first = record()
        self.stored(first)
        path, _ = self.bundle(submission_id=first['submission_id'])
        value, report = intake.prepare_record(path, self.root, 1, 'a' * 64)
        self.assertIsNone(value)
        self.assertEqual(report['duplicates'], 1)
        with self.assertRaises(ValueError):
            intake.prepare_record(path, self.root, 1, 'b' * 64)

    def test_unknown_sources_never_enter_a_pr(self):
        path, _ = self.bundle([row('Private Custom Module', '个人自定义模块')])
        with self.assertRaises(ValueError):
            intake.prepare_record(path, self.root, 1, 'a' * 64)

    def test_allowlist_comes_only_from_server_and_is_validated(self):
        for data in ({'schema': True, 'sources': [], 'scoped_identities': []},
                     {'schema': 1, 'sources': ['not-a-hash'], 'scoped_identities': []},
                     {'schema': 1, 'sources': [], 'scoped_identities': [], 'client': True}):
            (self.root / intake.ALLOWLIST).write_bytes(p.canonical(data))
            with self.assertRaises(ValueError):
                intake.load_allowlist(self.root)

    def test_stored_record_types_and_duplicate_scope_rejected(self):
        for key, value in (('submission_id', None), ('submission_id', 4), ('submission_id', '../evil'),
                           ('schema', True), ('issue', True), ('issue', -1), ('terms', 'not-list')):
            candidate = record()
            candidate[key] = value
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                intake.validate_record(candidate, self.allowlist)
        candidate = record([row(), row()])
        with self.assertRaises(ValueError):
            intake.validate_record(candidate, self.allowlist)

    def test_baseline_row_limit_exceeds_submission_limit(self):
        rows = [row('Engine Term ' + str(i), '引擎术语 ' + str(i)) for i in range(20001)]
        (self.base / 'User.csv').write_bytes(p.encode_rows(rows))
        self.assertEqual(len(intake.load_baseline(self.root)['User.csv']), 20001)

    def test_new_pr_changes_only_fixed_submission_json(self):
        value = record()
        calls = []
        def fake_api(path, method='GET', data=None):
            calls.append((path, method, data))
            if '/git/ref/heads/main' in path:
                return {'object': {'sha': 'base'}}
            if path.endswith('/git/commits/base'):
                return {'tree': {'sha': 'base-tree'}}
            if '/pulls?' in path:
                return []
            if path.endswith('/pulls'):
                return {'html_url': 'https://github.com/' + intake.REPO + '/pull/1'}
            return {'sha': 'new'}
        report = {'added': 1, 'duplicates': 0, 'conflicts': []}
        with patch.object(intake, 'maybe', return_value=None), patch.object(intake, 'api', side_effect=fake_api):
            intake.open_pull(value, report, 'main')
        trees = [call[2] for call in calls if call[0].endswith('/git/trees')]
        self.assertEqual(len(trees), 1)
        self.assertEqual(trees[0]['tree'][0]['path'], intake.SUBMISSIONS + '/' + value['submission_id'] + '.json')
        self.assertEqual(len(trees[0]['tree']), 1)
        body = next(call[2]['body'] for call in calls if call[0].endswith('/pulls'))
        self.assertNotIn(value['terms'][0]['Translation'], body)
        self.assertNotIn('manifest.json', str(trees))

    def test_retry_reuses_existing_pr_without_mutation(self):
        value = record()
        payload = base64.b64encode(p.canonical(value) + b'\n').decode('ascii')
        with patch.object(intake, 'maybe', side_effect=[{'object': {'sha': 'existing'}}, {'content': payload}]), \
                patch.object(intake, 'api', return_value=[{'html_url': 'existing-pr'}]) as api:
            result = intake.open_pull(value, {'added': 1, 'duplicates': 0, 'conflicts': []}, 'main')
        self.assertEqual(result, 'existing-pr')
        self.assertEqual(api.call_count, 1)
        self.assertEqual(len(api.call_args.args), 1)

    def test_changed_existing_submission_branch_never_overwritten(self):
        with patch.object(intake, 'maybe', side_effect=[{'object': {'sha': 'existing'}}, {'content': 'b3RoZXI='}]), \
                patch.object(intake, 'api') as api, self.assertRaises(ValueError):
            intake.open_pull(record(), {'added': 1, 'duplicates': 0, 'conflicts': []}, 'main')
        api.assert_not_called()

    def test_pinned_manifest_preserves_all_packages_and_input(self):
        original = manifest()
        saved = copy.deepcopy(original)
        result = publisher.pinned_manifest(original, {'tag_name': 'manager-v1.0.20'})
        self.assertEqual(original, saved)
        self.assertEqual(len(result['plugins']), 2)
        self.assertEqual(result['source']['sha256'], original['source']['sha256'])
        self.assertEqual(result['manager']['version'], '1.0.20')
        for item in result['plugins'] + [result['manager'], result['source']]:
            self.assertTrue(item['url'].startswith('https://github.com/' + intake.REPO + '/releases/download/manager-v1.0.20/'))

    def test_untrusted_or_moving_package_urls_rejected(self):
        for url in ('https://evil.invalid/a.zip', 'https://github.com/other/repo/releases/download/v/a.zip',
                    'https://github.com/' + intake.REPO + '/releases/latest/download/a.zip', '../a.zip', '.', '..',
                    'https://github.com/' + intake.REPO + '/releases/download/%2e%2e/a.zip'):
            with self.assertRaises(ValueError):
                publisher.pinned_url(url, 'v1')

    def test_shared_version_never_moves_backwards(self):
        now = datetime(2026, 12, 4, tzinfo=timezone.utc)
        self.assertEqual(publisher.next_version('2026.10.12.3', now), '2026.12.4.1')
        self.assertEqual(publisher.next_version('2026.12.4.1', now), '2026.12.4.2')
        self.assertEqual(publisher.next_version('2027.1.1.9', now), '2027.1.1.10')

    def test_merge_new_current_choices_win_and_rerun_is_idempotent(self):
        self.stored(record([row('Sprite Size', '精灵大小'), row('Particle Lifetime', '粒子寿命')], number=1))
        self.stored(record([row('Particle Lifetime', '粒子生命期'), row('Emitter State', '发射器状态')], number=2))
        baseline = {'User.csv': [row()], 'LongText.csv': []}
        merged, report = publisher.merge_submissions(self.root, baseline, self.allowlist)
        self.assertEqual([r['Translation'] for r in merged['User.csv']], ['精灵尺寸', '粒子寿命', '发射器状态'])
        self.assertEqual(report['added'], 2)
        self.assertEqual(report['conflicts'], 2)
        again, report2 = publisher.merge_submissions(self.root, merged, self.allowlist)
        self.assertEqual(again, merged)
        self.assertEqual(report2['added'], 0)

    def test_archive_layout_is_compatible_and_deterministic(self):
        rows = {'User.csv': [row()], 'LongText.csv': []}
        archive = publisher.shared_archive(rows, {'added': 1}, '2026.12.4.1')
        self.assertEqual(archive, publisher.shared_archive(rows, {'added': 1}, '2026.12.4.1'))
        with zipfile.ZipFile(io.BytesIO(archive)) as reader:
            self.assertEqual(set(reader.namelist()), {'User.csv', 'LongText.csv', 'curation-report.json'})
            self.assertEqual(p.read_rows(reader.read('User.csv')), [row()])

    def test_publisher_disabled_by_default(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(intake, 'api') as api, self.assertRaises(ValueError):
            publisher.publish(self.root)
        api.assert_not_called()

    def publish_fixture(self, changed=False):
        self.stored(record())
        original = publisher.pinned_manifest(manifest(), {'tag_name': 'manager-v1.0.20'})
        latest = {'id': 10, 'tag_name': 'manager-v1.0.20'}
        release = {'id': 20, 'draft': True, 'html_url': 'https://github.com/' + intake.REPO + '/releases/tag/new'}
        calls = []
        def fake_api(path, method='GET', data=None):
            calls.append((path, method, data))
            if path.endswith('/latest'):
                return {'id': 11} if changed and len(calls) > 1 else latest
            return release
        return original, latest, release, calls, fake_api

    def test_publish_keeps_newest_manager_and_source_references(self):
        original, _, _, calls, fake = self.publish_fixture()
        env = {'XH_DICTIONARY_PUBLISH_ENABLED': 'true', 'XH_RELEASE_LOCK_CONFIRMED': 'true'}
        with patch.dict(os.environ, env), patch.object(intake, 'api', side_effect=fake), \
                patch.object(intake, 'maybe', return_value=None), \
                patch.object(publisher, 'read_published', return_value=(original, {'User.csv': [], 'LongText.csv': []})), \
                patch.object(publisher, 'upload') as upload:
            result = publisher.publish(self.root)
        self.assertTrue(result['published'])
        result_manifest = json.loads(next(call.args[2] for call in upload.call_args_list if call.args[1] == 'manifest.json'))
        self.assertEqual(result_manifest['manager'], original['manager'])
        self.assertEqual(result_manifest['source'], original['source'])
        self.assertEqual(result_manifest['plugins'], original['plugins'])
        self.assertEqual(calls[-1][2]['make_latest'], 'true')
        self.assertTrue(calls[1][2]['draft'])

    def test_concurrent_latest_change_leaves_draft_and_never_promotes(self):
        original, _, _, calls, fake = self.publish_fixture(changed=True)
        env = {'XH_DICTIONARY_PUBLISH_ENABLED': 'true', 'XH_RELEASE_LOCK_CONFIRMED': 'true'}
        with patch.dict(os.environ, env), patch.object(intake, 'api', side_effect=fake), \
                patch.object(intake, 'maybe', return_value=None), \
                patch.object(publisher, 'read_published', return_value=(original, {'User.csv': [], 'LongText.csv': []})), \
                patch.object(publisher, 'upload'), self.assertRaisesRegex(ValueError, 'Latest release changed'):
            publisher.publish(self.root)
        self.assertFalse(any(method == 'PATCH' for _, method, _ in calls))

    def test_repeat_publication_without_new_rows_is_noop(self):
        self.stored(record())
        env = {'XH_DICTIONARY_PUBLISH_ENABLED': 'true', 'XH_RELEASE_LOCK_CONFIRMED': 'true'}
        with patch.dict(os.environ, env), patch.object(intake, 'api', return_value={'id': 10}) as api, \
                patch.object(publisher, 'read_published', return_value=(manifest(), {'User.csv': [row()], 'LongText.csv': []})), \
                patch.object(publisher, 'upload') as upload:
            result = publisher.publish(self.root)
        self.assertFalse(result['published'])
        self.assertEqual(api.call_count, 1)
        upload.assert_not_called()

    def test_existing_release_assets_are_immutable(self):
        release = {'id': 20, 'upload_url': 'https://uploads.github.com/repos/' + intake.REPO + '/releases/20/assets{?name}'}
        with patch.object(intake, 'api', return_value=[{'name': 'manifest.json', 'digest': 'sha256:' + '0' * 64}]), \
                patch.object(publisher, 'build_opener') as opener, self.assertRaises(ValueError):
            publisher.upload(release, 'manifest.json', b'changed')
        opener.assert_not_called()


if __name__ == '__main__':
    unittest.main()
