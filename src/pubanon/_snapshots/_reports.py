"""Render retained candidate reports."""

import os
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path

from pubanon import _filesystem, _policy
from pubanon._changelog import version_from_tag
from pubanon._config import (
    GlobalConfig,
    Paths,
    ProjectConfig,
    create_data_dirs,
    fingerprint,
)
from pubanon._errors import PubanonError
from pubanon._snapshots import _audit, _candidate, _records, _store, _verification, _withdrawal
from pubanon._snapshots._records import (
    STATE_UNKNOWN_OUTCOME,
    CandidateRecord,
)
from pubanon._terminal import (
    display_commit,
    display_path,
    escape,
    render_fields,
    style,
    verbose_enabled,
)

_REWRITE_REPORT_FILE_LIMIT = 20


def _rewritten_change_report(
    paths: Paths, project: str, record: CandidateRecord, *, complete: bool = False
) -> str:
    """Describe each replacement against its own original release."""
    if record.replaces is None or record.replace_scope == 'withdraw':
        return ''
    store = _store.candidate_store_path(paths, project)
    pairs: list[tuple[str, str, tuple[_records.Resolution, ...]]] = [
        (record.replaces, record.commit, ())
    ]
    pairs.extend((entry.old, entry.new, entry.resolutions) for entry in record.replayed)
    lines = ['Replaced snapshots:' if complete else style('Replaced snapshots', 'heading')]
    for old, new, resolutions in pairs:
        lines.append(f'  {old if complete else old[:12]} -> {new if complete else new[:12]}')
        changed = (
            _candidate.git_result(
                ['diff', '--name-status', '--no-renames', old, new],
                store=store,
                failure='cannot describe rewritten release changes',
            )
            .decode(errors='surrogateescape')
            .splitlines()
        )
        shown = changed if complete else changed[:_REWRITE_REPORT_FILE_LIMIT]
        # Git quotes tabs within filenames; literal tabs separate report columns.
        lines.extend('    ' + escape(line.replace('\t', '  ')) for line in shown)
        if not complete and len(changed) > _REWRITE_REPORT_FILE_LIMIT:
            lines.append(
                f'    ... and {len(changed) - _REWRITE_REPORT_FILE_LIMIT} more file changes'
            )
        if not changed:
            lines.append('    No file changes relative to the original release.')
        lines.extend(
            f'    Manual resolution: {escape(", ".join(resolution.paths))}'
            for resolution in resolutions
        )
    before = record.prestate_tags
    after = record.poststate_tags or {}
    moved = [tag for tag in sorted(after) if tag in before and before[tag] != after[tag]]
    if moved:
        lines.append('')
        lines.append('Tags moved:' if complete else style('Tags moved', 'heading'))
        lines.extend(
            f'  {escape(tag)}: {before[tag] if complete else before[tag][:12]} -> '
            f'{after[tag] if complete else after[tag][:12]}'
            for tag in moved
        )
    return '\n\n' + '\n'.join(lines)


def _candidate_change_summary(
    paths: Paths, project: str, record: CandidateRecord
) -> tuple[str, Path, int]:
    """Return bounded diff statistics, the complete report path and its file count."""
    store = _store.candidate_store_path(paths, project)
    args = ['diff-tree', '--no-commit-id', '-r', '--root', '--no-renames']
    tip = record.commit if record.tip is None else _records.candidate_tip(record)
    base = record.replaces if record.replace_scope == 'withdraw' else record.prestate_main
    revisions = [tip] if base is None else [base, tip]
    summary = (
        _candidate.git_result(
            [*args, '--stat', '--stat-count=20', *revisions],
            store=store,
            failure='cannot render snapshot changes',
        )
        .decode(errors='surrogateescape')
        .rstrip('\n')
    )
    complete = _candidate.git_result(
        [*args, '--numstat', *revisions],
        store=store,
        failure='cannot read complete snapshot file report',
    ).decode(errors='surrogateescape')
    rewritten = _rewritten_change_report(paths, project, record, complete=True)
    path = create_data_dirs(paths, project) / f'candidate-files-{record.commit}.txt'
    count = 0
    descriptor = None
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        _filesystem.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, 'w', encoding='utf-8') as handle:
            descriptor = None
            handle.write('Added lines, removed lines, path (binary files use -):\n')
            for line in complete.split('\n'):
                if line:
                    count += 1
                    handle.write(escape(line.replace('\t', '  ')) + '\n')
            if rewritten:
                handle.write(rewritten + '\n')
    except (OSError, UnicodeError) as exc:
        if descriptor is not None:
            with suppress(OSError):
                os.close(descriptor)
        raise PubanonError('cannot write complete snapshot file report') from exc
    heading = (
        'first release' if record.prestate_main is None else 'since recorded publication base'
    )
    if record.replace_scope == 'withdraw':
        heading = 'since kept release'
    lines = '\n'.join(
        f'  {escape(line.removeprefix(" "))}'
        for line in (summary or '0 files changed').split('\n')
    )
    return f'{heading}\n{lines}', path, count


