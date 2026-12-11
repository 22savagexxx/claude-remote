from __future__ import annotations

import asyncio
import logging
import sys

from claude_remote import telegram
from claude_remote.agent import ClaudeAgent
from claude_remote.audit import AuditLog
from claude_remote.config import Config, ConfigError
from claude_remote.service import Service
from claude_remote.state import StateStore


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        config = Config.from_env()
    except ConfigError as exc:
        sys.exit(f"claude-remote: {exc}")

    service = Service(
        config,
        ClaudeAgent(),
        StateStore(config.data_dir / "state.json", config.default_mode),
        AuditLog(config.data_dir / "audit.jsonl"),
    )
    asyncio.run(telegram.run(config, service))


if __name__ == "__main__":
    main()
