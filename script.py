import os
import re
import sys
import html
import time
import datetime
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

import requests
from google import genai
from google.genai import types

# Ordered Free-Tier compatible Gemini models (no paid Google Search Grounding required).
# You can override the primary model via the GEMINI_MODEL environment variable.
DEFAULT_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-3.6-flash",
    "gemini-2.5-flash-lite",
]

# Free, public RSS/Atom feeds covering game engines, industry news, and indie showcases.
RSS_FEEDS = [
    ("Godot Engine Blog", "https://godotengine.org/rss.xml"),
    ("Game Developer", "https://www.gamedeveloper.com/rss.xml"),
    ("GamesIndustry.biz", "https://www.gamesindustry.biz/feed/news"),
    ("80 Level", "https://80.lv/feed/"),
    ("GamingOnLinux", "https://www.gamingonlinux.com/article_rss.php"),
    ("Unreal Engine", "https://www.unrealengine.com/en-US/rss"),
    ("Unity Blog", "https://blog.unity.com/feed"),
    ("Itch.io Blog", "https://itch.io/blog.rss"),
    (
        "Google News - Engines",
        "https://news.google.com/rss/search?q=(%22Unity+engine%22+OR+%22Unreal+Engine%22+OR+%22Godot+Engine%22)+when:7d&hl=en-US&gl=US&ceid=US:en",
    ),
    (
        "Google News - Game Dev",
        "https://news.google.com/rss/search?q=(%22game+development%22+OR+%22game+engine%22+OR+%22game+studio%22)+when:7d&hl=en-US&gl=US&ceid=US:en",
    ),
    (
        "Google News - Indie Games",
        "https://news.google.com/rss/search?q=(%22indie+game%22+showcase+OR+release+OR+trailer)+when:7d&hl=en-US&gl=US&ceid=US:en",
    ),
]

HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; GameDevNewsletterBot/1.0; +https://github.com)"
}


def log(msg):
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    print(f"[{now}] {msg}")


