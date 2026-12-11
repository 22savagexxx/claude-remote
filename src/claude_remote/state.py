"""Per-chat state, kept in one JSON file.

The state is small (a project, a mode and a session id per project for each
chat), written rarely and read on every message, so a file rewritten
atomically is enough and survives restarts without a database.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path

from claude_remote.policy import Mode


@dataclass
class ChatState:
    project: str | None = None
    mode: Mode = Mode.ASK
    # project name -> Claude session id, so switching projects keeps each conversation.
    sessions: dict[str, str] = field(default_factory=dict)
    spent_usd: float = 0.0


class StateStore:
    def __init__(self, path: Path, default_mode: Mode = Mode.ASK) -> None:
        self._path = path
        self._default_mode = default_mode
        self._chats: dict[int, ChatState] = {}
        if path.exists():
            for chat_id, raw in json.loads(path.read_text()).items():
                self._chats[int(chat_id)] = ChatState(
                    project=raw.get("project"),
                    mode=Mode(raw.get("mode", default_mode.value)),
                    sessions=dict(raw.get("sessions", {})),
                    spent_usd=float(raw.get("spent_usd", 0.0)),
                )

    def get(self, chat_id: int) -> ChatState:
        return self._chats.setdefault(chat_id, ChatState(mode=self._default_mode))

    def save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({str(k): asdict(v) for k, v in self._chats.items()}, indent=2)
        # Write-then-rename: a crash mid-write leaves the old file intact.
        fd, tmp = tempfile.mkstemp(dir=self._path.parent, prefix=".state-")
        with os.fdopen(fd, "w") as handle:
            handle.write(payload)
        os.replace(tmp, self._path)
