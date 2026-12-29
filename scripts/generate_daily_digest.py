#!/usr/bin/env python3
"""
Generates public/daily_digest.json once per day for Palace Education Hub.

Zero external pip dependencies (uses Python stdlib only).
Uses GEMINI_API_KEY from environment if present to pre-generate:
- Exam summaries for top Current Affairs headlines
- Future-skills explainers for top Tech Radar stories
- A 4-question Daily Quiz from today's headlines
"""

import base64
import datetime as dt
import html
import json
import os
import re
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Dict, List, Optional

CURRENT_AFFAIRS_FEEDS: Dict[str, List[str]] = {
    "all": [
        "https://news.google.com/rss?hl=en-IN&gl=IN&ceid=IN:en",
        "https://www.thehindu.com/news/national/feeder/default.rss",
    ],
    "national": [
        "https://www.thehindu.com/news/national/feeder/default.rss",
        "https://news.google.com/rss/headlines/section/topic/NATION?hl=en-IN&gl=IN&ceid=IN:en",
    ],
    "world": [
        "https://feeds.bbci.co.uk/news/world/rss.xml",
        "https://news.google.com/rss/headlines/section/topic/WORLD?hl=en-IN&gl=IN&ceid=IN:en",
    ],
    "scienceTech": [
        "https://news.google.com/rss/headlines/section/topic/SCIENCE?hl=en-IN&gl=IN&ceid=IN:en",
        "https://www.nasa.gov/rss/dyn/breaking_news.rss",
    ],
    "economy": [
        "https://news.google.com/rss/headlines/section/topic/BUSINESS?hl=en-IN&gl=IN&ceid=IN:en",
        "https://www.thehindu.com/business/Economy/feeder/default.rss",
    ],
    "sports": [
        "https://news.google.com/rss/headlines/section/topic/SPORTS?hl=en-IN&gl=IN&ceid=IN:en",
        "https://www.thehindu.com/sport/feeder/default.rss",
    ],
}

TECH_RADAR_FEEDS: Dict[str, List[str]] = {
    "ai": [
        "https://news.google.com/rss/search?q=artificial+intelligence+breakthrough&hl=en-IN&gl=IN&ceid=IN:en",
    ],
    "space": [
        "https://www.nasa.gov/rss/dyn/breaking_news.rss",
        "https://news.google.com/rss/search?q=ISRO+OR+NASA+space+mission&hl=en-IN&gl=IN&ceid=IN:en",
    ],
    "cyber": [
        "https://news.google.com/rss/search?q=cybersecurity+tech+alert&hl=en-IN&gl=IN&ceid=IN:en",
    ],
    "green": [
        "https://news.google.com/rss/search?q=renewable+energy+climate+technology&hl=en-IN&gl=IN&ceid=IN:en",
    ],
}

EXAM_ALERTS_FEEDS: Dict[str, List[str]] = {
    "all": [
        "https://news.google.com/rss/search?q=RRB+OR+SSC+OR+UPSC+exam+notification+admit+card&hl=en-IN&gl=IN&ceid=IN:en",
    ],
    "rrb": [
        "https://news.google.com/rss/search?q=RRB+railway+exam+notification+OR+admit+card+OR+result&hl=en-IN&gl=IN&ceid=IN:en",
    ],
    "ssc": [
        "https://news.google.com/rss/search?q=SSC+CGL+CHSL+GD+notification+OR+admit+card+OR+result&hl=en-IN&gl=IN&ceid=IN:en",
    ],
    "upsc": [
        "https://news.google.com/rss/search?q=UPSC+exam+notification+OR+calendar+OR+result&hl=en-IN&gl=IN&ceid=IN:en",
    ],
    "banking": [
        "https://news.google.com/rss/search?q=IBPS+OR+SBI+PO+clerk+notification+OR+result&hl=en-IN&gl=IN&ceid=IN:en",
    ],
}

GEMINI_MODELS = ["gemini-2.5-flash-lite", "gemini-2.5-flash"]


