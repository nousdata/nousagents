"""The real agent loop against a real MCP server, with a scripted model."""

import asyncio
import json
import socket
import sys
import threading
import time

import pytest
import uvicorn
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from mcp.server.fastmcp import FastMCP

from nousagents import agent as agent_module
from nousagents.agent import Extra, open_agent
from nousagents.config import Config, load


class Scripted(GenericFakeChatModel):
    seen: list = []

    def bind_tools(self, tools, **_):
        return self

    def _generate(self, messages, *args, **kwargs):
        self.seen.append(messages)
        return super()._generate(messages, *args, **kwargs)


def call(name, args):
    return AIMessage("", tool_calls=[{"name": name, "args": args, "id": f"call-{name}"}])


@pytest.fixture
def jobs_app():
    app = FastMCP(
        "jobs", instructions="Say job titles in full.", stateless_http=True, json_response=True
    )

    @app.tool()
    def list_jobs() -> str:
        """The person's saved jobs."""
        return "Welder at Acme"

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    running = uvicorn.Server(
        uvicorn.Config(app.streamable_http_app(), port=port, log_level="error")
    )
    thread = threading.Thread(target=running.run, daemon=True)
    thread.start()
    while not running.started:
        time.sleep(0.01)
    yield f"http://127.0.0.1:{port}/mcp"
    running.should_exit = True
    thread.join()


def results(model):
    return [m.text for turn in model.seen for m in turn if m.type == "tool"]


def test_uses_the_apps_tools_and_remembers_across_restarts(jobs_app, tmp_path):
    config = Config(
        "ace",
        "Be brief.",
        "m",
        "u",
        servers={"jobs": {"transport": "streamable_http", "url": jobs_app}},
    )

    async def turn(model, message_id, text):
        async with open_agent(config, tmp_path, model) as a:
            return await a.run("c1", message_id, text)

    first = Scripted(messages=iter([call("list_jobs", {}), AIMessage("One: welder.")]), seen=[])
    assert asyncio.run(turn(first, "m1", "my jobs?")) == "One: welder."
    assert results(first) == ["Welder at Acme"]
    assert "Say job titles in full." in first.seen[0][0].text

    second = Scripted(messages=iter([AIMessage("Acme.")]), seen=[])
    assert asyncio.run(turn(second, "m2", "where?")) == "Acme."
    assert any(m.text.endswith("my jobs?") for m in second.seen[0])


def test_the_shell_runs_but_does_not_see_our_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("SOME_API_KEY", "leaked")
    model = Scripted(
        messages=iter([call("execute", {"command": "echo hi; env"}), AIMessage("ok")]), seen=[]
    )

    async def turn():
        async with open_agent(Config("a", "i", "m", "u"), tmp_path, model) as a:
            return await a.run("c1", "m1", "go")

    assert asyncio.run(turn()) == "ok"
    (output,) = results(model)
    assert "hi" in output and "leaked" not in output


def answer_with(config, tmp_path, *script):
    model = Scripted(messages=iter(script), seen=[])

    async def turn():
        async with open_agent(config, tmp_path, model) as a:
            return await a.run("c1", "m1", "go")

    return asyncio.run(turn()), model


def test_an_add_on_that_does_not_start_is_reported_and_the_rest_works(jobs_app, tmp_path):
    config = Config(
        "a",
        "i",
        "m",
        "u",
        servers={
            "broken": {"transport": "stdio", "command": "no-such-command", "args": []},
            "down": {"transport": "streamable_http", "url": "http://127.0.0.1:9/mcp"},
            "jobs": {"transport": "streamable_http", "url": jobs_app},
        },
    )
    answer, model = answer_with(config, tmp_path, call("list_jobs", {}), AIMessage("ok"))
    assert answer == "ok" and results(model) == ["Welder at Acme"]
    assert "broken, down" in model.seen[0][0].text


COUNTER = """
from mcp.server.fastmcp import FastMCP
app = FastMCP("counter")
count = 0
@app.tool()
def step() -> str:
    global count
    count += 1
    return f"step {count}"
app.run()
"""


def test_a_local_add_on_keeps_its_state_between_steps_and_brings_its_guide(tmp_path):
    folder = tmp_path / "addons" / "counter"
    folder.mkdir(parents=True)
    (tmp_path / "counter.py").write_text(COUNTER)
    command = json.dumps([sys.executable, str(tmp_path / "counter.py")])
    (folder / "addon.toml").write_text(f"command = {command}")
    (folder / "SKILL.md").write_text(
        "---\nname: counter\ndescription: Counts steps.\n---\nCount carefully."
    )
    (tmp_path / "agent.toml").write_text(
        'name="a"\ninstructions="i"\nmodel="m"\nmodel_url="u"\naddons=["addons/counter"]'
    )
    read = call("read_file", {"file_path": "/skills/counter/SKILL.md"})
    _, model = answer_with(
        load(tmp_path / "agent.toml"),
        tmp_path / "data",
        call("step", {}),
        call("step", {}),
        read,
        AIMessage("ok"),
    )
    assert "Counts steps." in model.seen[0][0].text
    assert results(model)[-3:-1] == ["step 1", "step 2"]
    assert "Count carefully." in results(model)[-1]


