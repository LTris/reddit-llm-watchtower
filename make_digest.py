import json
import re
from datetime import datetime, timedelta, timezone
from collections import defaultdict, Counter

from dateutil import parser as dtparser
from dateutil import tz

# ======================
# 설정값 (여기만 튜닝하면 됨)
# ======================
INPUT_JSONL = "items.jsonl"

OUT_DIGEST_MD = "digest.md"
OUT_TOP_JSONL = "top_items.jsonl"

# 기간
CORE_DAYS = 7         # 공식/논문은 최근 14일
PULSE_DAYS = 2         # 커뮤니티는 최근 7일

# 점수 컷
CORE_MIN_SCORE = 1     # S/A급의 핵심 아이템 컷
PULSE_MIN_SCORE = 1    # 커뮤니티 보조 컷

# 결과 개수 (너무 길면 지루하니까)
CORE_LIMIT = 25
PULSE_LIMIT = 100

# 제목에서 제외할 패턴 (아카이브/가이드류 과다 수집 방지)
EXCLUDE_TITLE_PATTERNS = [
    r"\bguide\b", r"\btutorial\b", r"\bhow to\b", r"\bintroduction\b",
    r"\bdocs?\b", r"\breference\b", r"\bprompt\b", r"\bexamples?\b"
]

# ======================
# 유틸
# ======================
def parse_dt(s: str):
    if not s:
        return None
    try:
        dt = dtparser.parse(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=tz.UTC)
        return dt.astimezone(tz.UTC)
    except:
        return None

def title_is_noise(title: str):
    t = (title or "").lower()
    return any(re.search(p, t) for p in EXCLUDE_TITLE_PATTERNS)

def topic_of(item):
    """
    아주 단순 룰 기반 topic 분류 (처음엔 이걸로 충분히 잘 돌아감)
    """
    text = f"{item.get('title','')} {item.get('snippet','')}".lower()
    hits = " ".join(item.get("keywords_hit", [])).lower()

    def has(*ws):
        return any(w in text or w in hits for w in ws)

    # Releases / Updates
    if has("release", "released", "launch", "introducing", "update", "new model", "gpt-4", "gpt-5", "claude", "gemini", "llama", "mistral"):
        # 너무 광범위해서 밑 topic이 걸리면 그쪽 우선
        pass

    # 우선순위 높은 것부터
    if has("agent", "tool use", "tools", "function calling", "function-calling"):
        return "Agents & Tool Use"
    if has("rag", "retrieval", "vector", "embedding"):
        return "RAG / Retrieval"
    if has("multimodal", "vision", "image", "audio", "speech", "video"):
        return "Multimodal"
    if has("reasoning", "chain", "cot", "tree", "deliberation"):
        return "Reasoning"
    if has("alignment", "safety", "policy", "eval", "evaluation", "benchmark", "red team", "red-teaming"):
        return "Alignment / Evals"
    if has("context window", "long context", "context", "200k", "128k"):
        return "Long Context"
    if item.get("type") == "paper":
        return "Papers (General)"
    if item.get("type") == "official":
        return "Official (General)"
    return "Misc"

def sort_key(item):
    # score desc, date desc
    dt = item.get("_dt") or datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (item.get("score", 0), dt.timestamp())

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
# 필터 & 선택
# ======================
def select_items(items):
    valid = [it for it in items if it.get("_dt") is not None]
    if not valid:
        return [], []

    end = max(it["_dt"] for it in valid)
    core_cut = end - timedelta(days=CORE_DAYS)
    pulse_cut = end - timedelta(days=PULSE_DAYS)

    core = []
    pulse = []

    for it in valid:
        tier = it.get("source_tier", "")
        score = it.get("score", 0)
        dt = it["_dt"]

        # 제목 노이즈 제거(특히 openai_blog 과다수집 방지)
        if title_is_noise(it.get("title", "")):
            continue

        # CORE: S/A + 최근 + 점수 컷
        if tier in ("S", "A") and dt >= core_cut and score >= CORE_MIN_SCORE:
            core.append(it)
            continue

        # PULSE: C(커뮤니티) + 더 짧은 기간 + 점수 컷
        if tier == "C" and dt >= pulse_cut and score >= PULSE_MIN_SCORE:
            pulse.append(it)

    # 정렬 후 상위만
    core.sort(key=sort_key, reverse=True)
    pulse.sort(key=sort_key, reverse=True)

    core = core[:CORE_LIMIT]
    pulse = pulse[:PULSE_LIMIT]

    return core, pulse, end

