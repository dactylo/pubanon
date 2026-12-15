"""Push retained candidates to a persistent private staging repository."""

import os
import re
import tempfile
import time
import tomllib
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from pubanon import _filesystem
from pubanon._config import (
    GlobalConfig,
    Paths,
    ProjectConfig,
    create_data_dirs,
    current_rules,
    gate_host_coordinates,
    require_project_name,
    stage_repository,
    validate_host_segment,
)
from pubanon._errors import ObservationTimeoutError, OperationCanceled, PubanonError
from pubanon._gate import gate_unit
from pubanon._remote import _host
from pubanon._remote._ci import (
    RUN_ON_PUSH_VARIABLE,
    StageCiPlan,
    ci_acceptance,
    ensure_run_on_push_variable,
    evidence_facts,
    evidence_recovery,
    plan_stage_ci,
    require_ci_contract,
    start_stage_ci,
)
from pubanon._remote._host import (
    CheckVerdict,
    Destination,
    RemoteRefs,
    SettingsFacts,
)
from pubanon._remote._workflow_checks import detect, discover_workflow, only_requestable_checks
from pubanon._run import OID_HEX
from pubanon._snapshots._candidate import publication_archive
from pubanon._snapshots._records import (
    CandidateRecord,
    candidate_tip,
    load_candidate,
    load_publication,
    rewrite_incomplete,
)
from pubanon._snapshots._reports import inspect_next_action, snapshot_tags
from pubanon._snapshots._source import Snapshot
from pubanon._snapshots._store import candidate_store_path, store_path
from pubanon._snapshots._verification import verify_retained_candidate
from pubanon._terminal import (
    confirm,
    detail,
    detail_fields,
    display_check_result,
    escape,
    field,
    fields,
    heading,
    next_step,
    output,
)
from pubanon._toml import toml_string

_OID_PATTERN = re.compile(OID_HEX)
_RUN_ON_PUSH_TIMEOUT = 30.0
_STAGE_RECORD_KEYS = frozenset({'commit', 'owner', 'repo'})
_STAGE_REF = 'refs/heads/main'
_monotonic = time.monotonic


@dataclass(frozen=True)
class StageCiOptions:
    """Select the workflow inputs for a staging CI request.

    Attributes:
        full_tests: Request all local tests; defaults to the quick selection.
        hosted: Request GitHub-hosted runners; defaults to local runners.
            Both inputs may be true; the workflow interprets their combination.
    """

    full_tests: bool = False
    hosted: bool = False


@dataclass(frozen=True)
class _StageRecord:
    """Retain the exact coordinates and commit used for staging."""

    commit: str
    owner: str
    repo: str


@dataclass(frozen=True)
class _StageObservation:
    """Keep refs and default branch from one private destination observation."""

    refs: RemoteRefs
    default: str


class _InvalidStageRecordError(PubanonError):
    """Identify malformed persisted staging state for cleanup routing."""

    def __init__(self) -> None:
        """Report malformed staging state with its cleanup commands."""
        super().__init__(
            'invalid stage record', recovery='pubanon stage repair or pubanon stage forget'
        )


def _backup_stage(path: Path, content: bytes) -> None:
    """Keep exact malformed bytes in a unique private sibling before replacement."""
    descriptor = None
    backup = None
    complete = False
    try:
        descriptor, name = tempfile.mkstemp(prefix=f'{path.name}.backup-', dir=path.parent)
        backup = Path(name)
        _filesystem.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, 'wb') as handle:
            descriptor = None
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        _filesystem.sync_directory(path.parent)
        complete = True
    except OSError as exc:
        raise PubanonError('cannot back up malformed stage record') from exc
    finally:
        if descriptor is not None:
            with suppress(OSError):
                os.close(descriptor)
        if backup is not None and not complete:
            with suppress(OSError):
                backup.unlink(missing_ok=True)


def _create_staging_repository(
    paths: Paths, g: GlobalConfig, p: ProjectConfig, dest: Destination, tip: str
) -> None:
    """Confirm first use and create the private staging repository."""
    rows = [
        ('Staging repository', f'{escape(dest.owner)}/{escape(dest.repo)} (private)'),
        ('Prepared snapshot', tip[:12]),
    ]
    if (settings := p.settings) is not None:
        rules = current_rules(paths, g, p)
        for name, value in (
            ('description', settings.description),
            ('default branch', settings.default_branch),
        ):
            unit = f'repository {name}'
            if gate_unit(unit, value.encode(), rules):
                raise PubanonError(
                    f'{unit} did not pass content checks',
                    fact=f'{name}: {escape(value)}',
                    recovery=(
                        'edit the description with pubanon init --edit, then retry'
                        if name == 'description'
                        else 'review the rules matching main, then rerun pubanon stage push'
                    ),
                )
            rows.append((name.capitalize(), escape(value or '(empty)')))
        for label, enabled in (
            ('Issues', settings.issues),
            ('Pull requests', settings.pull_requests),
            ('Discussions', settings.discussions),
            ('Projects', settings.projects),
            ('Wiki', settings.wiki),
        ):
            rows.append((label, 'on' if enabled else 'off'))
    heading('Staging repository creation')
    fields(rows)
    if not confirm(
        f'Create the private staging repository {escape(dest.owner)}/{escape(dest.repo)}?'
    ):
        raise OperationCanceled('Canceled. Nothing was created.')
    _host.create_repository(
        dest,
        p.settings,
        settings_recovery=(
            "check the settings in the repository's GitHub settings, then run pubanon stage push"
        ),
    )


def _preview_stage_ci(plan: StageCiPlan) -> None:
    """Show requested inputs and escaped advisory effects on existing runs."""
    fields(
        [
            ('CI workflow', escape(plan.workflow)),
            (
                'CI inputs',
                f'hosted={str(plan.hosted).lower()}, full_tests={str(plan.full_tests).lower()}',
            ),
        ],
        indent=2,
    )
    if plan.create_variable:
        output('  ' + field('Creates variable', 'CI_RUN_ON_PUSH=false'))
    for run in plan.cancels:
        output('  ' + field('Cancels', f'#{run.number} {escape(run.title)}'))
    if (run := plan.replaces) is not None:
        output('  ' + field('Replaces evidence', f'#{run.number} {escape(run.title)} (passed)'))


