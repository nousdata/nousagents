"""The Sprite's front door: one signed POST per message.

With a `reply` address in the message, the sender is told 202 at once and the answer is posted
there when it is ready. Without one, the request stays open and returns the answer.

With `Accept: text/event-stream`, the answer comes piece by piece as it is written, and hanging up
stops the agent.

The message and its signature are the ones Kelam sends (Standard Webhooks), so a text can come
straight here or through an app first.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from standardwebhooks import Webhook, WebhookVerificationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from .agent import Agent, Extra, open_agent
from .config import Config, load
from .inbox import Inbox

log = logging.getLogger("nousagents")

MAX_BODY = 32 * 1024 * 1024  # files come inside the message
MAX_ANSWER = 1500  # Kelam refuses more than 1,600 characters
TURN_SECONDS = 10 * 60
STILL_WORKING_SECONDS = 25.0
LEASE = "15m"  # longer than one turn

STILL_WORKING = "Working on it. I'll message you when it's done."
SORRY = "Something went wrong on my side. Please try again."


async def _sprite_env(*args: str) -> None:
    """Best effort: off a Sprite there is nothing to keep awake."""
    if not shutil.which("sprite-env"):
        return
    process = await asyncio.create_subprocess_exec(
        "sprite-env", *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
    )
    _, err = await process.communicate()
    if process.returncode:
        log.warning("sprite-env %s: %s", args[0], err.decode(errors="replace")[:200])


RETRY_AFTER = (2, 10)  # seconds


async def send_reply(reply: dict[str, str], text: str) -> None:
    """Sent again only when the other side surely did not deliver it: it said 503, or we never
    reached it. Anything less certain could put the same text on someone's phone twice."""
    async with httpx.AsyncClient(timeout=20) as http:
        for wait in (*RETRY_AFTER, None):
            try:
                response = await http.post(
                    reply["url"],
                    json={"text": text},
                    headers={"Authorization": f"Bearer {reply['token']}"},
                )
                if response.status_code < 300:
                    return
                problem, again = f"answered {response.status_code}", response.status_code == 503
            except httpx.HTTPError as e:
                problem = type(e).__name__
                again = isinstance(e, httpx.ConnectError | httpx.ConnectTimeout)
            log.warning("reply not delivered: %s", problem)
            if not again or wait is None:
                return
            await asyncio.sleep(wait)


_INLINE = re.compile(r"data:([\w.+-]+/[\w.+-]+);base64,")


def _words(message: dict[str, Any]) -> str:
    """What they said, and the name or address of anything they sent with it."""
    files = [
        a.get("name") or "no name" if _INLINE.match(a["url"]) else a["url"]
        for a in message.get("attachments") or []
    ]
    return "\n".join(
        [message["text"], *(f"[They attached a file: {file}]" for file in files)]
    ).strip()


def _extra(message: dict[str, Any], say: Callable[[str], None] | None) -> Extra:
    files = [
        {"name": a.get("name") or "file", "mime": inline[1], "data": a["url"][inline.end() :]}
        for a in message.get("attachments") or []
        if (inline := _INLINE.match(a["url"]))
    ]
    earlier = [(said["from"], said["text"]) for said in message.get("earlier") or []]
    return Extra(message.get("context") or "", tuple(files), tuple(earlier), say)


def _short(text: str) -> str:
    return text if len(text) <= MAX_ANSWER else text[: MAX_ANSWER - 1].rsplit(" ", 1)[0] + "…"


