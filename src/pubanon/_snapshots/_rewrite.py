"""Resume frozen publication-history replay without changing published refs."""

import time
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Literal

from pubanon import _filesystem
from pubanon._config import GlobalConfig, Paths, ProjectConfig, fingerprint
from pubanon._errors import PubanonError
from pubanon._run import run_git
from pubanon._snapshots import (
    _candidate,
    _conflicts,
    _history,
    _records,
    _source,
    _store,
    _verification,
    _withdrawals,
)
from pubanon._snapshots._records import (
    CandidateRecord,
    ReplayEntry,
    Resolution,
    RewritePause,
    RewriteRecord,
)


def _clear_pause(paths: Paths, project: str, store: Path) -> None:
    """Remove completed pause artifacts while keeping replay evidence for retry."""
    directory = _records.rewrite_directory(paths, project)
    try:
        _filesystem.remove_tree(directory)
    except OSError as exc:
        raise PubanonError('cannot clean completed rewrite export') from exc
    old = _candidate.read_ref(store, _candidate.REWRITE_MERGED_REF)
    if old is not None:
        run_git(
            [
                '--git-dir',
                str(store.absolute()),
                'update-ref',
                '--no-deref',
                '-d',
                _candidate.REWRITE_MERGED_REF,
                old,
            ],
            cwd=store,
        )


def _commit_replay(store: Path, g: GlobalConfig, old: str, base: str, tree: str) -> str:
    """Create a commit even when replay produced no file changes."""
    _tree, _parents, date, message = _candidate.commit_fields(store, old)
    env = _candidate.identity_env(
        g, author_date=date.decode('ascii'), committer_date=f'{int(time.time())} +0000'
    )
    result = run_git(
        ['--git-dir', str(store.absolute()), 'commit-tree', tree, '-p', base],
        cwd=store,
        input_bytes=message,
        env_extra=env,
    )
    return _source.parse_oid(result.stdout, 'Git returned an invalid replay commit ID')


def _complete(record: CandidateRecord, progress: RewriteRecord) -> CandidateRecord:
    """Derive the final candidate only from frozen tags and the exact saved mapping."""
    return replace(
        record,
        tip=progress.replayed[-1].new if progress.replayed else record.commit,
        poststate_tags=_records.replacement_poststate_tags(record, progress.replayed),
        replayed=progress.replayed,
    )


def _merge(store: Path, progress: RewriteRecord) -> _conflicts.MergeResult:
    """Merge exactly the next frozen descendant onto the saved new base."""
    index = len(progress.replayed)
    old = progress.descendants[index]
    parent = progress.replaces if index == 0 else progress.descendants[index - 1]
    base = progress.replayed[-1].new if progress.replayed else progress.correction
    return _conflicts.parse_merge_result(
        run_git(
            [
                '--git-dir',
                str(store.absolute()),
                'merge-tree',
                '--write-tree',
                '--merge-base',
                parent,
                '-z',
                '--messages',
                base,
                old,
            ],
            cwd=store,
            check=False,
        )
    )


def _remove_completed_rewrite_record(paths: Paths, project: str) -> None:
    """Report a failed final record removal with the safe retry command."""
    try:
        _records.rewrite_path(paths, project).unlink()
    except OSError as exc:
        raise PubanonError(
            'cannot clean completed rewrite record',
            recovery='pubanon prepare --continue',
        ) from exc


def _save_progress(
    paths: Paths, project: str, record: CandidateRecord, progress: RewriteRecord
) -> None:
    """Refuse withdrawn tag moves before retaining any replay decision."""
    _withdrawals.refuse_withdrawn_candidate(paths, project, record)
    _records.save_rewrite(paths, project, progress)


def _source_entry(
    paths: Paths, project: str, old: str, new: str, resolutions: tuple[Resolution, ...]
) -> ReplayEntry:
    """Capture available old provenance without consulting current source settings."""
    publication = _records.load_publication(paths, project, old)
    source = None
    bookmark = None
    if publication is not None:
        source = _records.publication_source(publication)
        bookmark = publication.source_bookmark
    return ReplayEntry(old, new, source, bookmark, resolutions=resolutions)


