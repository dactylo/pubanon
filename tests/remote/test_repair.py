from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from pubanon._config import Paths, fingerprint, load_project, save_project
from pubanon._errors import OperationCanceled, PubanonError
from pubanon._remote import _host, _publish, _repair
from pubanon._run import GitResult
from pubanon._snapshots import (
    _audit,
    _candidate,
    _discard,
    _history,
    _records,
    _source,
    _store,
    _verification,
)
from tests._git import remove_tree
from tests._setup import make_paths
from tests.remote.test_publish import (
    configs as _publish_configs,
)
from tests.remote.test_publish import (
    configure_host,
    context,
    git_command,
    literal_history_commit,
    new_host,
    remote_ref,
    second_source_commit,
)


def _published_repair_context(
    fake_gh: Path, make_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> tuple[_publish.PublishContext, _host.Destination, Path]:
    source = make_repo(files={'README.md': 'public\n'})
    host = new_host(source.parent)
    configure_host(host, fake_gh, monkeypatch)
    ctx = context(source.parent, source)
    _publish.publish(ctx)
    destination = _host.verify_destination(ctx.paths, ctx.global_config, ctx.project)
    return ctx, destination, host


@pytest.mark.slow
def test_rebuild_store_from_host_allows_following_release(
    tmp_path: Path,
    fake_gh: Path,
    make_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = make_repo(files={'README.md': 'first\n'})
    host = new_host(tmp_path)
    configure_host(host, fake_gh, monkeypatch)
    first = context(tmp_path, source)
    _publish.publish(first)
    store = _store.store_path(first.paths, first.project.name)
    remove_tree(store)
    destination = _host.verify_destination(first.paths, first.global_config, first.project)

    _repair.rebuild_store(first.paths, (first.global_config, first.project), destination, yes=True)

    assert remote_ref(store, 'refs/heads/main') == first.record.commit
    second_source_commit(source)
    second = context(tmp_path, source)
    _publish.publish(second)
    assert remote_ref(host, 'refs/heads/main') == second.record.commit


@pytest.mark.slow
def test_rebuild_store_preserves_existing_history_when_fetch_fails(
    tmp_path: Path,
    fake_gh: Path,
    make_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = make_repo(files={'README.md': 'first\n'})
    host = new_host(tmp_path)
    configure_host(host, fake_gh, monkeypatch)
    ctx = context(tmp_path, source)
    _publish.publish(ctx)
    store = _store.store_path(ctx.paths, ctx.project.name)
    destination = _host.verify_destination(ctx.paths, ctx.global_config, ctx.project)

    def _fail_fetch(
        _destination: _host.Destination,
        _store: Path,
        _refspecs: list[str],
    ) -> GitResult:
        raise PubanonError('simulated fetch failure')

    monkeypatch.setattr(_host, 'fetch', _fail_fetch)

    with pytest.raises(PubanonError, match='simulated fetch failure'):
        _repair.rebuild_store(ctx.paths, (ctx.global_config, ctx.project), destination, yes=True)

    assert remote_ref(store, 'refs/heads/main') == ctx.record.commit
    git_command(store, 'cat-file', '-e', f'{ctx.record.commit}^{{commit}}')


@pytest.mark.slow
def test_rebuild_store_refreshes_stale_existing_store(
    tmp_path: Path,
    fake_gh: Path,
    make_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = make_repo(files={'README.md': 'first\n'})
    host = new_host(tmp_path)
    configure_host(host, fake_gh, monkeypatch)
    first = context(tmp_path, source)
    _publish.publish(first)
    store = _store.store_path(first.paths, first.project.name)
    second_source_commit(source)
    second = context(tmp_path, source)
    git_command(
        store,
        'push',
        str(host),
        f'{second.record.commit}:refs/heads/main',
        f'{second.record.commit}:refs/tags/v2.0.0',
    )
    _discard.discard(first.paths, first.project.name, force=False)
    git_command(store, 'update-ref', 'refs/tags/local-only', first.record.commit)
    destination = _host.verify_destination(first.paths, first.global_config, first.project)

    result = _repair.rebuild_store(
        first.paths, (first.global_config, first.project), destination, yes=True
    )

    assert remote_ref(store, 'refs/heads/main') == second.record.commit
    assert remote_ref(store, 'refs/tags/v2.0.0') == second.record.commit
    assert remote_ref(store, 'refs/tags/local-only') is None

    assert result.refs == _host.RemoteRefs(
        second.record.commit,
        {'v2.0.0': second.record.commit},
    )
    assert result.audit == _audit.HistoryAudit((), (), ())


@pytest.mark.slow
def test_rebuild_store_restores_current_findings_without_acknowledgment_or_ancestry(
    tmp_path: Path,
    fake_gh: Path,
    make_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = make_repo(files={'README.md': 'public\n'})
    host = new_host(tmp_path)
    configure_host(host, fake_gh, monkeypatch)
    ctx = context(tmp_path, source)
    _publish.publish(ctx)
    store = _store.store_path(ctx.paths, ctx.project.name)
    tree = git_command(host, 'rev-parse', 'main^{tree}').decode().strip()
    restored = literal_history_commit(host, tree, message=b'Private Person\n')
    git_command(host, 'update-ref', 'refs/heads/main', restored)
    git_command(store, 'symbolic-ref', 'refs/pubanon/repair/stale', 'refs/heads/main')
    git_command(store, 'update-ref', 'refs/pubanon/unrelated', ctx.record.commit)
    archive_ref = _records.publication_ref(ctx.record.commit)
    record_path = _records.publication_path(ctx.paths, ctx.project.name, ctx.record.commit)
    original_record = record_path.read_bytes()
    assert remote_ref(store, archive_ref) == ctx.record.commit
    destination = _host.verify_destination(ctx.paths, ctx.global_config, ctx.project)
    save_project(ctx.paths, ctx.project)

    result = _repair.rebuild_store(
        ctx.paths, (ctx.global_config, ctx.project), destination, yes=True
    )

    assert result.refs == _host.RemoteRefs(restored, {})
    assert remote_ref(store, 'refs/heads/main') == restored
    assert any(finding.term == 'Private Person' for finding in result.audit.findings)
    assert not result.audit.identity_problems
    assert load_project(ctx.paths, ctx.project.name).acknowledged_exposure == ''
    assert git_command(store, 'for-each-ref', 'refs/pubanon/repair/') == b''
    assert remote_ref(store, 'refs/pubanon/unrelated') == ctx.record.commit
    assert remote_ref(store, archive_ref) == ctx.record.commit
    assert record_path.read_bytes() == original_record
    assert _history.select_publication(ctx.paths, ctx.project.name, ctx.record.commit).record


@pytest.mark.slow
def test_repair_decline_preserves_newer_local_refs(
    tmp_path: Path,
    fake_gh: Path,
    make_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = make_repo(files={'README.md': 'first\n'})
    host = new_host(tmp_path)
    configure_host(host, fake_gh, monkeypatch)
    first = context(tmp_path, source, version='1.0.0')
    _publish.publish(first)
    second_source_commit(source)
    second = context(tmp_path, source, version='2.0.0')
    _publish.publish(second)
    store = _store.store_path(first.paths, first.project.name)
    git_command(host, 'update-ref', 'refs/heads/main', first.record.commit)
    git_command(host, 'update-ref', '-d', 'refs/tags/v2.0.0')
    local_before = git_command(store, 'for-each-ref')
    host_before = git_command(host, 'for-each-ref')
    destination = _host.verify_destination(first.paths, first.global_config, first.project)
    capsys.readouterr()
    answers = ['n']

    def _decline(prompt: str) -> str:
        assert prompt == 'Replace local publication refs with verified GitHub refs? [y/n] '
        output = capsys.readouterr().out
        assert f'refs/heads/main: {second.record.commit} -> {first.record.commit}' in output
        assert f'refs/tags/v2.0.0: {second.record.commit} -> absent' in output
        return answers.pop(0)

    monkeypatch.setattr('builtins.input', _decline)
    with pytest.raises(OperationCanceled, match=r'Canceled\. Nothing was restored.'):
        _repair.rebuild_store(
            first.paths, (first.global_config, first.project), destination, yes=False
        )
    assert not answers
    assert git_command(store, 'for-each-ref') == local_before
    assert git_command(host, 'for-each-ref') == host_before


@pytest.mark.slow
def test_repair_noop_avoids_consent_and_managed_ref_writes(
    fake_gh: Path, make_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, destination, host = _published_repair_context(fake_gh, make_repo, monkeypatch)
    store = _store.store_path(ctx.paths, ctx.project.name)
    local_before, host_before = (
        git_command(store, 'for-each-ref'),
        git_command(host, 'for-each-ref'),
    )

    def _refuse_action(*_args: object) -> None:
        pytest.fail('no-op repair requested consent or wrote managed refs')

    monkeypatch.setattr('builtins.input', _refuse_action)
    monkeypatch.setattr(_repair, '_install_repair_refs', _refuse_action)
    result = _repair.rebuild_store(
        ctx.paths, (ctx.global_config, ctx.project), destination, yes=False
    )
    assert result.refs == _host.RemoteRefs(ctx.record.commit, {})
    assert git_command(store, 'for-each-ref') == local_before
    assert git_command(host, 'for-each-ref') == host_before


@pytest.mark.slow
@pytest.mark.parametrize('failure', ['locked-tag', 'changed-main'])
def test_rebuild_store_atomic_failure_preserves_managed_refs(
    failure: str,
    tmp_path: Path,
    fake_gh: Path,
    make_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = make_repo(files={'README.md': 'public\n'})
    host = new_host(tmp_path)
    configure_host(host, fake_gh, monkeypatch)
    ctx = context(tmp_path, source, version='1.0.0')
    _publish.publish(ctx)
    store = _store.store_path(ctx.paths, ctx.project.name)
    tree = git_command(host, 'rev-parse', 'main^{tree}').decode().strip()
    advanced = literal_history_commit(host, tree, message=b'advance\n', parent=ctx.record.commit)
    git_command(host, 'update-ref', 'refs/heads/main', advanced)
    git_command(host, 'update-ref', 'refs/tags/v2.0.0', advanced)
    git_command(store, 'update-ref', 'refs/tags/obsolete', ctx.record.commit)
    destination = _host.verify_destination(ctx.paths, ctx.global_config, ctx.project)
    real_install = _repair._install_repair_refs
    expected = b''

    def _install(repo: Path, before: _host.RemoteRefs, fetched: _host.RemoteRefs) -> None:
        nonlocal expected
        if failure == 'locked-tag':
            (store / 'refs/tags/v2.0.0.lock').write_text('locked')
        else:
            git_command(store, 'update-ref', 'refs/heads/main', advanced)
        expected = git_command(store, 'for-each-ref', 'refs/heads/', 'refs/tags/')
        real_install(repo, before, fetched)

    monkeypatch.setattr(_repair, '_install_repair_refs', _install)
    with pytest.raises(PubanonError):
        _repair.rebuild_store(ctx.paths, (ctx.global_config, ctx.project), destination, yes=True)

    assert git_command(store, 'for-each-ref', 'refs/heads/', 'refs/tags/') == expected
    assert remote_ref(store, 'refs/tags/obsolete') == ctx.record.commit
    assert remote_ref(store, 'refs/tags/v2.0.0') is None
    assert git_command(store, 'for-each-ref', 'refs/pubanon/repair/') == b''


@pytest.mark.parametrize('state', [_candidate.STATE_RETAINED, _candidate.STATE_UNKNOWN_OUTCOME])
def test_rebuild_store_candidate_guard_precedes_missing_store_creation(
    state: str,
    tmp_path: Path,
) -> None:
    paths = make_paths(tmp_path)
    global_config, project = _publish_configs(tmp_path / 'source')
    record = _records.CandidateRecord(
        commit='a' * 40,
        tree='b' * 40,
        snapshot_digest='c' * 64,
        tag_intent=None,
        fingerprint=fingerprint(global_config, project),
        pinned=_source.PinnedSource('d' * 40, 'ref', 'refs/heads/main', 'd' * 40),
        destination=_records.RecordedDestination(
            project.host,
            project.owner,
            project.repo,
            project.visibility,
            global_config.accounts[project.host],
        ),
        prestate_main=None,
        prestate_tags={},
        state=state,
        message='Public snapshot',
    )
    _candidate.save_candidate(paths, project.name, record)
    store = _store.candidate_store_path(paths, project.name)
    destination = _host.Destination(
        project.host,
        project.owner,
        project.repo,
        'https://example.invalid/public-repo.git',
        global_config.accounts[project.host],
        project.visibility,
    )
    assert not store.exists()

    with pytest.raises(PubanonError, match='snapshot'):
        _repair.rebuild_store(paths, (global_config, project), destination, yes=True)

    assert not store.exists()
    assert _records.load_candidate(paths, project.name) == record


@pytest.mark.slow
@pytest.mark.parametrize(
    'boundary', ['pre-main', 'pre-branch', 'post-main', 'post-branch', 'post-read']
)
def test_rebuild_store_host_races_report_actual_local_state(
    boundary: str,
    tmp_path: Path,
    fake_gh: Path,
    make_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = make_repo(files={'README.md': 'public\n'})
    host = new_host(tmp_path)
    configure_host(host, fake_gh, monkeypatch)
    ctx = context(tmp_path, source, version='1.0.0')
    _publish.publish(ctx)
    store = _store.store_path(ctx.paths, ctx.project.name)
    before = git_command(store, 'for-each-ref', 'refs/heads/', 'refs/tags/')
    tree = git_command(host, 'rev-parse', 'main^{tree}').decode().strip()
    advanced = literal_history_commit(host, tree, message=b'advance\n', parent=ctx.record.commit)
    git_command(host, 'update-ref', 'refs/heads/main', advanced)
    git_command(host, 'update-ref', 'refs/tags/v2.0.0', advanced)
    destination = _host.verify_destination(ctx.paths, ctx.global_config, ctx.project)
    real_ls_remote = _host.ls_remote
    calls = 0

    def _observe(dest: _host.Destination, paths: Paths, project: str) -> _host.RemoteRefs:
        nonlocal calls
        calls += 1
        if calls == (1 if boundary.startswith('pre') else 3):
            if boundary == 'post-read':
                raise PubanonError('simulated read failure')
            ref = 'refs/heads/extra' if boundary.endswith('branch') else 'refs/heads/main'
            git_command(host, 'update-ref', ref, ctx.record.commit)
        return real_ls_remote(dest, paths, project)

    monkeypatch.setattr(_host, 'ls_remote', _observe)
    with pytest.raises(PubanonError) as error:
        _repair.rebuild_store(ctx.paths, (ctx.global_config, ctx.project), destination, yes=True)

    if boundary.startswith('pre'):
        assert 'managed refs were not replaced' in error.value.render()
        assert git_command(store, 'for-each-ref', 'refs/heads/', 'refs/tags/') == before
    else:
        assert 'local refs may have changed' in error.value.render()
        assert 'pubanon repo restore --to local' in error.value.render()
        assert remote_ref(store, 'refs/heads/main') == advanced
        assert remote_ref(store, 'refs/tags/v2.0.0') == advanced
    assert git_command(store, 'for-each-ref', 'refs/pubanon/repair/') == b''


@pytest.mark.parametrize(
    'case',
    [
        (
            _candidate.STATE_RETAINED,
            'pubanon discard, then pubanon repo restore --to local',
        ),
        (_candidate.STATE_UNKNOWN_OUTCOME, 'pubanon publish --resolve'),
    ],
)
def test_rebuild_store_refuses_retained_candidate_without_losing_objects(
    case: tuple[str, str],
    tmp_path: Path,
    fake_gh: Path,
    make_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state, recovery = case
    source = make_repo(files={'README.md': 'first\n'})
    host = new_host(tmp_path)
    configure_host(host, fake_gh, monkeypatch)
    ctx = context(tmp_path, source)
    record = replace(ctx.record, state=state)
    _candidate.save_candidate(ctx.paths, ctx.project.name, record)
    destination = _host.verify_destination(ctx.paths, ctx.global_config, ctx.project)
    store = _store.store_path(ctx.paths, ctx.project.name)
    inspection = _verification.materialize_inspect(
        ctx.paths,
        ctx.project.name,
        _verification.prove_objects(ctx.paths, ctx.project.name, record),
    )
    inspected = (inspection / 'README.md').read_bytes()

    with pytest.raises(PubanonError, match='snapshot') as error:
        _repair.rebuild_store(ctx.paths, (ctx.global_config, ctx.project), destination, yes=True)

    assert error.value.recovery == recovery
    if state == _candidate.STATE_RETAINED:
        rendered = error.value.render()
        for choice in ('source', 'version', 'message', 'rewrite'):
            assert choice in rendered
        assert rendered.index('source') < rendered.index('pubanon discard')
    assert _records.load_candidate(ctx.paths, ctx.project.name) == record
    assert remote_ref(store, _candidate.CANDIDATE_REF) == record.commit
    git_command(store, 'cat-file', '-e', f'{record.commit}^{{commit}}')
    assert (inspection / 'README.md').read_bytes() == inspected


@pytest.mark.slow
@pytest.mark.parametrize('invalid', ['identity', 'merge', 'outside-tag', 'signed'])
def test_rebuild_store_rejects_structural_import_preserving_managed_refs(
    invalid: str,
    tmp_path: Path,
    fake_gh: Path,
    make_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = make_repo(files={'README.md': 'public\n'})
    host = new_host(tmp_path)
    configure_host(host, fake_gh, monkeypatch)
    ctx = context(tmp_path, source, version='1.0.0')
    _publish.publish(ctx)
    store = _store.store_path(ctx.paths, ctx.project.name)
    before = git_command(store, 'for-each-ref', 'refs/heads/', 'refs/tags/')
    tree = git_command(host, 'rev-parse', 'main^{tree}').decode().strip()
    foreign = literal_history_commit(
        host,
        tree,
        author_name='Private Person' if invalid == 'identity' else 'Anonymous Publisher',
        message=b'public import\n',
    )
    if invalid in {'merge', 'signed'}:
        raw = git_command(host, 'cat-file', 'commit', foreign)
        extra = (
            f'parent {ctx.record.commit}\nparent {foreign}\n'.encode()
            if invalid == 'merge'
            else b'gpgsig signature\n'
        )
        header, rest = raw.split(b'\n', 1)
        foreign = (
            git_command(
                host,
                'hash-object',
                '-t',
                'commit',
                '-w',
                '--stdin',
                input_bytes=(
                    header + b'\n' + extra + rest
                    if invalid == 'merge'
                    else raw.replace(b'\n\n', b'\n' + extra + b'\n', 1)
                ),
            )
            .decode()
            .strip()
        )
    git_command(
        host,
        'update-ref',
        'refs/heads/main',
        ctx.record.commit if invalid == 'outside-tag' else foreign,
    )
    git_command(host, 'update-ref', 'refs/tags/new-tag', foreign)
    destination = _host.verify_destination(ctx.paths, ctx.global_config, ctx.project)

    with pytest.raises(PubanonError, match='structur'):
        _repair.rebuild_store(ctx.paths, (ctx.global_config, ctx.project), destination, yes=True)

    assert git_command(store, 'for-each-ref', 'refs/heads/', 'refs/tags/') == before
    assert git_command(store, 'for-each-ref', 'refs/pubanon/repair/') == b''


@pytest.mark.slow
@pytest.mark.parametrize('decision', ['host-moved', 'local-moved', 'cancel'])
def test_repair_consent_preserves_ref_leases_and_cancellation(
    fake_gh: Path, make_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch, decision: str
) -> None:
    ctx, destination, host = _published_repair_context(fake_gh, make_repo, monkeypatch)
    store = _store.store_path(ctx.paths, ctx.project.name)
    git_command(store, 'update-ref', 'refs/tags/local-only', ctx.record.commit)
    local_before, host_before = (
        git_command(store, 'for-each-ref'),
        git_command(host, 'for-each-ref'),
    )
    answers = ['y']
    changed_oid = ''

    def _answer(prompt: str) -> str:
        nonlocal changed_oid
        assert prompt == 'Replace local publication refs with verified GitHub refs? [y/n] '
        response = answers.pop(0)
        if decision == 'cancel':
            raise KeyboardInterrupt
        target = host if decision == 'host-moved' else store
        tree = git_command(target, 'rev-parse', 'main^{tree}').decode().strip()
        changed_oid = literal_history_commit(
            target, tree, message=b'moved\n', parent=ctx.record.commit
        )
        ref = 'refs/heads/main' if decision == 'host-moved' else 'refs/tags/local-only'
        git_command(target, 'update-ref', ref, changed_oid)
        return response

    monkeypatch.setattr('builtins.input', _answer)
    with pytest.raises(PubanonError) as error:
        _repair.rebuild_store(ctx.paths, (ctx.global_config, ctx.project), destination, yes=False)
    assert not answers
    if decision == 'host-moved':
        assert 'host refs changed during consent' in error.value.render()
    elif decision == 'cancel':
        assert isinstance(error.value, OperationCanceled)
    if decision != 'local-moved':
        assert git_command(store, 'for-each-ref') == local_before
    else:
        assert remote_ref(store, 'refs/tags/local-only') == changed_oid
        assert remote_ref(store, 'refs/heads/main') == ctx.record.commit
    if decision != 'host-moved':
        assert git_command(host, 'for-each-ref') == host_before
    assert git_command(store, 'for-each-ref', 'refs/pubanon/repair/') == b''


@pytest.mark.parametrize(
    'output',
    [
        b'',
        b'invalid refs/pubanon/repair/main\n',
        b'a' * 40 + b' refs/pubanon/repair/other\n',
        (b'a' * 40 + b' refs/pubanon/repair/main\n') * 2,
        b'a' * 40
        + b' refs/pubanon/repair/main\n'
        + (b'b' * 40 + b' refs/pubanon/repair/tags/v1\n') * 2,
        b'a' * 40
        + b' refs/pubanon/repair/main\n'
        + b'b' * 40
        + b' refs/pubanon/repair/tags/\xff\n',
    ],
)
def test_repair_refs_refuses_missing_or_malformed_result(
    output: bytes,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _read(_args: list[str], *, cwd: Path) -> GitResult:
        del cwd
        return GitResult(0, output, b'')

    monkeypatch.setattr(_repair, 'run_git', _read)
    with pytest.raises(PubanonError):
        _repair._repair_refs(tmp_path)
