import asyncio
import json
import socket
import threading
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import uvicorn
from standardwebhooks import Webhook
from starlette.testclient import TestClient

from nousagents import server
from nousagents.agent import Agent, Extra
from nousagents.config import Config
from nousagents.inbox import Inbox

SECRET = "test-secret"
REPLY = "https://api.example.com/messaging/replies"
CONFIG = Config("ace", "Be brief.", "m", "http://model", reply_urls=(REPLY,))


def message(message_id="m1", text="hi", reply=True, **extra):
    out = {"message_id": message_id, "conversation": {"id": "c1"}, "text": text, **extra}
    if reply:
        out["reply"] = {"url": REPLY, "token": "tok"}
    return out


def signed(body, secret=SECRET, sent=None):
    raw = json.dumps(body).encode()
    sent = sent or datetime.now(UTC)
    return raw, {
        "webhook-id": "w1",
        "webhook-timestamp": str(int(sent.timestamp())),
        "webhook-signature": Webhook(secret.encode()).sign("w1", sent, raw),
    }


def post(client, body, secret=SECRET, sent=None, to="/messages"):
    raw, headers = signed(body, secret, sent)
    return client.post(to, content=raw, headers=headers)


@pytest.fixture
def replies(monkeypatch):
    sent = []

    async def fake(reply, text):
        sent.append(text)

    monkeypatch.setattr(server, "send_reply", fake)
    return sent


def client(tmp_path, run):
    @asynccontextmanager
    async def opened(config, data):
        yield Agent(run, forget)

    return TestClient(server.create_app(CONFIG, SECRET, tmp_path, opened))


def until(check):
    deadline = time.time() + 5
    while not check():
        assert time.time() < deadline, "timed out"
        time.sleep(0.01)


async def forget(conversation):
    pass


async def echo(conversation, message_id, text, extra):
    return f"{conversation}: {text}"


def test_answers_on_the_reply_address(tmp_path, replies):
    with client(tmp_path, echo) as c:
        assert post(c, message()).status_code == 202
        until(lambda: replies)
    assert replies == ["c1: hi"]


def test_without_a_reply_address_the_request_returns_the_answer(tmp_path, replies):
    with client(tmp_path, echo) as c:
        assert post(c, message(reply=False)).json() == {"text": "c1: hi"}
    assert replies == []


def test_a_message_sent_twice_is_answered_once(tmp_path, replies):
    runs = []

    async def run(*args):
        runs.append(args)
        return "ok"

    with client(tmp_path, run) as c:
        for _ in range(2):
            assert post(c, message()).status_code == 202
        assert post(c, message("m2", reply=False)).json() == {"text": "ok"}
        assert post(c, message("m2", reply=False)).json() == {"text": "ok"}
    assert len(runs) == 2 and replies == ["ok"]


def test_unsigned_wrongly_signed_and_old_messages_are_refused(tmp_path, replies):
    with client(tmp_path, echo) as c:
        assert c.post("/messages", json=message()).status_code == 401
        assert post(c, message(), secret="other").status_code == 401
        old = datetime.now(UTC) - timedelta(minutes=10)
        assert post(c, message(), sent=old).status_code == 401


@pytest.mark.parametrize(
    "bad",
    [
        [],
        message(text=" "),
        message(message_id=7),
        message(conversation="c1"),
        message() | {"reply": {"url": "https://evil.example/x", "token": "t"}},
        message() | {"reply": {"url": REPLY + "/../other", "token": "t"}},
        message() | {"reply": {"url": REPLY}},
    ],
)
def test_malformed_messages_and_unknown_reply_addresses_are_refused(tmp_path, replies, bad):
    with client(tmp_path, echo) as c:
        assert post(c, bad).status_code == 422


def test_too_large_is_refused(tmp_path):
    with client(tmp_path, echo) as c:
        assert c.post("/messages", content=b"x" * (server.MAX_BODY + 1)).status_code == 413


def test_a_failed_turn_says_so_and_the_next_one_still_runs(tmp_path, replies):
    async def run(conversation, message_id, text, extra):
        if text == "boom":
            raise RuntimeError
        return "fine"

    with client(tmp_path, run) as c:
        post(c, message("m1", "boom"))
        post(c, message("m2"))
        until(lambda: len(replies) == 2)
    assert replies == [server.SORRY, "fine"]


def test_a_slow_turn_says_it_is_working(tmp_path, replies, monkeypatch):
    monkeypatch.setattr(server, "STILL_WORKING_SECONDS", 0.01)

    async def run(*_):
        await asyncio.sleep(0.1)
        return "done"

    with client(tmp_path, run) as c:
        post(c, message())
        until(lambda: len(replies) == 2)
    assert replies == [server.STILL_WORKING, "done"]


def test_a_turn_that_never_ends_is_stopped(tmp_path, replies, monkeypatch):
    monkeypatch.setattr(server, "TURN_SECONDS", 0.05)

    async def run(*_):
        await asyncio.sleep(60)

    with client(tmp_path, run) as c:
        post(c, message())
        until(lambda: replies)
    assert replies == [server.SORRY]


def test_a_message_cut_off_by_a_stop_is_answered_after_the_restart(tmp_path, replies):
    started = []

    async def hangs(*_):
        started.append(1)
        await asyncio.sleep(60)

    with client(tmp_path, hangs) as c:
        post(c, message())
        until(lambda: started)
    assert replies == []
    with client(tmp_path, echo):
        until(lambda: replies)
    assert replies == ["c1: hi"]


