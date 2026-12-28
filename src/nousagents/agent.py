"""The agent: Deep Agents, with the app's tools and add-ons, a shell on this Sprite, and a
memory on its disk."""

from __future__ import annotations

import logging
import os
import shutil
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from deepagents import create_deep_agent
from deepagents.backends import LocalShellBackend
from deepagents.middleware.summarization import SummarizationMiddleware
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.tools import BaseTool
from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_mcp_adapters.tools import load_mcp_tools
from langchain_openrouter import ChatOpenRouter
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from .config import Config
from .prompt import stamped, system_prompt

log = logging.getLogger("nousagents")

TIDY = "nousagents-tidy"  # conversations that are the nightly tidy-up's start with this

# A text thread never ends, and all of it is sent with each message. Past this many tokens the
# older part becomes a summary; the words themselves stay in /conversations/.
LONG_CONVERSATION = 60_000
KEEP = 12_000

# (conversation, message id, text) -> answer
Run = Callable[[str, str, str], Awaitable[str]]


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


@asynccontextmanager
async def _server(
    client: MultiServerMCPClient, name: str
) -> AsyncIterator[tuple[list[BaseTool], str]]:
    """One server's tools and what it says about using them. A server that does not answer fails
    in here, so it closes its own connection and leaves the others alone."""
    async with client.session(name, auto_initialize=False) as session:
        about = await session.initialize()
        tools = await load_mcp_tools(session, server_name=name, handle_tool_errors=True)
        yield tools, about.instructions or ""


@asynccontextmanager
async def _tools(
    servers: dict[str, Any],
) -> AsyncIterator[tuple[list[BaseTool], dict[str, str], list[str]]]:
    """Every server's tools, each on one connection for the whole turn (a browser has to stay
    open between clicks), the servers' guides, and the names of those that did not answer."""
    client = MultiServerMCPClient(servers)
    tools: list[BaseTool] = []
    guides: dict[str, str] = {}
    unavailable: list[str] = []
    async with AsyncExitStack() as open_servers:
        for name in servers:
            try:
                its_tools, guide = await open_servers.enter_async_context(_server(client, name))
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


def _log_exchange(folder: Path, text: str, answer: str) -> None:
    """Every word said, one file a day, for the agent to search."""
    now = datetime.now(UTC)
    folder.mkdir(exist_ok=True)
    with (folder / f"{now:%Y-%m-%d}.md").open("a") as day:
        day.write(f"## {now:%H:%M} UTC\nThem: {text}\n\nYou: {answer}\n\n")


@asynccontextmanager
async def open_agent(
    config: Config, data: Path, model: BaseChatModel | None = None
) -> AsyncIterator[Run]:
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

        async def run(conversation: str, message_id: str, text: str) -> str:
            # Opened each turn, so an app can change its tools without a restart here.
            if not memory_file.exists():
                memory_file.write_text("# What I know about the person I work for\n")
            tidying = conversation.startswith(TIDY)
            async with _tools({} if tidying else config.servers) as (tools, guides, unavailable):
                agent = create_deep_agent(
                    model=chat_model,
                    tools=tools,
                    # Read each turn: another conversation may have added to it.
                    system_prompt=_instructions(
                        config,
                        *system_prompt(
                            config.instructions, guides, memory_file.read_text(), unavailable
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
                        )
                    ],
                    checkpointer=history,
                )
                # The id makes a message that is run again replace itself in the history.
                result = await agent.ainvoke(
                    {"messages": [HumanMessage(stamped(text), id=message_id)]},
                    {"configurable": {"thread_id": conversation}},
                )
            answer = str(result["messages"][-1].text).strip()
            if not tidying:
                _log_exchange(files / "conversations", text, answer)
            return answer

        yield run
