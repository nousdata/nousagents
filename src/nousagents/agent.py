"""The agent: Deep Agents, with the app's tools and add-ons, a shell on this Sprite, and a
memory on its disk."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shutil
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from deepagents import create_deep_agent
from deepagents.backends import LocalShellBackend
from deepagents.middleware.summarization import SummarizationMiddleware
from langchain.agents.middleware import AgentMiddleware
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, SystemMessage
from langchain_core.tools import BaseTool
from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_mcp_adapters.tools import convert_mcp_tool_to_langchain_tool
from langchain_openrouter import ChatOpenRouter
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from mcp.types import CallToolResult, TextContent, Tool

from .config import Config
from .prompt import stamped, system_prompt

log = logging.getLogger("nousagents")

TIDY = "nousagents-tidy"  # conversations that are the nightly tidy-up's start with this

# A text thread never ends, and all of it is sent with each message. Past this many tokens the
# older part becomes a summary; the words themselves stay in /conversations/.
LONG_CONVERSATION = 60_000
KEEP = 12_000


@dataclass(frozen=True)
class Extra:
    """What can come with a message besides its words."""

    context: str = ""  # what the app wants known for this answer, such as the open page
    files: tuple[dict[str, str], ...] = ()  # name, mime and base64: seen for this answer only
    # What was said here before the agent took over, as (them or you, words), oldest first.
    earlier: tuple[tuple[str, str], ...] = ()
    say: Callable[[str], None] | None = None  # given the answer piece by piece as it is written


# (conversation, message id, text, extra) -> answer
Run = Callable[[str, str, str, Extra], Awaitable[str]]


@dataclass(frozen=True)
class Agent:
    run: Run
    # Deletes a conversation, or with None everything it knows and has been told.
    forget: Callable[[str | None], Awaitable[None]]


# Without this the client gives up after 5 seconds and asks again, forever on a long answer.
MODEL_TIMEOUT_MS = 300_000


def _is_claude(config: Config) -> bool:
    """Claude reuses what it has already read, at a twentieth of the price, only when asked to.
    Most other models do it by themselves."""
    return config.model.startswith("anthropic/")


def _instructions(config: Config, same: str, changing: str) -> str | SystemMessage:
    """For Claude, the tools and the part that never changes are marked to be kept for an hour,
    so a new conversation does not pay for them again."""
    if not _is_claude(config):
        return f"{same}\n\n{changing}"
    keep = {"type": "ephemeral", "ttl": "1h"}
    return SystemMessage(
        [
            {"type": "text", "text": same, "cache_control": keep},
            {"type": "text", "text": f"\n\n{changing}"},
        ]
    )


def _model(config: Config) -> BaseChatModel:
    return ChatOpenRouter(
        model=config.model,
        base_url=config.model_url,
        api_key="held-by-the-connector",  # the connector replaces this with the real key
        timeout=MODEL_TIMEOUT_MS,
        reasoning={"effort": config.effort} if config.effort else None,
        model_kwargs={"cache_control": {"type": "ephemeral"}} if _is_claude(config) else {},
    )


# One server's tools, and what it says about using them.
Offer = tuple[list[BaseTool], str]


def _offer(session: Any, name: str, tools: list[Tool], guide: str) -> Offer:
    return [
        convert_mcp_tool_to_langchain_tool(session, tool, server_name=name) for tool in tools
    ], guide


@asynccontextmanager
async def _session(client: MultiServerMCPClient, name: str) -> AsyncIterator[tuple[Any, str]]:
    """A server that does not answer fails in here, so it closes its own connection and leaves
    the others alone."""
    async with client.session(name, auto_initialize=False) as session:
        about = await session.initialize()
        yield session, about.instructions or ""


class _StartedWhenUsed:
    """Stands in for the session of a tool server that runs on this machine. Starting one takes
    seconds (a browser), and most messages never use it, so the first call to it starts it."""

    def __init__(self, client: MultiServerMCPClient, name: str) -> None:
        self._client, self._name = client, name
        self._session: asyncio.Future[Any] | None = None
        self._finished = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    async def _hold(self, ready: asyncio.Future[Any]) -> None:
        # A session has to be closed by the task that opened it, and tool calls come from many.
        try:
            async with _session(self._client, self._name) as (session, _):
                ready.set_result(session)
                await self._finished.wait()
        except Exception as e:
            log.exception("add-on %s did not start, or stopped", self._name)
            if not ready.done():
                ready.set_exception(e)

    async def call_tool(self, *args: Any, **kwargs: Any) -> CallToolResult:
        if self._session is None:
            self._session = asyncio.get_running_loop().create_future()
            self._task = asyncio.create_task(self._hold(self._session))
        try:
            session = await asyncio.shield(self._session)
        except Exception:
            problem = TextContent(type="text", text=f"{self._name} is not working right now.")
            return CallToolResult(content=[problem], isError=True)
        return await session.call_tool(*args, **kwargs)

    async def close(self) -> None:
        self._finished.set()
        if self._task:
            await self._task


def _last_offer(known: Path, server: dict[str, Any]) -> tuple[list[Tool], str] | None:
    if not known.exists():
        return None
    last = json.loads(known.read_text())
    if last["server"] != server:
        return None
    return [Tool.model_validate(tool) for tool in last["tools"]], last["guide"]


def _keep_offer(known: Path, server: dict[str, Any], tools: list[Tool], guide: str) -> None:
    as_json = [tool.model_dump(mode="json", by_alias=True) for tool in tools]
    known.write_text(json.dumps({"server": server, "tools": as_json, "guide": guide}))


@asynccontextmanager
async def _server(
    client: MultiServerMCPClient, name: str, server: dict[str, Any], known: Path
) -> AsyncIterator[Offer]:
    """One server's tools for this turn. For one that runs here, what it offered last time is
    kept in `known`; a new version is a new command, and is asked again."""
    here = server["transport"] == "stdio"
    if here and (last := _last_offer(known, server)):
        later = _StartedWhenUsed(client, name)
        try:
            yield _offer(later, name, *last)
        finally:
            await later.close()
        return
    async with _session(client, name) as (session, guide):
        page = await session.list_tools()
        tools = page.tools
        while page.nextCursor:
            page = await session.list_tools(page.nextCursor)
            tools += page.tools
        if here:
            _keep_offer(known, server, tools, guide)
        yield _offer(session, name, tools, guide)


@asynccontextmanager
async def _tools(
    servers: dict[str, Any], data: Path
) -> AsyncIterator[tuple[list[BaseTool], dict[str, str], list[str]]]:
    """Every server's tools, each on one connection for the whole turn (a browser has to stay
    open between clicks), the servers' guides, and the names of those that did not answer."""
    client = MultiServerMCPClient(servers)
    tools: list[BaseTool] = []
    guides: dict[str, str] = {}
    unavailable: list[str] = []
    async with AsyncExitStack() as open_servers:
        for name, server in servers.items():
            try:
                its_tools, guide = await open_servers.enter_async_context(
                    _server(client, name, server, data / f"tools-{name}.json")
                )
            except Exception:
                log.exception("add-on %s did not start", name)
                unavailable.append(name)
                continue
            tools += its_tools
            if guide:
                guides[name] = guide
        yield tools, guides, unavailable


