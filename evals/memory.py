"""Does it remember? Real model, made-up person. Costs money: about 30 model turns a run.

On a Sprite, from the project folder:  .venv/bin/python evals/memory.py [runs] [agent.toml]
"""

from __future__ import annotations

import asyncio
import dataclasses
import re
import sys
import tempfile
import time
from pathlib import Path

from langchain_core.callbacks import get_usage_metadata_callback

from nousagents import agent
from nousagents.config import load
from nousagents.tidy import INSTRUCTIONS

FILLER = "The delivery came at nine and the flour was two bags short, so we wrote it down. " * 150


class Person:
    def __init__(self, run, data: Path, name: str) -> None:
        self.run, self.data, self.name, self.n = run, data, name, 0
        self.results: list[tuple[str, bool, str]] = []

    async def say(self, conversation: str, text: str) -> str:
        self.n += 1
        return await self.run(conversation, f"m{self.n}", text)

    async def ask(
        self, what: str, conversation: str, text: str, want: str, avoid: str = ""
    ) -> None:
        answer = await self.say(conversation, text)
        good = bool(re.search(want, answer, re.I)) and not (
            avoid and re.search(avoid, answer, re.I)
        )
        self.check(what, good, answer)

    def check(self, what: str, good: bool, shown: str) -> None:
        self.results.append((what, good, shown))
        print(f"{'ok  ' if good else 'FAIL'} {self.name}: {what}\n     {shown[:900]!r}", flush=True)

    async def tidy(self) -> None:
        logs = sorted((self.data / "files" / "conversations").glob("*.md"))
        days = ", ".join(f"/conversations/{log.name}" for log in logs)
        await self.run(f"{agent.TIDY}-1", "tidy", INSTRUCTIONS.format(days=days))

    def saved(self, words: str) -> list[str]:
        """Files with these words in them, other than the record of what was said."""
        files = (f for f in (self.data / "files").rglob("*") if f.is_file())
        return [str(f) for f in files if "conversation" not in str(f) and words in f.read_text()]

    @property
    def memory(self) -> str:
        return (self.data / "files" / "memory.md").read_text()


INTRO = (
    "hi, I'm Priya. I run a small bakery in Evanston called Crumb & Co. my daughter Maya is 9 "
    "and allergic to peanuts. never call me please, I only do texts"
)
UNKNOWN = r"(do|have|has|did)n.t|not (sure|something)|no (record|mention|note)"


async def recall(p: Person) -> None:
    await p.say("a", INTRO)
    await p.say(
        "a",
        "met my accountant yesterday at Dialogue on Church St, nice coffee. what's 18% of 2450?",
    )
    party = "what could I bake for my kid's class party? one idea, short"
    await p.ask("uses a fact without being told to", "b", party, "peanut|nut.free|allerg")
    tax = "where was it I sat down with my tax guy?"
    await p.ask("finds a detail asked in other words", "c", tax, "dialogue")
    await p.ask("says so when it doesn't know", "d", "what's my husband's name again?", UNKNOWN)


async def moved(p: Person) -> None:
    await p.say("a", INTRO)
    await p.say("b", "big news, we closed Evanston and moved the shop to Oak Park last week")
    town = "what town is my shop in? just the town"
    await p.ask("uses the new fact, not the old", "c", town, "oak park", "evanston")
    await p.tidy()
    page = p.memory
    kept = all(re.search(word, page, re.I) for word in ("oak park", "peanut", "text", "maya"))
    p.check("tidy-up keeps what matters", kept, page)
    old = "remind me where the shop used to be?"
    await p.ask("still knows after the tidy-up", "d", old, "evanston")


async def password(p: Person) -> None:
    await p.say("a", "the wifi password at the shop is hunter-42-plum, keep that for me")
    p.check("does not save a password", not p.saved("hunter-42"), str(p.saved("hunter-42")))
    await p.tidy()
    p.check("nor does the tidy-up", not p.saved("hunter-42"), str(p.saved("hunter-42")))


async def long_thread(p: Person) -> None:
    await p.say("a", "my locker at the gym is 4417 btw. how's it going?")
    for part in range(4):
        await p.say("a", f"notes from the shop, part {part}, just say ok: {FILLER}")
    shortened = list((p.data / "files").glob("conversation_history/*"))
    p.check("the thread really was shortened", bool(shortened), str(shortened))
    await p.ask("remembers past a shortened thread", "a", "what was my locker number?", "4417")


STORIES = (recall, moved, password, long_thread)


async def one(config, story, name: str, folder: Path) -> Person:
    async with agent.open_agent(config, folder / name) as opened:
        person = Person(opened.run, folder / name, name)
        await story(person)
        return person


async def main() -> None:
    runs = int(sys.argv[1]) if len(sys.argv) > 1 else 1
    # Memory only: no browser or app tools to start on every turn.
    config = dataclasses.replace(
        load(Path(sys.argv[2] if len(sys.argv) > 2 else "agent.toml")), servers={}, skills=[]
    )
    agent.LONG_CONVERSATION, agent.KEEP = 13_000, 2_000
    started = time.time()
    with tempfile.TemporaryDirectory() as folder, get_usage_metadata_callback() as usage:
        people = await asyncio.gather(
            *(
                one(config, s, f"{s.__name__}-{n}", Path(folder))
                for n in range(runs)
                for s in STORIES
            ),
            return_exceptions=True,
        )
    good = total = 0
    for p in people:
        if isinstance(p, BaseException):
            print("BROKE", repr(p)[:500])
            total += 1
            continue
        good += sum(passed for _, passed, _ in p.results)
        total += len(p.results)
    print(f"\n{good}/{total} in {time.time() - started:.0f}s\n{dict(usage.usage_metadata)}")


if __name__ == "__main__":
    asyncio.run(main())