def _preview_stage_push(
    dest: Destination,
    record: CandidateRecord,
    stage: _StageRecord | None,
    refs: RemoteRefs,
    settings: SettingsFacts,
) -> None:
    """Show the exact configured replacement and prior advisory tracking."""
    tip = candidate_tip(record)
    expected_old = refs.main
    fields(
        [
            ('Staging repository', f'{escape(dest.owner)}/{escape(dest.repo)} (private)'),
            ('Branch', 'main'),
            ('Current snapshot', expected_old[:12] if expected_old else 'none'),
            (
                'Prepared snapshot',
                f'{snapshot_tags(record, final=True) or "untagged"} ({tip[:12]})',
            ),
        ],
        indent=2,
    )
    detail_fields(
        [
            ('Recorded destination', escape(f'{stage.owner}/{stage.repo}' if stage else 'none')),
            ('Recorded staged commit', escape(stage.commit if stage else 'none')),
            ('Observed remote commit', escape(expected_old or 'absent')),
            ('Candidate tip', escape(tip)),
        ],
        indent=2,
    )
    if expected_old is None and settings.default_branch != 'main':
        output(
            '  '
            + field(
                'Default branch change', f'{escape(settings.default_branch)} -> main after push'
            )
        )
    detail('  Git details:')
    detail(f'  {escape(tip)}:{_STAGE_REF}')
    detail(f'  force-with-lease {_STAGE_REF}:{escape(expected_old or "absent")}')


def _preview_stage_repair(
    dest: Destination,
    stage: _StageRecord | None,
    observed: _StageObservation,
    record: _StageRecord,
) -> None:
    """Preview every intended default-branch and local-record change."""
    heading('Staging repair preview')
    output(field('Repository', escape(f'{dest.owner}/{dest.repo}')))
    output(field('Repository URL', escape(dest.url)))
    output(field('Visibility', 'private'))
    output(
        field('Recorded destination', escape(f'{stage.owner}/{stage.repo}' if stage else 'none'))
    )
    output(field('Recorded staged commit', escape(stage.commit if stage else 'none')))
    output(field('Observed remote commit', escape(record.commit)))
    if observed.default != 'main':
        output(field('Default branch change', f'{escape(observed.default)} -> main'))
    if record != stage:
        output('Save local tracking for this recognized snapshot.')
    else:
        output('Local tracking is current and will remain unchanged.')
    if stage is not None and (stage.owner, stage.repo) != (dest.owner, dest.repo):
        output('The previously recorded repository will remain unchanged.')


def _push_stage_main(dest: Destination, store: Path, tip: str, observed_tip: str | None) -> None:
    """Push only main with a lease against the freshly observed tip."""
    try:
        _host.push(
            dest,
            store,
            [
                '--atomic',
                f'--force-with-lease={_STAGE_REF}:{observed_tip or ""}',
                '--no-follow-tags',
                f'{tip}:{_STAGE_REF}',
            ],
        )
    except OperationCanceled:
        raise
    except PubanonError as exc:
        raise PubanonError(
            'staging push failed; remote outcome must be inspected before retrying',
            fact=exc.render(),
            recovery=(
                'inspect the staging repository; run pubanon stage repair '
                'or retry pubanon stage push'
            ),
        ) from exc


def _record_string(data: dict[str, object], key: str) -> str:
    """Return one required stage-record string."""
    value = data.get(key)
    if not isinstance(value, str):
        raise _InvalidStageRecordError
    return value


def _refuse_unrequested_checks(dest: Destination, p: ProjectConfig, snapshot: Snapshot) -> None:
    """Refuse a push that cannot start any required check in existing staging."""
    if p.ci_workflow is not None or not only_requestable_checks(snapshot, p.required_checks):
        return
    try:
        value = _host.repository_variable(
            (dest.owner, dest.repo), RUN_ON_PUSH_VARIABLE, timeout=_RUN_ON_PUSH_TIMEOUT
        )
    except OperationCanceled:
        raise
    except (ObservationTimeoutError, PubanonError):
        output(
            'Could not check CI_RUN_ON_PUSH in the staging repository; '
            'if it is false, this push cannot start the required checks.',
            kind='warning',
        )
        return
    if value is None or value.casefold() != 'false':
        return
    connectable = detect(snapshot).connectable
    recovery = (
        f'connect {escape(connectable[0])} with pubanon init --edit, then run '
        'pubanon discard and pubanon prepare'
        if len(connectable) == 1
        else 'connect a workflow that declares the hosted and full_tests inputs and runs on '
        'every branch push, or delete CI_RUN_ON_PUSH from the staging repository on GitHub'
    )
    raise PubanonError(
        'push CI is off in the staging repository, and no CI workflow is connected',
        fact='CI_RUN_ON_PUSH is false, so this push cannot start the required checks',
        recovery=recovery,
    )


def _report_stage_default_change(refs: RemoteRefs, settings: SettingsFacts, *, yes: bool) -> None:
    """Show the default-branch change when a push skips its confirmation preview."""
    if refs.main is None and settings.default_branch != 'main' and yes:
        output(
            field('Default branch change', f'{escape(settings.default_branch)} -> main after push')
        )


def _require_repair_tip(expected: str, actual: str | None) -> None:
    """Refuse a concurrent branch change before recording repair success."""
    if actual != expected:
        raise PubanonError(
            'staging tip changed during repair', expected=expected, actual=actual or 'absent'
        )


def _require_stage_facts(
    dest: Destination, actual: tuple[str, str, str], *, recovery: str
) -> None:
    """Require one observed repository to match private staging coordinates."""
    expected = (dest.owner, dest.repo, 'private')
    if actual != expected:
        raise PubanonError(
            'staging repository facts do not match expected private coordinates',
            expected=(
                f'owner={escape(expected[0])}; '
                f'repo={escape(expected[1])}; '
                f'visibility={escape(expected[2])}'
            ),
            actual=(
                f'owner={escape(actual[0])}; '
                f'repo={escape(actual[1])}; '
                f'visibility={escape(actual[2])}'
            ),
            recovery=recovery,
        )


