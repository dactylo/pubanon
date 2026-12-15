"""Preserve and catalog confirmed publications with their private provenance."""

import heapq
import os
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from pubanon import _filesystem
from pubanon._changelog import version_from_tag
from pubanon._config import Paths, ProjectConfig
from pubanon._errors import OperationCanceled, PubanonError
from pubanon._run import OID_HEX, git_failure_fact, run_git
from pubanon._snapshots import (
    _candidate,
    _inspection,
    _records,
    _source,
    _store,
    _verification,
    _withdrawals,
)
from pubanon._snapshots._records import CandidateRecord, PublicationRecord
from pubanon._terminal import display_path, escape, path_text, project_command, shell_command

_OID_PREFIX = re.compile(r'[0-9a-fA-F]+')
_PUBLICATION_REPAIR = (
    'Restore the local publication store from a backup, or use '
    '`pubanon repo restore --to local` if the host still contains this published snapshot.'
)


@dataclass(frozen=True)
class PublicationEntry:
    """Describe one locally recorded published commit.

    Attributes:
        commit: Full sanitized publication commit ID.
        tags: Known release labels from records and operational tags.
        commit_time: Git committer time, absent when the object is unavailable.
        record: Private confirmation and source provenance, when retained.
        replaced: Whether a local published main exists and the commit is
            absent from its ancestry.
        withdrawn_by: Commit that withdrew this publication, if recorded.
    """

    commit: str
    tags: tuple[str, ...]
    commit_time: datetime | None
    record: PublicationRecord | None
    replaced: bool = False
    withdrawn_by: str | None = None


def _archive_publication(paths: Paths, project: str, commit: str) -> None:
    """Create or verify one exact owned archive reference."""
    operation = 'verify' if _candidate.publication_archive(paths, project, commit) else 'create'
    store = _store.store_path(paths, project)
    run_git(
        ['--git-dir', str(store.absolute()), 'update-ref', '--no-deref', '--stdin'],
        cwd=store,
        input_bytes=f'{operation} {_records.publication_ref(commit)} {commit}\n'.encode(),
    )


def _archive_roots(paths: Paths, project: str) -> set[str]:
    """Read only verified owned publication archives as preserved history roots."""
    store = _store.candidate_store_path(paths, project)
    if not store.exists():
        return set()
    refs = run_git(
        [
            '--git-dir',
            str(store.absolute()),
            'for-each-ref',
            '--format=%(refname)%00%(objectname)%00%(symref)',
            'refs/pubanon/published/',
        ],
        cwd=store,
    )
    roots: set[str] = set()
    for raw in refs.stdout.splitlines():
        try:
            name, target, symbolic = raw.split(b'\0')
        except ValueError as exc:
            raise PubanonError('invalid snapshot archive reference') from exc
        try:
            ref = name.decode('ascii')
        except UnicodeDecodeError as exc:
            raise PubanonError('invalid snapshot archive reference') from exc
        commit = ref.removeprefix('refs/pubanon/published/')
        if re.fullmatch(OID_HEX, commit) is None:
            raise PubanonError('invalid snapshot archive reference', fact=escape(ref))
        if symbolic:
            raise PubanonError('publication archive reference is not a direct ref', fact=ref)
        if target != commit.encode():
            raise PubanonError('publication archive reference conflicts with snapshot', fact=ref)
        roots.add(commit)
    return roots


def _catalog_ancestors(
    entries: dict[str, PublicationEntry], graph: dict[str, tuple[int, tuple[str, ...]]]
) -> dict[str, set[str]]:
    """Find nearest listed ancestors through the available commit graph."""
    ancestors: dict[str, set[str]] = {oid: set() for oid in entries}
    for oid in entries:
        visited: set[str] = set()
        pending = list(graph.get(oid, (0, ()))[1])
        while pending:
            parent = pending.pop()
            if parent in visited:
                continue
            visited.add(parent)
            if parent in entries:
                ancestors[oid].add(parent)
            else:
                pending.extend(graph.get(parent, (0, ()))[1])
    return ancestors


