"""Keep a private history of withdrawn publications and enforce their destination's tag rules."""

import re
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from pubanon._config import Paths, create_data_dirs, validate_host_segment
from pubanon._errors import PubanonError
from pubanon._run import OID_HEX
from pubanon._snapshots import _records, _store
from pubanon._snapshots._records import CandidateRecord
from pubanon._snapshots._withdrawal import WithdrawnPublication
from pubanon._terminal import escape, path_text
from pubanon._toml import toml_array, toml_string

__all__ = [
    'WithdrawalEntry',
    'check_withdrawal_entry',
    'load_withdrawals',
    'record_withdrawal',
    'refuse_withdrawn_candidate',
    'refuse_withdrawn_release',
    'refuse_withdrawn_tag_changes',
    'withdrawals_path',
    'withdrawn_names',
]

_INVALID = 'invalid withdrawal entry'
_OID = re.compile(OID_HEX)


@dataclass(frozen=True)
class WithdrawalEntry:
    """Record one published withdrawal at its original destination.

    Attributes:
        owner: Destination owner.
        repo: Destination repository name.
        withdrawing: Commit published in place of the withdrawn suffix.
        kept: Last commit retained on the old published line.
        withdrawn: Removed publications, oldest first, including untagged
            commits.
    """

    owner: str
    repo: str
    withdrawing: str
    kept: str
    withdrawn: tuple[WithdrawnPublication, ...]


def _entry_lines(entry: WithdrawalEntry) -> list[str]:
    """Encode one withdrawal with a nested table for each removed publication."""
    lines = [
        '[[withdrawals]]',
        f'owner = {toml_string(entry.owner)}',
        f'repo = {toml_string(entry.repo)}',
        f'withdrawing = {toml_string(entry.withdrawing)}',
        f'kept = {toml_string(entry.kept)}',
    ]
    for pub in entry.withdrawn:
        lines.extend(
            (
                '[[withdrawals.withdrawn]]',
                f'commit = {toml_string(pub.commit)}',
                f'tags = {toml_array(pub.tags)}',
            )
        )
    return lines


def _refuse_names(names: Iterable[str], withdrawn: dict[str, str], owner: str, repo: str) -> None:
    """Refuse the first affected name recorded as withdrawn at the destination."""
    for name in names:
        if name in withdrawn:
            raise PubanonError(
                f'{escape(name)} was withdrawn from {escape(owner)}/{escape(repo)}; '
                'a withdrawn version cannot be published again'
            )


def _string(value: object) -> str:
    """Read an exact string field from a withdrawal record."""
    if not isinstance(value, str):
        raise PubanonError(_INVALID)
    return value


def _validate_entry(entry: WithdrawalEntry) -> None:
    """Check destination coordinates, commit IDs and the names removed from each commit."""
    validate_host_segment('owner', entry.owner)
    validate_host_segment('repo', entry.repo)
    commits = (entry.kept, entry.withdrawing, *(pub.commit for pub in entry.withdrawn))
    if not entry.withdrawn or any(not _OID.fullmatch(oid) for oid in commits):
        raise PubanonError(_INVALID)
    if len(set(commits)) != len(commits):
        raise PubanonError(_INVALID)
    for publication in entry.withdrawn:
        _records.validate_record_tags(
            dict.fromkeys(publication.tags, publication.commit), _INVALID
        )


def _parse_entry(data: dict[str, object]) -> WithdrawalEntry:
    """Read a withdrawal and its ordered publications from closed TOML tables."""
    if data.keys() != {'owner', 'repo', 'withdrawing', 'kept', 'withdrawn'}:
        raise PubanonError(_INVALID)
    publications: list[WithdrawnPublication] = []
    for publication in _records.record_tables(data, 'withdrawn', _INVALID):
        if publication.keys() != {'commit', 'tags'}:
            raise PubanonError(_INVALID)
        publications.append(
            WithdrawnPublication(
                _string(publication['commit']),
                _records.record_strings(publication, 'tags', _INVALID),
            )
        )
    entry = WithdrawalEntry(
        _string(data['owner']),
        _string(data['repo']),
        _string(data['withdrawing']),
        _string(data['kept']),
        tuple(publications),
    )
    _validate_entry(entry)
    return entry


def _read_history(path: Path) -> tuple[WithdrawalEntry, ...]:
    """Read the closed TOML schema, distinguishing an absent record from a broken link."""
    try:
        with path.open('rb') as stream:
            data = tomllib.load(stream)
    except FileNotFoundError:
        if path.is_symlink():
            raise
        return ()
    if data.keys() != {'withdrawals'}:
        raise PubanonError(_INVALID)
    return tuple(
        _parse_entry(table) for table in _records.record_tables(data, 'withdrawals', _INVALID)
    )


def withdrawals_path(paths: Paths, project: str) -> Path:
    """Return the configured path to the project's private withdrawal history.

    Raises:
        PubanonError: The project name is invalid.
    """
    return _records.project_dir(paths, project) / 'withdrawals.toml'


