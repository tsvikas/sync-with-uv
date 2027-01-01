"""Revisions pinned to a commit hash, with their tag in a `# frozen:` comment.

`pre-commit autoupdate --freeze` and `prek update --freeze` write them as
`rev: <commit hash>  # frozen: <tag>`.
"""

import os
import re
import subprocess

# SHA-1 or SHA-256
_COMMIT_HASH_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_FROZEN_COMMENT_RE = re.compile(r"""['"]?\s+#\s*frozen:\s*(?P<tag>\S+)""")
_LS_REMOTE_TIMEOUT = 60


def find_frozen_tag(line: str, rev_end: int, rev: str) -> tuple[int, int] | None:
    """Locate the tag in the `# frozen:` comment of a hash-pinned `rev` line.

    Args:
        line: The whole `rev` line.
        rev_end: Index in *line* where the revision ends.
        rev: The revision.

    Returns:
        The span of the tag in *line*, or None if the revision is not frozen.
    """
    if not _COMMIT_HASH_RE.fullmatch(rev):
        return None
    comment = _FROZEN_COMMENT_RE.match(line, rev_end)
    return comment.span("tag") if comment else None


def resolve_tag(repo_url: str, tag: str) -> str:
    """Look up the commit hash of a tag in a remote repository.

    Args:
        repo_url: The repository URL.
        tag: The tag name.

    Returns:
        The hash of the commit that the tag points to.

    Raises:
        ValueError: If the repository cannot be read, or has no such tag.
    """
    ref = f"refs/tags/{tag}"
    # An annotated tag has its own hash. `^{}` is the commit it points to.
    peeled_ref = f"{ref}^{{}}"
    try:
        output = subprocess.run(  # noqa: S603
            ["git", "ls-remote", "--", repo_url, ref, peeled_ref],  # noqa: S607
            capture_output=True,
            check=True,
            encoding="utf-8",
            env=os.environ | {"GIT_TERMINAL_PROMPT": "0"},
            timeout=_LS_REMOTE_TIMEOUT,
        ).stdout
    except subprocess.CalledProcessError as e:
        msg = f"cannot read the tags of {repo_url}: {e.stderr.strip()}"
        raise ValueError(msg) from e
    hashes = {
        name: commit_hash
        for commit_hash, name in (line.split("\t") for line in output.splitlines())
    }
    commit_hash = hashes.get(peeled_ref) or hashes.get(ref)
    if commit_hash is None:
        msg = f"{repo_url} has no tag {tag!r}"
        raise ValueError(msg)
    return commit_hash
