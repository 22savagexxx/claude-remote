"""The bot's behaviour, independent of Telegram.

`Service` talks to the chat through the small `Chat` port and to Claude Code
through the `Agent` port, so the whole flow (prompt, progress, approval,
answer) is exercised in tests with fakes and no network.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from claude_remote.agent import Agent, TextProduced, ToolStarted, TurnFinished, TurnRequest
from claude_remote.approvals import ApprovalBroker
from claude_remote.audit import AuditLog
from claude_remote.config import Config
from claude_remote.policy import Decision, Mode, Verdict, decide
from claude_remote.projects import find_projects, project_path
from claude_remote.render import describe_tool, render_answer
from claude_remote.state import StateStore

Buttons = list[list[tuple[str, str]]]  # rows of (label, callback data)

# Tools whose approval may be remembered for the rest of the conversation.
# Shell commands are excluded: approving one `pytest` says nothing about the next command.
REMEMBERABLE = frozenset({"Edit", "MultiEdit", "Write", "NotebookEdit", "WebFetch", "WebSearch"})
INBOX_DIR = ".claude-remote-inbox"
PROGRESS_LINES = 6
PROGRESS_INTERVAL = 1.5

HELP = """<b>claude-remote</b>

Send a message and Claude Code works on it in the current project.

/projects [text] — list or search projects
/project name — switch project
/mode — read · ask · edit
/new — start a fresh conversation
/stop — stop the running task
/status — project, mode, spend

Send a photo or a file and it is saved into the project for the agent to read.

