"""Verify and execute publication transactions."""

import os
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from typing import Literal

from pubanon import _changelog, _history_output
from pubanon._config import (
    GlobalConfig,
    Paths,
    ProjectConfig,
    assemble_rules,
    current_rules,
    derived_private_terms,
    save_project,
)
from pubanon._errors import OperationCanceled, PubanonError, PublicationCanceled
from pubanon._gate import RuleClass
from pubanon._remote import _host, _lifecycle, _releases, _stage, _watch, _withdraw
from pubanon._remote._ci import (
    RUN_ON_PUSH_VARIABLE,
    ci_acceptance,
    evidence_facts,
    evidence_recovery,
)
from pubanon._remote._host import (
    Destination,
    RemoteRefs,
)
from pubanon._run import OID_HEX, git_failure_fact, run_git
from pubanon._snapshots import (
    _audit,
    _candidate,
    _history,
    _records,
    _reports,
    _source,
    _verification,
    _withdrawal,
    _withdrawals,
)
from pubanon._snapshots._candidate import CANDIDATE_REF, published_refs, save_candidate
from pubanon._snapshots._records import (
    STATE_RETAINED,
    STATE_UNKNOWN_OUTCOME,
    CandidateRecord,
    load_candidate,
)
from pubanon._snapshots._source import check_source_safety
from pubanon._snapshots._store import replacement_descendants, store_path
from pubanon._snapshots._verification import verify_retained_candidate
from pubanon._terminal import (
    confirm,
    detail,
    detail_fields,
    display_check_result,
    display_commit,
    display_path,
    display_time,
    escape,
    field,
    fields,
    heading,
    next_step,
    output,
    path_text,
    project_command,
    style,
    verbose_enabled,
)

CORRECTION_RESTORE_NOTE = (
    'Restoring briefly puts back the history you are correcting. To remove it afterward, '
    'see "Recreating the final repository" in the operator guide.'
)
_PAGE_QUESTIONS = {
    'create': ' and create its release page',
    'update': ' and update its release notes',
}
_SAVED_REFS_FACT = 'main and the tags this push would change are at the values pubanon saved.'


@dataclass(frozen=True)
class PublishContext:
    """Bundle the facts and interaction mode for one publication.

    Attributes:
        paths: Derived local configuration and data paths.
        global_config: Active global identity and policy configuration.
        project: Selected project configuration.
        record: Retained candidate selected for publication.
        yes: Skip ordinary confirmation and require unattended-safe
            publication.
        release_page: Invocation overrides for release-page creation and notes;
            an empty request uses configured defaults.
    """

    paths: Paths
    global_config: GlobalConfig
    project: ProjectConfig
    record: CandidateRecord

    yes: bool
    release_page: _releases.PageRequest = dataclass_field(default_factory=_releases.PageRequest)


@dataclass(frozen=True)
class SyncContext:
    """Bundle the facts and interaction mode for one host catch-up.

    Attributes:
        paths: Derived configuration and data paths.
        global_config: Active global identity and content rules.
        project: Selected project and final repository.
        yes: Skip ordinary confirmation. Unacknowledged historical exposure
            still requires an interactive decision, so this mode refuses it.
    """

    paths: Paths
    global_config: GlobalConfig
    project: ProjectConfig

    yes: bool


@dataclass(frozen=True)
class _WithdrawalReview:
    """Keep the frozen withdrawal and the selected pages through confirmation."""

    line: _withdrawal.Withdrawal
    pages: tuple[_host.GitHubRelease, ...]
    outcomes: tuple[_withdraw.PageOutcome, ...]


def _acknowledge_exposure(
    ctx: PublishContext | SyncContext,
    audit: _audit.HistoryAudit,
    history: tuple[tuple[str, ...], dict[str, str]],
) -> ProjectConfig:
    """Record an informed decision for current historical exposures."""
    paths, p = ctx.paths, ctx.project
    commits, tags = history
    digest = _audit.exposure_digest(audit.findings)
    if not digest or digest == p.acknowledged_exposure:
        if audit.findings and p.visibility == 'private':
            output(_history_output.history_reminder(audit.findings), kind='warning')
        return p
    if ctx.yes:
        raise PubanonError(
            '--yes cannot acknowledge historical exposure',
            recovery=('run pubanon audit to review the findings, then rerun without --yes'),
        )

    derived = derived_private_terms(paths, p, os.environ)
    heading('Historical exposure review', separate=True)
    for line in _history_output.finding_summary(
        audit, (ctx.global_config, p), derived, commits, tags
    ):
        output(line)
    if p.visibility == 'private':
        release = _history_output.earliest_release(audit, commits, tags)
        output(
            'These commits stay in the repository. pubanon repo reveal will list them again '
            'and ask before making them public.'
        )
        output(
            f'{_history_output.correction_text(release)} This is cheapest now, before more '
            'releases and release pages build on this history.'
        )
    elif isinstance(ctx, SyncContext):
        output(
            'Restoring this saved history to a public repository may expose previously private '
            'matches. Clones, forks and caches can keep copies even if you replace the history.',
            kind='warning',
        )
    else:
        output(
            'These commits are already public. Replacing published history hides them from '
            'new clones only; existing clones, forks, and caches keep them.'
        )
    output('New snapshots still may not contain these terms.', kind='warning')
    if not confirm('Continue with this history?'):
        raise OperationCanceled('Canceled. Nothing was published.')
    updated = replace(p, acknowledged_exposure=digest)
    save_project(paths, updated)
    return updated


def _add_settlement_facts(
    error: PubanonError, push_error: PubanonError | None, observation: str
) -> None:
    """Preserve the transport diagnostic and host observation with a local failure."""
    facts = (push_error.render() if push_error else None, observation, error.fact)
    error.fact = '\n'.join(filter(None, facts))


def _audit_sync(
    ctx: SyncContext,
    local_main: str,
    local_tags: dict[str, str],
    remote: RemoteRefs,
) -> None:
    """Audit the sent range and require historical exposure acknowledgment."""
    full_commits = _audit.published_commits(ctx.paths, ctx.project.name, new=local_main)
    focused_commits = frozenset(
        _audit.published_commits(ctx.paths, ctx.project.name, new=local_main, old=remote.main)
    )
    missing_tags = {tag: local_tags[tag] for tag in local_tags if tag not in remote.tags}
    derived = derived_private_terms(ctx.paths, ctx.project, os.environ)
    rules = assemble_rules(
        ctx.global_config,
        ctx.project,
        derived,
    )
    full_audit, range_audit = _audit.audit_history_pair(
        ctx.paths,
        ctx.project.name,
        full_commits,
        local_tags,
        focused_commits,
        missing_tags,
        rules,
        ctx.global_config.identity,
        tip=local_main,
    )

    if full_audit.identity_problems:
        raise PubanonError(
            'published history has identity problems',
            fact=escape(', '.join(full_audit.identity_problems)),
            recovery=_lifecycle.IDENTITY_PROBLEMS_RECOVERY,
        )
    range_details = _audit.history_details(
        range_audit,
        ctx.global_config,
        ctx.project,
        derived,
        short_commits=not verbose_enabled(),
    )
    for item in range_details:
        if item.rule_class is RuleClass.HYGIENE:
            label = _history_output.HISTORY_LABELS[item.rule_class]
            output(f'{label}: {escape(item.description)}', kind='warning')
    _acknowledge_exposure(ctx, full_audit, (full_commits, local_tags))


