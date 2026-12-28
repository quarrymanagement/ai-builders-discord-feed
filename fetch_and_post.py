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
import time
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
    "community": "Community Tricks & Workflows from Reddit",
}
GROUP_COLORS = {
    "models": 0x1D9BF0,
    "builders": 0x7C5CFF,
    "reads": 0x22C55E,
    "community": 0xFF6B35,
}
GROUP_ORDER = ["models", "builders", "reads", "community"]


def local(tag: str) -> str:
    return tag.split("}")[-1]


def fetch(url: str) -> tuple[int, bytes]:
    headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token and "api.github.com" in url:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = resp.read()
    if body[:2] == bytes([0x1F, 0x8B]):
        import gzip

        body = gzip.decompress(body)
    return resp.status, body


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
                summary = clean_text("".join(child.itertext()), 700)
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
                "summary": clean_text(summary, 700),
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
                "summary": clean_text(rel.get("body") or "", 700),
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


# ---------------------------------------------------------------------------
# Reddit community feeds
#
# Reddit shut down its public RSS feeds in November 2026 and .json listings
# answer 403 to logged-out clients, so the subreddit "top of the day" listing
# is read from public Redlib mirrors (free, no key). The listing HTML includes
# flair, score, comment count and post text. If every mirror fails for a
# subreddit, the job logs a warning and continues.
# ---------------------------------------------------------------------------

REDDIT_SUBS = ["ClaudeAI", "AI_Agents", "PromptEngineering", "LocalLLaMA", "n8n", "cursor", "ChatGPT"]
REDDIT_MIRRORS = [
    "https://redlib.hbubli.cc",
    "https://redlib.utilibre.org",
    "https://redlib.reallyaweso.me",
]
REDDIT_RSS_MIRRORS = ["https://redlib.hbubli.cc"]
MAX_REDDIT_ITEMS = 4
MAX_REDDIT_PER_SUB = 1

REDDIT_BAD_FLAIR = re.compile(
    r"humou?r|funny|meme|gone wild|not about coding|philosophy|hiring|cofounder|praise|"
    r"resource request|requesting assistance|quick question|question \| help|^help$|^other$|"
    r"educational purpose only|serious replies",
    re.I,
)
REDDIT_GOOD_FLAIR = re.compile(
    r"workflow|tutorial|guide|tips|tricks|resources|showcase|built with|prompt text|"
    r"productivity|use cases|new model|research",
    re.I,
)
REDDIT_DROP_TITLE = re.compile(
    r"\b(meme|lol|lmao|funny|shitpost|rant|vent|venting|hate|hated|annoying|annoyed|frustrat\w*|"
    r"disappointed|ridiculous|unacceptable|worst|scam|drama|hypocrisy|hiring|cofounder|"
    r"unpopular opinion|be honest|anyone else|does anyone|am i the only|is it just me|"
    r"thoughts\?|hot take|farewell|bestie)\b|"
    r"\b(is|are)\b.{0,30}\b(down|broken|slow)\b|"
    r"\b(usage limits?|rate limits?|quota|pricing|price|subscription|refund|charged|charges|"
    r"billing|upgraded|downgraded|paywall|\$\d+)\b|"
    r"\b(malware|trojan|spyware|secretly|lawsuit|stockpiling)\b|"
    r"\[removed|\[deleted|removed by moderator|"
    r"\bvs\.?\b|\bwhich (one|agent|model|tool)\b|"
    r"[\U0001F602\U0001F923\U0001F480]",
    re.I,
)
REDDIT_LOW_EFFORT_QUESTION = re.compile(
    r"^(what|which|how|why|who|when|where|is|are|do|does|did|can|could|should|would|will|any|has|have)\b",
    re.I,
)
REDDIT_PRACTICAL = re.compile(
    r"\b(workflows?|guide|tutorial|tips?|tricks?|prompts?|template|setup|built|build|"
    r"open[- ]sourced?|free|how to|checklist|automation|automating|automate|pipeline|"
    r"tested|stopped|instead|contract|checkpoint|rules?|skills?|agents?|"
    r"released?|release|introducing|toolkit|tools?|json|integration|webhook|"
    r"local|faster|speed|cut|reduces?|saves?|lesson|learned|method|approach|steps?)\b",
    re.I,
)
REDDIT_PERSONAL_SHOWCASE = re.compile(
    r"\b(games?|star wars|rimworld|chess|memoirs?|nephews?|hot wheels|tycoon|cylinder|dad|mom|"
    r"my son|my daughter|vacation|recipe|fan fiction|roleplay)\b|"
    r"\bi feel like\b|\bpushing to main\b|\bnever seen that\b|\bsparring\b",
    re.I,
)
REDDIT_SHARE_SIGNAL = re.compile(
    r"\b(i|we)\s+(built|made|created|open[- ]sourced|released|stopped|tested|wrote|share|sharing|"
    r"put together|turned|figured)|"
    r"\b(workflow|guide|tutorial|free prompt|template|toolkit|introducing|release|sharing my|"
    r"here is|here's|try this|tip|trick|checklist|contract|checkpoint)\b",
    re.I,
)


