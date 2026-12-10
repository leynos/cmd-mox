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
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _matches(name: str, patterns: list[str]) -> bool:
    """Return whether ``name`` matches any setuptools discovery pattern."""
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns)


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
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    find = config["tool"]["setuptools"]["packages"]["find"]
    include = find.get("include", ["*"])
    exclude = find.get("exclude", [])
    namespaces = find.get("namespaces", True)
    found: list[str] = []
    pending = [ROOT]
    while pending:
        directory = pending.pop()
        for child in sorted(directory.iterdir()):
            if not child.is_dir() or "." in child.name:
                continue
            if not namespaces and not (child / "__init__.py").is_file():
                continue
            name = ".".join(child.relative_to(ROOT).parts)
            if _matches(name, include) and not _matches(name, exclude):
                found.append(name)
            pending.append(child)
    return found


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
