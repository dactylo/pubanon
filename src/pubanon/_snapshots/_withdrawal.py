"""Derive the published commits and tags affected by a release withdrawal."""

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from pubanon._changelog import version_from_tag, version_key
from pubanon._errors import PubanonError
from pubanon._run import git_failure_fact, run_git
from pubanon._terminal import escape

__all__ = [
    'Withdrawal',
    'WithdrawnPublication',
    'derive_withdrawal',
    'split_withdrawal',
    'tag_order',
    'withdrawal_poststate',
]


@dataclass(frozen=True)
class WithdrawnPublication:
    """Identify a removed publication by its commit and tags in display order."""

    commit: str
    tags: tuple[str, ...]


@dataclass(frozen=True)
class Withdrawal:
    """Describe the published state on each side of a kept commit.

    Attributes:
        kept: Last published commit to keep.
        withdrawn: One or more later publications, oldest first.
        kept_tags: Published tag names and commit IDs retained unchanged.
        withdrawn_tags: Published tag names and commit IDs to remove.
    """

    kept: str
    withdrawn: tuple[WithdrawnPublication, ...]
    kept_tags: dict[str, str]
    withdrawn_tags: dict[str, str]


def _tag_key(tag: str) -> tuple[bool, tuple[int, ...], str]:
    """Sort versions numerically before aliases ordered by name."""
    version = version_from_tag(tag)
    if version is None:
        return True, (), tag
    return False, version_key(version), tag


def tag_order(tags: Iterable[str]) -> tuple[str, ...]:
    """Order strict release tags by increasing version, followed by other names alphabetically."""
    return tuple(sorted(tags, key=_tag_key))


def split_withdrawal(
    kept: str, descendants: Sequence[str], tags: Mapping[str, str], kept_side: Collection[str]
) -> Withdrawal:
    """Partition published tags and list every publication after the kept commit.

    Args:
        kept: Commit ID of the last publication to keep.
        descendants: Commit IDs after `kept` on published main, oldest first.
        tags: Published tag names mapped to commit IDs.
        kept_side: Commit IDs at or before `kept`; only tagged IDs need
            membership.

    Raises:
        PubanonError: The kept commit is the tip or a tag is outside the
            published line.
    """
    if not descendants:
        release_tags = (
            tag for tag, oid in tags.items() if oid == kept and version_from_tag(tag) is not None
        )
        label = max(release_tags, key=_tag_key, default=kept[:12])
        raise PubanonError(f'nothing is published after {label}; use pubanon prepare')

    by_commit: dict[str, list[str]] = {oid: [] for oid in descendants}
    kept_tags: dict[str, str] = {}
    withdrawn_tags: dict[str, str] = {}
    for tag, oid in tags.items():
        if oid in by_commit:
            by_commit[oid].append(tag)
            withdrawn_tags[tag] = oid
        elif oid in kept_side:
            kept_tags[tag] = oid
        else:
            raise PubanonError('published tag points outside the published main line', fact=tag)
    withdrawn = tuple(
        WithdrawnPublication(oid, tag_order(names)) for oid, names in by_commit.items()
    )
    return Withdrawal(kept, withdrawn, kept_tags, withdrawn_tags)


def derive_withdrawal(
    store: Path, kept: str, descendants: Sequence[str], tags: Mapping[str, str]
) -> Withdrawal:
    """Use the candidate store to identify tags retained on the published line.

    Args:
        store: Candidate Git repository holding the published objects.
        kept: Commit ID of the last publication to keep.
        descendants: Commit IDs after `kept` on published main, oldest first.
        tags: Published tag names mapped to commit IDs.

    Raises:
        PubanonError: Git cannot read ancestry, the kept commit is the tip, or
            a tag is outside the published line.
    """
    kept_side: set[str] = set()
    for oid in dict.fromkeys(tags.values()):
        result = run_git(['merge-base', '--is-ancestor', oid, kept], cwd=store, check=False)
        if result.returncode == 0:
            kept_side.add(oid)
        elif result.returncode != 1:
            raise PubanonError('cannot read published tag ancestry', fact=git_failure_fact(result))
    return split_withdrawal(kept, descendants, tags, kept_side)


def withdrawal_poststate(
    withdrawal: Withdrawal, commit: str, tag_intent: str | None
) -> dict[str, str]:
    """Return the retained tags plus the optional tag for the new publication.

    Args:
        withdrawal: Partition of the existing publications and tags.
        commit: New snapshot's commit ID.
        tag_intent: New tag name, or `None` for an untagged publication.

    Raises:
        PubanonError: One resulting tag name is a path prefix of another.
    """
    tags = withdrawal.kept_tags.copy()
    if tag_intent is not None:
        tags[tag_intent] = commit
    for tag in tags:
        prefix, _, _ = tag.rpartition('/')
        while prefix:
            if prefix in tags:
                raise PubanonError(
                    f'tag {escape(prefix)} conflicts with {escape(tag)}',
                    recovery='choose another version',
                )
            prefix, _, _ = prefix.rpartition('/')
    return tags