def _classify_ref_drift(
    ctx: PublishContext,
    selector_name: str,
    selector_oid: str,
) -> tuple[str, str | None] | None:
    """Classify movement of one retained source ref."""
    current = run_git(
        ['rev-parse', '--verify', selector_name], cwd=ctx.project.source_path, check=False
    )
    if current.returncode != 0:
        return 'deleted', None
    if current.stdout == f'{selector_oid}\n'.encode():
        return None
    resolved = run_git(
        ['rev-parse', '--verify', f'{selector_name}^{{commit}}'],
        cwd=ctx.project.source_path,
        check=False,
    )
    if (
        resolved.returncode != 0
        or re.fullmatch(rb'(?:' + OID_HEX.encode() + rb')\n', resolved.stdout) is None
    ):
        raise PubanonError('source ref no longer resolves to a commit')
    current_commit = resolved.stdout[:-1].decode('ascii')
    if current_commit == ctx.record.pinned.commit:
        return 'changed ref object with unchanged commit', current_commit
    advanced = run_git(
        [
            'merge-base',
            '--is-ancestor',
            ctx.record.pinned.commit,
            current_commit,
        ],
        cwd=ctx.project.source_path,
        check=False,
    )
    if advanced.returncode == 0:
        return 'advanced', current_commit
    if advanced.returncode != 1:
        raise PubanonError('cannot classify source ref drift')
    rewound = run_git(
        [
            'merge-base',
            '--is-ancestor',
            current_commit,
            ctx.record.pinned.commit,
        ],
        cwd=ctx.project.source_path,
        check=False,
    )
    if rewound.returncode == 0:
        return 'rewound', current_commit
    if rewound.returncode == 1:
        return 'diverged', current_commit
    raise PubanonError('cannot classify source ref drift')


def _derive_withdrawal(ctx: PublishContext) -> _withdrawal.Withdrawal:
    """Recover the withdrawal from the frozen prestate, including after local finalization."""
    record = ctx.record
    if record.replaces is None:
        raise PubanonError('withdrawal snapshot has no kept commit')
    store = store_path(ctx.paths, ctx.project.name)
    descendants = replacement_descendants(store, record.replaces, record.prestate_main)
    return _withdrawal.derive_withdrawal(store, record.replaces, descendants, record.prestate_tags)


def _expected_pushed(record: CandidateRecord) -> RemoteRefs:
    """Return the exact main and tag state one push should create."""
    return RemoteRefs(*_records.candidate_poststate(record))


def _changed_tags(record: CandidateRecord) -> tuple[str, ...]:
    """Identify only tags whose exact values change in this transaction."""
    after = _expected_pushed(record).tags
    return tuple(
        tag
        for tag in sorted(record.prestate_tags.keys() | after.keys())
        if record.prestate_tags.get(tag) != after.get(tag)
    )


def _local_ref_command(ref: str, old: str | None, new: str | None, zero: str) -> str:
    """Encode a guarded create, update, deletion, or unchanged-value check."""
    if old == new:
        return f'verify {ref} {old or zero}'
    if old is None:
        return f'create {ref} {new}'
    if new is None:
        return f'delete {ref} {old}'
    return f'update {ref} {new} {old}'


def _finalize(ctx: PublishContext) -> None:
    """Apply a guarded local transaction and remove candidate metadata last."""
    before = RemoteRefs(ctx.record.prestate_main, ctx.record.prestate_tags)
    after = _expected_pushed(ctx.record)
    actual = RemoteRefs(*published_refs(ctx.paths, ctx.project.name))
    if actual not in (before, after):
        raise PubanonError(
            'saved published history matches neither the state before this publication '
            'nor the state after it'
        )
    store = store_path(ctx.paths, ctx.project.name)
    commands = ['start']
    refs = [('refs/heads/main', actual.main, after.main)]
    refs.extend(
        (f'refs/tags/{tag}', actual.tags.get(tag), after.tags.get(tag))
        for tag in _changed_tags(ctx.record)
    )
    commands.extend(
        _local_ref_command(ref, old, new, '0' * len(ctx.record.commit)) for ref, old, new in refs
    )
    anchor = run_git(
        ['--git-dir', str(store.absolute()), 'show-ref', '--verify', '--hash', CANDIDATE_REF],
        cwd=store,
        check=False,
    )
    if anchor.returncode == 0:
        if anchor.stdout != f'{after.main}\n'.encode():
            raise PubanonError('local snapshot ref conflicts with published snapshot tip')
        commands.append(f'delete {CANDIDATE_REF} {after.main}')
    elif actual != after:
        raise PubanonError('local snapshot ref is missing before finalization')
    else:
        commands.append(f'verify {CANDIDATE_REF} {"0" * len(ctx.record.commit)}')
    commands.extend(('prepare', 'commit', ''))
    result = run_git(
        ['--git-dir', str(store.absolute()), 'update-ref', '--no-deref', '--stdin'],
        cwd=store,
        input_bytes='\n'.join(commands).encode(),
        check=False,
    )
    if result.returncode != 0:
        raise PubanonError('cannot record published refs locally', fact=git_failure_fact(result))
    try:
        _records.candidate_path(ctx.paths, ctx.project.name).unlink(missing_ok=True)
    except OSError as exc:
        raise PubanonError('cannot remove published snapshot record') from exc


def _managed_outcome(record: CandidateRecord, remote: RemoteRefs) -> str:
    """Classify the managed projection of one authoritative remote read."""
    after = _expected_pushed(record)
    changed = _changed_tags(record)
    if remote.main == after.main and all(
        remote.tags.get(tag) == after.tags.get(tag) for tag in changed
    ):
        return 'pushed'
    if remote.main == record.prestate_main and all(
        remote.tags.get(tag) == record.prestate_tags.get(tag) for tag in changed
    ):
        return 'not-pushed'
    return 'indeterminate'


def _persisted_publish_command(ctx: PublishContext) -> str:
    """Select the retry command from the candidate left by an atomic write."""
    current = load_candidate(ctx.paths, ctx.project.name)
    if current is not None and current.state == STATE_UNKNOWN_OUTCOME:
        return 'pubanon publish --resolve'
    return 'pubanon publish'


def _preserve_replayed_sources(ctx: PublishContext) -> PublishContext:
    """Persist each derived publication's independent frozen locator before creation."""
    for index, entry in enumerate(ctx.record.replayed):
        if entry.original_source is None or entry.original_bookmark is None:
            continue
        bookmark = entry.source_bookmark
        if bookmark is None:
            bookmark = replace(
                entry.original_bookmark,
                refname=_source.bookmark_ref(ctx.project.name, entry.new),
            )
            replayed = list(ctx.record.replayed)
            replayed[index] = replace(entry, source_bookmark=bookmark)
            ctx = replace(ctx, record=replace(ctx.record, replayed=tuple(replayed)))
            save_candidate(ctx.paths, ctx.project.name, ctx.record)
        _source.ensure_bookmark(bookmark, entry.original_source)
    return ctx


def _preserve_source(ctx: PublishContext) -> PublishContext:
    """Persist bookmark intent before creating the source reference."""
    try:
        bookmark = ctx.record.source_bookmark
        if bookmark is None:
            bookmark = _source.describe_bookmark(
                ctx.project.source_path, ctx.project.name, ctx.record.commit
            )
            ctx = replace(ctx, record=replace(ctx.record, source_bookmark=bookmark))
            save_candidate(ctx.paths, ctx.project.name, ctx.record)
        _source.ensure_bookmark(bookmark, ctx.record.pinned.commit)
    except (OSError, PubanonError) as exc:
        if isinstance(exc, OperationCanceled):
            raise
        raise PubanonError(
            'source preservation is incomplete',
            fact=str(exc),
            recovery='Restore source access or correct its registered location, then retry '
            'pubanon publish. Snapshot recovery information and any source bookmark are retained.',
        ) from exc
    return ctx


def _publication_cancelled(
    error: KeyboardInterrupt | OperationCanceled,
    *,
    headline: str,
    diagnostic_kind: Literal['warning', 'error', 'success'],
    fact: str,
    recovery: str,
) -> OperationCanceled:
    """Preserve cancellation details while adding publication lifecycle facts."""
    cancelled = error if isinstance(error, OperationCanceled) else OperationCanceled(headline)
    cancelled.args = (headline,)
    cancelled.diagnostic_kind = diagnostic_kind
    cancelled.fact = f'{fact}\n{cancelled.fact}' if cancelled.fact else fact
    cancelled.recovery = recovery
    return cancelled


