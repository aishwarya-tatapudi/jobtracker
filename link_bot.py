"""
Telegram Link Keeper Bot

Send or forward any message containing links (certificates, courses, GitHub
repos, articles...) and the bot classifies each link with Claude, files it
into a Notion database, and then nudges you to actually USE what you saved
instead of letting it rot in a folder.

Anti-hoarding features:
  * every saved link starts in the "Inbox" and stays on your conscience
  * daily nudge: the bot resurfaces links you saved but never opened
  * /next picks one thing for you to do right now (quick wins first)
  * /stats shows your saved-vs-used ratio so hoarding is visible
"""

import html
import io
import csv
import logging
import os
import random
import re
import sqlite3
from datetime import datetime, timedelta

import requests
from anthropic import Anthropic
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)
logger = logging.getLogger(__name__)

DB_PATH = os.environ.get(
    "LINK_DB_PATH", os.path.join(os.path.dirname(__file__), "links.db")
)
anthropic = Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])

NOTION_TOKEN = os.environ.get("NOTION_TOKEN", "")
NOTION_DATABASE_ID = os.environ.get("NOTION_DATABASE_ID", "")
NOTION_PARENT_PAGE_ID = os.environ.get("NOTION_PARENT_PAGE_ID", "")
NOTION_VERSION = "2022-06-28"

CATEGORIES = ["certificate", "course", "github", "article", "video", "job", "other"]

CATEGORY_EMOJI = {
    "certificate": "🎓",
    "course": "📚",
    "github": "💻",
    "article": "📰",
    "video": "🎬",
    "job": "💼",
    "other": "🔗",
}

EFFORT_LABEL = {
    "quick": "⚡ quick (< 15 min)",
    "medium": "⏱ medium (15–60 min)",
    "deep": "🧠 deep (1 hr+)",
}