def parse_redlib_date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.strptime(value.strip(), "%b %d %Y, %H:%M:%S UTC").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _strip_html(fragment: str) -> str:
    fragment = re.sub(r"<!--.*?-->", " ", fragment, flags=re.S)
    fragment = re.sub(r"<[^>]+>", " ", fragment)
    return re.sub(r"\s+", " ", unescape(fragment)).strip()


def parse_redlib_html(body: bytes, sub: str) -> list[dict]:
    html = body.decode("utf-8", "replace")
    items = []
    for block in re.split(r'<div class="post" id="', html)[1:]:
        pid = block.split('"', 1)[0].strip()
        head = re.search(r'<h2 class="post_title">(.*?)</h2>', block, re.S)
        if not head:
            continue
        links = re.findall(r'<a href="(/r/[^"]+/comments/[^"]+)"[^>]*>(.*?)</a>', head.group(1), re.S)
        if not links:
            continue
        permalink, raw_title = links[-1]
        title = _strip_html(raw_title)
        flair_m = re.search(r'class="post_flair"[^>]*>\s*<span>(.*?)</span>', head.group(1), re.S)
        flair = _strip_html(flair_m.group(1)) if flair_m else ""
        created = re.search(r'class="created" title="([^"]+)"', block)
        score_m = re.search(r'class="post_score" title="(\d+)"', block)
        comments_m = re.search(r'class="post_comments" title="(\d+) comments?"', block)
        body_m = re.search(r'class="post_body[^"]*">(.*?)<div class="post_footer"', block, re.S)
        text = _strip_html(body_m.group(1)) if body_m else ""
        if text.lower() in ("comments", "[removed]", "[deleted]"):
            text = ""
        media = bool(re.search(r">\s*(gallery|video)\s*<", block))
        items.append(
            {
                "id": pid,
                "title": title,
                "url": "https://www.reddit.com" + permalink,
                "published": parse_redlib_date(created.group(1) if created else None),
                "summary": text,
                "flair": flair,
                "score_reddit": int(score_m.group(1)) if score_m else None,
                "comments": int(comments_m.group(1)) if comments_m else 0,
                "media": media,
                "sub": sub,
            }
        )
    return items


def parse_redlib_rss(body: bytes, sub: str) -> list[dict]:
    root = ET.fromstring(body)
    items = []
    for el in root.iter():
        if local(el.tag) != "item":
            continue
        title = ""
        link = ""
        date = None
        text = ""
        for child in el:
            name = local(child.tag)
            if name == "title":
                title = _strip_html(child.text or "")
            elif name == "link":
                link = (child.text or "").strip()
            elif name == "pubDate":
                date = parse_date(child.text)
            elif name == "encoded":
                text = _strip_html("".join(child.itertext()))
        m = re.search(r"/r/([^/]+)/comments/([a-z0-9]+)/([^?#]*)", link, re.I)
        if not title or not m:
            continue
        if text.lower() in ("comments", "[removed]", "[deleted]"):
            text = ""
        items.append(
            {
                "id": m.group(2),
                "title": title,
                "url": f"https://www.reddit.com/r/{m.group(1)}/comments/{m.group(2)}/{m.group(3)}",
                "published": date,
                "summary": text,
                "flair": "",
                "score_reddit": None,
                "comments": 0,
                "media": False,
                "sub": sub,
            }
        )
    return items