def _delete_source(
    project: ProjectConfig, record: PublicationRecord
) -> _source.SourceBookmark | None:
    """Preflight the owned source ref, accepting only verified relocation."""
    bookmark = record.source_bookmark
    if bookmark is None:
        return None
    source_commit = _records.publication_source(record)
    if source_commit is None:
        raise PubanonError('source bookmark has no recorded source commit')
    common = bookmark.git_common_dir
    result = run_git(
        ['--git-dir', str(common), 'rev-parse', '--path-format=absolute', '--git-common-dir'],
        cwd=None,
        check=False,
    )
    if (
        not common.is_dir()
        or common.resolve() != common
        or result.returncode != 0
        or result.stdout != os.fsencode(common.as_posix()) + b'\n'
    ):
        recovery = _source.source_recovery(
            bookmark, source_commit, relocated_source=project.source_path
        )
        if recovery.status != 'protected' or recovery.source_path is None:
            raise PubanonError(
                'source repository is unavailable for deleting',
                fact=escape(path_text(common)),
                recovery=recovery.reason,
            )
        bookmark = _source.describe_bookmark(recovery.source_path, project.name, record.commit)
    _source.check_bookmark_release(bookmark, source_commit)
    return bookmark


def _ordered_entries(
    entries: dict[str, PublicationEntry], graph: dict[str, tuple[int, tuple[str, ...]]]
) -> tuple[PublicationEntry, ...]:
    """Order known publications after descendants, using dates across tips."""
    ancestors = _catalog_ancestors(entries, graph)
    incoming = dict.fromkeys(entries, 0)
    for predecessors in ancestors.values():
        for parent in predecessors:
            incoming[parent] += 1

    def _priority(oid: str) -> tuple[int, str]:
        entry = entries[oid]
        when = entry.record.confirmed_at if entry.record is not None else entry.commit_time
        return (-int(when.timestamp()) if when is not None else 0, oid)

    ready = [_priority(oid) for oid, count in incoming.items() if count == 0]
    heapq.heapify(ready)
    ordered: list[PublicationEntry] = []
    while ready:
        _, oid = heapq.heappop(ready)
        ordered.append(entries[oid])
        for parent in ancestors[oid]:
            incoming[parent] -= 1
            if incoming[parent] == 0:
                heapq.heappush(ready, _priority(parent))
    return tuple(ordered)


def _parse_worktree_registration(block: bytes) -> tuple[Path, str | None, bool]:
    """Decode one NUL-separated porcelain registration."""
    location = None
    head = None
    detached = False
    for field in block.strip(b'\0').split(b'\0'):
        if field.startswith(b'worktree '):
            location = Path(os.fsdecode(field[9:]))
        elif field.startswith(b'HEAD '):
            raw_head = field[5:]
            if re.fullmatch(OID_HEX.encode(), raw_head) is not None:
                head = raw_head.decode('ascii')
        elif field == b'detached':
            detached = True
    if location is None or not location.is_absolute():
        raise PubanonError('Git returned malformed worktree registrations')
    return location, head, detached


def _registered_worktrees(source: Path) -> dict[Path, tuple[str | None, bool]]:
    """Read registered worktree locations, HEADs and detached state."""
    result = run_git(['worktree', 'list', '--porcelain', '-z'], cwd=source, check=False)
    if result.returncode != 0:
        raise PubanonError(
            'cannot inspect source worktree registrations', fact=git_failure_fact(result)
        )
    if result.stdout and not result.stdout.endswith(b'\0'):
        raise PubanonError('Git returned malformed worktree registrations')
    registered: dict[Path, tuple[str | None, bool]] = {}
    for block in result.stdout.split(b'\0\0'):
        if not block:
            continue
        location, head, detached = _parse_worktree_registration(block)
        if location in registered:
            raise PubanonError('Git returned malformed worktree registrations')
        registered[location] = head, detached
    return registered


def _rev_list(store: Path, roots: set[str], *, parents: bool) -> list[str]:
    """Walk only explicitly supplied publication roots."""
    if not roots:
        return []
    args = ['rev-list']
    if parents:
        args.extend(('--parents', '--timestamp'))
    args.extend(sorted(roots))
    result = run_git(['--git-dir', str(store.absolute()), *args], cwd=store, check=False)
    if result.returncode != 0:
        raise PubanonError('cannot read local publication history', fact=git_failure_fact(result))
    try:
        return result.stdout.decode('ascii').splitlines()
    except UnicodeDecodeError as exc:
        raise PubanonError('Git returned invalid publication history') from exc