NUDGE_AFTER_DAYS = 2      # leave a link alone this long before first nudge
NUDGES_PER_DAY = 2        # max links resurfaced per daily nudge
SNOOZE_DAYS = 3           # how long "snooze" and an ignored nudge sleep for


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS links (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                url            TEXT UNIQUE,
                title          TEXT,
                category       TEXT,
                summary        TEXT,
                action         TEXT,
                effort         TEXT,
                shared_by      TEXT,
                saved_at       TEXT,
                status         TEXT DEFAULT 'inbox',
                snooze_until   TEXT,
                nudge_count    INTEGER DEFAULT 0,
                used_at        TEXT,
                notion_page_id TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS meta (
                key   TEXT PRIMARY KEY,
                value TEXT
            )
        """)
        conn.commit()


def meta_get(key: str) -> str:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else ""


def meta_set(key: str, value: str):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        conn.commit()


def save_link(url, title, category, summary, action, effort, shared_by, notion_page_id):
    saved_at = datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC")
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            """INSERT OR IGNORE INTO links
               (url, title, category, summary, action, effort,
                shared_by, saved_at, status, notion_page_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'inbox', ?)""",
            (url, title, category, summary, action, effort,
             shared_by, saved_at, notion_page_id),
        )
        conn.commit()
        return cur.lastrowid or 0


def get_link(link_id: int) -> dict | None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM links WHERE id = ?", (link_id,)).fetchone()
        return dict(row) if row else None


def get_link_by_url(url: str) -> dict | None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM links WHERE url = ?", (url,)).fetchone()
        return dict(row) if row else None


def list_links(category: str = "", status: str = "") -> list[dict]:
    query = "SELECT * FROM links"
    clauses, params = [], []
    if category:
        clauses.append("category = ?")
        params.append(category)
    if status:
        clauses.append("status = ?")
        params.append(status)
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY saved_at DESC"
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(query, params).fetchall()]


def set_link_status(link_id: int, status: str):
    used_at = (
        datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC") if status == "done" else None
    )
    with sqlite3.connect(DB_PATH) as conn:
        if used_at:
            conn.execute(
                "UPDATE links SET status = ?, used_at = ? WHERE id = ?",
                (status, used_at, link_id),
            )
        else:
            conn.execute("UPDATE links SET status = ? WHERE id = ?", (status, link_id))
        conn.commit()


def snooze_link(link_id: int, days: float):
    until = (datetime.utcnow() + timedelta(days=days)).strftime("%Y-%m-%d %H:%M UTC")
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE links SET snooze_until = ?, nudge_count = nudge_count + 1 "
            "WHERE id = ?",
            (until, link_id),
        )
        conn.commit()


def parse_ts(value: str) -> datetime | None:
    try:
        return datetime.strptime(value, "%Y-%m-%d %H:%M UTC")
    except (TypeError, ValueError):
        return None


def links_due_for_nudge(limit: int) -> list[dict]:
    """Inbox links old enough to nudge and not currently snoozed."""
    now = datetime.utcnow()
    cutoff = now - timedelta(days=NUDGE_AFTER_DAYS)
    due = []
    for link in list_links(status="inbox"):
        saved = parse_ts(link["saved_at"])
        if not saved or saved > cutoff:
            continue
        snooze = parse_ts(link["snooze_until"] or "")
        if snooze and snooze > now:
            continue
        due.append(link)
    # Least-nagged first, then oldest first, so nudges rotate through the pile
    due.sort(key=lambda l: (l["nudge_count"], l["saved_at"]))
    return due[:limit]


# ---------------------------------------------------------------------------
# Page fetching + classification
# ---------------------------------------------------------------------------

URL_RE = re.compile(r"https?://[^\s<>\"')\]]+")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )
}


def fetch_page_text(url: str) -> str:
    from bs4 import BeautifulSoup

    resp = requests.get(url, headers=HEADERS, timeout=15)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    for tag in soup(["script", "style", "nav", "footer"]):
        tag.decompose()
    meta_bits = []
    for name in ("og:title", "og:description", "og:site_name", "description"):
        tag = soup.find("meta", property=name) or soup.find("meta", attrs={"name": name})
        if tag and tag.get("content"):
            meta_bits.append(f"META {name}: {tag['content']}")
    page_title = soup.title.get_text(strip=True) if soup.title else ""
    body = soup.get_text(separator=" ", strip=True)[:3000]
    return "\n".join(filter(None, [
        f"PAGE TITLE: {page_title}",
        *meta_bits,
        f"BODY EXCERPT:\n{body}",
    ]))


def classify_link(url: str, page_text: str, message_context: str) -> dict:
    message = anthropic.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=400,
        messages=[{
            "role": "user",
            "content": (
                "You are classifying a link someone saved so it can be filed and "
                "acted on later.\n\n"
                f"Categories (pick exactly one): {', '.join(CATEGORIES)}\n"
                "  certificate = a certification/credential program or exam page\n"
                "  course = an online course, tutorial series, or learning path\n"
                "  github = a GitHub/GitLab repository or code project\n"
                "  article = a blog post, docs page, or written guide\n"
                "  video = a video or video playlist\n"
                "  job = a job posting\n"
                "  other = anything else\n\n"
                "Reply in this EXACT format and nothing else:\n"
                "CATEGORY: <one category from the list>\n"
                "TITLE: <short human-friendly title for the link>\n"
                "SUMMARY: <one sentence: what this is and why it might be useful>\n"
                "ACTION: <one concrete first step to actually use it, imperative, "
                "e.g. 'Do the first module' or 'Clone it and run the demo'>\n"
                "EFFORT: <quick | medium | deep — time to complete that first step>\n\n"
                f"URL: {url}\n"
                f"MESSAGE IT ARRIVED IN (may be empty): {message_context[:500]}\n\n"
                f"PAGE CONTENT (may be empty if fetch failed):\n{page_text}"
            ),
        }],
    )
    text = message.content[0].text.strip()
    fields = {
        "category": "other",
        "title": url,
        "summary": "",
        "action": "Open the link and skim it",
        "effort": "quick",
    }
    for line in text.splitlines():
        for prefix in ("CATEGORY", "TITLE", "SUMMARY", "ACTION", "EFFORT"):
            if line.startswith(f"{prefix}:"):
                value = line.removeprefix(f"{prefix}:").strip()
                if value:
                    fields[prefix.lower()] = value
    if fields["category"] not in CATEGORIES:
        fields["category"] = "other"
    if fields["effort"] not in EFFORT_LABEL:
        fields["effort"] = "medium"
    return fields


# ---------------------------------------------------------------------------
# Notion
# ---------------------------------------------------------------------------

def notion_headers() -> dict:
    return {
        "Authorization": f"Bearer {NOTION_TOKEN}",
        "Notion-Version": NOTION_VERSION,
        "Content-Type": "application/json",
    }


NOTION_DB_PROPERTIES = {
    "Name": {"title": {}},
    "URL": {"url": {}},
    "Category": {"select": {"options": [
        {"name": "certificate", "color": "purple"},
        {"name": "course", "color": "blue"},
        {"name": "github", "color": "gray"},
        {"name": "article", "color": "orange"},
        {"name": "video", "color": "red"},
        {"name": "job", "color": "green"},
        {"name": "other", "color": "default"},
    ]}},
    "Status": {"select": {"options": [
        {"name": "Inbox", "color": "yellow"},
        {"name": "Done", "color": "green"},
        {"name": "Archived", "color": "gray"},
    ]}},
    "Saved": {"date": {}},
    "Shared By": {"rich_text": {}},
    "Summary": {"rich_text": {}},
    "First Step": {"rich_text": {}},
    "Effort": {"select": {"options": [
        {"name": "quick", "color": "green"},
        {"name": "medium", "color": "yellow"},
        {"name": "deep", "color": "red"},
    ]}},
}


def notion_ensure_database() -> str:
    """Return the Notion database ID, creating the database if needed."""
    if not NOTION_TOKEN:
        return ""
    if NOTION_DATABASE_ID:
        return NOTION_DATABASE_ID
    cached = meta_get("notion_database_id")
    if cached:
        return cached
    if not NOTION_PARENT_PAGE_ID:
        logger.warning(
            "Set NOTION_DATABASE_ID or NOTION_PARENT_PAGE_ID to enable Notion sync."
        )
        return ""
    resp = requests.post(
        "https://api.notion.com/v1/databases",
        headers=notion_headers(),
        json={
            "parent": {"type": "page_id", "page_id": NOTION_PARENT_PAGE_ID},
            "title": [{"type": "text", "text": {"content": "Link Keeper"}}],
            "properties": NOTION_DB_PROPERTIES,
        },
        timeout=15,
    )
    resp.raise_for_status()
    db_id = resp.json()["id"]
    meta_set("notion_database_id", db_id)
    logger.info("Created Notion database %s", db_id)
    return db_id


def notion_create_page(db_id: str, url: str, info: dict, shared_by: str) -> str:
    """Create a Notion page for the link. Returns the page ID ('' on failure)."""
    if not db_id:
        return ""
    properties = {
        "Name": {"title": [{"text": {"content": info["title"][:200]}}]},
        "URL": {"url": url},
        "Category": {"select": {"name": info["category"]}},
        "Status": {"select": {"name": "Inbox"}},
        "Saved": {"date": {"start": datetime.utcnow().strftime("%Y-%m-%d")}},
        "Effort": {"select": {"name": info["effort"]}},
    }
    if shared_by:
        properties["Shared By"] = {
            "rich_text": [{"text": {"content": shared_by[:200]}}]
        }
    if info["summary"]:
        properties["Summary"] = {
            "rich_text": [{"text": {"content": info["summary"][:1900]}}]
        }
    if info["action"]:
        properties["First Step"] = {
            "rich_text": [{"text": {"content": info["action"][:1900]}}]
        }
    resp = requests.post(
        "https://api.notion.com/v1/pages",
        headers=notion_headers(),
        json={"parent": {"database_id": db_id}, "properties": properties},
        timeout=15,
    )
    resp.raise_for_status()
    return resp.json()["id"]


def notion_set_status(page_id: str, status: str):
    """Mirror a status change ('Done' / 'Archived') to Notion. Best-effort."""
    if not (NOTION_TOKEN and page_id):
        return
    try:
        resp = requests.patch(
            f"https://api.notion.com/v1/pages/{page_id}",
            headers=notion_headers(),
            json={"properties": {"Status": {"select": {"name": status}}}},
            timeout=15,
        )
        resp.raise_for_status()
    except Exception as exc:
        logger.error("Failed to update Notion page %s: %s", page_id, exc)


# ---------------------------------------------------------------------------
# Formatting + keyboards
# ---------------------------------------------------------------------------

def esc(text) -> str:
    return html.escape(str(text or ""))


def format_link(link: dict, show_action: bool = True) -> str:
    emoji = CATEGORY_EMOJI.get(link["category"], "🔗")
    lines = [
        f"{emoji} <b>{esc(link['title'])}</b>  <i>[{esc(link['category'])}]</i>",
    ]
    if link.get("summary"):
        lines.append(esc(link["summary"]))
    if show_action and link.get("action"):
        effort = EFFORT_LABEL.get(link.get("effort", ""), "")
        lines.append(f"👉 <b>First step:</b> {esc(link['action'])}"
                     + (f"  ({effort})" if effort else ""))
    if link.get("shared_by"):
        lines.append(f"🤝 Shared by {esc(link['shared_by'])}")
    lines.append(esc(link["url"]))
    return "\n".join(lines)


def link_keyboard(link: dict) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔗 Open", url=link["url"])],
        [
            InlineKeyboardButton("✅ Used it", callback_data=f"done:{link['id']}"),
            InlineKeyboardButton(f"😴 Snooze {SNOOZE_DAYS}d", callback_data=f"snooze:{link['id']}"),
            InlineKeyboardButton("🗑 Archive", callback_data=f"archive:{link['id']}"),
        ],
    ])


def days_ago(ts: str) -> int:
    saved = parse_ts(ts)
    return (datetime.utcnow() - saved).days if saved else 0


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    meta_set("owner_chat_id", str(update.effective_chat.id))
    await update.message.reply_text(
        "Hi! Send or forward me any message with links — certificates, courses, "
        "GitHub repos, articles — and I'll classify them and file them in Notion.\n\n"
        "Then I'll make sure you actually USE them:\n"
        "• I'll nudge you about links you saved but never touched\n"
        "• /next — pick one saved link for me to act on right now\n"
        "• /stats — my saved-vs-used scoreboard\n"
        "• /list [category] — what's in the pile (e.g. /list course)\n"
        "• /export — download everything as CSV"
    )


def sender_of(update: Update) -> str:
    """Who shared this link: forward origin if forwarded, else empty."""
    msg = update.message
    origin = getattr(msg, "forward_origin", None)
    if origin is None:
        return ""
    user = getattr(origin, "sender_user", None)
    if user:
        return user.full_name
    for attr in ("sender_user_name", "author_signature"):
        name = getattr(origin, attr, None)
        if name:
            return name
    chat = getattr(origin, "chat", None) or getattr(origin, "sender_chat", None)
    if chat and chat.title:
        return chat.title
    return ""


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    meta_set("owner_chat_id", str(update.effective_chat.id))
    text = update.message.text or update.message.caption or ""
    urls = URL_RE.findall(text)
    if not urls:
        await update.message.reply_text(
            "I didn't find a link in that. Send me a URL (or use /next, /stats, /list)."
        )
        return

    shared_by = sender_of(update)
    seen = set()
    for url in urls:
        url = url.rstrip(".,;")
        if url in seen:
            continue
        seen.add(url)

        existing = get_link_by_url(url)
        if existing:
            age = days_ago(existing["saved_at"])
            await update.message.reply_text(
                f"You already saved this {age} day(s) ago — and it's still "
                f"<b>{esc(existing['status'])}</b>. No re-saving, go use it 😉\n\n"
                + format_link(existing),
                parse_mode="HTML",
                reply_markup=link_keyboard(existing),
            )
            continue

        msg = await update.message.reply_text(f"Classifying {url} ...")
        page_text = ""
        try:
            page_text = fetch_page_text(url)
        except Exception as exc:
            logger.warning("Could not fetch %s: %s", url, exc)

        try:
            info = classify_link(url, page_text, text)
        except Exception as exc:
            logger.error("Classification failed for %s: %s", url, exc)
            await msg.edit_text(f"Sorry, I couldn't process {url}: {exc}")
            continue

        notion_page_id = ""
        notion_note = ""
        try:
            db_id = notion_ensure_database()
            notion_page_id = notion_create_page(db_id, url, info, shared_by)
            notion_note = "📓 Filed in Notion." if notion_page_id else ""
        except Exception as exc:
            logger.error("Notion sync failed for %s: %s", url, exc)
            notion_note = "⚠️ Saved locally, but Notion sync failed."

        link_id = save_link(
            url=url, title=info["title"], category=info["category"],
            summary=info["summary"], action=info["action"], effort=info["effort"],
            shared_by=shared_by, notion_page_id=notion_page_id,
        )
        link = get_link(link_id)
        await msg.edit_text(
            "Saved!\n\n" + format_link(link)
            + (f"\n\n{notion_note}" if notion_note else ""),
            parse_mode="HTML",
            reply_markup=link_keyboard(link),
        )


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    action, _, link_id_str = query.data.partition(":")
    link = get_link(int(link_id_str)) if link_id_str.isdigit() else None
    if not link:
        await query.edit_message_reply_markup(reply_markup=None)
        return

    if action == "done":
        set_link_status(link["id"], "done")
        notion_set_status(link["notion_page_id"], "Done")
        used = len(list_links(status="done"))
        await query.edit_message_text(
            f"✅ <b>{esc(link['title'])}</b> — used! That's {used} link(s) "
            f"you've actually acted on. 🔥",
            parse_mode="HTML",
        )
    elif action == "snooze":
        snooze_link(link["id"], SNOOZE_DAYS)
        await query.edit_message_text(
            f"😴 Snoozed <b>{esc(link['title'])}</b> for {SNOOZE_DAYS} days. "
            f"I <i>will</i> ask again.",
            parse_mode="HTML",
        )
    elif action == "archive":
        set_link_status(link["id"], "archived")
        notion_set_status(link["notion_page_id"], "Archived")
        await query.edit_message_text(
            f"🗑 Archived <b>{esc(link['title'])}</b>. Honest of you.",
            parse_mode="HTML",
        )


async def cmd_next(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Pick one inbox link to act on right now — quick wins first."""
    inbox = list_links(status="inbox")
    if not inbox:
        await update.message.reply_text(
            "Inbox zero — every saved link is used or archived. Go get more links! 🎉"
        )
        return
    order = {"quick": 0, "medium": 1, "deep": 2}
    best = min(order.get(link.get("effort"), 1) for link in inbox)
    candidates = [l for l in inbox if order.get(l.get("effort"), 1) == best]
    link = random.choice(candidates)
    age = days_ago(link["saved_at"])
    await update.message.reply_text(
        f"Do this one. It's been waiting {age} day(s):\n\n" + format_link(link),
        parse_mode="HTML",
        reply_markup=link_keyboard(link),
    )


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    all_links = list_links()
    if not all_links:
        await update.message.reply_text("Nothing saved yet. Send me a link!")
        return
    inbox = [l for l in all_links if l["status"] == "inbox"]
    done = [l for l in all_links if l["status"] == "done"]
    archived = [l for l in all_links if l["status"] == "archived"]
    acted = len(done) + len(archived)
    rate = round(100 * len(done) / max(len(all_links) - len(archived), 1))
    by_cat = {}
    for l in all_links:
        by_cat[l["category"]] = by_cat.get(l["category"], 0) + 1
    cat_lines = "\n".join(
        f"  {CATEGORY_EMOJI.get(c, '🔗')} {c}: {n}"
        for c, n in sorted(by_cat.items(), key=lambda kv: -kv[1])
    )
    oldest = min(inbox, key=lambda l: l["saved_at"]) if inbox else None
    lines = [
        "📊 <b>Saved vs Used</b>",
        f"Saved: {len(all_links)}   ✅ Used: {len(done)}   "
        f"🗑 Archived: {len(archived)}   📥 Waiting: {len(inbox)}",
        f"Use rate: <b>{rate}%</b>",
        "",
        cat_lines,
    ]
    if oldest:
        lines += [
            "",
            f"⏳ Longest-suffering link: <b>{esc(oldest['title'])}</b> "
            f"({days_ago(oldest['saved_at'])} days in the inbox). /next it!",
        ]
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    category = context.args[0].lower() if context.args else ""
    if category and category not in CATEGORIES:
        await update.message.reply_text(
            f"Unknown category. Valid: {', '.join(CATEGORIES)}"
        )
        return
    links = list_links(category=category)
    if not links:
        await update.message.reply_text("Nothing saved there yet.")
        return
    status_emoji = {"inbox": "📥", "done": "✅", "archived": "🗑"}
    lines = [
        f"{status_emoji.get(l['status'], '')} {CATEGORY_EMOJI.get(l['category'], '🔗')} "
        f"<b>{esc(l['title'])}</b>\n{esc(l['url'])}"
        for l in links
    ]
    chunk, chunks = [], []
    for line in lines:
        if sum(len(c) for c in chunk) + len(line) > 3800:
            chunks.append("\n\n".join(chunk))
            chunk = []
        chunk.append(line)
    if chunk:
        chunks.append("\n\n".join(chunk))
    for part in chunks:
        await update.message.reply_text(part, parse_mode="HTML")


async def cmd_export(update: Update, context: ContextTypes.DEFAULT_TYPE):
    links = list_links()
    if not links:
        await update.message.reply_text("Nothing saved yet.")
        return
    fields = ["id", "title", "category", "status", "effort", "saved_at",
              "used_at", "shared_by", "summary", "action", "url"]
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(links)
    bio = io.BytesIO(buf.getvalue().encode())
    bio.name = "links.csv"
    await update.message.reply_document(
        bio, filename="links.csv", caption=f"{len(links)} links exported."
    )


# ---------------------------------------------------------------------------
# Nudges — the "actually use it" engine
# ---------------------------------------------------------------------------

async def daily_nudge(context: ContextTypes.DEFAULT_TYPE):
    chat_id = meta_get("owner_chat_id")
    if not chat_id:
        return
    due = links_due_for_nudge(NUDGES_PER_DAY)
    if not due:
        logger.info("Nudge check: nothing due.")
        return
    for link in due:
        age = days_ago(link["saved_at"])
        nag = link["nudge_count"]
        if nag == 0:
            opener = f"⏳ You saved this {age} days ago and haven't touched it:"
        elif nag == 1:
            opener = f"👀 Still sitting there after {age} days:"
        else:
            opener = (f"🔔 Nudge #{nag + 1}. It's been {age} days — "
                      f"use it or archive it:")
        await context.bot.send_message(
            chat_id=int(chat_id),
            text=f"{opener}\n\n" + format_link(link),
            parse_mode="HTML",
            reply_markup=link_keyboard(link),
        )
        # Sleep it until the next cycle so the daily job doesn't repeat itself
        snooze_link(link["id"], SNOOZE_DAYS)


async def weekly_digest(context: ContextTypes.DEFAULT_TYPE):
    chat_id = meta_get("owner_chat_id")
    if not chat_id:
        return
    all_links = list_links()
    if not all_links:
        return
    week_ago = datetime.utcnow() - timedelta(days=7)
    saved_week = [l for l in all_links
                  if (ts := parse_ts(l["saved_at"])) and ts > week_ago]
    used_week = [l for l in all_links
                 if (ts := parse_ts(l["used_at"] or "")) and ts > week_ago]
    inbox = [l for l in all_links if l["status"] == "inbox"]
    if used_week and len(used_week) >= len(saved_week):
        verdict = "🏆 You used as much as you saved this week. That's the whole point!"
    elif used_week:
        verdict = "👍 Progress — but the pile grew faster than you shrank it."
    else:
        verdict = "📚 Pure collecting this week — zero used. Try /next right now."
    await context.bot.send_message(
        chat_id=int(chat_id),
        text=(
            "🗓 <b>Your week in links</b>\n"
            f"Saved: {len(saved_week)}   ✅ Used: {len(used_week)}   "
            f"📥 Inbox now: {len(inbox)}\n\n{verdict}"
        ),
        parse_mode="HTML",
    )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    token = os.environ["LINK_BOT_TOKEN"]
    init_db()
    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("next", cmd_next))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CommandHandler("list", cmd_list))
    app.add_handler(CommandHandler("export", cmd_export))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(
        (filters.TEXT | filters.CAPTION) & ~filters.COMMAND, handle_message
    ))

    # Nudge daily, digest weekly; first runs delayed so startup settles
    app.job_queue.run_repeating(daily_nudge, interval=86400, first=120)
    app.job_queue.run_repeating(weekly_digest, interval=7 * 86400, first=300)

    logger.info("Link Keeper bot started.")
    app.run_polling()


if __name__ == "__main__":
    main()
