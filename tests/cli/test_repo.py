import subprocess
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Never, assert_type
from unittest.mock import Mock

import pytest

from pubanon import (
    _cli,
    _config,
)
from pubanon._errors import ObservationTimeoutError, PubanonError
from pubanon._gate import RuleClass
from pubanon._remote import _host, _lifecycle, _package, _publish, _repair
from pubanon._snapshots import _audit, _candidate, _discard, _store
from tests._cli import (
    prepare,
    published_package_reveal_context,
    record_published_main,
    stub_remote,
)
from tests._git import git_bytes, git_env
from tests._setup import configure
from tests.cli.test_prepare import replacement_context
from tests.remote.test_publish import new_host, remote_ref
from tests.snapshots.test_candidate import record_withdrawn_name


@pytest.mark.parametrize(
    'selection',
    ['private', 'public'],
)
def test_repo_create_uses_concrete_operation_and_holds_project_lock(
    tmp_path: Path,
    make_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    selection: str,
) -> None:
    source = make_repo(files={'README.md': 'public\n'})
    paths, global_config, project = configure(tmp_path, monkeypatch, source)
    project = replace(project, visibility=selection)
    _config.save_project(paths, project)
    received: list[tuple[object, ...]] = []

    def _repo_create(*args: object, **kwargs: object) -> None:
        actual_paths, actual_global, actual_project = args

        with (
            pytest.raises(PubanonError, match='another pubanon command is running'),
            _config.project_lock(paths, project.name),
        ):
            pytest.fail('repo create did not hold its project lock')
        received.append(
            (
                actual_paths,
                actual_global,
                actual_project,
                kwargs['yes'],
            )
        )

    monkeypatch.setattr(_lifecycle, 'repo_create', _repo_create)

    assert _cli.main(['repo', 'create', '--project', project.name, '--yes']) == 0
    assert received == [(paths, global_config, project, True)]


