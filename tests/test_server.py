import asyncio
import json
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from standardwebhooks import Webhook
from starlette.testclient import TestClient

from nousagents import server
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


def post(client, body, secret=SECRET, sent=None):
    raw = json.dumps(body).encode()
    sent = sent or datetime.now(UTC)
    headers = {
        "webhook-id": "w1",
        "webhook-timestamp": str(int(sent.timestamp())),
        "webhook-signature": Webhook(secret.encode()).sign("w1", sent, raw),
    }
    return client.post("/messages", content=raw, headers=headers)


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
        yield run

    return TestClient(server.create_app(CONFIG, SECRET, tmp_path, opened))


def until(check):
    deadline = time.time() + 5
    while not check():
        assert time.time() < deadline, "timed out"
        time.sleep(0.01)


async def echo(conversation, message_id, text):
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
    async def run(conversation, message_id, text):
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