def _outcome_unknown_cancelled(error: KeyboardInterrupt | OperationCanceled) -> OperationCanceled:
    """Report a cancellation after a push whose outcome is not yet known."""
    return _publication_cancelled(
        error,
        headline='the outcome of the last publication is unknown',
        diagnostic_kind='error',
        fact='Recovery information is retained.',
        recovery='pubanon publish --resolve',
    )


def _publication_inputs(
    ctx: PublishContext,
    load_page_request: Callable[[], _releases.PageRequest] | None,
) -> PublishContext:
    """Require a known outcome and permitted approval mode before reading page inputs."""
    _candidate.require_known_outcome(ctx.record)
    if ctx.record.replace_scope == 'withdraw':
        _withdraw.refuse_unattended_withdrawal(yes=ctx.yes)
    if load_page_request is None:
        return ctx
    return replace(ctx, release_page=load_page_request())


def _refresh_source_tags(ctx: PublishContext) -> None:
    """Refresh opted-in local tags after finalization without changing the host outcome."""
    if not ctx.project.source_tags:
        return
    try:
        warnings = _history.refresh_source_tags(
            ctx.project, _history.publications(ctx.paths, ctx.project.name)
        )
    except (OSError, PubanonError) as error:
        if isinstance(error, OperationCanceled):
            raise
        warnings = (f'source tags could not be refreshed: {error}',)
    for warning in warnings:
        output(escape(warning), kind='warning')


def _refspecs(record: CandidateRecord) -> list[str]:
    """Build exact-OID publication refspecs."""
    after = _expected_pushed(record)
    refspecs = [f'{after.main}:refs/heads/main']
    refspecs.extend(f'{after.tags.get(tag, "")}:refs/tags/{tag}' for tag in _changed_tags(record))
    return refspecs


def _push_args(record: CandidateRecord) -> list[str]:
    """Build the closed atomic push argument list."""
    expected_main = record.prestate_main or ''
    args = [
        '--atomic',
        f'--force-with-lease=refs/heads/main:{expected_main}',
    ]
    args.extend(
        f'--force-with-lease=refs/tags/{tag}:{record.prestate_tags.get(tag, "")}'
        for tag in _changed_tags(record)
    )
    args.append('--no-follow-tags')
    args.extend(_refspecs(record))
    return args


def _refuse_immutable_tag_changes(destination: Destination, record: CandidateRecord) -> None:
    """Refuse moving or removing a published tag that has an immutable release page."""
    changed = {tag for tag in _changed_tags(record) if tag in record.prestate_tags}
    if record.replace_scope == 'withdraw':
        # The graph proof established that only withdrawn tags are absent afterward.
        changed.intersection_update(_records.candidate_poststate(record)[1])
    if not changed:
        return
    pages = sorted(
        (
            page
            for page in _host.all_releases(destination)
            if page.immutable and page.tag in changed
        ),
        key=lambda page: (page.created_at, page.identifier),
    )
    if pages:
        raise PubanonError(
            'published tags have immutable release pages',
            fact=', '.join(escape(page.tag) for page in pages)
            + '\nGitHub refuses to move or delete these tags.',
            recovery=(
                'keep the published history, or discard this replacement with pubanon discard'
            ),
        )


def _replacement_review(
    ctx: PublishContext, destination: Destination, page: _releases.PagePlan
) -> str:
    """Summarize the replacement scope before its single approval question."""
    record = ctx.record
    if record.replaces is None or record.prestate_main is None:
        raise PubanonError('replacement snapshot is incomplete')
    _, after_tags = _records.candidate_poststate(record)
    output('Replace published snapshot', kind='heading')
    rows = [
        (
            'Repository',
            f'{escape(destination.owner)}/{escape(destination.repo)}',
        ),
        ('Visibility', escape(destination.visibility)),
    ]
    tags = sorted(tag for tag, oid in record.prestate_tags.items() if oid == record.replaces)
    rows.append(
        (
            'Version',
            escape(
                ', '.join(tags)
                if record.replace_scope != 'all' and tags
                else record.tag_intent or 'untagged'
            ),
        )
    )
    rows.append(_reports.replacement_scope_row(ctx.paths, ctx.project.name, record))
    rows.append(
        ('Commit', f'{display_commit(record.replaces)} -> {display_commit(record.commit)}')
    )
    updated = sorted(
        tag for tag, oid in after_tags.items() if record.prestate_tags.get(tag) != oid
    )
    rows.append(('Updates', escape(', '.join(['main', *updated]))))
    moved = [tag for tag in updated if tag in record.prestate_tags]
    if moved:
        rows.append(('Moved tags', escape(', '.join(moved))))
    removed = sorted(record.prestate_tags.keys() - after_tags.keys())
    if removed:
        rows.append(('Removed tags', style(escape(', '.join(removed)), 'warning')))
    if record.replayed:
        rows.append(('Later snapshots', f'{len(record.replayed)} replayed'))
    rows.extend(
        ('Replayed commit', f'{display_commit(entry.old)} -> {display_commit(entry.new)}')
        for entry in record.replayed
    )
    fields(rows)
    _releases.show_page_plan(page)
    output()
    output(
        'warning: This changes branches and tags; old commits and GitHub activity, '
        'Actions logs, and artifacts '
        'may remain.',
        kind='warning',
    )
    pages = 'Other GitHub Releases' if page.action in {'create', 'update'} else 'GitHub Releases'
    output(
        f'warning: Existing clones may retain old history. {pages} and uploaded packages '
        'are unchanged.',
        kind='warning',
    )
    if destination.visibility == 'public':
        output('warning: Public forks and caches may also retain the old commits.', kind='warning')
    suffix = _PAGE_QUESTIONS.get(page.action, '')
    return f'Publish this replacement{suffix}?'


def _publication_review_question(
    ctx: PublishContext,
    destination: Destination,
    page: _releases.PagePlan,
    proof: _verification.ObjectProof,
    withdrawal: _WithdrawalReview | None,
) -> str:
    """Present the selected publication operation and return its confirmation."""
    report, count = _reports.publication_report(ctx.paths, proof, ctx.project)
    if withdrawal is not None:
        question = _withdraw.show_withdrawal_review(
            ctx.record, withdrawal.line, withdrawal.pages, page, ctx.project.package
        )
    elif ctx.record.replaces is not None:
        question = _replacement_review(ctx, destination, page)
    else:
        target = f'{escape(destination.owner)}/{escape(destination.repo)}'
        what = escape(ctx.record.tag_intent or 'untagged snapshot')
        heading(f'Publish {what}')
        changes = 'first release' if ctx.record.prestate_main is None else 'since last release'
        fields(
            [
                ('Destination', f'{target} ({escape(destination.visibility)})'),
                ('Changes', f'{changes}, {count} file{"s" if count != 1 else ""}'),
                ('Checked', 'content, identity, and destination'),
            ]
        )
        _releases.show_page_plan(page)
        suffix = _PAGE_QUESTIONS.get(page.action, '')
        question = f'Publish {what} to {target}{suffix}?'
    if ctx.project.settings is not None:
        output(field('Description', escape(ctx.project.settings.description) or '(empty)'))
    if verbose_enabled():
        output(report)
    else:
        warning = _reports.credential_warning(ctx.paths, ctx.project.name, ctx.record)
        if warning:
            output(warning)
    if ctx.record.prestate_main is None and ctx.project.publication_route == 'direct':
        output(
            'warning: GitHub keeps a record of this upload even if you later replace '
            'published history.',
            kind='warning',
        )
    return question


def _report_not_pushed(push_error: PubanonError | None, escaped_drift: str | None) -> None:
    """Report read-back facts after restoring the retained snapshot."""
    drift_fact = None if escaped_drift is None else f'unrelated remote drift: {escaped_drift}'
    if push_error is None:
        if drift_fact is not None:
            output(drift_fact, kind='warning')
        return
    facts = [push_error.fact] if push_error.fact else []
    facts.append(_SAVED_REFS_FACT)
    if drift_fact is None:
        push_error.recovery = 'fix the cause shown above, then run pubanon publish'
    else:
        facts.append(drift_fact)
        push_error.recovery = 'pubanon repo verify'
    push_error.fact = '\n'.join(facts)
    raise push_error