def _update_ref(store: Path, ref: str, new: str, old: str | None) -> None:
    """Install a retention ref only if its observed old value remains unchanged."""
    run_git(
        [
            '--git-dir',
            str(store.absolute()),
            'update-ref',
            '--no-deref',
            ref,
            new,
            old or '0' * len(new),
        ],
        cwd=store,
    )


def _retain_pause(store: Path, progress: RewriteRecord) -> None:
    """Restore the exact pending tree if its ref was not installed before interruption."""
    pause = progress.pause
    if pause is None:
        raise PubanonError('rewrite pause is missing')
    current = _candidate.read_ref(store, _candidate.REWRITE_MERGED_REF)
    if current is not None and current != pause.tree:
        raise PubanonError('rewrite merged-tree ref conflicts with saved pause')
    if current is None:
        if (
            run_git(
                ['--git-dir', str(store.absolute()), 'cat-file', '-e', pause.tree],
                cwd=store,
                check=False,
            ).returncode
            != 0
        ):
            merged = _merge(store, progress)
            if (
                not merged.conflicted
                or merged.tree != pause.tree
                or _conflicts.expand_conflicts(store, merged) != pause.conflicts
            ):
                raise PubanonError('saved rewrite pause cannot be reconstructed')
        _update_ref(store, _candidate.REWRITE_MERGED_REF, pause.tree, None)
    merged = _conflicts.MergeResult(pause.tree, conflicted=True, conflicts=pause.conflicts)
    if _conflicts.expand_conflicts(store, merged) != pause.conflicts:
        raise PubanonError('saved rewrite decision paths changed')


def _replay_loop(
    paths: Paths,
    g: GlobalConfig,
    p: ProjectConfig,
    record: CandidateRecord,
    progress: RewriteRecord,
) -> RewriteRecord:
    """Append durable completed steps until the chain finishes or exports a pause."""
    store = _store.candidate_store_path(paths, p.name)
    while len(progress.replayed) < len(progress.descendants):
        resolutions = ()
        tree = None
        if progress.phase == 'replaying':
            _clear_pause(paths, p.name, store)
            merged = _merge(store, progress)
            tree = merged.tree
            if merged.conflicted:
                pause = RewritePause(
                    progress.descendants[len(progress.replayed)],
                    tree,
                    _conflicts.expand_conflicts(store, merged),
                )
                progress = replace(progress, phase='exporting', pause=pause)
                _save_progress(paths, p.name, record, progress)
        if progress.phase in {'exporting', 'awaiting'}:
            _retain_pause(store, progress)
            if progress.pause is None:
                raise PubanonError('rewrite pause is missing')
            directory = _records.rewrite_directory(paths, p.name)
            if progress.phase == 'exporting':
                _conflicts.export_conflicts(store, directory, progress.pause)
                _save_progress(paths, p.name, record, replace(progress, phase='awaiting'))
                return progress
            tree, resolutions = _conflicts.read_resolutions(store, directory, progress.pause)
        if tree is None:
            raise PubanonError('rewrite phase did not produce a tree')
        old = progress.descendants[len(progress.replayed)]
        base = progress.replayed[-1].new if progress.replayed else progress.correction
        new = _commit_replay(store, g, old, base, tree)
        entry = _source_entry(paths, p.name, old, new, resolutions)
        _update_ref(store, _candidate.CANDIDATE_REF, new, base)
        progress = replace(
            progress, replayed=(*progress.replayed, entry), phase='replaying', pause=None
        )
        _save_progress(paths, p.name, record, progress)
        _clear_pause(paths, p.name, store)
    return progress


