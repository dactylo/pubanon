import pytest

from pubanon._remote import _host


class ReleasePages:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, *pages: _host.GitHubRelease) -> None:
        self.pages = {page.identifier: page for page in pages}
        self.deletes: list[int] = []
        monkeypatch.setattr(_host, 'all_releases', self.listing)
        monkeypatch.setattr(_host, 'find_release_by_id', self.by_id)
        monkeypatch.setattr(_host, 'delete_release', self.delete)

    def delete(self, _dest: _host.Destination, identifier: int) -> bool:
        self.deletes.append(identifier)
        return self.pages.pop(identifier, None) is not None

    def listing(
        self, _dest: _host.Destination, *, deadline: float | None = None
    ) -> tuple[_host.GitHubRelease, ...]:
        del deadline
        return tuple(self.pages.values())

    def by_id(
        self, _dest: _host.Destination, identifier: int, *, deadline: float | None = None
    ) -> _host.GitHubRelease | None:
        del deadline
        return self.pages.get(identifier)
