"""Turning agent output into Telegram messages."""

from __future__ import annotations

import html
import re
from typing import Any

TELEGRAM_LIMIT = 4096
# Headroom for the tags added while converting Markdown.
CHUNK_LIMIT = 3500

_FENCE = re.compile(r"```[^\n]*\n(.*?)```", re.DOTALL)
_INLINE_CODE = re.compile(r"`([^`\n]+)`")
_BOLD = re.compile(r"\*\*([^*\n]+)\*\*")


def describe_tool(name: str, tool_input: dict[str, Any], limit: int = 300) -> str:
    """One line saying what a tool call will do, for progress and approval messages."""
    if name == "Bash":
        detail = str(tool_input.get("command", ""))
    elif name in {"Read", "Edit", "MultiEdit", "Write"}:
        detail = str(tool_input.get("file_path", ""))
    elif name in {"Grep", "Glob"}:
        detail = str(tool_input.get("pattern", ""))
        if tool_input.get("path"):
            detail += f" in {tool_input['path']}"
    elif name in {"WebFetch", "WebSearch"}:
        detail = str(tool_input.get("url") or tool_input.get("query") or "")
    elif name in {"Task", "Agent"}:
        detail = str(tool_input.get("description", ""))
    else:
        detail = ", ".join(f"{k}={v}" for k, v in tool_input.items())
    detail = " ".join(detail.split())
    if len(detail) > limit:
        detail = detail[: limit - 1] + "…"
    return f"{name}: {detail}" if detail else name


def split_text(text: str, limit: int = CHUNK_LIMIT) -> list[str]:
    """Split on paragraph, then line, then hard boundaries, keeping chunks under `limit`."""
    chunks: list[str] = []
    rest = text.strip()
    while len(rest) > limit:
        cut = rest.rfind("\n\n", 0, limit)
        if cut < limit // 2:
            cut = rest.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip()
    if rest:
        chunks.append(rest)
    return chunks


def markdown_to_html(text: str) -> str:
    """Convert the Markdown the agent actually writes to Telegram's HTML subset.

    Only code fences, inline code and bold are converted. Everything else is
    escaped and sent as written: Telegram rejects a whole message over one
    unbalanced tag, so a small exact conversion beats an ambitious lossy one.
    """
    placeholders: list[str] = []

    def stash(rendered: str) -> str:
        placeholders.append(rendered)
        return f"\x00{len(placeholders) - 1}\x00"

    text = _FENCE.sub(lambda m: stash(f"<pre>{html.escape(m.group(1).rstrip())}</pre>"), text)
    text = _INLINE_CODE.sub(lambda m: stash(f"<code>{html.escape(m.group(1))}</code>"), text)
    text = html.escape(text)
    text = _BOLD.sub(r"<b>\1</b>", text)
    return re.sub(r"\x00(\d+)\x00", lambda m: placeholders[int(m.group(1))], text)


def render_answer(text: str) -> list[str]:
    """HTML chunks for an answer. Fences are never split across messages."""
    chunks: list[str] = []
    for part in _split_keeping_fences(text):
        chunks.append(markdown_to_html(part))
    return chunks


def _split_keeping_fences(text: str) -> list[str]:
    parts: list[str] = []
    current = ""
    position = 0
    blocks: list[str] = []
    for match in _FENCE.finditer(text):
        blocks.extend(split_text(text[position : match.start()]))
        blocks.append(match.group(0))
        position = match.end()
    blocks.extend(split_text(text[position:]))

    for block in blocks:
        if len(block) > CHUNK_LIMIT:  # a single oversized code block
            if current:
                parts.append(current)
                current = ""
            body = _FENCE.fullmatch(block)
            pieces = split_text(body.group(1) if body else block)
            parts.extend(f"```\n{piece}\n```" if body else piece for piece in pieces)
        elif len(current) + len(block) + 2 > CHUNK_LIMIT:
            parts.append(current)
            current = block
        else:
            current = f"{current}\n\n{block}" if current else block
    if current:
        parts.append(current)
    return parts