def _require_workflow_jobs(p: ProjectConfig, snapshot: Snapshot) -> None:
    """Refuse required checks that name no job in the connected workflow."""
    if p.ci_workflow is None or not p.required_checks:
        return
    path = f'.github/workflows/{p.ci_workflow}'
    discovered = discover_workflow(snapshot, p.ci_workflow)
    if discovered.notes:
        output(
            f'pubanon could not list every job in {escape(path)}; '
            'required check names were not verified.',
            kind='note',
        )
        return
    unknown = [name for name in p.required_checks if name not in discovered.names]
    if unknown:
        raise PubanonError(
            f'required checks are not jobs in {escape(path)}',
            fact=', '.join(escape(name) for name in unknown),
            recovery=(
                'correct the required checks with pubanon init --edit, then run '
                'pubanon discard and pubanon prepare'
            ),
        )


def _stage_destination(
    paths: Paths,
    g: GlobalConfig,
    p: ProjectConfig,
) -> Destination:
    """Build one locally validated private staging destination."""
    name = stage_repository(p)
    gate_host_coordinates(paths, g, p, coordinates=(p.owner, name))
    if name.casefold() == p.repo.casefold():
        raise PubanonError('staging repository must differ from the publication repository')
    return Destination(
        adapter=p.host,
        owner=p.owner,
        repo=name,
        url=_host.repository_url(p.owner, name),
        account=g.accounts[p.host],
        visibility='private',
    )


def _stage_path(paths: Paths, project: str) -> Path:
    """Return one validated project's stage-record path."""
    require_project_name(project)
    return paths.project_data(project) / 'stage.toml'


def _clear_stage(paths: Paths, project: str) -> None:
    """Remove one advisory stage record if present."""
    try:
        _stage_path(paths, project).unlink(missing_ok=True)
    except OSError as exc:
        raise PubanonError('cannot clear stage record') from exc


def _status_checks(dest: Destination, stage: _StageRecord, p: ProjectConfig) -> None:
    """Report ordered CI verdicts for one identified exact staging commit."""
    ci = ci_acceptance(
        (dest.owner, dest.repo),
        stage.commit,
        workflow=p.ci_workflow,
        required=p.required_checks,
        event='workflow_dispatch',
    )
    if (evidence := ci.evidence) is not None:
        if evidence.run is None:
            output(field('CI run', 'No requested CI run for the staged snapshot'))
        else:
            run = evidence.run
            output(field('CI run', f'#{run.number} {escape(run.title)}'))
            output(field('Run URL', escape(run.url)))
        output(
            field(
                'CI verdict',
                display_check_result(CheckVerdict('CI run', evidence.state, evidence.detail)),
            )
        )
        checks = evidence.checks or tuple(
            CheckVerdict(name, evidence.state, evidence.detail) for name in p.required_checks
        )
        for check in checks:
            output(field(escape(check.name), display_check_result(check)))
        if not ci.accepted:
            raise PubanonError(
                'the latest CI run is not acceptable for the staged commit',
                fact=evidence_facts(evidence),
                recovery=evidence_recovery(
                    evidence, staged=True, retry='rerun `pubanon stage status`'
                ),
            )
        return
    if not p.required_checks:
        output('No required checks are configured for the staged snapshot.', kind='warning')
        return

    if ci.accepted:
        output(
            field(
                'Checks',
                ', '.join(
                    f'{escape(verdict.name)} {display_check_result(verdict)}'
                    for verdict in ci.checks
                ),
            )
        )
        return
    for verdict in ci.checks:
        output(
            '  '
            + field(
                escape(verdict.name),
                display_check_result(verdict),
                kind='warning',
            )
        )
    raise PubanonError(
        'required checks are not acceptable for the staged commit',
        recovery=_host.check_recovery(ci.checks, retry='rerun `pubanon stage status`'),
    )


def _status_commit(commit: str | None, label: str, shown_commits: dict[str, str]) -> str:
    """Render a full commit once and name an earlier field on repetition."""
    if commit is None:
        return 'absent'
    previous = shown_commits.get(commit)
    if previous is not None:
        return f'matches {previous}'
    shown_commits[commit] = label
    return escape(commit)


def _status_candidate(
    paths: Paths, p: ProjectConfig, commit: str | None, shown_commits: dict[str, str]
) -> CandidateRecord | None:
    """Report how the prepared candidate relates to this exact staged snapshot."""
    candidate = load_candidate(paths, p.name)
    if candidate is None:
        output(field('Prepared', 'none'))
        return None
    tip = candidate_tip(candidate)
    if rewrite_incomplete(paths, p.name, candidate):
        output('Replacement verification pending.', kind='warning')
        return candidate
    rendered = (
        'matches staged commit'
        if commit is not None and tip == commit
        else _status_commit(tip, 'prepared candidate', shown_commits)
    )
    detail(field('Prepared candidate', rendered))
    if commit is None:
        detail('Staged commit unknown; cannot compare it with the prepared candidate.')
        return candidate
    matches = tip == commit
    if not matches:
        output(field('Prepared', escape(tip[:12])))
        output('Staged check results do not cover the prepared candidate.', kind='warning')
        output('Run pubanon stage push to check the prepared candidate in staging.')
    return candidate


def _unrecognized_stage_tip(dest: Destination, tip: str | None) -> PubanonError:
    """Explain an unresolved snapshot without adopting remote history."""
    return PubanonError(
        'remote staging snapshot is not identified by local evidence'
        if tip is not None
        else 'staging repository has no staged snapshot',
        fact=(
            f'https://github.com/{dest.owner}/{dest.repo}/commit/{tip}'
            if tip is not None
            else dest.url
        ),
        recovery=(
            'inspect the staging repository, then use pubanon stage push to '
            'stage the reviewed prepared snapshot'
        ),
    )


def _validate_stage(record: _StageRecord) -> None:
    """Validate one in-memory stage record against the frozen schema."""
    try:
        validate_host_segment('owner', record.owner)
        validate_host_segment('repo', record.repo)
    except PubanonError as exc:
        raise _InvalidStageRecordError from exc
    if _OID_PATTERN.fullmatch(record.commit) is None:
        raise _InvalidStageRecordError