# ======================
# 출력
# ======================
def write_top_jsonl(core, pulse, path):
    with open(path, "w", encoding="utf-8") as f:
        for it in (core + pulse):
            # 내부필드 제거
            out = {k: v for k, v in it.items() if not k.startswith("_")}
            out["topic"] = topic_of(it)
            f.write(json.dumps(out, ensure_ascii=False) + "\n")

def write_digest_md(core, pulse, end_dt, path):
    # topic별 묶기
    buckets = defaultdict(list)
    for it in core:
        buckets[topic_of(it)].append(it)

    pulse_buckets = defaultdict(list)
    for it in pulse:
        pulse_buckets[topic_of(it)].append(it)

    # digest 작성
    lines = []
    lines.append("# LLM Watchtower Digest\n")
    lines.append(f"- Generated (UTC): {datetime.now(timezone.utc).isoformat()}\n")
    lines.append(f"- Window: CORE last {CORE_DAYS} days / PULSE last {PULSE_DAYS} days\n")
    lines.append(f"- Reference end (UTC): {end_dt.isoformat()}\n\n")

    lines.append("## Summary\n")
    lines.append(f"- Core items: {len(core)} (S/A tier, score ≥ {CORE_MIN_SCORE})\n")
    lines.append(f"- Pulse items: {len(pulse)} (Community tier, score ≥ {PULSE_MIN_SCORE})\n\n")

    # Core sections
    lines.append("## Core (Official + Papers)\n\n")
    for topic in sorted(buckets.keys()):
        lines.append(f"### {topic}\n")
        for it in buckets[topic]:
            dt = it["_dt"].strftime("%Y-%m-%d")
            lines.append(f"- **[{it['title']}]({it['url']})**  \n")
            lines.append(f"  - Source: {it['source']} | Tier: {it['source_tier']} | Score: {it['score']} | Date: {dt}\n")
            if it.get("snippet"):
                lines.append(f"  - Snippet: {it['snippet']}\n")
        lines.append("\n")

    # Pulse sections
    if pulse:
        lines.append("## Pulse (Community)\n\n")
        for topic in sorted(pulse_buckets.keys()):
            lines.append(f"### {topic}\n")
            for it in pulse_buckets[topic]:
                dt = it["_dt"].strftime("%Y-%m-%d")
                lines.append(f"- **[{it['title']}]({it['url']})**  \n")
                lines.append(f"  - Source: {it['source']} | Tier: {it['source_tier']} | Score: {it['score']} | Date: {dt}\n")
                if it.get("snippet"):
                    lines.append(f"  - Snippet: {it['snippet']}\n")
            lines.append("\n")

    with open(path, "w", encoding="utf-8") as f:
        f.write("".join(lines))

def main():
    items = load_items(INPUT_JSONL)
    core, pulse, end_dt = select_items(items)

    write_top_jsonl(core, pulse, OUT_TOP_JSONL)
    write_digest_md(core, pulse, end_dt, OUT_DIGEST_MD)

    print(f"✅ core={len(core)} pulse={len(pulse)}")
    print(f"📝 wrote: {OUT_TOP_JSONL}")
    print(f"📝 wrote: {OUT_DIGEST_MD}")

if __name__ == "__main__":
    main()