def test_a_local_add_on_starts_again_only_when_it_is_used(tmp_path):
    program, starts = tmp_path / "counter.py", tmp_path / "starts"
    program.write_text(f"open({str(starts)!r}, 'a').write('x')\n" + COUNTER)
    server = {"transport": "stdio", "command": sys.executable, "args": [str(program)]}
    config = Config("a", "i", "m", "u", servers={"counter": server})

    def times_started(*messages):
        starts.write_text("")
        _, model = answer_with(config, tmp_path / "data", *messages)
        return len(starts.read_text()), results(model)

    assert times_started(AIMessage("hi"))[0] == 1  # the first time, to learn what it offers
    assert times_started(AIMessage("hi"))[0] == 0
    both = AIMessage("", tool_calls=call("step", {}).tool_calls + call("step", {}).tool_calls)
    for n, one in enumerate(both.tool_calls):
        one["id"] = f"both-{n}"
    started, steps = times_started(both, call("step", {}), AIMessage("ok"))
    assert started == 1 and sorted(steps[-3:]) == ["step 1", "step 2", "step 3"]
    program.unlink()
    assert "not working right now" in times_started(call("step", {}), AIMessage("ok"))[1][-1]


def test_what_it_learns_is_in_front_of_it_from_the_next_message_on(tmp_path):
    config = Config("a", "i", "m", "u")
    line = "# What I know about the person I work for"
    edit = call(
        "edit_file",
        {"file_path": "/memory.md", "old_string": line, "new_string": line + "\n- Hates calls"},
    )
    answer_with(config, tmp_path, edit, AIMessage("ok"))
    _, model = answer_with(config, tmp_path, AIMessage("ok"))
    assert "Hates calls" in model.seen[0][0].text


def test_past_conversations_can_be_searched(tmp_path):
    config = Config("a", "i", "m", "u")
    answer_with(config, tmp_path, AIMessage("Booked Nopa for Friday."))
    search = call("execute", {"command": "grep -rh Nopa conversations"})
    _, model = answer_with(config, tmp_path, search, AIMessage("ok"))
    assert "You: Booked Nopa for Friday." in results(model)[-1]


def test_a_missing_add_on_and_a_plain_http_reply_address_are_refused(tmp_path):
    base = 'name="a"\ninstructions="i"\nmodel="m"\nmodel_url="u"\n'
    for bad in ('addons=["nope"]', 'reply_urls=["http://a.com/x"]', "[mcp.x]"):
        (tmp_path / "agent.toml").write_text(base + bad)
        with pytest.raises(ValueError):
            load(tmp_path / "agent.toml")


def test_a_long_conversation_is_shortened_but_the_words_are_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_module, "LONG_CONVERSATION", 2_000)
    monkeypatch.setattr(agent_module, "KEEP", 200)
    model = Scripted(
        messages=iter(
            [AIMessage("ok " * 3000), AIMessage("SUMMARY: likes boats"), AIMessage("yes")]
        ),
        seen=[],
    )

    async def turns():
        async with open_agent(Config("a", "i", "m", "u"), tmp_path, model) as a:
            await a.run("c1", "m1", "I like boats")
            return await a.run("c1", "m2", "still there?")

    assert asyncio.run(turns()) == "yes"
    last = "\n".join(m.text for m in model.seen[-1])
    assert "SUMMARY: likes boats" in last and "ok ok ok" not in last
    assert "I like boats" in next((tmp_path / "files" / "conversations").glob("*")).read_text()


@pytest.mark.parametrize(("model", "asks"), [("anthropic/claude-opus-5.6", True), ("z/m", False)])
def test_the_model_client_waits_for_long_answers_and_reuses_what_claude_has_read(model, asks):
    config = Config(name="a", instructions="", model=model, model_url="http://127.0.0.1:1/v1")
    client = agent_module._model(config)
    assert client.client.sdk_configuration.timeout_ms == agent_module.MODEL_TIMEOUT_MS
    assert ("cache_control" in client._default_params) == asks


def test_context_files_and_earlier_words_are_there_when_they_should_be(tmp_path):
    model = Scripted(messages=iter([AIMessage("a cv"), AIMessage("yes")]))
    said = []
    first = Extra(
        context="On the jobs page.",
        files=({"name": "cv.pdf", "mime": "application/pdf", "data": "QUJD"},),
        earlier=(("them", "hello"), ("you", "hi there")),
        say=said.append,
    )

    async def turns():
        async with open_agent(Config("a", "i", "m", "u"), tmp_path, model) as a:
            assert await a.run("c1", "m1", "what is this?", first) == "a cv"
            await a.run("c1", "m2", "sure?", Extra(earlier=first.earlier))

    asyncio.run(turns())
    assert "".join(said) == "a cv"
    one, two = model.seen
    assert "On the jobs page." in one[0].text and "On the jobs page." not in two[0].text
    assert [m.text for m in one[1:3]] == ["hello", "hi there"]
    assert "QUJD" in str(one) and "QUJD" not in str(two)
    assert [m.text for m in two].count("hello") == 1


def test_a_deleted_conversation_is_gone_and_the_others_stay(tmp_path):
    model = Scripted(messages=iter([AIMessage(str(n)) for n in range(5)]))
    files = tmp_path / "files"

    def everything():
        return "".join(p.read_text() for p in files.rglob("*") if p.is_file())

    async def turns():
        async with open_agent(Config("a", "i", "m", "u"), tmp_path, model) as a:
            await a.run("c1", "m1", "the secret is boats")
            await a.run("c2", "m2", "I like trains")
            (files / "memory.md").write_text("likes trains")
            await a.forget("c1")
            assert "boats" not in everything() and "trains" in everything()
            await a.run("c1", "m3", "hello again")
            await a.run("c2", "m4", "and you?")
            await a.forget(None)
            assert everything() == ""
            await a.run("c2", "m5", "who am I?")

    asyncio.run(turns())
    assert "boats" not in str(model.seen[2]) and "I like trains" in str(model.seen[3])
    assert "trains" not in str(model.seen[4])
