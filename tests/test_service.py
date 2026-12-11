"""The whole flow, with a scripted agent and an in-memory chat."""

import asyncio
import json

import pytest

from claude_remote.agent import TextProduced, ToolStarted, TurnFinished
from claude_remote.audit import AuditLog
from claude_remote.config import Config
from claude_remote.policy import Mode, Verdict
from claude_remote.service import Service
from claude_remote.state import StateStore

CHAT, USER = 100, 1


class FakeChat:
    def __init__(self):
        self.messages: dict[int, tuple[str, list | None]] = {}
        self.sent: list[tuple[str, list | None]] = []  # as first sent, before any edit

    async def send(self, text, buttons=None):
        self.sent.append((text, buttons))
        message_id = len(self.messages) + 1
        self.messages[message_id] = (text, buttons)
        return message_id

    async def edit(self, message_id, text, buttons=None):
        self.messages[message_id] = (text, buttons)

    @property
    def texts(self):
        return [text for text, _ in self.messages.values()]

    def button(self, label):
        for _, buttons in self.messages.values():
            for row in buttons or []:
                for text, data in row:
                    if text == label:
                        return data
        raise AssertionError(f"no button {label!r} in {self.messages}")


class ScriptedAgent:
    """Attempts the given tool calls in order, then answers."""

    def __init__(self, tools=(), answer="All done.", session_id="sess-1"):
        self.tools, self.answer, self.session_id = list(tools), answer, session_id
        self.requests, self.decisions = [], []

    async def run(self, request, authorize):
        self.requests.append(request)
        for name, tool_input in self.tools:
            yield ToolStarted(name, tool_input)
            self.decisions.append(await authorize(name, tool_input))
        yield TextProduced(self.answer)
        yield TurnFinished(self.session_id, is_error=False, cost_usd=0.05, duration_s=2.0, num_turns=1)


@pytest.fixture
def make(tmp_path):
    root = tmp_path / "projects"
    (root / "web").mkdir(parents=True)
    (root / "api").mkdir()
    config = Config(
        bot_token="t", allowed_user_ids=frozenset({USER}), projects_root=root,
        data_dir=tmp_path / "data", approval_timeout=0.2, turn_timeout=5,
    )

    def build(agent, mode=Mode.ASK, project="web"):
        state = StateStore(config.data_dir / "state.json")
        state.get(CHAT).project, state.get(CHAT).mode = project, mode
        service = Service(config, agent, state, AuditLog(config.data_dir / "audit.jsonl"))
        return service, FakeChat(), state

    build.audit = lambda: [json.loads(line) for line in (config.data_dir / "audit.jsonl").read_text().splitlines()]
    return build


async def press(service, chat, label):
    """Wait for a button to appear, then press it."""
    for _ in range(200):
        try:
            data = chat.button(label)
            break
        except AssertionError:
            await asyncio.sleep(0.005)
    else:
        raise AssertionError(f"button {label!r} never appeared")
    return await service.callback(chat, CHAT, data)


async def test_prompt_runs_in_the_selected_project_and_reports_the_answer(make):
    agent = ScriptedAgent(tools=[("Read", {"file_path": "README.md"})], answer="It is a **web** app.")
    service, chat, state = make(agent)

    await service.prompt(chat, CHAT, USER, "what is this?")
    await service.wait_idle(CHAT)

    assert agent.requests[0].prompt == "what is this?"
    assert agent.requests[0].project.name == "web"
    assert agent.decisions[0].verdict is Verdict.ALLOW
    assert "Read: README.md" in chat.texts[0] and "Done in 2s · $0.05" in chat.texts[0]
    assert chat.texts[-1] == "It is a <b>web</b> app."
    assert state.get(CHAT).sessions == {"web": "sess-1"}
    assert state.get(CHAT).spent_usd == pytest.approx(0.05)


async def test_next_prompt_resumes_the_conversation_and_new_resets_it(make):
    agent = ScriptedAgent()
    service, chat, _ = make(agent)

    await service.prompt(chat, CHAT, USER, "one")
    await service.wait_idle(CHAT)
    await service.prompt(chat, CHAT, USER, "two")
    await service.wait_idle(CHAT)
    await service.new_conversation(chat, CHAT)
    await service.prompt(chat, CHAT, USER, "three")
    await service.wait_idle(CHAT)

    assert [r.session_id for r in agent.requests] == [None, "sess-1", None]


async def test_command_waits_for_approval_and_runs_when_allowed(make):
    agent = ScriptedAgent(tools=[("Bash", {"command": "pytest -q"})])
    service, chat, _ = make(agent)

    await service.prompt(chat, CHAT, USER, "run the tests")
    assert await press(service, chat, "Allow") == ""
    await service.wait_idle(CHAT)

    assert agent.decisions[0].verdict is Verdict.ALLOW
    assert any("Allowed" in t and "pytest -q" in t for t in chat.texts)
    assert [e["outcome"] for e in make.audit() if e["event"] == "approval"] == ["Allowed"]


async def test_denied_command_is_refused_and_the_turn_still_finishes(make):
    agent = ScriptedAgent(tools=[("Bash", {"command": "rm -rf build"})], answer="I could not clean up.")
    service, chat, _ = make(agent)

    await service.prompt(chat, CHAT, USER, "clean up")
    await press(service, chat, "Deny")
    await service.wait_idle(CHAT)

    assert agent.decisions[0].verdict is Verdict.DENY
    assert chat.texts[-1] == "I could not clean up."