def _publication_graph(store: Path, roots: set[str]) -> dict[str, tuple[int, tuple[str, ...]]]:
    """Read timestamps and parents for the known publication graph."""
    graph: dict[str, tuple[int, tuple[str, ...]]] = {}
    for line in _rev_list(store, roots, parents=True):
        timestamp, oid, *parents = line.split()
        if re.fullmatch(OID_HEX, oid) is None or any(
            re.fullmatch(OID_HEX, parent) is None for parent in parents
        ):
            raise PubanonError('Git returned invalid publication history')
        try:
            graph[oid] = int(timestamp), tuple(parents)
        except ValueError as exc:
            raise PubanonError('Git returned invalid publication history') from exc
    return graph


def _release_archive(paths: Paths, project: str, commit: str) -> None:
    """Remove this archive while retaining other listed ancestors."""
    if _candidate.publication_archive(paths, project, commit):
        graph = _publication_graph(_store.candidate_store_path(paths, project), {commit})
        deleted = _records.deleted_publications(paths, project)
        pending = list(graph.get(commit, (0, ()))[1])
        visited: set[str] = set()
        while pending:
            parent = pending.pop()
            if parent in visited:
                continue
            visited.add(parent)
            if parent in deleted:
                pending.extend(graph.get(parent, (0, ()))[1])
            else:
                _archive_publication(paths, project, parent)
        store = _store.candidate_store_path(paths, project)
        run_git(
            ['--git-dir', str(store.absolute()), 'update-ref', '--no-deref', '--stdin'],
            cwd=store,
            input_bytes=f'delete {_records.publication_ref(commit)} {commit}\n'.encode(),
        )


def _retained_dependencies(paths: Paths, project: str) -> tuple[set[str], set[str]]:
    """Collect frozen publication IDs and owned source locators needed for recovery."""
    commits: set[str] = set()
    bookmarks: set[str] = set()
    active = _records.load_candidate(paths, project)
    progress = _records.load_rewrite(paths, project)
    replayed = ()
    if active is not None:
        commits.add(active.commit)
        if active.source_bookmark is not None:
            bookmarks.add(active.source_bookmark.refname)
        replayed = active.replayed
        if active.replaces is not None:
            commits.update((active.replaces, *active.prestate_tags.values()))
            commits.update(oid for oid in (active.prestate_main, active.tip) if oid is not None)
            if active.replace_scope == 'all' and active.prestate_main is not None:
                commits.update(
                    _rev_list(
                        _store.candidate_store_path(paths, project),
                        {active.prestate_main},
                        parents=False,
                    )
                )
            elif active.replace_scope == 'one' and active.tip is None and progress is None:
                commits.update(
                    _store.replacement_descendants(
                        _store.candidate_store_path(paths, project),
                        active.replaces,
                        active.prestate_main,
                    )
                )
    if progress is not None:
        commits.update(
            (progress.correction, progress.replaces, progress.prestate_main, *progress.descendants)
        )
        replayed += progress.replayed
    for entry in replayed:
        commits.update((entry.old, entry.new))
        bookmarks.update(
            bookmark.refname
            for bookmark in (entry.original_bookmark, entry.source_bookmark)
            if bookmark is not None
        )
    return commits, bookmarks


def _delete_preflight(
    paths: Paths, project: ProjectConfig, entry: PublicationEntry
) -> _source.SourceBookmark | None:
    """Refuse stale records, candidate dependencies, and conflicting owned refs."""
    record = entry.record
    if _records.load_publication(paths, project.name, entry.commit) != record:
        raise PubanonError('published snapshot record changed before deleting')
    commits, bookmarks = _retained_dependencies(paths, project.name)
    if entry.commit in commits or (
        record is not None
        and record.source_bookmark is not None
        and record.source_bookmark.refname in bookmarks
    ):
        raise PubanonError(
            'local recovery evidence is required by an active snapshot or rewrite',
            recovery='Resolve the prepared snapshot before deleting this published snapshot.',
        )
    _candidate.publication_archive(paths, project.name, entry.commit)
    return _delete_source(project, record) if record is not None else None


