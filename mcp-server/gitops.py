"""Automatische Git-Commits nach jeder Änderung (Claude in der App hat keine Shell)."""

from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path

LOG = logging.getLogger("kleinanzeigen.git")
TRACKED = ("anzeigen", "config.yaml", "vorlagen")


def enabled() -> bool:
    return os.environ.get("KA_AUTOCOMMIT", "1") not in {"0", "false", "no"}


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    return subprocess.run(["git", *args], cwd=root, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", creationflags=flags, check=False)


def commit(root: Path, message: str) -> str | None:
    """Änderungen unter anzeigen/, config.yaml, vorlagen/ committen. Gibt den Kurz-Hash zurück (oder None)."""
    if not enabled() or not (root / ".git").exists():
        return None
    paths = [p for p in TRACKED if (root / p).exists()]
    _git(root, "add", "-A", "--", *paths)
    if _git(root, "diff", "--cached", "--quiet").returncode == 0:
        return None
    ident: list[str] = []
    if not _git(root, "config", "user.email").stdout.strip():
        ident = ["-c", "user.name=kleinanzeigen-mcp", "-c", "user.email=kleinanzeigen-mcp@localhost"]
    res = _git(root, *ident, "commit", "-q", "-m", message)
    if res.returncode != 0:
        LOG.warning("Git-Commit fehlgeschlagen: %s", res.stderr.strip())
        return None
    return _git(root, "rev-parse", "--short", "HEAD").stdout.strip() or None
