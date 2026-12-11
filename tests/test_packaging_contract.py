"""Contract tests for what the published distribution installs.

The 0.2.0 wheel installed a top-level ``tests`` package, and later builds
added ``scripts`` and ``examples``: generic names that shadow other projects'
modules in a user's ``site-packages``. These tests resolve the package list
from ``pyproject.toml``'s own discovery settings, so a configuration change
that lets a repository directory leak into the wheel fails here rather than
on PyPI.
"""

from __future__ import annotations

import fnmatch
import tomllib
import typing as typ
from pathlib import Path

if typ.TYPE_CHECKING:
    import collections.abc as cabc

ROOT = Path(__file__).resolve().parents[1]


def _matches(name: str, patterns: list[str]) -> bool:
    """Return whether ``name`` matches any setuptools discovery pattern."""
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns)


def _discovery_settings() -> dict[str, object]:
    """Return ``[tool.setuptools.packages.find]`` from ``pyproject.toml``."""
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return config["tool"]["setuptools"]["packages"]["find"]


def _is_package_dir(path: Path, *, namespaces: bool) -> bool:
    """Return whether setuptools would treat ``path`` as a package directory."""
    if not path.is_dir() or "." in path.name:
        return False
    return namespaces or (path / "__init__.py").is_file()


def _candidate_packages(*, namespaces: bool) -> cabc.Iterator[str]:
    """Yield every dotted package name discovery visits, depth-first."""
    pending = [ROOT]
    while pending:
        directory = pending.pop()
        for child in sorted(directory.iterdir()):
            if _is_package_dir(child, namespaces=namespaces):
                yield ".".join(child.relative_to(ROOT).parts)
                pending.append(child)


def _discovered_packages() -> list[str]:
    """Return the packages the ``pyproject.toml`` discovery settings select.

    This mirrors setuptools' ``packages.find`` discovery: a directory whose
    name contains no ``.`` is a package when it holds an ``__init__.py`` or,
    because ``pyproject.toml`` discovery defaults to ``namespaces = true``,
    whenever namespace packages are enabled. Discovery descends only into
    packages, and ``include``/``exclude`` are ``fnmatch`` patterns over dotted
    names. setuptools itself is only the build backend, so it is not
    importable from the test environment.

    Returns
    -------
    list[str]
        Dotted names of the packages a build would install.
    """
    find = _discovery_settings()
    include = typ.cast("list[str]", find.get("include", ["*"]))
    exclude = typ.cast("list[str]", find.get("exclude", []))
    namespaces = bool(find.get("namespaces", True))
    return [
        name
        for name in _candidate_packages(namespaces=namespaces)
        if _matches(name, include) and not _matches(name, exclude)
    ]


def test_distribution_installs_only_the_cmd_mox_package() -> None:
    """Every discovered package lives under the ``cmd_mox`` namespace."""
    leaked = sorted(
        name
        for name in _discovered_packages()
        if name != "cmd_mox" and not name.startswith("cmd_mox.")
    )
    assert not leaked, f"packages outside cmd_mox would be installed: {leaked}"


def test_distribution_still_ships_the_library() -> None:
    """Narrowing discovery must keep the library and its subpackages."""
    packages = set(_discovered_packages())
    missing = {"cmd_mox", "cmd_mox.ipc", "cmd_mox.record"} - packages
    assert not missing, f"library packages missing from the build: {sorted(missing)}"


def test_a_sibling_sharing_the_prefix_is_not_shipped() -> None:
    """``cmd_mox_tools`` must not ride along on a prefix pattern."""
    find = _discovery_settings()
    include = typ.cast("list[str]", find.get("include", ["*"]))
    exclude = typ.cast("list[str]", find.get("exclude", []))
    selected = _matches("cmd_mox_tools", include) and not _matches(
        "cmd_mox_tools", exclude
    )
    assert not selected, "a sibling named cmd_mox_tools would be installed"
