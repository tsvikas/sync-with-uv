"""sync-with-uv: Sync '.pre-commit-config.yaml' or 'prek.toml' from 'uv.lock'."""

import re
import tomllib
from pathlib import Path
from typing import Literal, NamedTuple

from sync_with_uv.dependency_line import DepLineChange, sync_dependency_line
from sync_with_uv.frozen_rev import find_frozen_tag, resolve_tag
from sync_with_uv.repo_data import repo_to_package, repo_to_version_template


class Changes(NamedTuple):
    """The changes made to a config, split by code path.

    ``repos`` maps a package name to True (rev already correct), False (repo not
    linked to a uv.lock package) or a (old_rev, new_rev) tuple, and a repo URL
    to False when it has no package mapping. ``lines`` maps a 1-based line
    number to the :class:`DepLineChange` applied to that dependency line.
    """

    repos: dict[str, bool | tuple[str, str]]
    lines: dict[int, DepLineChange]


def load_uv_lock(filename: Path) -> dict[str, str]:
    """Load package versions from uv.lock file.

    Args:
        filename: Path to uv.lock file.

    Returns:
        Mapping of package names to their versions.
    """
    with filename.open("rb") as f:
        toml_data = tomllib.load(f)
    return (
        {
            package["name"]: package["version"]
            for package in toml_data["package"]
            if "version" in package
        }
        if "package" in toml_data
        else {}
    )


def _repo_header_package(
    repo_url: str,
    uv_data: dict[str, str],
    skip_repos: set[str],
    user_repo_mappings: dict[str, str] | None,
    repo_changes: dict[str, bool | tuple[str, str]],
) -> str | None:
    """Resolve the package linked to a repo header.

    Records unmanaged repos and packages absent from uv.lock in *repo_changes*.

    Returns:
        The package name to sync the repo's ``rev`` against, or ``None`` when
        the repo has no linked package in uv.lock.
    """
    package = repo_to_package(repo_url, user_repo_mappings)
    if not package:
        if repo_url not in skip_repos:
            repo_changes[repo_url] = False
        return None
    if package not in uv_data:
        repo_changes[package] = False
    return package


def _sync_rev_line(
    line: str,
    rev_span: tuple[int, int],
    repo_url: str,
    version: str,
    version_template: str | None,
) -> tuple[str, bool | tuple[str, str]]:
    """Sync a ``rev`` line with a version from uv.lock.

    A frozen revision (a commit hash with a ``# frozen: <tag>`` comment) stays
    frozen: its tag is compared with the version, and the hash is looked up in
    the remote repository only if the tag has to change.

    Returns:
        The synced line, and its entry for :attr:`Changes.repos`.
    """
    rev_start, rev_end = rev_span
    frozen_span = find_frozen_tag(line, rev_end, line[rev_start:rev_end])
    version_start, version_end = frozen_span or rev_span
    current_version = line[version_start:version_end]
    if version_template is None:
        version_template = (
            "v${version}" if current_version.startswith("v") else "${version}"
        )
    target_version = version_template.replace("${version}", version)
    if current_version == target_version:
        return line, True
    line_fixed = line[:version_start] + target_version + line[version_end:]
    if frozen_span:
        # The comment is after the hash, so the hash is still in its place.
        commit_hash = resolve_tag(repo_url, target_version)
        line_fixed = line_fixed[:rev_start] + commit_hash + line_fixed[rev_end:]
    return line_fixed, (current_version, target_version)