def inspect_next_action(record: CandidateRecord, g: GlobalConfig, p: ProjectConfig) -> str:
    """Return the next inspection action, prioritizing an unknown publish outcome.

    Args:
        record: Retained snapshot and saved configuration fingerprint.
        g: Current global configuration.
        p: Current project configuration.

    Returns:
        `pubanon publish --resolve` for an unknown outcome, `pubanon publish`
        when the configuration still matches, or instructions to prepare again.
        Only `pubanon publish` allows staging guidance to take over.
    """
    if record.state == STATE_UNKNOWN_OUTCOME:
        return 'pubanon publish --resolve'
    if fingerprint(g, p) == record.fingerprint:
        return 'pubanon publish'
    return _verification.reprepare_advice(record, project=p.name)


def replacement_scope_row(paths: Paths, project: str, record: CandidateRecord) -> tuple[str, str]:
    """Describe how much published history a replacement rewrites.

    Args:
        paths: Local configuration and data locations.
        project: Registered project name.
        record: Correction or whole-history replacement. The latter requires
            the previous published tip.

    Returns:
        The `Scope` label and its display value, with a styled warning and
        snapshot count for whole-history replacement.

    Raises:
        PubanonError: A whole-history replacement lacks its published starting
            point, or its published history cannot be read.
    """
    if record.replace_scope != 'all':
        return ('Scope', 'one published snapshot and its replayed descendants')
    if record.prestate_main is None:
        raise PubanonError('replacement snapshot is incomplete')
    count = len(_audit.published_commits(paths, project, new=record.prestate_main))
    return (
        'Scope',
        style(f'all published history ({count} snapshots) -> one snapshot', 'warning'),
    )


def _replacement_scope_rows(
    paths: Paths, project: str, record: CandidateRecord
) -> list[tuple[str, str]]:
    """Describe the replacement extent and tags absent from its completed poststate."""
    rows = [replacement_scope_row(paths, project, record)]
    if record.poststate_tags is not None:
        removed = sorted(record.prestate_tags.keys() - record.poststate_tags.keys())
        if removed:
            rows.append(('Removed tags', style(escape(', '.join(removed)), 'warning')))
    return rows


def snapshot_operation(record: CandidateRecord) -> str:
    """Name the prepared operation for verbose reports."""
    if record.replace_scope == 'withdraw':
        return 'withdrawal'
    return 'replacement' if record.replaces is not None else 'new'


def snapshot_tags(record: CandidateRecord, *, final: bool = False) -> str:
    """List escaped tags on the selected snapshot or its final staged commit.

    Args:
        record: Prepared snapshot, including any tags selected for correction.
        final: Use tags on the resulting tip when replay has finished.

    Returns:
        Sorted tags separated by commas, or an empty string for an untagged
        snapshot.
    """
    if final and record.tip is not None and record.poststate_tags is not None:
        tags = [tag for tag, oid in record.poststate_tags.items() if oid == record.tip]
        return escape(', '.join(sorted(tags)))
    if record.replace_scope == 'one':
        tags = [tag for tag, oid in record.prestate_tags.items() if oid == record.replaces]
        if tags:
            return escape(', '.join(sorted(tags)))
    return escape(record.tag_intent or '')


def tree_paths(paths: Paths, project: str, commit: str) -> list[str]:
    """Return the paths of one store commit without reading blob bodies.

    Args:
        paths: Derived pubanon configuration and data paths.
        project: Registered project name.
        commit: Commit or tree object ID in the advisory store.

    Returns:
        Snapshot-relative posix paths in Git order.

    Raises:
        PubanonError: The store read fails or returns malformed paths.
    """
    output = _candidate.git_result(
        ['ls-tree', '-r', '-z', '--name-only', '--full-tree', commit],
        store=_store.candidate_store_path(paths, project),
        failure='cannot read published paths',
    )
    records = output.split(b'\0')
    if records[-1:] != [b'']:
        raise PubanonError('cannot read published paths')
    try:
        return [record.decode('utf-8') for record in records[:-1]]
    except UnicodeDecodeError as exc:
        raise PubanonError('cannot read published paths') from exc


