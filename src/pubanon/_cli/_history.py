"""Present and remove local snapshot history."""

from __future__ import annotations

import os
import shlex
from typing import TYPE_CHECKING

from pubanon import (
    _config,
    _run,
)
from pubanon._cli import _context
from pubanon._errors import OperationCanceled, PubanonError
from pubanon._snapshots import (
    _candidate,
    _discard,
    _history,
    _inspection,
    _records,
    _reports,
    _source,
    _store,
    _verification,
)
from pubanon._terminal import (
    confirm,
    display_commit,
    display_path,
    display_time,
    escape,
    fields,
    heading,
    next_step,
    output,
    project_command,
    style,
    verbose_enabled,
)

if TYPE_CHECKING:
    import argparse
    from collections.abc import Sequence


def _clean_summary(*, snapshots: bool, copies: bool) -> str:
    """Name only the local objects in one cleanup preview."""
    if snapshots and copies:
        return (
            'The listed snapshots, review copies, and source recovery information will be removed.'
        )
    if snapshots:
        return 'The listed snapshots and their source recovery information will be removed.'
    return 'The listed review copies will be removed.'


def _delete_publication(ctx: _context.ProjectContext, args: argparse.Namespace) -> None:
    """Confirm and delete the selected local publication."""
    entry = _history.select_publication(
        ctx.paths, ctx.project.name, args.selector, include_deleted=True
    )
    fields(_history.delete_guidance(ctx.paths, ctx.project, entry))
    print('Delete this local snapshot entry, review copy, and source recovery information.')
    print('GitHub and source working directories are unchanged.')
    cleanup = _history.source_cleanup_guidance(ctx.project, entry)
    label = ', '.join(entry.tags) or entry.commit[:12]
    if not args.yes and not confirm(f'Delete local snapshot {label}?'):
        raise OperationCanceled('Canceled. Nothing was deleted.')
    _history.delete_publication(ctx.paths, ctx.project, entry)
    output('Deleted the local snapshot and recovery information.', kind='success')
    for line in cleanup:
        print(line)


def _history_source_status(
    project: _config.ProjectConfig, entry: _history.PublicationEntry
) -> str:
    """Summarize source recovery without listing paths or commands."""
    if entry.record is None:
        return 'not recorded'
    if entry.record.source_bookmark is None:
        return 'unavailable'
    source_commit = _records.publication_source(entry.record)
    if source_commit is None:
        return 'unavailable'
    return _source.source_recovery(
        entry.record.source_bookmark,
        source_commit,
        relocated_source=project.source_path,
    ).status


def _matching_source_details(match: _source.SourceMatches | None) -> list[tuple[str, str]]:
    """Describe the latest exact content match and the number found."""
    if match is None:
        return [
            ('Latest match', 'unavailable'),
            ('Number of matches', 'unavailable'),
        ]
    return [
        (f'Latest match on {escape(match.branch)}', match.latest or 'none'),
        ('Number of matches', str(match.count)),
    ]


def _history_entry(
    ctx: _context.ProjectContext,
    entry: _history.PublicationEntry,
    candidate: _records.CandidateRecord | None,
    *,
    match: _source.SourceMatches | None = None,
) -> tuple[tuple[str, str, str, str], list[str | tuple[str, str]]]:
    """Describe one published row and its optional provenance."""
    pending = (
        candidate is not None
        and entry.commit in {candidate.commit, *(item.new for item in candidate.replayed)}
        and candidate.state == _records.STATE_UNKNOWN_OUTCOME
    )
    snapshot = display_commit(entry.commit)
    if entry.withdrawn_by is not None:
        state = 'withdrawn'
    else:
        state = 'superseded' if entry.replaced and not pending else 'published'
    published = display_time(entry.record.confirmed_at) if entry.record is not None else '-'
    details: list[str | tuple[str, str]] = []
    if pending:
        details.append(('Local recording', style('incomplete', 'warning')))
    if verbose_enabled():
        details.extend(['', ('Snapshot', snapshot)])
        details.append(('Source', _history_source_status(ctx.project, entry)))
        if entry.record is not None and entry.record.pinned is not None:
            details.append(('Original source', entry.record.pinned.commit))
            details.extend(_matching_source_details(match))
        elif entry.record is not None and entry.record.derivation is not None:
            derivation = entry.record.derivation
            details.extend(
                [
                    ('Original snapshot', derivation.original),
                    ('Correction snapshot', derivation.correction),
                    ('Source input', derivation.original_source or 'unavailable'),
                ]
            )
            details.extend(_matching_source_details(match))
    return (snapshot, escape(', '.join(entry.tags) or 'untagged'), state, published), details


