# nousagents

A personal assistant agent for any app, with one computer per person.

Each person gets their own [Fly Sprite](https://sprites.dev): a small private Linux machine that
sleeps when idle and keeps its disk. The agent on it can use your app's tools, a shell, a real
browser, and what it remembers about them. Your app sends it a signed message and gets an answer.

It is new and has not served real users yet.

## Give your app an agent

1. **Expose your app's tools** as an MCP server.
2. **Describe the agent** in an `agent.toml`; start from [examples/agent.toml](examples/agent.toml).
   Any model on OpenRouter works.
3. **Create a Sprite and deploy:**

   ```bash
   fly sprites create my-agent --skip-console
   ./deploy.sh my-agent agent.toml
   ```

4. **Send it messages.** `POST /messages`, signed with
   [Standard Webhooks](https://www.standardwebhooks.com) and the secret `deploy.sh` leaves in
   `/home/sprite/nousagents/secret`:

   ```json
   {
     "message_id": "m_1",
     "conversation": {"id": "c_1"},
     "text": "any new jobs near me?",
     "reply": {"url": "https://your.app/replies", "token": "one-time token"}
   }
   ```

   With `reply`, you get a 202 now and `{"text": ...}` posted to that address later, with the token
   as a bearer token. The address must be listed in `reply_urls`. Without `reply`, the request
   stays open and returns `{"text": ...}`.

A Sprite's address is private at first. To let your app reach it:
`fly sprites config update my-agent --url-auth public`. Unsigned messages are still refused.

## Add an ability

An ability is a folder. List it under `addons` in `agent.toml`. It holds any of:

- `addon.toml`: an MCP server, as a `url` or a `command`
- `SKILL.md`: when and how to use it, which the agent reads when it needs to
- `setup.sh`: anything to install on the Sprite

[addons/browser](addons/browser) is a working example: Chromium on the Sprite, with sign-ins kept
on its disk. To use a hosted browser instead, point `addon.toml` at that one.

An add-on that fails to start does not stop the agent. It is told what is missing and carries on.

## Memory

Plain files on the person's own Sprite:

- `memory.md`: what matters about them, in front of the agent on every message
- `conversations/`: everything said, one file a day, which the agent searches when it needs to

## Keys

Keys for the model and for apps stay in Sprites connectors, which add them on the way out. They are
never on the machine, so the agent can't leak them. The signing secret is on the machine: use a
different one for each person.

## Work on it

```bash
uv sync
uv run pytest
uv run ruff check .
```
