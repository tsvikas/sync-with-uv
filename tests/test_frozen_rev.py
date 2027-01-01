"""Revisions frozen to a commit hash stay frozen."""

import os
import subprocess
from pathlib import Path
from typing import Literal

import pytest

from sync_with_uv import sync_with_uv
from sync_with_uv.cli import app
from sync_with_uv.sync_with_uv import process_config_text

OLD_HASH = "a" * 40


def _git(repo: Path, *args: str) -> str:
    identity = {
        f"GIT_{role}_{key}": value
        for role in ("AUTHOR", "COMMITTER")
        for key, value in {"NAME": "Test", "EMAIL": "test@example.com"}.items()
    }
    return subprocess.run(
        ["git", *args],  # noqa: S607
        cwd=repo,
        env=os.environ | identity | {"GIT_CONFIG_GLOBAL": os.devnull},
        capture_output=True,
        check=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def hook_repo(tmp_path: Path) -> tuple[str, str]:
    """Create a repo with two tags on one commit, and return its URL and hash."""
    repo = tmp_path / "tool"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "commit", "--allow-empty", "-m", "release")
    _git(repo, "tag", "v2.0.0")
    _git(repo, "tag", "-a", "v3.0.0", "-m", "annotated")
    return repo.as_uri(), _git(repo, "rev-parse", "HEAD")


def _config(url: str, rev: str, tag: str) -> str:
    return f"repos:\n  - repo: {url}\n    rev: {rev}  # frozen: {tag}\n"


@pytest.mark.parametrize(
    "version", ["2.0.0", "3.0.0"], ids=["lightweight", "annotated"]
)
@pytest.mark.parametrize("quote", ["", "'", '"'])
def test_frozen_rev_is_updated(
    hook_repo: tuple[str, str], version: str, quote: str
) -> None:
    url, commit_hash = hook_repo
    result, changes = process_config_text(
        _config(url, f"{quote}{OLD_HASH}{quote}", "v1.0.0"),
        {"tool": version},
        config_format="yaml",
        user_repo_mappings={url: "tool"},
    )
    assert result == _config(url, f"{quote}{commit_hash}{quote}", f"v{version}")
    assert changes.repos == {"tool": ("v1.0.0", f"v{version}")}


def test_frozen_rev_is_updated_in_toml(hook_repo: tuple[str, str]) -> None:
    url, commit_hash = hook_repo
    config = f'[[repos]]\nrepo = "{url}"\nrev = "{OLD_HASH}"  # frozen: v1.0.0\n'
    result, _ = process_config_text(
        config,
        {"tool": "2.0.0"},
        config_format="toml",
        user_repo_mappings={url: "tool"},
    )
    assert result == config.replace(OLD_HASH, commit_hash).replace("v1.0.0", "v2.0.0")


@pytest.mark.parametrize("length", [40, 64], ids=["sha1", "sha256"])
@pytest.mark.parametrize(
    ("config_format", "template"),
    [
        ("yaml", "- repo: {url}\n  rev: {rev}  # frozen: v0.17.8\r\n"),
        ("toml", 'repo = "{url}"\nrev = "{rev}"  # frozen: v0.17.8\n'),
    ],
)
def test_synced_frozen_rev_is_unchanged_without_network(
    monkeypatch: pytest.MonkeyPatch,
    config_format: Literal["yaml", "toml"],
    template: str,
    length: int,
) -> None:
    def no_network(repo_url: str, tag: str) -> str:
        msg = f"looked up {tag} in {repo_url}"
        raise AssertionError(msg)

    monkeypatch.setattr(sync_with_uv, "resolve_tag", no_network)
    config = template.format(
        url="https://github.com/astral-sh/ruff-pre-commit", rev="b" * length
    )
    result, changes = process_config_text(
        config, {"ruff": "0.17.8"}, config_format=config_format
    )
    assert result == config
    assert changes.repos == {"ruff": True}


@pytest.mark.parametrize("missing", ["tag", "repo"])
def test_unresolvable_frozen_rev_fails_without_writing(
    hook_repo: tuple[str, str],
    missing: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    url = hook_repo[0] if missing == "tag" else (tmp_path / "gone" / "tool").as_uri()
    config = _config(url, OLD_HASH, "v1.0.0")
    monkeypatch.chdir(tmp_path)
    config_path = tmp_path / ".pre-commit-config.yaml"
    config_path.write_text(config)
    (tmp_path / "pyproject.toml").write_text(
        f'[tool.sync-with-uv.repo-to-package]\n"{url}" = "tool"\n'
    )
    (tmp_path / "uv.lock").write_text('[[package]]\nname = "tool"\nversion = "9.9.9"\n')
    with pytest.raises(SystemExit) as exc_info:
        app([])
    assert exc_info.value.code == 123
    expected = "has no tag 'v9.9.9'" if missing == "tag" else "cannot read the tags"
    assert expected in capsys.readouterr().err
    assert config_path.read_text() == config