def credential_warning(paths: Paths, project: str, record: CandidateRecord) -> str:
    """Describe credential-like files included in the prepared publication history.

    Returns:
        A styled warning listing distinct credential-like paths, or an empty
        string when none are present.

    Raises:
        PubanonError: Cannot read paths from a retained commit.
    """
    commits = (record.commit, *(entry.new for entry in record.replayed))
    secrets = sorted(
        {
            path
            for commit in commits
            for path in _policy.secret_like(tree_paths(paths, project, commit), ())
        }
    )
    if not secrets:
        return ''
    count = len(secrets)
    return style(
        f'warning: Snapshot includes {count} credential-like file{"s" if count != 1 else ""}: '
        + ', '.join(escape(path) for path in secrets)
        + '.',
        'warning',
    )


def withdrawal_report(
    paths: Paths, project: str, record: CandidateRecord
) -> tuple[str, list[tuple[str, str]]]:
    """Describe the frozen withdrawal in a sentence and three terminal fields.

    Args:
        paths: Local configuration and data locations.
        project: Registered project name.
        record: Withdrawal candidate whose `replaces` identifies the published
            commit to keep.

    Raises:
        PubanonError: The retained withdrawal lacks a kept commit or its
            published history cannot be read or validated.
    """
    kept = record.replaces
    if kept is None or record.replace_scope != 'withdraw':
        raise PubanonError('snapshot is not a release withdrawal')
    store = _store.candidate_store_path(paths, project)
    descendants = _store.replacement_descendants(store, kept, record.prestate_main)
    line = _withdrawal.derive_withdrawal(store, kept, descendants, record.prestate_tags)
    tags = _withdrawal.tag_order(tag for tag, oid in line.kept_tags.items() if oid == kept)
    label = next((tag for tag in reversed(tags) if version_from_tag(tag) is not None), kept[:7])
    count = len(line.withdrawn)
    summary = f'Snapshot withdraws {count} publication{"s" if count != 1 else ""} after {label}.'
    rows = [
        ('Kept', f'{escape(", ".join(tags) or "untagged")} ({kept[:7]})'),
        (
            'Withdrawn',
            '\n'.join(
                f'{item.commit[:7]} {escape(", ".join(item.tags) or "untagged")}'
                for item in line.withdrawn
            ),
        ),
        ('New', f'{escape(record.tag_intent or "untagged")}, only parent {kept[:7]}'),
    ]
    return summary, rows


def _candidate_report_details(
    paths: Paths,
    proof: _verification.ObjectProof,
    p: ProjectConfig,
    *,
    extra_rows: Sequence[tuple[str, str]] = (),
    verification_pending: bool = False,
) -> tuple[str, int]:
    """Return the shared report and the number of changed files."""
    record = proof.record
    snapshot = proof.snapshot
    identity = escape(proof.identity.decode(errors='surrogateescape'))
    summary, file_list, count = _candidate_change_summary(paths, p.name, record)
    tip = record.tip if record.tip is not None else record.commit
    tag = snapshot_tags(record) or 'untagged'
    if record.state == STATE_UNKNOWN_OUTCOME:
        state = 'publication outcome unknown'
    elif record.replaces is not None and record.tip is None:
        state = 'preparation incomplete'
    else:
        state = 'verification pending' if verification_pending else 'prepared'
    multi_snapshot = record.replaces is not None and tip != record.commit
    group = 'Rewritten snapshots' if verification_pending else 'Prepared snapshots'
    title = f'{group} ({state})' if multi_snapshot else f'Snapshot {tag} ({state})'
    rows = [
        (
            'Destination',
            (
                f'{escape(record.destination.owner)}/{escape(record.destination.repo)} '
                f'({escape(record.destination.visibility)})'
            ),
        ),
        ('Identity', identity),
    ]
    if multi_snapshot:
        rows.append(('Correction version', tag))
        rows.append(('Final version', snapshot_tags(record, final=True) or 'untagged'))
    message_label = 'Correction message' if multi_snapshot else 'Message'
    message_lines = record.message.rstrip('\n').split('\n')
    message = (
        escape(message_lines[0])
        if len(message_lines) == 1
        else ('\n' + '\n'.join('  ' + escape(line) for line in message_lines))
    )
    rows.append((message_label, message))
    summary_heading, _, rest = summary.partition('\n')
    if record.prestate_main is None:
        summary_heading += f', {len(snapshot)} file{"s" if len(snapshot) != 1 else ""}'
    rows.append(
        ('Final snapshot changes' if multi_snapshot else 'Changes', summary_heading + '\n' + rest)
    )
    if record.replaces is not None and record.replace_scope != 'withdraw':
        rows.append(('Replaces', display_commit(record.replaces)))
        rows.extend(_replacement_scope_rows(paths, p.name, record))
        if multi_snapshot:
            rows.extend(
                [
                    ('Correction snapshot ID', display_commit(record.commit)),
                    ('Final snapshot ID', display_commit(tip)),
                ]
            )
    rows.extend(extra_rows)
    rows.append(('File list', display_path(file_list)))
    if verbose_enabled():
        rows.extend(
            [
                ('Operation', snapshot_operation(record)),
                (
                    'Correction source commit' if multi_snapshot else 'Source commit',
                    record.pinned.commit,
                ),
                ('Snapshot commit', tip),
                ('Correction tree' if multi_snapshot else 'Snapshot tree', record.tree),
            ]
        )
    lines = [style(title, 'heading'), render_fields(rows, align_continuations=False)]
    if record.replace_scope == 'withdraw':
        lines.append(render_fields(withdrawal_report(paths, p.name, record)[1]))
    warning = credential_warning(paths, p.name, record)
    if warning:
        lines.append(warning)
    return '\n'.join(lines), count