def reddit_drop_reason(item: dict) -> str:
    title = item.get("title") or ""
    flair = item.get("flair") or ""
    text = item.get("summary") or ""
    if not title or re.search(r"removed by|\[removed\]|\[deleted\]", title, re.I):
        return "removed"
    if flair and REDDIT_BAD_FLAIR.search(flair):
        return f"flair:{flair}"
    if REDDIT_DROP_TITLE.search(title):
        return "title-pattern"
    if REDDIT_PERSONAL_SHOWCASE.search(title):
        return "personal-showcase"
    if len(title) < 25:
        return "short-title"
    is_question = title.rstrip().endswith("?") or bool(REDDIT_LOW_EFFORT_QUESTION.search(title))
    good_flair = bool(flair and REDDIT_GOOD_FLAIR.search(flair))
    shares = bool(REDDIT_SHARE_SIGNAL.search(title) or REDDIT_SHARE_SIGNAL.search(text[:400]))
    if is_question and not shares:
        return "question"
    if len(text) < 220 and not (good_flair and len(text) >= 120):
        return "thin-body"
    if item.get("media") and len(text) < 300:
        return "image-post"
    practical = len(REDDIT_PRACTICAL.findall(title + " " + text[:600]))
    if not good_flair and not shares and practical < 2:
        return "not-practical"
    blob = title + " " + text[:600]
    if not AI_KEYWORDS.search(blob) and item.get("sub") not in ("n8n", "cursor", "PromptEngineering"):
        return "not-ai"
    return ""


def score_reddit(item: dict, now: datetime) -> float:
    score = 20.0
    title = item.get("title") or ""
    text = item.get("summary") or ""
    flair = item.get("flair") or ""
    published = item.get("published")
    if published:
        age_h = max(0.0, (now - published).total_seconds() / 3600)
        score += max(0.0, 18.0 - age_h / 3.0)
    if flair and REDDIT_GOOD_FLAIR.search(flair):
        score += 8
    if REDDIT_SHARE_SIGNAL.search(title):
        score += 6
    score += min(6.0, len(REDDIT_PRACTICAL.findall(title + " " + text[:600])) * 1.0)
    if item.get("score_reddit"):
        score += min(8.0, float(item["score_reddit"]) / 150.0)
    score += min(4.0, float(item.get("comments") or 0) / 40.0)
    if len(text) > 800:
        score += 2
    if re.search(r"\bgrok\b", title + " " + text, re.I):
        score += 6
    return score


def fetch_reddit_sub(sub: str) -> tuple[str, int, list[dict]]:
    problems = []
    for mirror in REDDIT_MIRRORS:
        url = f"{mirror}/r/{sub}/top?t=day"
        try:
            status, body = fetch(url)
            parsed = parse_redlib_html(body, sub) if status == 200 else []
            if parsed:
                return url, status, parsed
            problems.append(f"{url} HTTP {status} posts={len(parsed)}")
        except urllib.error.HTTPError as exc:
            problems.append(f"{url} HTTP {exc.code}")
        except Exception as exc:  # noqa: BLE001
            problems.append(f"{url} {type(exc).__name__}: {exc}")
    for mirror in REDDIT_RSS_MIRRORS:
        url = f"{mirror}/r/{sub}/top.rss?t=day"
        try:
            status, body = fetch(url)
            parsed = parse_redlib_rss(body, sub) if status == 200 else []
            if parsed:
                return url, status, parsed
            problems.append(f"{url} HTTP {status} posts={len(parsed)}")
        except urllib.error.HTTPError as exc:
            problems.append(f"{url} HTTP {exc.code}")
        except Exception as exc:  # noqa: BLE001
            problems.append(f"{url} {type(exc).__name__}: {exc}")
    raise RuntimeError("; ".join(problems))