def _worktree_guidance(
    paths: Paths,
    project: ProjectConfig,
    record: PublicationRecord,
    recovery: _source.SourceRecovery,
    source_commit: str,
) -> tuple[str, ...]:
    """Describe worktrees and available commands for a verified source."""
    source = recovery.source_path
    if source is None:
        return ()
    destination = (
        paths.project_data(project.name) / 'source-worktrees' / record.commit
    ).absolute()
    lines = [
        (
            f'{"Source input" if record.derivation else "Source"}: '
            f'{recovery.status} at {escape(path_text(source))}'
        ),
    ]
    if recovery.reason:
        lines.append(f'Source protection: {escape(recovery.reason)}')
    registered = _registered_worktrees(source)
    current = registered.get(destination)
    try:
        occupied = destination.exists() or destination.is_symlink()
        parent_conflict = destination.parent.is_symlink() or (
            destination.parent.exists() and not destination.parent.is_dir()
        )
    except OSError as exc:
        raise PubanonError('cannot inspect suggested source worktree path') from exc
    if parent_conflict:
        lines.append(
            'Source worktree parent is occupied or conflicting: '
            f'{escape(path_text(destination.parent))}'
        )
        return tuple(lines)
    if current is not None and occupied and current == (source_commit, True):
        lines.append(f'Matching detached source worktree: {escape(path_text(destination))}')
    elif current is not None or occupied:
        lines.append(
            f'Source worktree path is occupied or conflicting: {escape(path_text(destination))}'
        )
        return tuple(lines)
    else:
        command = shell_command(
            'git',
            '-C',
            str(source),
            'worktree',
            'add',
            '--detach',
            str(destination),
            source_commit,
        )
        if command is None:
            lines.append('Source path cannot be displayed as a safe runnable shell command.')
            return tuple(lines)
        lines.append(command)
    removal = shell_command('git', '-C', str(source), 'worktree', 'remove', str(destination))
    if removal is None:
        lines.append('Source path cannot be displayed as a safe runnable removal command.')
    else:
        lines.append(removal)
        lines.append('Removing this worktree leaves the main checkout and branches unchanged.')
    return tuple(lines)


def delete_guidance(
    paths: Paths, project: ProjectConfig, entry: PublicationEntry
) -> tuple[tuple[str, str], ...]:
    """Preflight cleanup under the project lock and describe its exact scope.

    Returns:
        Ordered label and value pairs for the terminal preview, with the
        abbreviated snapshot ID first and the version description second.

    Raises:
        PubanonError: Retained recovery dependencies or conflicting ownership
            prevent deletion, or required evidence cannot be read.
    """
    _delete_preflight(paths, project, entry)
    return (
        ('Snapshot', entry.commit[:12]),
        ('Version', escape(', '.join(entry.tags) or 'untagged')),
    )