def _install_skills(config: Config, files: Path) -> list[str]:
    """Fresh copies at each start, so an update here reaches the agent."""
    skills = files / "skills"
    shutil.rmtree(skills, ignore_errors=True)
    for folder in config.skills:
        shutil.copytree(folder, skills / folder.name)
    return ["/skills/"] if config.skills else []


def _mark(conversation: str) -> str:
    return hashlib.sha256(conversation.encode()).hexdigest()[:12]


def _log_exchange(folder: Path, conversation: str, text: str, answer: str) -> None:
    """Every word said, for the agent to search. A file for each conversation and day, so that
    one conversation can be deleted."""
    now = datetime.now(UTC)
    folder.mkdir(exist_ok=True)
    with (folder / f"{now:%Y-%m-%d}-{_mark(conversation)}.md").open("a") as day:
        day.write(f"## {now:%H:%M} UTC\nThem: {text}\n\nYou: {answer}\n\n")


class _ShowFiles(AgentMiddleware):
    """Puts a message's files in front of the model while it answers that message. They are left
    out of the history, where they would be sent and paid for again with every later one."""

    def __init__(self, message_id: str, files: tuple[dict[str, str], ...]) -> None:
        super().__init__()
        self._id = message_id
        self._blocks = [
            {
                "type": "image" if file["mime"].startswith("image/") else "file",
                "base64": file["data"],
                "mime_type": file["mime"],
                "filename": file["name"],
            }
            for file in files
        ]

    async def awrap_model_call(self, request: Any, handler: Any) -> Any:
        messages = [
            HumanMessage([{"type": "text", "text": m.text}, *self._blocks], id=m.id)
            if m.id == self._id
            else m
            for m in request.messages
        ]
        return await handler(request.override(messages=messages))


