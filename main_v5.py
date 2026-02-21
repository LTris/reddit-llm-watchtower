import feedparser
import hashlib
import json
import re
import requests
import time
from datetime import datetime, timezone, timedelta
from dateutil import parser as dtparser  # pip install python-dateutil
from urllib.parse import urlparse, urljoin
from html import unescape as html_unescape

# ======================
# 설정
# ======================

DEBUG = True
VERSION = "0.5"

# ✅ Reddit는 User-Agent를 아주 민감하게 본다.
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

# ======================
# ⏰ 시간창(분 단위) 필터 — V5 핵심
# ======================
# 너가 원하는 형태: "어제 22:00 ~ 오늘 22:00" 처럼 '고정 시각' 기준으로 24시간 창을 잡는다.
# - DIGEST_END_HOUR/MINUTE: 매일 마감 시각(로컬: KST)
# - WINDOW_HOURS: 24면 어제 22:00~오늘 22:00, 48이면 이틀치(그 전날 22:00~오늘 22:00)
#
# ✅ 기본: 24시간(어제 22:00 ~ 오늘 22:00)
USE_TIME_WINDOW = True
LOCAL_TZ = timezone(timedelta(hours=9))  # KST
DIGEST_END_HOUR = 22
DIGEST_END_MINUTE = 0
WINDOW_HOURS = 24

# ======================
# 소스
# ======================
RSS_FEEDS = {
    "openai_news": {"url": "https://openai.com/news/rss.xml", "tier": "S", "type": "official", "format": "rss"},
    "openai_blog_legacy": {"url": "https://openai.com/blog/rss.xml", "tier": "S", "type": "official", "format": "rss"},
    "anthropic_news": {"url": "https://www.anthropic.com/news", "tier": "S", "type": "official", "format": "html"},
    "google_research_blog": {"url": "https://blog.research.google/feeds/posts/default?alt=rss", "tier": "A", "type": "official", "format": "rss"},

    "reddit_chatgpt": {"url": "https://www.reddit.com/r/ChatGPT/.rss", "tier": "C", "type": "community", "format": "reddit"},
    "reddit_openai": {"url": "https://www.reddit.com/r/OpenAI/.rss", "tier": "C", "type": "community", "format": "reddit"},
    "reddit_claudeai": {"url": "https://www.reddit.com/r/ClaudeAI/.rss", "tier": "C", "type": "community", "format": "reddit"},
    "reddit_googlegemini": {"url": "https://www.reddit.com/r/GoogleGemini/.rss", "tier": "C", "type": "community", "format": "reddit"},
}

ARXIV_QUERY = "all:(GPT OR LLM OR \"language model\" OR Claude OR Gemini)"
ARXIV_MAX = 25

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
    r"latency", r"inference", r"throughput", r"information", r"info", r"usage", r"asked",
    r"guardrail", r"security", r"update", r"tool", r"people", r"consciousness",
    r"protocol", r"model", r"api", r"emotion", r"relationship", r"something",
]

OFFICIAL_FALLBACK_KEYWORDS = [
    r"\bai\b", r"artificial intelligence", r"machine learning",
    r"generative", r"model", r"neural", r"transformer",
]

OUT_FILE = "items_daily.jsonl"

# Reddit JSON 모드
REDDIT_LIMIT = 40
REDDIT_SORT = "top"   # new | top
REDDIT_TOP_T = "day"  # top일 때: hour/day/week/month/year/all

# ======================
# 세션/레이트리밋
# ======================

_session = requests.Session()
_session.headers.update(HEADERS)

_last_req_time = {}  # host -> timestamp

def _sleep_for_host(url: str):
    host = urlparse(url).netloc.lower()
    now = time.time()
    last = _last_req_time.get(host, 0)
    delay = MIN_DELAY_REDDIT if "reddit.com" in host else MIN_DELAY_DEFAULT
    wait = (last + delay) - now
    if wait > 0:
        time.sleep(wait)
    _last_req_time[host] = time.time()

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

def compute_time_window_utc():
    """
    KST 기준으로 '가장 최근 마감시각'을 end로 잡고,
    end - WINDOW_HOURS 를 start로 잡아 UTC로 반환한다.
    """
    now_local = datetime.now(LOCAL_TZ)

    end_local = now_local.replace(hour=DIGEST_END_HOUR, minute=DIGEST_END_MINUTE, second=0, microsecond=0)
    if now_local < end_local:
        end_local = end_local - timedelta(days=1)

    start_local = end_local - timedelta(hours=WINDOW_HOURS)

    start_utc = start_local.astimezone(timezone.utc)
    end_utc = end_local.astimezone(timezone.utc)

    return start_utc, end_utc, start_local, end_local

# 전역으로 한 번 계산해서 모든 소스가 같은 창을 쓰게
WINDOW_START_UTC, WINDOW_END_UTC, WINDOW_START_LOCAL, WINDOW_END_LOCAL = compute_time_window_utc()

def in_window(date_str: str) -> bool:
    dt = parse_dt(date_str)
    if not dt:
        return False
    # [start, end) 형태: end 시각 정확히는 다음 창에 속하게
    return (WINDOW_START_UTC <= dt) and (dt < WINDOW_END_UTC)