def _require_final_push_ci(destination: Destination) -> None:
    """Refuse a final repository that disables push-triggered CI."""
    value = _host.repository_variable((destination.owner, destination.repo), RUN_ON_PUSH_VARIABLE)
    if value is not None and value.casefold() == 'false':
        raise PubanonError(
            'the final repository turns off push CI',
            fact='CI_RUN_ON_PUSH is false in the final repository.',
            recovery='delete CI_RUN_ON_PUSH from the final repository on GitHub, '
            'then rerun pubanon publish',
        )


def _require_stage_ci(ctx: PublishContext, tip: str) -> None:
    """Require fresh successful CI evidence for the verified staging tip."""
    destination, stage = _stage.verify_staged_target(ctx.paths, ctx.global_config, ctx.project)
    if stage.commit != tip:
        raise PubanonError(
            'staging evidence does not cover the retained snapshot',
            expected=escape(tip),
            actual=escape(stage.commit),
            recovery='pubanon stage push',
        )
    ci = ci_acceptance(
        (destination.owner, destination.repo),
        tip,
        workflow=ctx.project.ci_workflow,
        required=ctx.project.required_checks,
        event='workflow_dispatch',
    )
    if (evidence := ci.evidence) is not None:
        if not ci.accepted:
            raise PubanonError(
                'the latest staging CI run is not acceptable',
                fact=evidence_facts(evidence),
                recovery=evidence_recovery(evidence, staged=True, retry='pubanon stage watch'),
            )
        detail(field('Verified staged commit', escape(stage.commit)))
        detail(field('Accepted CI run', evidence_facts(evidence)))
        return
    if unresolved := ci.failing:
        raise PubanonError(
            'required staging checks are not acceptable',
            fact=', '.join(
                f'{escape(verdict.name)}: {display_check_result(verdict)}'
                for verdict in unresolved
            ),
            recovery=_host.check_recovery(unresolved, retry='pubanon stage watch'),
        )
    detail(field('Verified staged commit', escape(stage.commit)))
    if ci.checks:
        detail('Required staging checks passed.')
        for verdict in ci.checks:
            detail(field(escape(verdict.name), display_check_result(verdict)))
    else:
        output('No required staging checks configured.', kind='note')


def _review_publication(
    ctx: PublishContext,
    destination: Destination,
    page: _releases.PagePlan,
    withdrawal: _WithdrawalReview | None = None,
) -> None:
    """Verify and review one candidate before attempting a push."""
    main, tags = published_refs(ctx.paths, ctx.project.name)
    if main is not None:
        commits = _audit.published_commits(ctx.paths, ctx.project.name, new=main)
        rules = current_rules(ctx.paths, ctx.global_config, ctx.project)
        audit = _audit.audit_history(
            ctx.paths,
            ctx.project.name,
            commits,
            tags,
            rules,
            ctx.global_config.identity,
            tip=main,
        )

        # Replacement identity is proved over its complete poststate before host work.
        if audit.identity_problems and ctx.record.replaces is None:
            raise PubanonError(
                'published history has identity problems',
                fact=escape(', '.join(audit.identity_problems)),
                recovery=(
                    'pubanon audit shows the problems; to replace published history under the '
                    'current identity: pubanon discard, then pubanon prepare --replace all'
                ),
            )
        _acknowledge_exposure(ctx, audit, (commits, tags))
    # Re-prove objects: the record was rewritten and prompts ran since _verify_for_publish.
    proof = _verification.prove_objects(ctx.paths, ctx.project.name, ctx.record)
    question = _publication_review_question(ctx, destination, page, proof, withdrawal)
    inspection = _verification.materialize_inspect(ctx.paths, ctx.project.name, proof)
    if verbose_enabled():
        output(field('Review copy', display_path(inspection)))
    if not ctx.yes and not (
        confirm(question, default=False) if withdrawal is not None else confirm(question)
    ):
        raise PublicationCanceled(
            'Canceled. Nothing was published.',
            fact='The prepared snapshot is kept.',
            recovery='pubanon publish',
        )


def _save_publication_state(
    ctx: PublishContext, record: CandidateRecord, *, cancellation_fact: str
) -> None:
    """Preserve known host facts if interrupted around an atomic record write."""
    try:
        save_candidate(ctx.paths, ctx.project.name, record)
    except (OperationCanceled, KeyboardInterrupt) as error:
        recovery = _persisted_publish_command(ctx)
        raise _publication_cancelled(
            error,
            headline='Canceled. Nothing was published.',
            diagnostic_kind='warning',
            fact=cancellation_fact,
            recovery=recovery,
        ) from None


def _restore_retained_state(
    ctx: PublishContext, push_error: PubanonError | None, drift: str | None
) -> None:
    """Restore the candidate and keep the push refusal if the atomic write fails."""
    try:
        _save_publication_state(
            ctx,
            replace(ctx.record, state=STATE_RETAINED),
            cancellation_fact='The repository still points to the previous published snapshot.',
        )
    except (OSError, PubanonError) as error:
        failure = error if isinstance(error, PubanonError) else PubanonError(str(error))
        observation = _SAVED_REFS_FACT
        if drift is not None:
            observation += f'\nunrelated remote drift: {drift}'
        _add_settlement_facts(failure, push_error, observation)
        if not isinstance(error, OperationCanceled):
            try:
                retry = _persisted_publish_command(ctx)
            except PubanonError as unreadable:
                failure.fact = f'{failure.fact}\n{unreadable}'
                retry = 'pubanon status'
            if retry == 'pubanon publish' and drift is not None:
                retry = 'pubanon repo verify'
            failure.recovery = f'repair the private state write failure, then run {retry}'
        raise failure from None


def _sync_args(
    local_main: str,
    missing_tags: dict[str, str],
    remote_main: str | None,
) -> list[str]:
    """Build exact synchronization leases and refspecs."""
    args = ['--atomic', f'--force-with-lease=refs/heads/main:{remote_main or ""}']
    args.extend(f'--force-with-lease=refs/tags/{tag}:' for tag in sorted(missing_tags))
    args.append('--no-follow-tags')
    args.append(f'{local_main}:refs/heads/main')
    args.extend(f'{missing_tags[tag]}:refs/tags/{tag}' for tag in sorted(missing_tags))
    return args


def _sync_description(ctx: PublishContext, destination: Destination) -> None:
    """Apply the reviewed description while retaining retryable snapshot state."""
    settings = ctx.project.settings
    if settings is None:
        raise PubanonError('repository settings are missing')
    fact = (
        'No code was pushed. The repository description may have changed. '
        'The prepared snapshot is kept.'
    )
    try:
        changed = _host.sync_repository_description(destination, settings.description)
    except (OperationCanceled, KeyboardInterrupt) as error:
        raise _publication_cancelled(
            error,
            headline='Canceled while updating the repository description.',
            diagnostic_kind='warning',
            fact=fact,
            recovery='pubanon publish',
        ) from None
    except (OSError, PubanonError) as error:
        reason = error.render() if isinstance(error, PubanonError) else str(error)
        raise PubanonError(
            'repository description could not be synchronized',
            fact=f'{fact}\n{reason}',
            recovery='Correct the reported problem, then rerun pubanon publish.',
        ) from error
    if changed:
        output('Updated repository description.')


def _unrelated_drift(record: CandidateRecord, remote: RemoteRefs) -> str | None:
    """Render remote facts outside the managed projection."""
    unexpected_tags = {
        tag: oid
        for tag, oid in remote.tags.items()
        if tag not in _changed_tags(record) and record.prestate_tags.get(tag) != oid
    }
    missing_tags = {
        tag: oid
        for tag, oid in record.prestate_tags.items()
        if tag not in _changed_tags(record) and tag not in remote.tags
    }
    parts: list[str] = []
    if remote.branches:
        parts.append('branches: ' + ', '.join(f'{name}={oid}' for name, oid in remote.branches))
    if unexpected_tags:
        parts.append(
            'unexpected tags: '
            + ', '.join(f'{tag}={oid}' for tag, oid in sorted(unexpected_tags.items()))
        )
    if missing_tags:
        parts.append('missing tags: ' + ', '.join(sorted(missing_tags)))
    return '; '.join(parts) or None