async def _answer(agent: Any, asked: dict[str, Any], thread: Any, extra: Extra) -> str:
    if not extra.say:
        result = await agent.ainvoke(asked, thread)
        return str(result["messages"][-1].text).strip()
    result = {}
    async for kind, part in agent.astream(asked, thread, stream_mode=["messages", "values"]):
        if kind == "values":
            result = part
            continue
        piece, about = part
        # "|" marks a helper agent at work inside a tool: its words are not the answer.
        if isinstance(piece, AIMessageChunk) and "|" not in about.get(
            "langgraph_checkpoint_ns", ""
        ):
            if piece.text:
                extra.say(piece.text)
    return str(result["messages"][-1].text).strip()


@asynccontextmanager
async def open_agent(
    config: Config, data: Path, model: BaseChatModel | None = None
) -> AsyncIterator[Agent]:
    files = data / "files"
    files.mkdir(parents=True, exist_ok=True)
    memory_file = files / "memory.md"
    skills = _install_skills(config, files)
    # The shell gets these two variables and nothing else of this process's.
    shell = LocalShellBackend(
        root_dir=files, env={"PATH": os.environ["PATH"], "HOME": str(files.resolve())}
    )
    chat_model = model or _model(config)

    async with AsyncSqliteSaver.from_conn_string(str(data / "conversations.db")) as history:

        async def forget(conversation: str | None) -> None:
            if conversation is None:
                for left in [*files.iterdir(), data / "tidied"]:
                    shutil.rmtree(left) if left.is_dir() else left.unlink(missing_ok=True)
                _install_skills(config, files)
                async with history.conn.execute("SELECT DISTINCT thread_id FROM checkpoints") as c:
                    threads = [row[0] for row in await c.fetchall()]
            else:
                threads = [conversation]
                for day in (files / "conversations").glob(f"*-{_mark(conversation)}.md"):
                    day.unlink()
                # Long tool results, and the older part of long conversations.
                for left in ("large_tool_results", "conversation_history"):
                    shutil.rmtree(files / left, ignore_errors=True)
            for thread in threads:
                await history.adelete_thread(thread)

        async def run(conversation: str, message_id: str, text: str, extra: Extra = Extra()) -> str:
            # Opened each turn, so an app can change its tools without a restart here.
            if not memory_file.exists():
                memory_file.write_text("# What I know about the person I work for\n")
            tidying = conversation.startswith(TIDY)
            async with _tools({} if tidying else config.servers, data) as (
                tools,
                guides,
                unavailable,
            ):
                agent = create_deep_agent(
                    model=chat_model,
                    tools=tools,
                    # Read each turn: another conversation may have added to it.
                    system_prompt=_instructions(
                        config,
                        *system_prompt(
                            config.instructions,
                            guides,
                            memory_file.read_text(),
                            unavailable,
                            extra.context,
                        ),
                    ),
                    skills=skills or None,
                    backend=shell,
                    # Takes the place of the built-in one, which waits far longer.
                    middleware=[
                        SummarizationMiddleware(
                            chat_model,
                            backend=shell,
                            trigger=("tokens", LONG_CONVERSATION),
                            keep=("tokens", KEEP),
                        ),
                        *([_ShowFiles(message_id, extra.files)] if extra.files else []),
                    ],
                    checkpointer=history,
                )
                thread = {"configurable": {"thread_id": conversation}}
                before = []
                if extra.earlier and not (await agent.aget_state(thread)).values.get("messages"):
                    before = [
                        (AIMessage if who == "you" else HumanMessage)(words)
                        for who, words in extra.earlier
                    ]
                # The id makes a message that is run again replace itself in the history.
                asked = {"messages": [*before, HumanMessage(stamped(text), id=message_id)]}
                answer = await _answer(agent, asked, thread, extra)
            if tidying:
                # It has read whole conversations, and nothing will be asked of it again.
                await history.adelete_thread(conversation)
            else:
                _log_exchange(files / "conversations", conversation, text, answer)
            return answer

        yield Agent(run, forget)
