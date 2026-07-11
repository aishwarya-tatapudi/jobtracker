# jobtracker

Two Telegram bots that share this repo:

| Bot | File | What it does |
| --- | --- | --- |
| Job Tracker | `bot.py` | Send a job posting URL → extracts title/company/contacts, tracks application status, emails follow-up reminders. |
| Link Keeper | `link_bot.py` | Send/forward any message with links (certificates, courses, GitHub repos, articles) → classifies them, files them in Notion, and nudges you to actually use them. |

---

## Link Keeper bot

The problem it solves: people send you a great course, a certification, a repo —
you save it and never open it again. Link Keeper turns "saved" into a to-do,
not a graveyard.

### What happens when you send it a link

1. Extracts every URL in the message (works with forwarded messages too — it
   records **who shared it** with you).
2. Fetches the page and asks Claude to classify it: `certificate`, `course`,
   `github`, `article`, `video`, `job`, or `other` — plus a one-line summary,
   a concrete **first step** ("Do module 1", "Clone it and run the demo"),
   and an effort estimate (quick / medium / deep).
3. Files it as a page in your **Notion database** (status = Inbox) and in a
   local SQLite db.
4. Replies with the classification and buttons: **Open · ✅ Used it ·
   😴 Snooze · 🗑 Archive**. Marking it used/archived updates Notion too.

### How it makes you *use* the links

- **Daily nudges** — links sitting untouched in the inbox for 2+ days get
  resurfaced (max 2/day, least-nagged first). Snoozing is allowed; forgetting
  is not.
- **`/next`** — "give me one thing to do right now." Picks an inbox link,
  quick wins first, with its suggested first step.
- **`/stats`** — saved vs used scoreboard, use rate %, and your
  longest-suffering link.
- **Weekly digest** — how many you saved vs actually used this week, with an
  honest verdict.
- Re-sending a link you already saved doesn't re-save it — the bot calls you
  out and shows how long it's been waiting.

Other commands: `/list [category]`, `/export` (CSV).

### Setup

1. **Telegram bot**: talk to [@BotFather](https://t.me/BotFather), `/newbot`,
   copy the token.
2. **Notion integration**:
   - Create an internal integration at
     https://www.notion.so/my-integrations and copy the secret.
   - Either point the bot at an **existing database** (copy its ID from the
     URL) — it needs properties `Name` (title), `URL` (url), `Category`
     (select), `Status` (select), `Saved` (date), `Shared By`, `Summary`,
     `First Step` (rich text), `Effort` (select) —
   - **or** just give it a parent **page** ID and it creates a "Link Keeper"
     database there on first use.
   - Either way, share that page/database with your integration
     (page → ⋯ → Connections).
3. **Environment variables**:

   | Variable | Required | Purpose |
   | --- | --- | --- |
   | `LINK_BOT_TOKEN` | yes | Telegram bot token from BotFather |
   | `ANTHROPIC_API_KEY` | yes | Claude API key for classification |
   | `NOTION_TOKEN` | for Notion sync | Notion integration secret |
   | `NOTION_DATABASE_ID` | one of these | Existing Notion database to file links into |
   | `NOTION_PARENT_PAGE_ID` | one of these | Page under which to auto-create the database |
   | `LINK_DB_PATH` | no | SQLite path (default `links.db` next to the script) |

   Without `NOTION_TOKEN` the bot still works — links are saved locally only.

4. **Run**: `pip install -r requirements.txt && python link_bot.py`

### Deploying on Railway

`railway.toml` starts the job tracker (`python bot.py`). To run Link Keeper,
add a **second service** on the same repo and override its start command to
`python link_bot.py` (service → Settings → Deploy → Custom Start Command),
with the env vars above. Give each service its own volume and point
`DB_PATH` / `LINK_DB_PATH` at it so the SQLite data survives deploys.

---

## Job Tracker bot

Send a job posting URL and it saves title, company, and recruiter contact info
(extracted by Claude), tracks status (applied → phone screen → interview →
offer / rejected / withdrawn), supports search and CSV export, and emails you
an Excel sheet of applications needing follow-up after 1.5 weeks.

Env vars: `TELEGRAM_BOT_TOKEN`, `ANTHROPIC_API_KEY`, `DB_PATH` (optional),
and for follow-up email: `GMAIL_USER`, `GMAIL_APP_PASSWORD`, `ALERT_EMAIL`.