def _pending_history(
    ctx: _context.ProjectContext,
    record: _records.CandidateRecord,
    entries: tuple[_history.PublicationEntry, ...],
) -> tuple[list[tuple[str, str, str, str]], list[str | tuple[str, str]], str]:
    """List each retained snapshot under its own identity and return its recovery action."""
    progress = _records.load_rewrite(ctx.paths, ctx.project.name)
    incomplete = _records.rewrite_incomplete(ctx.paths, ctx.project.name, record)
    unknown = record.state == _records.STATE_UNKNOWN_OUTCOME
    confirmed = unknown and _verification.confirmed_publication(
        ctx.paths, ctx.project.name, record
    )
    state = (
        'published'
        if confirmed
        else 'unresolved'
        if unknown
        else 'incomplete'
        if incomplete
        else 'prepared'
    )
    replayed = record.replayed or (progress.replayed if progress is not None else ())
    tags = (
        record.poststate_tags
        if record.poststate_tags is not None
        else _records.replacement_poststate_tags(record, replayed)
        if record.replaces is not None
        else record.prestate_tags
    )
    snapshots: list[tuple[str, str | None, str | None, str]] = [
        (record.commit, record.tag_intent, record.pinned.commit, 'Source commit')
    ]
    snapshots.extend(
        (entry.new, None, entry.original_source, 'Source input') for entry in replayed
    )
    published = {entry.commit for entry in entries}
    rows: list[tuple[str, str, str, str]] = []
    details: list[str | tuple[str, str]] = []
    for commit, intended, source, source_label in snapshots:
        if commit in published:
            continue
        version = (
            ', '.join(tag for tag, oid in tags.items() if oid == commit) or intended or 'untagged'
        )
        snapshot = display_commit(commit)
        rows.append((snapshot, escape(version), state, '-'))
        if confirmed:
            details.append(('Local recording', style('incomplete', 'warning')))
        if verbose_enabled():
            details.extend(
                [
                    '',
                    ('Snapshot', snapshot),
                    ('Operation', _reports.snapshot_operation(record)),
                ]
            )
            if source is not None:
                details.append((source_label, source))
    if unknown:
        if not confirmed:
            details.append('pubanon could not confirm whether publication completed.')
        return rows, details, 'pubanon publish --resolve'
    if incomplete:
        details.append('Preparation stopped before the replacement was ready.')
        return rows, details, 'pubanon prepare --continue'
    return rows, details, 'pubanon inspect' if rows else ''


def _refresh_source_matches(
    ctx: _context.ProjectContext,
    entries: tuple[_history.PublicationEntry, ...],
) -> dict[str, _source.SourceMatches]:
    """Read source history once for display and refresh opted-in source tags."""
    if not verbose_enabled() and not ctx.project.source_tags:
        return {}
    try:
        matches = _history.source_matches(ctx.project, entries)
        for warning in _history.refresh_source_tags(ctx.project, entries, matches=matches):
            output(escape(warning), kind='warning')
    except OperationCanceled:
        raise
    except (OSError, PubanonError) as exc:
        output(f'Source matching unavailable: {escape(str(exc))}', kind='warning')
        return {}
    else:
        return matches


