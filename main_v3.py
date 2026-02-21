import feedparser
import hashlib
import json
import re
import requests
from datetime import datetime, timezone, timedelta
from dateutil import parser as dtparser  # pip install python-dateutil
from urllib.parse import urlparse, urljoin
from html import unescape as html_unescape

# ======================
# 설정
# ======================

DEBUG = True

VERSION = "0.3"

# ✅ Reddit는 "스크립트용 User-Agent"를 강하게 요구하는 편이라
# 브라우저 UA 위장보다 "스크립트 식별 UA"가 더 잘 통과하는 경우가 많음.
# (필요하면 아래 값을 네 식으로 바꿔줘도 됨)
HEADERS = {
    "User-Agent": f"script:llm-watchtower:{VERSION} (by u/llm_watchtower)",
    "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, application/json, text/html;q=0.9, */*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,ko;q=0.8",
}

# ✅ 요청 간격(레딧은 특히 중요)
MIN_DELAY_DEFAULT = 0.3   # 다른 사이트 최소 딜레이(초)
MIN_DELAY_REDDIT = 2.0    # 레딧 최소 딜레이(초)  (회사망/NAT이면 3~5로 올려도 됨)

# ✅ 429 대응: Retry-After 존중 + 지수 백오프
MAX_RETRIES = 5
BACKOFF_BASE = 2.0
BACKOFF_JITTER = 0.3

# ✅ 소스 정의: format = rss | html | reddit_json
RSS_FEEDS = {
    "openai_news": {
        "url": "https://openai.com/news/rss.xml",
        "tier": "S",
        "type": "official",
        "format": "rss",
    },
    # blog/rss.xml 이 news/rss.xml로 같은 피드를 주는 경우가 많아서 "보조"로만 둠
    "openai_blog_legacy": {
        "url": "https://openai.com/blog/rss.xml",
        "tier": "S",
        "type": "official",
        "format": "rss",
    },
    # Anthropic은 RSS가 없어서 HTML 파싱(추가 fallback 포함)
    "anthropic_news": {
        "url": "https://www.anthropic.com/news",
        "tier": "S",
        "type": "official",
        "format": "html",
    },
    "google_research_blog": {
        "url": "https://blog.research.google/feeds/posts/default?alt=rss",
        "tier": "A",
        "type": "official",
        "format": "rss",
    },

    # ✅ Reddit: RSS가 403이면 JSON API로 fallback
    "reddit_chatgpt": {
        "url": "https://www.reddit.com/r/ChatGPT/.rss",
        "tier": "C",
        "type": "community",
        "format": "reddit",   # ← rss 먼저, 막히면 json fallback
    },
    "reddit_openai": {
        "url": "https://www.reddit.com/r/OpenAI/.rss",
        "tier": "C",
        "type": "community",
        "format": "reddit",
    },
    "reddit_claudeai": {
        "url": "https://www.reddit.com/r/ClaudeAI/.rss",
        "tier": "C",
        "type": "community",
        "format": "reddit",
    },
    "reddit_googlegemini": {
        "url": "https://www.reddit.com/r/GoogleGemini/.rss",
        "tier": "C",
        "type": "community",
        "format": "reddit",
    },
}

ARXIV_QUERY = "all:(GPT OR LLM OR \"language model\" OR Claude OR Gemini)"
ARXIV_MAX = 50

KEYWORDS = [
    r"gpt", r"chatgpt", r"openai", r"anthropic", r"claude", r"google", r"gemini", r"deepmind",
    r"llama", r"mistral", r"ollama", r"vllm",
    r"llm", r"language model", r"foundation model", r"frontier model",
    r"reasoning", r"chain[- ]of[- ]thought", r"agent", r"tool use",
    r"rag", r"retrieval", r"embedding", r"multimodal", r"vlm", r"video",
    r"context window", r"context length", r"long context", r"kv cache",
    r"alignment", r"ai safety", r"constitutional ai", r"rlhf", r"dpo",
    r"eval", r"benchmark", r"leaderboard",
    r"function calling", r"tool calling", r"structured output", r"json schema",
    r"mcp", r"model context protocol", r"computer use",
    r"api update", r"model update", r"release", r"preview",
    r"fine[- ]tune", r"fine[- ]tuning", r"distillation", r"quantization", r"gguf", r"gptq", r"awq",
    r"latency", r"inference", r"throughput",
]