def strip_html(raw_text, max_len=280):
    if not raw_text:
        return ""
    text = html.unescape(raw_text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_len:
        text = text[: max_len - 3].rstrip() + "..."
    return text


def parse_pub_date(date_str):
    if not date_str:
        return None
    date_str = date_str.strip()
    try:
        dt = parsedate_to_datetime(date_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(datetime.timezone.utc)
    except Exception:
        pass
    try:
        iso = date_str.replace("Z", "+00:00")
        dt = datetime.datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(datetime.timezone.utc)
    except Exception:
        return None


def local_tag(tag):
    return tag.split("}", 1)[-1] if "}" in tag else tag


def find_child_text(elem, names):
    for child in elem:
        if local_tag(child.tag) in names and child.text:
            return child.text.strip()
    return ""


def find_atom_link(elem):
    fallback = ""
    for child in elem:
        if local_tag(child.tag) == "link":
            href = (child.attrib.get("href") or "").strip()
            rel = (child.attrib.get("rel") or "alternate").strip()
            if href:
                if rel == "alternate":
                    return href
                if not fallback:
                    fallback = href
            elif child.text and child.text.strip():
                return child.text.strip()
    return fallback


def fetch_rss_feed(source_name, url, cutoff_dt):
    recent = []
    fallback = []
    try:
        resp = requests.get(url, headers=HTTP_HEADERS, timeout=12)
        if resp.status_code != 200:
            log(f"Feed skipped ({resp.status_code}): {source_name}")
            return recent, fallback

        root = ET.fromstring(resp.content)
        entries = []
        for elem in root.iter():
            tag = local_tag(elem.tag)
            if tag in ("item", "entry"):
                entries.append(elem)

        for entry in entries[:25]:
            title = strip_html(find_child_text(entry, ("title",)), max_len=200)
            link = find_atom_link(entry)
            summary = strip_html(
                find_child_text(entry, ("description", "summary", "content")),
                max_len=280,
            )
            raw_date = find_child_text(entry, ("pubDate", "published", "updated", "date"))
            pub_dt = parse_pub_date(raw_date)

            if not title or not link:
                continue

            item = {
                "source": source_name,
                "title": title,
                "link": link,
                "summary": summary,
                "published_dt": pub_dt,
                "is_direct": not source_name.startswith("Google News"),
            }

            if pub_dt and pub_dt >= cutoff_dt:
                recent.append(item)
            else:
                fallback.append(item)

        log(f"Fetched {len(recent)} recent item(s) from {source_name}")
    except Exception as exc:
        log(f"Feed warning ({source_name}): {exc}")

    return recent, fallback


def fetch_hn_gamedev(cutoff_dt):
    items = []
    try:
        cutoff_ts = int(cutoff_dt.timestamp())
        url = (
            "https://hn.algolia.com/api/v1/search_by_date"
            f"?query=gamedev+OR+godot+OR+unity+OR+%22unreal+engine%22"
            f"&tags=story&numericFilters=created_at_i>{cutoff_ts}&hitsPerPage=15"
        )
        resp = requests.get(url, headers=HTTP_HEADERS, timeout=12)
        if resp.status_code != 200:
            return items
        data = resp.json()
        for hit in data.get("hits", []):
            title = strip_html(hit.get("title") or "", max_len=200)
            link = (hit.get("url") or "").strip()
            object_id = hit.get("objectID")
            if not link and object_id:
                link = f"https://news.ycombinator.com/item?id={object_id}"
            points = hit.get("points") or 0
            if not title or not link or points < 5:
                continue
            pub_dt = parse_pub_date(hit.get("created_at"))
            items.append(
                {
                    "source": "Hacker News (Game Dev)",
                    "title": title,
                    "link": link,
                    "summary": f"Community discussion ({points} points, {hit.get('num_comments', 0)} comments).",
                    "published_dt": pub_dt,
                    "is_direct": True,
                }
            )
        log(f"Fetched {len(items)} recent item(s) from Hacker News")
    except Exception as exc:
        log(f"Hacker News fetch warning: {exc}")
    return items


def gather_weekly_research(days=7, max_items=55):
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    cutoff_dt = now_utc - datetime.timedelta(days=days)
    log(f"Gathering free game-dev news from RSS & HN since {cutoff_dt.strftime('%Y-%m-%d')}...")

    all_recent = []
    all_fallback = []

    for source_name, url in RSS_FEEDS:
        recent, fallback = fetch_rss_feed(source_name, url, cutoff_dt)
        all_recent.extend(recent)
        all_fallback.extend(fallback[:3])

    all_recent.extend(fetch_hn_gamedev(cutoff_dt))

    # Deduplicate by normalized URL and title
    def dedupe(items):
        seen_urls = set()
        seen_titles = set()
        unique = []
        for item in items:
            norm_url = item["link"].split("?")[0].rstrip("/").lower()
            norm_title = re.sub(r"[^a-z0-9]+", "", item["title"].lower())
            if norm_url in seen_urls or norm_title in seen_titles:
                continue
            seen_urls.add(norm_url)
            seen_titles.add(norm_title)
            unique.append(item)
        return unique

    # Prefer direct source feeds first, then newest date
    epoch = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)
    all_recent.sort(
        key=lambda x: (x["is_direct"], x["published_dt"] or epoch),
        reverse=True,
    )
    selected = dedupe(all_recent)[:max_items]

    if len(selected) < 8 and all_fallback:
        log("Few date-filtered items found; supplementing with latest feed items.")
        all_fallback.sort(key=lambda x: x["published_dt"] or epoch, reverse=True)
        selected = dedupe(selected + all_fallback)[:max_items]

    log(f"Compiled {len(selected)} unique source articles for Gemini.")

    if not selected:
        return "No live RSS articles could be fetched. Write a brief notice explaining that live feeds were temporarily unreachable."

    lines = []
    for idx, item in enumerate(selected, 1):
        date_label = (
            item["published_dt"].strftime("%Y-%m-%d")
            if item["published_dt"]
            else "Recent"
        )
        block = (
            f"{idx}. [{item['title']}]({item['link']})\n"
            f"   Source: {item['source']} | Date: {date_label}\n"
        )
        if item["summary"]:
            block += f"   Summary: {item['summary']}\n"
        lines.append(block)

    return "\n".join(lines)


def get_model_candidates():
    candidates = []
    override = os.environ.get("GEMINI_MODEL", "").strip()
    if override:
        candidates.append(override)
    for model in DEFAULT_MODELS:
        if model not in candidates:
            candidates.append(model)
    return candidates


def call_gemini_with_fallback(client, prompt, temperature=0.4):
    errors = []
    for model_name in get_model_candidates():
        for attempt in range(2):
            try:
                log(f"Calling Gemini model '{model_name}' (attempt {attempt + 1})...")
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(temperature=temperature),
                )
                text = (response.text or "").strip()
                if not text:
                    raise ValueError(f"Model '{model_name}' returned an empty response.")
                log(f"Successfully generated response using '{model_name}'.")
                return text
            except Exception as exc:
                err_str = str(exc)
                log(f"Model '{model_name}' attempt {attempt + 1} failed: {err_str}")
                errors.append(f"{model_name}: {err_str}")

                # Retry once on transient rate-limit/overload, otherwise try next model immediately
                is_transient = ("429" in err_str or "503" in err_str) and "limit: 0" not in err_str.lower()
                if attempt == 0 and is_transient:
                    log("Waiting 8 seconds before retrying...")
                    time.sleep(8)
                    continue
                break

    raise RuntimeError("All Gemini model candidates failed:\n" + "\n".join(errors))


