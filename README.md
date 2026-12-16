# lunch-bot

[![CI](https://github.com/Gnaiqing/lunch-bot/actions/workflows/ci.yml/badge.svg)](https://github.com/Gnaiqing/lunch-bot/actions/workflows/ci.yml)

A Slack bot for choosing lunch together. It maintains a restaurant pool, creates
polls with a mix of cuisines, records votes, and announces the winner. A human
organizer creates the group-order link and places the order.

One bot can serve multiple channels. **Poll commands apply to the channel where
you send them**, and each channel has its own poll, choices, and votes. The
restaurant pool is shared across channels.

## Start using the bot in Slack

If the bot is already installed in your workspace, you do not need to install
Python or configure API keys. Ask the bot administrator if it has not been installed.

1. Invite the bot to your channel with `/invite @lunch-bot`, selecting the installed
   bot from Slack's suggestions. There is no channel allowlist.
2. Mention the bot and inspect the restaurant pool:
   ```text
   @lunch-bot show current restaurants
   ```
3. Create a poll from the pool:
   ```text
   @lunch-bot create a poll with 4 choices
   ```
4. Click **Vote** beside the restaurants you like. You can vote for multiple
   choices; click a choice again to remove your vote. Counts update in the message.
5. When everyone has voted, close the poll:
   ```text
   @lunch-bot close the current poll
   ```
   The bot disables voting and announces the winner. The organizer then creates
   an Uber Eats group order, posts its link in the channel, and places the order
   after everyone adds their items. The bot does not create or place orders.

Use Slack's actual bot mention rather than typing its name as plain text. The
examples use `@lunch-bot`; select your workspace's installed bot if its display
name differs. Commands are conversational and also accept `polly` for `poll`.

Restaurant names in polls link to Google Maps. Saved Maps URLs are preferred;
older CSV entries without a URL use a Maps search with their name, stored address,
and Place ID when available. Rendering a poll does not require a Places API call.

**Polls do not close automatically by default.** Automatic scheduling is optional
and must be enabled by the administrator. Each channel can have one open poll at
a time; requesting another leaves the existing poll and its votes unchanged.

## Everyday commands

Send these in the channel whose poll you want to manage. All members can use them.

| What you want to do | Example |
|---|---|
| Get help | `@lunch-bot help` |
| See the shared restaurant pool | `@lunch-bot show current restaurants` |
| See this channel's open poll | `@lunch-bot show the current poll` |
| Create a random poll | `@lunch-bot create a poll with 4 choices` |
| Include a specific restaurant | `@lunch-bot create a poll with 4 choices including Pala 148` |
| Add a restaurant to the poll | `@lunch-bot add Mandy's to the current poll` |
| Add a random restaurant of a cuisine | `@lunch-bot add a pizza restaurant to the current poll` |
| Remove a poll choice | `@lunch-bot remove Miznon from the current poll` |
| Close voting and announce the winner | `@lunch-bot close the current poll` |
| Close the poll and create another | `@lunch-bot close the current poll and start a new poll with 4 choices` |
| Cancel without announcing a winner | `@lunch-bot cancel the current poll` |
| Send an order reminder | `@lunch-bot send the order reminder` |
| Find a stored address and Maps link | `@lunch-bot where is Miznon?` |

Removing a poll choice leaves the restaurant in the shared pool. Closing,
cancelling, and editing a poll leave other channels' polls unchanged. Cancelling
retains the poll record and disables voting without selecting a winner.

Polls default to 5 choices and allow up to 10 (`poll_size` and `max_poll_options`
are configurable). Requested poll sizes must be at least 2 choices.

### Add a new restaurant

```text
@lunch-bot add Pai Northern Thai to the candidate list
```

The bot first checks the existing pool. For a new restaurant, it checks Google
Places and posts a card with the matched name, address, and Maps link. Check the
location and click **Confirm**, or **Not this one** if it is wrong. Only the
person who requested the addition can confirm it, in the original channel.
Nothing is added until confirmation.

Adding a new restaurant directly to a poll also saves it in the shared pool once
confirmed. If a creation request names an unknown restaurant, confirm its match
and then repeat the creation request. Previously removed restaurants require a
manager to restore them.

To look for suggestions without adding anything:

```text
@lunch-bot explore 10 nearby restaurants
```

Exploration searches for restaurants not already in the database, within 5 km of
the configured office, with a rating above 3.0 and a known Google price level of
0–2. It does not add the results automatically. Explicit additions use the
configured search-radius and price limits; Google price levels are an approximate
budget filter rather than an exact meal price.

### Permissions and shared data

Everyone can add restaurants and create, edit, close, replace, or cancel polls.
Only configured managers can edit, remove, restore, or merge entries in the
**shared restaurant pool**. For example:

```text
@lunch-bot remove Miznon from the candidate list
@lunch-bot restore Scotland Yard Pub to the candidate list
@lunch-bot rename Old Name to New Name
@lunch-bot change Miznon's cuisine to Mediterranean
@lunch-bot refresh Miznon's Google Maps location
@lunch-bot merge Raku duplicate into Raku
```

Removing a candidate deactivates it for future selections in every channel and
removes it from the current channel's open poll if present. Bulk removals require
a confirmation card, bound to the original request and poll. Shared restaurant
metadata edits also affect the stored restaurant used across channels.

### If something does not work

- **There is already an open poll:** add or remove choices, close it, or cancel it
  before creating another. Use the explicit close-and-create command to replace it.
- **The pool is empty:** add restaurants and confirm their Google Maps matches,
  or ask the administrator to seed the pool.
- **The bot cannot understand your request:** state the complete action and say
  whether it applies to the *current poll* or the *candidate list*. A bare “yes”
  does not confirm a conversational command; use the confirmation-card buttons.
- **Language routing is unavailable or API credit is insufficient:** ask the
  administrator to check the configured LLM provider and credentials. Mutating
  conversational commands require the LLM; help and list commands remain available.
- **The bot does not respond:** confirm it has joined the channel and that you
  selected its actual Slack mention, then ask the administrator to check the process.

## Administrator setup

See [SETUP.md](SETUP.md) for the full installation and deployment guide.

The bot requires Python 3.11+ and runs through Slack Socket Mode, so it needs no
public HTTP endpoint. To run your own instance:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
pip install -e . --no-deps
cp .env.example .env
cp config.example.yaml config.yaml
```

Configure the following before starting:

- A Slack app with Socket Mode enabled, an app token with `connections:write`,
  and a bot token. Set `SLACK_APP_TOKEN` and `SLACK_BOT_TOKEN`. Subscribe to the
  `app_mention` bot event and grant `app_mentions:read` and `chat:write` scopes.
  Install the app in the workspace and invite it to each desired channel.
  `SLACK_SIGNING_SECRET` is optional for Socket Mode.
- An LLM provider for conversational commands: set `LLM_PROVIDER=openai` with
  `OPENAI_API_KEY`, or `LLM_PROVIDER=anthropic` with `ANTHROPIC_API_KEY`.
  The default provider is Anthropic. Only the selected provider's key is needed.
- `GOOGLE_MAPS_API_KEY` with Places and Geocoding APIs enabled for new restaurant
  validation and exploration. Existing-pool poll creation does not run discovery.
- Office location, price limits, and poll size in `config.yaml`. Set
  `manager_user_ids` or `SLACK_MANAGER_USER_IDS` to the Slack member IDs allowed to
  edit and remove shared candidates. The example defaults are specific to the
  original workspace; replace them for your workspace.

Environment variables override YAML settings. Secrets belong in `.env`, which is
ignored by Git. Local `config.yaml` and SQLite databases are also ignored.

Seed the pool and start the bot:

```bash
python scripts/seed_from_csv.py
python -m lunch_bot.main
```

The seed script uses `restaurants_csv` from the config, defaulting to
`data/restaurants_seed.csv`. You can supply another CSV and database path:

```bash
python scripts/seed_from_csv.py restaurants.csv --db-path lunch_bot.db
```

CSV headers include `name` (required), `cuisine`, `address`, `place_id`, `lat`,
`lng`, `maps_url`, and `price_level`. Rows are deduplicated by place ID or name.
The bot initializes SQLite and connects to Slack; keep the process running to
receive commands and votes. Back up the database to preserve polls and restaurants.

### Optional automatic scheduling

Manual operation is the default. To enable automatic jobs in multiple channels,
configure their IDs and the schedule in `config.yaml`:

```yaml
scheduler_enabled: true
scheduled_channel_ids: ["C_ONE", "C_TWO"]
timezone: America/Toronto
schedule:
  poll_create:    {day: mon, time: "10:00"}
  poll_close:     {day: wed, time: "10:00"}
  order_reminder: {day: thu, time: "10:00"}
  order_deadline: {day: thu, time: "11:00"}
```

Each listed channel gets independent create, close, and reminder jobs at these
times. `order_deadline` is reminder text for the human organizer; it does not
trigger an ordering job. You can also use `SCHEDULER_ENABLED=true` and
`SCHEDULED_CHANNEL_IDS=C_ONE,C_TWO`. Restart the bot after changing configuration.

This target list controls automatic jobs only; manual commands still work in any
channel the bot has joined. If the list is empty, automatic jobs fall back to the
legacy `slack_channel_id` / `SLACK_CHANNEL_ID` setting. Set your own targets before
enabling scheduling.

To give groups separate restaurant pools, office settings, or schedules, run
separate instances with separate configs and database files. A single instance
shares its restaurant pool and scheduling settings across its channels.

### Deployment

On Linux, the [systemd user service](deploy/lunch-bot.service) monitors Slack
Socket Mode. It assumes a checkout at `~/projects/lunch-bot` with a `.venv`.
Adjust both paths if needed. Stop any manually launched copy before enabling it.

```bash
install -Dm644 deploy/lunch-bot.service ~/.config/systemd/user/lunch-bot.service
systemctl --user daemon-reload
systemctl --user enable --now lunch-bot.service
journalctl --user -fu lunch-bot.service
```

The built-in Slack client handles brief disconnects. The bot signals systemd
only when it sees successive pong replies on the same connection, even in quiet
channels. After 90 seconds without progress, systemd terminates the bot and
restarts it after 15 seconds. Unexpected exits also trigger a restart.
Use `systemctl --user restart lunch-bot` after code changes or
`systemctl --user stop lunch-bot` for an intentional stop. Check heartbeat
progress with `systemctl --user show lunch-bot -p WatchdogTimestamp -p NRestarts`.
The watchdog uses the built-in Slack SDK session's `last_ping_pong_time` field.
Verify that the timestamp advances after SDK upgrades.

The service starts with the user manager at login. To run between logins and
at boot, enable user lingering with `loginctl enable-linger "$USER"`.
Running Python directly uses Slack's normal reconnect behavior without systemd
supervision.

The repository also includes an optional [SkyPilot deployment spec](sky.yaml):

```bash
sky launch -c lunch-bot sky.yaml
sky logs lunch-bot
```

See the spec and [SETUP.md](SETUP.md) for secret handling. Preserve the database
when updating or restarting an existing deployment.

## How restaurant selection works

Active restaurants are grouped by normalized cuisine. The bot picks an unused
cuisine uniformly, then a restaurant uniformly within that cuisine, without
repeating restaurants. It covers available cuisines before starting another
round. Explicitly included restaurants count toward diversity when filling the
remaining slots.

**Vote preference weighting and winner cooldowns are disabled.** Historical vote
totals and offer counts remain stored, but do not affect new selections.

## Development

```bash
pip install pytest
pytest -q
```

Tests use fake Slack/API clients and temporary databases; no live credentials or
API calls are needed. CI runs the suite on pushes and pull requests.

| Module | Responsibility |
|---|---|
| `slack_app.py` | Mentions, permissions, confirmation cards, and vote-button handlers |
| `commands.py`, `llm.py` | Command schema, conversational routing, cuisine tagging, and questions |
| `scheduler.py` | Poll creation, closing and winner announcements, and reminders |
| `selection.py` | Cuisine diversity and uniform random sampling |
| `polls.py` | Block Kit messages and vote handling |
| `discovery.py` | Google Places search and restaurant validation |
| `ubereats.py` | Organizer prompts and suggested order search links |
| `db.py`, `models.py` | SQLite persistence and data models |
| `config.py`, `main.py` | Configuration and startup |

SQLite stores shared `restaurants`, channel-specific `polls`, `poll_options`,
`votes`, and pending confirmations. Votes are unique per poll, restaurant, and
Slack user, allowing multiple selections without duplicate votes for one choice.
Closed and cancelled poll records are retained.
