import feedparser
import hashlib
import json
import os
import re
import requests
import sys
import time
from datetime import datetime, timezone, timedelta
from dateutil import parser as dtparser  # pip install python-dateutil
from pathlib import Path
from urllib.parse import urlparse, urljoin
from html import unescape as html_unescape

# Force UTF-8 stdio/codepage on Windows terminals to reduce mojibake.
if os.name == "nt":
    try:
        import ctypes
        ctypes.windll.kernel32.SetConsoleOutputCP(65001)
        ctypes.windll.kernel32.SetConsoleCP(65001)
    except Exception:
        pass
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# ======================
# ??
# ======================

DEBUG = True
VERSION = "0.5"
REDDIT_UA = os.getenv(
    "REDDIT_UA",
    f"python:llm-watchtower:{VERSION} (by /u/one_flow_to_bit)",
)

# Reddit 요청 헤더
HEADERS = {
    "User-Agent": REDDIT_UA,
    "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, application/json, text/html;q=0.9, */*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,ko;q=0.8",
}

# ?? ??(?? Reddit ??)
MIN_DELAY_DEFAULT = 0.3   # ?? ??? ?? ??(?)
MIN_DELAY_REDDIT = float(os.getenv("MIN_DELAY_REDDIT", "3.0"))  # Reddit 권장 3~5초

# 429 ??: Retry-After ?? + ?? ???
MAX_RETRIES = 5
BACKOFF_BASE = 2.0
BACKOFF_JITTER = 0.3

# ======================
# ??? ??(?? 24??)
# ======================
# ?? ?? ?? ???? ?? ???? ??
# - DIGEST_END_HOUR/MINUTE: ?? ?? ??(KST)
# - WINDOW_HOURS: ?? ??? ??(??)
#
# ???: ?? 24??
USE_TIME_WINDOW = True
LOCAL_TZ = timezone(timedelta(hours=9))  # KST
# Default: "now" as digest end time, and collect last 24 hours.
_NOW_LOCAL_DEFAULT = datetime.now(LOCAL_TZ)
DIGEST_END_HOUR = _NOW_LOCAL_DEFAULT.hour
DIGEST_END_MINUTE = _NOW_LOCAL_DEFAULT.minute
WINDOW_HOURS = 24
USE_LAST_RUN_WINDOW = True
LAST_RUN_STATE_FILE = ".main_v6_last_run.json"
WINDOW_MODE_DESC = "fixed"

# ======================
# ??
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

ARXIV_QUERY = """all:(
GPT OR LLM OR "large language model" OR "foundation model" OR "generative AI"
OR "Mixture of Experts" OR MoE OR "multimodal model" OR "vision-language model"
OR reasoning OR "chain of thought" OR "tool use" OR "AI agent" OR "LLM agent"
OR distillation OR quantization OR LoRA
OR alignment OR RLHF OR hallucination
)"""

ARXIV_MAX = 1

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
OUT_TREND_FILE = "items_trending.jsonl"  # Reddit upvote ?? ???
REDDIT_LIMIT = 30
REDDIT_SORT = "top"   # new | top
REDDIT_TOP_T = "day"  # top???? hour/day/week/month/year/all

# Reddit ??? ??(??? ?? ??)
REDDIT_REQUIRE_KEYWORDS = False  # True? ??? ?? ?? ??
REDDIT_MIN_SCORE = 100             # 0?? ?? ??. ?: 100?? 100 ?? ??
REDDIT_CLIENT_ID = os.getenv("REDDIT_CLIENT_ID", "").strip()
REDDIT_CLIENT_SECRET = os.getenv("REDDIT_CLIENT_SECRET", "").strip()
REDDIT_TOKEN_CACHE_FILE = ".reddit_token_cache.json"


# ======================
# ?? / ?????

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
# ??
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

def load_last_run_utc():
    p = Path(LAST_RUN_STATE_FILE)
    if not p.exists():
        return None
    try:
        raw = p.read_text(encoding="utf-8").lstrip("\ufeff")
        obj = json.loads(raw)
        ts = (obj or {}).get("last_run_utc", "")
        return parse_dt(ts)
    except Exception:
        return None