def collect_reddit(now: datetime, collected: list[dict], warnings: list[str], show_filter: bool) -> None:
    for sub in REDDIT_SUBS:
        name = f"r/{sub}"
        try:
            url, status, parsed = fetch_reddit_sub(sub)
        except Exception as exc:  # noqa: BLE001 - Reddit must never stop the digest
            warnings.append(f"{name}: {exc}")
            print(f"WARN {name}: Reddit fetch failed, skipping ({exc})")
            continue
        kept = 0
        dropped: dict[str, int] = {}
        for item in parsed:
            item["source"] = name
            item["group"] = "community"
            item["reddit"] = True
            item["key"] = f"reddit:{item['id']}"
            reason = reddit_drop_reason(item)
            if reason:
                dropped[reason] = dropped.get(reason, 0) + 1
                if show_filter:
                    print(f"    drop [{reason}] {name}: {strip_dashes(item['title'][:100])}")
                continue
            item["score"] = score_reddit(item, now)
            collected.append(item)
            kept += 1
            if show_filter:
                print(f"    keep [{item['score']:.1f}] {name} ({item.get('flair') or '-'}): {strip_dashes(item['title'][:100])}")
        drop_note = ", ".join(f"{k}={v}" for k, v in sorted(dropped.items()))
        print(
            f"OK {status} {name} via {url}: parsed {len(parsed)}, kept {kept}"
            + (f" (dropped {drop_note})" if drop_note else "")
        )


# ---------------------------------------------------------------------------
# Plain-English summaries and rule-based business takeaways (no API calls)
# ---------------------------------------------------------------------------

JARGON_REPLACEMENTS = [
    (r"\bLLMs\b", "AI models"),
    (r"\bLLM\b", "AI model"),
    (r"\blarge language models?\b", "AI model"),
    (r"\bagentic\b", "AI assistant"),
    (r"\bmulti-agent\b", "multi-assistant"),
    (r"\bMCP servers?\b", "connector"),
    (r"\bMCP\b", "connector"),
    (r"\binference\b", "running the model"),
    (r"\bquantiz(?:ed|ation|e)\b", "compressed"),
    (r"\bquants\b", "compressed model files"),
    (r"\bGGUFs?\b", "model files"),
    (r"\bRAG\b", "searching your own documents"),
    (r"\bembeddings?\b", "text index"),
    (r"\bembedder\b", "indexing tool"),
    (r"\btokens per second\b", "words per second"),
    (r"\btok/s\b", "words per second"),
    (r"\btokens\b", "usage"),
    (r"\bcontext window\b", "how much text it can read at once"),
    (r"\bcontext length\b", "how much text it can read at once"),
    (r"\bKV cache\b", "memory cache"),
    (r"\bprompt engineering\b", "writing better instructions"),
    (r"\bprompts\b", "instructions"),
    (r"\bprompt\b", "instructions"),
    (r"\bsystem prompt\b", "standing instructions"),
    (r"\bfine[- ]tun(?:e|ed|ing)\b", "custom training"),
    (r"\bopen[- ]weights\b", "free to download models"),
    (r"\bbenchmark-scored\b", "performance-tested"),
    (r"\bbenchmarks\b", "performance tests"),
    (r"\bbenchmark\b", "performance test"),
    (r"\bchangelog\b", "list of changes"),
    (r"\brepos?\b", "project"),
    (r"\brepositor(?:y|ies)\b", "project"),
    (r"\bCLI\b", "command line tool"),
    (r"\bSDK\b", "developer kit"),
    (r"\bAPI budget\b", "AI spending budget"),
    (r"\bAPIs\b", "app connections"),
    (r"\bAPI\b", "app connection"),
    (r"\bwebhooks?\b", "automatic alerts"),
    (r"\bharness(?:es)?\b", "coding tool"),
    (r"\bIDE\b", "code editor"),
    (r"\bMoE\b", "mixed-expert"),
    (r"\bself-hosted\b", "privately run"),
    (r"\bself-host\b", "privately run"),
    (r"\blatency\b", "delay"),
    (r"\bthroughput\b", "speed"),
    (r"\bhallucinat(?:e|es|ed|ing|ion|ions)\b", "made-up answers"),
    (r"\bsycophan(?:cy|tic)\b", "agreeing too much"),
    (r"\borchestration\b", "coordination"),
    (r"\bpipeline\b", "step-by-step process"),
    (r"\bdeployed\b", "published"),
    (r"\bdeployment\b", "launch"),
    (r"\bdeploys\b", "publishes"),
    (r"\bdeploy\b", "publish"),
    (r"\bzero-dep\b", "no extra add-ons"),
    (r"\bDLQ\b", "failed-item list"),
    (r"\bdead-letter\b", "failed-item"),
    (r"\bHMAC\b", "security signature"),
    (r"\bLRU\b", "recent-item"),
    (r"\bTTS\b", "text to speech"),
    (r"\bGPUs\b", "graphics cards"),
    (r"\bGPU\b", "graphics card"),
    (r"\bVRAM\b", "graphics memory"),
    (r"\bevals?\b", "tests"),
    (r"\bsubagents?\b", "helper assistants"),
    (r"\btool[- ]calls?\b", "tool actions"),
    (r"\bcomputer use\b", "screen control"),
]

