from claude_remote.render import (
    CHUNK_LIMIT,
    TELEGRAM_LIMIT,
    describe_tool,
    markdown_to_html,
    render_answer,
    split_text,
)


def test_describe_tool_shows_the_part_a_reviewer_needs():
    assert describe_tool("Bash", {"command": "pytest  -q\n tests"}) == "Bash: pytest -q tests"
    assert describe_tool("Edit", {"file_path": "src/a.py", "old_string": "x"}) == "Edit: src/a.py"
    assert describe_tool("Grep", {"pattern": "TODO", "path": "src"}) == "Grep: TODO in src"
    assert describe_tool("mcp__db__query", {"sql": "select 1"}) == "mcp__db__query: sql=select 1"


def test_describe_tool_truncates_long_commands():
    line = describe_tool("Bash", {"command": "x" * 1000}, limit=50)
    assert len(line) == len("Bash: ") + 50
    assert line.endswith("…")


def test_markdown_conversion_escapes_everything_outside_the_supported_subset():
    text = "Use **care** with `a < b`:\n```python\nif a < b: pass\n```\n<script> & *italic*"
    assert markdown_to_html(text) == (
        "Use <b>care</b> with <code>a &lt; b</code>:\n"
        "<pre>if a &lt; b: pass</pre>\n"
        "&lt;script&gt; &amp; *italic*"
    )


def test_markdown_inside_code_is_left_alone():
    assert markdown_to_html("`**not bold**`") == "<code>**not bold**</code>"


def test_split_text_prefers_paragraph_boundaries():
    text = ("a" * 60 + "\n\n") * 3
    assert split_text(text, limit=130) == ["a" * 60 + "\n\n" + "a" * 60, "a" * 60]


def test_long_answers_are_split_into_messages_telegram_accepts():
    text = "\n\n".join(f"Paragraph {i}: " + "word " * 120 for i in range(20))
    chunks = render_answer(text)

    assert len(chunks) > 1
    assert all(len(c) <= TELEGRAM_LIMIT for c in chunks)
    assert "Paragraph 0:" in chunks[0] and "Paragraph 19:" in chunks[-1]


def test_code_blocks_are_never_split_across_messages():
    text = "intro\n\n```\n" + "line\n" * 300 + "```\n\n" + "outro " * 500
    chunks = render_answer(text)

    assert all(c.count("<pre>") == c.count("</pre>") for c in chunks)
    assert sum(c.count("<pre>") for c in chunks) == 1


def test_an_oversized_code_block_becomes_several_complete_blocks():
    chunks = render_answer("```\n" + "x = 1\n" * 2000 + "```")

    assert len(chunks) > 1
    assert all(c.startswith("<pre>") and c.endswith("</pre>") for c in chunks)
    assert all(len(c) <= CHUNK_LIMIT + 20 for c in chunks)
