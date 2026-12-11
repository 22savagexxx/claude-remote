"""Config, projects, state and approvals."""

import asyncio
import json

import pytest

from claude_remote.approvals import ApprovalBroker
from claude_remote.audit import AuditLog
from claude_remote.config import Config, ConfigError
from claude_remote.policy import Mode
from claude_remote.projects import find_projects, list_projects, project_path
from claude_remote.state import StateStore


@pytest.fixture
def root(tmp_path):
    for name in ("api", "api-gateway", "web", ".hidden"):
        (tmp_path / name).mkdir()
    (tmp_path / "notes.txt").write_text("")
    return tmp_path


def env(root, **extra):
    return {"TELEGRAM_BOT_TOKEN": "t", "ALLOWED_USER_IDS": "1, 2", "PROJECTS_ROOT": str(root), **extra}


def test_config_reads_the_environment(root):
    config = Config.from_env(env(root, DEFAULT_MODE="read"))

    assert config.allowed_user_ids == {1, 2}
    assert config.projects_root == root.resolve()
    assert config.default_mode is Mode.READ


@pytest.mark.parametrize(
    "broken",
    [{"TELEGRAM_BOT_TOKEN": ""}, {"ALLOWED_USER_IDS": ""}, {"ALLOWED_USER_IDS": "me"}, {"PROJECTS_ROOT": "/no/such/dir"}, {"DEFAULT_MODE": "yolo"}],
)
def test_config_refuses_to_start_half_configured(root, broken):
    with pytest.raises(ConfigError):
        Config.from_env(env(root, **broken))


def test_projects_are_visible_directories_only(root):
    assert list_projects(root) == ["api", "api-gateway", "web"]


def test_project_search_prefers_exact_then_prefix_then_substring(root):
    assert find_projects(root, "api") == ["api"]
    assert find_projects(root, "ap") == ["api", "api-gateway"]
    assert find_projects(root, "gate") == ["api-gateway"]
    assert find_projects(root, "zzz") == []


@pytest.mark.parametrize("name", ["../etc", "api/../..", ".hidden", "notes.txt", ""])
def test_project_path_only_accepts_listed_names(root, name):
    assert project_path(root, name) is None
    assert project_path(root, "web") == root / "web"


def test_state_survives_a_restart(tmp_path):
    path = tmp_path / "data" / "state.json"
    store = StateStore(path, default_mode=Mode.READ)
    chat = store.get(7)
    assert chat.mode is Mode.READ
    chat.project, chat.mode, chat.spent_usd = "web", Mode.EDIT, 0.42
    chat.sessions["web"] = "sess-1"
    store.save()

    reloaded = StateStore(path).get(7)
    assert (reloaded.project, reloaded.mode, reloaded.sessions, reloaded.spent_usd) == (
        "web", Mode.EDIT, {"web": "sess-1"}, 0.42,
    )


def test_audit_log_appends_json_lines(tmp_path):
    log = AuditLog(tmp_path / "audit.jsonl")
    log.record("prompt", chat_id=1, text="привет")
    log.record("decision", verdict=Mode.ASK)

    first, second = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()]
    assert (first["event"], first["text"]) == ("prompt", "привет")
    assert second["verdict"] == "ask"


async def test_approval_is_answered_by_the_same_chat_only():
    broker = ApprovalBroker(timeout=5)
    request_id = broker.open(chat_id=1)
    waiter = asyncio.create_task(broker.wait(request_id))
    await asyncio.sleep(0)

    assert broker.resolve(request_id, chat_id=2, approved=True) is False
    assert broker.resolve(request_id, chat_id=1, approved=True) is True
    assert await waiter is True
    assert broker.resolve(request_id, chat_id=1, approved=False) is False  # already used


async def test_unanswered_approval_times_out_as_no_answer():
    broker = ApprovalBroker(timeout=0.01)
    assert await broker.wait(broker.open(chat_id=1)) is None


async def test_stopping_a_chat_denies_its_open_requests():
    broker = ApprovalBroker(timeout=5)
    mine = asyncio.create_task(broker.wait(broker.open(chat_id=1)))
    other_id = broker.open(chat_id=2)
    other = asyncio.create_task(broker.wait(other_id))
    await asyncio.sleep(0)

    broker.deny_all(chat_id=1)

    assert await mine is False
    assert not other.done()
    broker.resolve(other_id, chat_id=2, approved=True)
    assert await other is True