def _parse_stage(content: bytes) -> _StageRecord:
    """Decode and validate exact persisted staging bytes."""
    try:
        data = tomllib.loads(content.decode('utf-8'))
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise _InvalidStageRecordError from exc
    if data.keys() != _STAGE_RECORD_KEYS:
        raise _InvalidStageRecordError
    record = _StageRecord(
        commit=_record_string(data, 'commit'),
        owner=_record_string(data, 'owner'),
        repo=_record_string(data, 'repo'),
    )
    _validate_stage(record)
    return record


def _save_stage(paths: Paths, project: str, record: _StageRecord) -> None:
    """Atomically save a strict private record, backing up malformed old bytes."""
    _validate_stage(record)
    try:
        content = (
            f'commit = {toml_string(record.commit)}\n'
            f'owner = {toml_string(record.owner)}\n'
            f'repo = {toml_string(record.repo)}\n'
        )
    except ValueError as exc:
        raise _InvalidStageRecordError from exc
    path = _stage_path(paths, project)
    create_data_dirs(paths, project)
    try:
        previous = path.read_bytes()
    except FileNotFoundError:
        previous = None
    except OSError as exc:
        raise PubanonError('cannot read existing stage record') from exc
    if previous is not None:
        try:
            _parse_stage(previous)
        except _InvalidStageRecordError:
            _backup_stage(path, previous)
    try:
        _filesystem.write_private(path, content.encode('utf-8'))
    except UnicodeError as exc:
        raise PubanonError('cannot save stage record') from exc
    except _filesystem.DurableWriteError as exc:
        if exc.interrupted_before_replacement:
            raise KeyboardInterrupt from exc.__cause__
        message = (
            'cannot confirm durable stage record save'
            if exc.may_have_saved
            else 'cannot save stage record'
        )
        raise PubanonError(message) from exc.__cause__


def _record_stage_push(paths: Paths, project: str, record: _StageRecord) -> None:
    """Record a verified remote update without claiming a failed save rolled back."""
    try:
        _save_stage(paths, project, record)
    except OperationCanceled:
        raise
    except PubanonError as exc:
        raise PubanonError(
            'cannot confirm staging push recording; remote update succeeded',
            fact=exc.render(),
            recovery='pubanon stage repair',
        ) from exc


def _save_repaired_stage(paths: Paths, project: str, record: _StageRecord) -> None:
    """Keep local-save failure distinct from the observed remote state."""
    try:
        _save_stage(paths, project, record)
    except OperationCanceled:
        raise
    except PubanonError as exc:
        raise PubanonError(
            'cannot save repaired staging tracking',
            fact=exc.render(),
            recovery='pubanon stage repair',
        ) from exc


def _verified_stage_tip(
    paths: Paths, g: GlobalConfig, p: ProjectConfig, record: CandidateRecord
) -> tuple[str, Snapshot]:
    """Verify retained candidate gates and return the resulting commit and its tree."""
    snapshot = verify_retained_candidate(paths, g, p, record, env=os.environ)
    return candidate_tip(record), snapshot


def _recognized_stage_record(
    paths: Paths,
    g: GlobalConfig,
    p: ProjectConfig,
    observed: _StageRecord,
    stage: _StageRecord | None,
) -> _StageRecord | None:
    """Identify the observed tip using independent existing local evidence."""
    tip = observed.commit
    if stage == observed:
        return stage
    if load_publication(paths, p.name, tip) is not None and publication_archive(
        paths, p.name, tip
    ):
        return observed
    candidate = load_candidate(paths, p.name)
    if candidate is not None and candidate_tip(candidate) == tip:
        _verified_stage_tip(paths, g, p, candidate)
        return observed
    return None


def _stage_push_candidate(
    paths: Paths, g: GlobalConfig, p: ProjectConfig, ci: StageCiOptions
) -> tuple[CandidateRecord, str, Snapshot]:
    """Prove local snapshot and requested CI contracts before any host access."""
    if (ci.full_tests or ci.hosted) and p.ci_workflow is None:
        raise PubanonError(
            '--full-tests and --hosted require ci_workflow',
            recovery=(
                'connect a CI workflow in the checks section of `pubanon init --edit`, then '
                'discard and prepare again; see "Request CI from stage push" in the operator guide'
            ),
        )
    record = load_candidate(paths, p.name)
    if record is None:
        raise PubanonError('no prepared snapshot is retained', recovery='pubanon prepare')
    tip, verified = _verified_stage_tip(paths, g, p, record)
    store = store_path(paths, p.name)
    if p.ci_workflow is not None:
        require_ci_contract(store, tip, p.ci_workflow)
    snapshot = verified if p.required_checks else ()
    _require_workflow_jobs(p, snapshot)
    return record, tip, snapshot


def _verify_stage_default(default_branch: str) -> None:
    """Require main as the default for an existing staged branch."""
    if default_branch != 'main':
        raise PubanonError(
            'staging repository default branch is not main',
            actual=escape(default_branch),
            recovery='pubanon stage repair',
        )


def _verify_stage_facts(
    dest: Destination,
    *,
    recovery: str,
    timeout: float | None = None,
) -> None:
    """Require exact private facts for one staging destination."""
    actual = _host.repository_facts(
        dest.owner, dest.repo, timeout=timeout, missing_recovery=recovery
    )
    _require_stage_facts(dest, actual, recovery=recovery)


def _verify_stage_refs(refs: RemoteRefs) -> None:
    """Refuse legacy staging and references outside the managed main branch."""
    if (
        refs.main is None
        and not refs.tags
        and tuple(name for name, _ in refs.branches) == ('stage',)
    ):
        raise PubanonError(
            'staging repository uses the old stage branch',
            recovery=(
                'rename stage to main through GitHub and set main as the default branch, '
                'then run pubanon stage repair'
            ),
        )
    unexpected = [f'refs/heads/{name}' for name, _ in refs.branches]
    unexpected.extend(f'refs/tags/{name}' for name in refs.tags)
    if unexpected:
        raise PubanonError(
            'staging repository contains an unexpected staging reference',
            fact=', '.join(escape(ref) for ref in unexpected),
            recovery='correct the unexpected refs deliberately with Git or GitHub, then retry',
        )