def _classify_settlement(
    ctx: PublishContext, remote: RemoteRefs, push_error: PubanonError | None
) -> tuple[str, str | None]:
    """Classify the observed refs using durable landing evidence and describe any drift."""
    outcome = _managed_outcome(ctx.record, remote)
    drift = _unrelated_drift(ctx.record, remote)
    if outcome == 'pushed':
        return outcome, drift
    try:
        confirmed = _verification.confirmed_publication(ctx.paths, ctx.project.name, ctx.record)
    except (PubanonError, KeyboardInterrupt) as error:
        if isinstance(error, (OperationCanceled, KeyboardInterrupt)):
            failure = _outcome_unknown_cancelled(error)
        else:
            failure = error
            failure.recovery = (
                'repair the unreadable publication evidence, then run pubanon publish --resolve'
            )
        observation = (
            _SAVED_REFS_FACT
            if outcome == 'not-pushed'
            else f'Observed repository refs: {escape(_host.remote_refs_text(remote))}'
        )
        _add_settlement_facts(failure, push_error, observation)
        raise failure from None
    if confirmed:
        outcome = 'pushed'
        drift = (
            'current host refs differ from the confirmed published snapshot: '
            + _host.remote_refs_text(remote)
        )
    return outcome, drift


def _verify_publication_route(ctx: PublishContext) -> None:
    """Require a matching staged tip and its CI evidence only on the staged route."""
    if ctx.project.publication_route == 'direct':
        return
    tip = _records.candidate_tip(ctx.record)
    stage = _stage.load_stage(ctx.paths, ctx.project.name)
    if stage is not None and stage.commit != tip:
        raise PubanonError(
            'staging evidence does not cover the retained snapshot',
            expected=escape(tip),
            actual=escape(stage.commit),
            recovery='pubanon stage push',
        )
    _require_stage_ci(ctx, tip)


def _confirm_publication(
    ctx: PublishContext,
    destination: Destination,
    withdrawal: _WithdrawalReview | None,
) -> tuple[PublishContext, _releases.PagePlan]:
    """Freeze the page plan, preserve the source and confirm the complete operation."""
    page = _releases.plan_publication_page(
        ctx.paths, ctx.global_config, ctx.project, ctx.record, ctx.release_page
    )
    if withdrawal is None:
        _verify_publication_route(ctx)
    ctx = _preserve_source(ctx)
    ctx = _preserve_replayed_sources(ctx)
    _history.preserve_previous_tip(ctx.paths, ctx.project.name, ctx.record)
    _review_publication(ctx, destination, page, withdrawal)
    if withdrawal is not None:
        _verify_publication_route(ctx)
    elif ctx.project.ci_workflow and ctx.project.publication_route != 'direct':
        _require_stage_ci(ctx, _records.candidate_tip(ctx.record))
    if not ctx.yes:
        _host.verify_destination(ctx.paths, ctx.global_config, ctx.project)
    return ctx, page


def _verify_source(ctx: PublishContext) -> None:
    """Re-prove source safety, pinned existence, and selector intent."""
    check_source_safety(ctx.project.source_path)
    result = run_git(
        ['rev-parse', '--verify', f'{ctx.record.pinned.commit}^{{commit}}'],
        cwd=ctx.project.source_path,
        check=False,
    )
    if result.returncode != 0 or result.stdout != f'{ctx.record.pinned.commit}\n'.encode():
        raise PubanonError('pinned source commit no longer exists')
    if ctx.record.pinned.selector_kind == 'explicit':
        return
    selector_name = ctx.record.pinned.selector_name
    selector_oid = ctx.record.pinned.selector_oid
    if selector_name is None or selector_oid is None:
        raise PubanonError('snapshot selector intent is invalid')
    drift = _classify_ref_drift(ctx, selector_name, selector_oid)
    if drift is None:
        return
    if ctx.yes:
        raise PubanonError(
            '--yes cannot approve publishing after the selected source changed',
            recovery='rerun pubanon publish in an interactive terminal without --yes',
        )
    message = (
        'Warning: source tag has changed; it still selects the prepared source commit.'
        if drift[0] == 'changed ref object with unchanged commit'
        else 'Warning: source has changed since snapshot was prepared.'
    )
    output(message, kind='warning')


def _verify_sync_prefix(
    ctx: SyncContext,
    local_main: str,
    local_tags: dict[str, str],
    remote: RemoteRefs,
) -> None:
    """Prove the host is empty or a strict prefix of local history."""
    store = store_path(ctx.paths, ctx.project.name)
    if remote.main is not None:
        exists = run_git(
            ['--git-dir', str(store.absolute()), 'cat-file', '-e', f'{remote.main}^{{commit}}'],
            cwd=store,
            check=False,
        )
        if exists.returncode != 0:
            raise PubanonError(
                'host main diverges from local published history',
                expected=escape(local_main),
                actual=escape(remote.main),
                recovery='pubanon repo verify',
            )
        ancestry = run_git(
            [
                '--git-dir',
                str(store.absolute()),
                'merge-base',
                '--is-ancestor',
                remote.main,
                local_main,
            ],
            cwd=store,
            check=False,
        )
        if ancestry.returncode == 1:
            raise PubanonError(
                'host main diverges from local published history',
                expected=escape(local_main),
                actual=escape(remote.main),
                recovery='pubanon repo verify',
            )
        if ancestry.returncode != 0:
            raise PubanonError(
                'cannot classify host main ancestry',
                fact=git_failure_fact(ancestry),
                expected=escape(local_main),
                actual=escape(remote.main),
                recovery='pubanon repo verify',
            )
    for tag, remote_oid in sorted(remote.tags.items()):
        local_oid = local_tags.get(tag)
        if local_oid != remote_oid:
            raise PubanonError(
                'remote tag does not match local published history',
                fact=f'tag: {escape(tag)}',
                expected=escape(local_oid or 'absent'),
                actual=escape(remote_oid),
                recovery='pubanon repo verify',
            )


def _withdrawal_entry(
    record: CandidateRecord, line: _withdrawal.Withdrawal
) -> _withdrawals.WithdrawalEntry:
    """Use the recorded destination even when configuration changes before resolution."""
    destination = record.destination
    return _withdrawals.WithdrawalEntry(
        destination.owner, destination.repo, record.commit, line.kept, line.withdrawn
    )


def _prepare_withdrawal_review(ctx: PublishContext, destination: Destination) -> _WithdrawalReview:
    """Validate the prospective history entry and route before selecting any pages."""
    line = _derive_withdrawal(ctx)
    _withdrawals.check_withdrawal_entry(
        ctx.paths, ctx.project.name, _withdrawal_entry(ctx.record, line)
    )
    _verify_publication_route(ctx)
    pages = _withdraw.select_withdrawn_pages(destination, line.withdrawn_tags)
    outcomes = tuple(_withdraw.PageOutcome(page.tag, page.identifier, 'pending') for page in pages)
    return _WithdrawalReview(line, pages, outcomes)