def save_last_run_utc(dt_utc: datetime):
    p = Path(LAST_RUN_STATE_FILE)
    try:
        payload = {
            "last_run_utc": dt_utc.astimezone(timezone.utc).isoformat(),
            "last_run_local": dt_utc.astimezone(LOCAL_TZ).isoformat(),
            "updated_at_utc": now_iso(),
        }
        p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:
        log(f"WARN: failed to save {LAST_RUN_STATE_FILE}: {e}")

def compute_time_window_utc():
    """
    KST ???? ???? ??/?? UTC? ????.
    USE_LAST_RUN_WINDOW=True?? ?? ?? ??~?? ??? ?? ????.
    """
    global WINDOW_MODE_DESC

    now_local = datetime.now(LOCAL_TZ)
    now_utc = now_local.astimezone(timezone.utc)

    if USE_LAST_RUN_WINDOW:
        last_run_utc = load_last_run_utc()
        if last_run_utc and (last_run_utc < now_utc):
            # Guarantee at least a 24-hour window when the last run was too recent.
            min_start_utc = now_utc - timedelta(hours=24)
            start_utc = min(last_run_utc, min_start_utc)
            if start_utc == last_run_utc:
                WINDOW_MODE_DESC = "last_run_to_now"
            else:
                WINDOW_MODE_DESC = "last_run_to_now_min24h"
            return start_utc, now_utc, start_utc.astimezone(LOCAL_TZ), now_local

    end_local = now_local.replace(hour=DIGEST_END_HOUR, minute=DIGEST_END_MINUTE, second=0, microsecond=0)
    start_local = end_local - timedelta(hours=WINDOW_HOURS)
    start_utc = start_local.astimezone(timezone.utc)
    end_utc = end_local.astimezone(timezone.utc)
    WINDOW_MODE_DESC = f"fixed_{WINDOW_HOURS}h"
    return start_utc, end_utc, start_local, end_local

# ?? ???(? ? ???? ?? ??? ?? ??)
WINDOW_START_UTC, WINDOW_END_UTC, WINDOW_START_LOCAL, WINDOW_END_LOCAL = compute_time_window_utc()

def in_window(date_str: str) -> bool:
    dt = parse_dt(date_str)
    if not dt:
        return False
    # [start, end) ??: end ??? ??
    return (WINDOW_START_UTC <= dt) and (dt < WINDOW_END_UTC)
def request_get(url: str, *, timeout=30, allow_json=False, headers=None, params=None):
    """HTTP GET 요청: 재시도 + 429 백오프 처리."""
    for attempt in range(1, MAX_RETRIES + 1):
        _sleep_for_host(url)
        r = _session.get(url, timeout=timeout, headers=headers, params=params)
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

def parse_rss_from_url(url: str, headers=None):
    text = request_get(url, headers=headers)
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

def _load_reddit_token_cache():
    p = Path(REDDIT_TOKEN_CACHE_FILE)
    if not p.exists():
        return None
    try:
        obj = json.loads(p.read_text(encoding="utf-8").lstrip("\ufeff"))
        token = (obj or {}).get("access_token")
        exp = parse_dt((obj or {}).get("expires_at_utc", ""))
        if (not token) or (exp is None):
            return None
        if datetime.now(timezone.utc) >= (exp - timedelta(seconds=60)):
            return None
        return token
    except Exception:
        return None

def _save_reddit_token_cache(token: str, expires_in: int):
    p = Path(REDDIT_TOKEN_CACHE_FILE)
    exp_dt = datetime.now(timezone.utc) + timedelta(seconds=max(int(expires_in), 1))
    payload = {
        "access_token": token,
        "expires_at_utc": exp_dt.isoformat(),
        "saved_at_utc": now_iso(),
    }
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

def _post_with_retry(url: str, data=None, auth=None, headers=None, timeout=30):
    for attempt in range(1, MAX_RETRIES + 1):
        _sleep_for_host(url)
        r = _session.post(url, data=data, auth=auth, headers=headers, timeout=timeout)
        log(f"POST {url} -> {r.status_code}")
        if r.status_code == 429:
            wait = (BACKOFF_BASE ** attempt) + (BACKOFF_JITTER * attempt)
            log(f"  429 Too Many Requests. sleeping {wait:.1f}s then retry ({attempt}/{MAX_RETRIES})")
            time.sleep(wait)
            continue
        r.raise_for_status()
        return r.json()
    raise requests.HTTPError(f"429 persisted after {MAX_RETRIES} retries: {url}")