def _observe_stage_repair(dest: Destination) -> _StageObservation:
    """Read current private facts and supported staging refs without mutation."""
    _verify_stage_facts(dest, recovery='inspect GitHub access, then rerun pubanon stage repair')
    refs = _host.read_remote_refs(dest)
    _verify_stage_refs(refs)
    settings = _host.repository_settings(dest.owner, dest.repo)
    return _StageObservation(refs, settings.default_branch)


def _repair_stage_default(dest: Destination, tip: str) -> None:
    """Request main as default once, then verify unchanged private staging state."""
    recovery = (
        'inspect GitHub permissions and the staging repository; '
        'verify main and its default branch, then rerun pubanon stage repair'
    )
    try:
        _host.set_default_branch(dest.owner, dest.repo, 'main')
        observed = _observe_stage_repair(dest)
        _require_repair_tip(tip, observed.refs.main)
        _verify_stage_default(observed.default)
    except OperationCanceled as exc:
        exc.recovery = recovery
        raise
    except PubanonError as exc:
        raise PubanonError(
            'cannot verify staging default repair; prior tracking was retained',
            fact=exc.render(),
            recovery=recovery,
        ) from exc


def _verify_pushed_stage(
    dest: Destination, tip: str, refs: RemoteRefs, settings: SettingsFacts
) -> None:
    """Verify pushed refs and make the first main the default when needed."""
    readback = _host.read_remote_refs(dest)
    _verify_stage_refs(readback)
    if readback.main != tip:
        raise PubanonError(
            'staging read-back does not match the prepared snapshot commit',
            expected=escape(tip),
            actual=escape(readback.main or 'absent'),
        )

    if refs.main is None and settings.default_branch != 'main':
        _host.set_default_branch(dest.owner, dest.repo, 'main')
    _verify_stage_facts(dest, recovery='pubanon stage repair')
    _verify_stage_default(_host.repository_settings(dest.owner, dest.repo).default_branch)


def _finish_stage_push(
    dest: Destination, tip: str, refs: RemoteRefs, settings: SettingsFacts
) -> None:
    """Keep failed read-back distinct from the successful remote update."""
    try:
        _verify_pushed_stage(dest, tip, refs, settings)
    except OperationCanceled:
        raise
    except PubanonError as exc:
        raise PubanonError(
            'cannot verify staging push read-back; '
            'remote update succeeded but tracking was not saved',
            fact=exc.render(),
            recovery='pubanon stage repair',
        ) from exc


def load_stage(paths: Paths, project: str) -> _StageRecord | None:
    """Load one strict stage record if present.

    Args:
        paths: Derived pubanon configuration and data paths.
        project: Registered project name.

    Returns:
        The validated stage record, or `None` when absent.

    Raises:
        PubanonError: Persisted staging state is unreadable or malformed.
    """
    path = _stage_path(paths, project)
    try:
        content = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise PubanonError('cannot read stage record') from exc
    return _parse_stage(content)


def _repair_stage(paths: Paths, g: GlobalConfig, p: ProjectConfig, *, yes: bool) -> None:
    """Preview and reconnect supported staging state from current observations."""
    dest = _stage_destination(paths, g, p)
    try:
        stage = load_stage(paths, p.name)
    except _InvalidStageRecordError:
        stage = None
        output('Malformed tracking will be backed up before replacement.', kind='warning')
    _host.require_authenticated_account(dest.account, authority='staging configuration')
    observed = _observe_stage_repair(dest)
    tip = observed.refs.main
    if tip is None:
        raise _unrecognized_stage_tip(dest, None)
    record = _recognized_stage_record(paths, g, p, _StageRecord(tip, dest.owner, dest.repo), stage)
    if record is None:
        raise _unrecognized_stage_tip(dest, tip)
    if record == stage and observed.default == 'main':
        output('Staging tracking is current; no changes are needed.', kind='success')
        return
    _preview_stage_repair(dest, stage, observed, record)
    if not yes and not confirm('Apply the staging repair?'):
        raise OperationCanceled('Canceled. Nothing was changed.')
    if observed.default != 'main':
        _repair_stage_default(dest, tip)
        output('Staging main and its default branch are verified.', kind='success')
    if record != stage:
        _save_repaired_stage(paths, p.name, record)
    output('Staging tracking repaired for the recognized snapshot.', kind='success')


def _status_tracking(
    paths: Paths, p: ProjectConfig, shown_commits: dict[str, str]
) -> tuple[_StageRecord | None, PubanonError | None]:
    """Print available tracking without concealing malformed or unreadable state."""
    try:
        stage = load_stage(paths, p.name)
    except OperationCanceled:
        raise
    except PubanonError as exc:
        output('Local staging tracking is unreadable or malformed.', kind='warning')
        exc.recovery = 'pubanon stage repair or pubanon stage forget'
        return None, exc
    if stage is not None:
        shown_commits[stage.commit] = 'recorded staged commit'
    detail_fields(
        [
            ('Recorded destination', escape(f'{stage.owner}/{stage.repo}' if stage else 'none')),
            ('Recorded staged commit', escape(stage.commit if stage else 'none')),
        ]
    )
    return stage, None


