"""One TOML file says which app this Sprite works for. It holds no API keys: model and tool
addresses point at Sprites connectors, which add the key outside the machine.

Abilities are add-ons. An add-on is a folder with any of:
  addon.toml   a tool server (MCP): `url` for one elsewhere, `command` for one run here
  SKILL.md     how to use it well, read by the agent only when a task calls for it
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class Config:
    name: str
    instructions: str
    model: str
    model_url: str
    # How hard the model thinks before it answers: low, medium or high. Empty is its own default.
    effort: str = ""
    # Where answers may be sent. A message naming any other address is refused.
    reply_urls: tuple[str, ...] = ()
    # Tool servers by name, as MCP connections.
    servers: dict[str, dict[str, Any]] = field(default_factory=dict)
    skills: tuple[Path, ...] = ()


def _server(name: str, raw: dict[str, Any]) -> dict[str, Any]:
    if "url" in raw:
        return {"transport": "streamable_http", "url": raw["url"]}
    if "command" in raw:
        command, *args = raw["command"]
        return {"transport": "stdio", "command": command, "args": args}
    raise ValueError(f"{name}: a tool server needs a url or a command")


def load(path: Path) -> Config:
    raw = tomllib.loads(path.read_text())
    reply_urls = tuple(raw.get("reply_urls", ()))
    if any(not url.startswith("https://") for url in reply_urls):
        raise ValueError("reply_urls must be https://")
    servers = {name: _server(name, server) for name, server in raw.get("mcp", {}).items()}
    skills = []
    for entry in raw.get("addons", ()):
        folder = (path.parent / entry).resolve()
        manifest, skill = folder / "addon.toml", folder / "SKILL.md"
        if not manifest.exists() and not skill.exists():
            raise ValueError(f"no add-on at {folder}")
        if manifest.exists():
            servers[folder.name] = _server(folder.name, tomllib.loads(manifest.read_text()))
        if skill.exists():
            skills.append(folder)
    return Config(
        name=raw["name"],
        instructions=raw["instructions"],
        model=raw["model"],
        model_url=raw["model_url"],
        effort=raw.get("effort", ""),
        reply_urls=reply_urls,
        servers=servers,
        skills=tuple(skills),
    )
