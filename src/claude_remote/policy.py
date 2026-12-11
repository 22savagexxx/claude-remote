"""Decides what the agent may do without asking, what needs a human, and what never runs.

This is the security boundary of the project, so it is a pure function with no
I/O beyond resolving paths: given a mode, a tool name and its input, it returns
a verdict. It runs for every tool call, including calls made by subagents.

The rules, in order:

1. A file tool that points outside the project, or at something that looks
   like a credential, is denied in every mode. Nobody is asked: a tap on a
   phone is not a meaningful review of "read ~/.ssh/id_ed25519".
2. Tools that only read the project are allowed.
3. Tools that change files follow the mode: denied in READ, asked in ASK,
   allowed in EDIT.
4. Shell and network tools always need a human outside READ. A shell command
   cannot be judged from its text, so no mode auto-approves it.
5. Anything unrecognised (MCP tools, future built-ins) needs a human.
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any


class Mode(StrEnum):
    READ = "read"
    ASK = "ask"
    EDIT = "edit"


class Verdict(StrEnum):
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


@dataclass(frozen=True)
class Decision:
    verdict: Verdict
    reason: str = ""


ALLOW = Decision(Verdict.ALLOW)

# Tool name -> the input key holding the path it touches.
READ_PATH_TOOLS = {"Read": "file_path", "Glob": "path", "Grep": "path", "NotebookRead": "notebook_path"}
WRITE_PATH_TOOLS = {
    "Edit": "file_path",
    "MultiEdit": "file_path",
    "Write": "file_path",
    "NotebookEdit": "notebook_path",
}
# No side effects outside the conversation itself.
INERT_TOOLS = frozenset({"TodoWrite", "Task", "Agent", "ExitPlanMode", "AskUserQuestion", "TaskOutput"})
SHELL_TOOLS = frozenset({"Bash", "BashOutput", "KillShell", "KillBash"})
NETWORK_TOOLS = frozenset({"WebFetch", "WebSearch"})

SECRET_NAMES = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.keystore",
    "id_rsa*",
    "id_dsa*",
    "id_ecdsa*",
    "id_ed25519*",
    ".netrc",
    ".npmrc",
    ".pypirc",
    "credentials",
    "credentials.*",
    "secrets.*",
)
# Templates that are meant to be read and committed.
SECRET_NAME_EXCEPTIONS = (".env.example", ".env.sample", ".env.template", ".env.dist")
# Runs of characters that can form a path, so `@.env`, `--key=id_rsa` and `"a.pem"` all match.
_PATH_WORD = re.compile(r"[\w.~/-]+")
SECRET_DIRS = frozenset({".ssh", ".aws", ".gnupg", ".kube", ".docker"})


def is_secret_path(path: Path | str) -> bool:
    """True if any component of the path looks like a credential store."""
    parts = Path(path).parts
    if SECRET_DIRS.intersection(parts):
        return True
    name = parts[-1] if parts else ""
    if name in SECRET_NAME_EXCEPTIONS:
        return False
    return any(fnmatch.fnmatch(name, pattern) for pattern in SECRET_NAMES)


def resolve_in_project(project: Path, raw: str) -> Path | None:
    """Resolve `raw` the way the tool will, or None if it escapes the project.

    Symlinks are resolved first, so a link inside the project that points
    outside it counts as outside.
    """
    root = project.resolve()
    candidate = Path(raw).expanduser()
    resolved = (candidate if candidate.is_absolute() else root / candidate).resolve()
    return resolved if resolved == root or root in resolved.parents else None


def _check_path(project: Path, raw: str | None, pattern: str | None = None) -> Decision | None:
    """Deny decision for a bad path, or None if the path is acceptable."""
    if raw:
        resolved = resolve_in_project(project, raw)
        if resolved is None:
            return Decision(Verdict.DENY, f"{raw} is outside the project")
        if is_secret_path(resolved.relative_to(project.resolve())):
            return Decision(Verdict.DENY, f"{raw} looks like a credential file")
    if pattern and is_secret_path(pattern):
        return Decision(Verdict.DENY, f"pattern {pattern} targets credential files")
    return None


def _shell_mentions_secret(command: str) -> str | None:
    """A best-effort scan: the first path-like word in the command that names a credential."""
    return next((word for word in _PATH_WORD.findall(command) if is_secret_path(word)), None)


def decide(mode: Mode, tool: str, tool_input: dict[str, Any], project: Path) -> Decision:
    if tool in READ_PATH_TOOLS:
        glob = tool_input.get("pattern") if tool == "Glob" else tool_input.get("glob")
        return _check_path(project, tool_input.get(READ_PATH_TOOLS[tool]), glob) or ALLOW

    if tool in WRITE_PATH_TOOLS:
        denied = _check_path(project, tool_input.get(WRITE_PATH_TOOLS[tool]))
        if denied:
            return denied
        if mode is Mode.READ:
            return Decision(Verdict.DENY, "read mode: the agent may not change files")
        return ALLOW if mode is Mode.EDIT else Decision(Verdict.ASK)

    if tool in INERT_TOOLS:
        return ALLOW

    if mode is Mode.READ:
        return Decision(Verdict.DENY, f"read mode: {tool} is not available")

    if tool in SHELL_TOOLS:
        secret = _shell_mentions_secret(str(tool_input.get("command", "")))
        if secret:
            return Decision(Verdict.DENY, f"command references a credential file ({secret})")
        return Decision(Verdict.ASK)

    if tool in NETWORK_TOOLS:
        return Decision(Verdict.ASK)

    return Decision(Verdict.ASK, "unrecognised tool")
