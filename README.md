# claude-remote

Drive [Claude Code](https://claude.com/claude-code) from Telegram. You write
from your phone, the agent works in a project on your machine, and anything
risky waits for you to tap **Allow**. A session looks like this:

```
you      fix the failing date test
bot      web
         • Grep: test_parse_date in tests
         • Read: tests/test_dates.py
         • Read: src/dates.py
         working…
bot      Approve?
         Edit: src/dates.py                    [Allow] [Always Edit] [Deny]
bot      Approve?
         Bash: pytest tests/test_dates.py -q           [Allow] [Deny]
bot      Done in 41s · $0.18
         The parser treated two-digit years as 19xx. It now follows the
         POSIX rule (69–99 → 1900s, 00–68 → 2000s). All 14 tests pass.
```

## Why another Telegram bot for Claude Code

The usual way to build one is `claude -p --dangerously-skip-permissions`
behind a user-id check. That turns a chat account into unattended shell
access: one leaked session, or one prompt injection in a file the agent
reads, and it runs whatever it likes.

claude-remote keeps a human in the loop instead:

- **Every tool call passes a policy check before it runs**, including calls
  made by subagents. The check is a pure function with its own test suite
  ([`policy.py`](src/claude_remote/policy.py)).
- **Credentials are off limits in every mode.** `.env`, key files, `~/.ssh`
  and anything outside the project are refused without asking, because a tap
  on a phone is not a real review of "read `id_ed25519`".
- **Shell commands are never auto-approved.** You see the exact command and
  decide.
- **Your desktop allow-rules do not carry over.** If Claude Code on your
  machine is set to always allow `Bash`, the bot still asks.
- **Everything is logged**: prompts, decisions and approvals go to an
  append-only `audit.jsonl`.

## Modes

| Mode | Read project | Change files | Shell, network, MCP tools |
|---|---|---|---|
| `read` | yes | refused | refused |
| `ask` (default) | yes | asks | asks |
| `edit` | yes | yes | asks |

**Always Edit** on an approval remembers that tool for the current
conversation. It is offered for file and web tools, not for shell commands.

## Setup

You need Python 3.11+, Claude Code installed and logged in on the machine
that holds your projects, and a bot token from
[@BotFather](https://t.me/BotFather).

```bash
git clone https://github.com/22savagexxx/claude-remote && cd claude-remote
python -m venv .venv && source .venv/bin/activate
pip install .
cp .env.example .env    # fill in the token, your user id and PROJECTS_ROOT
set -a; source .env; set +a
claude-remote
```

`ALLOWED_USER_IDS` is required and the bot refuses to start without it.
Updates from anyone else are dropped without a reply.

To keep it running, see [`deploy/claude-remote.service`](deploy/claude-remote.service).

## Commands

| | |
|---|---|
| `/projects [text]` | List or search the folders under `PROJECTS_ROOT` |
| `/project name` | Switch project. Each project keeps its own conversation |
| `/mode` | Switch between `read`, `ask` and `edit` |
| `/new` | Start a fresh conversation in the current project |
| `/stop` | Stop the running task and refuse its pending approvals |
| `/status` | Project, mode, whether a task is running, total spend |

Send a photo or a file and it is saved into the project for the agent to
read, for example a screenshot of a bug.

## How it works

```
Telegram ── telegram.py ── service.py ── agent.py ── Claude Code (Agent SDK)
                               │             │
                          approvals.py   PreToolUse hook ── policy.py
                          state.py · audit.py
```

`service.py` holds all behaviour and talks to two small interfaces: a chat
it can send to and an agent it can run. The tests drive the whole flow
(prompt, progress, approval, answer, stop) through those interfaces with a
scripted agent, so nothing in the suite touches the network.

Tool calls are intercepted with a `PreToolUse` hook rather than the SDK's
permission callback. The callback is skipped for tools the user's own
settings already allow; a hook fires for every call. The hook is registered
to fail closed: if it raises, the tool call does not run.

## Limits

Read these before trusting it with a machine you care about.

- **An approved shell command can do anything your user can.** The policy
  refuses commands that name a credential file, but that is a text match,
  not a sandbox: `cat $(echo .e)nv` gets past it and lands in front of you
  for approval. Read commands before allowing them, or stay in `read` mode.
- **`Grep` can surface a secret** if one sits in a file with an ordinary
  name. Only paths are checked, not contents.
- **Anyone on the allowlist has the same power you do.** There are no
  per-user roles.
- **One task per chat at a time.** A second message while one is running is
  rejected rather than queued.
- **The Telegram layer is thin and not covered by automated tests**; the
  logic behind it is.

## Development

```bash
pip install -e '.[dev]'
ruff check .
pytest
```

## License

MIT
