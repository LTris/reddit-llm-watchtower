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

DEBUG = True  # True면 "왜 0개냐" 바로 보이게 로그 찍음

HEADERS = {
    # 일부 사이트(OpenAI 등)가 기본 파이썬 UA를 막는 경우가 있어서, 브라우저 UA로 위장
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, text/html;q=0.9, */*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,ko;q=0.8",
}

# ✅ RSS_FEEDS: format을 명시 (rss | html)
# - OpenAI: blog/rss.xml이 리다이렉트/변경된 케이스가 많아서 news/rss.xml로 교체 권장
# - Anthropic: 공식 RSS가 없어서 /news HTML에서 JSON-LD/Next.js 데이터를 긁어서 아이템 생성
# - Google Research: research.google/blog/rss/ 는 RSS가 아니라 HTML 페이지인 경우가 많아 Blogger RSS로 교체
RSS_FEEDS = {
    "openai_news": {
        "url": "https://openai.com/news/rss.xml",
        "tier": "S",
        "type": "official",
        "format": "rss",
    },
    "openai_blog_legacy": {
        "url": "https://openai.com/blog/rss.xml",
        "tier": "S",
        "type": "official",
        "format": "rss",
    },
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
    "reddit_chatgpt": {
        "url": "https://www.reddit.com/r/ChatGPT/.rss",
        "tier": "C",
        "type": "community",
        "format": "rss",
    },
    "reddit_openai": {
        "url": "https://www.reddit.com/r/OpenAI/.rss",
        "tier": "C",
        "type": "community",
        "format": "rss",
    },
    # ✅ 요청: 레딧에 Claude/Gemini 추가
    "reddit_claudeai": {
        "url": "https://www.reddit.com/r/ClaudeAI/.rss",
        "tier": "C",
        "type": "community",
        "format": "rss",
    },
    "reddit_googlegemini": {
        "url": "https://www.reddit.com/r/GoogleGemini/.rss",
        "tier": "C",
        "type": "community",
        "format": "rss",
    },
}

ARXIV_QUERY = "all:(GPT OR LLM OR \"language model\" OR Claude OR Gemini)"
ARXIV_MAX = 25

# 너가 붙여준 키워드 + (실전에서 잘 잡히는 것들) 약간만 더 추가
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
    r"mcp", r"model context protocol", r"agents\.md", r"computer use",
    r"api update", r"model update", r"release", r"preview",
    r"fine[- ]tune", r"fine[- ]tuning", r"distillation", r"quantization", r"gguf", r"gptq", r"awq",
    r"latency", r"inference", r"throughput",
]

# 공식 소스는 "AI 일반 키워드"까지는 허용(안 그러면 뉴스가 0개가 되기 쉬움)
OFFICIAL_FALLBACK_KEYWORDS = [
    r"\bai\b", r"artificial intelligence", r"machine learning",
    r"generative", r"model", r"neural", r"transformer",
]

OUT_FILE = "items.jsonl"

# ✅ 날짜 필터: 최근 N일만 수집
DAYS_BACK = 2  # 1=오늘만, 2=어제+오늘, 7=최근 1주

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
    """RSS/ISO 등 다양한 날짜 문자열을 UTC datetime으로 변환"""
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
        # bozo는 "파싱 중 예외"인데, entries는 살아있을 때도 많음
        log(f"  RSS bozo=True, exc={getattr(feed, 'bozo_exception', None)}")
    return feed

def normalize_url(page_url: str, link: str) -> str:
    if not link:
        return ""
    return urljoin(page_url, link)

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
    """재귀적으로 JSON을 순회하면서 dict들을 뽑아냄"""
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from _walk_json(v)
    elif isinstance(obj, list):
        for x in obj:
            yield from _walk_json(x)

def parse_anthropic_news(html: str, page_url: str):
    """
    Anthropic은 RSS가 없어서 /news HTML에서 JSON-LD or Next.js 데이터를 이용해 엔트리를 만든다.
    - JSON-LD(ItemList / NewsArticle) 우선
    - 안 되면 Next.js(__NEXT_DATA__)에서 title/slug/date를 휴리스틱으로 추출
    """
    items = []

    # 1) JSON-LD 우선 (제일 깔끔)
    jsonlds = _extract_jsonld_blocks(html)
    for obj in jsonlds:
        otype = (obj.get("@type") or "").lower()
        if otype == "itemlist":
            for el in obj.get("itemListElement", []) or []:
                # 케이스가 여러 개라 방어적으로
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

    if items:
        # 중복 제거
        seen = set()
        uniq = []
        for it in items:
            k = it["url"]
            if k not in seen:
                seen.add(k)
                uniq.append(it)
        return uniq

    # 2) Next.js(__NEXT_DATA__) 휴리스틱
    m = re.search(r'<script[^>]*id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.DOTALL | re.IGNORECASE)
    if not m:
        return []

    try:
        data = json.loads(html_unescape(m.group(1)))
    except Exception:
        return []

    candidates = []
    for d in _walk_json(data):
        # 흔한 패턴: {"title": "...", "slug": "...", "publishedAt": "..."} 같은 딕셔너리
        title = d.get("title") or d.get("headline") or ""
        slug = d.get("slug") or ""
        published = d.get("publishedAt") or d.get("datePublished") or d.get("date") or ""
        if isinstance(title, str) and isinstance(slug, str) and title and slug:
            candidates.append((title, slug, published))

    for title, slug, published in candidates:
        url = normalize_url(page_url, f"/news/{slug}".replace("//", "/"))
        items.append({"title": title, "url": url, "published": published, "summary": ""})

    # 중복 제거
    seen = set()
    uniq = []
    for it in items:
        if it["url"] not in seen:
            seen.add(it["url"])
            uniq.append(it)
    return uniq

# ======================
# RSS/HTML 수집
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

                    # RSS는 published가 없을 때 updated만 있는 경우도 많음
                    published = getattr(e, "published", "") or getattr(e, "updated", "") or ""

                    text = f"{title} {summary}"
                    hits = keyword_hits(text)

                    # 공식이면 fallback 키워드 한번 더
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

                    # Anthropic에서 date를 못 잡는 경우가 있으면, 우선은 제외(노이즈 방지)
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
    all_items.extend(fetch_sources())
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
