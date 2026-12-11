"""Runs one turn of Claude Code and reports what happens as plain events.

Every tool call the agent attempts is routed through `authorize` before it
runs. That is done with a PreToolUse hook rather than the SDK's permission
callback: the callback is skipped for tools that the user's own Claude Code
settings already allow, while a hook fires for every call. A remote control
must not inherit "always allow Bash" from the desktop.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    HookMatcher,
    ResultMessage,
    TextBlock,
    ToolUseBlock,
)

from claude_remote.policy import Decision, Verdict

SYSTEM_PROMPT_APPEND = (
    "The user is talking to you through a Telegram chat on a phone and cannot see "
    "the terminal. Keep answers short and self-contained, and say plainly what you "
    "changed. Some tool calls are approved or refused by the user from the chat; "
    "if one is refused, do not retry it another way, explain what you needed it for."
)


@dataclass(frozen=True)
class ToolStarted:
    name: str
    tool_input: dict[str, Any]


@dataclass(frozen=True)
class TextProduced:
    text: str


@dataclass(frozen=True)
class TurnFinished:
    session_id: str
    is_error: bool
    cost_usd: float
    duration_s: float
    num_turns: int


Event = ToolStarted | TextProduced | TurnFinished
Authorize = Callable[[str, dict[str, Any]], Awaitable[Decision]]


@dataclass(frozen=True)
class TurnRequest:
    prompt: str
    project: Path
    session_id: str | None = None
    model: str | None = None
    # How long a tool call may wait on a human before the hook gives up.
    approval_timeout: float = 300.0


class Agent(Protocol):
    def run(self, request: TurnRequest, authorize: Authorize) -> AsyncIterator[Event]: ...


def events_from_message(message: Any) -> list[Event]:
    """Translate one SDK message into events. Unknown message types produce nothing."""
    if isinstance(message, AssistantMessage):
        events: list[Event] = []
        for block in message.content:
            if isinstance(block, TextBlock) and block.text.strip():
                events.append(TextProduced(block.text))
            elif isinstance(block, ToolUseBlock):
                events.append(ToolStarted(block.name, block.input))
        return events
    if isinstance(message, ResultMessage):
        return [
            TurnFinished(
                session_id=message.session_id,
                is_error=message.is_error,
                cost_usd=message.total_cost_usd or 0.0,
                duration_s=message.duration_ms / 1000,
                num_turns=message.num_turns,
            )
        ]
    return []


def hook_output(decision: Decision) -> dict[str, Any]:
    """The PreToolUse hook reply for a final (allow or deny) decision."""
    allowed = decision.verdict is Verdict.ALLOW
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow" if allowed else "deny",
            "permissionDecisionReason": decision.reason or ("approved" if allowed else "refused"),
        }
    }


class ClaudeAgent:
    """The real agent: a Claude Code subprocess driven through the Agent SDK."""

    async def run(self, request: TurnRequest, authorize: Authorize) -> AsyncIterator[Event]:
        async def pre_tool_use(hook_input: Any, _tool_use_id: str | None, _context: Any) -> dict:
            decision = await authorize(hook_input["tool_name"], hook_input.get("tool_input") or {})
            return hook_output(decision)

        options = ClaudeAgentOptions(
            cwd=request.project,
            resume=request.session_id,
            model=request.model,
            system_prompt={"type": "preset", "preset": "claude_code", "append": SYSTEM_PROMPT_APPEND},
            hooks={
                "PreToolUse": [
                    HookMatcher(
                        hooks=[pre_tool_use],
                        timeout=request.approval_timeout + 30,
                        # If the hook itself breaks, the tool call must not run.
                        on_failure="block",
                    )
                ]
            },
        )
        async with ClaudeSDKClient(options) as client:
            await client.query(request.prompt)
            async for message in client.receive_response():
                for event in events_from_message(message):
                    yield event