def _status_target(
    paths: Paths, g: GlobalConfig, p: ProjectConfig, shown_commits: dict[str, str]
) -> tuple[Destination, _StageRecord, PubanonError | None]:
    """Report observed staging facts and identify a snapshot without changing state."""
    dest = _stage_destination(paths, g, p)
    stage, tracking_error = _status_tracking(paths, p, shown_commits)
    _host.require_authenticated_account(dest.account, authority='staging configuration')
    facts = _host.repository_facts(
        dest.owner,
        dest.repo,
        missing_recovery='inspect GitHub access, then rerun pubanon stage status',
    )
    detail(field('Visibility', escape(facts[2])))
    _require_stage_facts(
        dest, facts, recovery='inspect the configured staging repository on GitHub'
    )
    heading(f'Staging repository {escape(dest.owner)}/{escape(dest.repo)} (private)')
    detail(field('Repository URL', escape(dest.url)))
    refs = _host.read_remote_refs(dest)
    detail(
        field(
            'Observed remote commit',
            _status_commit(refs.main, 'observed remote commit', shown_commits),
        )
    )
    for branch, commit in refs.branches:
        detail(
            field(
                f'Remote branch {escape(branch)}',
                _status_commit(commit, f'remote branch {escape(branch)}', shown_commits),
            )
        )
    settings = _host.repository_settings(dest.owner, dest.repo)
    detail(field('Default branch', escape(settings.default_branch)))
    _verify_stage_refs(refs)
    _verify_stage_default(settings.default_branch)
    if refs.main is None:
        raise _unrecognized_stage_tip(dest, None)
    observed = _StageRecord(refs.main, dest.owner, dest.repo)
    record = _recognized_stage_record(paths, g, p, observed, stage)
    if record is None:
        if tracking_error is not None:
            output(field('Tracking recovery', tracking_error.recovery or 'pubanon stage repair'))
        raise _unrecognized_stage_tip(dest, refs.main)
    if stage != record and tracking_error is None:
        tracking_error = PubanonError(
            'local staging tracking does not match the identified remote snapshot',
            recovery='pubanon stage repair',
        )
    return dest, record, tracking_error


def candidate_next_action(
    paths: Paths,
    g: GlobalConfig,
    p: ProjectConfig,
    record: CandidateRecord | None,
    *,
    checked_commit: str | None = None,
) -> str:
    """Suggest a local route step after snapshot recovery has been considered.

    Args:
        paths: Derived local pubanon paths.
        g: Global configuration for snapshot fingerprint recovery.
        p: Project configuration with the selected route.
        record: Retained candidate, or `None` when preparation is needed.
        checked_commit: Current invocation's verified staging target after all
            configured required checks succeeded. Never persisted.

    Returns:
        The next command based on the saved route and local staging evidence.

    Raises:
        PubanonError: Rewrite progress or staging tracking cannot be read.
            Malformed tracking instead selects staging repair.
    """
    if record is None:
        return 'pubanon prepare'
    recovery = inspect_next_action(record, g, p)
    if recovery != 'pubanon publish':
        return recovery
    if rewrite_incomplete(paths, p.name, record):
        return 'pubanon prepare --continue'
    if p.publication_route == 'direct':
        return 'pubanon publish'
    try:
        stage = load_stage(paths, p.name)
    except _InvalidStageRecordError:
        return 'pubanon stage repair'
    if stage is None:
        action = 'pubanon stage push'
    elif (stage.owner, stage.repo) != (p.owner, stage_repository(p)):
        action = 'pubanon stage repair'
    elif stage.commit != candidate_tip(record):
        action = 'pubanon stage push'
    elif (p.required_checks or p.ci_workflow) and checked_commit != stage.commit:
        action = 'pubanon stage watch'
    else:
        action = 'pubanon publish'
    return action


def snapshot_staged(paths: Paths, p: ProjectConfig, record: CandidateRecord) -> bool:
    """Report whether tracking records this snapshot in the configured staging repository.

    Direct routes and incomplete replacements return false regardless of
    tracking. Malformed tracking also counts as not staged.

    Raises:
        PubanonError: Rewrite progress or staging tracking cannot be read.
    """
    if p.publication_route == 'direct' or rewrite_incomplete(paths, p.name, record):
        return False
    try:
        stage = load_stage(paths, p.name)
    except _InvalidStageRecordError:
        return False
    return stage is not None and stage == _StageRecord(
        candidate_tip(record), p.owner, stage_repository(p)
    )


def stage_delete(
    paths: Paths,
    g: GlobalConfig,
    p: ProjectConfig,
    *,
    yes: bool,
) -> None:
    """Delete the configured private staging repository after verification.

    Hold the project lock throughout. Only the owner and repository name are
    compared with readable tracking. A mismatch blocks deletion. A malformed
    record supplies no coordinates. Clear local tracking only after successful
    deletion and verified absence.

    Args:
        paths: Derived pubanon configuration and data paths.
        g: Global publication identity configuration.
        p: Project publication configuration.
        yes: Whether to skip the deletion confirmation.

    Raises:
        PubanonError: Local checks, host verification, deletion, or tracking
            cleanup fails. The repository may already be gone.
        OperationCanceled: Deletion is declined or interrupted.
    """
    dest = _stage_destination(paths, g, p)
    try:
        stage = load_stage(paths, p.name)
    except _InvalidStageRecordError:
        stage = None
    configured = (dest.owner, dest.repo)
    if stage is not None and (stage.owner, stage.repo) != configured:
        raise PubanonError(
            'recorded staging coordinates differ from configured destination',
            expected=f'{escape(dest.owner)}/{escape(dest.repo)}',
            actual=f'{escape(stage.owner)}/{escape(stage.repo)}',
            recovery='inspect the recorded target; use pubanon stage forget to remove tracking',
        )

    _host.require_authenticated_account(dest.account, authority='staging configuration')
    if not _host.repository_visible(dest.owner, dest.repo):
        raise PubanonError(
            'staging repository is absent or inaccessible before deletion',
            recovery='inspect the host; use pubanon stage forget to remove local tracking',
        )
    _verify_stage_facts(dest, recovery='inspect and delete the staging repository manually')

    heading(f'Delete staging repository {escape(dest.owner)}/{escape(dest.repo)}')
    fields([('Visibility', dest.visibility), ('Route', escape(p.publication_route))])
    detail(field('Repository URL', escape(dest.url)))
    output(
        'warning: this deletes the entire staging repository, including branches, tags, '
        'Actions history, and GitHub records.',
        kind='warning',
    )
    if not yes and not confirm(
        f'Delete the staging repository {escape(dest.owner)}/{escape(dest.repo)}?'
    ):
        raise OperationCanceled('Canceled. Nothing was deleted.')
    _host.delete_repository(dest.owner, dest.repo)
    try:
        visible = _host.repository_visible(dest.owner, dest.repo)
    except OperationCanceled:
        raise
    except PubanonError as exc:
        raise PubanonError(
            'cannot verify staging deletion',
            fact=exc.render(),
            recovery='inspect the host before retrying deletion or explicitly forgetting tracking',
        ) from exc
    if visible:
        raise PubanonError(
            'staging deletion did not complete',
            recovery='inspect the host, then retry pubanon stage delete',
        )
    try:
        _clear_stage(paths, p.name)
    except PubanonError as exc:
        raise PubanonError(
            'cannot remove local staging tracking',
            fact=f'deleted staging repository {escape(dest.owner)}/{escape(dest.repo)}',
            recovery='fix local file access, then run pubanon stage forget',
        ) from exc
    output(
        f'Deleted staging repository {escape(dest.owner)}/{escape(dest.repo)} '
        'and its local tracking.',
        kind='success',
    )
    output('The source and final repositories were not changed.', kind='note')