def _selected_prepared(
    paths: _config.Paths, name: str, selector: str
) -> _records.CandidateRecord | None:
    """Select a prepared candidate by its explicit name or unambiguous commit prefix."""
    candidate = _records.load_candidate(paths, name)
    if candidate is None:
        return None
    if selector == 'prepared':
        return candidate
    prefix = selector.lower()
    prepared = {oid for oid in (candidate.commit, candidate.tip) if oid and oid.startswith(prefix)}
    if not prefix or not prepared:
        return None
    published = {
        entry.commit
        for entry in _history.publications(paths, name)
        if entry.commit.startswith(prefix)
    }
    matches = prepared | published
    if published and len(matches) > 1:
        choices = [
            *(f'{oid} (prepared)' for oid in sorted(prepared - published)),
            *(f'{oid} (prepared and published)' for oid in sorted(prepared & published)),
            *(f'{oid} (published)' for oid in sorted(published - prepared)),
        ]
        raise PubanonError(
            'ambiguous snapshot selector',
            fact='\n'.join(choices),
            recovery='use pubanon show prepared or a longer published commit prefix',
        )
    return None if published else candidate


def _show_history_table(
    rows: list[tuple[str, str, str, str]], details: list[str | tuple[str, str]]
) -> None:
    """Align snapshot rows and append their recording and provenance details."""
    headers = ('ID', 'Version', 'State', 'Published')
    widths = [max(len(row[index]) for row in [headers, *rows]) for index in range(3)]
    print(
        style(
            '  '.join(value.ljust(width) for value, width in zip(headers, widths, strict=False))
            + '  Published'
        )
    )
    for snapshot, version, state, published in rows:
        state_kind = (
            'success'
            if state == 'published'
            else 'note'
            if state in {'prepared', 'superseded', 'withdrawn'}
            else 'warning'
        )
        print(
            f'{snapshot.ljust(widths[0])}  {version.ljust(widths[1])}  '
            f'{style(state.ljust(widths[2]), state_kind)}  {published}'
        )
    recording_note = ('Local recording', style('incomplete', 'warning'))
    if recording_note in details:
        fields([recording_note])
    detail_rows: list[tuple[str, str]] = []
    for detail in details:
        if detail == recording_note:
            continue
        if isinstance(detail, tuple):
            detail_rows.append(detail)
        else:
            fields(detail_rows)
            detail_rows.clear()
            print(detail)
    fields(detail_rows)


def _show_source_lines(lines: Sequence[str]) -> None:
    """Align source recovery fields while preserving complete runnable commands."""
    rows: list[tuple[str, str]] = []
    for line in lines:
        if line.startswith('git '):
            action = shlex.split(line)[4]
            label = 'Remove source worktree' if action == 'remove' else 'View source'
            rows.append((label, style(line, 'choice')))
        else:
            label, separator, value = line.partition(':')
            if separator:
                rows.append((label, value.lstrip()))
            else:
                fields(rows)
                rows = []
                print(line)
    fields(rows)


def _show_publication(
    ctx: _context.ProjectContext,
    entry: _history.PublicationEntry,
    *,
    match: _source.SourceMatches | None = None,
) -> None:
    """Show recorded provenance, bounded Git changes, and source recovery advice."""
    if entry.withdrawn_by is not None:
        heading('Withdrawn snapshot')
    else:
        heading('Superseded snapshot' if entry.replaced else 'Published snapshot')
    rows = [
        ('Snapshot commit', display_commit(entry.commit)),
        ('Version', escape(', '.join(entry.tags) or 'untagged')),
    ]
    if entry.withdrawn_by is not None:
        rows.append(('Withdrawn by', display_commit(entry.withdrawn_by)))
    record = entry.record
    if record is not None:
        destination = record.destination
        rows.extend(
            [
                ('Destination', f'{escape(destination.owner)}/{escape(destination.repo)}'),
                ('Visibility at publication', destination.visibility),
                ('Published', display_time(record.confirmed_at)),
            ]
        )
        if verbose_enabled() and record.pinned is not None:
            rows.append(('Original source', record.pinned.commit))
    elif entry.commit_time is not None:
        rows.append(('Commit time', display_time(entry.commit_time)))
    fields(rows)
    store = _store.candidate_store_path(ctx.paths, ctx.project.name)
    summary = (
        _run.run_git(
            [
                'diff-tree',
                '--no-commit-id',
                '-r',
                '--root',
                '--no-renames',
                '--stat',
                '--stat-count=20',
                entry.commit,
            ],
            cwd=store,
            check=False,
        )
        if store.exists()
        else None
    )
    available = summary is not None and summary.returncode == 0
    if available and summary is not None:
        heading('Changes', separate=True)
        changes = summary.stdout.decode(errors='surrogateescape').rstrip() or ' No file changes'
        for line in changes.split('\n'):
            print('  ' + escape(line.removeprefix(' ')))
    else:
        output(
            'Change summary and published inspection unavailable: local Git objects are missing',
            kind='warning',
        )
        output(
            'Restore the local store from a backup, or recover it from GitHub '
            'if the snapshot is still there.'
        )
    source_lines = (
        _history.source_guidance(ctx.paths, ctx.project, entry)
        if verbose_enabled()
        else [f'Source: {_history_source_status(ctx.project, entry)}']
    )
    if verbose_enabled():
        fields([*_matching_source_details(match), ('Local store', display_path(store))])
        print()
    _show_source_lines(source_lines)
    print()
    next_step(
        f'pubanon inspect --published {display_commit(entry.commit)}'
        if available
        else 'pubanon repo restore --to local'
    )


