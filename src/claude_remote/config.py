"""Configuration from environment variables."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from claude_remote.policy import Mode


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Config:
    bot_token: str
    allowed_user_ids: frozenset[int]
    projects_root: Path
    data_dir: Path
    default_mode: Mode = Mode.ASK
    approval_timeout: float = 300.0
    turn_timeout: float = 1800.0
    model: str | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Config:
        env = os.environ if env is None else env
        token = env.get("TELEGRAM_BOT_TOKEN", "").strip()
        if not token:
            raise ConfigError("TELEGRAM_BOT_TOKEN is not set")

        raw_ids = env.get("ALLOWED_USER_IDS", "")
        try:
            user_ids = frozenset(int(part) for part in raw_ids.replace(",", " ").split())
        except ValueError as exc:
            raise ConfigError("ALLOWED_USER_IDS must be numeric Telegram user ids") from exc
        if not user_ids:
            # An empty allowlist would mean "anyone who finds the bot can run
            # code on this machine", so it is an error rather than a default.
            raise ConfigError("ALLOWED_USER_IDS is empty: list at least one Telegram user id")

        root = Path(env.get("PROJECTS_ROOT", "")).expanduser()
        if not env.get("PROJECTS_ROOT") or not root.is_dir():
            raise ConfigError("PROJECTS_ROOT must point to an existing directory")

        try:
            mode = Mode(env.get("DEFAULT_MODE", Mode.ASK.value).lower())
        except ValueError as exc:
            raise ConfigError("DEFAULT_MODE must be one of: read, ask, edit") from exc

        return cls(
            bot_token=token,
            allowed_user_ids=user_ids,
            projects_root=root.resolve(),
            data_dir=Path(env.get("DATA_DIR", "~/.claude-remote")).expanduser(),
            default_mode=mode,
            approval_timeout=float(env.get("APPROVAL_TIMEOUT", "300")),
            turn_timeout=float(env.get("TURN_TIMEOUT", "1800")),
            model=env.get("CLAUDE_MODEL") or None,
        )