<b>Modes</b>
read — the agent can only read the project
ask — every file change and command needs your approval
edit — file changes are automatic, commands still need approval"""


class Chat(Protocol):
    async def send(self, text: str, buttons: Buttons | None = None) -> int: ...

    async def edit(self, message_id: int, text: str, buttons: Buttons | None = None) -> None: ...


@dataclass
class _Running:
    task: asyncio.Task[None]
    remembered: set[str] = field(default_factory=set)


class Service:
    def __init__(
        self,
        config: Config,
        agent: Agent,
        state: StateStore,
        audit: AuditLog,
        approvals: ApprovalBroker | None = None,
    ) -> None:
        self._config = config
        self._agent = agent
        self._state = state
        self._audit = audit
        self._approvals = approvals or ApprovalBroker(config.approval_timeout)
        self._running: dict[int, _Running] = {}
        # Approvals remembered per (chat, project) until /new.
        self._remembered: dict[tuple[int, str], set[str]] = {}

    # ------------------------------------------------------------ commands

    async def help(self, chat: Chat) -> None:
        await chat.send(HELP)

    async def projects(self, chat: Chat, query: str = "") -> None:
        names = find_projects(self._config.projects_root, query)
        if not names:
            await chat.send("No projects match.")
            return
        shown = names[:30]
        buttons = [[(name, f"project:{name}")] for name in shown]
        extra = f"\n…and {len(names) - 30} more, narrow it with /projects text" if len(names) > 30 else ""
        await chat.send(f"Projects ({len(names)}):{extra}", buttons)

    async def select_project(self, chat: Chat, chat_id: int, query: str) -> None:
        matches = find_projects(self._config.projects_root, query) if query.strip() else []
        if len(matches) != 1:
            await self.projects(chat, query)
            return
        if self._is_running(chat_id):
            await chat.send("A task is running. /stop it before switching project.")
            return
        st = self._state.get(chat_id)
        st.project = matches[0]
        self._state.save()
        resumed = " (conversation resumed)" if matches[0] in st.sessions else ""
        await chat.send(f"Project: <b>{matches[0]}</b>{resumed}\nMode: {st.mode.value}")

    async def show_modes(self, chat: Chat, chat_id: int) -> None:
        current = self._state.get(chat_id).mode
        buttons = [[(f"• {m.value}" if m is current else m.value, f"mode:{m.value}") for m in Mode]]
        await chat.send(f"Mode: <b>{current.value}</b>", buttons)

    async def set_mode(self, chat: Chat, chat_id: int, value: str) -> None:
        try:
            mode = Mode(value.strip().lower())
        except ValueError:
            await self.show_modes(chat, chat_id)
            return
        self._state.get(chat_id).mode = mode
        self._state.save()
        self._audit.record("mode", chat_id=chat_id, mode=mode)
        await chat.send(f"Mode: <b>{mode.value}</b>")

    async def new_conversation(self, chat: Chat, chat_id: int) -> None:
        st = self._state.get(chat_id)
        if st.project:
            st.sessions.pop(st.project, None)
            self._remembered.pop((chat_id, st.project), None)
            self._state.save()
        await chat.send("Started a fresh conversation.")

    async def stop(self, chat: Chat, chat_id: int) -> None:
        running = self._running.get(chat_id)
        if running is None:
            await chat.send("Nothing is running.")
            return
        # Cancel before settling the open approvals. In the other order the
        # turn can see "denied", carry on, and (on Python 3.11, where wait_for
        # may swallow a cancellation that races a result) never stop at all.
        running.task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await running.task
        self._approvals.deny_all(chat_id)

    async def status(self, chat: Chat, chat_id: int) -> None:
        st = self._state.get(chat_id)
        lines = [
            f"Project: <b>{st.project or 'none, pick one with /projects'}</b>",
            f"Mode: {st.mode.value}",
            f"Conversation: {'ongoing' if st.project in st.sessions else 'new'}",
            f"Task: {'running' if self._is_running(chat_id) else 'idle'}",
            f"Spent: ${st.spent_usd:.2f}",
        ]
        await chat.send("\n".join(lines))

    # -------------------------------------------------------------- prompts

    async def prompt(self, chat: Chat, chat_id: int, user_id: int, text: str) -> None:
        """Start a turn. Returns once it is running; the turn reports into the chat."""
        st = self._state.get(chat_id)
        project = project_path(self._config.projects_root, st.project) if st.project else None
        if project is None:
            await chat.send("Pick a project first: /projects")
            return
        if self._is_running(chat_id):
            await chat.send("Still working on the previous message. /stop to cancel it.")
            return
        self._audit.record("prompt", chat_id=chat_id, user_id=user_id, project=st.project, text=text)
        task = asyncio.create_task(self._turn(chat, chat_id, text))
        self._running[chat_id] = _Running(task)
        task.add_done_callback(lambda _t: self._running.pop(chat_id, None))

    def upload_path(self, chat_id: int, filename: str) -> Path | None:
        """Where to store a file sent to the chat, or None if no project is selected.

        The name comes from the sender, so it is reduced to a plain file name
        and prefixed, which also keeps an upload from ever being called `.env`.
        """
        st = self._state.get(chat_id)
        project = project_path(self._config.projects_root, st.project) if st.project else None
        if project is None:
            return None
        safe = re.sub(r"[^\w.-]", "_", Path(filename).name).lstrip(".") or "file"
        inbox = project / INBOX_DIR
        inbox.mkdir(exist_ok=True)
        return inbox / f"{int(time.time())}-{safe}"

    async def wait_idle(self, chat_id: int) -> None:
        """Wait for the chat's running turn, if any. For tests and shutdown."""
        running = self._running.get(chat_id)
        if running:
            with contextlib.suppress(asyncio.CancelledError):
                await running.task

    async def callback(self, chat: Chat, chat_id: int, data: str) -> str:
        """Handle a button press. Returns the short notice to show the user."""
        action, _, value = data.partition(":")
        if action == "project":
            await self.select_project(chat, chat_id, value)
            return ""
        if action == "mode":
            await self.set_mode(chat, chat_id, value)
            return ""
        if action in {"allow", "always", "deny"}:
            request_id, _, tool = value.partition(":")
            if action == "always" and tool in REMEMBERABLE:
                self._remembered_for(chat_id).add(tool)
            answered = self._approvals.resolve(request_id, chat_id, approved=action != "deny")
            return "" if answered else "This request has expired."
        return "Unknown button."

    # ------------------------------------------------------------ internals

    def _is_running(self, chat_id: int) -> bool:
        return chat_id in self._running

    def _remembered_for(self, chat_id: int) -> set[str]:
        project = self._state.get(chat_id).project or ""
        return self._remembered.setdefault((chat_id, project), set())

    async def _turn(self, chat: Chat, chat_id: int, text: str) -> None:
        st = self._state.get(chat_id)
        project_name = st.project or ""
        project = self._config.projects_root / project_name
        request = TurnRequest(
            prompt=text,
            project=project,
            session_id=st.sessions.get(project_name),
            model=self._config.model,
            approval_timeout=self._config.approval_timeout,
        )
        progress = _Progress(chat, project_name)
        answer: list[str] = []
        finished: TurnFinished | None = None

        async def authorize(tool: str, tool_input: dict[str, Any]) -> Decision:
            return await self._authorize(chat, chat_id, project_name, tool, tool_input)

        try:
            async with asyncio.timeout(self._config.turn_timeout):
                async for event in self._agent.run(request, authorize):
                    if isinstance(event, ToolStarted):
                        await progress.step(describe_tool(event.name, event.tool_input, limit=80))
                    elif isinstance(event, TextProduced):
                        answer.append(event.text)
                    elif isinstance(event, TurnFinished):
                        finished = event
        except asyncio.CancelledError:
            await progress.finish("Stopped.")
            self._audit.record("stopped", chat_id=chat_id, project=project_name)
            raise
        except TimeoutError:
            await progress.finish(f"Timed out after {self._config.turn_timeout:.0f}s.")
            return
        except Exception as exc:
            await progress.finish(f"Failed: {type(exc).__name__}: {exc}")
            self._audit.record("error", chat_id=chat_id, project=project_name, error=repr(exc))
            return

        if finished:
            st.sessions[project_name] = finished.session_id
            st.spent_usd += finished.cost_usd
            self._state.save()
            self._audit.record(
                "finished", chat_id=chat_id, project=project_name, cost_usd=finished.cost_usd,
                is_error=finished.is_error, session_id=finished.session_id,
            )
            summary = f"{'Failed' if finished.is_error else 'Done'} in {finished.duration_s:.0f}s · ${finished.cost_usd:.2f}"
        else:
            summary = "Ended without a result."
        await progress.finish(summary)
        # Only the last text block is the answer; earlier ones are narration between tool calls.
        for chunk in render_answer(answer[-1] if answer else ""):
            await chat.send(chunk)

    async def _authorize(
        self, chat: Chat, chat_id: int, project_name: str, tool: str, tool_input: dict[str, Any]
    ) -> Decision:
        mode = self._state.get(chat_id).mode
        decision = decide(mode, tool, tool_input, self._config.projects_root / project_name)
        summary = describe_tool(tool, tool_input, limit=1500)

        if decision.verdict is Verdict.ASK and tool in self._remembered_for(chat_id):
            decision = Decision(Verdict.ALLOW, "approved earlier in this conversation")
        if decision.verdict is not Verdict.ASK:
            self._audit.record("decision", chat_id=chat_id, tool=summary, verdict=decision.verdict, reason=decision.reason)
            return decision

        request_id = self._approvals.open(chat_id)
        row = [("Allow", f"allow:{request_id}"), ("Deny", f"deny:{request_id}")]
        if tool in REMEMBERABLE:
            row.insert(1, (f"Always {tool}", f"always:{request_id}:{tool}"))
        body = f"<b>Approve?</b>\n<pre>{_escape(summary)}</pre>"
        message_id = await chat.send(body, [row])

        answer = await self._approvals.wait(request_id)
        outcome = {True: "Allowed", False: "Denied", None: "No answer, denied"}[answer]
        await chat.edit(message_id, f"<b>{outcome}</b>\n<pre>{_escape(summary)}</pre>")
        self._audit.record("approval", chat_id=chat_id, tool=summary, outcome=outcome)
        if answer:
            return Decision(Verdict.ALLOW, "approved by the user")
        reason = "refused by the user" if answer is False else "the user did not answer in time"
        return Decision(Verdict.DENY, reason)


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


class _Progress:
    """A single chat message that is edited as the agent works."""

    def __init__(self, chat: Chat, project: str) -> None:
        self._chat = chat
        self._header = f"<b>{_escape(project)}</b>"
        self._steps: list[str] = []
        self._message_id: int | None = None
        self._last_edit = 0.0

    async def step(self, line: str) -> None:
        self._steps.append(line)
        # Telegram rate-limits edits, and a burst of tool calls is not worth reading one by one.
        if time.monotonic() - self._last_edit >= PROGRESS_INTERVAL:
            await self._show("working…")

    async def finish(self, summary: str) -> None:
        await self._show(summary)

    async def _show(self, footer: str) -> None:
        recent = self._steps[-PROGRESS_LINES:]
        hidden = len(self._steps) - len(recent)
        lines = [self._header]
        if hidden:
            lines.append(f"… {hidden} earlier steps")
        lines.extend(f"• {_escape(step)}" for step in recent)
        lines.append(f"<i>{_escape(footer)}</i>")
        text = "\n".join(lines)
        if self._message_id is None:
            self._message_id = await self._chat.send(text)
        else:
            await self._chat.edit(self._message_id, text)
        self._last_edit = time.monotonic()