def delete_publication(paths: Paths, project: ProjectConfig, entry: PublicationEntry) -> None:
    """Release owned preservation under the project lock with retry information.

    The caller obtains confirmation after `delete_guidance`. Ownership is
    checked again here and at each ref deletion. Recorded publications retain
    their recovery record until last. Recordless entries save the deletion
    before releasing their archive. Cleanup errors include recovery advice.

    Raises:
        PubanonError: Ownership checks fail or local cleanup is incomplete.
            Cleanup failures report completed work and remaining recovery.
        OperationCanceled: Cleanup was interrupted. The error reports completed
            work and remaining recovery.
        KeyboardInterrupt: Writing the relocated source locator was interrupted
            before replacement and before cleanup started.
    """
    bookmark = _delete_preflight(paths, project, entry)
    record = entry.record
    if record is None:
        completed: list[str] = []
        remaining = ['review directory', 'local deletion', 'archive bookmark']
        try:
            _inspection.clean_inspect(paths, project.name, commit=entry.commit)
            completed.append('review directory removed or absent')
            remaining.pop(0)
            _records.mark_publication_deleted(paths, project.name, entry.commit)
            completed.append('local deletion saved')
            remaining.pop(0)
            _release_archive(paths, project.name, entry.commit)
        except (PubanonError, OSError, KeyboardInterrupt) as exc:
            error_type = (
                OperationCanceled
                if isinstance(exc, (KeyboardInterrupt, OperationCanceled))
                else PubanonError
            )
            retry = project_command(
                project.name, 'delete', entry.commit, f'--project={project.name}'
            )
            raise error_type(
                'local preservation cleanup is incomplete',
                fact=(
                    f'Completed: {", ".join(completed) or "none"}. '
                    f'Remaining: {", ".join(remaining)}. {escape(str(exc))}'
                ),
                recovery=retry,
            ) from exc
        return
    if bookmark is not None and bookmark != record.source_bookmark:
        record = _records.relocate_publication_source(paths, project.name, record, bookmark)
    source_commit = _records.publication_source(record)
    if bookmark is not None and source_commit is None:
        raise PubanonError('source bookmark has no recorded source commit')
    completed = []
    remaining = [
        'review directory',
        'source bookmark',
        'archive bookmark',
        'private recovery record',
    ]
    path = _records.publication_path(paths, project.name, entry.commit)
    try:
        _inspection.clean_inspect(paths, project.name, commit=entry.commit)
        completed.append('review directory removed or absent')
        remaining.pop(0)
        if bookmark is not None and source_commit is not None:
            _source.remove_bookmark(bookmark, source_commit)
        completed.append(
            'source bookmark released' if bookmark is not None else 'no source bookmark recorded'
        )
        remaining.pop(0)
        _release_archive(paths, project.name, entry.commit)
        completed.append('archive bookmark released')
        remaining.pop(0)
        _records.mark_publication_deleted(paths, project.name, entry.commit)
        _filesystem.durable_unlink(path)
        completed.append('private recovery record removed')
    except (PubanonError, OSError, KeyboardInterrupt) as exc:
        error_type = (
            OperationCanceled
            if isinstance(exc, (KeyboardInterrupt, OperationCanceled))
            else PubanonError
        )
        if not path.exists():
            if 'private recovery record removed' not in completed:
                completed.append('private recovery record removed')
            raise error_type(
                'local preservation was removed; directory durability could not be confirmed',
                fact=f'Completed: {", ".join(completed)}. {escape(str(exc))}',
                recovery=(
                    'Check filesystem health. No further bookmark cleanup is needed; '
                    'an archived snapshot may no longer appear in local history.'
                ),
            ) from exc
        retry = project_command(project.name, 'delete', entry.commit, f'--project={project.name}')
        raise error_type(
            'local preservation cleanup is incomplete',
            fact=(
                f'Completed: {", ".join(completed) or "none"}. '
                f'Remaining: {", ".join(remaining)}. {escape(str(exc))}'
            ),
            recovery=retry,
        ) from exc


def inspect_publication(
    paths: Paths, project: str, entry: PublicationEntry, *, refresh: bool = False
) -> Path:
    """Materialize the selected saved commit without current candidate gates.

    A private record, when present, supplies the exact expected tree and
    content digest. Recordless publications can be inspected from their Git
    commit. Missing or conflicting saved objects are refused before
    replacement.

    The caller must hold the project lock for the complete operation.

    Args:
        paths: Paths derived for this command.
        project: Registered project name.
        entry: Publication whose saved commit is inspected.
        refresh: Replace the selected copy instead of refusing local edits.

    Returns:
        Path to the read-only review directory for the selected commit.

    Raises:
        PubanonError: The saved commit or objects are missing or inconsistent,
            the existing review copy has local edits without `refresh`, or the
            copy cannot be safely materialized.
    """
    if re.fullmatch(OID_HEX, entry.commit) is None:
        raise PubanonError('invalid published snapshot commit')
    store = _store.candidate_store_path(paths, project)
    if not store.exists():
        raise PubanonError(
            'published commit is unavailable', fact=entry.commit, recovery=_PUBLICATION_REPAIR
        )
    result = run_git(
        ['--git-dir', str(store.absolute()), 'cat-file', 'commit', entry.commit],
        cwd=store,
        check=False,
    )
    if result.returncode != 0:
        raise PubanonError(
            'published commit is unavailable', fact=entry.commit, recovery=_PUBLICATION_REPAIR
        )
    try:
        tree = _candidate.parse_commit_fields(result.stdout)[0]
    except PubanonError as exc:
        raise PubanonError('published commit has an invalid tree') from exc
    if entry.record is not None and tree != entry.record.tree:
        raise PubanonError('published tree conflicts with its record')
    snapshot = _source.read_snapshot(store, entry.commit, git_dir=store)
    if (
        entry.record is not None
        and _source.snapshot_digest(snapshot) != entry.record.snapshot_digest
    ):
        raise PubanonError('published files conflict with their record')
    try:
        return _inspection.materialize_snapshot(
            paths, project, entry.commit, snapshot, refresh=refresh
        )
    except PubanonError as error:
        if error.recovery == 'pubanon inspect --refresh':
            error.recovery = f'pubanon inspect --published {entry.commit} --refresh'
        raise