def notify_telegram_error(bot_token, chat_id, error_msg):
    try:
        url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
        short_err = str(error_msg)[:1500]
        requests.post(
            url,
            json={
                "chat_id": chat_id,
                "text": f"❌ Newsletter generation failed:\n\n{short_err}",
            },
            timeout=10,
        )
    except Exception as exc:
        log(f"Failed to send error notification to Telegram: {exc}")


def split_and_send_telegram(bot_token, chat_id, text, reply_markup=None):
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    max_len = 3800

    def send_with_fallback(payload, chunk_index=0):
        # 1. Try sending with Markdown
        res = requests.post(url, json=payload, timeout=15)
        if res.status_code == 200:
            return res.json()

        log(f"Telegram Markdown parse failed (chunk {chunk_index}): {res.text}. Trying HTML parsing...")

        # 2. Try HTML parse mode
        html_payload = payload.copy()
        html_payload["parse_mode"] = "HTML"
        res = requests.post(url, json=html_payload, timeout=15)
        if res.status_code == 200:
            return res.json()

        log(f"Telegram HTML parse failed (chunk {chunk_index}): {res.text}. Sending as plain text...")

        # 3. Fallback to raw plain text (guaranteed delivery)
        plain_payload = payload.copy()
        plain_payload.pop("parse_mode", None)
        res = requests.post(url, json=plain_payload, timeout=15)
        log(f"Telegram raw delivery (chunk {chunk_index}) status: {res.status_code}")
        return res.json()

    if len(text) <= max_len:
        payload = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "Markdown",
            "reply_markup": reply_markup,
        }
        return send_with_fallback(payload, 0)

    # Split the message into chunks
    chunks = []
    current_chunk = ""
    for line in text.split("\n"):
        if len(current_chunk) + len(line) + 1 > max_len:
            if current_chunk:
                chunks.append(current_chunk)
            current_chunk = line
        else:
            current_chunk = f"{current_chunk}\n{line}" if current_chunk else line
    if current_chunk:
        chunks.append(current_chunk)

    # Send all but the last chunk
    for i, chunk in enumerate(chunks[:-1]):
        payload = {
            "chat_id": chat_id,
            "text": f"{chunk}\n\n*(Continued in next message...)*",
            "parse_mode": "Markdown",
        }
        send_with_fallback(payload, i + 1)

    # Send the final chunk with buttons
    payload = {
        "chat_id": chat_id,
        "text": chunks[-1],
        "parse_mode": "Markdown",
        "reply_markup": reply_markup,
    }
    return send_with_fallback(payload, len(chunks))


