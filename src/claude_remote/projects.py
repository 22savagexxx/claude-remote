"""Projects are the immediate subdirectories of PROJECTS_ROOT."""

from __future__ import annotations

from pathlib import Path


def list_projects(root: Path) -> list[str]:
    return sorted(
        (p.name for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")),
        key=str.lower,
    )


def find_projects(root: Path, query: str) -> list[str]:
    """Exact name first, then prefix matches, then substring matches."""
    names = list_projects(root)
    needle = query.strip().lower()
    if not needle:
        return names
    exact = [n for n in names if n.lower() == needle]
    if exact:
        return exact
    prefix = [n for n in names if n.lower().startswith(needle)]
    return prefix or [n for n in names if needle in n.lower()]


def project_path(root: Path, name: str) -> Path | None:
    """The directory for a project name, or None if the name is not a project.

    Names come from chat messages and callback data, so anything that is not
    literally one of the listed directories is rejected.
    """
    return root / name if name in list_projects(root) else None