class Desk:
    """Answers accepted messages one at a time, in the order they came."""

    def __init__(self, agent: Agent, inbox: Inbox) -> None:
        self._agent, self._inbox = agent, inbox
        self._listening: dict[str, Callable[[str, str], None]] = {}
        self._stopped: set[str] = set()
        self._turn: tuple[str, asyncio.Future[str]] | None = None
        self._busy = asyncio.Lock()
        self._queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._waiting: dict[str, asyncio.Event] = {}
        for message in inbox.unanswered():
            self._put(message)

    def _put(self, message: dict[str, Any]) -> None:
        self._waiting[message["message_id"]] = asyncio.Event()
        self._queue.put_nowait(message)

    def accept(self, message: dict[str, Any]) -> None:
        if self._inbox.add(message):
            self._put(message)

    async def answer(self, message_id: str) -> str:
        waiting = self._waiting.get(message_id)
        if waiting:
            await waiting.wait()
        return self._inbox.answer(message_id) or SORRY

    def stream(self, message: dict[str, Any], gone: Callable[[], Any]) -> AsyncIterator[str]:
        """Accepts a message and tells how its answer comes along, as server-sent events: `start`
        when its turn comes, `text` for each piece, then `done` with the whole answer. Stops the
        agent if the sender hangs up."""
        events: asyncio.Queue[tuple[str, str]] = asyncio.Queue()
        # Before it is accepted, so that nothing is missed.
        self._listening[message["message_id"]] = lambda *event: events.put_nowait(event)
        self.accept(message)
        return self._tell(message["message_id"], events, gone)

    async def _tell(
        self, message_id: str, events: asyncio.Queue[tuple[str, str]], gone: Callable[[], Any]
    ) -> AsyncIterator[str]:
        whole = asyncio.ensure_future(self.answer(message_id))
        quiet = 0
        try:
            while not (whole.done() and events.empty()):
                try:
                    kind, text = await asyncio.wait_for(events.get(), 0.5)
                    yield f"event: {kind}\ndata: {json.dumps({'text': text})}\n\n"
                except TimeoutError:
                    if await gone():
                        return
                    quiet += 1
                    if quiet % 20 == 0:
                        yield ": still here\n\n"
            yield f"event: done\ndata: {json.dumps({'text': whole.result()})}\n\n"
        finally:
            whole.cancel()
            self._listening.pop(message_id, None)
            self._stop(message_id)

    def _stop(self, message_id: str) -> None:
        if message_id in self._waiting:
            self._stopped.add(message_id)
            if self._turn and self._turn[0] == message_id:
                self._turn[1].cancel()

    async def forget(self, conversation: str | None) -> None:
        async with self._busy:  # not in the middle of an answer that would write it back
            await self._agent.forget(conversation)
            self._inbox.forget_answers()

    async def work(self) -> None:
        while True:
            message = await self._queue.get()
            await _sprite_env("keep-awake", "--for", LEASE)
            try:
                async with self._busy:
                    await self._handle(message)
            except Exception:
                log.exception("message failed")
            finally:
                self._stopped.discard(message["message_id"])
                self._waiting.pop(message["message_id"]).set()
                if self._queue.empty():
                    await _sprite_env("keep-awake", "--release")

    async def _handle(self, message: dict[str, Any]) -> None:
        message_id, reply = message["message_id"], message.get("reply")
        answer = SORRY
        if message_id in self._stopped:
            answer = ""
        elif self._inbox.start(message_id):
            tell = self._listening.get(message_id)
            if tell:
                tell("start", "")
            say = (lambda text: tell("text", text)) if tell else None
            turn = asyncio.ensure_future(
                self._agent.run(
                    message["conversation"]["id"], message_id, _words(message), _extra(message, say)
                )
            )
            self._turn = (message_id, turn)
            try:
                async with asyncio.timeout(TURN_SECONDS):
                    done, _ = await asyncio.wait({turn}, timeout=STILL_WORKING_SECONDS)
                    if not done and reply:
                        await send_reply(reply, STILL_WORKING)
                    answer = await turn or SORRY
            except asyncio.CancelledError:
                if message_id not in self._stopped:
                    raise
                answer = ""
            except Exception:
                log.exception("turn failed")
            finally:
                self._turn = None
                turn.cancel()
        # Saved before it is sent: a stop between the two costs a reply, never repeats one.
        self._inbox.finish(message_id, answer)
        if reply:
            await send_reply(reply, _short(answer))


