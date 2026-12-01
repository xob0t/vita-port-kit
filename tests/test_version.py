import subprocess

import pytest

from vitakit import version
from vitakit.downgrade.pipeline import Pipeline


@pytest.mark.parametrize(
    ('tag', 'expected'),
    [
        ('v1.4.3', '01.43'),
        ('v1.2', '01.20'),
        ('v0.9.1', '00.91'),
        ('v2.0.0', '02.00'),
        ('v1.10', '01.00'),  # a part over 9
        ('v10.0.0', '01.00'),
        ('v1.2.3-rc1', '01.00'),
        ('v1.2.3.4', '01.00'),
        (None, '01.00'),
    ],
)
def test_from_tag(tag, expected):
    found, why = version.from_tag(tag)
    assert found == expected
    assert bool(why) == (expected == '01.00')


def git(root, *args):
    subprocess.run(['git', '-C', str(root), *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, 'init', '-q')
    git(tmp_path, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-q', '--allow-empty', '-m', 'one')
    return tmp_path


def test_latest_tag_reachable_from_head(repo):
    found = version.app_version(repo)
    assert found.version == '01.00' and found.tag is None and 'no v[0-9]* tag' in found.why
    git(repo, 'tag', 'v1.2')
    git(repo, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-q', '--allow-empty', '-m', 'two')
    git(repo, 'tag', 'v1.4.3')
    git(repo, 'tag', 'release-9')  # not v[0-9]*: ignored
    found = version.app_version(repo)
    assert (found.version, found.tag, found.why) == ('01.43', 'v1.4.3', '')
    assert str(found) == 'App version 01.43 (tag v1.4.3)'
    git(repo, 'checkout', '-q', 'v1.2')  # a later tag that HEAD can't reach doesn't count
    assert version.app_version(repo).version == '01.20'


def test_tag_with_parts_over_nine(repo):
    git(repo, 'tag', 'v1.10.0')
    found = version.app_version(repo)
    assert found.version == '01.00' and found.tag == 'v1.10.0'
    assert str(found).startswith('App version 01.00 (tag v1.10.0): v1.10.0 is not')


def test_override(repo):
    git(repo, 'tag', 'v1.4.3')
    assert version.app_version(repo, '01.23').version == '01.23'
    with pytest.raises(ValueError, match=r'XX.YY'):
        version.app_version(repo, '1.23')


def test_not_a_repository(tmp_path):
    assert version.app_version(tmp_path).version == '01.00'


def test_ignores_enclosing_repo_but_honors_worktree_git_file(repo, tmp_path):
    git(repo, 'tag', 'v9.8.7')
    nested = repo / 'nested-port'
    nested.mkdir()
    found = version.app_version(nested)
    assert found.version == '01.00'
    assert found.tag is None
    assert found.why

    wt = tmp_path / 'wt'
    git(repo, 'worktree', 'add', '-q', '--detach', str(wt), 'HEAD')
    assert (wt / '.git').is_file()
    wt_found = version.app_version(wt)
    assert (wt_found.version, wt_found.tag, wt_found.why) == ('09.87', 'v9.8.7', '')


def test_version_file_when_no_git(tmp_path):
    (tmp_path / 'VERSION').write_text('v1.4.3\n', encoding='utf-8')
    found = version.app_version(tmp_path)
    assert (found.version, found.tag, found.why) == ('01.43', 'v1.4.3', '')

    (tmp_path / 'VERSION').write_text('v1.4.3-2-g1a2b3c4\n', encoding='utf-8')
    found = version.app_version(tmp_path)
    assert (found.version, found.tag, found.why) == ('01.43', 'v1.4.3', '')

    (tmp_path / 'VERSION').write_text('v1.2.3-rc1\n', encoding='utf-8')
    found = version.app_version(tmp_path)
    assert found.version == '01.00' and found.tag == 'v1.2.3-rc1'

    (tmp_path / 'VERSION').write_text('$Format:%(describe:tags=true,match=v[0-9]*)$\n', encoding='utf-8')
    found = version.app_version(tmp_path)
    assert found.version == '01.00' and found.tag is None and 'unexpanded' in found.why

    (tmp_path / 'VERSION').write_text('\n', encoding='utf-8')
    found = version.app_version(tmp_path)
    assert found.version == '01.00' and 'empty' in found.why


def test_git_archive_export_subst(repo, tmp_path):
    import zipfile

    (repo / '.gitattributes').write_text('VERSION export-subst\n', encoding='utf-8')
    (repo / 'VERSION').write_text('$Format:%(describe:tags=true,match=v[0-9]*)$\n', encoding='utf-8')
    git(repo, 'add', '.gitattributes', 'VERSION')
    git(repo, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-q', '-m', 'add version file')
    git(repo, 'tag', 'v2.3.4')
    # In the git checkout itself, git describe wins even though VERSION is unexpanded.
    assert version.app_version(repo).version == '02.34'
    # In a git archive extracted without .git, VERSION has the expanded tag.
    archive = tmp_path / 'release.zip'
    git(repo, 'archive', '--format=zip', '-o', str(archive), 'HEAD')
    extracted = tmp_path / 'extracted'
    with zipfile.ZipFile(archive) as zf:
        zf.extractall(extracted)
    found = version.app_version(extracted)
    assert (found.version, found.tag, found.why) == ('02.34', 'v2.3.4', '')
    # Also on a commit after the tag (describe produces v2.3.4-1-g<sha>).
    git(repo, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-q', '--allow-empty', '-m', 'after tag')
    archive2 = tmp_path / 'release2.zip'
    git(repo, 'archive', '--format=zip', '-o', str(archive2), 'HEAD')
    extracted2 = tmp_path / 'extracted2'
    with zipfile.ZipFile(archive2) as zf:
        zf.extractall(extracted2)
    found2 = version.app_version(extracted2)
    assert (found2.version, found2.tag, found2.why) == ('02.34', 'v2.3.4', '')


def test_pipeline_passes_the_port_version(make_port):
    make_port('[builder]\ncontent_id = "IV0000-EXMP00001_00-EXAMPLEVITA00000"\napp_version = "01.37"\n')
    assert Pipeline().app_version() == '01.37'
    make_port('[builder]\napp_version = "137"\n')
    with pytest.raises(SystemExit, match=r'XX.YY'):
        Pipeline().app_version()
