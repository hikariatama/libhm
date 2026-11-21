import hashlib
import importlib.util
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location('publish_draft', Path(__file__).with_name('publish-draft.py'))
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)
SHA = 'a' * 40
OLD = 'b' * 40
VERSION = '0.0.2'
TAG = 'v0.0.2'
PACKAGES = ['libhm-0.0.2-macos-universal.dmg', 'libhm-0.0.2-macos-universal.zip']


class FakeGitHub:
    """GitHub releases API: drafts never create tags, publication does."""

    def __init__(self, head=SHA):
        self.repository = 'hikariatama/libhm'
        self.head = head
        self.tags = {}
        self.releases = {}
        self.assets = {}
        self.mutations = []
        self.next_id = 100
        self.publish_after_mutations = None
        self.hidden = set()
        self.hide_new = False

    def add_release(self, tag, *, draft=True, target=OLD, name=None, body='', assets=()):
        rid = self.new_id()
        self.releases[rid] = {'id': rid, 'tag_name': tag, 'draft': draft, 'target_commitish': target,
                              'name': name or 'libhm ' + tag, 'body': body, 'html_url': f'https://example/{rid}',
                              'upload_url': f'https://uploads.example/{rid}/assets{{?name}}'}
        self.assets[rid] = [{'id': self.new_id(), 'name': n, 'size': s} for n, s in assets]
        if not draft:
            self.tags[tag] = target
        return rid

    def new_id(self):
        self.next_id += 1
        return self.next_id

    def pages(self, path):
        if path == '/releases':
            return iter([dict(r) for r in self.releases.values() if r['id'] not in self.hidden])
        return iter([dict(a) for a in self.assets[int(path.split('/')[2])]])

    def request(self, method, path, data=None, *, upload=None):
        if method == 'GET':
            if path == '/git/ref/heads/main':
                return {'object': {'sha': self.head}}
            if path.startswith('/git/ref/tags/'):
                tag = path.removeprefix('/git/ref/tags/')
                return {'object': {'type': 'commit', 'sha': self.tags[tag]}} if tag in self.tags else None
            if path.startswith('/releases/'):
                # The owner publishes between two of the workflow's requests.
                if self.publish_after_mutations is not None and len(self.mutations) >= self.publish_after_mutations:
                    for published in self.releases.values():
                        published['draft'] = False
                current = self.releases.get(int(path.split('/')[2]))
                return dict(current) if current else None
            raise AssertionError(path)
        self.mutations.append((method, path, data))
        if path.startswith('/git/'):
            raise AssertionError('The workflow must never create or move tags')
        if method == 'POST' and path == '/releases':
            assert data['draft'] is True
            rid = self.add_release(data['tag_name'], target=data['target_commitish'], name=data['name'],
                                   body=data['body'])
            if self.hide_new:
                self.hidden.add(rid)
            return dict(self.releases[rid])
        if method == 'PATCH':
            current = self.releases[int(path.split('/')[2])]
            assert set(data) <= {'tag_name', 'target_commitish'}, data
            if 'tag_name' not in data and current['tag_name'] not in self.tags:
                # GitHub detaches a draft from a tag that does not exist when the PATCH omits it.
                current['tag_name'] = 'untagged-0123456789abcdef'
            current.update(data)
            return dict(current)
        if method == 'DELETE':
            asset_id = int(path.split('/')[-1])
            for rows in self.assets.values():
                rows[:] = [a for a in rows if a['id'] != asset_id]
            return None
        if method == 'POST' and upload is not None:
            rid = int(path.split('/')[3])
            if self.releases[rid]['draft'] is not True:
                raise AssertionError('Uploaded to a published release')
            asset = {'id': self.new_id(), 'name': upload.name, 'size': upload.stat().st_size,
                     'digest': 'sha256:' + hashlib.sha256(upload.read_bytes()).hexdigest()}
            self.assets[rid].append(asset)
            return dict(asset)
        raise AssertionError((method, path))


class DraftReleaseTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        for index, name in enumerate(PACKAGES):
            (self.root / name).write_bytes(b'synthetic build ' + str(index).encode())

    def tearDown(self):
        self.directory.cleanup()

    def files(self):
        return release.collect_artifacts(self.root, PACKAGES)

    def run_job(self, github, sha=SHA):
        action, rid = release.find(github, VERSION, sha)
        if action != 'release':
            return action, None
        draft = release.create(github, VERSION, sha, rid)
        release.upload(github, VERSION, sha, draft['id'], self.files())
        release.check(github, VERSION, sha, draft['id'], self.files())
        return action, draft['id']

    def test_asset_names_follow_version(self):
        self.assertEqual(release.expected_assets(VERSION), PACKAGES)

    def test_notes_follow_the_standard_text(self):
        notes = release.release_notes(VERSION, SHA)
        self.assertTrue(notes.startswith('libhm v0.0.2, built from aaaaaaa on main.\n'))
        self.assertIn('- libhm-0.0.2-macos-universal.dmg — Apple silicon and Intel', notes)
        self.assertIn('sudo xattr -cr /Applications/libhm.app', notes)
        self.assertTrue(notes.endswith('SHA256SUMS lists the checksums of all assets.'))
        self.assertNotIn('{', notes)

    def test_first_run_creates_one_draft_without_a_tag(self):
        github = FakeGitHub()
        action, rid = self.run_job(github)
        self.assertEqual(action, 'release')
        draft = github.releases[rid]
        self.assertEqual((draft['tag_name'], draft['name'], draft['draft']), (TAG, 'libhm v0.0.2', True))
        self.assertEqual(draft['target_commitish'], SHA)
        self.assertEqual(draft['body'], release.release_notes(VERSION, SHA))
        self.assertEqual({a['name'] for a in github.assets[rid]}, set(PACKAGES) | {'SHA256SUMS'})
        self.assertEqual(github.tags, {})

    def test_new_draft_missing_from_the_lagging_release_list_is_accepted(self):
        github = FakeGitHub()
        github.hide_new = True
        action, rid = self.run_job(github)
        self.assertEqual(action, 'release')
        self.assertEqual(github.releases[rid]['target_commitish'], SHA)
        self.assertEqual(len(github.releases), 1)

    def test_rerun_adopts_the_empty_draft_of_an_interrupted_run(self):
        github = FakeGitHub()
        rid = github.add_release(TAG, target=OLD, body='libhm v0.0.2, built from bbbbbbb on main.')
        _, current = self.run_job(github)
        self.assertEqual(current, rid)
        self.assertEqual({a['name'] for a in github.assets[rid]}, set(PACKAGES) | {'SHA256SUMS'})

    def test_duplicate_draft_created_meanwhile_fails_the_check(self):
        github = FakeGitHub()
        _, rid = self.run_job(github)
        github.add_release(TAG)
        with self.assertRaisesRegex(RuntimeError, 'Other releases'):
            release.check(github, VERSION, SHA, rid, self.files())

    def test_update_keeps_the_version_tag_of_the_draft(self):
        github = FakeGitHub()
        rid = github.add_release(TAG)
        self.run_job(github)
        self.assertEqual(github.releases[rid]['tag_name'], TAG)
        patch = [data for method, _, data in github.mutations if method == 'PATCH']
        self.assertEqual(patch, [{'tag_name': TAG, 'target_commitish': SHA}])
        self.assertEqual(github.tags, {})

    def test_detached_draft_is_reported_as_such(self):
        github = FakeGitHub()
        rid = github.add_release(TAG)
        github.releases[rid]['tag_name'] = 'untagged-0123456789abcdef'
        with self.assertRaisesRegex(RuntimeError, 'now uses tag untagged'):
            release.upload(github, VERSION, SHA, rid, self.files())
        self.assertEqual(github.mutations, [])

    def test_rerun_replaces_assets_and_target_but_keeps_title_and_text(self):
        github = FakeGitHub()
        rid = github.add_release(TAG, name='libhm v0.0.2 — edited', body='Owner text',
                                 assets=[(PACKAGES[0], 1), ('libhm-0.0.2-old.dmg', 2), ('SHA256SUMS', 3)])
        action, current = self.run_job(github)
        self.assertEqual((action, current), ('release', rid))
        self.assertEqual(len(github.releases), 1)
        draft = github.releases[rid]
        self.assertEqual((draft['name'], draft['body'], draft['target_commitish']),
                         ('libhm v0.0.2 — edited', 'Owner text', SHA))
        sizes = {a['name']: a['size'] for a in github.assets[rid]}
        self.assertEqual(sizes, {name: path.stat().st_size for name, path in self.files().items()})

    def test_checksums_cover_every_package(self):
        files = self.files()
        lines = files['SHA256SUMS'].read_text().splitlines()
        self.assertEqual([line.split('  ')[1] for line in lines], sorted(PACKAGES))
        for line in lines:
            digest, name = line.split('  ')
            self.assertEqual(digest, hashlib.sha256((self.root / name).read_bytes()).hexdigest())

    def test_published_version_only_reports(self):
        github = FakeGitHub()
        github.add_release(TAG, draft=False, target=OLD)
        self.assertEqual(self.run_job(github), ('published', None))
        self.assertEqual(github.mutations, [])

    def test_published_build_of_the_earlier_scheme_counts_as_published(self):
        github = FakeGitHub()
        github.add_release(TAG + '-build-' + OLD + '-x', draft=False, target=OLD)
        self.assertEqual(self.run_job(github), ('published', None))
        self.assertEqual(github.mutations, [])

    def test_earlier_build_drafts_are_left_alone(self):
        github = FakeGitHub()
        old = github.add_release(TAG + '-build-' + OLD + '-x', assets=[('libhm-macos-universal.dmg', 5)])
        _, rid = self.run_job(github)
        self.assertNotEqual(rid, old)
        self.assertEqual([a['name'] for a in github.assets[old]], ['libhm-macos-universal.dmg'])
        self.assertEqual(github.releases[old]['target_commitish'], OLD)

    def test_tag_without_published_release_fails(self):
        github = FakeGitHub()
        github.tags[TAG] = OLD
        with self.assertRaisesRegex(RuntimeError, 'without a published release'):
            release.find(github, VERSION, SHA)
        self.assertEqual(github.mutations, [])

    def test_several_drafts_of_one_version_fail(self):
        github = FakeGitHub()
        github.add_release(TAG)
        github.add_release(TAG)
        with self.assertRaisesRegex(RuntimeError, 'Several drafts'):
            release.find(github, VERSION, SHA)
        self.assertEqual(github.mutations, [])

    def test_superseded_commit_does_not_touch_the_draft(self):
        github = FakeGitHub(head=OLD)
        github.add_release(TAG)
        self.assertEqual(self.run_job(github), ('stale', None))
        self.assertEqual(github.mutations, [])

    def test_only_main_can_release(self):
        github = FakeGitHub()
        for ref in ('refs/tags/v0.0.2', 'refs/heads/feature', 'refs/pull/1/merge'):
            with self.assertRaises(ValueError):
                release.find(github, VERSION, SHA, ref)
        self.assertEqual(github.mutations, [])

    def test_publication_during_upload_stops_further_changes(self):
        github = FakeGitHub()
        rid = github.add_release(TAG, assets=[(PACKAGES[0], 1)])
        github.publish_after_mutations = 1
        with self.assertRaisesRegex(RuntimeError, 'no longer a draft'):
            release.upload(github, VERSION, SHA, rid, self.files())
        self.assertEqual(len(github.mutations), 1)

    def test_published_draft_is_not_patched(self):
        github = FakeGitHub()
        rid = github.add_release(TAG)
        github.releases[rid]['draft'] = False
        with self.assertRaisesRegex(RuntimeError, 'no longer a draft'):
            release.create(github, VERSION, SHA, rid)
        self.assertEqual(github.mutations, [])

    def test_check_rejects_wrong_target_and_missing_assets(self):
        github = FakeGitHub()
        _, rid = self.run_job(github)
        github.releases[rid]['target_commitish'] = OLD
        with self.assertRaisesRegex(RuntimeError, 'targets'):
            release.check(github, VERSION, SHA, rid, self.files())
        github.releases[rid]['target_commitish'] = SHA
        github.assets[rid] = [a for a in github.assets[rid] if a['name'] != 'SHA256SUMS']
        with self.assertRaisesRegex(RuntimeError, 'differ'):
            release.check(github, VERSION, SHA, rid, self.files())

    def test_check_rejects_a_changed_size(self):
        github = FakeGitHub()
        _, rid = self.run_job(github)
        github.assets[rid][0]['size'] += 1
        with self.assertRaisesRegex(RuntimeError, 'differ'):
            release.check(github, VERSION, SHA, rid, self.files())

    def test_missing_package_fails_before_publishing(self):
        (self.root / PACKAGES[1]).unlink()
        with self.assertRaisesRegex(ValueError, 'missing'):
            self.files()

    def test_unexpected_package_is_rejected(self):
        (self.root / 'libhm-macos-universal.dmg').write_bytes(b'old name')
        with self.assertRaisesRegex(ValueError, 'unexpected'):
            self.files()

    def test_repeated_collection_regenerates_checksums(self):
        self.files()
        sums = self.root / 'SHA256SUMS'
        sums.write_text('incomplete previous attempt')
        first = self.files()['SHA256SUMS'].read_text()
        self.assertNotIn('incomplete', first)
        self.assertEqual(self.files()['SHA256SUMS'].read_text(), first)

    def test_checksum_symlink_is_rejected_without_writing_target(self):
        with tempfile.TemporaryDirectory() as outside:
            target = Path(outside) / 'target'
            target.write_text('untouched')
            (self.root / 'SHA256SUMS').symlink_to(target)
            with self.assertRaises(ValueError):
                self.files()
            self.assertEqual(target.read_text(), 'untouched')

    def test_nested_checksum_is_rejected(self):
        nested = self.root / 'nested'
        nested.mkdir()
        (nested / 'SHA256SUMS').write_text('not generated here')
        with self.assertRaises(ValueError):
            self.files()


if __name__ == '__main__':
    unittest.main()
