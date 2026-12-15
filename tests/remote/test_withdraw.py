import sys
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from pubanon import _config
from pubanon._errors import (
    ObservationTimeoutError,
    OperationCanceled,
    PubanonError,
    PublicationCanceled,
)
from pubanon._remote import _host, _publish, _releases, _stage, _withdraw
from pubanon._snapshots import (
    _candidate,
    _history,
    _records,
    _source,
    _store,
    _withdrawal,
    _withdrawals,
)
from tests._cli import gh_calls
from tests._release_pages import ReleasePages
from tests._setup import Script, make_paths
from tests.remote.test_publish import (
    configs,
    configure_host,
    configure_staged_candidate,
    git_command,
    new_host,
)

_DEST = _host.Destination('github', 'owner', 'repo', 'unused', 'account', 'public')
_QUESTION = 'Withdraw v3.3.0 and v3.4.0 and publish v3.5.0? [y/N] '


@pytest.fixture
def withdrawal(
    tmp_path: Path, fake_gh: Path, make_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> _publish.PublishContext:
    source = make_repo(files={'README.md': 'Public content\n'})
    paths = make_paths(tmp_path)
    g, project = configs(source)
    pinned = _source.pin(source, 'HEAD')
    snapshot = _source.read_snapshot(source, pinned.commit)
    store = _store.store_path(paths, project.name)
    commits: list[str] = []
    for version in ('3.1.0', '3.2.0', '3.3.0', '3.4.0'):
        record = _candidate.build_candidate(
            paths, g, project, _candidate.CandidateInputs(snapshot, pinned, version, None)
        )
        commits.append(record.commit)
        git_command(store, 'update-ref', 'refs/heads/main', record.commit)
        git_command(store, 'update-ref', f'refs/tags/v{version}', record.commit)
        _records.candidate_path(paths, project.name).unlink()
    host = new_host(tmp_path)
    configure_host(host, fake_gh, monkeypatch)
    git_command(
        host, 'fetch', str(store), 'refs/heads/main:refs/heads/main', 'refs/tags/*:refs/tags/*'
    )
    _, tags = _candidate.published_refs(paths, project.name)
    kept = commits[1]
    line = _withdrawal.derive_withdrawal(store, kept, commits[2:], tags)
    record = _candidate.build_candidate(
        paths,
        g,
        project,
        _candidate.CandidateInputs(
            snapshot,
            pinned,
            '3.5.0',
            None,
            replaces=kept,
            replace_scope='withdraw',
            withdrawal=_candidate.WithdrawalInputs(line, frozenset(commits)),
        ),
    )
    return _publish.PublishContext(paths, g, project, record, yes=False)


def _approve(monkeypatch: pytest.MonkeyPatch, action: Callable[[], None]) -> None:
    def _reply(prompt: str) -> str:
        assert prompt == _QUESTION
        action()
        return 'y'

    monkeypatch.setattr('builtins.input', _reply)


def _entry(ctx: _publish.PublishContext) -> _withdrawals.WithdrawalEntry:
    tags = ctx.record.prestate_tags
    return _withdrawals.WithdrawalEntry(
        ctx.record.destination.owner,
        ctx.record.destination.repo,
        ctx.record.commit,
        tags['v3.2.0'],
        tuple(_withdrawal.WithdrawnPublication(tags[tag], (tag,)) for tag in ('v3.3.0', 'v3.4.0')),
    )


def _page(tag: str, identifier: int, *, draft: bool = False) -> _host.GitHubRelease:
    return _host.GitHubRelease(
        tag,
        tag,
        'custom notes',
        f'https://example.invalid/{identifier}',
        draft=draft,
        prerelease=False,
        immutable=not draft,
        identifier=identifier,
    )


def _local_state(ctx: _publish.PublishContext) -> tuple[bytes, bytes, bytes]:
    return (
        git_command(ctx.project.source_path, 'for-each-ref', 'refs/pubanon/publications'),
        git_command(_store.store_path(ctx.paths, ctx.project.name), 'for-each-ref'),
        _records.candidate_path(ctx.paths, ctx.project.name).read_bytes(),
    )


def _host_review(
    monkeypatch: pytest.MonkeyPatch,
    *pages: _host.GitHubRelease,
    findings: tuple[str, ...] = (),
) -> None:
    def _pages(_dest: _host.Destination) -> tuple[_host.GitHubRelease, ...]:
        return pages

    def _rules(_dest: _host.Destination) -> _host._RepositoryRules:
        return _host._RepositoryRules(findings)

    monkeypatch.setattr(_host, 'all_releases', _pages)
    monkeypatch.setattr(_host, 'repository_rules', _rules)


def _saved(ctx: _publish.PublishContext) -> _records.CandidateRecord:
    record = _records.load_candidate(ctx.paths, ctx.project.name)
    assert record is not None
    return record


@pytest.mark.parametrize('mode', ['yes', 'piped', 'missing'])
@pytest.mark.parametrize('unknown', [True, False])
def test_withdrawal_refuses_unattended_use_before_any_change(
    withdrawal: _publish.PublishContext,
    fake_gh: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    *,
    unknown: bool,
) -> None:
    yes = mode == 'yes'
    ctx = replace(withdrawal, yes=yes)
    if unknown:
        bookmark = _source.describe_bookmark(
            ctx.project.source_path, ctx.project.name, ctx.record.commit
        )
        _source.ensure_bookmark(bookmark, ctx.record.pinned.commit)
        _history.preserve_previous_tip(ctx.paths, ctx.project.name, ctx.record)
        ctx = replace(
            ctx,
            record=replace(
                ctx.record, source_bookmark=bookmark, state=_records.STATE_UNKNOWN_OUTCOME
            ),
        )
        _records.save_candidate(ctx.paths, ctx.project.name, ctx.record)
    before = _local_state(ctx)
    if mode == 'missing':
        monkeypatch.setattr(sys, 'stdin', None)
    else:
        monkeypatch.setattr(sys.stdin, 'isatty', lambda: yes)
    with pytest.raises(PubanonError) as caught:
        _publish.publish(ctx)
    if unknown:
        assert str(caught.value) == 'the outcome of the last publication is unknown'
        assert caught.value.recovery == 'pubanon publish --resolve'
    else:
        assert str(caught.value) == (
            '--yes cannot approve withdrawing published releases'
            if yes
            else 'withdrawing releases needs an interactive terminal'
        )
    assert _local_state(ctx) == before
    assert gh_calls(fake_gh.parent) == []


@pytest.mark.parametrize('mixed', [False, True])
def test_withdrawal_preview_rows_and_warnings(
    withdrawal: _publish.PublishContext,
    capsys: pytest.CaptureFixture[str],
    *,
    mixed: bool,
) -> None:
    record = withdrawal.record
    tags = record.prestate_tags.copy()
    kept, first, second = (tags[t] for t in ('v3.2.0', 'v3.3.0', 'v3.4.0'))
    if mixed:
        tags['alias'] = first
        del tags['v3.4.0']
        record = replace(record, tag_intent=None)
    line = _withdrawal.split_withdrawal(kept, (first, second), tags, tuple(tags.values()))
    pages = (_page('v3.3.0', 25),) if mixed else (_page('v3.3.0', 25), _page('v3.4.0', 26))
    plan = _releases.PagePlan('none', 'untagged' if mixed else 'disabled')
    package = None if mixed else _config.PackageObservation('pypi', 'example', ())
    question = _withdraw.show_withdrawal_review(record, line, pages, plan, package)
    preview = capsys.readouterr().out
    rows = [' '.join(row.split()) for row in preview.splitlines()]
    target = 'an untagged snapshot' if mixed else 'v3.5.0'
    assert f'Withdraw releases and publish {target}' in rows
    assert 'Repository: public-owner/public-repo (public)' in rows
    assert f'Kept: v3.2.0 ({kept[:7]})' in rows
    assert f'Withdrawn: {first[:7]} v3.3.0' + (', alias' if mixed else '') in rows
    assert f'{second[:7]} ' + ('untagged' if mixed else 'v3.4.0') in rows
    assert f'Commit: {record.commit[:7]} (only parent {kept[:7]})' in rows
    assert (
        f'Updates: main {second[:7]} -> {record.commit[:7]}; '
        + ('delete v3.3.0, alias' if mixed else 'create v3.5.0; delete v3.3.0, v3.4.0')
        in rows
    )
    assert 'Pages to delete: v3.3.0 (published, immutable, id 25)' in rows
    assert ('alias (no page)' if mixed else 'v3.4.0 (published, immutable, id 26)') in rows
    assert (
        'warning: Deleting a release page cannot be undone and deletes its attached files.' in rows
    )
    assert (
        'warning: pubanon deletes the pages first, then pushes. If anything stops it after '
        'a deletion, the deleted pages stay deleted, and pubanon names the command that continues.'
    ) in rows
    assert (
        'warning: pubanon checked for GitHub rules that would refuse the push, but cannot reserve '
        'permissions or rules until the push.'
    ) in rows
    assert 'warning: A withdrawn version cannot be published again on this repository.' in rows
    assert 'Old commits and GitHub activity' in preview
    assert 'Existing clones may retain old history' in preview
    assert 'Public forks and caches may also retain the old commits.' in preview
    assert 'GitHub Releases and uploaded packages are unchanged' not in preview
    if mixed:
        assert 'PyPI' not in preview
        assert second[:7] in question
        assert question.endswith('and publish an untagged snapshot?')
    else:
        assert (
            'warning: Packages already uploaded for v3.3.0 and v3.4.0 stay on PyPI; '
            'remove them there yourself.'
        ) in rows
        assert question == _QUESTION.removesuffix(' [y/N] ')


@pytest.mark.parametrize('cause', ['rules', 'entry', 'unreadable', 'local', 'host'])
def test_withdrawal_stops_before_the_preview(
    withdrawal: _publish.PublishContext,
    fake_gh: Path,
    monkeypatch: pytest.MonkeyPatch,
    cause: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ctx = withdrawal
    record = ctx.record
    store = _store.store_path(ctx.paths, ctx.project.name)
    host = fake_gh.parent / 'host.git'
    log = _withdrawals.withdrawals_path(ctx.paths, ctx.project.name)
    if cause == 'rules':
        _host_review(
            monkeypatch, _page('v3.3.0', 5), findings=('classic branch protection on main',)
        )
        message = 'GitHub rules could refuse this withdrawal'
    elif cause == 'entry':
        entry = _withdrawals.WithdrawalEntry(
            ctx.project.owner,
            ctx.project.repo,
            record.commit,
            record.prestate_tags['v3.1.0'],
            (_withdrawal.WithdrawnPublication(record.prestate_tags['v3.2.0'], ()),),
        )
        _withdrawals.record_withdrawal(ctx.paths, ctx.project.name, entry)
        message = 'withdrawal record conflicts with this withdrawal'
    elif cause == 'unreadable':
        log.write_text('withdrawals = [')
        message = 'withdrawal record is unreadable'
    else:
        git_command(
            store if cause == 'local' else host,
            'update-ref',
            'refs/tags/v3.2.0',
            record.prestate_tags['v3.1.0'],
        )
        message = (
            'local published refs'
            if cause == 'local'
            else 'the final repository does not match what this snapshot expects'
        )
    before = _local_state(ctx)
    refs = git_command(host, 'for-each-ref')
    saved_log = log.read_bytes() if log.exists() else None
    with pytest.raises(PubanonError, match=message) as caught:
        _publish.publish(ctx)
    if cause == 'rules':
        assert (
            caught.value.recovery
            == 'turn the rules off for the withdrawal, then run pubanon publish'
        )
        assert 'classic branch protection on main' in caught.value.render()
        assert 'No push was attempted.' in caught.value.render()
        assert 'v3.3.0 (id 5): pending' in caught.value.render()
    elif cause in {'local', 'host'}:
        assert 'pubanon status --remote' in caught.value.render()
        assert 'v3.2.0' in caught.value.render()
    assert 'Withdraw releases and publish' not in capsys.readouterr().out
    assert _local_state(ctx) == before
    assert git_command(host, 'for-each-ref') == refs
    assert (log.read_bytes() if log.exists() else None) == saved_log
    assert not any('DELETE' in args for args in gh_calls(fake_gh.parent))


@pytest.mark.parametrize('action', ['create', 'keep', 'skip'])
def test_withdrawal_preview_renders_the_new_page_plan(
    withdrawal: _publish.PublishContext,
    monkeypatch: pytest.MonkeyPatch,
    answers: Script,
    action: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ctx = replace(
        withdrawal,
        project=replace(
            withdrawal.project,
            release_page=_config.ReleasePageSettings(enabled=True, draft=True, notes='New notes.'),
        ),
        release_page=_releases.PageRequest(skip=action == 'skip'),
    )
    pages = (_page('v3.4.0', 21, draft=True), _page('v3.1.0', 10, draft=True))
    if action == 'keep':
        pages += (_page('v3.5.0', 22, draft=True),)
    _host_review(monkeypatch, *pages)
    answers([(_QUESTION, 'n')])
    with pytest.raises(PublicationCanceled):
        _publish.publish(ctx)
    out = capsys.readouterr().out
    assert 'v3.4.0 (draft, mutable, id 21)' in out
    if action == 'create':
        assert 'Release page: create draft "v3.5.0"' in out
        assert 'The release page for v3.1.0 is still a draft.' in out
        assert 'New notes.' in out
    else:
        line = (
            'keep existing page (draft) https://example.invalid/22'
            if action == 'keep'
            else 'skipped for this publication'
        )
        assert f'Release page: {line}' in out
        assert 'still a draft' not in out
        assert 'still drafts' not in out


@pytest.fixture
def pages(monkeypatch: pytest.MonkeyPatch) -> ReleasePages:
    monkeypatch.setattr(_host, 'repository_rules', Mock(return_value=_host._RepositoryRules(())))
    return ReleasePages(monkeypatch, _page('v3.4.0', 21), _page('v3.3.0', 20, draft=True))


def test_withdrawal_selects_only_withdrawn_pages_including_drafts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    late, alias, early = _page('v1.10.0', 4), _page('alias', 5), _page('v1.2.0', 3, draft=True)
    pages = (alias, late, _page('v3.2.0', 2), early)
    _host_review(monkeypatch, *pages)
    assert _withdraw.select_withdrawn_pages(_DEST, {early.tag, late.tag, alias.tag, 'bare'}) == (
        early,
        late,
        alias,
    )


@pytest.mark.parametrize('deleted', [False, True])
def test_withdrawal_stops_at_once_when_a_deleted_tag_has_a_new_page(
    pages: ReleasePages,
    monkeypatch: pytest.MonkeyPatch,
    *,
    deleted: bool,
) -> None:
    approved = tuple(sorted(pages.pages.values(), key=lambda p: p.tag))

    def _replaced(dest: _host.Destination, identifier: int) -> bool:
        if not deleted:
            pages.pages.pop(identifier, None)
        pages.pages[30] = _page('v3.3.0', 30)
        return pages.delete(dest, identifier)

    monkeypatch.setattr(_host, 'delete_release', _replaced)
    with pytest.raises(PubanonError, match='fresh preview') as caught:
        _withdraw.delete_withdrawn_pages(_DEST, approved, {p.tag for p in approved})
    assert caught.value.recovery == 'pubanon publish'
    assert 'No push was attempted.' in caught.value.render()
    assert pages.deletes == [20]
    assert 'id 30' in caught.value.render()
    assert 'v3.4.0 (id 21): pending' in caught.value.render()
    if deleted:
        assert 'v3.3.0 (id 20): deleted' in caught.value.render()


@dataclass
class _PublicationHost:
    releases: ReleasePages
    push: Mock
    responses: Path


def test_withdrawal_stops_on_duplicate_ids_during_read_back(
    pages: ReleasePages, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = pages.pages[20], pages.pages[21]
    monkeypatch.setattr(_host, 'all_releases', Mock(side_effect=[(second, second), (), ()]))
    with pytest.raises(PubanonError, match='duplicate release page ID') as caught:
        _withdraw.delete_withdrawn_pages(_DEST, (first, second), {first.tag, second.tag})
    assert pages.deletes == [20]
    assert 'id 20): unverified' in caught.value.render()
    assert 'id 21): pending' in caught.value.render()


@pytest.fixture
def host(pages: ReleasePages, fake_gh: Path, monkeypatch: pytest.MonkeyPatch) -> _PublicationHost:
    attempt = Mock(wraps=_host.push)
    monkeypatch.setattr(_host, 'push', attempt)
    return _PublicationHost(pages, attempt, fake_gh)


@pytest.mark.parametrize('failure', ['evidence', 'before save', 'after save'])
def test_failed_withdrawal_settlement_reports_push_and_persisted_recovery(
    withdrawal: _publish.PublishContext,
    host: _PublicationHost,
    monkeypatch: pytest.MonkeyPatch,
    answers: Script,
    failure: str,
) -> None:
    def _save(paths: _config.Paths, project: str, record: _records.CandidateRecord) -> None:
        if failure == 'after save':
            _records.save_candidate(paths, project, record)
        raise PubanonError('cannot sync candidate state')

    def _reject(*_args: object) -> None:
        if failure == 'evidence':
            monkeypatch.setattr(
                _records,
                'load_publication',
                Mock(side_effect=PubanonError('invalid publication record')),
            )
        else:
            monkeypatch.setattr(_publish, 'save_candidate', _save)
        raise PubanonError('Git push failed', fact='hook declined')

    host.push.side_effect = _reject
    answers([(_QUESTION, 'y')])
    with pytest.raises(PubanonError) as caught:
        _publish.publish(withdrawal)
    report = caught.value.render()
    assert 'Git push failed' in report
    assert 'hook declined' in report
    assert 'main and the tags this push would change are at the values pubanon saved.' in report
    assert (
        'invalid publication record' if failure == 'evidence' else 'cannot sync candidate state'
    ) in report
    assert 'v3.3.0 (id 20): deleted' in report
    assert 'v3.4.0 (id 21): deleted' in report
    retry = 'pubanon publish' if failure == 'after save' else 'pubanon publish --resolve'
    assert caught.value.recovery is not None
    assert caught.value.recovery.rstrip('.').endswith(retry)
    if failure == 'evidence':
        assert 'repair' in caught.value.recovery.lower()
    assert _saved(withdrawal).state == (
        _records.STATE_RETAINED if failure == 'after save' else _records.STATE_UNKNOWN_OUTCOME
    )
    assert host.releases.deletes == [20, 21]
    host.push.assert_called_once()


def test_interrupted_withdrawal_evidence_read_reports_unknown_outcome_and_deleted_pages(
    withdrawal: _publish.PublishContext,
    host: _PublicationHost,
    monkeypatch: pytest.MonkeyPatch,
    answers: Script,
) -> None:
    def _refuse(*_args: object) -> None:
        monkeypatch.setattr(_records, 'load_publication', Mock(side_effect=KeyboardInterrupt))
        raise PubanonError('remote rejected the push')

    host.push.side_effect = _refuse
    answers([(_QUESTION, 'y')])
    with pytest.raises(
        OperationCanceled, match='the outcome of the last publication is unknown'
    ) as caught:
        _publish.publish(withdrawal)
    report = caught.value.render()
    assert 'Recovery information is retained.' in report
    assert 'v3.3.0 (id 20): deleted' in report
    assert 'v3.4.0 (id 21): deleted' in report
    assert caught.value.recovery == 'pubanon publish --resolve'
    assert _saved(withdrawal).state == _records.STATE_UNKNOWN_OUTCOME
    assert host.releases.deletes == [20, 21]
    host.push.assert_called_once()


def test_saved_withdrawal_tag_namespace_conflict_stops_before_confirmation(
    withdrawal: _publish.PublishContext,
    host: _PublicationHost,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ctx = withdrawal
    alias = {'v3.5.0/archive': ctx.record.prestate_tags['v3.2.0']}
    assert ctx.record.poststate_tags is not None
    record = replace(
        ctx.record,
        prestate_tags=ctx.record.prestate_tags | alias,
        poststate_tags=ctx.record.poststate_tags | alias,
    )
    for repo in (
        _store.store_path(ctx.paths, ctx.project.name),
        host.responses.parent / 'host.git',
    ):
        git_command(repo, 'update-ref', 'refs/tags/v3.5.0/archive', record.prestate_tags['v3.2.0'])
    _records.save_candidate(ctx.paths, ctx.project.name, record)
    confirm = Mock(return_value='n')
    monkeypatch.setattr('builtins.input', confirm)
    with pytest.raises(PubanonError) as caught:
        _publish.publish(replace(ctx, record=record))
    assert 'v3.5.0 conflicts with v3.5.0/archive' in caught.value.render()
    assert 'choose another version' in caught.value.render()
    assert 'Withdraw releases and publish' not in capsys.readouterr().out
    confirm.assert_not_called()
    assert host.releases.deletes == []
    host.push.assert_not_called()


def test_withdrawal_branch_only_preview(
    withdrawal: _publish.PublishContext, capsys: pytest.CaptureFixture[str]
) -> None:
    record = replace(withdrawal.record, tag_intent=None)
    tags = record.prestate_tags
    kept, first, last = (tags[tag] for tag in ('v3.2.0', 'v3.3.0', 'v3.4.0'))
    line = _withdrawal.split_withdrawal(kept, (first, last), {'v3.2.0': kept}, (kept,))
    _withdraw.show_withdrawal_review(
        record, line, (), _releases.PagePlan('none', 'untagged'), None
    )
    rows = [' '.join(row.split()) for row in capsys.readouterr().out.splitlines()]
    assert f'Updates: main {last[:7]} -> {record.commit[:7]}' in rows
    assert 'warning: This changes published history.' in ' '.join(rows)
    assert not any(row.startswith(('Pages to delete:', 'Release page:')) for row in rows)


def test_withdrawal_checks_the_final_listing_even_for_a_bare_tag(
    withdrawal: _publish.PublishContext,
    host: _PublicationHost,
    monkeypatch: pytest.MonkeyPatch,
    answers: Script,
) -> None:
    pages = host.releases
    del pages.pages[21]

    def _late_page(
        dest: _host.Destination, *, deadline: float | None = None
    ) -> tuple[_host.GitHubRelease, ...]:
        if pages.deletes and deadline is None:
            pages.pages[31] = _page('v3.4.0', 31)
        return pages.listing(dest)

    monkeypatch.setattr(_host, 'all_releases', _late_page)
    answers([(_QUESTION, 'y')])
    with pytest.raises(PubanonError) as caught:
        _publish.publish(withdrawal)
    report = caught.value.render()
    assert 'v3.4.0' in report
    assert 'v3.3.0 (id 20): deleted' in report
    assert 'No push was attempted.' in report
    host.push.assert_not_called()


def test_withdrawal_checks_the_route_before_pages_and_rules(
    withdrawal: _publish.PublishContext,
    fake_gh: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = replace(withdrawal, project=replace(withdrawal.project, publication_route='staged'))
    configure_staged_candidate(ctx, fake_gh, monkeypatch, commit=ctx.record.prestate_main)
    before = _local_state(ctx)
    with pytest.raises(PubanonError, match='staging evidence does not cover') as caught:
        _publish.publish(ctx)
    assert caught.value.recovery == 'pubanon stage push'
    assert _local_state(ctx) == before
    calls = str(gh_calls(fake_gh.parent))
    assert '/releases' not in calls
    assert '/rules' not in calls
    assert '/protection' not in calls


def test_withdrawal_conflict_at_finalization_keeps_the_unknown_outcome_candidate(
    withdrawal: _publish.PublishContext,
    host: _PublicationHost,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = withdrawal
    conflict = replace(_entry(ctx), withdrawn=_entry(ctx).withdrawn[:1])
    _approve(
        monkeypatch, lambda: _withdrawals.record_withdrawal(ctx.paths, ctx.project.name, conflict)
    )
    with pytest.raises(PubanonError, match='withdrawal record conflicts') as caught:
        _publish.publish(ctx)
    assert 'pubanon publish --resolve' in caught.value.render()
    assert 'v3.3.0 (id 20): deleted' in caught.value.render()
    assert _saved(ctx).state == _records.STATE_UNKNOWN_OUTCOME
    assert _withdrawals.load_withdrawals(ctx.paths, ctx.project.name) == (conflict,)
    assert _candidate.published_refs(ctx.paths, ctx.project.name) == (
        ctx.record.prestate_main,
        ctx.record.prestate_tags,
    )
    assert host.releases.deletes == [20, 21]
    host.push.assert_called_once()


def test_withdrawal_deletes_pages_then_pushes_once(
    withdrawal: _publish.PublishContext,
    pages: ReleasePages,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ctx = withdrawal
    original_push = _host.push
    pushes: list[list[str]] = []
    kept = _page('v3.2.0', 12)
    pages.pages[12] = kept

    def _confirmed() -> None:
        assert pages.deletes == []
        capsys.readouterr()
        # Title and notes do not change what the operator approved for deletion.
        pages.pages[20] = replace(pages.pages[20], title='Edited title', notes='Edited notes')

    def _push(dest: _host.Destination, store: Path, args: list[str]) -> None:
        assert pages.deletes == [20, 21]
        assert _saved(ctx).state == _records.STATE_UNKNOWN_OUTCOME
        pushes.append(args)
        original_push(dest, store, args)

    _approve(monkeypatch, _confirmed)
    monkeypatch.setattr(_host, 'push', _push)
    _publish.publish(ctx)
    assert len(pushes) == 1
    assert '--atomic' in pushes[0]
    assert pages.pages == {12: kept}
    post = _records.candidate_poststate(ctx.record)
    assert _host.ls_remote(
        _releases.recorded_destination(ctx.record), ctx.paths, ctx.project.name
    ) == _host.RemoteRefs(*post)
    assert _candidate.published_refs(ctx.paths, ctx.project.name) == post
    assert _records.load_candidate(ctx.paths, ctx.project.name) is None
    assert _withdrawals.load_withdrawals(ctx.paths, ctx.project.name) == (_entry(ctx),)
    publication = _records.load_publication(ctx.paths, ctx.project.name, ctx.record.commit)
    assert publication is not None
    assert publication.replaces is None
    assert publication.replace_scope is None
    out = capsys.readouterr().out
    for label in (
        'Kept:',
        'Withdrawn:',
        'New:',
        'Deleted pages:',
        'v3.3.0 (id 20): deleted',
        'v3.4.0 (id 21): deleted',
    ):
        assert label in out
    assert 'Moved tags:' not in out
    assert 'Corrected snapshot:' not in out


def test_withdrawal_description_failure_deletes_nothing(
    withdrawal: _publish.PublishContext,
    host: _PublicationHost,
    monkeypatch: pytest.MonkeyPatch,
    answers: Script,
) -> None:
    monkeypatch.setattr(
        _host, 'sync_repository_description', Mock(side_effect=PubanonError('description refused'))
    )
    answers([(_QUESTION, 'y')])
    with pytest.raises(PubanonError, match='description could not be synchronized') as caught:
        _publish.publish(withdrawal)
    assert 'description refused' in caught.value.render()
    assert 'v3.3.0 (id 20): pending' in caught.value.render()
    assert host.releases.deletes == []
    host.push.assert_not_called()


def test_withdrawal_exempts_only_withdrawn_tags_from_the_immutable_refusal(
    withdrawal: _publish.PublishContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = withdrawal.record
    dest = _releases.recorded_destination(record)
    pages = (_page('v3.3.0', 1), _page('v3.2.0', 2))
    _host_review(monkeypatch, *pages)
    _publish._refuse_immutable_tag_changes(dest, record)
    assert record.poststate_tags is not None
    moved = replace(record, poststate_tags=record.poststate_tags | {'v3.2.0': record.commit})
    with pytest.raises(
        PubanonError, match='published tags have immutable release pages'
    ) as caught:
        _publish._refuse_immutable_tag_changes(dest, moved)
    assert caught.value.fact is not None
    assert 'v3.2.0' in caught.value.fact
    assert 'v3.3.0' not in caught.value.fact


def test_withdrawal_new_tag_page_follows_ordinary_rules(
    withdrawal: _publish.PublishContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = withdrawal
    existing = _page('v3.5.0', 22, draft=True)
    _host_review(monkeypatch, existing)
    request = _releases.PageRequest(requested=True)
    args = (ctx.paths, ctx.global_config, ctx.project, ctx.record)
    plan = _releases.plan_publication_page(*args, request)
    assert (plan.action, plan.existing) == ('keep', existing)
    with pytest.raises(
        PubanonError, match='release page already exists with different content or status'
    ):
        _releases.plan_publication_page(*args, replace(request, notes=b'different notes'))


def test_withdrawal_page_creation_failure_after_landing_reports_page_outcomes(
    withdrawal: _publish.PublishContext,
    host: _PublicationHost,
    monkeypatch: pytest.MonkeyPatch,
    answers: Script,
) -> None:
    ctx = replace(
        withdrawal, release_page=_releases.PageRequest(requested=True, notes=b'New notes')
    )
    monkeypatch.setattr(
        _releases, 'apply_change', Mock(side_effect=PubanonError('page creation refused'))
    )
    answers([(_QUESTION, 'y')])
    with pytest.raises(PubanonError) as caught:
        _publish.publish(ctx)
    report = caught.value.render()
    assert 'page creation refused' in report
    assert 'pubanon release create' in report
    assert 'v3.4.0 (id 21): deleted' in report
    assert host.releases.deletes == [20, 21]
    assert _records.load_candidate(ctx.paths, ctx.project.name) is None
    host.push.assert_called_once()


def test_withdrawal_rechecks_owner_before_deleting_pages(
    withdrawal: _publish.PublishContext, host: _PublicationHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _transfer() -> None:
        facts = Mock(return_value=('other-owner', withdrawal.project.repo, 'public'))
        monkeypatch.setattr(_host, 'repository_facts', facts)

    _approve(monkeypatch, _transfer)
    with pytest.raises(PubanonError, match='repository owner'):
        _publish.publish(withdrawal)
    assert host.releases.deletes == []
    host.push.assert_not_called()


@pytest.mark.parametrize('phase', ['preview', 'recheck'])
def test_withdrawal_refuses_overlapping_release_listing_pages(
    withdrawal: _publish.PublishContext,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    phase: str,
) -> None:
    first = _page('v3.3.0', 20, draft=True)
    second = _page('v3.4.0', 21)
    overlap = phase == 'preview'

    def _read_page(
        _dest: _host.Destination, *, page: int, per_page: int, deadline: float | None = None
    ) -> tuple[_host.GitHubRelease, ...]:
        del deadline
        if page == 1:
            filler = (_page('kept', i + 100) for i in range(per_page - 1))
            return (*filler, first)
        assert page == 2
        if overlap:
            # The same ID is invalid even if one row falls outside the withdrawn tags.
            repeated = first if phase == 'preview' else replace(first, tag='kept')
            return repeated, second
        return (second,)

    def _confirm(prompt: str) -> str:
        nonlocal overlap
        assert prompt == _QUESTION
        overlap = True
        return 'y' if phase == 'recheck' else 'n'

    confirm = Mock(side_effect=_confirm)
    delete = Mock(side_effect=AssertionError('DELETE after a repeated release ID'))
    push = Mock()
    monkeypatch.setattr(_host, '_read_release_page', _read_page)
    monkeypatch.setattr(_host, 'repository_rules', Mock(return_value=_host._RepositoryRules(())))
    monkeypatch.setattr(_host, 'find_release_by_id', Mock(return_value=first))
    monkeypatch.setattr(_host, 'delete_release', delete)
    monkeypatch.setattr(_host, 'push', push)
    monkeypatch.setattr('builtins.input', confirm)
    with pytest.raises(PubanonError) as caught:
        _publish.publish(withdrawal)
    report = caught.value.render()
    assert 'duplicate release page ID 20' in report
    assert 'No push was attempted.' in report
    assert caught.value.recovery == 'pubanon publish'
    preview = capsys.readouterr().out
    if phase == 'preview':
        assert 'No release pages were approved or deleted.' in report
        assert 'Withdraw releases and publish' not in preview
        confirm.assert_not_called()
    else:
        assert 'Withdraw releases and publish' in preview
        confirm.assert_called_once()
        assert 'v3.3.0 (id 20): pending' in report
        assert 'v3.4.0 (id 21): pending' in report
    delete.assert_not_called()
    push.assert_not_called()


@pytest.mark.parametrize('response', ['GET 404', 'DELETE 404', 'DELETE success'])
def test_withdrawal_read_back_with_two_approved_pages_on_the_same_tag(
    pages: ReleasePages, monkeypatch: pytest.MonkeyPatch, response: str
) -> None:
    tag = 'v3.3.0'
    pages.pages[21] = _page(tag, 21, draft=True)
    approved = _withdraw.select_withdrawn_pages(_DEST, {tag})
    if response == 'DELETE success':
        outcomes = _withdraw.delete_withdrawn_pages(_DEST, approved, {tag})
        assert [outcome.outcome for outcome in outcomes] == ['deleted', 'deleted']
        assert pages.deletes == [20, 21]
        return

    if response == 'GET 404':
        del pages.pages[20]
    else:

        def _delete(dest: _host.Destination, identifier: int) -> bool:
            if identifier == 20:
                del pages.pages[identifier]
            return pages.delete(dest, identifier)

        monkeypatch.setattr(_host, 'delete_release', _delete)

    with pytest.raises(PubanonError, match=r'another release page \(id 21\)') as caught:
        _withdraw.delete_withdrawn_pages(_DEST, approved, {tag})
    report = caught.value.render()
    assert 'No push was attempted.' in report
    assert 'v3.3.0 (id 20): unverified' in report
    assert 'v3.3.0 (id 21): pending' in report
    assert caught.value.recovery == 'pubanon publish'
    assert pages.deletes == ([] if response == 'GET 404' else [20])


def test_withdrawal_rerun_skips_pages_already_deleted(
    withdrawal: _publish.PublishContext,
    host: _PublicationHost,
    monkeypatch: pytest.MonkeyPatch,
    answers: Script,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def _lost_response(dest: _host.Destination, identifier: int) -> bool:
        host.releases.delete(dest, identifier)
        raise KeyboardInterrupt

    ctx = withdrawal
    with monkeypatch.context() as fault:
        fault.setattr(_host, 'delete_release', _lost_response)
        for identifier in (20, 21):
            answers([(_QUESTION, 'y')])
            with pytest.raises(OperationCanceled) as caught:
                _publish.publish(ctx)
            assert f'(id {identifier}): unverified' in caught.value.render()
            ctx = replace(ctx, record=_saved(ctx))
            assert ctx.record.state == _records.STATE_RETAINED
            host.push.assert_not_called()
    capsys.readouterr()
    answers([(_QUESTION, 'y')])
    _publish.publish(ctx)
    assert host.releases.deletes == [20, 21]
    assert '(id 20)' not in capsys.readouterr().out
    host.push.assert_called_once()


def test_withdrawal_selects_pages_even_when_release_pages_are_off(
    withdrawal: _publish.PublishContext,
    monkeypatch: pytest.MonkeyPatch,
    answers: Script,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _host_review(monkeypatch, _page('v3.3.0', 20))
    answers([(_QUESTION, '')])
    with pytest.raises(PublicationCanceled):
        _publish.publish(withdrawal)
    out = capsys.readouterr().out
    assert 'v3.3.0 (published, immutable, id 20)' in out
    assert 'release pages are off for this project' in out


@pytest.mark.parametrize('change', ['retag', 'new', 'by-id'])
def test_withdrawal_stops_for_a_fresh_preview_when_a_page_changed(
    withdrawal: _publish.PublishContext,
    host: _PublicationHost,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    pages = host.releases

    def _change() -> None:
        if change == 'retag':
            pages.pages[20] = replace(pages.pages[20], tag='kept')
        elif change == 'new':
            pages.pages[30] = _page('v3.3.0', 30)
        else:
            monkeypatch.setattr(
                _host,
                'find_release_by_id',
                Mock(return_value=replace(pages.pages[20], prerelease=True)),
            )

    _approve(monkeypatch, _change)
    with pytest.raises(PubanonError, match='fresh preview') as caught:
        _publish.publish(withdrawal)
    assert 'No push was attempted.' in caught.value.render()
    if change == 'by-id':
        assert 'v3.3.0 (id 20): still present' in caught.value.render()
    assert caught.value.recovery == 'pubanon publish'
    assert pages.deletes == []
    host.push.assert_not_called()


@pytest.mark.parametrize('case', ['GET absent', 'GET replaced', 'DELETE absent', 'GET refused'])
def test_withdrawal_404_handling(
    pages: ReleasePages,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    approved = tuple(sorted(pages.pages.values(), key=lambda p: p.tag))
    dest = _DEST
    tags = {page.tag for page in approved}

    def _get(dest: _host.Destination, identifier: int) -> _host.GitHubRelease | None:
        if identifier == 20:
            if case == 'GET refused':
                raise PubanonError('page lookup refused')
            if case.startswith('GET'):
                del pages.pages[identifier]
            if case == 'GET replaced':
                pages.pages[30] = _page('v3.3.0', 30)
        return pages.by_id(dest, identifier)

    def _delete(dest: _host.Destination, identifier: int) -> bool:
        if case == 'DELETE absent' and identifier == 20:
            del pages.pages[identifier]
        return pages.delete(dest, identifier)

    monkeypatch.setattr(_host, 'find_release_by_id', _get)
    monkeypatch.setattr(_host, 'delete_release', _delete)
    if case.endswith('absent'):
        outcomes = _withdraw.delete_withdrawn_pages(dest, approved, tags)
        assert [page.outcome for page in outcomes] == ['absent', 'deleted']
        assert pages.deletes == ([20, 21] if case.startswith('DELETE') else [21])
    else:
        with pytest.raises(PubanonError) as caught:
            _withdraw.delete_withdrawn_pages(dest, approved, tags)
        assert (
            'fresh preview' if case == 'GET replaced' else 'page lookup refused'
        ) in caught.value.render()
        assert 'v3.3.0 (id 20): unverified' in caught.value.render()
        assert 'v3.4.0 (id 21): pending' in caught.value.render()
        assert pages.deletes == []


@pytest.mark.parametrize('change', ['rules', 'selection'])
def test_withdrawal_rechecks_rules_and_pages_after_confirmation(
    withdrawal: _publish.PublishContext,
    host: _PublicationHost,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    def _change() -> None:
        if change == 'rules':
            monkeypatch.setattr(
                _host,
                'repository_rules',
                Mock(return_value=_host._RepositoryRules(('classic protection',))),
            )
        else:
            del host.releases.pages[21]

    _approve(monkeypatch, _change)
    with pytest.raises(PubanonError) as caught:
        _publish.publish(withdrawal)
    report = caught.value.render()
    assert ('classic protection' if change == 'rules' else 'fresh preview') in report
    assert 'v3.3.0 (id 20): pending' in report
    assert 'v3.4.0 (id 21): pending' in report
    assert 'No push was attempted.' in report
    assert caught.value.recovery == (
        'turn the rules off for the withdrawal, then run pubanon publish'
        if change == 'rules'
        else 'pubanon publish'
    )
    assert host.releases.deletes == []
    host.push.assert_not_called()


@pytest.mark.parametrize('bare', [False, True], ids=['release-pages-off', 'bare-tag'])
def test_withdrawal_pushes_bare_tags_and_deletes_pages_with_release_pages_off(
    withdrawal: _publish.PublishContext,
    host: _PublicationHost,
    answers: Script,
    *,
    bare: bool,
) -> None:
    pages = host.releases
    if bare:
        pages.pages.clear()
    answers([(_QUESTION, 'y')])
    _publish.publish(withdrawal)
    assert pages.deletes == ([] if bare else [20, 21])
    assert pages.pages == {}
    host.push.assert_called_once()
    assert not any('POST' in args for args in gh_calls(host.responses.parent))
    assert b'v3.4.0' not in git_command(host.responses.parent / 'host.git', 'tag')


@pytest.mark.parametrize('cause', ['refused', 'interrupt', 'read-back'])
def test_withdrawal_stops_before_the_push_on_a_failed_deletion(
    withdrawal: _publish.PublishContext,
    host: _PublicationHost,
    monkeypatch: pytest.MonkeyPatch,
    answers: Script,
    cause: str,
) -> None:
    def _delete(dest: _host.Destination, identifier: int) -> bool:
        if identifier == 21:
            if cause == 'interrupt':
                raise KeyboardInterrupt
            if cause == 'refused':
                raise PubanonError('DELETE refused', recovery='restore page permissions')
            monkeypatch.setattr(_host, 'all_releases', Mock(side_effect=ObservationTimeoutError()))
        return host.releases.delete(dest, identifier)

    monkeypatch.setattr(_host, 'delete_release', _delete)
    answers([(_QUESTION, 'y')])
    with pytest.raises(OperationCanceled if cause == 'interrupt' else PubanonError) as caught:
        _publish.publish(withdrawal)
    report = caught.value.render()
    assert 'v3.3.0 (id 20): deleted' in report
    assert 'v3.4.0 (id 21): unverified' in report
    if cause == 'refused':
        assert 'restore page permissions' in report
    assert 'No push was attempted.' in report
    assert caught.value.recovery == 'pubanon publish'
    assert _saved(withdrawal).state == _records.STATE_RETAINED
    host.push.assert_not_called()


@pytest.mark.parametrize(
    'absent_at',
    [101.5, 108.0, None],
    ids=['stale-listing', 'late-convergence', 'budget-exhausted'],
)
def test_withdrawal_polls_stale_listings_within_the_read_back_budget(
    pages: ReleasePages,
    monkeypatch: pytest.MonkeyPatch,
    absent_at: float | None,
) -> None:
    page = pages.pages[20]
    now = 100.0
    waits: list[float] = []

    def _sleep(seconds: float) -> None:
        nonlocal now
        assert seconds > 0
        waits.append(seconds)
        now += seconds

    def _listing(
        _dest: _host.Destination, *, deadline: float | None = None
    ) -> tuple[_host.GitHubRelease, ...]:
        if deadline is not None:
            assert deadline == pytest.approx(110.0)
            assert now < deadline
            if absent_at is None or now < absent_at:
                return (page,)
        return tuple(pages.pages.values())

    monkeypatch.setattr(_withdraw, '_monotonic', lambda: now, raising=False)
    monkeypatch.setattr(_withdraw, '_sleep', _sleep, raising=False)
    monkeypatch.setattr(_host, 'all_releases', _listing)
    dest = _DEST
    if absent_at is not None:
        assert _withdraw.delete_withdrawn_pages(dest, (page,), {page.tag}) == (
            _withdraw.PageOutcome(page.tag, 20, 'deleted'),
        )
    else:
        with pytest.raises(PubanonError) as caught:
            _withdraw.delete_withdrawn_pages(dest, (page,), {page.tag})
        assert 'v3.3.0 (id 20): still present' in caught.value.render()
        assert 'No push was attempted.' in caught.value.render()
        assert caught.value.recovery == 'pubanon publish'
    assert waits[0] == pytest.approx(0.5)
    assert pages.deletes == [20]


@pytest.mark.parametrize('scenario', ['staged commit', 'required checks', 'direct'])
def test_withdrawal_rechecks_the_route_after_confirmation(
    withdrawal: _publish.PublishContext,
    host: _PublicationHost,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> None:
    project = replace(
        withdrawal.project,
        publication_route='direct' if scenario == 'direct' else 'staged',
        required_checks=('build',) if scenario != 'staged commit' else (),
        ci_workflow=None,
    )
    record = replace(
        withdrawal.record, fingerprint=_config.fingerprint(withdrawal.global_config, project)
    )
    ctx = replace(withdrawal, project=project, record=record)
    _records.save_candidate(ctx.paths, ctx.project.name, record)
    if scenario != 'direct':
        configure_staged_candidate(ctx, host.responses, monkeypatch)
    monkeypatch.setattr(
        _host, 'check_result', Mock(return_value=_host.CheckVerdict('build', 'success', 'success'))
    )

    def _change() -> None:
        if scenario == 'staged commit':
            stage = _stage.load_stage(ctx.paths, project.name)
            assert stage is not None
            _stage._save_stage(
                ctx.paths, project.name, replace(stage, commit=ctx.record.prestate_tags['v3.4.0'])
            )
        else:
            monkeypatch.setattr(
                _host,
                'check_result',
                Mock(return_value=_host.CheckVerdict('build', 'unacceptable', 'failure')),
            )

    _approve(monkeypatch, _change)
    if scenario == 'direct':
        _publish.publish(ctx)
        assert host.releases.deletes == [20, 21]
        host.push.assert_called_once()
    else:
        expected = (
            'staging evidence does not cover'
            if scenario == 'staged commit'
            else 'required staging checks are not acceptable'
        )
        with pytest.raises(PubanonError, match=expected) as caught:
            _publish.publish(ctx)
        assert 'v3.4.0 (id 21): pending' in caught.value.render()
        assert host.releases.deletes == []
        host.push.assert_not_called()


@pytest.mark.parametrize('location', ['local', 'host'])
def test_withdrawal_ref_change_after_confirmation_uses_the_existing_mismatch_errors(
    withdrawal: _publish.PublishContext,
    host: _PublicationHost,
    monkeypatch: pytest.MonkeyPatch,
    location: str,
) -> None:
    ctx = withdrawal
    store = _store.store_path(ctx.paths, ctx.project.name)

    def _move() -> None:
        git_command(
            store if location == 'local' else host.responses.parent / 'host.git',
            'update-ref',
            'refs/tags/v3.2.0',
            ctx.record.prestate_tags['v3.1.0'],
        )

    _approve(monkeypatch, _move)
    with pytest.raises(
        PubanonError,
        match='local published refs' if location == 'local' else 'final repository does not match',
    ) as caught:
        _publish.publish(ctx)
    assert caught.value.recovery is not None
    assert caught.value.recovery.startswith('pubanon status --remote')
    assert 'v3.3.0 (id 20): pending' in caught.value.render()
    assert _saved(ctx).state == _records.STATE_RETAINED
    assert host.releases.deletes == []
    host.push.assert_not_called()


@pytest.mark.parametrize('failure', ['lease race', 'refused push', 'mixed readback'])
def test_withdrawal_settlement_keeps_push_facts_and_page_outcomes(
    withdrawal: _publish.PublishContext,
    host: _PublicationHost,
    monkeypatch: pytest.MonkeyPatch,
    answers: Script,
    failure: str,
) -> None:
    ctx = withdrawal
    original_push = _host.push

    def _push(dest: _host.Destination, store: Path, args: list[str]) -> None:
        assert host.releases.deletes == [20, 21]
        repo = host.responses.parent / 'host.git'
        if failure == 'refused push':
            raise PubanonError('remote rejected the push', fact='tag deletions refused')
        if failure == 'lease race':
            git_command(repo, 'update-ref', 'refs/tags/v3.4.0', ctx.record.prestate_tags['v3.2.0'])
        original_push(dest, store, args)
        if failure == 'mixed readback':
            git_command(repo, 'update-ref', 'refs/heads/main', ctx.record.prestate_tags['v3.4.0'])

    monkeypatch.setattr(_host, 'push', _push)
    answers([(_QUESTION, 'y')])
    with pytest.raises(PubanonError) as caught:
        _publish.publish(ctx)
    report = caught.value.render()
    assert 'v3.3.0 (id 20): deleted' in report
    assert 'v3.4.0 (id 21): deleted' in report
    if failure == 'refused push':
        assert 'remote rejected the push' in report
        assert 'tag deletions refused' in report
        assert (
            'main and the tags this push would change are at the values pubanon saved.' in report
        )
        assert 'then run pubanon publish' in report
        assert _saved(ctx).state == _records.STATE_RETAINED
    else:
        assert 'publication outcome is indeterminate' in report
        assert 'pubanon publish --resolve' in report
        assert _saved(ctx).state == _records.STATE_UNKNOWN_OUTCOME


@pytest.mark.parametrize('boundary', ['publication record', 'withdrawal record', 'local refs'])
def test_withdrawal_resolve_finishes_a_landed_push_and_records_once(
    withdrawal: _publish.PublishContext,
    host: _PublicationHost,
    monkeypatch: pytest.MonkeyPatch,
    answers: Script,
    boundary: str,
) -> None:
    ctx = withdrawal
    path = _records.candidate_path(ctx.paths, ctx.project.name)
    unlink = Path.unlink

    def _unlink(target: Path, *, missing_ok: bool = False) -> None:
        if target == path:
            raise KeyboardInterrupt
        unlink(target, missing_ok=missing_ok)

    with monkeypatch.context() as fault:
        if boundary == 'publication record':
            fault.setattr(_withdrawals, 'record_withdrawal', Mock(side_effect=KeyboardInterrupt))
        elif boundary == 'withdrawal record':
            fault.setattr(_publish, '_finalize', Mock(side_effect=KeyboardInterrupt))
        else:
            fault.setattr(Path, 'unlink', _unlink)
        answers([(_QUESTION, 'y')])
        with pytest.raises(OperationCanceled, match='Local finalization is incomplete') as caught:
            _publish.publish(ctx)
    assert 'v3.4.0 (id 21): deleted' in caught.value.render()
    retained = _saved(ctx)
    assert retained.state == _records.STATE_UNKNOWN_OUTCOME
    assert _records.load_publication(ctx.paths, ctx.project.name, ctx.record.commit) is not None
    assert _withdrawals.load_withdrawals(ctx.paths, ctx.project.name) == (
        () if boundary == 'publication record' else (_entry(ctx),)
    )
    post = _records.candidate_poststate(ctx.record)
    assert _candidate.published_refs(ctx.paths, ctx.project.name) == (
        post if boundary == 'local refs' else (ctx.record.prestate_main, ctx.record.prestate_tags)
    )
    git_command(
        host.responses.parent / 'host.git',
        'update-ref',
        'refs/heads/main',
        ctx.record.prestate_tags['v3.4.0'],
    )
    changed = replace(
        ctx,
        project=replace(ctx.project, owner='different-owner', repo='different-repo'),
        record=retained,
    )
    with pytest.raises(PubanonError, match='snapshot landed and must not be retried'):
        _publish.resolve(changed)
    assert _withdrawals.load_withdrawals(ctx.paths, ctx.project.name) == (_entry(ctx),)
    assert _records.load_candidate(ctx.paths, ctx.project.name) is None
    assert _candidate.published_refs(ctx.paths, ctx.project.name) == post
    assert host.releases.deletes == [20, 21]
    host.push.assert_called_once()