def load_withdrawals(paths: Paths, project: str) -> tuple[WithdrawalEntry, ...]:
    """Return withdrawals in recording order, or an empty tuple when the file is absent.

    Raises:
        PubanonError: The project name is invalid or the history is unreadable
            or malformed.
    """
    path = withdrawals_path(paths, project)
    try:
        return _read_history(path)
    except (OSError, ValueError, RecursionError, PubanonError) as exc:
        raise PubanonError(
            'withdrawal record is unreadable', fact=escape(path_text(path))
        ) from exc


def check_withdrawal_entry(paths: Paths, project: str, entry: WithdrawalEntry) -> bool:
    """Check for an identical withdrawal before any destructive publication step.

    Returns:
        True for a recorded entry, false for a new withdrawing commit.

    Raises:
        PubanonError: The history cannot be read, the entry is invalid, or the
            same withdrawing commit has different facts.
    """
    found = False
    for existing in load_withdrawals(paths, project):
        if existing.withdrawing == entry.withdrawing:
            if existing != entry:
                raise PubanonError('withdrawal record conflicts with this withdrawal')
            found = True
    _validate_entry(entry)
    return found


def record_withdrawal(paths: Paths, project: str, entry: WithdrawalEntry) -> None:
    """Append a withdrawal while the caller holds the project lock.

    An identical entry needs no write, including after an interrupted
    finalization.

    Raises:
        PubanonError: The history conflicts, is unreadable, or cannot be saved,
            or the proposed entry is invalid.
        KeyboardInterrupt: The write was interrupted before replacement began.
    """
    if check_withdrawal_entry(paths, project, entry):
        return
    entries = (*load_withdrawals(paths, project), entry)
    path = withdrawals_path(paths, project)
    try:
        content = '\n'.join(line for item in entries for line in _entry_lines(item)) + '\n'
    except ValueError as exc:
        raise PubanonError('cannot save withdrawal record', fact=escape(path_text(path))) from exc
    create_data_dirs(paths, project)
    _records.write_record(
        path,
        content,
        'cannot save withdrawal record',
        'withdrawal record may have been saved',
        fact=escape(path_text(path)),
    )


def withdrawn_names(entries: Iterable[WithdrawalEntry], owner: str, repo: str) -> dict[str, str]:
    """Collect withdrawn tags for one GitHub repository.

    Args:
        entries: Recorded withdrawals in oldest-first order.
        owner: Repository owner, matched case-insensitively.
        repo: Repository name, matched case-insensitively.

    Returns:
        A mapping from tag to withdrawn commit ID. The last matching entry wins
        for each tag.
    """
    return {
        name: publication.commit
        for entry in entries
        if entry.owner.casefold() == owner.casefold() and entry.repo.casefold() == repo.casefold()
        for publication in entry.withdrawn
        for name in publication.tags
    }


def refuse_withdrawn_candidate(paths: Paths, project: str, record: CandidateRecord) -> None:
    """Check the candidate's resulting tags, including moves still pending replay.

    Raises:
        PubanonError: Required withdrawal or candidate history is unreadable,
            or the candidate would create or move a withdrawn name.
    """
    owner, repo = record.destination.owner, record.destination.repo
    before = record.prestate_tags
    withdrawn = withdrawn_names(load_withdrawals(paths, project), owner, repo)
    if record.replaces is None or record.tip is not None:
        _, after = _records.candidate_poststate(record)
    elif record.replace_scope == 'all':
        after = _records.replacement_poststate_tags(record, ())
    else:
        if record.tag_intent is not None and record.tag_intent not in before:
            _refuse_names((record.tag_intent,), withdrawn, owner, repo)
        if before.keys() & withdrawn.keys():
            moving = {record.replaces}
            if record.replaces != record.prestate_main:
                moving.update(
                    _store.replacement_descendants(
                        _store.candidate_store_path(paths, project),
                        record.replaces,
                        record.prestate_main,
                    )
                )
            _refuse_names((tag for tag in before if before[tag] in moving), withdrawn, owner, repo)
        return
    _refuse_names(
        (tag for tag, oid in after.items() if before.get(tag) != oid), withdrawn, owner, repo
    )


def refuse_withdrawn_release(paths: Paths, project: str, owner: str, repo: str, tag: str) -> None:
    """Require an eligible release name before creating or editing its page.

    Raises:
        PubanonError: The withdrawal record is unreadable or the destination
            has retired the requested tag.
    """
    withdrawn = withdrawn_names(load_withdrawals(paths, project), owner, repo)
    _refuse_names((tag,), withdrawn, owner, repo)


def refuse_withdrawn_tag_changes(
    paths: Paths,
    project: str,
    owner: str,
    repo: str,
    changes: Mapping[str, tuple[str | None, str | None]],
) -> None:
    """Check proposed tag changes against the destination's withdrawal history.

    Args:
        paths: Configured state paths.
        project: Registered project.
        owner: Destination owner.
        repo: Destination repository name.
        changes: Tag names with old and new commit IDs. `None` means absent.

    Raises:
        PubanonError: The history cannot be read or a withdrawn name would be
            created or moved.
    """
    withdrawn = withdrawn_names(load_withdrawals(paths, project), owner, repo)
    _refuse_names(
        (name for name, (old, new) in changes.items() if new is not None and old != new),
        withdrawn,
        owner,
        repo,
    )