def test_repo_gates_current_coordinates_before_host_access(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    argv = ['repo', 'verify', '--project', 'demo']
    term = 'private-coordinate'
    source = tmp_path / 'source'
    source.mkdir()
    paths, _global_config, project = configure(tmp_path, monkeypatch, source)
    _store.store_path(paths, project.name)
    _config.save_project(
        paths,
        replace(project, repo=f'public-{term}', extra_terms=(term,)),
    )

    assert _cli.main(argv) == 1

    rendered = capsys.readouterr().err
    assert 'repository name did not pass content checks' in rendered
    assert term in rendered
    assert not (tmp_path / 'fake-gh-calls.jsonl').exists()


def test_repo_ref_diagnostics_preserve_effective_terms(
    tmp_path: Path,
    make_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    argv = ['repo', 'verify', '--project', 'demo']
    term = 'private-ref-name'
    remote_commit = '1' * 40
    source = make_repo(files={'README.md': 'public\n'})
    paths, global_config, project = configure(tmp_path, monkeypatch, source)
    project = replace(project, extra_terms=(term,))
    _config.save_project(paths, project)
    commit = (
        subprocess.run(
            ['git', '-C', source, 'rev-parse', 'HEAD'],
            check=True,
            capture_output=True,
            env=git_env(),
        )
        .stdout.decode()
        .strip()
    )
    store = _store.store_path(paths, project.name)
    subprocess.run(
        [
            'git',
            '-C',
            store,
            'fetch',
            '-q',
            str(source),
            f'{commit}:refs/tags/{term}-local',
        ],
        check=True,
        env=git_env(),
    )
    for tag in ('unchanged', f'{term}-changed'):
        subprocess.run(
            ['git', '-C', store, 'update-ref', f'refs/tags/{tag}', commit],
            check=True,
            env=git_env(),
        )
    destination = _host.Destination(
        adapter='github',
        owner=project.owner,
        repo=project.repo,
        url='https://github.com/anonymous-account/public-repo.git',
        account=global_config.accounts['github'],
        visibility=project.visibility,
    )

    def _verified_destination(
        _paths: _config.Paths,
        _global: _config.GlobalConfig,
        _project: _config.ProjectConfig,
    ) -> _host.Destination:
        return destination

    def _remote_refs(
        _destination: _host.Destination,
        _paths: _config.Paths,
        _project: str,
    ) -> _host.RemoteRefs:
        return _host.RemoteRefs(
            None,
            {'unchanged': commit, f'{term}-remote': commit, f'{term}-changed': remote_commit},
        )

    monkeypatch.setattr(_host, 'verify_destination', _verified_destination)
    monkeypatch.setattr(_host, 'ls_remote', _remote_refs)

    assert _cli.main(argv) == 1
    captured = capsys.readouterr()
    rendered = captured.out + captured.err
    expected = next(line for line in rendered.splitlines() if line.strip().startswith('Expected:'))
    found = next(line for line in rendered.splitlines() if line.strip().startswith('Found:'))
    assert f'{term}-local={commit}' in expected
    assert f'{term}-changed={commit}' in expected
    assert f'{term}-remote' not in expected
    assert f'{term}-remote={commit}' in found
    assert f'{term}-changed={remote_commit}' in found
    assert f'{term}-local' not in found


def test_repo_refuses_missing_store_without_creating_it(
    tmp_path: Path,
    make_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    argv = ['repo', 'verify', '--project', 'demo']
    source = make_repo(files={'README.md': 'public\n'})
    paths, global_config, project = configure(tmp_path, monkeypatch, source)
    remote = tmp_path / 'host.git'
    subprocess.run(['git', 'init', '--bare', '-q', remote], check=True, env=git_env())
    destination = _host.Destination(
        adapter='github',
        owner=project.owner,
        repo=project.repo,
        url=remote.as_uri(),
        account=global_config.accounts['github'],
        visibility=project.visibility,
    )

    def _verified_destination(
        _paths: _config.Paths,
        _global: _config.GlobalConfig,
        _project: _config.ProjectConfig,
    ) -> _host.Destination:
        return destination

    monkeypatch.setattr(_host, 'verify_destination', _verified_destination)
    store = _store.candidate_store_path(paths, project.name)
    assert not store.exists()

    assert _cli.main(argv) == 1

    error = capsys.readouterr().err
    assert 'no saved published history was found' in error
    assert 'never been published' in error
    assert 'pubanon prepare' in error
    assert 'pubanon repo restore --project=demo --to local' in error
    assert not store.exists()


def test_repo_restore_local_prioritizes_unknown_candidate_recovery(
    tmp_path: Path,
    make_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = make_repo(files={'README.md': 'public\n'})
    paths, project, record = prepare(tmp_path, source, monkeypatch)
    _candidate.save_candidate(
        paths,
        project.name,
        replace(record, state=_candidate.STATE_UNKNOWN_OUTCOME),
    )
    host_accesses: list[None] = []

    def _unexpected_host_access(*_args: object, **_kwargs: object) -> Never:
        host_accesses.append(None)
        pytest.fail('repair contacted the host before snapshot recovery')

    monkeypatch.setattr(_host, 'verify_destination', _unexpected_host_access)
    monkeypatch.setattr(_host, 'ls_remote', _unexpected_host_access)

    assert _cli.main(['repo', 'restore', '--to', 'local', '--project', project.name]) == 1
    error = capsys.readouterr().err
    assert 'pubanon publish --project=demo --resolve' in error
    assert 'restore the host main branch' not in error
    assert host_accesses == []


def test_repo_restore_local_refuses_absent_host_main_before_rebuild(
    tmp_path: Path,
    make_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = make_repo(files={'README.md': 'public\n'})
    _paths, _global_config, project = configure(tmp_path, monkeypatch, source)
    destination = _host.Destination(
        adapter='github',
        owner=project.owner,
        repo=project.repo,
        url='https://github.com/anonymous-account/public-repo.git',
        account='anonymous-account',
        visibility=project.visibility,
    )

    def _verified_destination(
        _paths: _config.Paths,
        _global: _config.GlobalConfig,
        _project: _config.ProjectConfig,
    ) -> _host.Destination:
        return destination

    def _absent_main(
        _destination: _host.Destination,
        _paths: _config.Paths,
        _project: str,
    ) -> _host.RemoteRefs:
        return _host.RemoteRefs(None, {})

    def _unexpected_rebuild(
        _paths: _config.Paths,
        _project: str,
        _destination: _host.Destination,
    ) -> None:
        pytest.fail('repair ran without host main')

    monkeypatch.setattr(_host, 'verify_destination', _verified_destination)
    monkeypatch.setattr(_host, 'ls_remote', _absent_main)
    monkeypatch.setattr(_repair, 'rebuild_store', _unexpected_rebuild)

    assert _cli.main(['repo', 'restore', '--to', 'local', '--project', project.name]) == 1
    error = capsys.readouterr().err
    assert 'host main is absent' in error
    assert 'saved published history was not changed' in error


@pytest.mark.parametrize('settings_result', ['match', 'mismatch', 'unreadable'])
def test_repo_restore_local_reports_findings_and_late_settings_failure(
    settings_result: str,
    tmp_path: Path,
    make_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = make_repo(files={'README.md': 'public\n'})
    paths, global_config, project = configure(tmp_path, monkeypatch, source)
    if settings_result != 'match':
        project = replace(
            project,
            settings=_config.Settings(
                'Public',
                'main',
                issues=True,
                wiki=False,
                projects=False,
                pull_requests=False,
                discussions=False,
            ),
        )
        _config.save_project(paths, project)
    destination = _host.Destination(
        adapter='github',
        owner=project.owner,
        repo=project.repo,
        url='https://github.com/anonymous-account/public-repo.git',
        account=global_config.accounts['github'],
        visibility=project.visibility,
    )
    stub_remote(monkeypatch, destination, _host.RemoteRefs('a' * 40, {}))
    findings = (
        _audit.AuditFinding('Private Alias/file', RuleClass.IDENTITY_CRITICAL, 'Private Alias'),
        _audit.AuditFinding('Internal Term/file', RuleClass.HYGIENE, 'Internal Term'),
    )
    evidence = tuple(
        _audit.HistoryEvidence(finding, 'c' * 40, 'filename bytes 0:13', 'filename', finding.unit)
        for finding in findings
    )

    def _rebuild(
        _paths: _config.Paths,
        _configs: tuple[_config.GlobalConfig, _config.ProjectConfig],
        _dest: _host.Destination,
        *,
        yes: bool,
    ) -> _repair.RepairResult:
        assert not yes
        return _repair.RepairResult(
            _host.RemoteRefs('c' * 40, {}), _audit.HistoryAudit(findings, (), evidence)
        )

    def _settings(_owner: str, _repo: str) -> _host.SettingsFacts:
        if settings_result == 'unreadable':
            raise PubanonError('simulated settings read failure')
        description = '' if settings_result == 'match' else 'Different'
        return _host.SettingsFacts(
            description,
            'main',
            issues=True,
            wiki=False,
            projects=False,
            pull_requests=False,
            discussions=False,
        )

    monkeypatch.setattr(_repair, 'rebuild_store', _rebuild)
    monkeypatch.setattr(_host, 'repository_settings', _settings)
    assert _cli.main(['repo', 'restore', '--to', 'local', '--project', project.name]) == (
        0 if settings_result == 'match' else 1
    )
    captured = capsys.readouterr()
    assert 'Rebuilt the saved published history' in captured.out
    assert 'historical exposure: Private Alias/file' in captured.out
    assert 'policy mismatch: Internal Term/file' in captured.out
    assert 'Repair did not acknowledge' in captured.out
    assert 'pubanon audit --project=demo --remote' in captured.out + captured.err
    assert 'no action is required' not in captured.out
    assert 'Private Alias' in captured.out + captured.err
    assert 'Internal Term' in captured.out + captured.err
    if settings_result != 'match':
        assert (
            'saved published history was rebuilt; host settings verification failed'
            in captured.err
        )
    assert _config.load_project(paths, project.name).acknowledged_exposure == ''


@pytest.mark.parametrize('noop', [False, True])
def test_repo_restore_local_reports_local_rebuild_without_claiming_host_change(
    tmp_path: Path,
    make_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    noop: bool,
) -> None:
    source = make_repo(files={'README.md': 'public\n'})
    _paths, global_config, project = configure(tmp_path, monkeypatch, source)
    destination = _host.Destination(
        adapter='github',
        owner=project.owner,
        repo=project.repo,
        url='https://github.com/anonymous-account/public-repo.git',
        account=global_config.accounts['github'],
        visibility=project.visibility,
    )
    remote = _host.RemoteRefs('a' * 40, {})
    stub_remote(monkeypatch, destination, remote)

    def _repository_settings(_owner: str, _repo: str) -> _host.SettingsFacts:
        return _host.SettingsFacts(
            '',
            'main',
            issues=True,
            wiki=False,
            projects=False,
            pull_requests=False,
            discussions=False,
        )

    monkeypatch.setattr(_host, 'repository_settings', _repository_settings)
    rebuilt: list[None] = []

    def _rebuild_store(
        _paths: _config.Paths,
        _configs: tuple[_config.GlobalConfig, _config.ProjectConfig],
        _destination: _host.Destination,
        *,
        yes: bool,
    ) -> _repair.RepairResult:
        assert yes
        rebuilt.append(None)
        return _repair.RepairResult(
            _host.RemoteRefs('c' * 40, {}), _audit.HistoryAudit((), (), ())
        )

    def _local_refs(_paths: _config.Paths, _project: str) -> tuple[str | None, dict[str, str]]:
        return ('c' * 40 if noop else None), {}

    monkeypatch.setattr(_candidate, 'published_refs', _local_refs)
    monkeypatch.setattr(_repair, 'rebuild_store', _rebuild_store)

    assert _cli.main(['repo', 'restore', '--to', 'local', '--project', project.name, '--yes']) == 0

    assert rebuilt == [None]
    output = capsys.readouterr().out
    assert (
        'Local publication refs already match verified host refs'
        if noop
        else 'Rebuilt the saved published history'
    ) in output
    assert 'The host repository and source repository were not changed.\n' in output
    assert 'Next: no action is required.\n' not in output
    assert 'Expected refs:' not in output
    assert 'Host refs:' not in output
    assert 'Repository settings match' in output
    assert 'a' * 40 not in output


def test_repo_restore_remote_skips_candidate_requirement_and_builds_sync_context(
    tmp_path: Path,
    make_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = make_repo(files={'README.md': 'public\n'})
    paths, global_config, project = configure(tmp_path, monkeypatch, source)
    monkeypatch.chdir(source)
    received: list[_publish.SyncContext] = []

    def _sync(ctx: _publish.SyncContext) -> None:
        with (
            pytest.raises(
                PubanonError, match='another pubanon command is running for this project'
            ),
            _config.project_lock(paths, project.name),
        ):
            pytest.fail('repo restore did not hold its project lock')
        received.append(ctx)

    monkeypatch.setattr(_publish, 'sync', _sync)

    assert _cli.main(['repo', 'restore', '--to', 'remote', '--yes']) == 0
    assert len(received) == 1
    sync_context = received[0]
    assert_type(sync_context, _publish.SyncContext)
    assert sync_context.paths == paths
    assert sync_context.global_config == global_config
    assert sync_context.project == project
    assert sync_context.yes is True


def test_repo_reveal_renders_package_timeout(
    tmp_path: Path,
    make_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    paths, project = published_package_reveal_context(
        tmp_path,
        make_repo,
        monkeypatch,
        host_visibility='private',
    )
    private = 'private package timeout detail'

    def _timeout(*_args: object, **_options: object) -> _package.PackageRelease | None:
        raise ObservationTimeoutError from TimeoutError(private)

    def _unexpected_mutation(*_args: object) -> None:
        pytest.fail('package timeout reached the visibility mutation')

    monkeypatch.setattr(_package, 'release_state', _timeout)
    monkeypatch.setattr(_host, 'set_visibility', _unexpected_mutation)
    capsys.readouterr()

    assert _cli.main(['repo', 'reveal', '--project', project.name]) == 1

    result = capsys.readouterr()
    rendered = result.out + result.err
    assert 'error: package release observation timed out' in result.err
    assert 'Next: rerun pubanon repo reveal --project=demo' in result.err
    assert 'Traceback' not in rendered
    assert private not in rendered
    assert f'Made {project.owner}/{project.repo} public.' not in result.out
    assert _config.load_project(paths, project.name).visibility == 'private'


def test_repo_reveal_uses_concrete_operation_and_holds_project_lock(
    tmp_path: Path,
    make_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = make_repo(files={'README.md': 'public\n'})
    paths, global_config, project = configure(tmp_path, monkeypatch, source)
    received: list[tuple[object, ...]] = []

    def _reveal(*args: object) -> None:
        actual_paths, actual_global, actual_project = args

        with (
            pytest.raises(PubanonError, match='another pubanon command is running'),
            _config.project_lock(paths, project.name),
        ):
            pytest.fail('repo reveal did not hold its project lock')
        received.append(
            (
                actual_paths,
                actual_global,
                actual_project,
            )
        )

    monkeypatch.setattr(_lifecycle, 'reveal', _reveal)

    assert _cli.main(['repo', 'reveal', '--project', project.name]) == 0
    assert received == [(paths, global_config, project)]


@pytest.mark.parametrize('correction', [False, pytest.param(True, marks=pytest.mark.slow)])
def test_repo_verify_empty_destination_routes_to_restore(
    tmp_path: Path,
    make_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    correction: bool,
) -> None:
    source = make_repo(files={'README.md': 'public\n'})
    if correction:
        paths, project, _original = replacement_context(tmp_path, source, monkeypatch)
        assert _cli.main(['prepare', '--project', project.name, '--replace', '--yes']) == 0
    else:
        paths, project, record = prepare(tmp_path, source, monkeypatch)
        record_published_main(paths, project, record)
    destination = _host.Destination(
        adapter='github',
        owner=project.owner,
        repo=project.repo,
        url=f'https://github.com/{project.owner}/{project.repo}.git',
        account='anonymous-account',
        visibility=project.visibility,
    )
    stub_remote(monkeypatch, destination, _host.RemoteRefs(None, {}))
    capsys.readouterr()

    assert _cli.main(['repo', 'verify', '--project', project.name]) == 1

    error = capsys.readouterr().err
    assert 'final repository is empty' in error
    assert 'pubanon repo restore --project=demo --to remote' in error
    assert '--to local' not in error
    assert ('Recreating the final repository' in error) is correction


def test_repo_verify_mismatch_offers_both_recovery_directions(
    tmp_path: Path,
    make_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = make_repo(files={'README.md': 'public\n'})
    paths, global_config, project = configure(tmp_path, monkeypatch, source)
    _store.store_path(paths, project.name)
    destination = _host.Destination(
        adapter='github',
        owner=project.owner,
        repo=project.repo,
        url=f'https://github.com/{project.owner}/{project.repo}.git',
        account=global_config.accounts['github'],
        visibility=project.visibility,
    )
    stub_remote(monkeypatch, destination, _host.RemoteRefs('a' * 40, {}))

    def _published_refs(_paths: _config.Paths, _project: str) -> tuple[str, dict[str, str]]:
        return 'b' * 40, {'v2.0.0': 'b' * 40}

    monkeypatch.setattr(_candidate, 'published_refs', _published_refs)
    assert _cli.main(['repo', 'verify', '--project', project.name]) == 1
    error = capsys.readouterr().err
    assert 'history differs from GitHub' in error
    assert 'pubanon repo restore --project=demo --to remote' in error
    assert 'pubanon repo restore --project=demo --to local' in error
    assert '"Accepting an outside fix" in the operator guide' in error
    assert not paths.global_config.with_suffix('.tmp').exists()


def test_repo_verify_refuses_only_drifted_declared_setting(
    tmp_path: Path,
    make_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = make_repo(files={'README.md': 'public\n'})
    paths, global_config, project = configure(tmp_path, monkeypatch, source)
    settings = _config.Settings(
        description='Public repository',
        default_branch='main',
        issues=True,
        wiki=False,
        projects=True,
        pull_requests=False,
        discussions=False,
    )
    project = replace(project, settings=settings)
    _config.save_project(paths, project)
    _store.store_path(paths, project.name)
    destination = _host.Destination(
        adapter='github',
        owner=project.owner,
        repo=project.repo,
        url='https://github.com/anonymous-account/public-repo.git',
        account=global_config.accounts['github'],
        visibility=project.visibility,
    )
    stub_remote(monkeypatch, destination, _host.RemoteRefs(None, {}))

    def _repository_settings(_owner: str, _repo: str) -> _host.SettingsFacts:
        return _host.SettingsFacts(
            'Private Person details',
            settings.default_branch,
            settings.issues,
            settings.wiki,
            settings.projects,
            settings.pull_requests,
            settings.discussions,
        )

    monkeypatch.setattr(_host, 'repository_settings', _repository_settings)

    assert _cli.main(['repo', 'verify', '--project', project.name]) == 1
    error = capsys.readouterr().err
    assert 'error: host settings do not match the declared settings' in error
    assert '  description: expected Public repository; actual Private Person details' in error
    assert 'default_branch:' not in error
    assert 'issues:' not in error
    assert 'wiki:' not in error
    assert 'projects:' not in error
    assert 'Private Person' in error


def test_repo_verify_refuses_unexpected_destination_branch(
    tmp_path: Path,
    make_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = make_repo(files={'README.md': 'public\n'})
    paths, global_config, project = configure(tmp_path, monkeypatch, source)
    _store.store_path(paths, project.name)
    commit = (
        subprocess.run(
            ['git', '-C', source, 'rev-parse', 'HEAD'],
            check=True,
            capture_output=True,
            env=git_env(),
        )
        .stdout.decode()
        .strip()
    )
    remote = tmp_path / 'host.git'
    subprocess.run(['git', 'init', '--bare', '-q', remote], check=True, env=git_env())
    subprocess.run(
        [
            'git',
            '-C',
            remote,
            'fetch',
            '-q',
            str(source),
            f'{commit}:refs/heads/main',
            f'{commit}:refs/heads/private-backup',
        ],
        check=True,
        env=git_env(),
    )
    destination = _host.Destination(
        adapter='github',
        owner=project.owner,
        repo=project.repo,
        url=remote.as_uri(),
        account=global_config.accounts['github'],
        visibility=project.visibility,
    )

    def _verified_destination(
        _paths: _config.Paths,
        _global: _config.GlobalConfig,
        _project: _config.ProjectConfig,
    ) -> _host.Destination:
        return destination

    monkeypatch.setattr(_host, 'verify_destination', _verified_destination)

    assert _cli.main(['repo', 'verify', '--project', project.name]) == 1
    assert 'unexpected branch' in capsys.readouterr().err


def test_repo_verify_reports_matching_declared_settings(
    tmp_path: Path,
    make_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = make_repo(files={'README.md': 'public\n'})
    paths, global_config, project = configure(tmp_path, monkeypatch, source)
    settings = _config.Settings(
        description='Public repository',
        default_branch='main',
        issues=True,
        wiki=False,
        projects=True,
        pull_requests=False,
        discussions=False,
    )
    project = replace(project, settings=settings)
    _config.save_project(paths, project)
    _store.store_path(paths, project.name)
    destination = _host.Destination(
        adapter='github',
        owner=project.owner,
        repo=project.repo,
        url='https://github.com/anonymous-account/public-repo.git',
        account=global_config.accounts['github'],
        visibility=project.visibility,
    )
    stub_remote(monkeypatch, destination, _host.RemoteRefs(None, {}))

    def _repository_settings(_owner: str, _repo: str) -> _host.SettingsFacts:
        return _host.SettingsFacts(
            settings.description,
            settings.default_branch,
            settings.issues,
            settings.wiki,
            settings.projects,
            settings.pull_requests,
            settings.discussions,
        )

    monkeypatch.setattr(_host, 'repository_settings', _repository_settings)

    assert _cli.main(['repo', 'verify', '--project', project.name]) == 0
    output = capsys.readouterr().out
    assert 'Final repository' in output
    assert 'Repository settings match' in output
    assert 'Expected refs:' not in output
    assert _cli.main(['repo', 'verify', '--project', project.name, '--verbose']) == 0
    assert 'Expected refs:' in capsys.readouterr().out


def test_withdrawn_tag_reappearing_through_restore(
    tmp_path: Path,
    make_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = make_repo(files={'README.md': 'public\n'})
    paths, project, record = prepare(tmp_path, source, monkeypatch, version='3.5.0')
    record_published_main(paths, project, record)
    _discard.discard(paths, project.name, force=False)
    record_withdrawn_name(paths, project, 'v3.4.0')
    tag_ref = 'refs/tags/v3.4.0'
    store = _store.candidate_store_path(paths, project.name)
    host = new_host(tmp_path)
    git_bytes(store, 'push', str(host), 'refs/heads/main')
    git_bytes(host, 'update-ref', tag_ref, record.commit)
    destination = _host.Destination(
        'github', project.owner, project.repo, str(host), 'anonymous-account', project.visibility
    )
    settings = _host.SettingsFacts(
        '', 'main', issues=True, wiki=False, projects=False, pull_requests=False, discussions=False
    )
    monkeypatch.setattr(_host, 'verify_destination', Mock(return_value=destination))
    monkeypatch.setattr(_host, 'repository_settings', Mock(return_value=settings))
    project_args = ['--project', project.name]
    capsys.readouterr()

    assert _cli.main(['repo', 'verify', *project_args]) == 1
    drift = capsys.readouterr().err
    assert 'Saved snapshot history differs from GitHub.' in drift
    assert 'v3.4.0' in drift
    assert _cli.main(['repo', 'restore', '--to', 'local', *project_args, '--yes']) == 0
    assert remote_ref(store, tag_ref) == record.commit
    capsys.readouterr()
    assert _cli.main(['repo', 'verify', *project_args]) == 0
    assert 'matches saved published history' in capsys.readouterr().out

    page_lookup = Mock(return_value=None)
    monkeypatch.setattr(_host, 'read_release', page_lookup)
    monkeypatch.setattr(_host, 'all_releases', Mock(return_value=()))
    host_write = Mock(side_effect=PubanonError('unexpected host write'))
    monkeypatch.setattr(_host, 'create_release', host_write)
    monkeypatch.setattr(_host, 'edit_release', host_write)
    monkeypatch.setattr(_host, 'push', host_write)
    release_args = ['v3.4.0', '--title', 'New title', *project_args, '--yes']
    create_status = _cli.main(['release', 'create', *release_args])
    create_error = capsys.readouterr().err
    page_lookup.return_value = _host.GitHubRelease(
        'v3.4.0', 'Old title', '', 'https://example.invalid/page', draft=False, prerelease=False
    )
    edit_status = _cli.main(['release', 'edit', *release_args])
    edit_error = capsys.readouterr().err

    git_bytes(host, 'update-ref', '-d', tag_ref)
    confirm = Mock(return_value=True)
    monkeypatch.setattr(_publish, 'confirm', confirm)
    restore_status = _cli.main(['repo', 'restore', '--to', 'remote', *project_args])
    restore_error = capsys.readouterr().err

    refusal = (
        f'error: v3.4.0 was withdrawn from {project.owner}/{project.repo}; '
        'a withdrawn version cannot be published again'
    )
    assert (create_status, edit_status, restore_status) == (1, 1, 1)
    assert [error.splitlines()[0] for error in (create_error, edit_error, restore_error)] == [
        refusal,
        refusal,
        refusal,
    ]
    host_write.assert_not_called()
    confirm.assert_not_called()
    assert remote_ref(host, tag_ref) is None
