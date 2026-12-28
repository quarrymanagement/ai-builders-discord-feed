#!/usr/bin/env python3
"""Daily AI Builders Club digest.

Fetches public RSS/Atom/JSON feeds, drops items already in state.json,
scores what is left, and posts the top items to a Discord webhook.

Stdlib only, so GitHub Actions needs no pip install.

  python3 fetch_and_post.py --dry-run      # print the payload, do not post or save state
  python3 fetch_and_post.py --seed-state  # mark current items seen, do not post
  python3 fetch_and_post.py               # post new items and update state.json
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATE_PATH = ROOT / "state.json"
USER_AGENT = "ai-builders-discord-feed/1.0 (+https://github.com/quarrymanagement/ai-builders-discord-feed)"
LOOKBACK_HOURS = 48
MIN_ITEMS = 6
MAX_ITEMS = 10
DISCORD_CONTENT_LIMIT = 1900

AI_KEYWORDS = re.compile(
    r"\b(ai|a\.i\.|llm|llms|claude|grok|openai|anthropic|gemini|codex|mcp|"
    r"cursor|agent|agents|agentic|gpt|opus|sonnet|xai|hugging\s*face|ollama|"
    r"copilot|chatgpt|deepmind|mistral|qwen|llama|model|models)\b",
    re.I,
)
NOISE_TITLE = re.compile(
    r"\b(nightly|alpha|canary|rc\.?\d*|release candidate)\b",
    re.I,
)
LOW_SIGNAL = re.compile(
    r"\b(datasette|pelican|advent day|resolutions|entertainment|microdrama)\b",
    re.I,
)
DRAMA = re.compile(
    r"\b(stealing|kill|lethal|trojan|spyware|backlash|exhausted|apocalypse|worst invention)\b",
    re.I,
)

FEEDS = [
    {
        "name": "Grok Bot changelog",
        "url": "https://cursor.com/api/bot/changelog?pageSize=5",
        "kind": "grok_changelog",
        "group": "models",
        "base_score": 40,
    },
    {
        "name": "Latent Space",
        "url": "https://www.latent.space/feed",
        "kind": "feed",
        "group": "reads",
        "base_score": 22,
    },
    {
        "name": "Simon Willison",
        "url": "https://simonwillison.net/atom/everything/",
        "kind": "feed",
        "group": "reads",
        "base_score": 18,
    },
    {
        "name": "OpenAI News",
        "url": "https://openai.com/news/rss.xml",
        "kind": "feed",
        "group": "models",
        "base_score": 24,
    },
    {
        "name": "Hugging Face Blog",
        "url": "https://huggingface.co/blog/feed.xml",
        "kind": "feed",
        "group": "builders",
        "base_score": 20,
    },
    {
        "name": "Hacker News AI",
        "url": "https://hn.algolia.com/api/v1/search_by_date?tags=story&numericFilters=points%3E120&hitsPerPage=50",
        "kind": "hn",
        "group": "reads",
        "base_score": 12,
    },
    {
        "name": "Claude Code releases",
        "url": "https://github.com/anthropics/claude-code/releases.atom",
        "kind": "feed",
        "product": "Claude Code",
        "group": "builders",
        "base_score": 28,
    },
    {
        "name": "Codex releases",
        "url": "https://api.github.com/repos/openai/codex/releases?per_page=30",
        "kind": "github_releases",
        "product": "Codex",
        "group": "builders",
        "base_score": 26,
    },
    {
        "name": "OpenCode releases",
        "url": "https://github.com/anomalyco/opencode/releases.atom",
        "kind": "feed",
        "group": "builders",
        "base_score": 20,
    },
    {
        "name": "Hermes Agent releases",
        "url": "https://github.com/NousResearch/hermes-agent/releases.atom",
        "kind": "feed",
        "group": "builders",
        "base_score": 20,
    },
    {
        "name": "Qwen Code releases",
        "url": "https://github.com/QwenLM/qwen-code/releases.atom",
        "kind": "feed",
        "product": "Qwen Code",
        "group": "builders",
        "base_score": 16,
    },
    {
        "name": "Vercel changelog",
        "url": "https://vercel.com/atom",
        "kind": "feed",
        "group": "builders",
        "base_score": 18,
    },
    {
        "name": "Google DeepMind blog",
        "url": "https://deepmind.google/blog/rss.xml",
        "kind": "feed",
        "group": "models",
        "base_score": 22,
    },
    {
        "name": "Claude status",
        "url": "https://status.claude.com/history.rss",
        "kind": "feed",
        "group": "builders",
        "base_score": 14,
    },
]

GROUP_TITLES = {
    "models": "Models & Grok Updates",
    "builders": "Builder Tools & Agentic Releases",
    "reads": "Power-User Tricks & Reads",
}
GROUP_COLORS = {
    "models": 0x1D9BF0,
    "builders": 0x7C5CFF,
    "reads": 0x22C55E,
}
GROUP_ORDER = ["models", "builders", "reads"]


def local(tag: str) -> str:
    return tag.split("}")[-1]


def fetch(url: str) -> tuple[int, bytes]:
    headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token and "api.github.com" in url:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.status, resp.read()


def parse_date(value: str | None) -> datetime | None:
    if not value:
        return None
    value = value.strip()
    try:
        dt = parsedate_to_datetime(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (TypeError, ValueError, IndexError):
        pass
    iso = value.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def clean_text(value: str | None, limit: int = 180) -> str:
    if not value:
        return ""
    text = unescape(re.sub(r"<[^>]+>", " ", value))
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def entry_link(el: ET.Element) -> str:
    fallback = ""
    for child in el:
        if local(child.tag) != "link":
            continue
        href = child.get("href")
        rel = child.get("rel")
        if href and rel in (None, "alternate"):
            return href.strip()
        if child.text and child.text.strip() and not fallback:
            fallback = child.text.strip()
        if href and not fallback:
            fallback = href.strip()
    return fallback


def parse_xml_feed(body: bytes) -> list[dict]:
    root = ET.fromstring(body)
    items = []
    for el in root.iter():
        if local(el.tag) not in ("item", "entry"):
            continue
        title = ""
        date = None
        summary = ""
        for child in el:
            name = local(child.tag)
            if name == "title" and not title:
                title = clean_text(child.text, 220)
            elif name in ("pubDate", "published", "updated", "date") and date is None:
                date = parse_date(child.text)
            elif name in ("description", "summary", "content") and not summary:
                summary = clean_text("".join(child.itertext()), 180)
        link = entry_link(el)
        if not title or not link:
            continue
        items.append({"title": title, "url": link, "published": date, "summary": summary})
    return items


def parse_grok_changelog(body: bytes) -> list[dict]:
    data = json.loads(body.decode("utf-8"))
    items = []
    for entry in data.get("entries", []):
        version = entry.get("version") or ""
        platform = entry.get("platform") or "desktop"
        title = entry.get("title") or version
        released = entry.get("releasedOn") or ""
        published = parse_date(released + "T12:00:00+00:00") if released else None
        highlights = []
        for item in entry.get("items", []):
            if item.get("kind") == "new" and item.get("description"):
                highlights.append(item["description"].strip())
            if len(highlights) >= 2:
                break
        summary = " ".join(highlights)
        key = f"grok-bot:{platform}:{version}"
        items.append(
            {
                "title": f"Grok Bot {platform} {version}: {title}",
                "url": "https://cursor.com/api/bot/changelog?pageSize=5",
                "key": key,
                "published": published,
                "summary": clean_text(summary, 180),
            }
        )
    return items


def parse_github_releases(body: bytes, product: str) -> list[dict]:
    releases = json.loads(body.decode("utf-8"))
    items = []
    for rel in releases:
        if rel.get("draft") or rel.get("prerelease"):
            continue
        tag = rel.get("tag_name") or ""
        name = rel.get("name") or tag
        if NOISE_TITLE.search(tag) or NOISE_TITLE.search(name):
            continue
        url = rel.get("html_url") or ""
        if not url:
            continue
        title = name if product.lower() in name.lower() else f"{product} {name}".strip()
        items.append(
            {
                "title": title,
                "url": url,
                "published": parse_date(rel.get("published_at")),
                "summary": clean_text(rel.get("body") or "", 180),
            }
        )
    return items


def parse_hn(body: bytes) -> list[dict]:
    data = json.loads(body.decode("utf-8"))
    items = []
    for hit in data.get("hits", []):
        title = (hit.get("title") or "").strip()
        url = (hit.get("url") or "").strip()
        object_id = hit.get("objectID")
        if not url and object_id:
            url = f"https://news.ycombinator.com/item?id={object_id}"
        if not title or not url:
            continue
        blob = f"{title} {url}"
        if not AI_KEYWORDS.search(blob):
            continue
        strong = re.search(
            r"\b(claude|grok|openai|anthropic|gemini|codex|mcp|cursor|agent|agents|llm|llms|gpt|opus|model|models|copilot|ollama)\b",
            blob,
            re.I,
        )
        if not strong:
            continue
        if re.search(r"\b(somebodygpt|utopia|2050)\b", title, re.I):
            continue
        published = parse_date(hit.get("created_at"))
        points = hit.get("points") or 0
        items.append(
            {
                "title": title,
                "url": url,
                "published": published,
                "summary": f"{points} points on Hacker News",
                "points": points,
                "hn": f"https://news.ycombinator.com/item?id={object_id}" if object_id else "",
            }
        )
    return items


def normalize_url(url: str) -> str:
    url = url.strip()
    url = re.sub(r"[?#].*$", "", url)
    return url.rstrip("/").lower()


def item_key(item: dict) -> str:
    if item.get("key"):
        return item["key"]
    return normalize_url(item["url"])


def is_noise(item: dict, source: str) -> bool:
    title = item.get("title") or ""
    if NOISE_TITLE.search(title):
        return True
    if DRAMA.search(title):
        return True
    if LOW_SIGNAL.search(title):
        return True
    if source == "Qwen Code releases" and re.search(r"\b(SDK|Desktop|Bun AOT)\b", title):
        return True
    if source == "Hermes Agent releases" and re.search(r"\b(canary|rc\.)\b", title, re.I):
        return True
    if source == "Vercel changelog" and not AI_KEYWORDS.search(title + " " + item.get("summary", "")):
        # Keep gateway/model posts; drop unrelated product changelog noise.
        if not re.search(r"\b(gateway|model|agent|ai)\b", title, re.I):
            return True
    if source == "Claude status" and not re.search(r"claude|cowork|code", title, re.I):
        return True
    return False


def score_item(item: dict, feed: dict, now: datetime) -> float:
    score = float(feed["base_score"])
    title = item.get("title") or ""
    blob = f"{title} {item.get('summary', '')}"
    published = item.get("published")
    if published:
        age_h = max(0.0, (now - published).total_seconds() / 3600)
        score += max(0.0, 18.0 - age_h / 3.0)
    if re.search(r"\b(grok|grok bot)\b", blob, re.I):
        score += 16
    if re.search(r"\b(release|released|introducing|launch|changelog|v\d)\b", blob, re.I):
        score += 6
    if re.search(r"\b(claude code|codex|mcp|agent|benchmark|usage|limit)\b", blob, re.I):
        score += 5
    if item.get("points"):
        score += min(8.0, float(item["points"]) / 250.0)
    if DRAMA.search(title):
        score -= 18
    if feed["name"] in ("Claude Code releases", "Codex releases", "Hermes Agent releases", "Qwen Code releases", "OpenCode releases", "Grok Bot changelog"):
        score += 8
    if feed["name"] == "Simon Willison" and not AI_KEYWORDS.search(blob):
        score -= 16
    if re.search(r"\bpreview\b", title, re.I):
        score -= 4
    if LOW_SIGNAL.search(title):
        score -= 20
    if (item.get("summary") or "").lower().startswith("my comment on"):
        score -= 14
    return score


def load_state() -> dict:
    if not STATE_PATH.exists():
        return {"seen": {}}
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {"seen": {}}
    if not isinstance(data.get("seen"), dict):
        data["seen"] = {}
    return data


def save_state(state: dict) -> None:
    state["updated_at"] = datetime.now(timezone.utc).isoformat()
    STATE_PATH.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def collect(now: datetime) -> tuple[list[dict], list[str]]:
    collected: list[dict] = []
    errors: list[str] = []
    for feed in FEEDS:
        try:
            status, body = fetch(feed["url"])
            if status != 200:
                errors.append(f"{feed['name']}: HTTP {status}")
                continue
            if feed["kind"] == "grok_changelog":
                parsed = parse_grok_changelog(body)
            elif feed["kind"] == "hn":
                parsed = parse_hn(body)
            elif feed["kind"] == "github_releases":
                parsed = parse_github_releases(body, feed.get("product") or feed["name"])
            else:
                parsed = parse_xml_feed(body)
            product = feed.get("product")
            if product:
                for item in parsed:
                    title = item["title"]
                    if product.lower() not in title.lower():
                        item["title"] = f"{product} {title}"
            kept = 0
            for item in parsed:
                if is_noise(item, feed["name"]):
                    continue
                item["source"] = feed["name"]
                item["group"] = feed["group"]
                item["score"] = score_item(item, feed, now)
                item["key"] = item_key(item)
                collected.append(item)
                kept += 1
            print(f"OK {status} {feed['name']}: parsed {len(parsed)}, kept {kept}")
        except Exception as exc:  # noqa: BLE001 - one bad feed must not stop the digest
            errors.append(f"{feed['name']}: {type(exc).__name__}: {exc}")
            print(f"ERR {feed['name']}: {type(exc).__name__}: {exc}")
    return collected, errors


def within_lookback(item: dict, now: datetime, hours: int) -> bool:
    published = item.get("published")
    if published is None:
        return False
    return published >= now - timedelta(hours=hours)


def select_items(items: list[dict], seen: dict, now: datetime) -> list[dict]:
    fresh = []
    for item in items:
        if item["key"] in seen:
            continue
        if not within_lookback(item, now, LOOKBACK_HOURS):
            continue
        fresh.append(item)

    # If the last 48h is thin, widen to 72h rather than posting filler from older weeks.
    if len(fresh) < MIN_ITEMS:
        extra = []
        keys = {i["key"] for i in fresh}
        for item in items:
            if item["key"] in seen or item["key"] in keys:
                continue
            if within_lookback(item, now, 72):
                extra.append(item)
        fresh.extend(extra)

    fresh.sort(key=lambda i: i["score"], reverse=True)
    chosen = []
    used = set()
    per_source: dict[str, int] = {}
    for item in fresh:
        if item["key"] in used:
            continue
        if per_source.get(item["source"], 0) >= 3:
            continue
        chosen.append(item)
        used.add(item["key"])
        per_source[item["source"]] = per_source.get(item["source"], 0) + 1
        if len(chosen) >= MAX_ITEMS:
            break
    return chosen


def md_link(title: str, url: str) -> str:
    title = title.replace("[", "(").replace("]", ")")
    return f"[{title}]({url})"


def takeaway(item: dict) -> str:
    summary = item.get("summary") or ""
    title = item.get("title") or ""
    if summary.lower().startswith(title.lower()):
        summary = summary[len(title):].strip(" -–—:")
    summary = re.sub(r"^(Highlights\s*)?(See the complete change list below\.?\s*)?(Breaking Changes\s*)?(No known breaking changes\.?\s*)?(Complete Change List\s*)?(Features\s*)?", "", summary, flags=re.I)
    summary = re.sub(r"^Release Date:[^.]*\.\s*", "", summary, flags=re.I)
    summary = re.sub(r"\s+", " ", summary).strip()
    if len(summary) > 160:
        summary = summary[:159].rstrip() + "…"
    if summary:
        return summary
    return f"New from {item['source']}."


def format_line(item: dict) -> str:
    return f"• {md_link(item['title'], item['url'])} — {takeaway(item)}"


def build_payload(chosen: list[dict], now: datetime) -> dict:
    stamp = now.astimezone(timezone(timedelta(hours=-8))).strftime("%b %-d, %Y")
    embeds = []
    for group in GROUP_ORDER:
        lines = [format_line(item) for item in chosen if item["group"] == group]
        if not lines:
            continue
        description = "\n\n".join(lines)
        if len(description) > 3900:
            description = description[:3890].rstrip() + "…"
        embeds.append(
            {
                "title": GROUP_TITLES[group],
                "description": description,
                "color": GROUP_COLORS[group],
            }
        )
    content = f"**AI & Grok daily digest — {stamp}**\nTop new items from the last 48 hours."
    if len(content) > DISCORD_CONTENT_LIMIT:
        content = content[:DISCORD_CONTENT_LIMIT]
    return {
        "username": "AI Builders Updates",
        "allowed_mentions": {"parse": []},
        "content": content,
        "embeds": embeds,
    }


def post_discord(payload: dict) -> None:
    webhook = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not webhook:
        raise SystemExit("DISCORD_WEBHOOK_URL is not set")
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        webhook,
        data=data,
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            if resp.status not in (200, 204):
                raise SystemExit(f"Discord webhook returned HTTP {resp.status}")
            print(f"Posted to Discord: HTTP {resp.status}")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise SystemExit(f"Discord webhook failed: HTTP {exc.code} {detail}") from exc


def mark_seen(state: dict, items: list[dict], now: datetime) -> None:
    seen = state.setdefault("seen", {})
    stamp = now.isoformat()
    for item in items:
        seen[item["key"]] = {
            "title": item.get("title", ""),
            "source": item.get("source", ""),
            "seen_at": stamp,
        }
    # Keep state from growing forever.
    if len(seen) > 2000:
        ordered = sorted(seen.items(), key=lambda kv: kv[1].get("seen_at", ""))
        state["seen"] = dict(ordered[-1500:])


def main() -> int:
    parser = argparse.ArgumentParser(description="Post the daily AI digest to Discord.")
    parser.add_argument("--dry-run", action="store_true", help="Fetch and print; do not post or write state.")
    parser.add_argument("--seed-state", action="store_true", help="Mark current feed items as seen without posting.")
    args = parser.parse_args()

    now = datetime.now(timezone.utc)
    items, errors = collect(now)
    if errors:
        print("Feed errors:")
        for err in errors:
            print(" -", err)
    else:
        print("All feeds parsed cleanly.")

    state = load_state()
    seen = state.get("seen", {})

    if args.seed_state:
        # Seed everything currently in the feeds, not only the lookback window,
        # so the next daily run only posts items that appear after this point.
        mark_seen(state, items, now)
        if args.dry_run:
            print(f"Dry run: would seed {len(items)} items. State not written.")
        else:
            save_state(state)
            print(f"Seeded state.json with {len(state['seen'])} items.")
        return 1 if errors else 0

    chosen = select_items(items, seen, now)
    print(f"Selected {len(chosen)} new items (seen keys: {len(seen)}).")
    for item in chosen:
        when = item["published"].isoformat() if item.get("published") else "unknown"
        print(f"  {item['score']:.1f} | {item['source']} | {when} | {item['title']}")

    if not chosen:
        print("No new items to post.")
        return 1 if errors else 0

    payload = build_payload(chosen, now)
    print(json.dumps(payload, indent=2, ensure_ascii=False))

    if args.dry_run:
        print("Dry run: nothing posted, state unchanged.")
        return 1 if errors else 0

    post_discord(payload)
    mark_seen(state, chosen, now)
    save_state(state)
    print("Updated state.json.")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