def process_config_text(
    config_text: str,
    uv_data: dict[str, str],
    *,
    config_format: Literal["yaml", "toml"],
    user_repo_mappings: dict[str, str] | None = None,
    user_version_mappings: dict[str, str] | None = None,
) -> tuple[str, Changes]:
    """Process config text and sync versions with uv.lock.

    Shared implementation for both .pre-commit-config.yaml and prek.toml.

    The ``rev`` field of every repo linked to a uv.lock package is synced.
    A ``rev`` frozen to a commit hash stays frozen, which needs network access
    when its version changes.
    In addition, any dependency line (such as an ``additional_dependencies``
    entry) that carries a ``# sync-with-uv`` pragma comment is pinned to the
    exact uv.lock version, adding an ``==`` specifier if the dependency has
    none. The pragma is a strict opt-in: an annotated line must be a dependency
    whose package is in uv.lock, otherwise a :class:`ValueError` is raised.

    Args:
        config_text: Raw config file content.
        uv_data: Package name to version mapping from uv.lock.
        config_format: Either "yaml" for .pre-commit-config.yaml
            or "toml" for prek.toml.
        user_repo_mappings: Optional user repo-to-package mappings.
        user_version_mappings: Optional user repo-to-version-template mappings.

    Returns:
        Tuple of (updated_config_text, changes), where ``changes`` is a
        :class:`Changes` with ``repos`` (per-package ``rev`` results) and
        ``lines`` (per-line-number dependency-pin results). The two code paths
        are kept separate so that a package synced on several dependency lines
        is reported once per line rather than collapsed to a single entry.

    Raises:
        ValueError: If a ``# sync-with-uv`` line has no dependency to sync, or
            its package is not present in uv.lock. Also if the commit hash of
            a frozen ``rev`` cannot be found.
    """
    repo_header_re = {
        "yaml": re.compile(r"^\s*-\s*repo\s*:\s*(?P<repo_url>\S*).*$"),
        "toml": re.compile(r"""^\s*repo\s*=\s*(['"])(?P<repo_url>[^'"]*)\1.*$"""),
    }[config_format]
    repo_rev_re = {
        # Keep YAML quote delimiters outside the revision span, as for TOML.
        "yaml": re.compile(
            r"""^\s*rev\s*:\s*(?P<quote>['"]?)(?P<repo_rev>\S*?)"""
            r"(?P=quote)(?=\s|$).*$"
        ),
        "toml": re.compile(r"""^\s*rev\s*=\s*(['"])(?P<repo_rev>[^'"]*)\1.*$"""),
    }[config_format]
    skip_repos = {
        "yaml": {"local", "meta"},
        "toml": {"local", "meta", "builtin"},
    }[config_format]
    lines = config_text.splitlines(keepends=True)
    new_lines: list[str] = []
    repo_url: str | None = None
    package: str | None = None
    repo_changes: dict[str, bool | tuple[str, str]] = {}
    dep_changes: dict[int, DepLineChange] = {}
    dep_errors: list[str] = []
    for line_number, line in enumerate(lines, start=1):
        if repo_header := repo_header_re.match(line):
            repo_url = repo_header.group("repo_url")
            package = _repo_header_package(
                repo_url, uv_data, skip_repos, user_repo_mappings, repo_changes
            )
        elif package and package in uv_data and (repo_rev := repo_rev_re.match(line)):
            assert repo_url is not None  # noqa: S101
            line_fixed, repo_changes[package] = _sync_rev_line(
                line,
                repo_rev.span("repo_rev"),
                repo_url,
                uv_data[package],
                repo_to_version_template(repo_url, user_version_mappings),
            )
            new_lines.append(line_fixed)
            continue  # don't add the line twice
        elif (dep_result := sync_dependency_line(line, uv_data)) is not None:
            if isinstance(dep_result, str):
                dep_errors.append(f"line {line_number}: {dep_result}")
                new_lines.append(line)
            else:
                line_fixed, dep_changes[line_number] = dep_result
                new_lines.append(line_fixed)
            continue  # don't add the line twice
        new_lines.append(line)

    if dep_errors:
        msg = "invalid '# sync-with-uv' dependencies:\n  " + "\n  ".join(dep_errors)
        raise ValueError(msg)
    return "".join(new_lines), Changes(repo_changes, dep_changes)