OFFICIAL_FALLBACK_KEYWORDS = [
    r"\bai\b", r"artificial intelligence", r"machine learning",
    r"generative", r"model", r"neural", r"transformer",
]

OUT_FILE = "items.jsonl"

# ✅ 날짜 필터: 최근 N일만 수집
DAYS_BACK = 2  # 1=오늘만, 2=어제+오늘, 7=최근 1주

# Reddit JSON 모드에서 뽑을 갯수
REDDIT_LIMIT = 50
REDDIT_SORT = "new"   # new | top
REDDIT_TOP_T = "day"  # top일 때: hour/day/week/month/year/all

# ======================
# 유틸
# ======================

def log(msg: str):
    if DEBUG:
        print(msg)

def now_iso():
    return datetime.now(timezone.utc).isoformat()

def make_id(title, url):
    base = (title.strip().lower() + url.strip().lower()).encode("utf-8")
    return hashlib.sha1(base).hexdigest()

def keyword_hits(text: str, keywords=None):
    hits = []
    t = (text or "").lower()
    for kw in (keywords or KEYWORDS):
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
    if not date_str:
        return None
    try:
        dt = dtparser.parse(date_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None

def is_recent(date_str: str, days_back: int = DAYS_BACK) -> bool:
    dt = parse_dt(date_str)
    if not dt:
        return False
    cutoff = datetime.now(timezone.utc) - timedelta(days=days_back)
    return dt >= cutoff

def fetch_text(url: str) -> str:
    r = requests.get(url, headers=HEADERS, timeout=30)
    log(f"GET {url} -> {r.status_code}")
    r.raise_for_status()
    return r.text

def parse_rss_from_url(url: str):
    text = fetch_text(url)
    feed = feedparser.parse(text)
    if getattr(feed, "bozo", False):
        log(f"  RSS bozo=True, exc={getattr(feed, 'bozo_exception', None)}")
    return feed

def normalize_url(page_url: str, link: str) -> str:
    if not link:
        return ""
    return urljoin(page_url, link)

def strip_tags(html: str) -> str:
    s = re.sub(r"<[^>]+>", " ", html or "")
    s = html_unescape(s)
    s = re.sub(r"\s+", " ", s).strip()
    return s

# ======================
# Reddit fallback (JSON)
# ======================

def extract_subreddit_from_rss(url: str) -> str:
    # /r/ChatGPT/.rss -> ChatGPT
    p = urlparse(url).path
    m = re.search(r"/r/([^/]+)/", p)
    return m.group(1) if m else ""

def fetch_reddit_json(subreddit: str, source_name: str, tier: str, typ: str):
    """
    Reddit RSS가 403이면 JSON API로 fallback:
      https://www.reddit.com/r/<sub>/<sort>.json?limit=..&raw_json=1
    """
    if not subreddit:
        return []

    base = f"https://www.reddit.com/r/{subreddit}/{REDDIT_SORT}.json?limit={REDDIT_LIMIT}&raw_json=1"
    if REDDIT_SORT == "top":
        base += f"&t={REDDIT_TOP_T}"

    r = requests.get(base, headers=HEADERS, timeout=30)
    log(f"GET {base} -> {r.status_code}")
    r.raise_for_status()
    data = r.json()

    items = []
    children = (((data or {}).get("data") or {}).get("children") or [])
    log(f"[{source_name}] reddit_json children={len(children)}")

    for ch in children:
        d = (ch or {}).get("data") or {}
        title = d.get("title") or ""
        permalink = d.get("permalink") or ""
        full_url = "https://www.reddit.com" + permalink if permalink else (d.get("url") or "")
        created_utc = d.get("created_utc")
        published = ""
        if created_utc:
            published = datetime.fromtimestamp(created_utc, tz=timezone.utc).isoformat()

        # snippet: selftext 우선
        snippet = d.get("selftext") or ""
        snippet = clean_snippet(snippet)

        text = f"{title} {snippet}"
        hits = keyword_hits(text)
        if not hits:
            # 커뮤니티는 키워드 안 걸리면 버리는 편이 노이즈 줄임
            continue

        if not is_recent(published):
            continue

        item = {
            "id": make_id(title, full_url),
            "title": title,
            "url": full_url,
            "source": source_name,
            "source_tier": tier,
            "type": typ,
            "published_at": published,
            "snippet": snippet,
            "keywords_hit": hits,
            "score": score_item(hits, tier),
            "fetched_at": now_iso()
        }
        items.append(item)

    return items

# ======================
# Anthropic 뉴스 HTML 파서
# ======================

def _extract_jsonld_blocks(html: str):
    blocks = []
    for m in re.finditer(r'<script[^>]+type="application/ld\+json"[^>]*>(.*?)</script>', html, re.DOTALL | re.IGNORECASE):
        raw = m.group(1).strip()
        raw = html_unescape(raw)
        try:
            obj = json.loads(raw)
            if isinstance(obj, list):
                blocks.extend(obj)
            else:
                blocks.append(obj)
        except Exception:
            continue
    return blocks

def _walk_json(obj):
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from _walk_json(v)
    elif isinstance(obj, list):
        for x in obj:
            yield from _walk_json(x)

def parse_anthropic_news(html: str, page_url: str):
    items = []

    # 1) JSON-LD 우선
    jsonlds = _extract_jsonld_blocks(html)
    for obj in jsonlds:
        otype = (obj.get("@type") or "").lower()
        if otype == "itemlist":
            for el in obj.get("itemListElement", []) or []:
                title = el.get("name") or el.get("item", {}).get("name") or ""
                url = el.get("url") or el.get("item", {}).get("@id") or el.get("item", {}).get("url") or ""
                published = el.get("datePublished") or el.get("item", {}).get("datePublished") or ""
                url = normalize_url(page_url, url)
                title = re.sub(r"\s+", " ", title).strip()
                if title and url:
                    items.append({"title": title, "url": url, "published": published, "summary": ""})
        elif otype in ("newsarticle", "blogposting", "article"):
            title = obj.get("headline") or obj.get("name") or ""
            published = obj.get("datePublished") or obj.get("dateCreated") or ""
            url = ""
            meop = obj.get("mainEntityOfPage")
            if isinstance(meop, dict):
                url = meop.get("@id") or meop.get("url") or ""
            url = url or obj.get("url") or ""
            url = normalize_url(page_url, url)
            title = re.sub(r"\s+", " ", title).strip()
            if title and url:
                items.append({"title": title, "url": url, "published": published, "summary": ""})

    # 2) Next.js (__NEXT_DATA__) 휴리스틱
    if not items:
        m = re.search(r'<script[^>]*id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.DOTALL | re.IGNORECASE)
        if m:
            try:
                data = json.loads(html_unescape(m.group(1)))
                for d in _walk_json(data):
                    title = d.get("title") or d.get("headline") or ""
                    slug = d.get("slug") or ""
                    published = d.get("publishedAt") or d.get("datePublished") or d.get("date") or ""
                    if isinstance(title, str) and isinstance(slug, str) and title and slug:
                        url = normalize_url(page_url, f"/news/{slug}".replace("//", "/"))
                        items.append({"title": title, "url": url, "published": published, "summary": ""})
            except Exception:
                pass

    # 3) 마지막 fallback: /news/ 링크 + 앵커 텍스트 긁기 (날짜는 못 잡는 경우가 있어 스킵될 수 있음)
    if not items:
        # href="/news/xxx" 주변 텍스트에서 제목 추출
        for m in re.finditer(r'href="(/news/[^"]+)"[^>]*>(.*?)</a>', html, re.DOTALL | re.IGNORECASE):
            href = m.group(1)
            text = strip_tags(m.group(2))
            if text and len(text) >= 8:
                items.append({"title": text, "url": normalize_url(page_url, href), "published": "", "summary": ""})

    # 중복 제거
    seen = set()
    uniq = []
    for it in items:
        if it["url"] not in seen:
            seen.add(it["url"])
            uniq.append(it)
    return uniq

# ======================
# 수집
# ======================

def fetch_sources():
    items = []

    for name, cfg in RSS_FEEDS.items():
        url = cfg["url"]
        tier = cfg["tier"]
        typ = cfg["type"]
        fmt = cfg["format"]

        try:
            if fmt == "rss":
                feed = parse_rss_from_url(url)
                entries = getattr(feed, "entries", []) or []
                log(f"[{name}] entries={len(entries)}")
                for e in entries:
                    title = getattr(e, "title", "") or ""
                    link = getattr(e, "link", "") or ""
                    summary = getattr(e, "summary", "") or ""
                    published = getattr(e, "published", "") or getattr(e, "updated", "") or ""

                    text = f"{title} {summary}"
                    hits = keyword_hits(text)

                    if not hits and typ == "official":
                        hits = keyword_hits(text, OFFICIAL_FALLBACK_KEYWORDS)

                    if not hits:
                        continue

                    if not is_recent(published):
                        continue

                    link = normalize_url(url, link)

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

            elif fmt == "html":
                html = fetch_text(url)
                if name == "anthropic_news":
                    parsed = parse_anthropic_news(html, url)
                else:
                    parsed = []
                log(f"[{name}] html_items={len(parsed)}")

                for p in parsed:
                    title = p.get("title", "")
                    link = p.get("url", "")
                    summary = p.get("summary", "")
                    published = p.get("published", "")

                    text = f"{title} {summary}"
                    hits = keyword_hits(text)
                    if not hits and typ == "official":
                        hits = keyword_hits(text, OFFICIAL_FALLBACK_KEYWORDS)

                    if not hits:
                        continue

                    # Anthropic에서 published가 비는 경우가 종종 있음.
                    # 비면 날짜 필터에서 탈락하니까, 여기서는 "최근 14일 이내가 아닐 수도"를 감수하고 통과시키는 옵션 제공.
                    # 기본은 엄격하게 유지: published 없으면 스킵.
                    if not published:
                        continue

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

            elif fmt == "reddit":
                # 1) RSS 시도
                try:
                    feed = parse_rss_from_url(url)
                    entries = getattr(feed, "entries", []) or []
                    log(f"[{name}] entries={len(entries)} (rss)")
                    for e in entries:
                        title = getattr(e, "title", "") or ""
                        link = getattr(e, "link", "") or ""
                        summary = getattr(e, "summary", "") or ""
                        published = getattr(e, "published", "") or getattr(e, "updated", "") or ""

                        text = f"{title} {summary}"
                        hits = keyword_hits(text)
                        if not hits:
                            continue
                        if not is_recent(published):
                            continue

                        link = normalize_url(url, link)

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

                except requests.HTTPError as e:
                    # 2) 403/429면 JSON fallback
                    status = getattr(e.response, "status_code", None)
                    log(f"[{name}] rss HTTPError status={status}, trying JSON fallback...")
                    if status in (403, 429):
                        sub = extract_subreddit_from_rss(url)
                        items.extend(fetch_reddit_json(sub, name, tier, typ))
                    else:
                        raise

            else:
                log(f"[{name}] unknown format={fmt}")

        except Exception as e:
            log(f"[{name}] ERROR: {e}")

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

    r = requests.get(url, params=params, headers=HEADERS, timeout=30)
    log(f"GET {r.url} -> {r.status_code}")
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
# 저장/실행
# ======================

def save_jsonl(items, path=OUT_FILE):
    with open(path, "w", encoding="utf-8") as f:
        for item in items:
            f.write(json.dumps(item, ensure_ascii=False) + "\n")

def main():
    all_items = []
    all_items.extend(fetch_sources())
    all_items.extend(fetch_arxiv())

    # 중복 제거
    seen = set()
    unique = []
    for it in all_items:
        if it["id"] not in seen:
            seen.add(it["id"])
            unique.append(it)

    unique.sort(key=lambda x: x.get("score", 0), reverse=True)
    save_jsonl(unique)
    print(f"Saved {len(unique)} items to {OUT_FILE} (DAYS_BACK={DAYS_BACK})")

if __name__ == "__main__":
    main()
