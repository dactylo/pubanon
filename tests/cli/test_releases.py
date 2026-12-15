import re
from dataclasses import replace
from pathlib import Path
from typing import Literal

import pytest

from pubanon import _cli, _config
from pubanon._cli import _releases
from pubanon._errors import PubanonError
from pubanon._remote import _host
from pubanon._remote import _releases as policy
from pubanon._snapshots import _candidate, _store
from pubanon._terminal import verbose_context


def _destination() -> _host.Destination:
    return _host.Destination('github', 'owner', 'repo', 'url', 'account', 'private')


def _page(
    *, notes: str = 'old', draft: bool = False, prerelease: bool = False
) -> _host.GitHubRelease:
    return _host.GitHubRelease(
        'v1.2.3', 'Title', notes, 'https://example.invalid/page', draft, prerelease
    )


def _refresh_change(previous: _host.GitHubRelease, notes: bytes) -> policy.ReleaseChange:
    return policy.ReleaseChange(
        'edit',
        _destination(),
        'v1.2.3',
        'a' * 40,
        previous.title,
        notes,
        previous,
        origin=policy._NotesOrigin('section', 'CHANGELOG.md', '1.2.3'),
    )


def test_create_cancellation_never_applies(
    configured_project: tuple[_config.Paths, _config.GlobalConfig, _config.ProjectConfig],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _paths, _global, project = configured_project
    notes_file = tmp_path / 'notes.md'
    notes_file.write_text('notes')

    def _prepare(
        _paths: _config.Paths,
        _g: _config.GlobalConfig,
        _p: _config.ProjectConfig,
        _request: policy.ReleaseRequest,
    ) -> policy.ReleaseChange:
        return policy.ReleaseChange(
            'create', _destination(), 'v1.2.3', 'a' * 40, 'Title', b'notes', None
        )

    def _no_write(
        _paths: _config.Paths,
        _g: _config.GlobalConfig,
        _p: _config.ProjectConfig,
        _change: policy.ReleaseChange,
    ) -> _host.GitHubRelease:
        pytest.fail('cancelled write')

    def _decline(_question: str) -> bool:
        return False

    monkeypatch.setattr(policy, 'prepare_change', _prepare)
    monkeypatch.setattr(_releases, 'confirm', _decline)
    monkeypatch.setattr(policy, 'apply_change', _no_write)
    assert (
        _cli.main(
            [
                'release',
                'create',
                'v1.2.3',
                '--project',
                project.name,
                '--notes-file',
                str(notes_file),
            ]
        )
        == 130
    )


def test_create_keeps_checked_bytes_and_lock_through_confirmation(
    configured_project: tuple[_config.Paths, _config.GlobalConfig, _config.ProjectConfig],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    paths, _global, project = configured_project
    notes_file = tmp_path / 'notes.md'
    original = b'First\r\nSecond\n'
    notes_file.write_bytes(original)
    seen: list[bytes] = []
    commit = 'a' * 40
    _store.candidate_store_path(paths, project.name).mkdir(parents=True)
    page: list[_host.GitHubRelease | None] = [None]

    def _published(_paths: _config.Paths, _name: str) -> tuple[str, dict[str, str]]:
        return commit, {'v1.2.3': commit}

    def _verify(
        _paths: _config.Paths, _g: _config.GlobalConfig, _p: _config.ProjectConfig
    ) -> _host.Destination:
        return _destination()

    def _refs(
        _dest: _host.Destination,
        _paths: _config.Paths,
        _name: str,
        *,
        timeout: float | None = None,
    ) -> _host.RemoteRefs:
        assert timeout is None or 0 < timeout <= 10
        return _host.RemoteRefs(commit, {'v1.2.3': commit})

    def _read(
        _dest: _host.Destination,
        _tag: str,
        *,
        deadline: float | None = None,
    ) -> _host.GitHubRelease | None:
        assert deadline is None or deadline > 0
        return page[0]

    def _confirm(_question: str) -> bool:
        assert 'release' in _question.lower()
        notes_file.write_bytes(b'changed')
        with (
            pytest.raises(PubanonError, match='another pubanon command is running'),
            _config.project_lock(paths, project.name),
        ):
            pass
        return True

    def _write(
        _dest: _host.Destination,
        tag: str,
        *,
        title: str,
        notes: bytes,
        mode: _host._ReleaseCreationMode = 'latest',
    ) -> None:
        assert mode == 'latest'
        seen.append(notes)
        with (
            pytest.raises(PubanonError, match='another pubanon command is running'),
            _config.project_lock(paths, project.name),
        ):
            pass
        page[0] = _host.GitHubRelease(
            tag,
            title,
            notes.decode(),
            'https://example.invalid/page',
            draft=False,
            prerelease=False,
        )

    def _all(_dest: _host.Destination) -> tuple[_host.GitHubRelease, ...]:
        return ()

    monkeypatch.setattr(_candidate, 'published_refs', _published)
    monkeypatch.setattr(_host, 'verify_destination', _verify)
    monkeypatch.setattr(_host, 'ls_remote', _refs)
    monkeypatch.setattr(_host, 'read_release', _read)
    monkeypatch.setattr(_host, 'create_release', _write)
    monkeypatch.setattr(_host, 'all_releases', _all)
    monkeypatch.setattr(_releases, 'confirm', _confirm)
    assert (
        _cli.main(
            [
                'release',
                'create',
                'v1.2.3',
                '--project',
                project.name,
                '--notes-file',
                str(notes_file),
            ]
        )
        == 0
    )
    assert seen == [original]
    rendered = capsys.readouterr().out
    assert 'owner/repo' in rendered
    assert 'private' in rendered
    assert 'a' * 12 in rendered
    assert 'a' * 40 not in rendered
    assert 'First\\x0d\nSecond\n' in rendered
    with verbose_context(enabled=True):
        _releases._preview(
            policy.ReleaseChange(
                'create', _destination(), 'v1.2.3', commit, 'Title', original, None
            )
        )
    assert commit in capsys.readouterr().out


def test_create_preview_names_the_notes_source_and_shows_hints(
    configured_project: tuple[_config.Paths, _config.GlobalConfig, _config.ProjectConfig],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _paths, _global, project = configured_project
    origin = policy._NotesOrigin(
        'link',
        'CHANGELOG.md',
        '1.2.3',
        warning='warning: CHANGELOG.md has no heading for 1.2.3, so the notes only link to it.',
        hints=('line 3 mentions 1.2.3: ## Version 1.2.3',),
    )

    def _prepare(*_args: object) -> policy.ReleaseChange:
        return policy.ReleaseChange(
            'create',
            _destination(),
            'v1.2.3',
            'a' * 40,
            'v1.2.3',
            b'See the [changelog](url).\n',
            None,
            origin=origin,
        )

    def _apply(*_args: object) -> policy._ReleaseResult:
        return policy._ReleaseResult(_page(notes='See the [changelog](url).\n'), written=True)

    monkeypatch.setattr(policy, 'prepare_change', _prepare)
    monkeypatch.setattr(policy, 'apply_change', _apply)
    assert _cli.main(['release', 'create', 'v1.2.3', '--project', project.name, '--yes']) == 0
    rendered = capsys.readouterr().out
    assert re.search(r'Notes:\s+a changelog link only\n', rendered)
    assert (
        'warning: CHANGELOG.md has no heading for 1.2.3, so the notes only link to it.\n'
        '  line 3 mentions 1.2.3: ## Version 1.2.3\n'
    ) in rendered


@pytest.mark.parametrize('draft', [False, True])
def test_create_preview_says_whether_the_page_is_a_draft(
    draft: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    change = policy.ReleaseChange(
        'create', _destination(), 'v1.2.3', 'a' * 40, 'Title', b'', None, draft=draft
    )

    _releases._preview(change)

    out = capsys.readouterr().out
    if draft:
        assert (
            'Confirmation creates a draft, non-prerelease release page. It stays hidden until '
            'your release workflow, or you, publish it.'
        ) in out
    else:
        assert 'Confirmation creates a published, non-prerelease release page.' in out


def test_create_reports_matching_page_without_claiming_write(
    configured_project: tuple[_config.Paths, _config.GlobalConfig, _config.ProjectConfig],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _paths, _global, project = configured_project
    notes_file = tmp_path / 'notes.md'
    notes_file.write_bytes(b'old')

    def _prepare(*_args: object) -> policy.ReleaseChange:
        return policy.ReleaseChange(
            'existing',
            _destination(),
            'v1.2.3',
            'a' * 40,
            'Title',
            b'old',
            _page(),
        )

    def _apply(*_args: object) -> policy._ReleaseResult:
        pytest.fail('matching page was applied')

    def _confirm(_question: str) -> bool:
        pytest.fail('matching page prompted')

    monkeypatch.setattr(policy, 'prepare_change', _prepare)
    monkeypatch.setattr(policy, 'apply_change', _apply)
    monkeypatch.setattr(_releases, 'confirm', _confirm)
    assert (
        _cli.main(
            [
                'release',
                'create',
                'v1.2.3',
                '--project',
                project.name,
                '--notes-file',
                str(notes_file),
            ]
        )
        == 0
    )
    output = capsys.readouterr().out
    assert 'Release page already exists: https://example.invalid/page' in output
    assert 'Release page created:' not in output


def test_create_without_options_previews_defaults_and_missing_changelog_hint(
    configured_project: tuple[_config.Paths, _config.GlobalConfig, _config.ProjectConfig],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _paths, _global, project = configured_project
    prepared: list[policy.ReleaseRequest] = []

    def _prepare(
        _paths: _config.Paths,
        _g: _config.GlobalConfig,
        _p: _config.ProjectConfig,
        request: policy.ReleaseRequest,
    ) -> policy.ReleaseChange:
        prepared.append(request)
        return policy.ReleaseChange(
            'create',
            _destination(),
            request.tag,
            'a' * 40,
            request.tag,
            b'',
            None,
            origin=policy._NotesOrigin('empty'),
        )

    def _apply(*_args: object) -> policy._ReleaseResult:
        return policy._ReleaseResult(_page(notes=''), written=True)

    monkeypatch.setattr(policy, 'prepare_change', _prepare)
    monkeypatch.setattr(policy, 'apply_change', _apply)
    assert _cli.main(['release', 'create', 'v1.2.3', '--project', project.name, '--yes']) == 0
    assert prepared == [policy.ReleaseRequest('create', 'v1.2.3', None, None)]
    rendered = capsys.readouterr().out
    assert 'v1.2.3' in rendered
    assert 'No CHANGELOG.md' in rendered
    assert 'set release_page.changelog' in rendered


def test_edit_can_clear_notes_without_prompt(
    configured_project: tuple[_config.Paths, _config.GlobalConfig, _config.ProjectConfig],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _paths, _global, project = configured_project
    notes_file = tmp_path / 'empty.md'
    notes_file.write_bytes(b'')
    seen: list[bytes] = []

    def _prepare(
        _paths: _config.Paths,
        _g: _config.GlobalConfig,
        _p: _config.ProjectConfig,
        request: policy.ReleaseRequest,
    ) -> policy.ReleaseChange:
        assert request.notes == b''
        assert request.notes_file == notes_file.absolute()
        return policy.ReleaseChange(
            'edit', _destination(), request.tag, 'a' * 40, 'Title', b'', _page()
        )

    def _apply(
        _paths: _config.Paths,
        _g: _config.GlobalConfig,
        _p: _config.ProjectConfig,
        change: policy.ReleaseChange,
    ) -> policy._ReleaseResult:
        seen.append(change.notes)
        return policy._ReleaseResult(_page(notes=''), written=True)

    def _unexpected_confirm(_question: str) -> bool:
        pytest.fail('--yes prompted')

    monkeypatch.setattr(policy, 'prepare_change', _prepare)
    monkeypatch.setattr(policy, 'apply_change', _apply)
    monkeypatch.setattr(_releases, 'confirm', _unexpected_confirm)
    assert (
        _cli.main(
            [
                'release',
                'edit',
                'v1.2.3',
                '--project',
                project.name,
                '--notes-file',
                str(notes_file),
                '--yes',
            ]
        )
        == 0
    )
    assert seen == [b'']


@pytest.mark.parametrize(
    ('title', 'notes', 'expected'),
    [
        ('Title', b'new', "Confirmation updates this page's notes."),
        ('New title', b'old', "Confirmation updates this page's title."),
        ('New title', b'new', "Confirmation updates this page's title and notes."),
    ],
)
def test_edit_preview_names_only_the_fields_that_change(
    title: str, notes: bytes, expected: str, capsys: pytest.CaptureFixture[str]
) -> None:
    change = policy.ReleaseChange(
        'edit', _destination(), 'v1.2.3', 'a' * 40, title, notes, _page(notes='old')
    )

    _releases._preview(change)

    assert capsys.readouterr().out.rstrip('\n').endswith(expected)


@pytest.mark.parametrize(
    'case',
    [
        (True, 'create', True, 'Release page created: https://example.invalid/page (draft)', True),
        (True, 'create', False, 'Release page created: https://example.invalid/page', False),
        (
            True,
            'existing',
            True,
            'Release page already exists: https://example.invalid/page (draft)',
            True,
        ),
        (
            False,
            'existing',
            True,
            'Release page already exists: https://example.invalid/page (draft)',
            False,
        ),
    ],
)
def test_create_reports_the_observed_page_status(
    configured_project: tuple[_config.Paths, _config.GlobalConfig, _config.ProjectConfig],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: tuple[bool, Literal['create', 'existing'], bool, str, bool],
) -> None:
    drafts, operation, draft, message, guided = case
    paths, _global, project = configured_project
    _config.save_project(
        paths,
        replace(project, release_page=_config.ReleasePageSettings(enabled=True, draft=drafts)),
    )
    page = _page(draft=draft)

    def _prepare(*_args: object) -> policy.ReleaseChange:
        return policy.ReleaseChange(
            operation,
            _destination(),
            'v1.2.3',
            'a' * 40,
            'Title',
            b'old',
            page if operation == 'existing' else None,
            draft=drafts,
        )

    def _apply(*_args: object) -> policy._ReleaseResult:
        return policy._ReleaseResult(page, written=True)

    monkeypatch.setattr(policy, 'prepare_change', _prepare)
    monkeypatch.setattr(policy, 'apply_change', _apply)
    assert _cli.main(['release', 'create', 'v1.2.3', '--project', project.name, '--yes']) == 0

    out = capsys.readouterr().out
    assert f'{message}\n' in out
    assert ('rerun the workflow or publish the page on GitHub' in out) is guided


def test_edit_refresh_notes_applies_requested_title_when_notes_are_unchanged(
    configured_project: tuple[_config.Paths, _config.GlobalConfig, _config.ProjectConfig],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _paths, _global, project = configured_project
    applied: list[str] = []

    def _prepare(
        _paths: _config.Paths,
        _g: _config.GlobalConfig,
        _p: _config.ProjectConfig,
        request: policy.ReleaseRequest,
    ) -> policy.ReleaseChange:
        assert request.refresh_notes
        assert request.title is not None
        return replace(_refresh_change(_page(notes='same\n'), b'same\n'), title=request.title)

    def _apply(
        _paths: _config.Paths,
        _g: _config.GlobalConfig,
        _p: _config.ProjectConfig,
        change: policy.ReleaseChange,
    ) -> policy._ReleaseResult:
        applied.append(change.title)
        return policy._ReleaseResult(_page(notes='same\n'), written=True)

    monkeypatch.setattr(policy, 'prepare_change', _prepare)
    monkeypatch.setattr(policy, 'apply_change', _apply)
    argv = ['release', 'edit', 'v1.2.3', '--project', project.name]
    argv += ['--title', 'New title', '--refresh-notes', '--yes']
    assert _cli.main(argv) == 0
    assert applied == ['New title']


def test_edit_refresh_notes_changes_nothing_but_explains_link_only_notes(
    configured_project: tuple[_config.Paths, _config.GlobalConfig, _config.ProjectConfig],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _paths, _global, project = configured_project
    link = 'See the [changelog](url).\n'
    origin = policy._NotesOrigin(
        'link',
        'CHANGELOG.md',
        '1.2.3',
        warning='warning: CHANGELOG.md has no heading for 1.2.3, so the notes only link to it.',
        hints=('line 3 mentions 1.2.3: ## Version 1.2.3',),
    )

    def _prepare(*_args: object) -> policy.ReleaseChange:
        return replace(_refresh_change(_page(notes=link), link.encode()), origin=origin)

    def _unexpected_apply(*_args: object) -> policy._ReleaseResult:
        pytest.fail('an unchanged page was edited')

    monkeypatch.setattr(policy, 'prepare_change', _prepare)
    monkeypatch.setattr(policy, 'apply_change', _unexpected_apply)
    assert (
        _cli.main(['release', 'edit', 'v1.2.3', '--project', project.name, '--refresh-notes']) == 0
    )
    assert (
        'warning: CHANGELOG.md has no heading for 1.2.3, so the notes only link to it.\n'
        '  line 3 mentions 1.2.3: ## Version 1.2.3\n'
        'Nothing to change: the release page already has these notes and this title.\n'
    ) in capsys.readouterr().out


@pytest.mark.parametrize('draft', [False, True])
def test_edit_refresh_notes_shows_current_and_new_notes(
    configured_project: tuple[_config.Paths, _config.GlobalConfig, _config.ProjectConfig],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    draft: bool,
) -> None:
    _paths, _global, project = configured_project
    requests: list[policy.ReleaseRequest] = []

    def _prepare(
        _paths: _config.Paths,
        _g: _config.GlobalConfig,
        _p: _config.ProjectConfig,
        request: policy.ReleaseRequest,
    ) -> policy.ReleaseChange:
        requests.append(request)
        return _refresh_change(_page(notes='old', draft=draft), b'- A thing.\n')

    def _apply(*_args: object) -> policy._ReleaseResult:
        return policy._ReleaseResult(_page(notes='- A thing.\n', draft=draft), written=True)

    monkeypatch.setattr(policy, 'prepare_change', _prepare)
    monkeypatch.setattr(policy, 'apply_change', _apply)
    assert (
        _cli.main(
            ['release', 'edit', 'v1.2.3', '--project', project.name, '--refresh-notes', '--yes']
        )
        == 0
    )
    assert requests == [
        policy.ReleaseRequest('edit', 'v1.2.3', None, None, None, refresh_notes=True)
    ]
    rendered = capsys.readouterr().out
    assert re.search(r'Current notes:\s*\nold\n', rendered)
    assert re.search(
        r'New notes:\s+the 1\.2\.3 section of CHANGELOG\.md and a changelog link\n- A thing\.\n',
        rendered,
    )
    marker = ' (draft)' if draft else ''
    assert f'Release page edited: https://example.invalid/page{marker}\n' in rendered


def test_edit_that_changes_nothing_never_writes(
    configured_project: tuple[_config.Paths, _config.GlobalConfig, _config.ProjectConfig],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _paths, _global, project = configured_project

    def _prepare(
        _paths: _config.Paths,
        _g: _config.GlobalConfig,
        _p: _config.ProjectConfig,
        request: policy.ReleaseRequest,
    ) -> policy.ReleaseChange:
        assert request.title is not None
        return policy.ReleaseChange(
            'edit', _destination(), 'v1.2.3', 'a' * 40, request.title, b'old', _page(notes='old')
        )

    def _unexpected_apply(*_args: object) -> policy._ReleaseResult:
        pytest.fail('an unchanged page was edited')

    monkeypatch.setattr(policy, 'prepare_change', _prepare)
    monkeypatch.setattr(policy, 'apply_change', _unexpected_apply)
    argv = ['release', 'edit', 'v1.2.3', '--project', project.name, '--title', 'Title', '--yes']
    assert _cli.main(argv) == 0
    assert capsys.readouterr().out == (
        'Nothing to change: the release page already has these notes and this title.\n'
    )


def test_empty_list_is_success(
    configured_project: tuple[_config.Paths, _config.GlobalConfig, _config.ProjectConfig],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _paths, _global, project = configured_project

    def _verify(
        _paths: _config.Paths, _g: _config.GlobalConfig, _p: _config.ProjectConfig
    ) -> _host.Destination:
        return _destination()

    def _list(_dest: _host.Destination, *, limit: int) -> tuple[_host.GitHubRelease, ...]:
        assert limit == 30
        return ()

    monkeypatch.setattr(_host, 'verify_destination', _verify)
    monkeypatch.setattr(_host, 'list_releases', _list)
    assert _cli.main(['release', 'list', '--project', project.name]) == 0
    assert 'No release pages' in capsys.readouterr().out


def test_list_and_show_use_verified_destination_without_local_publication(
    configured_project: tuple[_config.Paths, _config.GlobalConfig, _config.ProjectConfig],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _paths, _global, project = configured_project

    def _verify(
        _paths: _config.Paths, _g: _config.GlobalConfig, _p: _config.ProjectConfig
    ) -> _host.Destination:
        return _destination()

    def _list(dest: _host.Destination, *, limit: int) -> tuple[_host.GitHubRelease, ...]:
        assert dest == _destination()
        assert limit == 7
        return (_page(draft=True, prerelease=True),)

    def _read(dest: _host.Destination, tag: str) -> _host.GitHubRelease:
        assert dest == _destination()
        assert tag == 'v1.2.3'
        return _page(notes='full\n\x1b[31mnotes')

    monkeypatch.setattr(_host, 'verify_destination', _verify)
    monkeypatch.setattr(_host, 'list_releases', _list)
    monkeypatch.setattr(_host, 'read_release', _read)
    assert _cli.main(['release', 'list', '--project', project.name, '--limit', '7']) == 0
    listed = capsys.readouterr().out
    assert 'owner/repo' in listed
    assert re.search(r'Limit:\s+7\b', listed)
    assert 'draft' in listed
    assert 'prerelease' in listed
    assert 'v1.2.3' in listed
    assert _cli.main(['release', 'show', 'v1.2.3', '--project', project.name]) == 0
    shown = capsys.readouterr().out
    assert 'full\n\\x1b[31mnotes' in shown
    assert 'https://example.invalid/page' in shown


@pytest.mark.parametrize('content', [b'\xff', None])
def test_notes_file_errors_precede_write(
    content: bytes | None,
    configured_project: tuple[_config.Paths, _config.GlobalConfig, _config.ProjectConfig],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _paths, _global, project = configured_project
    notes_file = tmp_path / 'notes.md'
    if content is not None:
        notes_file.write_bytes(content)

    def _no_prepare(
        _paths: _config.Paths,
        _g: _config.GlobalConfig,
        _p: _config.ProjectConfig,
        _request: policy.ReleaseRequest,
    ) -> policy.ReleaseChange:
        pytest.fail('invalid input reached policy')

    monkeypatch.setattr(policy, 'prepare_change', _no_prepare)
    assert (
        _cli.main(
            [
                'release',
                'create',
                'v1.2.3',
                '--project',
                project.name,
                '--notes-file',
                str(notes_file),
            ]
        )
        == 1
    )
    assert 'notes' in capsys.readouterr().err.lower()
