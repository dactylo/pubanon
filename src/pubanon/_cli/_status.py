"""Report snapshot and publication status."""

from __future__ import annotations

import os
import tomllib
from typing import TYPE_CHECKING, cast

from pubanon import (
    _config,
    _policy,
    _run,
)
from pubanon._cli import _context
from pubanon._errors import ObservationTimeoutError, PubanonError
from pubanon._remote import _host, _publish, _stage
from pubanon._snapshots import _candidate, _inspection, _records, _reports, _store, _verification
from pubanon._terminal import (
    display_path,
    display_time,
    escape,
    fields,
    heading,
    next_step,
    project_command,
    render_fields,
    style,
    verbose_enabled,
)
from pubanon._terminal import (
    field as terminal_field,
)

if TYPE_CHECKING:
    import argparse

_REMOTE_RECOVERY = {
    'empty': 'pubanon repo restore --to remote',
    'mismatch': 'pubanon repo verify',
}


def _head_has_static_version(ctx: _context.ProjectContext) -> bool:
    """Check whether preparing HEAD can infer its selected package version."""
    membership = _policy.evaluate_membership(
        ['pyproject.toml'],
        ctx.project.allow,
        ctx.project.deny,
        global_deny=_config.global_deny(ctx.global_config),
    )
    if not membership.allowed:
        return False
    try:
        result = _run.run_git(
            ['show', 'HEAD:pyproject.toml'],
            cwd=ctx.project.source_path,
            check=False,
            timeout=5.0,
        )
        if result.returncode != 0:
            return False
        document = tomllib.loads(result.stdout.decode('utf-8'))
        project = document.get('project')
        if not isinstance(project, dict):
            return False
        version = cast('dict[str, object]', project).get('version')
        if not isinstance(version, str):
            return False
        _candidate.tag_intent_for(version)
    except (ObservationTimeoutError, PubanonError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return False
    return True


def _ordinary_reprepare_advice(
    ctx: _context.ProjectContext, record: _records.CandidateRecord
) -> str:
    """Select current HEAD and retain only a version that HEAD cannot infer."""
    suffix = (
        f' --version {record.tag_intent[1:]}'
        if record.tag_intent is not None and not _head_has_static_version(ctx)
        else ''
    )
    return f'pubanon discard && pubanon prepare{suffix}'


def _next_action(
    ctx: _context.ProjectContext,
    record: _records.CandidateRecord | None,
    causes: list[str],
    comparison: str | None,
    *,
    source_available: bool,
) -> str | None:
    """Select recovery or preparation in priority order, or `None` for a ready snapshot."""
    if _candidate.outcome_unknown(record):
        return 'pubanon publish --resolve'
    if comparison in _REMOTE_RECOVERY:
        return _REMOTE_RECOVERY[comparison]
    if record is None:
        return 'pubanon prepare'
    if causes:
        return (
            _ordinary_reprepare_advice(ctx, record)
            if record.replaces is None
            else _verification.reprepare_advice(
                record, project=ctx.project.name, source_available=source_available
            )
        )
    if _records.rewrite_incomplete(ctx.paths, ctx.project.name, record):
        return project_command(
            ctx.project.name, 'prepare', f'--project={ctx.project.name}', '--continue'
        )
    return None


def _publication_status(
    ctx: _context.ProjectContext,
    main: str | None,
    tags: dict[str, str],
    verified: _host.Destination | None,
) -> list[tuple[str, str]]:
    """Summarize publication while retaining differing configuration and observed facts."""
    if main is None:
        return [('Published', 'none')]
    record = _records.load_publication(ctx.paths, ctx.project.name, main)
    version = next((tag for tag, commit in tags.items() if commit == main), None)
    label = escape((record.tag_intent if record else None) or version or 'untagged')
    rows: list[tuple[str, str]] = []
    if record is not None:
        destination = record.destination
        rows.append(
            (
                'Published',
                (
                    f'{label} to {escape(destination.owner)}/{escape(destination.repo)} '
                    f'({destination.visibility}), {display_time(record.confirmed_at)}'
                ),
            )
        )
        same_destination = (destination.adapter, destination.owner, destination.repo) == (
            ctx.project.host,
            ctx.project.owner,
            ctx.project.repo,
        )
        if same_destination:
            if destination.visibility != ctx.project.visibility:
                rows.append(('Configured visibility', ctx.project.visibility))
            if verified is not None:
                rows.append(('Current visibility', verified.visibility))
        else:
            rows.append(
                (
                    'Configured destination',
                    (
                        f'{escape(ctx.project.owner)}/{escape(ctx.project.repo)} '
                        f'({ctx.project.visibility})'
                    ),
                )
            )
    else:
        rows.extend([('Published', label), ('Source', 'not recorded')])
    if verbose_enabled():
        rows.append(('Snapshot commit', main))
    return rows


def _remote_comparison(
    main: str | None,
    tags: dict[str, str],
    remote: _host.RemoteRefs,
    destination: _host.Destination,
    record: _records.CandidateRecord | None,
) -> tuple[str, list[str]]:
    """Classify GitHub against saved published history and explain the result."""
    if (remote.main, remote.tags) == (main, tags):
        return 'match', ['GitHub matches the recorded published snapshot.']
    if main is not None and remote.main is None and not remote.tags:
        details = [_publish.empty_destination_fact(destination.owner, destination.repo)]
        if record is not None and record.replaces is not None:
            details.append(_publish.CORRECTION_RESTORE_NOTE)
        return 'empty', details
    details = ['GitHub differs from the recorded published snapshot.']
    differing_tags = [
        tag
        for tag in sorted(tags.keys() | remote.tags.keys())
        if tags.get(tag) != remote.tags.get(tag)
    ]
    if differing_tags:
        details.append(f'{style("Tags that differ:")} {escape(", ".join(differing_tags))}')
    return 'mismatch', details


def _replacement_summary(record: _records.CandidateRecord) -> str:
    """Explain which published history the replacement changes."""
    if record.replace_scope == 'all':
        return 'Replace all published history and tags with one new initial publication.'
    if record.replaces == record.prestate_main:
        return 'Replace the latest publication; preserve earlier history.'
    return (
        'Replace the selected publication and rebuild later publications; '
        'preserve earlier history.'
    )


def _replacement_status(
    paths: _config.Paths, name: str, record: _records.CandidateRecord
) -> list[str]:
    """Report replay scope, progress and any outstanding conflict decisions."""
    progress = _records.load_rewrite(paths, name)
    label = ', '.join(tag for tag, oid in record.prestate_tags.items() if oid == record.replaces)
    selected = label or (record.replaces or record.commit)[:12]
    scope = (
        'all published snapshots'
        if record.replace_scope == 'all'
        else f'published snapshot for {escape(selected)}'
    )
    details = [terminal_field('Replaces', scope), _replacement_summary(record)]
    count = len(progress.replayed) if progress is not None else len(record.replayed)
    if count:
        details.append(terminal_field('Later snapshots rebuilt', str(count)))
    if record.tip is not None and progress is None:
        if verbose_enabled():
            details.append(terminal_field('Resulting tip', record.tip))
        return details
    if record.tip is not None:
        details.append(style('Replay is complete. Final verification is pending.', 'warning'))
    elif progress is None:
        details.append(
            style('Replacement initialization incomplete; saved snapshot is available.', 'warning')
        )
    elif progress.phase == 'replaying':
        details.append(
            style('Preparation interrupted while rebuilding later snapshots.', 'warning')
        )
    elif progress.phase == 'exporting':
        details.append(
            style('Conflict export incomplete; continuation restores the export.', 'warning')
        )
    else:
        directory = _records.rewrite_directory(paths, name)
        decisions = (
            len(
                {path for conflict in progress.pause.conflicts for path in conflict.decision_paths}
            )
            if progress.pause
            else 0
        )
        details.append(terminal_field('Path decisions awaiting resolution', str(decisions)))
        details.append(terminal_field('Resolution directory', display_path(directory)))
        details.append(
            terminal_field('Resolution manifest', display_path(directory / 'resolutions.toml'))
        )
    if progress is not None and progress.pause is not None:
        old = progress.pause.old
        tags = sorted(tag for tag, oid in record.prestate_tags.items() if oid == old)
        release = escape(', '.join(tags)) if tags else old[:12]
        details.append(terminal_field('Rebuilding snapshot', release))
        details.extend(
            f'  {escape(conflict.conflict_type)}: {escape(conflict.message)}'
            for conflict in progress.pause.conflicts
        )
    if verbose_enabled() and record.tip is not None:
        details.append(terminal_field('Resulting tip', record.tip))
    return details


def _selector_text(name: str) -> str:
    """Name a source ref as a branch, a tag, or a full ref, escaped."""
    for prefix, kind in (('refs/heads/', 'branch'), ('refs/tags/', 'tag')):
        if name.startswith(prefix):
            return f'source {kind} {escape(name.removeprefix(prefix))}'
    return f'source ref {escape(name)}'


def _snapshot_provenance(
    ctx: _context.ProjectContext,
    record: _records.CandidateRecord,
    *,
    source_changed: bool,
) -> list[str]:
    """Render full identifiers and source coordinates for verbose snapshot status."""
    selector = escape(record.pinned.selector_name or record.pinned.commit)
    if (
        record.pinned.selector_kind == 'ref'
        and record.pinned.selector_name is not None
        and not source_changed
    ):
        selector += ' (unchanged since preparation)'
    lines = [
        terminal_field('Operation', _reports.snapshot_operation(record)),
        terminal_field('Snapshot commit', record.commit),
        terminal_field('Source commit', record.pinned.commit),
        terminal_field('Source repository', display_path(ctx.project.source_path)),
        terminal_field(
            'Local store',
            display_path(_store.candidate_store_path(ctx.paths, ctx.project.name)),
        ),
        terminal_field('Source selector', selector),
    ]
    if record.tip is not None and record.tip != record.commit:
        lines.append(terminal_field('Final snapshot ID', record.tip))
    return lines


def rewrite_status(paths: _config.Paths, name: str, record: _records.CandidateRecord) -> list[str]:
    """Summarize replacement preparation and actionable incomplete progress.

    Raises:
        PubanonError: Saved rewrite progress or withdrawal history is
            unreadable or invalid.
    """
    if record.replace_scope == 'withdraw':
        summary, rows = _reports.withdrawal_report(paths, name, record)
        return [summary, render_fields(rows)]
    return _replacement_status(paths, name, record)


def _retained_rewrite_status(
    paths: _config.Paths, name: str, record: _records.CandidateRecord
) -> list[str]:
    """Describe retained changes even when the withdrawal's advisory history is unavailable."""
    if record.replace_scope == 'withdraw':
        try:
            return rewrite_status(paths, name, record)
        except PubanonError as exc:
            return [style(f'Withdrawal details unavailable: {escape(str(exc))}', 'warning')]
    if record.replaces is not None and record.state != _records.STATE_UNKNOWN_OUTCOME:
        return _replacement_status(paths, name, record)
    return []


def _status_candidate(
    ctx: _context.ProjectContext,
    record: _records.CandidateRecord | None,
) -> tuple[list[str], list[str], bool]:
    """Report snapshot recovery before considering publication or remote status."""
    paths, name = ctx.paths, ctx.project.name
    details: list[str] = []
    causes: list[str] = []
    source_changed = False
    source_available = False
    if record is None:
        pass
    elif record.state == _records.STATE_UNKNOWN_OUTCOME and _verification.confirmed_publication(
        paths, name, record
    ):
        details.append(style('Snapshot published; local recording needs completion.', 'warning'))
    else:
        incomplete = _records.rewrite_incomplete(paths, name, record)
        title = (
            'Snapshot with unknown publish outcome'
            if record.state == _records.STATE_UNKNOWN_OUTCOME
            else 'Snapshot preparation incomplete'
            if incomplete
            else 'Prepared snapshot'
        )
        details.extend([style(title, 'warning')] if title != 'Prepared snapshot' else [])
        details.extend(_retained_rewrite_status(paths, name, record))
        if record.pinned.selector_kind == 'ref' and record.pinned.selector_name is not None:
            current = _run.run_git(
                ['rev-parse', '--verify', record.pinned.selector_name],
                cwd=ctx.project.source_path,
                check=False,
            )
            expected_selector = f'{record.pinned.selector_oid}\n'.encode()
            if current.returncode != 0 or current.stdout != expected_selector:
                source_changed = True
        if verbose_enabled():
            details.extend(_snapshot_provenance(ctx, record, source_changed=source_changed))
        if _config.fingerprint(ctx.global_config, ctx.project) != record.fingerprint:
            causes.append('pubanon settings have changed since this snapshot was prepared.')
        exists = _run.run_git(
            ['cat-file', '-e', f'{record.pinned.commit}^{{commit}}'],
            cwd=ctx.project.source_path,
            check=False,
        )
        source_available = exists.returncode == 0
        if not source_available:
            causes.append(
                'The source commit used to prepare this snapshot is no longer available.'
            )
        if source_changed and record.pinned.selector_name is not None:
            details.append(
                style(
                    f'The {_selector_text(record.pinned.selector_name)} has changed since '
                    'this snapshot was prepared.',
                    'warning',
                )
            )
        details.extend(causes)
    return details, causes, source_available


def command_status(args: argparse.Namespace) -> None:
    """Report local snapshot, invalidation, and optional remote state.

    Args:
        args: Parsed `status` options. `project` selects the registration and
            `remote` requests a comparison with GitHub.

    Raises:
        PubanonError: Configuration or local state is unreadable, or requested
            host checks fail.
    """
    paths = _config.derive_paths(os.environ)
    name = _context.project_name(paths, args.project)
    with _config.project_lock(paths, name):
        ctx = _context.load_context(paths, name)
        record = _records.load_candidate(paths, name)
        details, causes, source_available = _status_candidate(ctx, record)
        if args.remote:
            _context.require_advisory_store(paths, name)
        main, tags = _candidate.published_refs(ctx.paths, ctx.project.name)
        verified_against_host = False
        destination = None
        comparison = None
        if args.remote:
            destination = _host.verify_destination(ctx.paths, ctx.global_config, ctx.project)
            remote = _host.ls_remote(destination, paths, name)
            _host.refuse_unexpected_branches(remote)
            comparison, remote_details = _remote_comparison(
                main, tags, remote, destination, record
            )
            details.extend(remote_details)
            verified_against_host = comparison == 'match'
        published = _publication_status(
            ctx, main, tags, destination if verified_against_host else None
        )
        staged = record is not None and _stage.snapshot_staged(paths, ctx.project, record)
        action = _next_action(ctx, record, causes, comparison, source_available=source_available)
        if action is None:
            action = (
                _stage.candidate_next_action(ctx.paths, ctx.global_config, ctx.project, record)
                if staged
                else 'pubanon inspect'
            )
        copies = _inspection.inspection_paths(paths, name)
        rows = [
            (
                'Prepared',
                (_reports.snapshot_tags(record) or 'untagged') if record is not None else 'none',
            )
        ]
        if staged:
            checked = ctx.project.required_checks or ctx.project.ci_workflow
            rows.append(
                (
                    'Staged',
                    'the prepared snapshot; status does not check staging CI'
                    if checked
                    else 'the prepared snapshot',
                )
            )
        heading(f'Project {escape(name)} ({escape(ctx.project.publication_route)} route)')
        fields([*rows, *published, ('Review copies', str(len(copies)))])
        if details:
            print('\n'.join(details))
        if verbose_enabled() and copies:
            for copy in copies:
                print(terminal_field('Review copy', display_path(copy)))
        print()
        next_step(action)