def stage_forget(paths: Paths, p: ProjectConfig, *, yes: bool) -> None:
    """Forget local staged-candidate comparison without contacting the host.

    The caller must hold the project lock for the complete operation.

    Args:
        paths: Local configuration and data locations.
        p: Project selected for local tracking removal.
        yes: Skip confirmation before removing local tracking.

    Raises:
        PubanonError: Local staging tracking cannot be removed, or confirmation
            input is unavailable.
        OperationCanceled: Confirmation is declined or interrupted.
    """
    if not _stage_path(paths, p.name).exists():
        output('No local staging record exists.')
        return
    heading('Forget local staging record')
    output('Forgetting tracking keeps the selected publication route.')
    output('A staged route needs staging again before publication.')
    output('Use pubanon init --publication-route direct to select direct publication.')
    output('The private staging repository is not changed.')
    if not yes and not confirm('Forget the local staging record?'):
        raise OperationCanceled('Canceled. Nothing was removed.')
    _clear_stage(paths, p.name)
    output('Forgot the local staging record.', kind='success')


def stage_push(
    paths: Paths,
    g: GlobalConfig,
    p: ProjectConfig,
    *,
    yes: bool,
    ci: StageCiOptions | None = None,
) -> None:
    """Push one retained candidate to the private staging branch.

    Hold the project lock throughout. First use requires confirmation to create
    the private repository. A connected workflow may require creating
    `CI_RUN_ON_PUSH=false` before pushing. The first push can set `main` as the
    default branch. These changes can persist after a later failure.

    Record the verified push before requesting CI. If the request fails, the
    staging record remains available.

    Args:
        paths: Derived pubanon configuration and data paths.
        g: Global publication identity configuration.
        p: Project publication configuration.
        yes: Skip the push preview and confirmation. First-use repository
            creation still requires confirmation.
        ci: Workflow input selection; `None` selects quick local CI for a
            connected workflow.
            Non-default options require `ci_workflow`.

    Raises:
        PubanonError: Local state, required-check guards, host facts, creation,
            refs, push, read-back, evidence persistence, or the CI request
            fails. The staging repository may have changed before a later
            failure.
        OperationCanceled: The operator declines or interrupts the creation or
            push prompt. A new repository can remain.
        KeyboardInterrupt: Saving local tracking was interrupted before
            replacement, after push verification and before requesting CI, or
            another step outside prompt input was interrupted. Earlier changes
            can persist.
    """
    ci = ci or StageCiOptions()
    record, tip, snapshot = _stage_push_candidate(paths, g, p, ci)
    try:
        stage = load_stage(paths, p.name)
    except _InvalidStageRecordError:
        stage = None
        output('Malformed tracking will be backed up before replacement.', kind='warning')
    dest = _stage_destination(paths, g, p)

    _host.require_authenticated_account(dest.account, authority='staging configuration')
    if creating_repository := not _host.repository_visible(dest.owner, dest.repo):
        _create_staging_repository(paths, g, p, dest, tip)
    _verify_stage_facts(dest, recovery='pubanon stage repair')
    refs = _host.read_remote_refs(dest)
    _verify_stage_refs(refs)
    settings = _host.repository_settings(dest.owner, dest.repo)
    if refs.main is not None:
        _verify_stage_default(settings.default_branch)
    expected_old = refs.main
    _report_stage_default_change(refs, settings, yes=yes)
    if not creating_repository:
        _refuse_unrequested_checks(dest, p, snapshot)
    plan = (
        plan_stage_ci(
            (dest.owner, dest.repo), p.ci_workflow, tip, hosted=ci.hosted, full_tests=ci.full_tests
        )
        if p.ci_workflow is not None
        else None
    )

    if not yes:
        heading('Stage prepared snapshot', separate=creating_repository)
        _preview_stage_push(dest, record, stage, refs, settings)
        if plan is not None:
            _preview_stage_ci(plan)
    if not yes and not confirm(f'Push {tip[:12]} to the staging repository?'):
        raise OperationCanceled(
            'Canceled. Nothing was pushed.',
            fact='The private staging repository was created and is kept.'
            if creating_repository
            else None,
            recovery='pubanon stage push',
        )
    if plan is not None:
        ensure_run_on_push_variable((dest.owner, dest.repo), plan)
    _push_stage_main(dest, store_path(paths, p.name), tip, expected_old)

    _finish_stage_push(dest, tip, refs, settings)
    _record_stage_push(paths, p.name, _StageRecord(tip, dest.owner, dest.repo))
    label = snapshot_tags(record, final=True) or 'snapshot'
    output(
        f'Staged {label} ({escape(tip[:12])}) in private repository '
        f'{escape(dest.owner)}/{escape(dest.repo)}.',
        kind='success',
    )
    if plan is not None:
        run = start_stage_ci(
            (dest.owner, dest.repo),
            plan.workflow,
            tip,
            hosted=plan.hosted,
            full_tests=plan.full_tests,
        )
        output(field('CI run', f'#{run.number} {escape(run.title)}'))
        output(escape(run.url))
        next_step('pubanon stage watch')
    else:
        next_step(candidate_next_action(paths, g, p, record))