DASHES = {
    "\u2014": ", ",
    "\u2013": ", ",
    "\u2012": ", ",
    "\u2015": ", ",
    "\u2212": "-",
}


def strip_dashes(text: str) -> str:
    if not text:
        return text
    for dash, repl in DASHES.items():
        text = text.replace(f" {dash} ", repl).replace(dash, repl.strip() or "-")
    text = re.sub(r",\s*,", ",", text)
    text = re.sub(r"\s+,\s*", ", ", text)
    return text


def plain_english(text: str) -> str:
    if not text:
        return ""
    text = unescape(text)
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"https?://\S+", " ", text)
    text = re.sub(r"!?\[[^\]]*\]\([^)]*\)", " ", text)
    text = re.sub(r"\]\([^)]*\)", " ", text)
    text = re.sub(r"[*_#>|\[\]]+", " ", text)
    text = text.replace("\u2192", " to ").replace("\u2190", " from ")
    text = re.sub(r"\s*\.{3,}\s*$", "", text)
    text = text.rstrip("\u2026 ").strip()
    text = re.sub(r"^\s*(UPDATE|EDIT|TL;?DR)\s*:?\s*", "", text, flags=re.I)
    for pattern, repl in JARGON_REPLACEMENTS:
        text = re.sub(pattern, repl, text)
    text = strip_dashes(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def shorten(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text[:limit]
    end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    if end >= limit * 0.5:
        return cut[: end + 1].strip()
    space = cut.rfind(" ")
    if space > 0:
        cut = cut[:space]
    return cut.rstrip(" ,;:.") + "..."


def plain_summary(item: dict) -> str:
    title = item.get("title") or ""
    summary = item.get("summary") or ""
    source = item.get("source") or ""
    if item.get("hn"):
        points = item.get("points") or 0
        return f"A popular Hacker News discussion with {points} points."
    if summary.lower().startswith(title.lower()):
        summary = summary[len(title):].strip(" -:;,.")
    summary = re.sub(
        r"^(Highlights\s*)?(See the complete change list below\.?\s*)?(Breaking Changes\s*)?"
        r"(No known breaking changes\.?\s*)?(Complete Change List\s*)?(Features\s*)?(What'?s Changed\s*)?",
        "",
        summary,
        flags=re.I,
    )
    summary = re.sub(r"^Release Date:[^.]*\.\s*", "", summary, flags=re.I)
    summary = plain_english(summary)
    if item.get("reddit"):
        summary = re.sub(r"^(hey|hi|hello)\b[^.]{0,40}[.!,]\s*", "", summary, flags=re.I)
        summary = re.sub(r"^(code|demo|github|link|video|website)(\s+(with examples and guide|demo|code|link|github))*\s+(?=[A-Z])", "", summary, flags=re.I)
    if len(summary) < 25:
        if source == "Claude status":
            return "A service status update from Claude."
        if re.search(r"\brelease|v\d", title, re.I):
            return f"A new release from {source}, with fixes and improvements."
        return f"New from {source}."
    summary = shorten(summary, 190 if item.get("reddit") else 170)
    if summary.endswith("..."):
        summary = summary[:-3].rstrip(" ,;:.")
        # Drop a dangling last word fragment like an opening bracket.
        summary = re.sub(r"\s*[(\[][^)\]]*$", "", summary).rstrip(" ,;:.")
        return summary + "..."
    if summary and summary[-1] not in ".!?":
        summary = summary.rstrip(" ,;:") + "."
    return summary


BUSINESS_RULES = [
    (
        "grok",
        r"\bgrok\b|\bxai\b",
        "Check what changed in Grok before your next session, since small updates can save you time or usage.",
    ),
    (
        "reliability",
        r"\b(outage|unresponsive|incident|downtime|degraded|resolved|security|vulnerab\w*|privacy|"
        r"leak\w*|scanner|telemetry|rollback)\b",
        "Know the risk before you rely on it, and keep a backup plan or a human check for important work.",
    ),
    (
        "limits",
        r"\b(usage limits?|limits?|quota|pricing|price|costs?|cheaper|credits?|promo|free tier|budget)\b",
        "Use this to get more done within your current plan and keep your AI costs predictable.",
    ),
    (
        "automation",
        r"\b(n8n|zapier|automat\w*|workflows?|integrat\w*|alerts?|reviews?|inbox|crm|invoices?)\b",
        "Borrow the setup to automate a repetitive task, like reviews, email, or reports, and save staff hours.",
    ),
    (
        "prompts",
        r"\b(instructions?|prompts?|prompt engineering|checkpoint|contract|examples|wording)\b",
        "Try this wording trick to get more consistent results from AI on everyday writing and admin work.",
    ),
    (
        "coding",
        r"\b(claude code|codex|cursor|grok build|opencode|qwen code|copilot|coding|code|apps?|"
        r"developers?|github|release|built|websites?|canvas)\b",
        "Useful if you or your team build apps or websites with AI, since it can speed up builds and cut rework.",
    ),
    (
        "agents",
        r"\b(agents?|autonomous|assistants?|multi-step|screen control)\b",
        "See how AI assistants can take on multi-step tasks for you, and where a person should still check the work.",
    ),
    (
        "local",
        r"\b(local|ollama|llama\.cpp|open source|open-source|offline|on-device|model files|hugging face|unsloth)\b",
        "Shows how free, private AI models are improving, which can lower costs and keep business data in-house.",
    ),
    (
        "models",
        r"\b(models?|launch\w*|introduc\w*|released?|faster|speed|routing|gateway|gemini|claude|gpt|opus|"
        r"sonnet|qwen|deepmind|openai|anthropic|mistral|nemotron)\b",
        "New or faster AI options can mean better results or lower costs, so it is worth a quick look.",
    ),
]
BUSINESS_FALLBACK = "Worth a skim to see if it can save your team time or money this week."

SOURCE_TOPIC = {
    "Simon Willison": "models",
    "Latent Space": "models",
    "Hacker News AI": "models",
    "r/n8n": "automation",
    "r/PromptEngineering": "prompts",
    "r/cursor": "coding",
    "r/AI_Agents": "agents",
    "r/LocalLLaMA": "local",
    "Claude status": "reliability",
    "Grok Bot changelog": "grok",
}


def business_takeaway(item: dict) -> str:
    lines = {name: line for name, _pattern, line in BUSINESS_RULES}
    title = item.get("title") or ""
    source = item.get("source") or ""
    # Title and source decide the topic first, so a stray word in the body cannot mislead.
    if source == "Grok Bot changelog" or re.search(r"\bgrok bot\b", title, re.I):
        return lines["grok"]
    if source == "Claude status":
        return lines["reliability"]
    for name, pattern, line in BUSINESS_RULES:
        if re.search(pattern, title, re.I):
            return line
    if source in SOURCE_TOPIC:
        return lines[SOURCE_TOPIC[source]]
    blob = f"{item.get('summary', '')} {item.get('flair', '')}"
    for _name, pattern, line in BUSINESS_RULES:
        if re.search(pattern, blob, re.I):
            return line
    return BUSINESS_FALLBACK


def sanitize_payload(value):
    if isinstance(value, str):
        return strip_dashes(value)
    if isinstance(value, list):
        return [sanitize_payload(v) for v in value]
    if isinstance(value, dict):
        return {k: sanitize_payload(v) for k, v in value.items()}
    return value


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


def collect(now: datetime, show_filter: bool = False) -> tuple[list[dict], list[str], list[str]]:
    collected: list[dict] = []
    errors: list[str] = []
    warnings: list[str] = []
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
    collect_reddit(now, collected, warnings, show_filter)
    return collected, errors, warnings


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
    reddit = [i for i in fresh if i.get("reddit")]
    other = [i for i in fresh if not i.get("reddit")]

    picked_reddit = []
    per_sub: dict[str, int] = {}
    for item in reddit:
        if per_sub.get(item["source"], 0) >= MAX_REDDIT_PER_SUB:
            continue
        picked_reddit.append(item)
        per_sub[item["source"]] = per_sub.get(item["source"], 0) + 1
        if len(picked_reddit) >= MAX_REDDIT_ITEMS:
            break

    chosen = []
    per_source: dict[str, int] = {}
    room = MAX_ITEMS - len(picked_reddit)
    for item in other:
        if per_source.get(item["source"], 0) >= 3:
            continue
        chosen.append(item)
        per_source[item["source"]] = per_source.get(item["source"], 0) + 1
        if len(chosen) >= room:
            break
    chosen.extend(picked_reddit)
    return chosen


def md_link(title: str, url: str) -> str:
    title = title.replace("[", "(").replace("]", ")")
    # Angle brackets around the URL stop Discord from turning it into a preview card.
    url = (url or "").strip().replace("\\", "%5C").replace(" ", "%20")
    url = url.replace("<", "%3C").replace(">", "%3E")
    return f"[{title}](<{url}>)"


def plain_english_title(title: str) -> str:
    title = unescape(title or "").strip()
    title = re.sub(r"\s+", " ", title)
    return shorten(title, 150)


CHUNK_LIMIT = 1900  # Discord allows 2,000 characters per message; leave a margin.
SUPPRESS_EMBEDS = 4  # Discord message flag that hides link preview cards.


def format_item(item: dict) -> str:
    title = strip_dashes(plain_english_title(item["title"]))
    summary = plain_summary(item)
    helps = business_takeaway(item)
    return f"{md_link(title, item['url'])}\n{summary}\n**How this helps a business:** {helps}"


def build_chunks(chosen: list[dict], now: datetime) -> list[str]:
    """Build plain Markdown message chunks, each at most CHUNK_LIMIT characters.

    An item (link, summary, business line) is never split across two messages.
    A section header always stays in the same message as its first item.
    """
    stamp = now.astimezone(timezone(timedelta(hours=-6))).strftime("%b %-d, %Y")
    header = f"**AI & Grok daily digest: {stamp}**\nTop new items from the last 48 hours."

    # Each unit is an indivisible block of text.
    units: list[tuple[str, str]] = []  # (block text, section header it belongs to)
    for group in GROUP_ORDER:
        group_items = [item for item in chosen if item["group"] == group]
        if not group_items:
            continue
        section = f"**{GROUP_TITLES[group]}**"
        for index, item in enumerate(group_items):
            block = format_item(item)
            if index == 0:
                block = f"{section}\n{block}"
            units.append((block, section))

    chunks: list[str] = []
    current = header
    for unit, section in units:
        candidate = f"{current}\n\n{unit}" if current else unit
        if len(candidate) <= CHUNK_LIMIT:
            current = candidate
            continue
        if current:
            chunks.append(current)
        # A section that continues in a new message repeats its header, unless the
        # unit already starts with it (first item of the section).
        if unit.startswith(section + "\n"):
            current = unit
        else:
            current = f"{section} (continued)\n{unit}"
        if len(current) > CHUNK_LIMIT:
            # Extremely long single item: trim its summary, never split it across messages.
            current = shorten(current, CHUNK_LIMIT)
    if current:
        chunks.append(current)
    return [strip_dashes(chunk) for chunk in chunks]


def build_payloads(chosen: list[dict], now: datetime) -> list[dict]:
    payloads = []
    for chunk in build_chunks(chosen, now):
        payloads.append(
            {
                "username": "AI Builders Updates",
                "allowed_mentions": {"parse": []},
                "content": chunk,
                "flags": SUPPRESS_EMBEDS,
            }
        )
    return sanitize_payload(payloads)


def verify_payloads(payloads: list[dict]) -> list[str]:
    problems = []
    for index, payload in enumerate(payloads, 1):
        if "embeds" in payload:
            problems.append(f"chunk {index}: has an embeds key")
        if payload.get("flags") != SUPPRESS_EMBEDS:
            problems.append(f"chunk {index}: flags is not 4")
        content = payload.get("content", "")
        if len(content) > CHUNK_LIMIT:
            problems.append(f"chunk {index}: {len(content)} characters, over {CHUNK_LIMIT}")
        if "\u2014" in content or "\u2013" in content:
            problems.append(f"chunk {index}: contains an em-dash or en-dash")
        for match in re.finditer(r"\]\((.)", content):
            if match.group(1) != "<":
                problems.append(f"chunk {index}: a link URL is not wrapped in <...>")
                break
    return problems


def post_discord(payload: dict) -> int:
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
            return resp.status
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise SystemExit(f"Discord webhook failed: HTTP {exc.code} {detail}") from exc


def post_chunks(payloads: list[dict]) -> None:
    total = len(payloads)
    for index, payload in enumerate(payloads, 1):
        if index > 1:
            time.sleep(0.5)  # keep chunks in order on Discord
        status = post_discord(payload)
        print(f"Posted chunk {index}/{total} to Discord: HTTP {status} ({len(payload['content'])} chars, flags={payload.get('flags')}, embeds={'embeds' in payload})")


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
    parser.add_argument("--show-filter", action="store_true", help="Print which Reddit posts were kept or dropped.")
    parser.add_argument(
        "--ignore-state",
        action="store_true",
        help="Preview: treat every recent item as new (only with --dry-run).",
    )
    args = parser.parse_args()
    if args.ignore_state and not args.dry_run:
        parser.error("--ignore-state only works together with --dry-run")

    now = datetime.now(timezone.utc)
    items, errors, warnings = collect(now, show_filter=args.show_filter)
    if errors:
        print("Feed errors:")
        for err in errors:
            print(" -", err)
    else:
        print("All non-Reddit feeds parsed cleanly.")
    if warnings:
        print("Reddit warnings (digest continues without them):")
        for warn in warnings:
            print(" -", warn)

    state = load_state()
    seen = state.get("seen", {})
    if args.ignore_state:
        seen = {}
        print("Preview: ignoring state.json.")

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
        print(f"  {item['score']:.1f} | {item['source']} | {when} | {strip_dashes(item['title'])}")

    if not chosen:
        print("No new items to post.")
        return 1 if errors else 0

    payloads = build_payloads(chosen, now)
    print(f"Digest: {len(chosen)} items in {len(payloads)} message chunk(s), plain Markdown content.")
    for index, payload in enumerate(payloads, 1):
        print(f"\n===== Chunk {index}/{len(payloads)}: {len(payload['content'])} characters =====")
        print(payload["content"])
        print(f"----- Payload {index} (content shown above) -----")
        meta = {k: v for k, v in payload.items() if k != "content"}
        print(json.dumps(meta, indent=2, ensure_ascii=False))
    problems = verify_payloads(payloads)
    if problems:
        print("Payload checks FAILED:")
        for problem in problems:
            print(" -", problem)
        return 1
    print(
        f"Payload checks passed: {len(payloads)} chunk(s), all <= {CHUNK_LIMIT} chars, "
        "no embeds key, flags 4, links wrapped in <...>, zero em-dashes or en-dashes."
    )

    if args.dry_run:
        print("Dry run: nothing posted, state unchanged.")
        return 1 if errors else 0

    post_chunks(payloads)
    print(f"Posted {len(chosen)} items in {len(payloads)} chunk(s) to Discord.")
    mark_seen(state, chosen, now)
    save_state(state)
    print("Updated state.json.")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