def inspect_report(
    paths: Paths,
    proof: _verification.ObjectProof,
    g: GlobalConfig,
    p: ProjectConfig,
) -> str:
    """Render the complete candidate inspection report.

    Compare the proven snapshot with the recorded publication prestate.
    Current policy and live host checks are not rerun.
    The returned terminal report bounds its displayed file list and writes a
    separate complete private file report. The caller must hold the project
    lock for the complete operation.

    Args:
        paths: Derived pubanon paths.
        proof: Object evidence obtained for this review step.
        g: Active global configuration.
        p: Active project configuration.

    Returns:
        A terminal report covering publication identity, the diff, included
        credential-like paths, configuration and check status.

    Raises:
        PubanonError: The diff or path list cannot be read, withdrawal history
            cannot be checked, or the complete private file report cannot be
            saved.
    """
    record = proof.record
    configuration_unchanged = fingerprint(g, p) == record.fingerprint
    if configuration_unchanged:
        configuration = 'unchanged since prepare'
    elif record.state == STATE_UNKNOWN_OUTCOME:
        configuration = (
            'changed since prepare; checks have not been rerun with these settings; '
            'resolve the publication outcome first'
        )
    else:
        configuration = (
            'changed since prepare; checks have not been rerun with these settings; '
            'snapshot cannot publish'
        )
    configuration_kind = 'success' if configuration_unchanged else 'warning'
    pending = _records.rewrite_incomplete(paths, p.name, record)
    if pending:
        checks = 'final content checks pending; '
    elif record.replayed:
        checks = (
            'correction and changed replay content checked when prepared. '
            'Use pubanon audit to review published history. '
        )
    else:
        checks = 'no sensitive terms found when prepared; snapshot verified; '
    checks += style('GitHub not rechecked', 'warning')
    if record.replace_scope == 'withdraw':
        checks += '; withdrawn release pages are checked and deleted at publish'
    rows = [('Checks', checks)]
    if verbose_enabled() or not configuration_unchanged:
        rows.append(('Publication configuration', style(configuration, configuration_kind)))
    details, _ = _candidate_report_details(
        paths, proof, p, extra_rows=rows, verification_pending=pending
    )
    return details + _rewritten_change_report(paths, p.name, record)


def publication_report(
    paths: Paths,
    proof: _verification.ObjectProof,
    p: ProjectConfig,
) -> tuple[str, int]:
    """Render retained candidate facts for a publication preview.

    Use verified object evidence to report retained metadata, file changes, and
    included credential-like paths. The caller supplies current gate and host
    verification facts separately.
    The returned terminal report bounds its displayed file list and writes a
    separate complete private file report. The caller must hold the project
    lock for the complete operation.

    Args:
        paths: Derived pubanon paths.
        proof: Object evidence obtained for this review step.
        p: Active project configuration.

    Returns:
        The report without inspection instructions and the file count from the
        complete diff, including deletions.

    Raises:
        PubanonError: The diff or path list cannot be read, withdrawal history
            cannot be checked, or the complete private file report cannot be
            saved.
    """
    return _candidate_report_details(paths, proof, p)