def command_clean(args: argparse.Namespace) -> None:
    """Preview and remove superseded snapshots and review copies.

    Args:
        args: Parsed `clean` options for `project`. `yes` approves the
            previewed removals without prompting.

    Raises:
        PubanonError: Configuration or retained history is invalid, or selected
            local cleanup fails.
        OperationCanceled: An interactive decision is declined or the operation
            is canceled.
    """
    paths = _config.derive_paths(os.environ)
    name = _context.project_name(paths, args.project)
    with _config.project_lock(paths, name):
        ctx = _context.load_context(paths, name)
        all_entries = _history.publications(paths, name)
        if all_entries and _candidate.published_refs(paths, name)[0] is None:
            raise PubanonError(
                'cannot tell which snapshots are superseded without the local published history',
                recovery='pubanon repo restore --to local',
            )
        entries = tuple(entry for entry in all_entries if entry.replaced)
        copies = _inspection.inspection_paths(paths, name)
        if not entries and not copies:
            output('Nothing to remove.')
            return
        for entry in entries:
            _history.delete_guidance(paths, ctx.project, entry)
        if entries:
            heading('Superseded snapshots to remove')
            rows = [_history_entry(ctx, entry, None)[0] for entry in entries]
            _show_history_table(rows, [])
        if copies:
            heading('Review copies to remove', separate=bool(entries))
            for copy in copies:
                print(f'  {display_path(copy)}')
        print(_clean_summary(snapshots=bool(entries), copies=bool(copies)))
        print('Current published snapshots and prepared work are kept.')
        if entries:
            question = (
                'Delete this superseded local snapshot?'
                if len(entries) == 1
                else f'Delete these {len(entries)} superseded local snapshots?'
            )
        else:
            question = (
                'Remove this review copy?' if len(copies) == 1 else 'Remove these review copies?'
            )
        if not args.yes and not confirm(question):
            raise OperationCanceled('Canceled. Nothing was deleted.')
        for entry in entries:
            _history.delete_publication(paths, ctx.project, entry)
            output(f'Deleted local snapshot {entry.commit[:12]}.', kind='success')
        _inspection.clean_inspect(paths, name)
        output('Cleanup complete.', kind='success')


def command_delete(args: argparse.Namespace) -> None:
    """Confirm and delete one selected local snapshot.

    Args:
        args: Parsed `delete` options for `project`. `selector` names a
            publication by `latest`, tag or commit prefix. `yes` skips
            confirmation.

    Raises:
        PubanonError: The selection or recovery evidence is invalid, or local
            deletion fails.
        OperationCanceled: An interactive decision is declined or the operation
            is canceled.
    """
    paths = _config.derive_paths(os.environ)
    name = _context.project_name(paths, args.project)
    with _config.project_lock(paths, name):
        if args.selector == 'prepared':
            raise PubanonError(
                'Prepared snapshots are discarded with pubanon discard',
                recovery='pubanon discard',
            )
        ctx = _context.load_context(paths, name)
        _delete_publication(ctx, args)


