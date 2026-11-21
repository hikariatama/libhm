#!/usr/bin/env python3
"""Keep one GitHub draft release per VERSION, as the steps of the `Draft release` job.

  publish-draft.py find               Find the draft of this version
  publish-draft.py create             Create the draft release
  publish-draft.py upload [artifacts] Upload the assets
  publish-draft.py check [artifacts]  Check the draft

The draft `vX.Y.Z` targets the built commit. Re-runs replace its assets and target commit, never its
title or text. The script never publishes a release and never creates a tag: the tag appears when the
owner publishes the draft. Once the version is published, main pushes only report a notice.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
SUMS = 'SHA256SUMS'


class GitHub:
    def __init__(self, repository, token, api_url='https://api.github.com'):
        self.repository = repository
        self.token = token
        self.api_url = api_url.rstrip('/')

    def request(self, method, path, data=None, *, upload=None):
        url = path if path.startswith('https://') else self.api_url + '/repos/' + self.repository + path
        headers = {'Authorization': 'Bearer ' + self.token, 'Accept': 'application/vnd.github+json',
                   'X-GitHub-Api-Version': '2022-11-28'}
        if upload is not None:
            payload = upload.read_bytes()
            headers['Content-Type'] = 'application/octet-stream'
        else:
            payload = json.dumps(data).encode() if data is not None else None
            headers['Content-Type'] = 'application/json'
        request = urllib.request.Request(url, data=payload, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=300) as response:
                raw = response.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return None
            raise RuntimeError(f'GitHub {method} request failed: HTTP {error.code}') from None

    def pages(self, path):
        page = 1
        while True:
            rows = self.request('GET', path + f'?per_page=100&page={page}')
            if not isinstance(rows, list):
                raise RuntimeError('GitHub did not return a list')
            yield from rows
            if len(rows) < 100:
                break
            page += 1


def validate(version, sha, ref='refs/heads/main'):
    if not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', version) or not re.fullmatch(r'[0-9a-f]{40}', sha):
        raise ValueError('Invalid release version or commit')
    if ref != 'refs/heads/main':
        raise ValueError('Draft releases are built only from main')
    return 'v' + version


def app_name(github):
    return github.repository.rsplit('/', 1)[-1].lower()


def expected_assets(version):
    rows = json.loads((ROOT / 'scripts/release-assets.json').read_text())
    return [row['name'].replace('{version}', version) for row in rows]


def release_notes(version, sha):
    template = (ROOT / 'scripts/release-notes.md').read_text().strip()
    return template.replace('{version}', version).replace('{short_sha}', sha[:7])


def collect_artifacts(directory, expected):
    """Return the expected packages plus a regenerated SHA256SUMS over all of them."""
    files = {}
    sums = directory / SUMS
    if SUMS in expected:
        raise ValueError('SHA256SUMS is generated, not an input package')
    for path in directory.rglob('*'):
        if path.is_symlink():
            raise ValueError('Distribution contains symlinks')
        if path == sums or not path.is_file():
            continue
        if path.name in files:
            raise ValueError('Distribution contains duplicate filenames')
        if path.stat().st_size == 0:
            raise ValueError('Distribution contains an empty file')
        files[path.name] = path
    if set(files) != set(expected):
        missing = sorted(set(expected) - set(files))
        extra = sorted(set(files) - set(expected))
        raise ValueError(f'Distribution mismatch: missing={missing}, unexpected={extra}')
    sums.write_text(''.join(hashlib.sha256(files[name].read_bytes()).hexdigest() + '  ' + name + '\n'
                            for name in sorted(files)))
    files[SUMS] = sums
    return files


def require_only(github, tag, release_id):
    # The release list lags behind a new draft, so look only for other releases of this tag.
    others = [r['id'] for r in github.pages('/releases') if r['tag_name'] == tag and r['id'] != release_id]
    if others:
        raise RuntimeError(f'Other releases also use {tag}: {others}; keep one draft and run again')


def require_draft(github, release_id, tag):
    current = github.request('GET', '/releases/' + str(release_id))
    if not current or current.get('draft') is not True:
        raise RuntimeError(f'{tag} is no longer a draft; refusing further changes')
    if current.get('tag_name') != tag:
        raise RuntimeError(f'Draft {release_id} now uses tag {current.get("tag_name")}, not {tag}')
    return current


def find(github, version, sha, ref='refs/heads/main'):
    """Return (action, draft id): action is release, published or stale."""
    tag = validate(version, sha, ref)
    releases = list(github.pages('/releases'))
    # Releases of the earlier per-build scheme (vX.Y.Z-build-…) count as this version too.
    if any(r.get('draft') is not True and (r['tag_name'] == tag or r['tag_name'].startswith(tag + '-build-'))
           for r in releases):
        return 'published', None
    drafts = [r for r in releases if r['tag_name'] == tag]
    if len(drafts) > 1:
        raise RuntimeError(f'Several drafts use {tag}; keep one and delete the others')
    if github.request('GET', '/git/ref/tags/' + tag):
        raise RuntimeError(f'Tag {tag} exists without a published release; publish or delete it, or bump VERSION')
    head = github.request('GET', '/git/ref/heads/main')
    if not head or head['object']['sha'] != sha:
        return 'stale', None
    return 'release', (drafts[0]['id'] if drafts else None)


def create(github, version, sha, release_id=None, ref='refs/heads/main'):
    """Create the draft, or point the existing one at this commit without touching its title or text."""
    tag = validate(version, sha, ref)
    if release_id:
        require_draft(github, release_id, tag)
        # Never send draft, name or body: the owner may have edited or published it meanwhile. The tag
        # must be sent: without it GitHub renames a draft whose tag does not exist yet to untagged-….
        release = github.request('PATCH', '/releases/' + str(release_id), {'tag_name': tag, 'target_commitish': sha})
    else:
        release = github.request('POST', '/releases', {
            'tag_name': tag, 'target_commitish': sha, 'name': app_name(github) + ' ' + tag,
            'body': release_notes(version, sha), 'draft': True, 'prerelease': False})
    if not release or release.get('draft') is not True:
        raise RuntimeError('GitHub changed the release publication state')
    require_only(github, tag, release['id'])
    return release


def upload(github, version, sha, release_id, files, ref='refs/heads/main'):
    """Replace same-named assets, upload the rest and remove assets this build does not produce."""
    tag = validate(version, sha, ref)
    release = require_draft(github, release_id, tag)
    current = {a['name']: a for a in github.pages(f'/releases/{release_id}/assets')}
    uploaded = []
    for name, path in sorted(files.items()):
        if name in current:
            require_draft(github, release_id, tag)
            github.request('DELETE', '/releases/assets/' + str(current.pop(name)['id']))
        require_draft(github, release_id, tag)
        url = release['upload_url'].split('{', 1)[0] + '?name=' + urllib.parse.quote(name)
        asset = github.request('POST', url, upload=path)
        digest = 'sha256:' + hashlib.sha256(path.read_bytes()).hexdigest()
        if not asset or asset.get('size') != path.stat().st_size or asset.get('digest', digest) != digest:
            raise RuntimeError('Uploaded asset verification failed: ' + name)
        uploaded.append(asset)
    for stale in current.values():
        require_draft(github, release_id, tag)
        github.request('DELETE', '/releases/assets/' + str(stale['id']))
    return uploaded


def check(github, version, sha, release_id, files, ref='refs/heads/main'):
    """Verify the draft state, target commit and the exact asset list and sizes."""
    tag = validate(version, sha, ref)
    release = require_draft(github, release_id, tag)
    if release.get('target_commitish') != sha:
        raise RuntimeError(f'{tag} targets {release.get("target_commitish")}, not {sha}')
    require_only(github, tag, release['id'])
    assets = {a['name']: a for a in github.pages(f'/releases/{release_id}/assets')}
    local = {name: path.stat().st_size for name, path in files.items()}
    remote = {name: a.get('size') for name, a in assets.items()}
    if remote != local:
        raise RuntimeError(f'Draft assets differ from this build: draft={remote}, local={local}')
    for name, path in files.items():
        digest = 'sha256:' + hashlib.sha256(path.read_bytes()).hexdigest()
        if assets[name].get('digest', digest) != digest:
            raise RuntimeError('Draft asset differs from this build: ' + name)
    return release, [assets[name] for name in sorted(assets)]


def output(**values):
    path = os.environ.get('GITHUB_OUTPUT')
    if path:
        with open(path, 'a') as stream:
            for key, value in values.items():
                stream.write(f'{key}={value}\n')


def main():
    command = sys.argv[1] if len(sys.argv) > 1 else ''
    if command not in ('find', 'create', 'upload', 'check'):
        raise SystemExit(__doc__)
    version = (ROOT / 'VERSION').read_text().strip()
    sha, ref = os.environ['GITHUB_SHA'], os.environ['GITHUB_REF']
    github = GitHub(os.environ['GITHUB_REPOSITORY'], os.environ['GH_TOKEN'])
    release_id = os.environ.get('RELEASE_ID') or None
    directory = Path(sys.argv[2] if len(sys.argv) > 2 else 'artifacts')
    tag = 'v' + version
    if command == 'find':
        action, release_id = find(github, version, sha, ref)
        if action == 'published':
            print(f'::notice::{tag} is already published; bump VERSION to release this commit')
        elif action == 'stale':
            print(f'::notice::main has moved past {sha[:7]}; the newer run updates the {tag} draft')
        else:
            print(f'{tag}: ' + (f'updating draft {release_id}' if release_id else 'no draft yet'))
        output(action=action, release_id=release_id or '')
    elif command == 'create':
        release = create(github, version, sha, release_id, ref)
        print(f"{tag}: draft {release['id']} targets {sha}")
        output(release_id=release['id'])
    elif command == 'upload':
        files = collect_artifacts(directory, expected_assets(version))
        assets = upload(github, version, sha, release_id, files, ref)
        print(f'{tag}: uploaded {len(assets)} assets')
    else:
        files = collect_artifacts(directory, expected_assets(version))
        release, assets = check(github, version, sha, release_id, files, ref)
        summary = os.environ.get('GITHUB_STEP_SUMMARY')
        if summary:
            with open(summary, 'a') as stream:
                stream.write(f"### [{release['name']}]({release['html_url']}) · draft · {sha[:7]}\n\n")
                stream.write('| Asset | Bytes |\n| --- | ---: |\n')
                for asset in assets:
                    stream.write(f"| {asset['name']} | {asset['size']} |\n")
        print(f'{tag}: draft verified with {len(assets)} assets')


if __name__ == '__main__':
    main()