def clean_text(raw: str) -> str:
    if not raw:
        return ""
    text = re.sub(r"<!\[CDATA\[|\]\]>", "", raw)
    for _ in range(3):
        unescaped = html.unescape(text)
        if unescaped == text:
            break
        text = unescaped
    text = re.sub(r"<[^>]*>", " ", text)
    text = re.sub(r"https?://\S+", "", text)
    return re.sub(r"\s+", " ", text).strip()


def sanitize_summary(raw_desc: str, title: str) -> str:
    if not raw_desc:
        return ""
    decoded = html.unescape(raw_desc)
    if re.match(r"^\s*<ol[\s>]", decoded, re.IGNORECASE):
        return ""
    if re.search(r"<\s*(ol|ul|li|a|font|div|p)\b", raw_desc, re.IGNORECASE):
        cleaned = clean_text(raw_desc)
        if cleaned.lower().startswith(title.lower()[:20]):
            return ""
        summary = cleaned
    else:
        summary = clean_text(raw_desc)

    if summary.lower() == title.lower():
        return ""
    if len(summary) > 260:
        summary = summary[:257].rstrip() + "..."
    return summary


def make_id(link: str, title: str) -> str:
    seed = (link or title).encode("utf-8")
    encoded = base64.urlsafe_b64encode(seed).decode("ascii")
    return encoded[:48]


def parse_date_iso(raw: str) -> str:
    if raw:
        try:
            return parsedate_to_datetime(raw).astimezone(dt.timezone.utc).isoformat()
        except Exception:
            pass
        try:
            return dt.datetime.fromisoformat(raw.replace("Z", "+00:00")).isoformat()
        except Exception:
            pass
    return dt.datetime.now(dt.timezone.utc).isoformat()


def fetch_rss(url: str, category: str, limit: int = 20) -> List[dict]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; PalaceDigestBot/1.0)",
            "Accept": "application/rss+xml, application/xml, text/xml",
        },
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        xml_bytes = resp.read()

    root = ET.fromstring(xml_bytes)
    items: List[dict] = []
    seen = set()

    # RSS <item>
    for item in root.findall(".//item"):
        if len(items) >= limit:
            break
        raw_title = (item.findtext("title") or "").strip()
        title = clean_text(raw_title)
        if not title or title.lower() in seen:
            continue
        seen.add(title.lower())

        link = (item.findtext("link") or "").strip()
        source = clean_text(item.findtext("source") or "")
        display_title = title
        if not source and " - " in title:
            idx = title.rfind(" - ")
            if idx > 15:
                source = title[idx + 3 :].strip()
                display_title = title[:idx].strip()
        if not source:
            m = re.search(r"https?://(?:www\.)?([^/]+)", link)
            source = m.group(1) if m else category

        raw_desc = item.findtext("description") or ""
        summary = sanitize_summary(raw_desc, display_title)
        pub_date = parse_date_iso(item.findtext("pubDate") or "")

        items.append(
            {
                "id": make_id(link, title),
                "title": display_title,
                "summary": summary,
                "link": link,
                "source": source,
                "publishedAt": pub_date,
                "category": category,
            }
        )

    items.sort(key=lambda x: x["publishedAt"], reverse=True)
    return items


def fetch_first_working(urls: List[str], category: str, limit: int = 20) -> List[dict]:
    for url in urls:
        try:
            data = fetch_rss(url, category, limit=limit)
            if data:
                return data
        except Exception as exc:
            print(f"[warn] Feed failed ({url}): {exc}")
    return []


