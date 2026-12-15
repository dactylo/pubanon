import json
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import NotRequired, TypedDict, cast

import pytest

from pubanon import (
    _cli,
    _config,
)
from pubanon._errors import PubanonError
from pubanon._remote import _ci, _host, _stage
from pubanon._snapshots import (
    _candidate,
    _discard,
    _history,
    _records,
    _source,
    _store,
    _withdrawals,
)
from pubanon._snapshots._withdrawal import WithdrawnPublication
from tests._git import git_bytes, git_env
from tests._setup import configure


class FakeGhCall(TypedDict):
    args: list[str]
    stdin: str
    gh_host: NotRequired[str | None]
    gh_config_dir: NotRequired[str | None]


class FakeGhResponse(TypedDict):
    args: list[str]
    stdout: NotRequired[str]
    stderr: NotRequired[str]
    returncode: NotRequired[int]
    once: NotRequired[bool]


def capture_host_budgets(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    # Keep the fake CLI and local Git transport, but only simulated time spends the budget.
    budgets: list[object] = []
    run = cast('Callable[..., subprocess.CompletedProcess[bytes]]', subprocess.run)
    now = 0.0

    def _run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        if command[0] == 'gh' or (command[0] == 'git' and 'ls-remote' in command):
            budgets.append(kwargs.pop('timeout', None))
        return run(command, **kwargs)

    def _sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    monkeypatch.setattr(subprocess, 'run', _run)
    monkeypatch.setattr(_host, '_monotonic', lambda: now)
    monkeypatch.setattr(_stage, '_monotonic', lambda: now)
    monkeypatch.setattr(_ci, '_monotonic', lambda: now)
    monkeypatch.setattr(_ci, '_sleep', _sleep)
    return budgets


def prepare(
    tmp_path: Path,
    source: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    version: str | None = None,
) -> tuple[_config.Paths, _config.ProjectConfig, _candidate.CandidateRecord]:
    paths, _global_config, project_config = configure(tmp_path, monkeypatch, source)
    argv = ['prepare', '--project', 'demo', '--acknowledge-new-paths', '--yes']
    if version is not None:
        argv.extend(['--version', version])
    assert _cli.main(argv) == 0
    record = _records.load_candidate(paths, project_config.name)
    assert record is not None
    return paths, project_config, record


def published_package_reveal_context(
    tmp_path: Path,
    make_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    *,
    host_visibility: str,
    workflows: dict[str, tuple[str, ...]] | None = None,
) -> tuple[_config.Paths, _config.ProjectConfig]:
    source = make_repo(files={'README.md': 'public\n'})
    paths, project, record = prepare(tmp_path, source, monkeypatch, version='1.0.0')
    store = _store.store_path(paths, project.name)
    for ref in ('refs/heads/main', 'refs/tags/v1.0.0'):
        subprocess.run(
            ['git', '-C', store, 'update-ref', ref, record.commit],
            check=True,
            env=git_env(),
        )
    _discard.discard(paths, project.name, force=True)
    project = replace(
        project,
        package=_config.PackageObservation('pypi', 'demo', ('Release',)),
        workflows=workflows or {},
    )
    _config.save_project(paths, project)
    destination = _host.Destination(
        adapter=project.host,
        owner=project.owner,
        repo=project.repo,
        url='https://github.com/anonymous-account/public-repo.git',
        account='anonymous-account',
        visibility=host_visibility,
    )
    refs = _host.RemoteRefs(record.commit, {'v1.0.0': record.commit})

    def _verified_destination(
        _paths: _config.Paths,
        _global_config: _config.GlobalConfig,
        selected: _config.ProjectConfig,
    ) -> _host.Destination:
        if selected.visibility != host_visibility:
            raise PubanonError(
                'repository visibility does not match configuration',
                fact='repository visibility',
                expected=selected.visibility,
                actual=host_visibility,
            )
        return destination

    def _repository_facts(
        _owner: str,
        _repo: str,
    ) -> tuple[str, str, str]:
        return project.owner, project.repo, host_visibility

    def _remote_refs(*_args: object, **_kwargs: object) -> _host.RemoteRefs:
        return refs

    def _require_account(*_args: object, **_kwargs: object) -> str:
        return project.owner

    def _successful_checks(*_args: object, **_kwargs: object) -> list[_host.CheckVerdict]:
        return [_host.CheckVerdict('Release', 'success', 'success')]

    monkeypatch.setattr(_host, 'verify_destination', _verified_destination)
    monkeypatch.setattr(_host, 'ls_remote', _remote_refs)
    monkeypatch.setattr(_host, 'require_authenticated_account', _require_account)
    monkeypatch.setattr(_host, 'repository_facts', _repository_facts)
    monkeypatch.setattr(_ci, 'ci_verdicts', _successful_checks)
    return paths, project


@dataclass
class PublishedLine:
    paths: _config.Paths
    project: _config.ProjectConfig
    store: Path
    commits: list[str]

    def assert_nothing_retained(self) -> None:
        assert _records.load_candidate(self.paths, self.project.name) is None
        assert _candidate.read_ref(self.store, _candidate.CANDIDATE_REF) is None
        assert _records.load_rewrite(self.paths, self.project.name) is None

    def candidate(self) -> _records.CandidateRecord:
        record = _records.load_candidate(self.paths, self.project.name)
        assert record is not None
        return record

    def confirm(self, record: _records.CandidateRecord) -> None:
        record_publication(self.paths, self.project, record)
        git_bytes(self.store, 'update-ref', 'refs/heads/main', record.commit)
        if record.poststate_tags is None:
            if record.tag_intent:
                git_bytes(
                    self.store, 'update-ref', f'refs/tags/{record.tag_intent}', record.commit
                )
        else:
            for tag in record.prestate_tags.keys() - record.poststate_tags.keys():
                git_bytes(self.store, 'update-ref', '-d', f'refs/tags/{tag}')
            for tag, oid in record.poststate_tags.items():
                git_bytes(self.store, 'update-ref', f'refs/tags/{tag}', oid)
        git_bytes(self.store, 'update-ref', '-d', _candidate.CANDIDATE_REF, record.commit)
        _records.candidate_path(self.paths, self.project.name).unlink()

    def confirm_withdrawal(self, *withdrawn: str) -> _withdrawals.WithdrawalEntry:
        candidate = self.candidate()
        assert candidate.replaces is not None
        entry = _withdrawals.WithdrawalEntry(
            self.project.owner,
            self.project.repo,
            candidate.commit,
            candidate.replaces,
            tuple(
                WithdrawnPublication(
                    oid,
                    tuple(tag for tag, commit in candidate.prestate_tags.items() if oid == commit),
                )
                for oid in withdrawn
            ),
        )
        self.confirm(candidate)
        _withdrawals.record_withdrawal(self.paths, self.project.name, entry)
        return entry

    def prepare(self, *args: str) -> int:
        return _cli.main(
            ['prepare', '--project', self.project.name, '--yes', '--acknowledge-new-paths', *args]
        )


def read_gh_calls(path: Path) -> list[FakeGhCall]:
    if not path.exists():
        return []
    return [cast('FakeGhCall', json.loads(line)) for line in path.read_text().splitlines()]


def gh_calls(tmp_path: Path) -> list[list[str]]:
    return [call['args'] for call in read_gh_calls(tmp_path / 'fake-gh-calls.jsonl')]


def record_publication(
    paths: _config.Paths,
    project: _config.ProjectConfig,
    record: _candidate.CandidateRecord,
) -> _records.PublicationRecord:
    bookmark = record.source_bookmark or _source.describe_bookmark(
        project.source_path, project.name, record.commit
    )
    _source.ensure_bookmark(bookmark, record.pinned.commit)
    record = replace(record, source_bookmark=bookmark)
    _candidate.save_candidate(paths, project.name, record)
    return _history.record_publication(paths, project, record)


def record_published_main(
    paths: _config.Paths,
    project: _config.ProjectConfig,
    record: _candidate.CandidateRecord,
) -> None:
    subprocess.run(
        [
            'git',
            '-C',
            _store.store_path(paths, project.name),
            'update-ref',
            'refs/heads/main',
            record.commit,
        ],
        check=True,
        env=git_env(),
    )


def save_workflows(
    paths: _config.Paths,
    project: _config.ProjectConfig,
    **workflows: tuple[str, ...],
) -> _config.ProjectConfig:
    updated = replace(project, workflows=workflows)
    _config.save_project(paths, updated)
    return updated


def stub_remote(
    monkeypatch: pytest.MonkeyPatch,
    destination: _host.Destination,
    refs: _host.RemoteRefs,
) -> None:
    def _verified_destination(
        _paths: _config.Paths,
        _global: _config.GlobalConfig,
        _project: _config.ProjectConfig,
        *,
        timeout: float | None = None,
    ) -> _host.Destination:
        del timeout
        return destination

    def _remote_refs(
        _destination: _host.Destination,
        _paths: _config.Paths,
        _project: str,
        *,
        timeout: float | None = None,
    ) -> _host.RemoteRefs:
        del timeout
        return refs

    def _no_runs(_owner: str, _repo: str, *, command: str) -> tuple[_host.ActionsRun, ...]:
        del command
        return ()

    def _no_disclosure(_owner: str, _repo: str, **_options: object) -> _host.Disclosure:
        return _host.Disclosure((), ())

    def _no_caches(_owner: str, _repo: str) -> int:
        return 0

    monkeypatch.setattr(_host, 'verify_destination', _verified_destination)
    monkeypatch.setattr(_host, 'ls_remote', _remote_refs)
    monkeypatch.setattr(_host, 'actions_runs', _no_runs)
    monkeypatch.setattr(_host, 'disclosure', _no_disclosure)
    monkeypatch.setattr(_host, 'actions_cache_count', _no_caches)
