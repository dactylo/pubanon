import re
import shlex
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Literal, Never

import pytest

from pubanon import _config, _gate
from pubanon._cli import _arguments
from pubanon._errors import ObservationTimeoutError, OperationCanceled, PubanonError
from pubanon._remote import _host, _releases
from pubanon._snapshots import _candidate, _records, _store
from pubanon._snapshots._source import PinnedSource
from pubanon._terminal import escape
from tests._git import git_text
from tests._setup import make_global_config, make_paths, make_project_config
from tests.snapshots.test_candidate import record_withdrawn_name

_LINK = 'https://github.com/public-owner/public-repo/blob/v1.2.3/CHANGELOG.md'
_NO_HEADING = 'warning: CHANGELOG.md has no heading for 1.2.3, so the notes only link to it.'
_SECTIONED = (
    b'# Changelog\n\n## 1.2.3 (2026-10-20)\n\n### Added\n\n- A thing.\n\n'
    b'## 1.2.2 (2026-10-01)\n\n- Older.\n'
)

_TAG = 'v1.2.3'
type _Context = tuple[_config.Paths, _config.GlobalConfig, _config.ProjectConfig, Host]
type _Outcome = Literal['normal', 'missing', 'notes', 'status', 'tag', 'read-error']


@dataclass
class _Clock:
    now: float = 100.0
    waits: list[float] = field(default_factory=list[float])

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.now += seconds


@dataclass
class Host:
    destination: _host.Destination
    commit: str
    page: _host.GitHubRelease | None = None
    writes: list[tuple[str, str, bytes]] = field(default_factory=list[tuple[str, str, bytes]])
    after_write: _Outcome = 'normal'
    write_error: BaseException | None = None
    pages: tuple[_host.GitHubRelease, ...] = ()
    scans: int = 0
    latest: list[bool] = field(default_factory=list[bool])
    drafts: list[bool] = field(default_factory=list[bool])
    stale: list[_host.GitHubRelease | None] = field(
        default_factory=list[_host.GitHubRelease | None]
    )
    deadlines: list[float] = field(default_factory=list[float])
    timeouts: list[float] = field(default_factory=list[float])
    clock: _Clock = field(default_factory=_Clock)
    read_seconds: float = 0
    tag_seconds: float = 0
    read_error: BaseException | None = None
    tag: str = _TAG

    def _write(self, dest: _host.Destination, tag: str, *, title: str, notes: bytes) -> None:
        assert dest == self.destination
        assert tag == self.tag
        self.writes.append((tag, title, notes))
        if self.write_error is not None:
            raise self.write_error
        previous = self.page
        self.page = _host.GitHubRelease(
            tag,
            title,
            notes.decode(),
            'https://example.invalid/release',
            previous.draft if previous else (self.drafts[-1] if self.drafts else False),
            previous.prerelease if previous else False,
        )
        if self.after_write == 'missing':
            self.page = None
        elif self.after_write == 'notes':
            self.page = replace(self.page, notes='different')
        elif self.after_write == 'status':
            self.page = replace(self.page, draft=not self.page.draft)
        elif self.after_write == 'tag':
            self.commit = 'b' * 40

    def all(self, dest: _host.Destination) -> tuple[_host.GitHubRelease, ...]:
        assert dest == self.destination
        self.scans += 1
        return (*self.pages, *((self.page,) if self.page is not None else ()))

    def edit(self, dest: _host.Destination, tag: str, *, title: str, notes: bytes) -> None:
        assert self.page is not None, 'edit requires an existing release'
        self._write(dest, tag, title=title, notes=notes)

    def read(
        self, dest: _host.Destination, tag: str, *, deadline: float | None = None
    ) -> _host.GitHubRelease | None:
        assert dest == self.destination
        assert tag == self.tag
        if deadline is not None:
            assert self.clock.now < deadline
            self.deadlines.append(deadline)
            self.clock.now += min(self.read_seconds, deadline - self.clock.now)
            if self.read_error is not None:
                raise self.read_error
            if self.clock.now >= deadline:
                raise ObservationTimeoutError
            if self.stale:
                return self.stale.pop(0)
        if self.writes and self.after_write == 'read-error':
            raise PubanonError('read failed\x1b[31m')
        return self.page

    def refs(
        self, dest: _host.Destination, *_args: object, timeout: float | None = None
    ) -> _host.RemoteRefs:
        assert dest == self.destination
        if timeout is not None:
            self.timeouts.append(timeout)
            self.clock.now += min(self.tag_seconds, timeout)
            if self.tag_seconds >= timeout:
                raise ObservationTimeoutError
        return _host.RemoteRefs(self.commit, {self.tag: self.commit})

    def create(
        self,
        dest: _host.Destination,
        tag: str,
        *,
        title: str,
        notes: bytes,
        mode: _host._ReleaseCreationMode = 'latest',
    ) -> None:
        assert self.page is None, 'create requires an absent release'
        self.latest.append(mode == 'latest')
        self.drafts.append(mode == 'draft')
        self._write(dest, tag, title=title, notes=notes)

    def verify_destination(self, *_args: object) -> _host.Destination:
        return self.destination


@dataclass(frozen=True)
class _PageContext:
    paths: _config.Paths
    global_config: _config.GlobalConfig
    project: _config.ProjectConfig
    record: _records.CandidateRecord
    release_page: _releases.PageRequest = field(default_factory=_releases.PageRequest)


def _drafting(context: _Context) -> _Context:
    paths, g, p, host = context
    page = _config.ReleasePageSettings(enabled=True, draft=True)
    return paths, g, replace(p, release_page=page), host


def _listed(tag: str, *, draft: bool) -> _host.GitHubRelease:
    return _host.GitHubRelease(
        tag, tag, '', f'https://example.invalid/{tag}', draft=draft, prerelease=False
    )


def _matching(change: _releases.ReleaseChange) -> _host.GitHubRelease:
    return _host.GitHubRelease(
        change.tag,
        change.title,
        change.notes.decode(),
        'https://example.invalid/page',
        draft=False,
        prerelease=False,
    )


def _page_context(context: _Context) -> tuple[_PageContext, Host]:
    paths, g, project, host = context
    project = replace(project, release_page=_config.ReleasePageSettings(enabled=True))
    host.destination = replace(
        host.destination, url=_host.repository_url(project.owner, project.repo)
    )
    record = _records.CandidateRecord(
        commit=host.commit,
        tree='b' * 40,
        snapshot_digest='c' * 64,
        tag_intent=_TAG,
        fingerprint=_config.fingerprint(g, project),
        pinned=PinnedSource('d' * 40, 'ref', 'refs/heads/main', 'd' * 40),
        destination=_records.RecordedDestination(
            project.host, project.owner, project.repo, project.visibility, g.accounts[project.host]
        ),
        prestate_main=None,
        prestate_tags={},
        state=_candidate.STATE_RETAINED,
        message='Public snapshot',
    )
    return _PageContext(paths, g, project, record), host


def _page_plan(ctx: _PageContext) -> _releases.PagePlan:
    return _releases.plan_publication_page(
        ctx.paths, ctx.global_config, ctx.project, ctx.record, ctx.release_page
    )


def _release_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, published: bool
) -> _Context:
    paths = make_paths(tmp_path)
    g = replace(
        make_global_config(),
        anon_name='Publisher',
        anon_email='publisher@example.invalid',
        accounts={'github': 'publisher'},
    )
    p = replace(
        make_project_config(tmp_path / 'source'),
        name='example',
        owner='public-owner',
        visibility='public',
        hygiene_terms=('internal-only',),
        self_publication=False,
    )
    commit = 'a' * 40
    if published:
        store = _store.candidate_store_path(paths, p.name)
        store.mkdir(parents=True)
        git_text(store, 'init', '--bare', '-q')
        tree = git_text(store, 'mktree', input_bytes=b'')
        commit = git_text(store, 'commit-tree', tree, input_bytes=b'Published snapshot\n')
        git_text(store, 'update-ref', 'refs/heads/main', commit)
        git_text(store, 'update-ref', f'refs/tags/{_TAG}', commit)
    host = Host(
        _host.Destination(
            'github', p.owner, p.repo, 'https://example.invalid/repo.git', 'publisher', 'public'
        ),
        commit,
    )
    monkeypatch.setattr(_host, 'verify_destination', host.verify_destination)
    monkeypatch.setattr(_host, 'ls_remote', host.refs)
    monkeypatch.setattr(_host, 'read_release', host.read)
    monkeypatch.setattr(_host, 'all_releases', host.all)
    monkeypatch.setattr(_releases, '_monotonic', host.clock.monotonic)
    monkeypatch.setattr(_releases, '_sleep', host.clock.sleep)
    monkeypatch.setattr(_host, 'create_release', host.create)
    monkeypatch.setattr(_host, 'edit_release', host.edit)
    return paths, g, p, host


@pytest.fixture
def literal_release_context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Context:
    return _release_context(tmp_path, monkeypatch, published=False)


@pytest.fixture
def release_context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Context:
    return _release_context(tmp_path, monkeypatch, published=True)


@pytest.fixture
def page_context(release_context: _Context) -> tuple[_PageContext, Host]:
    return _page_context(release_context)


@pytest.fixture
def literal_page_context(literal_release_context: _Context) -> tuple[_PageContext, Host]:
    return _page_context(literal_release_context)


def _prepare(
    context: _Context,
    *,
    operation: Literal['create', 'edit'] = 'create',
    title: str | None = None,
    notes: bytes | None = b'Public notes\r\n',
    tag: str = _TAG,
) -> _releases.ReleaseChange:
    paths, g, p, _host_facts = context
    return _releases.prepare_change(
        paths, g, p, _releases.ReleaseRequest(operation, tag, title, notes)
    )