def call_gemini(api_key: str, prompt: str, max_tokens: int = 400) -> Optional[str]:
    if not api_key:
        return None
    for model in GEMINI_MODELS:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        payload = json.dumps(
            {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"maxOutputTokens": max_tokens, "temperature": 0.3},
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                candidates = data.get("candidates") or []
                if candidates:
                    parts = (candidates[0].get("content") or {}).get("parts") or []
                    if parts and parts[0].get("text"):
                        return parts[0]["text"].strip()
        except urllib.error.HTTPError as exc:
            print(f"[warn] Gemini {model} HTTP {exc.code}")
        except Exception as exc:
            print(f"[warn] Gemini {model} error: {exc}")
    return None


def extract_json_array(raw: str) -> list:
    cleaned = re.sub(r"```json|```", "", raw, flags=re.IGNORECASE).strip()
    start = cleaned.find("[")
    end = cleaned.rfind("]")
    if start != -1 and end > start:
        cleaned = cleaned[start : end + 1]
    parsed = json.loads(cleaned)
    return parsed if isinstance(parsed, list) else []


def main() -> None:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    now_utc = dt.datetime.now(dt.timezone.utc)

    current_affairs = {
        cat: fetch_first_working(urls, cat)
        for cat, urls in CURRENT_AFFAIRS_FEEDS.items()
    }
    tech_radar = {
        topic: fetch_first_working(urls, topic)
        for topic, urls in TECH_RADAR_FEEDS.items()
    }
    exam_alerts = {
        board: fetch_first_working(urls, board)
        for board, urls in EXAM_ALERTS_FEEDS.items()
    }

    summaries: Dict[str, str] = {}
    tech_explainers: Dict[str, str] = {}
    daily_quiz: List[dict] = []

    if api_key:
        # Pre-generate summaries for top 6 Current Affairs stories
        for article in current_affairs.get("all", [])[:6]:
            prompt = (
                "You are a concise competitive exam (RRB/SSC/UPSC) tutor.\n"
                f"Headline: {article['title']}\nSource: {article['source']}\n"
                f"Details: {article['summary']}\n\n"
                "Respond strictly in plain text with 3 short sections:\n"
                "• Key Takeaways (3 crisp bullet points)\n"
                "• Why It Matters for Exams (1-2 sentences)\n"
                "• Possible Fact to Remember (names, dates, numbers, or orgs if mentioned)"
            )
            res = call_gemini(api_key, prompt, max_tokens=350)
            if res:
                summaries[article["id"]] = res

        # Pre-generate explainers for top 4 AI Tech Radar stories
        for article in tech_radar.get("ai", [])[:4]:
            prompt = (
                "You are a future-skills mentor explaining emerging tech to students.\n"
                f"Headline: {article['title']}\nSource: {article['source']}\n"
                f"Details: {article['summary']}\n\n"
                "Respond strictly in plain text with 3 short sections:\n"
                "• Explain Simply (2-3 plain-English sentences)\n"
                "• Why It Matters for the Future (2 sentences)\n"
                "• Skills Worth Learning (2-3 bullet points)"
            )
            res = call_gemini(api_key, prompt, max_tokens=350)
            if res:
                tech_explainers[article["id"]] = res

        # Pre-generate 4-question Daily Quiz
        top_headlines = "\n".join(
            f"- {a['title']} ({a['source']})"
            for a in current_affairs.get("all", [])[:8]
        )
        if top_headlines:
            quiz_prompt = (
                "Generate 4 multiple-choice questions for competitive exam prep "
                f"based on today's current affairs:\n{top_headlines}\n\n"
                "Return ONLY a valid JSON array (no markdown fences) with objects containing: "
                '"question", "options" (4 strings), "correctIndex" (0-3), "explanation" (1 sentence).'
            )
            raw_quiz = call_gemini(api_key, quiz_prompt, max_tokens=900)
            if raw_quiz:
                try:
                    daily_quiz = extract_json_array(raw_quiz)
                except Exception as exc:
                    print(f"[warn] Quiz JSON parse failed: {exc}")
    else:
        print("[info] GEMINI_API_KEY not set; writing feeds without AI summaries/quiz.")

    digest = {
        "schemaVersion": 1,
        "date": now_utc.strftime("%Y-%m-%d"),
        "generatedAt": now_utc.isoformat(),
        "currentAffairs": current_affairs,
        "techRadar": tech_radar,
        "examAlerts": exam_alerts,
        "summaries": summaries,
        "techExplainers": tech_explainers,
        "dailyQuiz": daily_quiz,
    }

    out_path = Path("public/daily_digest.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(digest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"[ok] Wrote {out_path} | summaries={len(summaries)} | "
        f"explainers={len(tech_explainers)} | quiz={len(daily_quiz)}"
    )


if __name__ == "__main__":
    main()