def _problem(message: Any, config: Config) -> str | None:
    if not isinstance(message, dict):
        return "expected a JSON object"
    conversation = message.get("conversation")
    if not isinstance(conversation, dict) or not isinstance(conversation.get("id"), str):
        return "conversation.id is required"
    attachments = message.get("attachments") or []
    if not isinstance(attachments, list) or not all(
        isinstance(a, dict) and isinstance(a.get("url"), str) for a in attachments
    ):
        return "attachments need a url each"
    if not isinstance(message.get("context") or "", str):
        return "context must be text"
    earlier = message.get("earlier") or []
    if not isinstance(earlier, list) or not all(
        isinstance(said, dict)
        and said.get("from") in ("them", "you")
        and isinstance(said.get("text"), str)
        for said in earlier
    ):
        return "earlier needs a from (them or you) and a text each"
    if not isinstance(message.get("message_id"), str) or not message["message_id"].strip():
        return "message_id is required"
    if not isinstance(message.get("text"), str) or not (message["text"].strip() or attachments):
        return "text is required"
    reply = message.get("reply")
    if reply is not None:
        if not isinstance(reply, dict) or not isinstance(reply.get("token"), str):
            return "reply needs a url and a token"
        if reply.get("url") not in config.reply_urls:
            return "reply.url is not one this agent may answer"
    return None


Open = Callable[[Config, Path], AbstractAsyncContextManager[Agent]]


def signer(secret: str) -> Webhook:
    if not secret:
        raise ValueError("a signing secret is required")
    return Webhook(secret) if secret.startswith("whsec_") else Webhook(secret.encode())


def create_app(config: Config, secret: str, data: Path, open_agent: Open = open_agent) -> Starlette:
    webhook = signer(secret)
    data.mkdir(parents=True, exist_ok=True)

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        inbox = Inbox(data / "inbox.db")
        async with open_agent(config, data) as agent:
            app.state.desk = Desk(agent, inbox)
            worker = asyncio.create_task(app.state.desk.work())
            yield
            worker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await worker
        inbox.close()

    async def signed(request: Request) -> Any:
        """What was sent, or the response that refuses it."""
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_BODY:
                return JSONResponse({"error": "too large"}, 413)
        try:
            return webhook.verify(bytes(body), dict(request.headers))
        except WebhookVerificationError:
            return JSONResponse({"error": "bad signature"}, 401)
        except ValueError:
            return JSONResponse({"error": "expected JSON"}, 400)

    async def messages(request: Request) -> Response:
        message = await signed(request)
        if isinstance(message, Response):
            return message
        problem = _problem(message, config)
        if problem:
            return JSONResponse({"error": problem}, 422)
        desk: Desk = request.app.state.desk
        if request.headers.get("accept") == "text/event-stream" and not message.get("reply"):
            events = desk.stream(message, request.is_disconnected)
            return StreamingResponse(events, media_type="text/event-stream")
        desk.accept(message)
        if message.get("reply"):
            return JSONResponse({"accepted": True}, 202)
        return JSONResponse({"text": await desk.answer(message["message_id"])})

    async def forget(request: Request) -> Response:
        """{"conversation": {"id": ...}} deletes one; {"everything": true} deletes all of it."""
        asked = await signed(request)
        if isinstance(asked, Response):
            return asked
        if asked == {"everything": True}:
            await request.app.state.desk.forget(None)
        elif isinstance(asked, dict) and isinstance(asked.get("conversation"), dict):
            conversation = asked["conversation"].get("id")
            if not isinstance(conversation, str) or not conversation:
                return JSONResponse({"error": "conversation.id is required"}, 422)
            await request.app.state.desk.forget(conversation)
        else:
            return JSONResponse({"error": "say which conversation, or everything"}, 422)
        return JSONResponse({"forgotten": True})

    async def health(_: Request) -> Response:
        return JSONResponse({"agent": config.name})

    return Starlette(
        routes=[
            Route("/messages", messages, methods=["POST"]),
            Route("/forget", forget, methods=["POST"]),
            Route("/health", health),
        ],
        lifespan=lifespan,
    )


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    config = load(Path(os.environ.get("NOUSAGENTS_CONFIG", "agent.toml")))
    secret = Path(os.environ.get("NOUSAGENTS_SECRET_FILE", "secret")).read_text().strip()
    data = Path(os.environ.get("NOUSAGENTS_DATA", "data"))
    uvicorn.run(create_app(config, secret, data), host="0.0.0.0", port=8080)


if __name__ == "__main__":
    main()