def _settle(
    ctx: PublishContext,
    remote: RemoteRefs,
    push_error: PubanonError | None,
) -> str:
    """Apply one classified managed outcome to local candidate state."""
    try:
        outcome, drift = _classify_settlement(ctx, remote, push_error)
    except KeyboardInterrupt as error:
        raise _outcome_unknown_cancelled(error) from None
    escaped_drift = None if drift is None else escape(drift)
    if outcome == 'pushed':
        if ctx.record.source_bookmark is None:
            raise PubanonError('confirmed snapshot source bookmark is missing')
        try:
            _history.record_publication(ctx.paths, ctx.project, ctx.record)
            if ctx.record.replace_scope == 'withdraw':
                line = _derive_withdrawal(ctx)
                _withdrawals.record_withdrawal(
                    ctx.paths, ctx.project.name, _withdrawal_entry(ctx.record, line)
                )
            _finalize(ctx)
            _refresh_source_tags(ctx)
        except (OSError, PubanonError, KeyboardInterrupt) as error:
            failure = (
                error
                if isinstance(error, PubanonError)
                else OperationCanceled('Local finalization is incomplete.')
                if isinstance(error, KeyboardInterrupt)
                else PubanonError(str(error))
            )
            landed = (
                f'Published and verified commit {escape(ctx.record.commit)} '
                'on the host repository.'
            )
            failure.fact = f'{landed}\n{failure.fact}' if failure.fact else landed
            if (
                isinstance(failure, OperationCanceled)
                and not _records.candidate_path(ctx.paths, ctx.project.name).exists()
            ):
                failure.diagnostic_kind = 'success'
                failure.args = ('Publication and local finalization completed.',)
                failure.recovery = 'pubanon status --remote; do not publish a new snapshot'
                raise failure from None
            if isinstance(failure, OperationCanceled):
                failure.diagnostic_kind = 'error'
            failure.args = (
                'Local finalization is incomplete.'
                if isinstance(failure, OperationCanceled)
                else f'Local finalization is incomplete: {failure}',
            )
            failure.recovery = (
                'Do not publish a new snapshot to resolve this error. '
                'Run pubanon publish --resolve to reconcile local state.'
            )
            raise failure from None
        if escaped_drift is not None:
            raise PubanonError(
                'snapshot landed and must not be retried; '
                'unrelated remote drift blocks later publication until resolved',
                fact=escaped_drift,
                recovery='pubanon repo verify',
            )
        return outcome
    if outcome == 'not-pushed':
        _restore_retained_state(ctx, push_error, escaped_drift)
        _report_not_pushed(push_error, escaped_drift)
        return outcome
    managed_tags = _changed_tags(ctx.record)
    pushed = _expected_pushed(ctx.record)
    pushed_tags = {tag: pushed.tags[tag] for tag in managed_tags if tag in pushed.tags}
    actual_tags = {tag: remote.tags[tag] for tag in managed_tags if tag in remote.tags}
    raise PubanonError(
        'publication outcome is indeterminate',
        expected=(
            'before: '
            + escape(
                _host.remote_refs_text(
                    RemoteRefs(
                        ctx.record.prestate_main,
                        {
                            tag: ctx.record.prestate_tags[tag]
                            for tag in managed_tags
                            if tag in ctx.record.prestate_tags
                        },
                    )
                )
            )
            + '; after push: '
            + escape(_host.remote_refs_text(RemoteRefs(pushed.main, pushed_tags)))
        ),
        actual=escape(_host.remote_refs_text(RemoteRefs(remote.main, actual_tags))),
        fact=(None if escaped_drift is None else f'unrelated remote drift: {escaped_drift}'),
        recovery=(
            'pubanon publish --resolve once the remote settles, or pubanon discard '
            '--force to abandon the evidence; force discard abandons the ability to '
            'determine whether the push landed'
        ),
    ) from push_error


def _push_candidate(ctx: PublishContext, destination: Destination) -> None:
    """Push one verified candidate with unknown-outcome protection."""
    unknown = replace(ctx.record, state=STATE_UNKNOWN_OUTCOME)
    try:
        _save_publication_state(
            ctx, unknown, cancellation_fact='No push was attempted; prepared snapshot is retained.'
        )
    except (OSError, PubanonError) as error:
        if isinstance(error, OperationCanceled):
            raise
        retry = _persisted_publish_command(ctx)
        raise PubanonError(
            'Nothing was published; snapshot state could not be saved',
            fact=f'Source repository: {escape(path_text(ctx.project.source_path))}\n{error}',
            recovery=f'Restore private state write access, then run {retry}. '
            'The prepared snapshot and source bookmark are retained.',
        ) from error
    ctx = replace(ctx, record=unknown)
    push_error = None
    try:
        _host.push(
            destination,
            store_path(ctx.paths, ctx.project.name),
            _push_args(ctx.record),
        )
    except (OperationCanceled, KeyboardInterrupt) as error:
        raise _outcome_unknown_cancelled(error) from None
    except PubanonError as error:
        push_error = error
    try:
        remote = _host.ls_remote(destination, ctx.paths, ctx.project.name)
    except (OperationCanceled, KeyboardInterrupt) as error:
        raise _outcome_unknown_cancelled(error) from None
    except PubanonError as read_error:
        facts = [read_error.render()]
        if push_error is not None:
            facts.insert(0, push_error.render())
        raise PubanonError(
            'the outcome of the last publication is unknown',
            fact='; '.join(facts),
            recovery='pubanon publish --resolve',
        ) from read_error
    if _settle(ctx, remote, push_error) == 'not-pushed':
        raise PubanonError(
            'The repository still points to the previous published snapshot; '
            'the prepared snapshot is available',
            recovery='rerun pubanon publish',
        )


def _withdrawal_stop_fact(fact: str, withdrawal: _WithdrawalReview | None) -> str:
    """Report the approved pages' current outcomes before any push attempt."""
    outcomes = (
        'No release pages were approved or deleted.'
        if withdrawal is None
        else _withdraw.page_outcome_text(withdrawal.outcomes)
    )
    return '\n'.join(filter(None, (fact, 'No push was attempted.', outcomes)))


def empty_destination_fact(owner: str, repo: str) -> str:
    """Explain an empty final repository that already has saved published history."""
    return (
        f'{escape(f"{owner}/{repo}")} has no branches or tags, but pubanon has already '
        'published to it. This happens when the repository is deleted and recreated.'
    )


def _verify_remote(record: CandidateRecord, remote: RemoteRefs) -> None:
    """Require the closed remote universe to equal recorded prestate."""
    if (
        record.replaces is None
        and record.tag_intent is not None
        and record.tag_intent in remote.tags
    ):
        raise PubanonError('intended tag already exists on the destination')
    expected = RemoteRefs(record.prestate_main, record.prestate_tags)
    if remote != expected and remote == RemoteRefs(None, {}):
        destination = record.destination
        if record.replaces is None:
            raise PubanonError(
                'the final repository is empty',
                fact=empty_destination_fact(destination.owner, destination.repo),
                recovery='pubanon repo restore --to remote, then rerun pubanon publish',
            )
        raise PubanonError(
            'the final repository is empty',
            fact='This snapshot corrects published history that '
            f'{escape(f"{destination.owner}/{destination.repo}")} no longer has. This happens '
            'when the repository is deleted and recreated before the correction is published.',
            recovery='pubanon repo restore --to remote, then rerun pubanon publish\n'
            + CORRECTION_RESTORE_NOTE,
        )
    if remote != expected:
        raise PubanonError(
            'the final repository does not match what this snapshot expects',
            expected=escape(_host.remote_refs_text(expected)),
            actual=escape(_host.remote_refs_text(remote)),
            recovery='pubanon status --remote, then see "Accepting an outside fix" in the '
            'operator guide',
        )


def _delete_approved_pages(
    ctx: PublishContext, dest: Destination, withdrawal: _WithdrawalReview
) -> _WithdrawalReview:
    """Sync the description and recheck refs, rules and pages before deleting anything."""
    with _withdraw.before_withdrawal_push(withdrawal.outcomes):
        _sync_description(ctx, dest)
        _withdraw.require_local_published_refs(ctx.paths, ctx.project.name, ctx.record)
        _verify_remote(ctx.record, _host.ls_remote(dest, ctx.paths, ctx.project.name))
    tags = withdrawal.line.withdrawn_tags
    _withdraw.recheck_before_deletion(dest, withdrawal.pages, tags, withdrawal.outcomes)
    outcomes = _withdraw.delete_withdrawn_pages(dest, withdrawal.pages, tags)
    return replace(withdrawal, outcomes=outcomes)


