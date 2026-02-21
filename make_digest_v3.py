import argparse
import json
import re
from datetime import datetime, timedelta, timezone
from collections import defaultdict

from dateutil import parser as dtparser
from dateutil import tz

# ======================
# 기본 설정 (필요하면 CLI로 override)
# ======================
EXCLUDE_TITLE_PATTERNS = [
    r"\bguide\b", r"\btutorial\b", r"\bhow to\b", r"\bintroduction\b",
    r"\bdocs?\b", r"\breference\b", r"\bprompt\b", r"\bexamples?\b"
]

DEFAULT_CORE_MIN_SCORE = 5
DEFAULT_PULSE_MIN_SCORE = 3
DEFAULT_CORE_LIMIT = 25
DEFAULT_PULSE_LIMIT = 30

LOCAL_TZ = tz.gettz("Asia/Seoul")   # KST
UTC = timezone.utc


# ======================
# 유틸
# ======================
def parse_dt(s: str):
    if not s:
        return None
    try:
        dt = dtparser.parse(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except Exception:
        return None

def title_is_noise(title: str):
    t = (title or "").lower()
    return any(re.search(p, t) for p in EXCLUDE_TITLE_PATTERNS)

def compute_time_window_local(end_hour: int, end_minute: int, window_hours: int, local_tz=LOCAL_TZ):
    """
    local 기준으로 '가장 최근 마감시각'을 end로 잡고, end-window_hours 를 start로 잡는다.
    """
    now_local = datetime.now(local_tz)
    end_local = now_local.replace(hour=end_hour, minute=end_minute, second=0, microsecond=0)
    if now_local < end_local:
        end_local -= timedelta(days=1)
    start_local = end_local - timedelta(hours=window_hours)
    return start_local, end_local

def to_utc(dt_local):
    return dt_local.astimezone(UTC)

def in_window(dt_utc, start_utc, end_utc):
    # [start, end)
    return (start_utc <= dt_utc) and (dt_utc < end_utc)

def score_key(item):
    dt = item.get("_dt") or datetime(1970, 1, 1, tzinfo=UTC)
    return (int(item.get("score", 0)), dt.timestamp())

def trend_key(item, mode="hybrid"):
    """
    커뮤니티 트렌드 정렬:
    - popularity: upvotes(=popularity) 우선
    - score: 키워드 점수(score) 우선
    - hybrid: popularity -> score -> 최신
    """
    dt = item.get("_dt") or datetime(1970, 1, 1, tzinfo=UTC)
    pop = int(item.get("popularity", 0) or item.get("reddit_score", 0) or 0)
    sc = int(item.get("score", 0) or 0)

    if mode == "popularity":
        return (pop, dt.timestamp())
    if mode == "score":
        return (sc, dt.timestamp())
    # hybrid
    return (pop, sc, dt.timestamp())

def topic_of(item):
    """
    룰 기반 topic 분류 (필요하면 계속 확장 가능)
    """
    text = f"{item.get('title','')} {item.get('snippet','')}".lower()
    hits = " ".join(item.get("keywords_hit", [])).lower()

    def has(*ws):
        return any(w in text or w in hits for w in ws)

    if has("agent", "tool use", "tools", "function calling", "tool calling"):
        return "Agents & Tool Use"
    if has("rag", "retrieval", "vector", "embedding"):
        return "RAG / Retrieval"
    if has("multimodal", "vision", "image", "audio", "speech", "video", "vlm"):
        return "Multimodal"
    if has("reasoning", "chain", "cot", "tree", "deliberation"):
        return "Reasoning"
    if has("alignment", "safety", "policy", "eval", "evaluation", "benchmark", "red team"):
        return "Alignment / Evals"
    if has("context window", "long context", "context length", "200k", "128k"):
        return "Long Context"

    if item.get("type") == "paper":
        return "Papers (General)"
    if item.get("type") == "official":
        return "Official (General)"
    return "Misc"


# ======================
# 로드
# ======================
def load_items(path):
    items = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            it = json.loads(line)
            it["_dt"] = parse_dt(it.get("published_at", ""))
            items.append(it)
    return items


# ======================
# 선택
# ======================
def select_items(items, start_utc, end_utc, core_min_score, pulse_min_score, core_limit, pulse_limit):
    valid = [it for it in items if it.get("_dt") is not None]
    if not valid:
        return [], [], None, None

    core = []
    pulse = []

    for it in valid:
        dt = it["_dt"]
        if not in_window(dt, start_utc, end_utc):
            continue

        if title_is_noise(it.get("title", "")):
            continue

        tier = it.get("source_tier", "")
        score = int(it.get("score", 0) or 0)

        # CORE: S/A (공식/논문)
        if tier in ("S", "A") and score >= core_min_score:
            core.append(it)
            continue

        # PULSE: 커뮤니티(C)
        if tier == "C" and score >= pulse_min_score:
            pulse.append(it)

    core = core[:]
    pulse = pulse[:]
    return core, pulse, start_utc, end_utc


# ======================
# 출력
# ======================
def write_top_jsonl(core, pulse, path):
    with open(path, "w", encoding="utf-8") as f:
        for it in (core + pulse):
            out = {k: v for k, v in it.items() if not k.startswith("_")}
            out["topic"] = topic_of(it)
            f.write(json.dumps(out, ensure_ascii=False) + "\n")

def fmt_dt_kst(dt_utc):
    return dt_utc.astimezone(LOCAL_TZ).strftime("%Y-%m-%d %H:%M")

def fmt_reddit_meta(it):
    pop = int(it.get("popularity", 0) or it.get("reddit_score", 0) or 0)
    cm = it.get("reddit_comments", None)
    ratio = it.get("reddit_upvote_ratio", None)
    sub = it.get("reddit_subreddit", None)

    parts = []
    parts.append(f"▲ {pop}")
    if cm is not None:
        parts.append(f"💬 {int(cm)}")
    if ratio is not None:
        try:
            parts.append(f"✅ {float(ratio):.2f}")
        except Exception:
            pass
    if sub:
        parts.append(f"r/{sub}")
    return " | ".join(parts)

def write_digest_md(core, pulse, start_utc, end_utc, path, pulse_rank="hybrid"):
    # topic별 묶기
    buckets = defaultdict(list)
    for it in core:
        buckets[topic_of(it)].append(it)

    pulse_buckets = defaultdict(list)
    for it in pulse:
        pulse_buckets[topic_of(it)].append(it)

    # 정렬: Core는 score, Pulse는 옵션 기반
    for k in buckets:
        buckets[k].sort(key=score_key, reverse=True)

    for k in pulse_buckets:
        pulse_buckets[k].sort(key=lambda x: trend_key(x, pulse_rank), reverse=True)

    lines = []
    lines.append("# LLM Watchtower Digest\n\n")
    lines.append(f"- Generated (UTC): {datetime.now(UTC).isoformat()}\n")
    lines.append(f"- Window (KST): {fmt_dt_kst(start_utc)}  ~  {fmt_dt_kst(end_utc)}\n")
    lines.append(f"- Window (UTC): {start_utc.isoformat()}  ~  {end_utc.isoformat()}\n")
    lines.append(f"- Pulse ranking: {pulse_rank} (community posts)\n\n")

    lines.append("## Summary\n")
    lines.append(f"- Core items: {len(core)} (S/A tier)\n")
    lines.append(f"- Pulse items: {len(pulse)} (C tier)\n\n")

    # Core
    lines.append("## Core (Official + Papers)\n\n")
    for topic in sorted(buckets.keys()):
        lines.append(f"### {topic}\n")
        for it in buckets[topic]:
            dt_kst = fmt_dt_kst(it["_dt"])
            lines.append(f"- **[{it.get('title','')}]({it.get('url','')})**  \n")
            lines.append(f"  - Source: {it.get('source')} | Tier: {it.get('source_tier')} | Score: {it.get('score')} | KST: {dt_kst}\n")
            if it.get("snippet"):
                lines.append(f"  - Snippet: {it['snippet']}\n")
        lines.append("\n")

    # Pulse
    if pulse:
        lines.append("## Pulse (Community)\n\n")
        for topic in sorted(pulse_buckets.keys()):
            lines.append(f"### {topic}\n")
            for it in pulse_buckets[topic]:
                dt_kst = fmt_dt_kst(it["_dt"])
                lines.append(f"- **[{it.get('title','')}]({it.get('url','')})**  \n")
                lines.append(f"  - Source: {it.get('source')} | Tier: {it.get('source_tier')} | Score: {it.get('score')} | KST: {dt_kst}\n")
                # ✅ Reddit 메타 (upvotes/comments/ratio/subreddit)
                if it.get("popularity") is not None or it.get("reddit_score") is not None:
                    lines.append(f"  - Trend: {fmt_reddit_meta(it)}\n")
                if it.get("snippet"):
                    lines.append(f"  - Snippet: {it['snippet']}\n")
            lines.append("\n")

    with open(path, "w", encoding="utf-8") as f:
        f.write("".join(lines))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", default="items_trending.jsonl")  # ✅ main_v6 트렌드 정렬본 권장
    ap.add_argument("--out_md", default="digest.md")
    ap.add_argument("--out_jsonl", default="top_items.jsonl")

    ap.add_argument("--mode", choices=["daily", "weekly", "custom_hours"], default="daily")
    ap.add_argument("--end_hour", type=int, default=22)
    ap.add_argument("--end_minute", type=int, default=0)
    ap.add_argument("--window_hours", type=int, default=24)

    ap.add_argument("--core_min_score", type=int, default=DEFAULT_CORE_MIN_SCORE)
    ap.add_argument("--pulse_min_score", type=int, default=DEFAULT_PULSE_MIN_SCORE)
    ap.add_argument("--core_limit", type=int, default=DEFAULT_CORE_LIMIT)
    ap.add_argument("--pulse_limit", type=int, default=DEFAULT_PULSE_LIMIT)

    # ✅ 커뮤니티 정렬 방식
    ap.add_argument("--pulse_rank", choices=["hybrid", "popularity", "score"], default="hybrid")

    args = ap.parse_args()

    if args.mode == "daily":
        wh = 24
    elif args.mode == "weekly":
        wh = 24 * 7
    else:
        wh = args.window_hours

    start_local, end_local = compute_time_window_local(args.end_hour, args.end_minute, wh)
    start_utc, end_utc = to_utc(start_local), to_utc(end_local)

    items = load_items(args.input)
    core, pulse, s_utc, e_utc = select_items(
        items, start_utc, end_utc,
        args.core_min_score, args.pulse_min_score,
        args.core_limit, args.pulse_limit
    )

    # ✅ 최종 정렬 (Core=score, Pulse=pulse_rank)
    core.sort(key=score_key, reverse=True)
    pulse.sort(key=lambda x: trend_key(x, args.pulse_rank), reverse=True)

    core = core[:args.core_limit]
    pulse = pulse[:args.pulse_limit]

    write_top_jsonl(core, pulse, args.out_jsonl)
    write_digest_md(core, pulse, s_utc, e_utc, args.out_md, pulse_rank=args.pulse_rank)

    print(f"✅ core={len(core)} pulse={len(pulse)}")
    print(f"🪟 KST window: {start_local.strftime('%Y-%m-%d %H:%M')} ~ {end_local.strftime('%Y-%m-%d %H:%M')}")
    print(f"🔥 pulse_rank={args.pulse_rank} (community ranking)")
    print(f"📝 wrote: {args.out_jsonl}")
    print(f"📝 wrote: {args.out_md}")


if __name__ == "__main__":
    main()