def _publish_changelog(
    context: _Context, path: str = 'CHANGELOG.md', data: bytes = b'Published notes\n'
) -> None:
    paths, _g, p, host = context
    store = _store.candidate_store_path(paths, p.name)
    blob = git_text(store, 'hash-object', '-w', '--stdin', input_bytes=data)
    tree = git_text(store, 'mktree', input_bytes=f'100644 blob {blob}\t{path}\n'.encode())
    host.commit = git_text(store, 'commit-tree', tree, input_bytes=b'Published snapshot\n')
    git_text(store, 'update-ref', 'refs/heads/main', host.commit)
    git_text(store, 'update-ref', f'refs/tags/{_TAG}', host.commit)


def _replaced_page_context(
    page_context: tuple[_PageContext, Host], notes: str
) -> tuple[_PageContext, Host]:
    ctx, host = page_context
    _publish_changelog((ctx.paths, ctx.global_config, ctx.project, host), data=_SECTIONED)
    old = 'e' * 40
    record = replace(
        ctx.record,
        commit=host.commit,
        replaces=old,
        replace_scope='one',
        prestate_main=old,
        prestate_tags={_TAG: old},
        tip=host.commit,
        poststate_tags={_TAG: host.commit},
    )
    host.page = _host.GitHubRelease(
        _TAG,
        'Version 1.2.3',
        notes,
        'https://example.invalid/release',
        draft=True,
        prerelease=False,
    )
    return replace(ctx, record=record), host


def test_absence_exhausts_budget_and_preserves_recovery(release_context: _Context) -> None:
    paths, g, p, host = release_context
    request = _releases.ReleaseRequest(
        'create', _TAG, 'Explicit title', b'Public notes\r\n', paths.data_dir / 'checked notes.md'
    )
    change = _releases.prepare_change(paths, g, p, request)
    host.after_write = 'missing'
    with pytest.raises(_releases._ReleaseOutcomeUnknownError, match='could not verify') as caught:
        _releases.apply_change(paths, g, p, change)
    assert host.clock.now == 110.0
    assert host.clock.waits == [0.5, 1.0, 2.0, 4.0, 2.5]
    assert len(host.writes) == 1
    assert shlex.split(caught.value.recovery or '') == [
        'pubanon',
        'release',
        'create',
        _TAG,
        '--title',
        'Explicit title',
        '--notes-file',
        str(paths.data_dir / 'checked notes.md'),
        '--project=example',
    ]
    host.page = _matching(change)
    assert _releases.prepare_change(paths, g, p, request).operation == 'existing'


def test_complete_conflicting_page_recommends_show_and_edit(release_context: _Context) -> None:
    paths, g, p, host = release_context
    change = _prepare(release_context)
    host.page = replace(_matching(change), notes='Different')
    plan = _releases.PagePlan('create', 'new', tag=_TAG, change=change)
    with pytest.raises(PubanonError, match='the release page was not created') as caught:
        _releases.complete_publication_page(paths, g, p, plan)
    assert 'code was published' in (caught.value.fact or '')
    assert 'notes line 1' in (caught.value.fact or '')
    recovery = caught.value.recovery or ''
    assert f'release show {_TAG}' in recovery
    assert f'release edit {_TAG}' in recovery
    assert '--refresh-notes' in recovery
    assert 'release create' not in recovery
    assert host.writes == []


@pytest.mark.parametrize('published_first', [False, True])
def test_complete_draft_creation_reports_the_observed_status(
    release_context: _Context, *, published_first: bool
) -> None:
    context = _drafting(release_context)
    paths, g, p, host = context
    change = _prepare(context)
    if published_first:
        # The release workflow published the draft before pubanon read it back.
        host.after_write = 'status'

    outcome = _releases.complete_publication_page(
        paths, g, p, _releases.PagePlan('create', 'new', tag=_TAG, change=change)
    )

    assert host.drafts == [True]
    assert outcome == _releases._PageOutcome(
        'created', 'https://example.invalid/release', draft=not published_first
    )