def preserve_previous_tip(paths: Paths, project: str, candidate: CandidateRecord) -> None:
    """Archive the previous main tip before a replacement or withdrawal.

    Ordinary publications and candidates without a previous tip do nothing.

    Raises:
        PubanonError: The previous publication archive cannot be verified or
            created.
    """
    if candidate.replaces is not None and candidate.prestate_main is not None:
        _archive_publication(paths, project, candidate.prestate_main)


def publications(
    paths: Paths, project: str, *, include_deleted: bool = False
) -> tuple[PublicationEntry, ...]:
    """List the union of confirmed records and operational published history.

    Candidate and repair references are never publication roots. Records whose
    Git objects are missing retain an unknown commit time.

    Args:
        paths: Local configuration and data locations.
        project: Registered project name.
        include_deleted: Include reachable history hidden by local deletion
            markers without restoring deleted records.

    Returns:
        Entries with descendants before ancestors. Among independent entries
        ready to list, newer confirmation times come first, using commit time
        as a fallback and object IDs to break ties.

    Raises:
        PubanonError: Records, deletion markers, archive ownership, or the
            publication graph cannot be read or validated.
    """
    records = {record.commit: record for record in _records.list_publications(paths, project)}
    main, current_tags = _candidate.published_refs(paths, project)
    store = _store.candidate_store_path(paths, project)
    ref_roots = set(current_tags.values())
    if main is not None:
        ref_roots.add(main)
    current = set(_rev_list(store, {main} if main else set(), parents=False))
    ref_roots.update(_archive_roots(paths, project))
    reachable = set(_rev_list(store, ref_roots, parents=False))
    available_records = {
        oid
        for oid in records
        if oid in reachable
        or (
            store.exists()
            and run_git(
                ['--git-dir', str(store.absolute()), 'cat-file', '-e', f'{oid}^{{commit}}'],
                cwd=store,
                check=False,
            ).returncode
            == 0
        )
    }
    graph = _publication_graph(store, ref_roots | available_records)
    deleted: set[str] = set() if include_deleted else _records.deleted_publications(paths, project)
    known = (reachable - deleted) | records.keys()
    tags: dict[str, set[str]] = {oid: set() for oid in known}
    for tag, oid in current_tags.items():
        if version_from_tag(tag) is not None and oid in tags:
            tags[oid].add(tag)
    for oid, record in records.items():
        if record.tag_intent is not None:
            tags[oid].add(record.tag_intent)
    withdrawn_by = {
        publication.commit: withdrawal.withdrawing
        for withdrawal in _withdrawals.load_withdrawals(paths, project)
        for publication in withdrawal.withdrawn
    }
    entries = {
        oid: PublicationEntry(
            oid,
            tuple(sorted(tags[oid])),
            datetime.fromtimestamp(graph[oid][0], UTC) if oid in graph else None,
            records.get(oid),
            main is not None and oid not in current,
            withdrawn_by.get(oid),
        )
        for oid in known
    }
    return _ordered_entries(entries, graph)


def record_publication(
    paths: Paths, project: ProjectConfig, candidate: CandidateRecord
) -> PublicationRecord:
    """Save tip proof first, then every frozen publication before local ref finalization.

    The caller confirms the exact transaction or verifies durable prior proof.
    Existing records retain their first confirmation time and must match all
    provenance fields. Independent archive and record writes are retryable.
    The caller must hold the project lock for the complete operation.

    Returns:
        The record for `candidate.commit`, which can differ from the replayed
        transaction tip whose proof is saved first.

    Raises:
        PubanonError: Retained objects or provenance cannot be verified, or an
            archive or confirmation record cannot be persisted. Earlier writes
            remain available for retry.
        KeyboardInterrupt: A record write was interrupted before replacement.
            Earlier archives and records remain.
    """
    _verification.verify_publication_objects(paths, project.name, candidate)
    commits = (candidate.commit, *(entry.new for entry in candidate.replayed))
    records: dict[str, PublicationRecord] = {}
    for commit in commits:
        existing = _records.load_publication(paths, project.name, commit)
        record = _candidate.publication_record(
            paths,
            project.name,
            candidate,
            commit,
            existing.confirmed_at if existing is not None else datetime.now(UTC),
        )
        if existing is not None and existing != record:
            raise PubanonError(
                'published snapshot record conflicts with snapshot provenance', fact=commit
            )
        _candidate.publication_archive(paths, project.name, commit)
        records[commit] = record
    tip = _records.candidate_tip(candidate)
    _archive_publication(paths, project.name, tip)
    _records.save_publication(paths, project.name, records[tip])
    for commit in commits:
        if commit != tip:
            _records.save_publication(paths, project.name, records[commit])
            _archive_publication(paths, project.name, commit)
    return records[candidate.commit]