def _get_reddit_access_token():
    cached = _load_reddit_token_cache()
    if cached:
        return cached

    if not (REDDIT_CLIENT_ID and REDDIT_CLIENT_SECRET):
        raise RuntimeError("Missing REDDIT_CLIENT_ID / REDDIT_CLIENT_SECRET")

    token_url = "https://www.reddit.com/api/v1/access_token"
    resp = _post_with_retry(
        token_url,
        data={"grant_type": "client_credentials"},
        auth=(REDDIT_CLIENT_ID, REDDIT_CLIENT_SECRET),
        headers={"User-Agent": REDDIT_UA},
        timeout=30,
    )
    token = (resp or {}).get("access_token")
    expires_in = int((resp or {}).get("expires_in", 3600) or 3600)
    if not token:
        raise RuntimeError(f"token response missing access_token: {resp}")
    _save_reddit_token_cache(token, expires_in)
    return token

def _fetch_reddit_oauth_listing(subreddit: str):
    token = _get_reddit_access_token()
    base = "https://oauth.reddit.com"
    url = f"{base}/r/{subreddit}/{REDDIT_SORT}"
    params = {"limit": REDDIT_LIMIT, "raw_json": 1}
    if REDDIT_SORT == "top":
        params["t"] = REDDIT_TOP_T
    data = request_get(
        url,
        allow_json=True,
        headers={
            "Authorization": f"Bearer {token}",
            "User-Agent": REDDIT_UA,
            "Accept": "application/json",
        },
        params=params,
    )
    listing_mode = f"oauth:{REDDIT_SORT}:{REDDIT_TOP_T}" if REDDIT_SORT == "top" else f"oauth:{REDDIT_SORT}"
    return data, listing_mode

def _build_reddit_items(children, subreddit: str, source_name: str, tier: str, typ: str, listing_mode: str):
    items = []
    log(f"[{source_name}] reddit children={len(children)} (mode={listing_mode})")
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
        if REDDIT_REQUIRE_KEYWORDS and (not hits):
            continue

        pop = int(d.get("score") or 0)
        if (REDDIT_MIN_SCORE > 0) and (pop < REDDIT_MIN_SCORE):
            continue

        if USE_TIME_WINDOW and published:
            if not in_window(published):
                continue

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
            "popularity": pop,
            "reddit_score": pop,
            "reddit_comments": int(d.get("num_comments") or 0),
            "reddit_upvote_ratio": float(d.get("upvote_ratio") or 0),
            "reddit_subreddit": subreddit,
            "reddit_listing": listing_mode,
            "score": score_item(hits, tier),
            "fetched_at": now_iso()
        })
    return items