def _verify_for_publish(ctx: PublishContext) -> Destination:
    """Re-prove the closed publication verification list in order."""
    _withdrawals.refuse_withdrawn_candidate(ctx.paths, ctx.project.name, ctx.record)
    if _records.load_rewrite(ctx.paths, ctx.project.name) is not None:
        raise PubanonError(
            'rewrite completion is pending',
            recovery=project_command(
                ctx.project.name, 'prepare', f'--project={ctx.project.name}', '--continue'
            ),
        )
    verify_retained_candidate(
        ctx.paths, ctx.global_config, ctx.project, ctx.record, env=os.environ
    )
    if ctx.record.replace_scope == 'withdraw':
        _withdraw.require_local_published_refs(ctx.paths, ctx.project.name, ctx.record)
    _lifecycle.gate_host_fields(ctx.paths, ctx.global_config, ctx.project)
    _verify_source(ctx)
    destination = _host.verify_destination(ctx.paths, ctx.global_config, ctx.project)
    if ctx.project.ci_workflow:
        _require_final_push_ci(destination)
    recorded = _releases.recorded_destination(ctx.record)
    if destination != recorded:
        raise PubanonError('verified destination does not match the snapshot record')
    remote = _host.ls_remote(destination, ctx.paths, ctx.project.name)
    _verify_remote(ctx.record, remote)
    _refuse_immutable_tag_changes(destination, ctx.record)
    return destination


def publication_next_action(project: ProjectConfig, record: CandidateRecord | None = None) -> str:
    """Choose the next configured observation or lifecycle step after publication.

    Args:
        project: Project with the visibility, CI and package settings used to
            choose the next step.
        record: Published snapshot, or `None` to choose without a version. A
            replacement must include its completed tip and tag mapping.

    Returns:
        The suggested command, or an empty string when no step remains.
    """
    version = None
    if record is not None and record.replaces is None and record.tag_intent:
        version = _changelog.version_from_tag(record.tag_intent)
    elif record is not None and record.replaces is not None:
        tip, tags = _records.candidate_poststate(record)
        current = tuple(
            parsed
            for tag, oid in tags.items()
            if oid == tip and (parsed := _changelog.version_from_tag(tag)) is not None
        )
        if current:
            version = max(current, key=_changelog.version_key)
    return _watch.next_after_publication(project, version=version)


def report_source_preservation(
    paths: Paths, project: str, commit: str, *, source_tags: bool = False
) -> None:
    """Report recorded source preservation and current local availability.

    Missing provenance or unavailable recovery produces a warning.

    Args:
        paths: Local publication data locations.
        project: Registered project name.
        commit: Full published commit ID.
        source_tags: Whether local source tags are enabled. Only when disabled
            does the report state that tags were unchanged.

    Raises:
        PubanonError: The saved publication record is unreadable or invalid.
    """
    record = _records.load_publication(paths, project, commit)
    bookmark = None if record is None else record.source_bookmark
    source = None
    if record is not None:
        source = _records.publication_source(record)
    if record is None or bookmark is None or source is None:
        output(
            'Original source recovery is unavailable; no verified source bookmark was recorded.',
            kind='warning',
        )
    else:
        recovery = _source.source_recovery(bookmark, source)
        if recovery.status != 'protected':
            output(
                f'Source recovery: {recovery.status}; {escape(recovery.reason or "")}',
                kind='warning',
            )
        else:
            output('A private bookmark in your source repository keeps the original commit.')
            detail_fields([('Source bookmark', escape(bookmark.refname))])
    if source_tags:
        detail('Source branches, HEAD, index, and files were not changed.')
    else:
        detail('Source branches, tags, HEAD, index, and files were not changed.')


def _report_publication(ctx: PublishContext, withdrawal: _WithdrawalReview | None = None) -> None:
    """Describe completed publication and private preservation."""
    recorded = ctx.record.destination
    what = _reports.snapshot_tags(ctx.record) or 'untagged snapshot'
    output(
        f'Published {what} to {escape(recorded.owner)}/{escape(recorded.repo)} '
        f'({escape(recorded.visibility)}).',
        kind='success',
    )
    publication = _records.load_publication(ctx.paths, ctx.project.name, ctx.record.commit)
    if publication is not None:
        detail_fields([('Published', display_time(publication.confirmed_at))])
    if withdrawal is not None:
        kept, withdrawn = _withdraw.history_labels(withdrawal.line)
        fields(
            [
                ('Kept', kept),
                ('Withdrawn', withdrawn),
                ('New', f'{what} ({ctx.record.commit[:7]})'),
                ('Deleted pages', _withdraw.page_outcome_text(withdrawal.outcomes) or 'none'),
            ]
        )
    elif ctx.record.replaces is None:
        detail_fields([('Snapshot commit', ctx.record.commit)])
    else:
        corrected = sorted(
            tag for tag, oid in ctx.record.prestate_tags.items() if oid == ctx.record.replaces
        )
        label = ', '.join(escape(tag) for tag in corrected) or ctx.record.replaces[:12]
        rows = [('Corrected snapshot', f'{label} ({ctx.record.replaces[:12]})')]
        tip = _records.candidate_tip(ctx.record)
        if tip != ctx.record.commit:
            rows.append(
                (
                    'Correction commit',
                    display_commit(ctx.record.commit),
                )
            )
        if ctx.record.replayed:
            rows.append(('Replayed snapshots', str(len(ctx.record.replayed))))
        before = ctx.record.prestate_tags
        _, after = _records.candidate_poststate(ctx.record)
        moved = sorted(tag for tag in before.keys() & after.keys() if before[tag] != after[tag])
        for title, tags in (
            ('Created tags', sorted(after.keys() - before.keys())),
            ('Moved tags', moved),
            ('Removed tags', sorted(before.keys() - after.keys())),
        ):
            if tags:
                rows.append((title, escape(', '.join(tags))))
        rows.append(('Snapshot commit', display_commit(tip)))
        fields(rows)
    report_source_preservation(
        ctx.paths, ctx.project.name, ctx.record.commit, source_tags=ctx.project.source_tags
    )


def _complete_publication(
    ctx: PublishContext, page: _releases.PagePlan, withdrawal: _WithdrawalReview | None
) -> None:
    """Report the settled publication and complete its approved release page."""
    try:
        _report_publication(ctx, withdrawal)
    except (OperationCanceled, KeyboardInterrupt) as error:
        raise _publication_cancelled(
            error,
            headline='Publication and local finalization completed.',
            diagnostic_kind='success',
            fact=(
                f'Published and verified commit {escape(ctx.record.commit)} '
                'on the host repository.'
            ),
            recovery='pubanon status --remote; do not publish a new snapshot',
        ) from None

    outcome = _releases.complete_publication_page(ctx.paths, ctx.global_config, ctx.project, page)
    if outcome.url is not None:
        _releases.show_page_outcome(ctx.project, outcome)
    else:
        _releases.show_page_plan(page, published=True)
    output()
    next_step(publication_next_action(ctx.project, ctx.record))