def select_publication(
    paths: Paths,
    project: str,
    selector: str,
    *,
    include_deleted: bool = False,
    entries: Collection[PublicationEntry] | None = None,
) -> PublicationEntry:
    """Resolve only known publication tags, IDs, or recorded main.

    An operational tag target takes precedence over unrelated retained records
    carrying the same label.

    Args:
        paths: Paths derived for this command.
        project: Registered project name.
        selector: `latest` for recorded current main, or a supported release
            label or hexadecimal commit prefix.
        include_deleted: Include still-reachable commits hidden by local
            deletion markers. This cannot recover deleted records.
        entries: Reuse a catalog from `publications` with the same
            `include_deleted` setting, read under the same project lock.

    Raises:
        PubanonError: Local history cannot be read, or the selector is absent
            or ambiguous in that history.
    """
    if entries is None:
        entries = publications(paths, project, include_deleted=include_deleted)
    if selector == 'latest':
        main, _ = _candidate.published_refs(paths, project)
        if main is None:
            alternatives = ', '.join(
                entry.tags[0] if entry.tags else entry.commit[:12] for entry in entries
            )
            raise PubanonError(
                'latest published snapshot is unavailable without recorded main',
                recovery=f'Choose an explicit listed selector: {alternatives}'
                if alternatives
                else 'No published snapshots are recorded.',
            )
        match = next((entry for entry in entries if entry.commit == main), None)
        if match is not None:
            return match
        raise PubanonError(
            'latest published snapshot was deleted locally', recovery='pubanon list'
        )
    if version_from_tag(selector) is not None:
        matches = [entry for entry in entries if selector in entry.tags]
        _, current_tags = _candidate.published_refs(paths, project)
        current = current_tags.get(selector)
        if current is not None:
            matches = [entry for entry in matches if entry.commit == current]
    elif _OID_PREFIX.fullmatch(selector) is not None:
        matches = [entry for entry in entries if entry.commit.startswith(selector.lower())]
    else:
        matches = []
    if len(matches) == 1:
        return matches[0]
    if matches:
        raise PubanonError(
            'ambiguous published snapshot selector',
            fact=', '.join(
                f'{entry.commit} ({", ".join(entry.tags) or "untagged"})' for entry in matches
            ),
        )
    raise PubanonError('unknown published snapshot selector', fact=escape(selector))


def source_cleanup_guidance(project: ProjectConfig, entry: PublicationEntry) -> tuple[str, ...]:
    """Describe existing detached source worktrees without suggesting creation.

    Returns:
        Display lines pairing each preserved detached worktree with removal
        guidance, or an empty tuple when none can be identified.

    Raises:
        PubanonError: Available source worktree registrations cannot be read or
            are malformed.
    """
    record = entry.record
    if record is None or record.source_bookmark is None:
        return ()
    source_commit = _records.publication_source(record)
    if source_commit is None:
        return ()
    recovery = _source.source_recovery(
        record.source_bookmark, source_commit, relocated_source=project.source_path
    )
    if recovery.source_path is None:
        return ()
    lines: list[str] = []
    # Git lists the primary worktree first; only linked worktrees can be removed.
    linked = list(_registered_worktrees(recovery.source_path).items())[1:]
    for location, state in linked:
        if state != (source_commit, True) or not location.is_dir():
            continue
        label = 'source input' if record.derivation is not None else 'source'
        lines.append(
            f'Preserved {label} worktree (can still retain objects): {escape(path_text(location))}'
        )
        command = shell_command(
            'git', '-C', str(recovery.source_path), 'worktree', 'remove', str(location)
        )
        lines.append(
            command or 'Source path cannot be displayed as a safe runnable removal command.'
        )
    return tuple(lines)