def continue_rewrite(
    paths: Paths, g: GlobalConfig, p: ProjectConfig, *, env: Mapping[str, str]
) -> CandidateRecord:
    """Resume retained replacement progress, returning a complete candidate or explicit pause.

    The caller holds the project lock. An incomplete returned candidate has a
    durable awaiting-resolution record and export. Calling while awaiting
    validates user decisions. Calling while exporting only restores the export.
    No source lookup or host operation is performed.

    Raises:
        PubanonError: Saved progress, current configuration or gates, conflict
            decisions, replay, or cleanup fails.
        KeyboardInterrupt: A progress, conflict export or candidate write was
            interrupted. The retained ref can be ahead of saved progress.
    """
    record = _records.load_candidate(paths, p.name)
    progress = _records.load_rewrite(paths, p.name)
    if record is None or record.replaces is None:
        raise PubanonError('no rewrite is in progress')
    recovery = _verification.reprepare_advice(record, project=p.name)
    if fingerprint(g, p) != record.fingerprint:
        raise PubanonError(
            'the configuration changed after the snapshot was prepared',
            recovery=recovery,
        )
    store = _store.candidate_store_path(paths, p.name)
    if record.tip is not None:
        if progress is None:
            raise PubanonError('no rewrite is in progress')
        if (
            progress.correction != record.commit
            or progress.replaces != record.replaces
            or progress.prestate_main != record.prestate_main
            or progress.replayed != record.replayed
            or progress.descendants != tuple(entry.old for entry in record.replayed)
        ):
            raise PubanonError('rewrite record conflicts with completed snapshot')
        _withdrawals.refuse_withdrawn_candidate(paths, p.name, record)
        _verification.verify_retained_candidate(paths, g, p, record, env=env)
        _clear_pause(paths, p.name, store)
        _remove_completed_rewrite_record(paths, p.name)
        return record
    if progress is None:
        if record.prestate_main is None:
            raise PubanonError('rewrite publication base is missing')
        descendants = _store.replacement_descendants(store, record.replaces, record.prestate_main)
        progress = RewriteRecord(
            record.commit, record.replaces, record.prestate_main, descendants, 'replaying'
        )
        _save_progress(paths, p.name, record, progress)
    else:
        # A saved replay may predate the destination's withdrawal history.
        _withdrawals.refuse_withdrawn_candidate(paths, p.name, record)
    anchor = _verification.verify_rewrite_progress(paths, p.name, record, progress)
    base = progress.replayed[-1].new if progress.replayed else record.commit
    if anchor != base:
        _update_ref(store, _candidate.CANDIDATE_REF, base, anchor)
    progress = _replay_loop(paths, g, p, record, progress)
    if progress.phase == 'exporting':
        return record
    _clear_pause(paths, p.name, store)
    complete = _complete(record, progress)
    _withdrawals.refuse_withdrawn_candidate(paths, p.name, complete)
    # Save completed replay first so a failed proof remains resumable with prepare --continue.
    _records.save_candidate(paths, p.name, complete)
    _verification.verify_retained_candidate(paths, g, p, complete, env=env)
    _remove_completed_rewrite_record(paths, p.name)
    return complete


def resolve_replacement(
    paths: Paths, project: str, selector: str
) -> tuple[str, Literal['one', 'all']]:
    """Resolve a replacement selector on the current published main line.

    Args:
        paths: Local configuration and data locations.
        project: Registered project name.
        selector: `all` for a fresh root, or `latest`, a release tag or a
            commit prefix for a correction. Locally deleted entries still
            reachable on the published line can be selected.

    Returns:
        The current tip and `all`, or the selected commit ID and `one`.

    Raises:
        PubanonError: Published history is unavailable, the selector is unknown
            or ambiguous, or the selected commit is outside the linear ancestry
            of main.
    """
    main, _ = _candidate.published_refs(paths, project)
    if main is None:
        raise PubanonError('nothing to replace; this would be the first publication')
    selected = (
        main
        if selector == 'all'
        else _history.select_publication(paths, project, selector, include_deleted=True).commit
    )
    _store.replacement_descendants(_store.candidate_store_path(paths, project), selected, main)
    return selected, 'all' if selector == 'all' else 'one'