def fetch_reddit_json(subreddit: str, source_name: str, tier: str, typ: str):
    """Reddit JSON으로 수집하고 실패 시 RSS로 폴백한다."""
    if not subreddit:
        return []

    # 0) OAuth 우선 시도 (권장 경로)
    if REDDIT_CLIENT_ID and REDDIT_CLIENT_SECRET:
        try:
            data, listing_mode = _fetch_reddit_oauth_listing(subreddit)
            children = (((data or {}).get("data") or {}).get("children") or [])
            oauth_items = _build_reddit_items(children, subreddit, source_name, tier, typ, listing_mode)
            if oauth_items:
                return oauth_items
            log(f"[{source_name}] oauth listing empty -> trying unauth endpoints")
        except Exception as e:
            log(f"[{source_name}] oauth failed: {e} -> trying unauth endpoints")
    else:
        log(f"[{source_name}] oauth disabled (missing REDDIT_CLIENT_ID/REDDIT_CLIENT_SECRET)")

    def _try_json(url: str):
        try:
            return request_get(url, allow_json=True), None
        except requests.HTTPError as e:
            status = getattr(getattr(e, "response", None), "status_code", None)
            return None, status

    # 1) listing JSON ??? ?? ??
    urls = []
    if REDDIT_SORT == "top":
        urls.append(f"https://www.reddit.com/r/{subreddit}/top/.json?limit={REDDIT_LIMIT}&raw_json=1&t={REDDIT_TOP_T}")
        urls.append(f"https://www.reddit.com/r/{subreddit}/top.json?limit={REDDIT_LIMIT}&raw_json=1&t={REDDIT_TOP_T}")
        urls.append(f"https://old.reddit.com/r/{subreddit}/top/.json?limit={REDDIT_LIMIT}&raw_json=1&t={REDDIT_TOP_T}")
        urls.append(f"https://old.reddit.com/r/{subreddit}/top.json?limit={REDDIT_LIMIT}&raw_json=1&t={REDDIT_TOP_T}")
    else:
        urls.append(f"https://www.reddit.com/r/{subreddit}/{REDDIT_SORT}.json?limit={REDDIT_LIMIT}&raw_json=1")
        urls.append(f"https://www.reddit.com/r/{subreddit}/{REDDIT_SORT}/.json?limit={REDDIT_LIMIT}&raw_json=1")
        urls.append(f"https://old.reddit.com/r/{subreddit}/{REDDIT_SORT}.json?limit={REDDIT_LIMIT}&raw_json=1")
        urls.append(f"https://old.reddit.com/r/{subreddit}/{REDDIT_SORT}/.json?limit={REDDIT_LIMIT}&raw_json=1")

    data = None
    listing_mode = f"{REDDIT_SORT}:{REDDIT_TOP_T}" if REDDIT_SORT == "top" else REDDIT_SORT

    for u in urls:
        data, status = _try_json(u)
        if data is not None:
            break
        # 403?? ?? URL ???
        if status == 403:
            log(f"[{source_name}] reddit_json 403 blocked: {u} (trying next...)")
            continue
        # 403 ?? ??? ?? ??
        if status is not None:
            raise requests.HTTPError(f"reddit_json failed status={status} url={u}")

    # 2) ?? 403?? new.json ??
    if data is None:
        fallback_limit = max(REDDIT_LIMIT * 4, 100)
        fb_urls = [
            f"https://www.reddit.com/r/{subreddit}/new.json?limit={fallback_limit}&raw_json=1",
            f"https://old.reddit.com/r/{subreddit}/new.json?limit={fallback_limit}&raw_json=1",
        ]
        fb = None
        status = None
        for u in fb_urls:
            data, status = _try_json(u)
            fb = u
            if data is not None:
                break
        if data is None:
            log(f"[{source_name}] ERROR: reddit fallback new.json failed status={status} url={fb}")
            return []
        listing_mode = "new_fallback_sorted_by_score"

        children = (((data or {}).get("data") or {}).get("children") or [])
        if USE_TIME_WINDOW:
            filtered = []
            for ch in children:
                d = (ch or {}).get("data") or {}
                created_utc = d.get("created_utc")
                if not created_utc:
                    continue
                published = datetime.fromtimestamp(created_utc, tz=timezone.utc).isoformat()
                if in_window(published):
                    filtered.append(ch)
            children = filtered

        children.sort(key=lambda ch: int(((ch or {}).get("data") or {}).get("score") or 0), reverse=True)
        children = children[:REDDIT_LIMIT]
        data = {"data": {"children": children}}

    children = (((data or {}).get("data") or {}).get("children") or [])
    return _build_reddit_items(children, subreddit, source_name, tier, typ, listing_mode)