def stage_repair(paths: Paths, g: GlobalConfig, p: ProjectConfig, *, yes: bool) -> None:
    """Reconnect local tracking to a recognized staging commit.

    The caller holds the project lock. Repair can set the host default branch
    to `main`. That change can persist if local recording fails.

    Args:
        paths: Derived pubanon configuration and data paths.
        g: Global publication identity configuration.
        p: Project publication configuration.
        yes: Whether to approve the previewed repair without confirmation.

    Raises:
        PubanonError: The staging state cannot be verified or repaired, or
            local recording fails.
        OperationCanceled: The operator declines or interrupts the repair
            prompt.
        KeyboardInterrupt: A step outside prompt input was interrupted, such as
            a Git or GitHub call or saving tracking before replacement.
            A default-branch change can persist.
    """
    try:
        _repair_stage(paths, g, p, yes=yes)
    except OperationCanceled:
        raise
    except PubanonError as exc:
        if exc.recovery is None:
            exc.recovery = (
                'inspect the staging repository and local evidence, '
                'then rerun pubanon stage repair'
            )
        raise


def stage_status(paths: Paths, g: GlobalConfig, p: ProjectConfig) -> None:
    """Report read-only staging facts, candidate agreement, and exact snapshot CI.

    Args:
        paths: Derived pubanon configuration and data paths.
        g: Global publication identity configuration.
        p: Project publication configuration.

    Raises:
        PubanonError: Tracking is unresolved or local state, host facts, refs,
            or required checks are unacceptable. Available facts are printed
            first.
    """
    shown_commits: dict[str, str] = {}
    try:
        dest, stage, tracking_error = _status_target(paths, g, p, shown_commits)
    except OperationCanceled:
        raise
    except PubanonError as exc:
        if exc.recovery is None:
            exc.recovery = (
                'inspect staging access and local evidence, then rerun pubanon stage status'
            )
        try:
            _status_candidate(paths, p, None, shown_commits)
        except OperationCanceled:
            raise
        except PubanonError as error:
            output(f'Prepared snapshot details unavailable: {error}', kind='warning')
        raise
    candidate = _status_candidate(paths, p, stage.commit, shown_commits)
    label, match = 'snapshot', ''
    if candidate is not None and candidate_tip(candidate) == stage.commit:
        label = snapshot_tags(candidate, final=True) or 'snapshot'
        match = ', same as the prepared snapshot'
    output(field('Staged', f'{label} ({escape(stage.commit[:12])}){match}'))
    if tracking_error is not None:
        output(field('Tracking recovery', tracking_error.recovery or 'pubanon stage repair'))
    _status_checks(dest, stage, p)
    if tracking_error is not None:
        raise tracking_error
    next_step(
        candidate_next_action(
            paths,
            g,
            p,
            candidate,
            checked_commit=stage.commit if (p.required_checks or p.ci_workflow) else None,
        )
    )


def staging_repository_visible(
    paths: Paths,
    g: GlobalConfig,
    p: ProjectConfig,
) -> bool:
    """Report staging visibility after local gates and the account check.

    Args:
        paths: Derived pubanon configuration and data paths.
        g: Global publication identity configuration.
        p: Project publication configuration.

    Returns:
        Whether the configured staging repository is visible to the request.
        `False` does not distinguish an absent repository from an inaccessible
        one.

    Raises:
        PubanonError: Staging coordinates fail validation or content gates, the
            authenticated account cannot be read or is invalid, the account
            differs from staging configuration, or the repository visibility
            request fails.
    """
    dest = _stage_destination(paths, g, p)
    _host.require_authenticated_account(dest.account, authority='staging configuration')
    return _host.repository_visible(dest.owner, dest.repo)


def verify_staged_target(
    paths: Paths,
    g: GlobalConfig,
    p: ProjectConfig,
    *,
    timeout: float | None = None,
) -> tuple[Destination, _StageRecord]:
    """Verify and return one exact staged destination and commit record.

    Args:
        paths: Derived pubanon configuration and data paths.
        g: Global publication identity configuration.
        p: Project publication configuration.

        timeout: Optional shared verification budget in seconds.

    Returns:
        The verified staging destination and exact local stage record.

    Raises:
        PubanonError: Any ordered local, destination, or reference proof fails.
        ObservationTimeoutError: A supplied observation timeout expires, with
            the pending host-read stage retained for the watcher.
    """
    deadline = None if timeout is None else _monotonic() + timeout
    record = load_stage(paths, p.name)
    if record is None:
        raise PubanonError(
            'no staged commit is recorded', recovery='pubanon stage repair or pubanon stage push'
        )
    configured = (p.owner, stage_repository(p))
    if (record.owner, record.repo) != configured:
        raise PubanonError(
            'configured staging coordinates differ from the recorded staging coordinates',
            expected=(f'{escape(record.owner)}/{escape(record.repo)}'),
            actual=(f'{escape(configured[0])}/{escape(configured[1])}'),
            recovery='pubanon stage repair',
        )
    destination = _stage_destination(paths, g, p)
    if not candidate_store_path(paths, p.name).is_dir():
        raise PubanonError(
            'snapshot store is absent',
            recovery='pubanon repo restore --to local',
        )
    try:
        _host.require_authenticated_account(
            destination.account,
            authority='staging configuration',
            timeout=_host.time_left(deadline, _monotonic),
        )
        _verify_stage_facts(
            destination,
            recovery='pubanon stage repair',
            timeout=_host.time_left(deadline, _monotonic),
        )
    except ObservationTimeoutError as exc:
        raise ObservationTimeoutError(stage='account/repository verification') from exc
    try:
        refs = _host.read_remote_refs(destination, timeout=_host.time_left(deadline, _monotonic))
    except ObservationTimeoutError as exc:
        raise ObservationTimeoutError(stage='refs') from exc
    _verify_stage_refs(refs)
    if refs.main != record.commit:
        raise PubanonError(
            'staging tip does not match the recorded staged commit',
            expected=escape(record.commit),
            actual=escape(refs.main or 'absent'),
            recovery='pubanon stage repair or pubanon stage push',
        )
    try:
        settings = _host.repository_settings(
            destination.owner,
            destination.repo,
            timeout=_host.time_left(deadline, _monotonic),
        )
    except ObservationTimeoutError as exc:
        raise ObservationTimeoutError(stage='repository settings verification') from exc
    _verify_stage_default(settings.default_branch)

    return destination, record