def request_get(url: str, *, timeout=30, allow_json=False):
    """
    - 호스트별 최소 딜레이
    - 429면 Retry-After 존중 + 지수 백오프
    """
    for attempt in range(1, MAX_RETRIES + 1):
        _sleep_for_host(url)
        r = _session.get(url, timeout=timeout)
        log(f"GET {url} -> {r.status_code}")

        if r.status_code == 429:
            ra = r.headers.get("Retry-After")
            if ra:
                try:
                    wait = float(ra)
                except Exception:
                    wait = BACKOFF_BASE ** attempt
            else:
                wait = BACKOFF_BASE ** attempt

            wait = wait + (BACKOFF_JITTER * attempt)
            log(f"  429 Too Many Requests. sleeping {wait:.1f}s then retry ({attempt}/{MAX_RETRIES})")
            time.sleep(wait)
            continue

        r.raise_for_status()
        return r.json() if allow_json else r.text

    raise requests.HTTPError(f"429 persisted after {MAX_RETRIES} retries: {url}")

def parse_rss_from_url(url: str):
    text = request_get(url)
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
    p = urlparse(url).path
    m = re.search(r"/r/([^/]+)/", p)
    return m.group(1) if m else ""

def fetch_reddit_json(subreddit: str, source_name: str, tier: str, typ: str):
    if not subreddit:
        return []

    base = f"https://www.reddit.com/r/{subreddit}/{REDDIT_SORT}.json?limit={REDDIT_LIMIT}&raw_json=1"
    if REDDIT_SORT == "top":
        base += f"&t={REDDIT_TOP_T}"

    data = request_get(base, allow_json=True)

    items = []
    children = (((data or {}).get("data") or {}).get("children") or [])
    log(f"[{source_name}] reddit_json children={len(children)}")

    for ch in children:
        d = (ch or {}).get("data") or {}
        title = d.get("title") or ""
        permalink = d.get("permalink") or ""
        full_url = "https://www.reddit.com" + permalink if permalink else (d.get("url") or "")
        created_utc = d.get("created_utc")
        published = datetime.fromtimestamp(created_utc, tz=timezone.utc).isoformat() if created_utc else ""

        snippet = clean_snippet(d.get("selftext") or "")
        text = f"{title} {snippet}"

        hits = keyword_hits(text)
        if not hits:
            continue

        if USE_TIME_WINDOW:
            if not in_window(published):
                continue
        else:
            # fallback (최근 N일) — 필요하면 여기 구현
            pass

        items.append({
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
        })

    return items

# ======================
# Anthropic 뉴스 HTML 파서
# ======================

def _extract_jsonld_blocks(html: str):
    blocks = []
    for m in re.finditer(r'<script[^>]+type="application/ld\+json"[^>]*>(.*?)</script>', html, re.DOTALL | re.IGNORECASE):
        raw = html_unescape(m.group(1).strip())
        try:
            obj = json.loads(raw)
            blocks.extend(obj if isinstance(obj, list) else [obj])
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
            url = normalize_url(page_url, url or obj.get("url") or "")
            title = re.sub(r"\s+", " ", title).strip()
            if title and url:
                items.append({"title": title, "url": url, "published": published, "summary": ""})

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

                    if USE_TIME_WINDOW:
                        if not in_window(published):
                            continue
                    else:
                        # fallback: 최근 N일 (원하면 별도 추가)
                        continue

                    link = normalize_url(url, link)

                    items.append({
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
                    })

            elif fmt == "html":
                html = request_get(url)
                parsed = parse_anthropic_news(html, url) if name == "anthropic_news" else []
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

                    if not published:
                        continue

                    if USE_TIME_WINDOW:
                        if not in_window(published):
                            continue
                    else:
                        continue

                    items.append({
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
                    })

            elif fmt == "reddit":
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

                        if USE_TIME_WINDOW:
                            if not in_window(published):
                                continue
                        else:
                            continue

                        link = normalize_url(url, link)

                        items.append({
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
                        })

                except requests.HTTPError as e:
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

    r = _session.get(url, params=params, timeout=30)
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

        if USE_TIME_WINDOW:
            if not in_window(published):
                continue

        items.append({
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
        })
    return items

# ======================
# 저장/실행
# ======================

def save_jsonl(items, path=OUT_FILE):
    with open(path, "w", encoding="utf-8") as f:
        for item in items:
            f.write(json.dumps(item, ensure_ascii=False) + "\n")

def main():
    if USE_TIME_WINDOW:
        log(f"[TIME WINDOW] KST {WINDOW_START_LOCAL.strftime('%Y-%m-%d %H:%M')}  ~  {WINDOW_END_LOCAL.strftime('%Y-%m-%d %H:%M')}")
        log(f"[TIME WINDOW] UTC {WINDOW_START_UTC.isoformat()}  ~  {WINDOW_END_UTC.isoformat()}")

    all_items = []
    all_items.extend(fetch_sources())
    all_items.extend(fetch_arxiv())

    seen = set()
    unique = []
    for it in all_items:
        if it["id"] not in seen:
            seen.add(it["id"])
            unique.append(it)

    unique.sort(key=lambda x: x.get("score", 0), reverse=True)
    save_jsonl(unique)
    print(f"Saved {len(unique)} items to {OUT_FILE} (USE_TIME_WINDOW={USE_TIME_WINDOW}, WINDOW_HOURS={WINDOW_HOURS})")

if __name__ == "__main__":
    main()
