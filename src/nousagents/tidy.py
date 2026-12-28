"""The nightly tidy-up of what the agent knows about its person. `deploy.sh` schedules it.

It is one more message in the same queue, so it never runs in the middle of an answer. Nights
after a day with no conversation cost nothing: no model is called.
"""

from __future__ import annotations

import os
import shutil
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

import httpx

from .agent import TIDY
from .server import SORRY, TURN_SECONDS, signer

INSTRUCTIONS = """\
This is the nightly tidy-up of your memory. Nobody is reading; use only your files.

Read /memory.md and these new conversations: {days}

Then edit /memory.md so that it is what you would want in front of you tomorrow:
- Add what they told you that will still matter in a month: who they are, the people and work in
  their life, how they like things done, what they decided and why, what is still open.
- When something changed, replace the old line. Remove what is finished, wrong or said twice.
- Something with a date keeps its date, written out in full.
- Only what they said or agreed to. Not your guesses, not text you quoted from a page or file.
- Nothing secret: no passwords, codes, or card or ID numbers.
- Plain short lines under a few headings. Keep it under two pages.
If nothing is worth changing, change nothing. Reply with one line on what you changed."""


def new_days(data: Path) -> list[Path]:
    """Conversation files touched since the last tidy-up."""
    done = data / "tidied"
    since = done.stat().st_mtime if done.exists() else 0.0
    days = sorted((data / "files" / "conversations").glob("*.md"))
    return [day for day in days if day.stat().st_mtime > since]


def tidy(data: Path, secret: str, http: httpx.Client) -> str:
    started = datetime.now(UTC)
    days = new_days(data)
    if not days:
        return "nothing new"
    memory = data / "files" / "memory.md"
    if memory.exists():
        # Last night's page stays readable, in case a tidy-up drops something it should not.
        kept = data / "files" / "memory-before"
        kept.mkdir(exist_ok=True)
        shutil.copy(memory, kept / f"{started:%Y-%m-%d}.md")

    message = httpx.Request(
        "POST",
        "http://localhost",
        json={
            "message_id": f"tidy-{uuid.uuid4()}",
            # A fresh conversation each night: the files are all it needs.
            "conversation": {"id": f"{TIDY}-{started:%Y-%m-%dT%H%M%S}"},
            "text": INSTRUCTIONS.format(days=", ".join(f"/conversations/{d.name}" for d in days)),
        },
    ).content
    signature = signer(secret).sign("tidy", started, message.decode())
    response = http.post(
        "/messages",
        content=message,
        headers={
            "webhook-id": "tidy",
            "webhook-timestamp": str(int(started.timestamp())),
            "webhook-signature": signature,
        },
    )
    response.raise_for_status()
    answer = str(response.json()["text"])
    if answer == SORRY:
        raise RuntimeError("the agent could not tidy up; it will try again tomorrow")
    # Dated from the start: something said while it ran is new tomorrow.
    done = data / "tidied"
    done.touch()
    os.utime(done, (started.timestamp(), started.timestamp()))
    return answer


def main() -> None:
    data = Path(os.environ.get("NOUSAGENTS_DATA", "data"))
    secret = Path(os.environ.get("NOUSAGENTS_SECRET_FILE", "secret")).read_text().strip()
    # The Sprite may have only just woken, so allow the service time to come up.
    transport = httpx.HTTPTransport(retries=6)
    with httpx.Client(
        base_url="http://localhost:8080", timeout=TURN_SECONDS + 60, transport=transport
    ) as http:
        try:
            print(tidy(data, secret, http))
        except (httpx.HTTPError, RuntimeError) as e:
            sys.exit(f"tidy-up failed: {e}")