def command_discard(args: argparse.Namespace) -> None:
    """Discard one retained snapshot and its review copies.

    Args:
        args: Parsed `discard` options for `project`. `force` permits
            abandoning recovery evidence for an interrupted publication.

    Raises:
        PubanonError: Recovery evidence forbids discard, or local discard
            cannot finish.
    """
    paths = _config.derive_paths(os.environ)
    name = _context.project_name(paths, args.project)
    with _config.project_lock(paths, name):
        removed = _discard.discard(
            paths, name, force=args.force, notice=lambda message: output(message, kind='warning')
        )
        copies = _inspection.inspection_paths(paths, name)
    if removed:
        output('Discarded the prepared snapshot.', kind='success')
    else:
        output('No prepared snapshot was found.', kind='warning')
    if copies:
        heading('Remaining review copies', separate=True)
        for copy in copies:
            print(f'  {display_path(copy)}')
        next_step(project_command(name, 'clean', f'--project={name}'))


def command_list(args: argparse.Namespace) -> None:
    """List locally known snapshots.

    Refresh opted-in local source tags while reading source matches.

    Args:
        args: Parsed `list` options. An omitted `project` uses the registration
            for the current directory.

    Raises:
        PubanonError: Configuration or local publication history cannot be
            read.
    """
    paths = _config.derive_paths(os.environ)
    name = _context.project_name(paths, args.project)
    with _config.project_lock(paths, name):
        ctx = _context.load_context(paths, name)
        entries = _history.publications(paths, name)
        candidate = _records.load_candidate(paths, name)
        if not entries and candidate is None:
            output('No recorded snapshot history.')
            print()
            next_step('pubanon prepare')
            return
        matches = _refresh_source_matches(ctx, entries)
        print(style('Snapshots', 'heading'))
        rows, details, action = (
            _pending_history(ctx, candidate, entries) if candidate else ([], [], '')
        )
        for entry in entries:
            row, provenance = _history_entry(
                ctx, entry, candidate, match=matches.get(entry.commit)
            )
            rows.append(row)
            details.extend(provenance)
        if verbose_enabled():
            details.extend(
                [
                    ('Source repository', display_path(ctx.project.source_path)),
                    ('Local store', display_path(_store.candidate_store_path(paths, name))),
                ]
            )
        _show_history_table(rows, details)
        if not action:
            main, _tags = _candidate.published_refs(ctx.paths, ctx.project.name)
            selector = (
                'latest'
                if any(entry.commit == main for entry in entries)
                else entries[0].commit[:12]
            )
            action = project_command(name, 'show', f'--project={name}', selector)
        print()
        next_step(action)


def command_show(args: argparse.Namespace) -> None:
    """Show one selected prepared or published snapshot.

    Refresh opted-in local source tags while reading source matches. A prepared
    snapshot report also writes its complete private file report.

    Args:
        args: Parsed `show` options for `project`. `selector` is `prepared`,
            `latest`, a release tag or a commit prefix.

    Raises:
        PubanonError: The selection or retained snapshot evidence is invalid or
            unavailable.
    """
    paths = _config.derive_paths(os.environ)
    name = _context.project_name(paths, args.project)
    with _config.project_lock(paths, name):
        ctx = _context.load_context(paths, name)
        candidate = _selected_prepared(paths, name, args.selector)
        if candidate is not None:
            if candidate.replaces is not None and candidate.tip is None:
                _context.refuse_retained_rewrite(paths, name, candidate)
            heading('Prepared snapshot')
            print(
                _reports.inspect_report(
                    paths,
                    _verification.prove_objects(paths, name, candidate),
                    ctx.global_config,
                    ctx.project,
                )
            )
            print()
            next_step('pubanon inspect')
            return
        entries = _history.publications(paths, name)
        entry = _history.select_publication(paths, name, args.selector, entries=entries)
        if not ctx.project.source_tags:
            entries = (entry,)
        matches = _refresh_source_matches(ctx, entries)
        _show_publication(ctx, entry, match=matches.get(entry.commit))
