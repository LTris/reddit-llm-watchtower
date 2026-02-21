import feedparser
import hashlib
import json
import re
import requests
from datetime import datetime, timezone, timedelta
from dateutil import parser as dtparser  # pip install python-dateutil

# ======================
# 설정
# ======================

RSS_FEEDS = {
    "openai_blog": ("https://openai.com/blog/rss.xml", "S", "official"),
    "anthropic_news": ("https://www.anthropic.com/news/rss.xml", "S", "official"),
    "google_research": ("https://research.google/blog/rss/", "A", "official"),
    "reddit_chatgpt": ("https://www.reddit.com/r/ChatGPT/.rss", "C", "community"),
    "reddit_openai": ("https://www.reddit.com/r/OpenAI/.rss", "C", "community"),
}

ARXIV_QUERY = "all:(GPT OR LLM OR \"language model\" OR Claude OR Gemini)"
ARXIV_MAX = 50

KEYWORDS = [
    r"gpt", r"chatgpt", r"claude", r"gemini", r"llama", r"mistral",
    r"llm", r"language model", r"reasoning", r"agent", r"tool use",
    r"rag", r"multimodal", r"context window", r"alignment", r"eval",
    # 추가 🔥
    r"foundation model", r"frontier model", r"open-weights", r"moe",
    r"distillation", r"fine-tuning", r"instruction tuning",
    r"retrieval", r"retrieval-augmented", r"vector search", r"embedding model",
    r"knowledge grounding",
    r"function calling", r"tool calling", r"autonomous agent", r"planner", r"workflow",
    r"vision-language", r"vlm", r"image-text", r"video understanding",
    r"speech-to-text", r"text-to-speech", r"audio language model",
    r"benchmark", r"leaderboard", r"hallucination", r"factuality", r"robustness",
    r"ai safety", r"constitutional ai", r"rlhf", r"superalignment",
    r"api update", r"model update", r"new release", r"model release",
    r"context length", r"long context", r"latency", r"inference speed"
]


OUT_FILE = "items.jsonl"

# ✅ 날짜 필터: 최근 N일만 수집
DAYS_BACK = 2  # 1=오늘만, 2=어제+오늘, 7=최근 1주

# ======================
# 유틸
# ======================

def now_iso():
    return datetime.now(timezone.utc).isoformat()

def make_id(title, url):
    base = (title.strip().lower() + url.strip().lower()).encode("utf-8")
    return hashlib.sha1(base).hexdigest()

def keyword_hits(text):
    hits = []
    t = text.lower()
    for kw in KEYWORDS:
        if re.search(kw, t):
            hits.append(kw)
    return hits

def score_item(hits, source_tier):
    base = len(hits)
    tier_bonus = {"S": 5, "A": 4, "B": 2, "C": 1}.get(source_tier, 0)
    return base + tier_bonus

def clean_snippet(text, max_len=300):
    text = re.sub(r"\s+", " ", text or "")
    return text[:max_len]

def parse_dt(date_str: str):
    """RSS/ISO 등 다양한 날짜 문자열을 UTC datetime으로 변환"""
    if not date_str:
        return None
    try:
        dt = dtparser.parse(date_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except:
        return None

def is_recent(date_str: str, days_back: int = DAYS_BACK) -> bool:
    dt = parse_dt(date_str)
    if not dt:
        return False
    cutoff = datetime.now(timezone.utc) - timedelta(days=days_back)
    return dt >= cutoff

# ======================
# RSS 수집
# ======================

def fetch_rss():
    items = []
    for name, (url, tier, typ) in RSS_FEEDS.items():
        feed = feedparser.parse(url)
        for e in feed.entries:
            title = getattr(e, "title", "")
            link = getattr(e, "link", "")
            summary = getattr(e, "summary", "")

            # RSS는 published가 없을 때 updated만 있는 경우도 많음
            published = getattr(e, "published", "") or getattr(e, "updated", "")

            hits = keyword_hits(title + " " + summary)
            if not hits:
                continue

            # ✅ 날짜 필터 적용
            if not is_recent(published):
                continue

            item = {
                "id": make_id(title, link),
                "title": title,
                "url": link,
                "source": name,
                "source_tier": tier,
                "type": typ,
                "published_at": published,
                "snippet": clean_snippet(summary),
                "keywords_hit": hits,
                "score": score_item(hits, tier),
                "fetched_at": now_iso()
            }
            items.append(item)
    return items

# ======================
# arXiv 수집
# ======================

def fetch_arxiv():
    url = "http://export.arxiv.org/api/query"
    params = {
        "search_query": ARXIV_QUERY,
        "start": 0,
        "max_results": ARXIV_MAX,
        "sortBy": "submittedDate",
        "sortOrder": "descending"
    }

    r = requests.get(url, params=params, timeout=30)
    r.raise_for_status()
    feed = feedparser.parse(r.text)

    items = []
    for e in feed.entries:
        title = e.title.replace("\n", " ")
        summary = e.summary
        link = e.link
        published = getattr(e, "published", "")

        hits = keyword_hits(title + " " + summary)
        if not hits:
            continue

        # ✅ 날짜 필터 적용
        if not is_recent(published):
            continue

        item = {
            "id": make_id(title, link),
            "title": title,
            "url": link,
            "source": "arxiv",
            "source_tier": "A",
            "type": "paper",
            "published_at": published,
            "snippet": clean_snippet(summary),
            "keywords_hit": hits,
            "score": score_item(hits, "A"),
            "fetched_at": now_iso()
        }
        items.append(item)
    return items

# ======================
# 저장
# ======================

def save_jsonl(items, path=OUT_FILE):
    with open(path, "w", encoding="utf-8") as f:
        for item in items:
            f.write(json.dumps(item, ensure_ascii=False) + "\n")

# ======================
# 실행
# ======================

def main():
    all_items = []
    all_items.extend(fetch_rss())
    all_items.extend(fetch_arxiv())

    # 중복 제거
    seen = set()
    unique = []
    for it in all_items:
        if it["id"] not in seen:
            seen.add(it["id"])
            unique.append(it)

    # 점수 기준 정렬
    unique.sort(key=lambda x: x.get("score", 0), reverse=True)

    save_jsonl(unique)
    print(f"Saved {len(unique)} items to {OUT_FILE} (DAYS_BACK={DAYS_BACK})")

if __name__ == "__main__":
    main()