async def test_unanswered_approval_is_denied_after_the_timeout(make):
    agent = ScriptedAgent(tools=[("Bash", {"command": "make deploy"})])
    service, chat, _ = make(agent)

    await service.prompt(chat, CHAT, USER, "deploy")
    await service.wait_idle(CHAT)

    assert agent.decisions[0].verdict is Verdict.DENY
    assert "did not answer" in agent.decisions[0].reason
    assert any("No answer, denied" in t for t in chat.texts)


async def test_always_remembers_edits_for_the_conversation_but_is_not_offered_for_shell(make):
    edit = ("Edit", {"file_path": "a.py", "old_string": "1", "new_string": "2"})
    agent = ScriptedAgent(tools=[edit, edit, ("Bash", {"command": "ls"})])
    service, chat, _ = make(agent)

    await service.prompt(chat, CHAT, USER, "fix it")
    await press(service, chat, "Always Edit")
    await press(service, chat, "Deny")  # the Bash request: the second Edit never asked
    await service.wait_idle(CHAT)

    assert [d.verdict for d in agent.decisions] == [Verdict.ALLOW, Verdict.ALLOW, Verdict.DENY]
    asked = [[label for label, _ in buttons[0]] for text, buttons in chat.sent if "Approve?" in text]
    assert asked == [["Allow", "Always Edit", "Deny"], ["Allow", "Deny"]]


async def test_credential_files_are_refused_without_asking_anyone(make):
    agent = ScriptedAgent(tools=[("Read", {"file_path": ".env"}), ("Bash", {"command": "cat ~/.ssh/id_ed25519"})])
    service, chat, _ = make(agent, mode=Mode.EDIT)

    await service.prompt(chat, CHAT, USER, "show me the config")
    await service.wait_idle(CHAT)

    assert [d.verdict for d in agent.decisions] == [Verdict.DENY, Verdict.DENY]
    assert not any("Approve?" in t for t in chat.texts)
    assert [e["verdict"] for e in make.audit() if e["event"] == "decision"] == ["deny", "deny"]


async def test_read_mode_refuses_changes_without_asking(make):
    agent = ScriptedAgent(tools=[("Write", {"file_path": "x.py", "content": ""}), ("Bash", {"command": "ls"})])
    service, chat, _ = make(agent, mode=Mode.READ)

    await service.prompt(chat, CHAT, USER, "edit")
    await service.wait_idle(CHAT)

    assert [d.verdict for d in agent.decisions] == [Verdict.DENY, Verdict.DENY]


async def test_stop_cancels_the_turn_and_its_pending_approval(make):
    agent = ScriptedAgent(tools=[("Bash", {"command": "sleep 100"})])
    service, chat, _ = make(agent)

    await service.prompt(chat, CHAT, USER, "wait")
    for _ in range(200):
        if any("Approve?" in t for t in chat.texts):
            break
        await asyncio.sleep(0.005)
    await service.stop(chat, CHAT)

    assert any("Stopped." in t for t in chat.texts)
    await service.status(chat, CHAT)
    assert "Task: idle" in chat.texts[-1]


async def test_second_prompt_while_busy_is_rejected(make):
    agent = ScriptedAgent(tools=[("Bash", {"command": "ls"})])
    service, chat, _ = make(agent)

    await service.prompt(chat, CHAT, USER, "first")
    await service.prompt(chat, CHAT, USER, "second")
    await press(service, chat, "Allow")
    await service.wait_idle(CHAT)

    assert len(agent.requests) == 1
    assert any("Still working" in t for t in chat.texts)


async def test_prompt_without_a_project_asks_to_pick_one(make):
    agent = ScriptedAgent()
    service, chat, _ = make(agent, project=None)

    await service.prompt(chat, CHAT, USER, "hello")

    assert agent.requests == []
    assert "Pick a project" in chat.texts[-1]


async def test_project_is_switched_by_button_and_unknown_names_are_ignored(make):
    service, chat, state = make(ScriptedAgent())

    await service.projects(chat, "")
    await service.callback(chat, CHAT, chat.button("api"))
    assert state.get(CHAT).project == "api"

    await service.callback(chat, CHAT, "project:../../etc")
    assert state.get(CHAT).project == "api"


async def test_agent_crash_is_reported_and_leaves_the_chat_usable(make):
    class Broken:
        async def run(self, request, authorize):
            raise RuntimeError("claude not found")
            yield

    service, chat, _ = make(Broken())

    await service.prompt(chat, CHAT, USER, "hi")
    await service.wait_idle(CHAT)

    assert any("Failed: RuntimeError: claude not found" in t for t in chat.texts)
    await service.status(chat, CHAT)
    assert "Task: idle" in chat.texts[-1]


async def test_expired_approval_button_says_so(make):
    service, chat, _ = make(ScriptedAgent())
    assert await service.callback(chat, CHAT, "allow:deadbeef") == "This request has expired."


async def test_uploads_land_in_the_project_inbox_under_a_safe_name(make):
    service, _, _ = make(ScriptedAgent())

    path = service.upload_path(CHAT, "../../evil name?.png")

    assert path is not None
    assert path.parent.name == ".claude-remote-inbox" and path.parent.parent.name == "web"
    assert path.name.endswith("evil_name_.png") and "/" not in path.name
    assert service.upload_path(CHAT, ".env").name != ".env"


async def test_uploads_need_a_selected_project(make):
    service, _, _ = make(ScriptedAgent(), project=None)
    assert service.upload_path(CHAT, "a.png") is None