def source_guidance(
    paths: Paths, project: ProjectConfig, entry: PublicationEntry
) -> tuple[str, ...]:
    """Describe complete-source recovery and user-managed worktree commands.

    Returns:
        Display lines with replay provenance when applicable, followed by
        source recovery details and worktree guidance or an explanation of why
        recovery is unavailable.

    Raises:
        PubanonError: Verified source worktree registrations or the suggested
            worktree location cannot be inspected.
    """
    record = entry.record
    if record is None:
        return ('Source: not recorded; the original source location cannot be verified.',)
    lines = ()
    if record.derivation is not None:
        derivation = record.derivation
        lines = (
            f'Original snapshot: {derivation.original}',
            f'Correction snapshot: {derivation.correction}',
            f'Source input: {derivation.original_source or "unknown"}',
            'The published files may differ from this source input after replaying changes.',
        )
    source_commit = _records.publication_source(record)
    if source_commit is None:
        return (
            *lines,
            'Source recovery unavailable: original source input is unknown.',
        )
    if record.source_bookmark is None:
        return (
            *lines,
            'Source recovery unavailable: source input location was not preserved.',
        )
    recovery = _source.source_recovery(
        record.source_bookmark, source_commit, relocated_source=project.source_path
    )
    if recovery.status == 'unavailable' or recovery.source_path is None:
        return (
            *lines,
            f'Recorded source repository: {display_path(record.source_bookmark.source_path)}',
            f'Source unavailable: {escape(recovery.reason or "source repository is missing")}',
        )
    return (
        *lines,
        *_worktree_guidance(paths, project, record, recovery, source_commit),
    )


def source_matches(
    project: ProjectConfig, entries: tuple[PublicationEntry, ...]
) -> dict[str, _source.SourceMatches]:
    """Find current source-history matches keyed by published snapshot ID.

    Derived publications match their original source input, as recorded in
    their provenance.

    Returns:
        Matches keyed by published snapshot ID, omitting missing source
        commits.

    Raises:
        PubanonError: The registered source history cannot be read.
    """
    sources = {
        entry.commit: source
        for entry in entries
        if entry.record is not None
        and (source := _records.publication_source(entry.record)) is not None
    }
    matches = _source.matching_commits(project.source_path, tuple(sources.values()))
    return {commit: matches[source] for commit, source in sources.items() if source in matches}


def refresh_source_tags(
    project: ProjectConfig,
    entries: tuple[PublicationEntry, ...],
    *,
    matches: Mapping[str, _source.SourceMatches] | None = None,
) -> tuple[str, ...]:
    """Refresh opted-in local source tags and return any actionable warnings.

    Current publications take precedence over superseded records for the same
    version. Retained original commits remain the targets until they leave
    current history; then the latest exact content match is used.
    If no match exists, the original source remains the target.

    Args:
        project: Project whose opted-in source tags are refreshed.
        entries: Publication entries from which tag targets are chosen.
        matches: Precomputed matches keyed by published snapshot ID, or `None`
            to compute them from `entries`.

    Returns:
        Unescaped warning messages for failed updates. The tuple is empty when
        tagging is disabled or there are no warnings.

    Raises:
        PubanonError: The source history cannot be read for matching.
    """
    if not project.source_tags:
        return ()
    if matches is None:
        matches = source_matches(project, entries)
    selected: dict[str, tuple[PublicationEntry, str]] = {}
    known: dict[str, list[str]] = {}
    for entry in sorted(entries, key=lambda entry: entry.replaced):
        if entry.record is None or (source := _records.publication_source(entry.record)) is None:
            continue
        for label in entry.tags or (entry.commit,):
            selected.setdefault(label, (entry, source))
            known.setdefault(label, []).append(source)
    warnings: list[str] = []
    for label, (entry, source) in selected.items():
        match = matches.get(entry.commit)
        target = (
            match.latest
            if match is not None and not match.original_reachable and match.latest is not None
            else source
        )
        try:
            _source.update_source_tag(project.source_path, label, target, known[label])
        except OperationCanceled:
            raise
        except (OSError, PubanonError) as exc:
            warnings.append(f'Could not update local source tag pubanon/{label}: {exc}')
    return tuple(warnings)