def fetch_reddit_rss_fallback(rss_url: str, subreddit: str, source_name: str, tier: str, typ: str):
    """JSON API 실패 시 RSS로 대체 수집한다."""
    # RSS에는 점수/댓글 정보가 없어 popularity=0으로 처리
    rss_headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/136.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "en-US,en;q=0.9,ko;q=0.8",
    }
    rss_urls = [rss_url]
    if "www.reddit.com" in rss_url:
        rss_urls.append(rss_url.replace("https://www.reddit.com", "https://old.reddit.com"))
    feed = None
    last_err = None
    for u in rss_urls:
        try:
            feed = parse_rss_from_url(u, headers=rss_headers)
            break
        except Exception as e:
            last_err = e
            continue
    if feed is None:
        log(f"[{source_name}] rss fallback error: {last_err}")
        return []

    entries = getattr(feed, "entries", []) or []
    log(f"[{source_name}] reddit_rss_fallback entries={len(entries)}")
    items = []
    for e in entries:
        title = getattr(e, "title", "") or ""
        link = normalize_url(rss_url, getattr(e, "link", "") or "")
        summary = strip_tags(getattr(e, "summary", "") or "")
        published = getattr(e, "published", "") or getattr(e, "updated", "") or ""
        if not title or not link or not published:
            continue
        if USE_TIME_WINDOW and (not in_window(published)):
            continue

        text = f"{title} {summary}"
        hits = keyword_hits(text)
        if REDDIT_REQUIRE_KEYWORDS and (not hits):
            continue

        items.append({
            "id": make_id(title, link),
            "title": title,
            "url": link,
            "source": source_name,
            "source_tier": tier,
            "type": typ,
            "published_at": published,
            "snippet": clean_snippet(summary),
            "keywords_hit": hits,
            "popularity": 0,
            "reddit_score": 0,
            "reddit_comments": 0,
            "reddit_upvote_ratio": 0.0,
            "reddit_subreddit": subreddit,
            "reddit_listing": "rss_fallback",
            "score": score_item(hits, tier),
            "fetched_at": now_iso()
        })
    return items


# ======================
# Anthropic ?? HTML ??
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
# ?? ??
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
                        # ??? ??? ??? ?? ???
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
                sub = extract_subreddit_from_rss(url)
                reddit_items = fetch_reddit_json(sub, name, tier, typ)
                if not reddit_items:
                    log(f"[{name}] reddit_json empty -> trying rss fallback")
                    reddit_items = fetch_reddit_rss_fallback(url, sub, name, tier, typ)
                items.extend(reddit_items)

            else:
                log(f"[{name}] unknown format={fmt}")

        except Exception as e:
            log(f"[{name}] ERROR: {e}")

    return items

# ======================
# arXiv ??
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
# ?? ??
# ======================

def save_jsonl(items, path=OUT_FILE):
    with open(path, "w", encoding="utf-8") as f:
        for item in items:
            f.write(json.dumps(item, ensure_ascii=False) + "\n")

def main():
    if USE_TIME_WINDOW:
        log(f"[TIME WINDOW] KST {WINDOW_START_LOCAL.strftime('%Y-%m-%d %H:%M')}  ~  {WINDOW_END_LOCAL.strftime('%Y-%m-%d %H:%M')}")
        log(f"[TIME WINDOW] UTC {WINDOW_START_UTC.isoformat()}  ~  {WINDOW_END_UTC.isoformat()}")
        log(f"[TIME WINDOW] mode={WINDOW_MODE_DESC} (state={LAST_RUN_STATE_FILE})")

    all_items = []
    all_items.extend(fetch_sources())
    all_items.extend(fetch_arxiv())

    seen = set()
    unique = []
    for it in all_items:
        if it["id"] not in seen:
            seen.add(it["id"])
            unique.append(it)

    by_score = sorted(unique, key=lambda x: x.get("score", 0), reverse=True)
    by_trend = sorted(unique, key=lambda x: (x.get("popularity", 0), x.get("score", 0)), reverse=True)

    if len(by_score) == 0:
        print("No items collected. Keep existing output files unchanged.")
        if USE_LAST_RUN_WINDOW:
            print(f"Skipped checkpoint update for {LAST_RUN_STATE_FILE} (no data).")
        return

    save_jsonl(by_score, OUT_FILE)
    save_jsonl(by_trend, OUT_TREND_FILE)
    print(f"Saved {len(by_score)} items to {OUT_FILE} (USE_TIME_WINDOW={USE_TIME_WINDOW}, WINDOW_HOURS={WINDOW_HOURS})")
    print(f"Saved {len(by_trend)} items to {OUT_TREND_FILE} (sorted by reddit upvotes)")
    if USE_LAST_RUN_WINDOW:
        save_last_run_utc(datetime.now(timezone.utc))
        print(f"Saved last-run checkpoint to {LAST_RUN_STATE_FILE}")

if __name__ == "__main__":
    main()