def clean_gemini_markdown(text):
    text = text.strip()
    # Strip any fenced code blocks that LLMs sometimes wrap around the output
    if text.startswith("```markdown"):
        text = text[11:].strip()
    elif text.startswith("```yaml"):
        text = text[7:].strip()
    elif text.startswith("```"):
        text = text[3:].strip()

    if text.endswith("```"):
        text = text[:-3].strip()

    # If model added conversational text before YAML front-matter, trim it
    if not text.startswith("---") and "\n---" in text:
        idx = text.find("\n---")
        text = text[idx + 1 :].strip()

    return text


def sanitize_slug(raw_slug):
    slug = re.sub(r"[^a-z0-9-]+", "-", raw_slug.lower()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)
    if not slug:
        slug = f"newsletter-{datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%d')}"
    # Keep <= 50 chars so Telegram callback_data ("publish:<slug>") stays well within 64-byte limit
    return slug[:50].rstrip("-")


def save_markdown_draft(slug, full_text):
    os.makedirs("posts", exist_ok=True)
    file_path = os.path.join("posts", f"{slug}.md")

    with open(file_path, "w", encoding="utf-8") as f:
        f.write(full_text)
    log(f"Saved complete markdown draft to {file_path}")
    return file_path


def main():
    log("Starting AI Game Dev Newsletter Python Engine")

    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_MY_CHAT_ID")
    gemini_api_key = os.environ.get("GEMINI_API_KEY")

    action = os.environ.get("DISPATCH_ACTION", "generate").lower()
    feedback = os.environ.get("DISPATCH_FEEDBACK", "")
    target_slug = os.environ.get("DISPATCH_SLUG", "")

    if not bot_token or not chat_id or not gemini_api_key:
        log("ERROR: Missing required environment variables (TELEGRAM_BOT_TOKEN, TELEGRAM_MY_CHAT_ID, GEMINI_API_KEY)")
        sys.exit(1)

    client = genai.Client(api_key=gemini_api_key)

    if action == "edit" and target_slug:
        log(f"MODE: Editing existing draft '{target_slug}' with feedback")
        file_path = os.path.join("posts", f"{target_slug}.md")

        if not os.path.exists(file_path):
            log(f"ERROR: Target draft '{file_path}' not found. Defaulting to new generation mode.")
            action = "generate"
        else:
            with open(file_path, "r", encoding="utf-8") as f:
                previous_full_text = f.read()

            prompt = f"""You are an expert game development editor. You are editing a weekly newsletter draft.

Here is the current draft of the newsletter (including its YAML front-matter metadata):
{previous_full_text}

The user has requested the following changes/feedback:
"{feedback}"

Apply these modifications precisely. Maintain the engaging Sunday newsletter format, professional tone, all original hyperlinks, and the EXACT YAML front-matter structure at the top (updating the title/excerpt in the front-matter if appropriate, but keeping draft: true and the slug value exactly as '{target_slug}').

You MUST format your entire response as a single valid Markdown document containing front-matter metadata at the very top. Do NOT wrap your entire response in markdown code fences (like ```markdown ... ```). Start your response directly with the YAML delimiter ---.
"""

            try:
                raw_response = call_gemini_with_fallback(client, prompt, temperature=0.2)
                cleaned_text = clean_gemini_markdown(raw_response)

                title_match = re.search(r'title:\s*"?([^\n"]+)"?', cleaned_text)
                title = title_match.group(1) if title_match else "Weekly Game Dev Roundup"

                excerpt_match = re.search(r'excerpt:\s*"?([^\n"]+)"?', cleaned_text)
                excerpt = excerpt_match.group(1) if excerpt_match else ""

                slug = target_slug
                content_parts = cleaned_text.split("---", 2)
                content_only = content_parts[2].strip() if len(content_parts) >= 3 else cleaned_text

            except Exception as exc:
                log(f"Gemini edit API failure: {exc}")
                notify_telegram_error(bot_token, chat_id, exc)
                sys.exit(1)

    if action != "edit":
        log("MODE: Generating a new on-demand newsletter")
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        current_date = now_utc.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        today_label = now_utc.strftime("%B %d, %Y")
        week_ago_label = (now_utc - datetime.timedelta(days=7)).strftime("%B %d, %Y")

        research_dossier = gather_weekly_research(days=7, max_items=55)

        prompt = f"""You are an expert game development researcher and editor.
Today's date is {today_label}. Below is a curated collection of real game development news, engine updates (Unity, Unreal Engine, Godot), indie game showcases, and industry stories published over the past 7 days ({week_ago_label} to {today_label}).

=== VERIFIED SOURCE ARTICLES ===
{research_dossier}
================================

Using ONLY the verified stories and exact URLs provided above, compile the most impactful breakthroughs, engine updates (Unity, Unreal Engine, Godot), indie highlights, and industry news into a highly structured, engaging Sunday newsletter format.

Strict rules:
- Retain the exact original source hyperlinks as Markdown links `[label](url)` for every story you cover. Never invent or alter URLs.
- Group stories cleanly under clear sections (e.g., Engine Updates, Industry News & Trends, Indie Spotlight, Tools & Tech).
- Only include sections that have relevant stories from the sources above.
- Keep the slug lowercase, hyphen-separated, and under 45 characters.

You MUST format your entire response as a single valid Markdown document containing front-matter metadata at the very top. Do NOT wrap your entire response in markdown code fences (like ```markdown ... ```). Start your response directly with the YAML delimiter ---.

Format your response EXACTLY like this:
---
title: "A catchy and professional title for the game dev newsletter"
excerpt: "A short, 1-2 sentence compelling summary of this edition"
date: "{current_date}"
draft: true
author:
  name: "Hiten"
slug: "lowercase-hyphen-separated-url-slug"
---

# Your newsletter content starts here...
Use subheadings, bullet points, bold text, and exact source hyperlinks.
"""

        try:
            raw_response = call_gemini_with_fallback(client, prompt, temperature=0.4)
            cleaned_text = clean_gemini_markdown(raw_response)

            title_match = re.search(r'title:\s*"?([^\n"]+)"?', cleaned_text)
            title = title_match.group(1) if title_match else "The Weekly Game Dev Roundup"

            excerpt_match = re.search(r'excerpt:\s*"?([^\n"]+)"?', cleaned_text)
            excerpt = excerpt_match.group(1) if excerpt_match else ""

            slug_match = re.search(r'slug:\s*"?([a-zA-Z0-9_-]+)"?', cleaned_text)
            raw_slug = slug_match.group(1) if slug_match else f"newsletter-{now_utc.strftime('%Y-%m-%d')}"
            slug = sanitize_slug(raw_slug)

            # Ensure front-matter slug matches the sanitized file slug
            if slug_match and slug_match.group(1) != slug:
                cleaned_text = re.sub(
                    r'(slug:\s*"?)[a-zA-Z0-9_-]+("?)',
                    rf"\g<1>{slug}\g<2>",
                    cleaned_text,
                    count=1,
                )

            content_parts = cleaned_text.split("---", 2)
            content_only = content_parts[2].strip() if len(content_parts) >= 3 else cleaned_text

        except Exception as exc:
            log(f"Gemini generation API failure: {exc}")
            notify_telegram_error(bot_token, chat_id, exc)
            sys.exit(1)

    save_markdown_draft(slug, cleaned_text)

    telegram_text = f"""🤖 *AI Game Dev Newsletter Draft Ready!*

*Title:* {title}
*Excerpt:* {excerpt}
*Slug:* `{slug}`

---
*DRAFT CONTENT:*

{content_only}
"""

    reply_markup = {
        "inline_keyboard": [
            [
                {"text": "✅ Yes, Publish It", "callback_data": f"publish:{slug}"},
                {"text": "📝 Edit Draft", "callback_data": f"edit:{slug}"},
            ]
        ]
    }

    log("Sending draft to Telegram...")
    split_and_send_telegram(bot_token, chat_id, telegram_text, reply_markup)
    log("Done!")


if __name__ == "__main__":
    main()