def publish(
    ctx: PublishContext, *, load_page_request: Callable[[], _releases.PageRequest] | None = None
) -> None:
    """Verify, confirm, and publish one retained candidate.

    Hold the project lock throughout. Before the atomic push of main and any
    tags, publication can update the repository description or, for a
    withdrawal, delete approved release pages. Those changes persist even if
    the push fails. Cancellation before the push retains the candidate and can
    leave provisional source bookmarks.

    Read the host to determine the push outcome. An unknown outcome retains
    evidence for `resolve`. Confirmed publication updates local published refs
    and removes the candidate record, preserving inspection copies. Creating a
    release page or updating its notes can fail independently after that.

    Args:
        ctx: Publication facts and selected confirmation mode.
        load_page_request: Read page options and notes for this invocation once
            after checking the outcome and approval mode. When omitted, use the
            page request already in the context.

    Raises:
        OperationCanceled: Publication is cancelled with the recovery state
            described above.
        PubanonError: Verification, confirmation, host changes, the push, local
            finalization, or page work fails. Publication may already have
            landed. Follow the reported recovery action before retrying.
    """
    ctx = _publication_inputs(ctx, load_page_request)
    withdrawal = None
    try:
        destination = _verify_for_publish(ctx)
        if ctx.record.replace_scope == 'withdraw':
            withdrawal = _prepare_withdrawal_review(ctx, destination)
            _withdraw.require_no_blocking_rules(destination)
        ctx, page = _confirm_publication(ctx, destination, withdrawal)
    except (OperationCanceled, KeyboardInterrupt) as error:
        fact = 'The prepared snapshot is kept.'
        if withdrawal is not None:
            fact = _withdrawal_stop_fact(fact, withdrawal)
        raise PublicationCanceled(
            'Canceled. Nothing was published.',
            fact=fact,
            recovery='pubanon publish',
        ) from error
    except (OSError, PubanonError) as error:
        failure = error if isinstance(error, PubanonError) else PubanonError(str(error))
        if ctx.record.replace_scope == 'withdraw':
            retained = _withdrawal_stop_fact(
                'Snapshot recovery information and any source bookmark are retained. '
                f'Source repository: {escape(path_text(ctx.project.source_path))}',
                withdrawal,
            )
        else:
            retained = (
                'Nothing was published. No push was attempted; snapshot recovery information and '
                'any source bookmark are retained. '
                f'Source repository: {escape(path_text(ctx.project.source_path))}'
            )
        failure.fact = f'{retained}\n{failure.fact}' if failure.fact else retained
        if failure.recovery is None:
            failure.recovery = 'Correct the reported problem, then retry pubanon publish.'
        raise failure from None
    if withdrawal is None:
        _sync_description(ctx, destination)
    else:
        withdrawal = _delete_approved_pages(ctx, destination, withdrawal)
    try:
        _push_candidate(ctx, destination)
        _complete_publication(ctx, page, withdrawal)
    except PubanonError as error:
        if withdrawal is not None:
            outcomes = _withdraw.page_outcome_text(withdrawal.outcomes)
            error.fact = '\n'.join(filter(None, (error.fact, outcomes))) or None
        raise


def resolve(ctx: PublishContext) -> str:
    """Resolve one candidate whose remote push outcome is unknown.

    Read the recorded destination without pushing. Confirmed publication
    finalizes local published refs and removes the candidate record, preserving
    inspection copies. A confirmed unsent outcome returns the candidate to
    retained state.

    The caller must hold the project lock for the complete operation.
    Cancellation attempts no new push but may occur after local finalization;
    follow the reported recovery action before retrying.

    Args:
        ctx: Publication facts loaded from the retained candidate. Recorded
            destination facts govern resolution even if configuration changed.

    Returns:
        `published` after local finalization, or `not-sent` after restoring
        retained state.

    Raises:
        OperationCanceled: Outcome resolution is cancelled; local finalization
            may already be complete.
        PubanonError: The candidate is not unresolved, destination verification
            or observation fails, the outcome is indeterminate, or local
            finalization fails. Confirmed publication with unrelated remote
            drift is finalized before a refusal explains that it must not be
            retried.
    """
    if ctx.record.state != STATE_UNKNOWN_OUTCOME:
        raise PubanonError('snapshot does not have an unknown publish outcome')
    try:
        recorded = _releases.recorded_destination(ctx.record)
        destination = _host.verify_recorded_destination(recorded)
        remote = _host.ls_remote(destination, ctx.paths, ctx.project.name)
    except (OperationCanceled, KeyboardInterrupt) as error:
        raise _outcome_unknown_cancelled(error) from None
    outcome = _settle(ctx, remote, None)
    return 'published' if outcome == 'pushed' else 'not-sent'


def sync(ctx: SyncContext) -> None:
    """Restore an empty or strictly-behind host from published history.

    Return without pushing when the host already matches. Otherwise audit
    retained history, obtain any required historical-exposure acknowledgment,
    and atomically push missing managed refs. Local published refs and any
    retained candidate are preserved. Exposure acknowledgment may update
    project configuration.

    The caller must hold the project lock for the complete operation.

    Args:
        ctx: Local publication facts and selected confirmation mode.

    Raises:
        OperationCanceled: The operator declines or interrupts a prompt.
            Nothing was pushed. An earlier acknowledgment may be saved.
        KeyboardInterrupt: Saving the exposure acknowledgment was interrupted
            before replacing the project configuration.
        PubanonError: Candidate recovery is required, history or host checks
            fail, or restoration cannot be completed or verified. A failed
            verification after the push can follow a successful host update.
    """
    record = load_candidate(ctx.paths, ctx.project.name)
    _candidate.require_known_outcome(record)
    local_main, local_tags = published_refs(ctx.paths, ctx.project.name)
    if local_main is None:
        raise PubanonError(
            'local published history has no main branch',
            recovery='pubanon repo restore --to local',
        )
    destination = _host.verify_destination(ctx.paths, ctx.global_config, ctx.project)
    remote = _host.ls_remote(destination, ctx.paths, ctx.project.name)
    _host.refuse_unexpected_branches(remote)
    expected = RemoteRefs(local_main, local_tags, ())
    if remote == expected:
        output('The final repository already matches saved published history.', kind='success')
        output()
        return
    _verify_sync_prefix(ctx, local_main, local_tags, remote)

    missing_tags = {tag: oid for tag, oid in local_tags.items() if tag not in remote.tags}
    _withdrawals.refuse_withdrawn_tag_changes(
        ctx.paths,
        ctx.project.name,
        destination.owner,
        destination.repo,
        {tag: (None, oid) for tag, oid in missing_tags.items()},
    )
    args = _sync_args(local_main, missing_tags, remote.main)
    _audit_sync(ctx, local_main, local_tags, remote)
    heading(
        f'Restore {escape(destination.owner)}/{escape(destination.repo)} '
        'from saved published history'
    )
    commits = _audit.published_commits(
        ctx.paths, ctx.project.name, new=local_main, old=remote.main
    )
    metadata: dict[str, str] = {}
    store = store_path(ctx.paths, ctx.project.name)
    for commit in commits:
        metadata[f'Commit {commit}'] = (
            run_git(
                [
                    '--git-dir',
                    str(store.absolute()),
                    'show',
                    '-s',
                    '--format=Tree: %T%nAuthor: %an <%ae>%nCommitter: %cn <%ce>%nMessage:%n%B',
                    commit,
                ],
                cwd=store,
            )
            .stdout.decode(errors='surrogateescape')
            .rstrip('\n')
        )
    fields(
        [
            ('Visibility', destination.visibility),
            ('Snapshots', str(len(commits))),
            (
                'Branch main',
                f'{remote.main[:12] if remote.main else "empty"} -> {local_main[:12]}',
            ),
            (
                'Tags to restore',
                escape(', '.join(sorted(missing_tags)) or 'none'),
            ),
            ('Checked', 'published history content and identity'),
        ]
    )
    detail_fields(
        [
            ('Sent range', f'{remote.main or "empty"}..{local_main}'),
            *((escape(label), escape(value)) for label, value in metadata.items()),
        ]
    )
    output(
        'warning: this makes the restored history publicly accessible.'
        if destination.visibility == 'public'
        else 'This sends the restored history to the private final repository.',
        kind='warning' if destination.visibility == 'public' else 'plain',
    )
    for arg in args:
        detail(f'  {escape(arg)}')
    if not ctx.yes and not confirm(
        'Restore these branches and tags to '
        f'{escape(destination.owner)}/{escape(destination.repo)}?'
    ):
        raise OperationCanceled('Canceled. Nothing was pushed.')
    if not ctx.yes:
        _host.verify_destination(ctx.paths, ctx.global_config, ctx.project)
    _host.push(destination, store_path(ctx.paths, ctx.project.name), args)
    readback = _host.ls_remote(destination, ctx.paths, ctx.project.name)
    if readback != expected:
        raise PubanonError(
            'the final repository does not match saved published history after restoration',
            expected=escape(_host.remote_refs_text(expected)),
            actual=escape(_host.remote_refs_text(readback)),
            recovery='rerun pubanon repo restore --to remote',
        )
    output(
        f'Restored {escape(destination.owner)}/{escape(destination.repo)} '
        'from saved published history.',
        kind='success',
    )
    output('Local published history and any retained snapshot were not changed.')
    output('The source repository was not changed.', kind='note')
    output()
