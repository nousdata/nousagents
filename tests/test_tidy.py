"""The tidy-up against the real service, with a stand-in for the agent."""

import os
from contextlib import asynccontextmanager

import pytest
from starlette.testclient import TestClient

from nousagents import server
from nousagents.agent import TIDY, Agent
from nousagents.config import Config
from nousagents.tidy import tidy

CONFIG = Config("ace", "Be brief.", "m", "http://model")


def night(tmp_path, answer="Tidied."):
    seen = []

    async def run(conversation, message_id, text, extra):
        seen.append((conversation, text))
        return answer

    @asynccontextmanager
    async def opened(config, data):
        yield Agent(run, None)

    with TestClient(server.create_app(CONFIG, "s3cret", tmp_path, opened)) as http:
        return tidy(tmp_path, "s3cret", http), seen


@pytest.fixture
def talked(tmp_path):
    folder = tmp_path / "files" / "conversations"
    folder.mkdir(parents=True)
    (folder / "2026-12-27.md").write_text("Them: I moved to Naperville")
    os.utime(folder / "2026-12-27.md", (1_000, 1_000))
    (tmp_path / "files" / "memory.md").write_text("lives in Chicago")
    return tmp_path


def test_reads_the_new_days_keeps_the_old_page_and_rests_when_nothing_is_new(talked):
    done, seen = night(talked)
    assert done == "Tidied."
    assert seen[0][0].startswith(TIDY) and "/conversations/2026-12-27.md" in seen[0][1]
    (before,) = (talked / "files" / "memory-before").glob("*.md")
    assert before.read_text() == "lives in Chicago"
    assert night(talked) == ("nothing new", [])


def test_a_failed_night_is_tried_again(talked):
    with pytest.raises(RuntimeError):
        night(talked, answer="")
    assert night(talked)[0] == "Tidied."