def test_a_message_that_keeps_stopping_us_is_given_up(tmp_path):
    inbox = Inbox(tmp_path / "inbox.db")
    inbox.add(message())
    assert [inbox.start("m1") for _ in range(3)] == [True, True, False]


def test_the_reply_token_and_words_are_not_kept(tmp_path, replies):
    with client(tmp_path, echo) as c:
        post(c, message(text="private words"))
        until(lambda: replies)
        row = Inbox(tmp_path / "inbox.db")._db.execute("SELECT message FROM inbox").fetchone()
    assert row == ("{}",)


def test_a_photo_without_words_reaches_the_agent(tmp_path, replies):
    photo = message(text="", attachments=[{"url": "https://files.example/p.jpg"}])
    with client(tmp_path, echo) as c:
        assert post(c, photo).status_code == 202
        until(lambda: replies)
        assert post(c, message("m2", text="")).status_code == 422
    assert replies == ["c1: [They attached a file: https://files.example/p.jpg]"]


@pytest.mark.parametrize(("answers", "sent"), [([503, 200], 2), ([502], 1), ([503] * 9, 3)])
def test_an_answer_is_sent_again_only_when_it_surely_did_not_arrive(monkeypatch, answers, sent):
    seen = []

    def other_side(request):
        seen.append(request)
        return httpx.Response(answers[len(seen) - 1])

    real = httpx.AsyncClient
    monkeypatch.setattr(
        server.httpx, "AsyncClient", lambda **_: real(transport=httpx.MockTransport(other_side))
    )
    monkeypatch.setattr(server, "RETRY_AFTER", (0, 0))
    asyncio.run(server.send_reply({"url": REPLY, "token": "t"}, "hi"))
    assert len(seen) == sent


def test_what_comes_with_a_message_reaches_the_agent(tmp_path):
    seen = []

    async def run(conversation, message_id, text, extra):
        seen.append((text, extra))
        return "ok"

    file = {"name": "cv.pdf", "url": "data:application/pdf;base64,QUJD"}
    sent = message(
        reply=False,
        attachments=[file, {"url": "https://x.example/a.png"}],
        context="On the jobs page.",
        earlier=[{"from": "them", "text": "hello"}, {"from": "you", "text": "hi"}],
    )
    with client(tmp_path, run) as c:
        assert post(c, sent).status_code == 200
        assert post(c, message("m2", context=["no"])).status_code == 422
        assert post(c, message("m3", earlier=[{"from": "system", "text": "x"}])).status_code == 422
    ((text, extra),) = seen
    assert "attached a file: cv.pdf]" in text and "QUJD" not in text
    assert "https://x.example/a.png" in text
    assert extra == Extra(
        "On the jobs page.",
        ({"name": "cv.pdf", "mime": "application/pdf", "data": "QUJD"},),
        (("them", "hello"), ("you", "hi")),
    )


def test_only_a_signed_request_deletes_and_it_says_what(tmp_path):
    gone = []

    async def forget(conversation):
        gone.append(conversation)

    @asynccontextmanager
    async def opened(config, data):
        yield Agent(echo, forget)

    with TestClient(server.create_app(CONFIG, SECRET, tmp_path, opened)) as c:
        assert post(c, {"everything": True}, secret="other", to="/forget").status_code == 401
        for unclear in ({}, [], {"everything": 1.5}, {"conversation": {}}):
            assert post(c, unclear, to="/forget").status_code == 422
        assert gone == []
        post(c, {"conversation": {"id": "c1"}}, to="/forget")
        post(c, {"everything": True}, to="/forget")
    assert gone == ["c1", None]


@pytest.fixture
def live(tmp_path):
    """The service on a real port: hanging up only means something on a real connection."""
    started, stopped = threading.Event(), threading.Event()

    async def run(conversation, message_id, text, extra):
        if text != "slow":
            for piece in ("One ", "two."):
                extra.say(piece)
            return "One two."
        started.set()
        try:
            await asyncio.sleep(30)
        finally:
            stopped.set()

    @asynccontextmanager
    async def opened(config, data):
        yield Agent(run, forget)

    app = server.create_app(CONFIG, SECRET, tmp_path, opened)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    running = uvicorn.Server(uvicorn.Config(app, port=port, log_level="error"))
    thread = threading.Thread(target=running.run, daemon=True)
    thread.start()
    until(lambda: running.started)
    with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=5) as http:
        yield http, started, stopped
    running.should_exit = True
    thread.join()


def listen(http, body):
    raw, headers = signed(body)
    headers["accept"] = "text/event-stream"
    return http.stream("POST", "/messages", content=raw, headers=headers)


def test_streams_the_answer_and_hanging_up_stops_the_agent(live):
    http, started, stopped = live
    with listen(http, message("m1", reply=False)) as r:
        lines = [line for line in r.iter_lines() if line]
    assert lines[0::2] == ["event: start", "event: text", "event: text", "event: done"]
    assert json.loads(lines[-1][6:]) == {"text": "One two."}

    with listen(http, message("m2", "slow", reply=False)):
        assert started.wait(5) and not stopped.is_set()
    assert stopped.wait(5)
    with listen(http, message("m3", reply=False)) as r:  # and it is ready for the next one
        assert "One two." in r.read().decode()
