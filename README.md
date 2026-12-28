# nousagents

A personal assistant agent for any app, with one computer per person.

Each person gets their own [Fly Sprite](https://sprites.dev): a small private Linux machine that
sleeps when idle and keeps its disk. The agent on it can use your app's tools, a shell, a real
browser, and what it remembers about them. Your app sends it a signed message and gets an answer.

It is new and has not served real users yet.

## Give your app an agent

1. **Expose your app's tools** as an MCP server. Its `instructions`, if it sends any, are given to
   the agent, so how to use your app can live in your app.
2. **Describe the agent** in an `agent.toml`; start from [examples/agent.toml](examples/agent.toml).
   Any model on OpenRouter works.
3. **Create a Sprite and deploy:**

   ```bash
   fly sprites create my-agent --skip-console
   ./deploy.sh my-agent agent.toml America/Chicago   # the person's time zone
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
   stays open and returns `{"text": ...}`, or, with `Accept: text/event-stream`, sends the answer
   as it is written. Hanging up on that one stops the agent.

   A message can also carry `context` (what the person is looking at, for this answer only),
   `attachments` (`{"name", "url"}`, where a `data:` URL puts an image or PDF in front of the
   model) and `earlier` (what was said in this conversation before the agent took over).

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
- `conversations/`: everything said, in files named by date, which the agent searches when it needs to

At 3 in the morning, their time, the agent reads the new conversations and tidies `memory.md`. The
page from before each tidy-up is kept in `memory-before/`. Nights with nothing new use no model.

A long conversation is shortened to a summary past 60,000 tokens, so an endless text thread doesn't
make every message cost more. The words stay in `conversations/`.

To delete, send a signed `POST /forget` with `{"conversation": {"id": ...}}` or
`{"everything": true}`. What it had already noted in `memory.md` stays when one conversation goes.

## Keep it to your app

If your app has rules about what may be done, such as asking before something is sent, enforce them
in your tools and take away every other way out:

```bash
echo '{"rules":[{"domain":"your.app","action":"allow"}]}' |
  fly sprites network-policy set my-agent --file - --yes
```

The model and your tools still work, because they go through connectors. The shell and a browser
can then reach nothing else.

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
