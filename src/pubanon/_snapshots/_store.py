"""Locate and initialize project advisory bare stores."""

import re
from pathlib import Path

from pubanon._config import Paths, create_data_dirs, require_project_name
from pubanon._errors import PubanonError
from pubanon._run import OID_HEX, git_failure_fact, run_git


def _replacement_parent_graph(store: Path, main: str) -> dict[str, tuple[str, ...]]:
    """Read the parent graph once without requiring all earlier history to be linear."""
    result = run_git(
        ['--git-dir', str(store.absolute()), 'rev-list', '--parents', main],
        cwd=store,
        check=False,
    )
    if result.returncode != 0:
        raise PubanonError('cannot read local publication history', fact=git_failure_fact(result))
    graph: dict[str, tuple[str, ...]] = {}
    for line in result.stdout.splitlines():
        fields = line.split()
        if not fields or any(re.fullmatch(OID_HEX.encode(), field) is None for field in fields):
            raise PubanonError('Git returned invalid publication history')
        oid, *parents = (field.decode('ascii') for field in fields)
        if oid in graph:
            raise PubanonError('Git returned invalid publication history')
        graph[oid] = tuple(parents)
    return graph


def candidate_store_path(paths: Paths, project: str) -> Path:
    """Return one project's advisory bare-store path without creating it.

    Args:
        paths: Derived pubanon configuration and data paths.
        project: Registered project name.

    Returns:
        Path to the project's advisory bare Git repository.

    Raises:
        PubanonError: The project name is invalid.
    """
    require_project_name(project)
    return paths.project_data(project) / 'store.git'


def replacement_descendants(store: Path, selected: str, main: str | None) -> tuple[str, ...]:
    """Check linear ancestry from `main` through the selected commit, inclusive.

    Args:
        store: Bare publication store holding the selected history.
        selected: Published commit whose descendants will be replayed.
        main: Published main tip, or `None` when nothing has been published.

    Returns:
        Descendants in oldest-first order, excluding `selected`; empty when
        `selected` equals `main`.

    Raises:
        PubanonError: The tip is missing, history cannot be read, `selected` is
            outside the ancestry of `main`, or a merge occurs from the tip
            through `selected`.
    """
    if main is None:
        raise PubanonError('nothing to replace; this would be the first publication')
    graph = _replacement_parent_graph(store, main)
    chain: list[str] = []
    seen: set[str] = set()
    current = main
    while True:
        if current in seen or current not in graph:
            raise PubanonError('Git returned invalid publication history')
        seen.add(current)
        parents = graph[current]
        if len(parents) > 1:
            raise PubanonError('replacement history is not linear')
        if current == selected:
            return tuple(reversed(chain))
        chain.append(current)
        if not parents:
            raise PubanonError('selected replacement is outside published main history')
        current = parents[0]


def store_path(paths: Paths, project: str) -> Path:
    """Create and return one project's advisory bare store.

    Args:
        paths: Derived pubanon configuration and data paths.
        project: Registered project name.

    Returns:
        Path to the initialized bare Git repository.

    Raises:
        PubanonError: The store cannot be initialized.
    """
    store = candidate_store_path(paths, project)
    if store.exists():
        return store
    create_data_dirs(paths, project)
    result = run_git(['init', '--bare', str(store)], cwd=None, check=False)
    if result.returncode != 0:
        raise PubanonError('cannot initialize snapshot store', fact=git_failure_fact(result))
    return store