def test_complete_inactive_page_does_not_access_host(
    literal_release_context: _Context, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths, g, p, host = literal_release_context

    def _unexpected(*_args: object) -> None:
        pytest.fail('inactive completion accessed host')

    monkeypatch.setattr(_host, 'verify_destination', _unexpected)
    assert _releases.complete_publication_page(
        paths, g, p, _releases.PagePlan('none', 'disabled')
    ) == _releases._PageOutcome('none', None)
    assert host.writes == []


def test_complete_kept_page_retains_custom_draft(release_context: _Context) -> None:
    paths, g, p, host = release_context
    host.page = replace(_matching(_prepare(release_context)), title='Custom', draft=True)
    plan = _releases.PagePlan('keep', 'exists', tag=_TAG, existing=host.page)
    assert _releases.complete_publication_page(paths, g, p, plan) == _releases._PageOutcome(
        'kept', host.page.url, draft=True
    )
    assert host.writes == []


def test_complete_preexisting_matching_page_reports_existing(release_context: _Context) -> None:
    paths, g, p, host = release_context
    change = _prepare(release_context)
    host.page = _matching(change)
    plan = _releases.PagePlan('keep', 'matches', tag=_TAG, existing=host.page, change=change)
    assert _releases.complete_publication_page(paths, g, p, plan) == _releases._PageOutcome(
        'existing', host.page.url
    )
    assert host.writes == []


def test_conflicting_page_appearing_before_write_refuses(release_context: _Context) -> None:
    paths, g, p, host = release_context
    change = _prepare(release_context)
    host.page = replace(_matching(change), notes='Different')
    with pytest.raises(PubanonError) as caught:
        _releases.apply_change(paths, g, p, change)
    assert 'notes line 1' in (caught.value.fact or '')
    assert f'release show {_TAG}' in (caught.value.recovery or '')
    assert f'release edit {_TAG}' in (caught.value.recovery or '')
    assert host.scans == 1
    assert host.writes == []


def test_create_preserves_checked_bytes_and_verifies_result(release_context: _Context) -> None:
    paths, g, p, host = release_context
    change = _prepare(release_context)
    assert change.commit == host.commit
    assert change.title == _TAG
    assert host.writes == []
    result = _releases.apply_change(paths, g, p, change)
    assert host.writes == [(_TAG, _TAG, b'Public notes\r\n')]
    assert host.page is not None
    assert result == _releases._ReleaseResult(host.page, written=True)


def test_create_rechecks_absence_without_rewriting(release_context: _Context) -> None:
    paths, g, p, host = release_context
    change = _prepare(release_context)
    host.stale = [None, None, None]
    result = _releases.apply_change(paths, g, p, change)
    assert host.page is not None
    assert result == _releases._ReleaseResult(host.page, written=True)
    assert host.writes == [(change.tag, change.title, change.notes)]
    assert host.clock.waits == [0.5, 1.0, 2.0]
    assert host.deadlines == [110.0] * 4
    assert host.timeouts == [10.0]


def test_create_refuses_existing_page_and_edit_requires_page(release_context: _Context) -> None:
    host = release_context[3]
    with pytest.raises(PubanonError, match='does not exist'):
        _prepare(release_context, operation='edit')
    expected = _prepare(release_context)
    host.page = _matching(expected)
    matching = _prepare(release_context)
    assert matching.operation == 'existing'
    assert matching.previous == host.page
    host.page = replace(host.page, title='Different', notes='Different', draft=True)
    with pytest.raises(PubanonError, match='different') as caught:
        _prepare(release_context)
    assert 'title' in (caught.value.fact or '')
    assert 'notes line 1' in (caught.value.fact or '')
    assert 'draft' in (caught.value.fact or '')
    assert 'release show' in (caught.value.recovery or '')
    assert 'release edit' in (caught.value.recovery or '')
    assert '--title' in (caught.value.recovery or '')
    assert '--refresh-notes' in (caught.value.recovery or '')
    assert 'GitHub' in (caught.value.recovery or '')
    assert host.writes == []


def test_creation_preview_names_the_notes_source_and_warns(
    release_context: _Context, capsys: pytest.CaptureFixture[str]
) -> None:
    paths, _g, p, host = release_context
    _publish_changelog(release_context, data=_SECTIONED)
    _releases._show_creation(_releases._render_page(paths, p, _TAG, host.commit), draft=False)
    out = capsys.readouterr().out
    assert 'create "v1.2.3" with the 1.2.3 section of CHANGELOG.md and a changelog link' in out

    _publish_changelog(release_context, data=b'## Version 1.2.3\n- a\n')
    _releases._show_creation(_releases._render_page(paths, p, _TAG, host.commit), draft=True)
    out = capsys.readouterr().out
    assert 'create draft "v1.2.3" with a changelog link only' in out
    assert f'{_NO_HEADING}\n  line 1 mentions 1.2.3: ## Version 1.2.3\n' in out


def test_creation_retry_keeps_option_like_title() -> None:
    command = _releases.create_command('example', _TAG, title='--yes')
    args = _arguments.build_parser().parse_args(shlex.split(command)[1:])
    assert args.title == '--yes'
    assert not args.yes


def test_draft_creation_requests_a_draft_and_reads_it_back(release_context: _Context) -> None:
    context = _drafting(release_context)
    paths, g, p, host = context
    change = _prepare(context)
    assert change.draft

    result = _releases.apply_change(paths, g, p, change)

    assert host.drafts == [True]
    assert result.written
    assert result.page.draft


def test_draft_ignores_higher_published_page_when_choosing_create_mode(
    release_context: _Context,
) -> None:
    context = _drafting(release_context)
    paths, g, p, host = context
    host.tag = 'v0.9.0'
    git_text(
        _store.candidate_store_path(paths, p.name), 'update-ref', 'refs/tags/v0.9.0', host.commit
    )
    host.pages = (_host.GitHubRelease('v0.10.0', 'Title', '', '', draft=False, prerelease=False),)
    change = _prepare(context, tag=host.tag)

    result = _releases.apply_change(paths, g, p, change)

    assert result.page.draft
    assert host.drafts == [True]


def test_edit_rechecks_previous_page(release_context: _Context) -> None:
    paths, g, p, host = release_context
    host.page = _matching(_prepare(release_context))
    change = _prepare(release_context, operation='edit', title='New title')
    host.stale = [host.page, host.page]
    result = _releases.apply_change(paths, g, p, change)
    assert result.page.title == 'New title'
    assert result.written
    assert host.clock.waits == [0.5, 1.0]
    assert host.scans == 0
    assert len(host.writes) == 1


def test_failed_replacement_lookup_keeps_notes_for_either_page_outcome(
    page_context: tuple[_PageContext, Host], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ctx, _host_facts = _replaced_page_context(page_context, 'Old notes.')
    notes_file = tmp_path / 'updated notes.md'
    request = _releases.PageRequest(notes=b'New notes.', notes_file=notes_file)

    def _fail(_dest: _host.Destination) -> tuple[_host.GitHubRelease, ...]:
        raise PubanonError('lookup failed')

    monkeypatch.setattr(_host, 'all_releases', _fail)
    with pytest.raises(PubanonError) as caught:
        _page_plan(replace(ctx, release_page=request))
    recovery = caught.value.recovery or ''
    assert '--no-release-page' in recovery
    assert '--release-notes-file' in recovery
    for operation in ('create', 'edit'):
        command = f'pubanon release {operation} v1.2.3'
        path = shlex.quote(str(notes_file))
        assert f'{command} --notes-file {path} --project=example' in recovery


def test_failed_scan_never_writes(
    release_context: _Context, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths, g, p, host = release_context
    change = _prepare(release_context)

    def _failed(_dest: _host.Destination) -> tuple[_host.GitHubRelease, ...]:
        raise PubanonError('scan failed')

    monkeypatch.setattr(_host, 'all_releases', _failed)
    with pytest.raises(PubanonError, match='scan failed'):
        _releases.apply_change(paths, g, p, change)
    assert host.writes == []


def test_matching_page_appearing_before_write_succeeds(release_context: _Context) -> None:
    paths, g, p, host = release_context
    change = _prepare(release_context)
    host.page = _matching(change)
    result = _releases.apply_change(paths, g, p, change)
    assert result == _releases._ReleaseResult(host.page, written=False)
    assert host.scans == 1
    assert host.writes == []


def test_metadata_findings_refuse_unknown_match_location(monkeypatch: pytest.MonkeyPatch) -> None:
    def _missing_span(_data: bytes, _term: str) -> None:
        return None

    monkeypatch.setattr(_gate, 'first_match', _missing_span)
    with pytest.raises(PubanonError, match='gate match location could not be determined'):
        _releases.release_metadata_findings(
            {_gate.RuleClass.IDENTITY_CRITICAL: ('private',)},
            tag='v1.2.3',
            title='private',
            notes=b'Public',
        )


def test_page_existing_ignores_unused_defaults_and_matches_supplied_notes(
    literal_page_context: tuple[_PageContext, Host],
) -> None:
    ctx, host = literal_page_context
    host.page = _host.GitHubRelease(
        'v1.2.3', 'v1.2.3', 'notes', 'https://example.invalid/page', draft=False, prerelease=False
    )
    ctx = replace(
        ctx,
        project=replace(
            ctx.project,
            release_page=_config.ReleasePageSettings(enabled=True, changelog='missing'),
        ),
    )
    assert _page_plan(ctx).reason == 'exists'
    assert (
        _page_plan(replace(ctx, release_page=_releases.PageRequest(notes=b'notes'))).reason
        == 'matches'
    )
    with pytest.raises(PubanonError) as caught:
        _page_plan(
            replace(
                ctx,
                release_page=_releases.PageRequest(
                    notes=b'different', notes_file=ctx.paths.data_dir / 'new notes.md'
                ),
            )
        )
    assert 'release show v1.2.3 --project=example' in caught.value.render()
    assert 'release edit v1.2.3 --notes-file' in caught.value.render()
    assert str(ctx.paths.data_dir / 'new notes.md') in shlex.split(caught.value.recovery or '')
    assert host.writes == []


def test_page_lookup_failure_has_skip_recovery(
    literal_page_context: tuple[_PageContext, Host], monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, _host_facts = literal_page_context

    def _fail(_dest: _host.Destination) -> tuple[_host.GitHubRelease, ...]:
        raise PubanonError('lookup failed')

    monkeypatch.setattr(_host, 'all_releases', _fail)
    with pytest.raises(PubanonError) as caught:
        _page_plan(ctx)
    recovery = caught.value.recovery or ''
    assert 'rerun with --no-release-page' in recovery
    assert 'pubanon release create v1.2.3 --project=example' in recovery
    assert 'pubanon publish' not in recovery


def test_page_plan_keeping_a_page_lists_no_waiting_drafts(
    literal_page_context: tuple[_PageContext, Host],
) -> None:
    ctx, host = literal_page_context
    host.pages = (_listed('v1.0.0', draft=True),)
    host.page = _listed(_TAG, draft=False)

    plan = _page_plan(ctx)

    assert (plan.action, plan.waiting) == ('keep', ())


def test_page_plan_lists_lower_version_drafts_oldest_first(
    page_context: tuple[_PageContext, Host],
) -> None:
    ctx, host = page_context
    host.pages = (
        _listed('v1.0.0', draft=True),
        _listed('v2.0.0', draft=True),
        _listed('v0.10.0', draft=True),
        _listed('v1.1.0', draft=False),
        _listed('v0.9.0', draft=True),
        _listed('nightly', draft=True),
    )

    plan = _page_plan(ctx)

    assert (plan.action, plan.waiting) == ('create', ('v0.9.0', 'v0.10.0', 'v1.0.0'))
    assert host.scans == 1


def test_page_preview_supplied_file(
    literal_page_context: tuple[_PageContext, Host], capsys: pytest.CaptureFixture[str]
) -> None:
    ctx, _host_facts = literal_page_context
    path = ctx.paths.data_dir / 'notes.md'
    ctx = replace(
        ctx, release_page=_releases.PageRequest(notes=b'full\r\nlast\n', notes_file=path)
    )
    _releases.show_page_plan(_page_plan(ctx))
    out = capsys.readouterr().out
    assert 'create "v1.2.3" with notes from ' in out
    assert 'notes.md' in out
    assert 'full\\x0d\nlast\n' in out


def test_page_replacement_uses_correction_tag_not_replayed_tags(
    page_context: tuple[_PageContext, Host],
) -> None:
    ctx, host = page_context
    record = replace(
        ctx.record,
        tag_intent=None,
        replaces='a' * 40,
        replace_scope='one',
        prestate_main='b' * 40,
        tip='c' * 40,
        poststate_tags={'v1.0.0': ctx.record.commit, 'v2.0.0': 'c' * 40},
    )
    ctx = replace(ctx, record=record)
    assert _releases.page_tags(record) == ('v1.0.0',)
    plan = _page_plan(ctx)
    assert plan.tag == 'v1.0.0'
    assert plan.change is not None
    assert plan.change.commit == record.commit
    assert host.scans == 1
    assert _releases.page_tags(replace(record, tag_intent='v3.0.0')) == ('v3.0.0',)


def test_planned_page_ambiguous_tags_offer_one_manual_command_per_tag(
    literal_page_context: tuple[_PageContext, Host],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ctx, _host_facts = literal_page_context
    record = replace(
        ctx.record,
        tag_intent=None,
        replaces='d' * 40,
        replace_scope='one',
        tip=ctx.record.commit,
        poststate_tags={'v1.2.1': ctx.record.commit, 'v1.2.2': ctx.record.commit},
    )

    def _unexpected_host(*_args: object, **_kwargs: object) -> None:
        pytest.fail('local preview read the host')

    monkeypatch.setattr(_host, 'read_release', _unexpected_host)
    monkeypatch.setattr(_host, 'all_releases', _unexpected_host)
    _releases.show_planned_page(ctx.paths, ctx.project, record)
    rendered = capsys.readouterr().out
    assert 'Release page (planned): not created' in rendered
    assert 'v1.2.1 and v1.2.2' in rendered
    assert 'pubanon release create v1.2.1 --project=example' in rendered
    assert 'pubanon release create v1.2.2 --project=example' in rendered
    assert 'create "v1.2.1"' not in rendered


def test_planned_page_reports_rendering_failure(
    literal_page_context: tuple[_PageContext, Host],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ctx, _host_facts = literal_page_context

    def _fail_render(*_args: object, **_kwargs: object) -> Never:
        raise PubanonError('bad\nnotes')

    monkeypatch.setattr(_releases, '_render_page', _fail_render)
    _releases.show_planned_page(ctx.paths, ctx.project, ctx.record)
    rendered = capsys.readouterr()
    assert f'Release page (planned): cannot be planned: {escape("bad\nnotes")}' in rendered.out
    assert rendered.err == ''


def test_planned_page_shows_hints_for_refused_notes_template(
    release_context: _Context,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _publish_changelog(release_context, data=b'# Changelog\n\n## Version 1.2.3\n- a\n')
    ctx, _host_facts = _page_context(release_context)
    settings = _config.ReleasePageSettings(enabled=True, notes='{changelog_section}')
    _releases.show_planned_page(ctx.paths, replace(ctx.project, release_page=settings), ctx.record)
    assert (
        'Release page (planned): cannot be planned: release_page.notes uses '
        '{changelog_section}, but CHANGELOG.md has no heading for 1.2.3\n'
        '  line 3 mentions 1.2.3: ## Version 1.2.3\n'
        '  to use headings like this, add changelog_heading = "## Version {version}" '
        'to [release_page]\n'
        '  add or correct the 1.2.3 section, use a notes file, '
        'or remove {changelog_section} from release_page.notes\n'
    ) in capsys.readouterr().out


def test_refresh_notes_keeps_an_untitled_page_untitled(release_context: _Context) -> None:
    paths, g, p, host = release_context
    _publish_changelog(release_context, data=_SECTIONED)
    host.page = _host.GitHubRelease(
        _TAG, '', 'Old notes', 'https://example.invalid/page', draft=True, prerelease=False
    )

    change = _releases.prepare_change(
        paths, g, p, _releases.ReleaseRequest('edit', _TAG, None, None, refresh_notes=True)
    )

    assert change.title == ''
    assert change.notes.startswith(b'### Added\n')
    assert host.writes == []


def test_refresh_notes_renders_the_changelog_at_the_tag(release_context: _Context) -> None:
    paths, g, p, host = release_context
    empty_commit = host.commit
    _publish_changelog(release_context, data=_SECTIONED)
    store = _store.candidate_store_path(paths, p.name)
    later = git_text(
        store,
        'commit-tree',
        f'{empty_commit}^{{tree}}',
        '-p',
        host.commit,
        input_bytes=b'Later release\n',
    )
    git_text(store, 'update-ref', 'refs/heads/main', later)
    host.page = _host.GitHubRelease(
        _TAG,
        'Kept title',
        'Old notes',
        'https://example.invalid/page',
        draft=True,
        prerelease=False,
    )

    change = _releases.prepare_change(
        paths, g, p, _releases.ReleaseRequest('edit', _TAG, None, None, refresh_notes=True)
    )

    assert (change.operation, change.title) == ('edit', 'Kept title')
    assert change.notes == (
        f'### Added\n\n- A thing.\n\nSee the [changelog]({_LINK}) for all versions.\n'.encode()
    )
    assert change.origin == _releases._NotesOrigin('section', 'CHANGELOG.md', '1.2.3')
    titled = _releases.prepare_change(
        paths,
        g,
        p,
        _releases.ReleaseRequest('edit', _TAG, 'New title', None, refresh_notes=True),
    )
    assert titled.title == 'New title'
    assert _releases.apply_change(paths, g, p, change).page.draft


def test_render_page_default_notes_include_the_section(release_context: _Context) -> None:
    paths, _g, p, host = release_context
    _publish_changelog(release_context, data=_SECTIONED)

    page = _releases._render_page(paths, p, _TAG, host.commit)

    assert page.notes == (
        f'### Added\n\n- A thing.\n\nSee the [changelog]({_LINK}) for all versions.\n'.encode()
    )
    assert page.origin == _releases._NotesOrigin('section', 'CHANGELOG.md', '1.2.3')


def test_render_page_default_notes_link_only_when_sections_are_off(
    release_context: _Context,
) -> None:
    paths, _g, p, host = release_context
    _publish_changelog(release_context, data=_SECTIONED)
    p = replace(p, release_page=_config.ReleasePageSettings(changelog_section=False))

    page = _releases._render_page(paths, p, _TAG, host.commit)

    assert page.notes == f'See the [changelog]({_LINK}).\n'.encode()
    assert page.origin == _releases._NotesOrigin('link', 'CHANGELOG.md', '1.2.3')


def test_render_page_defaults_use_only_published_tree(release_context: _Context) -> None:
    paths, _g, p, host = release_context
    p.source_path.mkdir()
    (p.source_path / 'CHANGELOG.md').write_text('Unpublished\n')
    missing = _releases._render_page(paths, p, _TAG, host.commit)
    assert missing == _releases._PlannedPage(_TAG, b'', None, _releases._NotesOrigin('empty'))

    _publish_changelog(release_context)
    (p.source_path / 'CHANGELOG.md').write_text('Changed again\n')
    present = _releases._render_page(paths, p, _TAG, host.commit)
    assert present == _releases._PlannedPage(
        _TAG,
        b'See the [changelog](https://github.com/public-owner/public-repo/blob/v1.2.3/CHANGELOG.md).\n',
        None,
        _releases._NotesOrigin('link', 'CHANGELOG.md', '1.2.3', warning=_NO_HEADING),
    )


def test_render_page_hints_name_near_misses_and_a_valid_setting(
    release_context: _Context,
) -> None:
    paths, _g, p, host = release_context
    _publish_changelog(release_context, data=b"# Changelog\n\n## What's new in 1.2.3\n- a\n")

    origin = _releases._render_page(paths, p, _TAG, host.commit).origin

    assert origin.warning == _NO_HEADING
    assert origin.hints == (
        "line 3 mentions 1.2.3: ## What's new in 1.2.3",
        (
            'to use headings like this, add changelog_heading = '
            '"## What\'s new in {version}" to [release_page]'
        ),
    )


def test_render_page_hints_omit_a_suggestion_the_validator_refuses(
    release_context: _Context,
) -> None:
    paths, _g, p, host = release_context
    _publish_changelog(release_context, data=b'#\tVersion 1.2.3\n- a\n')

    origin = _releases._render_page(paths, p, _TAG, host.commit).origin

    assert len(origin.hints) == 1
    assert origin.hints[0].startswith('line 1 mentions 1.2.3: ')
    assert 'changelog_heading' not in origin.hints[0]


def test_render_page_rejects_blank_rendered_title(literal_release_context: _Context) -> None:
    paths, _g, p, host = literal_release_context
    p = replace(p, release_page=_config.ReleasePageSettings(title='   ', notes=''))
    with pytest.raises(PubanonError, match='title'):
        _releases._render_page(paths, p, _TAG, host.commit)


def test_render_page_requires_explicit_changelog_when_link_needed(
    release_context: _Context,
) -> None:
    paths, _g, p, host = release_context
    p = replace(p, release_page=_config.ReleasePageSettings(changelog='MISSING.md', title='   '))
    with pytest.raises(PubanonError, match=r'MISSING\.md') as caught:
        _releases._render_page(paths, p, _TAG, host.commit)
    assert 'release_page.changelog' in caught.value.render()

    p = replace(
        p,
        release_page=_config.ReleasePageSettings(notes='See {changelog_url}.', changelog=None),
    )
    with pytest.raises(PubanonError, match=r'\{changelog_url\}.*CHANGELOG\.md') as caught:
        _releases._render_page(paths, p, _TAG, host.commit)
    assert 'release_page.changelog' in (caught.value.recovery or '')
    assert 'release_page.changelog' not in str(caught.value)


def test_render_page_template_inserts_the_section(release_context: _Context) -> None:
    paths, _g, p, host = release_context
    _publish_changelog(release_context, data=_SECTIONED)
    p = replace(
        p,
        release_page=_config.ReleasePageSettings(notes='## What changed\n\n{changelog_section}\n'),
    )

    page = _releases._render_page(paths, p, _TAG, host.commit)

    assert page.notes == b'## What changed\n\n### Added\n\n- A thing.\n'
    assert page.origin == _releases._NotesOrigin('template')


def test_render_page_template_refuses_a_missing_section(release_context: _Context) -> None:
    paths, _g, p, host = release_context
    _publish_changelog(release_context, data=b'# Changelog\n\n## Version 1.2.3\n- a\n')
    p = replace(p, release_page=_config.ReleasePageSettings(notes='{changelog_section}'))

    with pytest.raises(
        PubanonError,
        match=r'release_page\.notes uses \{changelog_section\}, '
        r'but CHANGELOG\.md has no heading for 1\.2\.3',
    ) as caught:
        _releases._render_page(paths, p, _TAG, host.commit)
    assert 'line 3 mentions 1.2.3: ## Version 1.2.3' in (caught.value.fact or '')
    assert 'use a notes file' in (caught.value.recovery or '')


def test_render_page_template_section_requires_a_changelog(release_context: _Context) -> None:
    paths, _g, p, host = release_context
    p = replace(p, release_page=_config.ReleasePageSettings(notes='{changelog_section}'))

    with pytest.raises(PubanonError, match=r'\{changelog_section\}.*CHANGELOG\.md'):
        _releases._render_page(paths, p, _TAG, host.commit)


def test_render_page_templates_and_overrides(literal_release_context: _Context) -> None:
    paths, _g, p, host = literal_release_context
    one_line = replace(
        p,
        release_page=_config.ReleasePageSettings(
            title='Version {version} {{stable}}',
            notes='Release {tag}: {version}.',
        ),
    )
    block = replace(
        one_line,
        release_page=_config.ReleasePageSettings(
            title='Version {version} {{stable}}',
            notes='Release {tag}: {version}.\r\n\n',
        ),
    )
    expected = _releases._PlannedPage(
        'Version 1.2.3 {stable}',
        b'Release v1.2.3: 1.2.3.\n',
        None,
        _releases._NotesOrigin('template'),
    )
    assert _releases._render_page(paths, one_line, _TAG, host.commit) == expected
    assert _releases._render_page(paths, block, _TAG, host.commit) == expected
    empty = replace(p, release_page=_config.ReleasePageSettings(notes=''))
    assert _releases._render_page(paths, empty, _TAG, host.commit).notes == b''
    notes_file = paths.data_dir / 'notes.md'
    assert _releases._render_page(
        paths,
        one_line,
        _TAG,
        host.commit,
        request=_releases.ReleaseRequest('create', _TAG, 'Supplied', b'CRLF\r\nNo LF', notes_file),
    ) == _releases._PlannedPage(
        'Supplied', b'CRLF\r\nNo LF', notes_file, _releases._NotesOrigin('file')
    )


def test_render_page_uses_the_configured_heading_template(release_context: _Context) -> None:
    paths, _g, p, host = release_context
    _publish_changelog(release_context, data=b'## Version 1.2.3 (2026-10-20)\n- a\n')
    p = replace(
        p, release_page=_config.ReleasePageSettings(changelog_heading='## Version {version}')
    )

    assert _releases._render_page(paths, p, _TAG, host.commit).notes.startswith(b'- a\n\n')


def test_render_page_without_link_never_reads_changelog(
    literal_release_context: _Context, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths, _g, p, host = literal_release_context
    p = replace(
        p,
        release_page=_config.ReleasePageSettings(changelog='MISSING.md', notes='Release {tag}'),
    )

    def _unexpected_lookup(*_args: object) -> bytes | None:
        pytest.fail('unused changelog was inspected')

    monkeypatch.setattr(_candidate, 'regular_file_bytes', _unexpected_lookup)
    assert _releases._render_page(paths, p, _TAG, host.commit).notes == b'Release v1.2.3\n'
    assert (
        _releases._render_page(
            paths,
            p,
            _TAG,
            host.commit,
            request=_releases.ReleaseRequest('create', _TAG, None, b'Override'),
        ).notes
        == b'Override'
    )
    literal = replace(p, release_page=_config.ReleasePageSettings(notes='{{changelog_url}}'))
    assert _releases._render_page(paths, literal, _TAG, host.commit).notes == b'{changelog_url}\n'


def test_replacement_blocks_private_notes_before_updating_an_existing_page(
    page_context: tuple[_PageContext, Host], tmp_path: Path
) -> None:
    ctx, host = _replaced_page_context(page_context, 'Old notes.\n')
    request = _releases.PageRequest(notes=b'Private Person', notes_file=tmp_path / 'notes.md')

    with pytest.raises(PubanonError, match='release content is blocked'):
        _page_plan(replace(ctx, release_page=request))

    assert host.writes == []


def test_replacement_keeps_page_whose_notes_already_match(
    page_context: tuple[_PageContext, Host],
) -> None:
    ctx, host = _replaced_page_context(page_context, '')
    rendered = _releases._render_page(ctx.paths, ctx.project, _TAG, ctx.record.commit)
    assert host.page is not None
    host.page = replace(host.page, notes=rendered.notes.decode())

    plan = _page_plan(ctx)
    _releases.complete_publication_page(ctx.paths, ctx.global_config, ctx.project, plan)

    assert plan.action == 'keep'
    assert host.writes == []


def test_self_publication_rules_are_reused(release_context: _Context) -> None:
    paths, g, p, host = release_context
    with pytest.raises(PubanonError, match='content'):
        _prepare(release_context, notes=b'pubanon')
    change = _prepare((paths, g, replace(p, self_publication=True), host), notes=b'pubanon')
    assert change.notes == b'pubanon'


def test_skipped_replacement_distinguishes_existing_and_missing_pages(
    page_context: tuple[_PageContext, Host], capsys: pytest.CaptureFixture[str]
) -> None:
    ctx, host = _replaced_page_context(page_context, 'Old notes.')
    plan = _page_plan(replace(ctx, release_page=_releases.PageRequest(skip=True)))
    _releases.show_page_plan(plan, published=True)
    output = capsys.readouterr().out
    assert 'pubanon release edit v1.2.3 --refresh-notes --project=example' in output
    assert 'pubanon release create v1.2.3 --project=example' in output
    assert host.scans == 0


@pytest.mark.parametrize('status', ['draft', 'prerelease'])
def test_status_only_conflict_points_to_github(release_context: _Context, status: str) -> None:
    host = release_context[-1]
    host.page = replace(_matching(_prepare(release_context)), **{status: True})
    with pytest.raises(PubanonError, match='different') as caught:
        _prepare(release_context)
    recovery = caught.value.recovery or ''
    assert 'release show' in recovery
    assert 'GitHub' in recovery
    assert status in recovery
    assert 'release edit' not in recovery


@pytest.mark.parametrize('operation', ['create', 'edit'])
@pytest.mark.parametrize('tag_present', [False, True])
def test_prepare_change_refuses_withdrawn_tags_for_page_writes(
    release_context: _Context, operation: Literal['create', 'edit'], *, tag_present: bool
) -> None:
    paths, _g, p, host = release_context
    if not tag_present:
        git_text(
            _store.candidate_store_path(paths, p.name), 'update-ref', '-d', f'refs/tags/{_TAG}'
        )
    if operation == 'edit':
        host.page = _listed(_TAG, draft=False)
    record_withdrawn_name(paths, p, _TAG)

    with pytest.raises(PubanonError) as error:
        _prepare(release_context, operation=operation, title='New title')

    assert str(error.value) == (
        'v1.2.3 was withdrawn from public-owner/public-repo; '
        'a withdrawn version cannot be published again'
    )
    assert host.writes == []


@pytest.mark.parametrize('supplied', [None, b'Supplied notes.\n'])
def test_replacement_updates_outdated_page_notes_after_one_confirmation(
    supplied: bytes | None,
    page_context: tuple[_PageContext, Host],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ctx, host = _replaced_page_context(page_context, 'Old notes.\n')
    if supplied is not None:
        request = _releases.PageRequest(notes=supplied, notes_file=tmp_path / 'notes.md')
        ctx = replace(ctx, release_page=request)

    plan = _page_plan(ctx)
    _releases.show_page_plan(plan)
    preview = capsys.readouterr().out

    assert plan.action == 'update'
    assert plan.change is not None
    assert (supplied or b'- A thing.').strip() in plan.change.notes
    assert 'Current notes' in preview
    assert 'Old notes.' in preview
    assert 'New notes' in preview
    outcome = _releases.complete_publication_page(ctx.paths, ctx.global_config, ctx.project, plan)
    assert host.writes == [(_TAG, 'Version 1.2.3', plan.change.notes)]
    assert host.page is not None
    assert host.page.draft
    assert outcome.kind == 'updated'


@pytest.mark.parametrize('supplied', [False, True])
def test_failed_notes_update_after_publication_names_the_edit_command(
    supplied: bool, page_context: tuple[_PageContext, Host], tmp_path: Path
) -> None:
    ctx, host = _replaced_page_context(page_context, 'Old notes.\n')
    notes_file = tmp_path / 'notes.md'
    if supplied:
        request = _releases.PageRequest(notes=b'Supplied notes.\n', notes_file=notes_file)
        ctx = replace(ctx, release_page=request)
    plan = _page_plan(ctx)
    host.write_error = PubanonError('GitHub refused the edit')

    with pytest.raises(PubanonError) as caught:
        _releases.complete_publication_page(ctx.paths, ctx.global_config, ctx.project, plan)

    assert 'notes may not have been updated' in str(caught.value)
    assert 'The code was published' in (caught.value.fact or '')
    option = f'--notes-file {shlex.quote(str(notes_file))}' if supplied else '--refresh-notes'
    assert f'release edit v1.2.3 {option}' in (caught.value.recovery or '')


@pytest.mark.parametrize(
    'case',
    [
        (True, True, 'created', 'Release page: https://example.invalid/page (draft)', True),
        (True, False, 'created', 'Release page: https://example.invalid/page', False),
        (
            True,
            True,
            'existing',
            'Release page already exists: https://example.invalid/page (draft)',
            True,
        ),
        (False, True, 'kept', 'Release page: https://example.invalid/page (draft)', False),
        (False, False, 'kept', 'Release page: https://example.invalid/page', False),
    ],
)
def test_page_outcome_marks_drafts_and_guides_only_draft_projects(
    literal_release_context: _Context,
    capsys: pytest.CaptureFixture[str],
    case: tuple[bool, bool, Literal['created', 'existing', 'kept'], str, bool],
) -> None:
    drafts, draft, kind, line, guided = case
    _paths, _g, p, _host_facts = literal_release_context
    p = replace(p, release_page=_config.ReleasePageSettings(enabled=True, draft=drafts))

    _releases.show_page_outcome(
        p, _releases._PageOutcome(kind, 'https://example.invalid/page', draft=draft)
    )

    out = capsys.readouterr().out
    guidance = (
        'It appears when your release workflow publishes it after the package upload. If it is '
        'still a draft after that workflow finishes, rerun the workflow or publish the page on '
        'GitHub.'
    )
    assert f'{line}\n' in out
    assert (guidance in out) is guided


@pytest.mark.parametrize('enabled', [None, False])
def test_create_defaults_render_published_page_without_notes_file(
    release_context: _Context, enabled: bool | None
) -> None:
    paths, g, p, host = release_context
    if enabled is False:
        p = replace(p, release_page=_config.ReleasePageSettings(enabled=False))
    missing = _releases.prepare_change(
        paths, g, p, _releases.ReleaseRequest('create', _TAG, None, None)
    )
    assert missing.title == _TAG
    assert missing.notes == b''
    assert missing.origin == _releases._NotesOrigin('empty')
    _publish_changelog(release_context)
    present = _releases.prepare_change(
        paths, g, p, _releases.ReleaseRequest('create', _TAG, None, None)
    )
    assert present.notes == (
        b'See the [changelog](https://github.com/public-owner/public-repo/blob/'
        b'v1.2.3/CHANGELOG.md).\n'
    )
    assert present.origin == _releases._NotesOrigin(
        'link', 'CHANGELOG.md', '1.2.3', warning=_NO_HEADING
    )
    host.page = _host.GitHubRelease(
        _TAG,
        present.title,
        present.notes.decode(),
        'https://example.invalid/page',
        draft=False,
        prerelease=False,
    )
    assert (
        _releases.prepare_change(
            paths, g, p, _releases.ReleaseRequest('create', _TAG, None, None)
        ).operation
        == 'existing'
    )
    assert host.writes == []


@pytest.mark.parametrize(
    ('project', 'filename', 'title'),
    [
        ('line\nbreak', 'notes.md', 'Explicit title'),
        ('demo', 'notes\nfile.md', 'Explicit title'),
        ('demo', 'notes.md', 'Explicit\ttitle'),
        ('my project', 'notes file.md', 'Explicit title'),
    ],
)
def test_create_command_preserves_explicit_overrides(
    tmp_path: Path, project: str, filename: str, title: str
) -> None:
    notes_file = tmp_path / filename
    command = _releases.create_command(project, 'v1.2.3', title=title, notes_file=notes_file)
    if project == 'my project':
        assert shlex.split(command) == [
            'pubanon',
            'release',
            'create',
            'v1.2.3',
            '--title',
            title,
            '--notes-file',
            str(notes_file),
            '--project=my project',
        ]
        return
    assert command.startswith('Choose project ')
    assert 'release create v1.2.3 --title ' + title.replace('\t', r'\x09') in command
    displayed_path = str(notes_file).replace('\\', '\\\\').replace('\n', r'\x0a')
    assert '--notes-file ' + displayed_path in command
    assert '\n' not in command
    assert '\t' not in command


@pytest.mark.parametrize(
    'args', [('release', 'show', 'v1.2.3'), ('repo', 'restore', '--to', 'local')]
)
def test_command_fallback_preserves_required_arguments(args: tuple[str, ...]) -> None:
    command = _releases._command('line\nbreak', *args)
    assert ' '.join(args) in command
    assert 'line\\x0abreak' in command
    assert '\n' not in command


@pytest.mark.parametrize(
    ('drafts', 'existing_draft', 'same'),
    [(True, True, True), (True, False, True), (False, True, False), (False, False, True)],
)
def test_existing_page_matches_by_content_and_the_draft_setting(
    page_context: tuple[_PageContext, Host],
    *,
    drafts: bool,
    existing_draft: bool,
    same: bool,
) -> None:
    ctx, host = page_context
    project = replace(
        ctx.project, release_page=_config.ReleasePageSettings(enabled=True, draft=drafts)
    )
    ctx = replace(ctx, project=project, release_page=_releases.PageRequest(notes=b'Notes\n'))
    paths, g = ctx.paths, ctx.global_config
    request = _releases.ReleaseRequest('create', _TAG, None, b'Notes\n')
    change = _releases.prepare_change(paths, g, project, request)
    host.page = replace(_matching(change), draft=existing_draft)

    if same:
        assert _page_plan(ctx).reason == 'matches'
        assert _releases.prepare_change(paths, g, project, request).operation == 'existing'
        assert not _releases.apply_change(paths, g, project, change).written
    else:
        with pytest.raises(PubanonError, match='different content or status'):
            _page_plan(ctx)
        with pytest.raises(PubanonError, match='different content or status'):
            _releases.prepare_change(paths, g, project, request)
        with pytest.raises(PubanonError, match='different content or status'):
            _releases.apply_change(paths, g, project, change)
    assert host.writes == []


@pytest.mark.parametrize('title', [None, 'New title'])
def test_refresh_notes_ignores_the_configured_creation_title(
    release_context: _Context, title: str | None
) -> None:
    paths, g, p, host = release_context
    _publish_changelog(release_context, data=_SECTIONED)
    p = replace(p, release_page=_config.ReleasePageSettings(title='   '))
    host.page = _host.GitHubRelease(
        _TAG,
        'Kept title',
        'Old notes',
        'https://example.invalid/page',
        draft=True,
        prerelease=False,
    )

    change = _releases.prepare_change(
        paths, g, p, _releases.ReleaseRequest('edit', _TAG, title, None, refresh_notes=True)
    )

    assert change.title == (title or 'Kept title')
    assert change.notes == (
        f'### Added\n\n- A thing.\n\nSee the [changelog]({_LINK}) for all versions.\n'.encode()
    )
    assert change.previous == host.page
    assert host.writes == []


@pytest.mark.parametrize(
    'boundary', ['local-tag', 'local-main', 'remote-tag', 'remote-mismatch', 'store']
)
def test_requires_recorded_matching_publication(
    release_context: _Context, monkeypatch: pytest.MonkeyPatch, boundary: str
) -> None:
    paths, g, p, host = release_context
    store = _store.candidate_store_path(paths, p.name)
    if boundary == 'store':
        p = replace(p, name='absent')
    elif boundary.startswith('local-'):
        ref = f'refs/tags/{_TAG}' if boundary == 'local-tag' else 'refs/heads/main'
        git_text(store, 'update-ref', '-d', ref)
        if boundary == 'local-tag':
            git_text(store, 'clone', '-q', str(store), str(p.source_path))
            git_text(p.source_path, 'tag', _TAG, host.commit)

            def _prepared(*_args: object) -> SimpleNamespace:
                return SimpleNamespace(
                    state=_records.STATE_RETAINED, tag_intent=_TAG, commit=host.commit
                )

            monkeypatch.setattr(_records, 'load_candidate', _prepared)
    elif boundary == 'remote-tag':

        def _without_tag(*_args: object, **_kwargs: object) -> _host.RemoteRefs:
            return _host.RemoteRefs(host.commit, {})

        monkeypatch.setattr(_host, 'ls_remote', _without_tag)
    else:
        host.commit = 'b' * 40
    expected = {
        'local-tag': 'absent from local published refs',
        'local-main': 'no main branch',
        'remote-tag': 'does not match',
        'remote-mismatch': 'does not match',
        'store': 'no saved published history was found',
    }
    with pytest.raises(PubanonError, match=expected[boundary]):
        _prepare((paths, g, p, host))
    assert host.writes == []
    if boundary == 'store':
        assert not _store.candidate_store_path(paths, p.name).exists()


@pytest.mark.parametrize('tag', ['1.2.3', 'v01.2.3', 'v1.2.3-rc1'])
def test_requires_strict_tag(literal_release_context: _Context, tag: str) -> None:
    with pytest.raises(PubanonError, match=r'vX\.Y\.Z'):
        _prepare(literal_release_context, tag=tag)


@pytest.mark.parametrize(
    'field_name', ['title', 'retained-notes', 'hygiene', 'source-path', 'tag']
)
def test_gates_complete_result(release_context: _Context, field_name: str) -> None:
    paths, g, p, host = release_context
    operation = 'create'
    title = None
    notes = b'Public'
    if field_name == 'retained-notes':
        host.page = _host.GitHubRelease(
            _TAG,
            'Old title',
            'Public\nPrivate Person\n',
            'https://example.invalid',
            draft=False,
            prerelease=False,
        )
        operation, title, notes = 'edit', 'New title', None
    elif field_name == 'title':
        title = 'Private Person'
    elif field_name == 'hygiene':
        notes = b'internal-only'
    elif field_name == 'source-path':
        notes = str(p.source_path).encode()
    else:
        p = replace(p, extra_terms=(_TAG,))
    with pytest.raises(PubanonError, match='content') as caught:
        _prepare((paths, g, p, host), operation=operation, title=title, notes=notes)
    assert (
        'title' if field_name == 'title' else 'tag' if field_name == 'tag' else 'notes'
    ) in caught.value.render()
    if field_name == 'retained-notes':
        assert 'line 2' in caught.value.render()
        assert 'Private Person' in caught.value.render()
    assert host.writes == []


@pytest.mark.parametrize('title', ['first\nsecond', 'first\rsecond'])
def test_edit_refuses_multiline_titles(release_context: _Context, title: str) -> None:
    host = release_context[-1]
    host.page = _listed(_TAG, draft=False)
    with pytest.raises(PubanonError, match='one nonempty line'):
        _prepare(release_context, operation='edit', title=title, notes=None)
    assert host.writes == []


@pytest.mark.parametrize('title_only', [True, False])
def test_edit_preserves_omitted_field_and_status(
    release_context: _Context, title_only: bool
) -> None:
    release_context = _drafting(release_context)
    paths, g, p, host = release_context
    host.page = _host.GitHubRelease(
        _TAG, 'Old title', 'Retained\r\n', 'https://example.invalid', draft=True, prerelease=True
    )
    change = _prepare(
        release_context,
        operation='edit',
        title='New title' if title_only else None,
        notes=None if title_only else b'',
    )
    assert not change.draft
    result = _releases.apply_change(paths, g, p, change)
    assert result.written
    assert result.page.title == ('New title' if title_only else 'Old title')
    assert result.page.notes == ('Retained\r\n' if title_only else '')
    assert result.page.draft
    assert result.page.prerelease


@pytest.mark.parametrize('boundary', ['destination', 'tag', 'page', 'status', 'created'])
def test_confirmation_interval_changes_refuse_write(
    release_context: _Context, boundary: str
) -> None:
    paths, g, p, host = release_context
    if boundary != 'created':
        host.page = _host.GitHubRelease(
            _TAG, 'Old title', 'Public', 'https://example.invalid', draft=False, prerelease=False
        )
    change = _prepare(release_context, operation='create' if boundary == 'created' else 'edit')
    if boundary == 'destination':
        host.destination = replace(host.destination, visibility='private')
    elif boundary == 'tag':
        host.commit = 'b' * 40
    elif boundary == 'status':
        assert host.page is not None
        host.page = replace(host.page, draft=True)
    else:
        host.page = _host.GitHubRelease(
            _TAG,
            'Concurrent title',
            'Public',
            'https://example.invalid',
            draft=False,
            prerelease=False,
        )
    with pytest.raises(PubanonError):
        _releases.apply_change(paths, g, p, change)
    assert host.writes == []


@pytest.mark.parametrize(
    'outcome', ['missing', 'notes', 'status', 'tag', 'read-error', 'write-error', 'cancelled']
)
def test_uncertain_outcomes_never_report_success_or_retry(
    release_context: _Context, outcome: _Outcome | Literal['write-error', 'cancelled']
) -> None:
    paths, g, p, host = release_context
    change = _prepare(release_context)
    if outcome == 'write-error':
        host.write_error = PubanonError('write failed\x1b[31m')
    elif outcome == 'cancelled':
        host.write_error = KeyboardInterrupt()
    else:
        host.after_write = outcome
    with pytest.raises(PubanonError, match='may have changed') as caught:
        _releases.apply_change(paths, g, p, change)
    assert len(host.writes) == 1
    assert f'release create {_TAG}' in (caught.value.recovery or '')
    assert '--project=example' in (caught.value.recovery or '')
    assert '\x1b' not in caught.value.render()
    if outcome == 'cancelled':
        assert isinstance(caught.value, OperationCanceled)


def test_unknown_publication_requires_resolution(
    literal_release_context: _Context, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _unknown(*_args: object) -> SimpleNamespace:
        return SimpleNamespace(state=_records.STATE_UNKNOWN_OUTCOME)

    paths, _g, project, _host_facts = literal_release_context
    record_withdrawn_name(paths, project, _TAG)
    monkeypatch.setattr(_records, 'load_candidate', _unknown)
    with pytest.raises(PubanonError, match='unknown') as caught:
        _prepare(literal_release_context)
    assert 'publish' in (caught.value.recovery or '')
    assert '--resolve' in (caught.value.recovery or '')
    assert literal_release_context[3].writes == []


@pytest.mark.parametrize(('tag_seconds', 'read_seconds'), [(3.0, 2.0), (10.0, 0.0)])
def test_verification_budget_includes_requests_and_tag(
    release_context: _Context,
    tag_seconds: float,
    read_seconds: float,
) -> None:
    paths, g, p, host = release_context
    change = _prepare(release_context)
    host.after_write = 'missing'
    host.tag_seconds, host.read_seconds = tag_seconds, read_seconds
    with pytest.raises(_releases._ReleaseOutcomeUnknownError):
        _releases.apply_change(paths, g, p, change)
    assert host.clock.now == 110.0
    assert host.timeouts == [10.0]
    assert all(deadline == 110.0 for deadline in host.deadlines)
    assert len(host.writes) == 1
    if tag_seconds == 10.0:
        assert host.deadlines == []


@pytest.mark.parametrize('failure', [ObservationTimeoutError(), PubanonError('read failed')])
def test_read_failure_is_not_absence(release_context: _Context, failure: Exception) -> None:
    paths, g, p, host = release_context
    change = _prepare(release_context)
    host.read_error = failure
    with pytest.raises(_releases._ReleaseOutcomeUnknownError, match='could not verify'):
        _releases.apply_change(paths, g, p, change)
    assert host.clock.waits == []
    assert len(host.writes) == 1
    assert len(host.deadlines) == 1


@pytest.mark.parametrize('stale', [True, False])
def test_unverified_edit_uses_show_recovery(release_context: _Context, stale: bool) -> None:
    paths, g, p, host = release_context
    host.page = _matching(_prepare(release_context))
    change = _prepare(release_context, operation='edit', title='New title')
    host.stale = [host.page] * 20 if stale else [None]
    with pytest.raises(_releases._ReleaseOutcomeUnknownError) as caught:
        _releases.apply_change(paths, g, p, change)
    assert f'release show {_TAG}' in (caught.value.recovery or '')
    assert 'release create' not in (caught.value.recovery or '')
    assert host.clock.waits == ([0.5, 1.0, 2.0, 4.0, 2.5] if stale else [])
    assert len(host.writes) == 1


@pytest.mark.parametrize('operation', ['create', 'edit'])
def test_mismatch_names_fields_with_bounded_escaped_excerpts(
    release_context: _Context,
    operation: Literal['create', 'edit'],
) -> None:
    paths, g, p, host = release_context
    initial = _prepare(release_context, notes=b'First\nOriginal\n')
    if operation == 'edit':
        host.page = _matching(initial)
    change = _prepare(
        release_context, operation=operation, title='Wanted', notes=b'First\nWanted\n'
    )
    host.stale = [
        replace(
            _matching(change),
            title='\x1b' * 200,
            notes='First\n' + '\r' * 200,
            draft=True,
            prerelease=True,
            tag='v9.9.9',
        )
    ]
    with pytest.raises(_releases._ReleaseOutcomeUnknownError) as caught:
        _releases.apply_change(paths, g, p, change)
    fact = caught.value.fact or ''
    for field_name in ('tag', 'title', 'notes line 2', 'draft', 'prerelease'):
        assert field_name in fact
    assert '\x1b' not in fact
    assert '\\x1b' in fact
    assert '\\x0d' in fact
    assert '\\x1b' * 31 not in fact
    assert '\\x0d' * 31 not in fact
    assert r'\\x1b' not in fact
    assert r'\\x0d' not in fact
    assert all(
        len(excerpt) <= 120 for excerpt in re.findall(r"(?:expected|observed) '([^']*)'", fact)
    )
    assert host.clock.waits == []
    assert len(host.writes) == 1


@pytest.mark.parametrize(
    ('other', 'expected'),
    [
        (('v0.10.0', False, False), False),
        (('v0.8.0', False, False), True),
        (('v0.10.0', True, False), True),
        (('v0.10.0', False, True), True),
        (('v0.10.0-rc1', False, False), True),
        (('other', False, False), True),
    ],
)
def test_latest_uses_published_numeric_versions(
    release_context: _Context,
    other: tuple[str, bool, bool],
    expected: bool,
) -> None:
    paths, g, p, host = release_context
    host.tag = 'v0.9.0'
    git_text(
        _store.candidate_store_path(paths, p.name),
        'update-ref',
        'refs/tags/v0.9.0',
        host.commit,
    )
    change = _prepare(release_context, tag=host.tag)
    tag, draft, prerelease = other
    host.pages = (_host.GitHubRelease(tag, 'Title', '', '', draft, prerelease),)
    result = _releases.apply_change(paths, g, p, change)
    assert result.written
    assert host.scans == 1
    assert host.latest == [expected]


@pytest.mark.parametrize('mode', ['untagged', 'ambiguous', 'skipped', 'disabled'])
def test_page_inactive_actions_do_not_lookup_or_render(
    literal_page_context: tuple[_PageContext, Host], mode: str
) -> None:
    ctx, host = literal_page_context
    settings = _config.ReleasePageSettings(enabled=mode != 'disabled', changelog='missing.md')
    ctx = replace(ctx, project=replace(ctx.project, release_page=settings))
    if mode == 'untagged':
        ctx = replace(ctx, record=replace(ctx.record, tag_intent=None))
    elif mode == 'ambiguous':
        ctx = replace(
            ctx,
            record=replace(
                ctx.record,
                tag_intent=None,
                prestate_tags={
                    'v2.0.0': ctx.record.commit,
                    'v1.0.0': ctx.record.commit,
                    'other': ctx.record.commit,
                },
            ),
        )
    elif mode == 'skipped':
        ctx = replace(ctx, release_page=_releases.PageRequest(skip=True))
    plan = _page_plan(ctx)
    assert (plan.action, plan.reason) == ('none', mode)
    assert host.scans == 0
    assert plan.candidates == (('v1.0.0', 'v2.0.0') if mode == 'ambiguous' else ())
    if mode == 'untagged':
        assert _page_plan(replace(ctx, release_page=_releases.PageRequest(skip=True))) == plan
    if mode in {'untagged', 'ambiguous'}:
        ctx = replace(ctx, release_page=_releases.PageRequest(notes=b'notes'))
        with pytest.raises(PubanonError) as caught:
            _page_plan(ctx)
        text = caught.value.render()
        if mode == 'untagged':
            assert '--release-notes-file requires a tagged publication' in text
        else:
            assert 'release create v1.0.0' in text
            assert 'release create v2.0.0' in text
        assert host.scans == 0

        ctx = replace(ctx, release_page=_releases.PageRequest(requested=True))
        with pytest.raises(PubanonError) as caught:
            _page_plan(ctx)
        text = caught.value.render()
        if mode == 'untagged':
            assert '--release-page requires a tagged publication' in text
        else:
            assert '--release-page requires one unambiguous publication tag' in text
        assert host.scans == 0


@pytest.mark.parametrize('settings', [None, _config.ReleasePageSettings(changelog='missing.md')])
def test_page_plan_is_disabled_unless_pages_are_enabled(
    literal_page_context: tuple[_PageContext, Host], settings: _config.ReleasePageSettings | None
) -> None:
    ctx, host = literal_page_context
    ctx = replace(ctx, project=replace(ctx.project, release_page=settings))
    plan = _page_plan(ctx)
    assert (plan.action, plan.reason, plan.tag) == ('none', 'disabled', 'v1.2.3')
    assert host.scans == 0


@pytest.mark.parametrize('settings', [None, _config.ReleasePageSettings(enabled=False)])
def test_requested_page_is_planned_when_pages_are_off(
    page_context: tuple[_PageContext, Host], settings: _config.ReleasePageSettings | None
) -> None:
    ctx, host = page_context
    ctx = replace(
        ctx,
        project=replace(ctx.project, release_page=settings),
        release_page=_releases.PageRequest(requested=True),
    )
    plan = _page_plan(ctx)
    assert (plan.action, plan.reason, plan.tag) == ('create', 'new', 'v1.2.3')
    assert host.scans == 1
    assert host.writes == []


@pytest.mark.parametrize('reason', ['disabled', 'skipped'])
def test_finished_publication_without_page_shows_create_command(
    reason: Literal['disabled', 'skipped'], capsys: pytest.CaptureFixture[str]
) -> None:
    plan = _releases.PagePlan(
        'none',
        reason,
        tag='v1.0.0',
        project='example',
    )
    _releases.show_page_plan(plan, published=True)
    out = capsys.readouterr().out
    assert 'Release page' in out
    assert 'not created' in out
    assert 'Add one later with: ' in out
    assert 'release create v1.0.0 --project=example' in out


@pytest.mark.parametrize('draft', [False, True])
def test_page_preview_names_a_draft_creation(
    draft: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    destination = _host.Destination('github', 'owner', 'repo', 'url', 'account', 'public')
    change = _releases.ReleaseChange(
        'create', destination, _TAG, 'a' * 40, 'Version 1.2.3', b'', None, draft=draft
    )

    _releases.show_page_plan(_releases.PagePlan('create', 'new', tag=_TAG, change=change))

    out = capsys.readouterr().out
    assert ('create draft "Version 1.2.3"' if draft else 'create "Version 1.2.3"') in out
    assert ('create draft' in out) is draft


@pytest.mark.parametrize(
    ('draft', 'visibility', 'published', 'shown'),
    [
        (True, 'public', False, True),
        (False, 'public', False, False),
        (True, 'private', False, False),
        (True, 'public', True, False),
    ],
)
def test_page_preview_says_a_public_pass_releases_a_draft_without_waiting(
    draft: bool, visibility: str, published: bool, shown: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    destination = _host.Destination('github', 'owner', 'repo', 'url', 'account', visibility)
    change = _releases.ReleaseChange(
        'create', destination, _TAG, 'a' * 40, 'Version 1.2.3', b'', None, draft=draft
    )

    _releases.show_page_plan(
        _releases.PagePlan('create', 'new', tag=_TAG, change=change), published=published
    )

    out = ' '.join(capsys.readouterr().out.split())
    assert ('uploads the package and publishes this page without waiting' in out) is shown
    assert ('"Require upload approval" in the guide' in out) is shown


@pytest.mark.parametrize(
    ('waiting', 'expected'),
    [
        (
            ('v0.6.0',),
            (
                'warning: The release page for v0.6.0 is still a draft. '
                'Rerun its release workflow, or publish the page on GitHub.'
            ),
        ),
        (
            ('v0.6.0', 'v0.6.1'),
            (
                'warning: The release pages for v0.6.0 and v0.6.1 are still drafts. '
                'Rerun their release workflows, or publish the pages on GitHub.'
            ),
        ),
        (
            ('v0.5.0', 'v0.6.0', 'v0.6.1'),
            (
                'warning: The release pages for v0.5.0, v0.6.0, and v0.6.1 are still drafts. '
                'Rerun their release workflows, or publish the pages on GitHub.'
            ),
        ),
    ],
)
def test_page_preview_warns_about_waiting_drafts(
    waiting: tuple[str, ...], expected: str, capsys: pytest.CaptureFixture[str]
) -> None:
    destination = _host.Destination('github', 'owner', 'repo', 'url', 'account', 'public')
    change = _releases.ReleaseChange(
        'create', destination, 'v0.7.0', 'a' * 40, 'v0.7.0', b'', None
    )

    _releases.show_page_plan(
        _releases.PagePlan('create', 'new', tag='v0.7.0', change=change, waiting=waiting)
    )

    assert f'{expected}\n' in capsys.readouterr().out


@pytest.mark.parametrize('draft', [False, True])
def test_page_preview_existing_status(draft: bool, capsys: pytest.CaptureFixture[str]) -> None:
    page = _host.GitHubRelease(
        'v1.2.3', 'custom', '', 'https://example.invalid/page', draft=draft, prerelease=False
    )
    _releases.show_page_plan(_releases.PagePlan('keep', 'exists', tag=page.tag, existing=page))
    out = capsys.readouterr().out
    assert f'keep existing page ({"draft" if draft else "published"}) {page.url}' in out
    assert 'Notes' not in out


@pytest.mark.parametrize(
    ('reason', 'expected'),
    [
        ('untagged', ''),
        ('disabled', 'not created; release pages are off for this project'),
        ('skipped', 'skipped for this publication'),
        ('ambiguous', 'not created: v1.0.0 and v2.0.0 point here'),
    ],
)
def test_page_preview_inactive_rows(
    reason: Literal['untagged', 'disabled', 'skipped', 'ambiguous'],
    expected: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    plan = _releases.PagePlan(
        'none',
        reason,
        candidates=('v1.0.0', 'v2.0.0') if reason == 'ambiguous' else (),
        project='example',
    )
    _releases.show_page_plan(plan)
    out = capsys.readouterr().out
    if reason == 'untagged':
        assert out == ''
    else:
        assert 'Release page' in out
        assert expected in out
    if reason == 'ambiguous':
        assert 'release create v1.0.0 --project=example' in out
        assert 'release create v2.0.0 --project=example' in out


@pytest.mark.parametrize('enabled', [True, False])
def test_page_supplied_notes_plan_exact_gated_candidate(
    literal_page_context: tuple[_PageContext, Host], enabled: bool
) -> None:
    ctx, host = literal_page_context
    ctx = replace(
        ctx,
        project=replace(ctx.project, release_page=_config.ReleasePageSettings(enabled=enabled)),
        release_page=_releases.PageRequest(notes=b'Public\r\nnotes\n'),
    )
    plan = _page_plan(ctx)
    assert (plan.action, plan.reason, plan.tag) == ('create', 'new', 'v1.2.3')
    assert plan.change is not None
    assert plan.change.commit == ctx.record.commit
    assert plan.change.notes == b'Public\r\nnotes\n'
    assert host.scans == 1
    assert host.writes == []
    with pytest.raises(PubanonError, match='release content is blocked'):
        _page_plan(replace(ctx, release_page=_releases.PageRequest(notes=b'Private Person')))


@pytest.mark.parametrize('present', [False, True])
def test_page_status_verifies_publication_without_writing(
    release_context: _Context, present: bool
) -> None:
    paths, g, p, host = release_context
    if present:
        host.page = _matching(_prepare(release_context))
    assert _releases.page_status(paths, g, p, _TAG) == host.page
    assert host.writes == []
    host.commit = 'b' * 40
    with pytest.raises(PubanonError, match='tag does not match'):
        _releases.page_status(paths, g, p, _TAG)


@pytest.mark.parametrize(
    'failure', [KeyboardInterrupt(), PubanonError('read failed'), ObservationTimeoutError()]
)
def test_complete_kept_page_read_failure_never_creates(
    release_context: _Context, monkeypatch: pytest.MonkeyPatch, failure: BaseException
) -> None:
    paths, g, p, host = release_context

    def _read(_destination: _host.Destination) -> tuple[_host.GitHubRelease, ...]:
        raise failure

    monkeypatch.setattr(_host, 'all_releases', _read)
    error = OperationCanceled if isinstance(failure, KeyboardInterrupt) else PubanonError
    with pytest.raises(error, match='the release page was not created') as caught:
        _releases.complete_publication_page(
            paths, g, p, _releases.PagePlan('keep', 'exists', tag=_TAG)
        )
    assert 'code was published' in caught.value.render()
    assert caught.value.recovery == 'pubanon release create v1.2.3 --project=example'
    assert host.writes == []


@pytest.mark.parametrize('field_name', ['tag', 'title', 'notes'])
def test_metadata_findings_bound_context_and_escape_controls_once(field_name: str) -> None:
    data = 'x' * 100 + '\x1bprivate' + 'y' * 100
    findings = _releases.release_metadata_findings(
        {_gate.RuleClass.IDENTITY_CRITICAL: ('private',)},
        tag=data if field_name == 'tag' else 'v1.2.3',
        title=data if field_name == 'title' else 'Public',
        notes=('first line\n' + data).encode() if field_name == 'notes' else b'Public',
    )
    location = 'notes line 2' if field_name == 'notes' else field_name
    assert findings == [
        f'{location}: sensitive term private: ...' + 'x' * 59 + r'\x1bprivate' + 'y' * 60 + '...'
    ]


@pytest.mark.parametrize(
    ('data', 'reason'),
    [
        (
            b'## 1.2.3\n- a\n## 1.2.3\n- b\n',
            'CHANGELOG.md has several headings for 1.2.3, on lines 1 and 3',
        ),
        (b'## 1.2.3\n\n## 1.2.2\n- b\n', 'CHANGELOG.md has an empty section for 1.2.3'),
        (b'## 1.2.3\n\xff\n', 'CHANGELOG.md is not UTF-8 text'),
    ],
)
def test_render_page_explains_why_default_notes_only_link(
    release_context: _Context, data: bytes, reason: str
) -> None:
    paths, _g, p, host = release_context
    _publish_changelog(release_context, data=data)

    page = _releases._render_page(paths, p, _TAG, host.commit)

    assert page.notes == f'See the [changelog]({_LINK}).\n'.encode()
    assert page.origin == _releases._NotesOrigin(
        'link',
        'CHANGELOG.md',
        '1.2.3',
        warning=f'warning: {reason}, so the notes only link to it.',
    )


@pytest.mark.parametrize('draft', [False, True])
def test_planned_page_explains_missing_changelog(
    page_context: tuple[_PageContext, Host],
    capsys: pytest.CaptureFixture[str],
    draft: bool,
) -> None:
    ctx, _host_facts = page_context
    project = replace(
        ctx.project, release_page=_config.ReleasePageSettings(enabled=True, draft=draft)
    )
    _releases.show_planned_page(ctx.paths, project, ctx.record)
    action = 'create draft' if draft else 'create'
    assert (
        f'Release page (planned): {action} "v1.2.3" with empty notes '
        '(no CHANGELOG.md; set release_page.changelog)' in capsys.readouterr().out
    )


@pytest.mark.parametrize(
    'settings', [None, _config.ReleasePageSettings(), _config.ReleasePageSettings(enabled=False)]
)
def test_planned_page_explains_disabled_pages(
    literal_page_context: tuple[_PageContext, Host],
    capsys: pytest.CaptureFixture[str],
    settings: _config.ReleasePageSettings | None,
) -> None:
    ctx, _host_facts = literal_page_context
    _releases.show_planned_page(ctx.paths, replace(ctx.project, release_page=settings), ctx.record)
    assert (
        'Release page (planned): not created; release pages are off for this project'
        in capsys.readouterr().out
    )
