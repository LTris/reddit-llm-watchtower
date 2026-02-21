import argparse
import base64
import json
import os
import re
import subprocess
import sys
import textwrap
from datetime import datetime, timedelta, timezone
from html import escape as html_escape
from html import unescape as html_unescape
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import requests

USER_AGENT = "script:llm-watchtower:dc-digest (by u/one_flow_to_bit"
HEADERS = {"User-Agent": USER_AGENT, "Accept": "application/json"}
KST = timezone(timedelta(hours=9))


def html_escape_text(s: str) -> str:
    # For plain text nodes, avoid numeric entities like &#x27; that can be filtered by DC.
    # Escape only the minimum required HTML chars.
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def obfuscate_url_for_dc(url: str) -> str:
    """
    DC filter frequently blocks specific substrings even inside URLs (e.g. 'ziz', 'i.ibb.co').
    This returns a copy-friendly obfuscated URL string that avoids common blocks.
    """
    u = (url or "").strip()
    if not u:
        return u

    # Common URL obfuscation patterns
    u = u.replace("https://", "hxxps://").replace("http://", "hxxp://")

    # Break known blocked tokens we've seen in practice
    # Note: keep it reversible for humans.
    token_rules = {
        "ziz": "zi[여기삭제]z",
        "i.ibb.co": "i[dot]ibb[dot]co",
        "ibb.co": "ibb[dot]co",
        "imgbb.com": "imgbb[dot]com",
        "discord.gg": "discord[dot]gg",
        "discord.com": "discord[dot]com",
    }
    for bad, repl in token_rules.items():
        u = re.sub(re.escape(bad), repl, u, flags=re.IGNORECASE)

    # Break remaining dots in domains/paths to reduce domain-based filtering.
    u = u.replace(".", "[dot]")
    return u


def load_dotenv(dotenv_path: Path) -> None:
    if not dotenv_path.exists():
        return
    for raw in dotenv_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip().lstrip("\ufeff")
        val = val.strip().strip('"').strip("'")
        if key and (key not in os.environ or not os.environ.get(key)):
            os.environ[key] = val


def run_main_v6(script_path: Path) -> None:
    subprocess.run([sys.executable, str(script_path)], check=True)


def load_jsonl(path: Path) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                items.append(json.loads(line))
    return items


def is_reddit_item(item: Dict[str, Any]) -> bool:
    src = str(item.get("source", ""))
    url = str(item.get("url", ""))
    return src.startswith("reddit_") or "reddit.com/r/" in url


def to_reddit_json_url(post_url: str) -> str:
    base = post_url.split("?")[0].rstrip("/")
    if not base.endswith(".json"):
        base += ".json"
    return base + "?raw_json=1&sort=top"


def clean_text(s: str) -> str:
    s = (s or "").replace("\r", " ").replace("\n", " ")
    return re.sub(r"\s+", " ", s).strip()


def parse_published_at_to_local(s: str) -> Optional[datetime]:
    s = clean_text(s)
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(KST)
    except Exception:
        return None


def trim_lines(text: str, max_lines: int = 5) -> str:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    return "\n".join(lines[:max_lines])


def format_summary_lines(text: str, max_lines: Optional[int] = None, max_chars_per_line: int = 64) -> str:
    raw = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not raw:
        return ""

    # Recover bullet boundaries when model output comes in a single line like "- a - b - c".
    raw = re.sub(r"(?<!\n)\s+-\s+(?=\S)", "\n- ", raw) if raw.lstrip().startswith("-") else raw
    raw_lines = [re.sub(r"\s+", " ", ln).strip() for ln in raw.splitlines() if ln.strip()]

    wrapper = textwrap.TextWrapper(
        width=max_chars_per_line,
        break_long_words=False,
        break_on_hyphens=False,
    )
    if raw_lines and any(ln.startswith("-") for ln in raw_lines):
        bullets: List[str] = []
        for ln in raw_lines:
            if ln.startswith("-"):
                body = re.sub(r"^-\s*", "", ln).strip()
                if body:
                    bullets.append(f"- {body}")
            elif bullets:
                bullets[-1] = f"{bullets[-1]} {ln}"
            else:
                bullets.append(f"- {ln}")
        if max_lines is not None:
            bullets = bullets[:max_lines]
        return "\n".join(bullets)

    one_line = clean_text(raw)
    wrapped = wrapper.wrap(one_line) or [one_line]
    if max_lines is not None:
        wrapped = wrapped[:max_lines]
    return "\n".join(wrapped)


def fallback_gpt_thought_one_line(title_ko: str, comment_mood_ko: str) -> str:
    t = clean_text(title_ko)
    m = clean_text(comment_mood_ko)
    return f"핵심 쟁점은 '{t}'이며, 여론은 '{m[:40]}' 흐름으로 보입니다."


def pick_korean_font(size: int):
    from PIL import ImageFont

    candidates = [
        "C:/Windows/Fonts/malgun.ttf",
        "C:/Windows/Fonts/malgunbd.ttf",
        "C:/Windows/Fonts/gulim.ttc",
        "C:/Windows/Fonts/arial.ttf",
    ]
    for fp in candidates:
        if Path(fp).exists():
            try:
                return ImageFont.truetype(fp, size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def fetch_reddit_post_and_comments(post_url: str, timeout: int = 20) -> Tuple[Dict[str, Any], List[str]]:
    r = requests.get(to_reddit_json_url(post_url), headers=HEADERS, timeout=timeout)
    r.raise_for_status()
    data = r.json()

    if not isinstance(data, list) or len(data) < 2:
        raise ValueError("Unexpected Reddit JSON shape")

    post_children = ((data[0] or {}).get("data") or {}).get("children", [])
    if not post_children:
        raise ValueError("No post data")

    post = (post_children[0] or {}).get("data") or {}

    comments: List[str] = []
    comment_nodes = ((data[1] or {}).get("data") or {}).get("children", [])
    for node in comment_nodes:
        if (node or {}).get("kind") != "t1":
            continue
        d = (node or {}).get("data") or {}
        body = clean_text(d.get("body", ""))
        if body and body.lower() not in ("[deleted]", "[removed]"):
            comments.append(body)

    return post, comments


def fallback_post_summary_ko(title: str, selftext: str) -> str:
    t = clean_text(title)
    b = clean_text(selftext)
    if not b:
        return trim_lines(f"- 핵심 주제: {t}\n- 본문 텍스트가 짧아 제목 중심으로 요약됨\n- 세부 맥락은 원문 링크 확인 필요")
    short = textwrap.shorten(b, width=380, placeholder="...")
    return trim_lines(f"- 핵심 주제: {t}\n- 본문 요약: {short}\n- 자세한 내용은 원문 링크 참고")


def fallback_comment_mood_ko(comments: List[str]) -> str:
    if not comments:
        return "- 댓글이 거의 없어 분위기 분석이 어렵습니다."

    pos_kw = ["good", "great", "love", "nice", "amazing", "helpful", "wow"]
    neg_kw = ["bad", "worse", "hate", "wrong", "fake", "terrible", "issue", "problem"]

    pos = 0
    neg = 0
    for c in comments[:50]:
        lc = c.lower()
        if any(k in lc for k in pos_kw):
            pos += 1
        if any(k in lc for k in neg_kw):
            neg += 1

    mood = "혼합"
    if pos > neg:
        mood = "긍정 우세"
    elif neg > pos:
        mood = "비판 우세"

    return trim_lines(
        f"- 전체 분위기: {mood}\n"
        f"- 반응 표본: 상위 댓글 {min(len(comments), 50)}개\n"
        f"- 긍정 키워드 반응: {pos}건\n"
        f"- 부정 키워드 반응: {neg}건"
    )


def summarize_with_gpt(
    title: str, selftext: str, comments: List[str], model: str
) -> Optional[Tuple[str, str, str, str]]:
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        return None

    try:
        from openai import OpenAI
    except Exception:
        return None

    comments_block = "\n".join([f"- {clean_text(c)}" for c in comments[:25]])
    system_prompt = (
        "너는 한국어 커뮤니티 요약 에디터야. "
        "반드시 JSON만 출력하고, 말투는 밝고 쾌활한 친구 말투(반말)로 써. "
        "문장 끝은 자연스럽게 '~야', '~래', '~라고 해!' 같은 느낌을 섞어. "
        "출력은 줄바꿈이 자연스럽게 되게 하고, 숫자/버전(예: 5.2, 4.1)은 중간에 줄바꿈/쪼개지지 않게 써."
    )
    user_prompt = (
        "다음 Reddit 게시물을 한국어로 요약해라.\n"
        "요구사항:\n"
        "1) title_ko: 제목 한국어 번역\n"
        "2) post_summary_ko: 본문 내용 요약(여러 줄, 각 줄은 '- '로 시작하는 불릿 3~8개)\n"
        "3) comment_mood_ko: 댓글 분위기 요약(여러 줄, 각 줄은 '- '로 시작하는 불릿 3~8개)\n"
        "4) gpt_thought_one_line: GPT의 1줄 생각(한 줄)\n"
        "5) 말투는 밝고 쾌활한 친구 말투(반말)\n"
        "6) 과장/추측 금지\n\n"
        f"제목:\n{title}\n\n"
        f"본문:\n{selftext or '(본문 없음)'}\n\n"
        f"댓글:\n{comments_block or '(댓글 없음)'}"
    )

    client = OpenAI(api_key=api_key)
    models_to_try = []
    for m in [model, "gpt-4.1-mini"]:
        mm = (m or "").strip()
        if mm and mm not in models_to_try:
            models_to_try.append(mm)

    obj = None
    for m in models_to_try:
        try:
            resp = client.chat.completions.create(
                model=m,
                temperature=0.4,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                response_format={"type": "json_object"},
            )
            obj = json.loads(resp.choices[0].message.content or "{}")
            break
        except Exception:
            continue
    if obj is None:
        return None

    title_ko = clean_text(str(obj.get("title_ko", "")).strip()) or title
    post_summary = format_summary_lines(str(obj.get("post_summary_ko", "")).strip(), None)
    comment_mood = format_summary_lines(str(obj.get("comment_mood_ko", "")).strip(), None)
    gpt_thought_one_line = clean_text(str(obj.get("gpt_thought_one_line", "")).strip())

    if not post_summary:
        post_summary = format_summary_lines(fallback_post_summary_ko(title, selftext), None)
    if not comment_mood:
        comment_mood = format_summary_lines(fallback_comment_mood_ko(comments), None)
    if not gpt_thought_one_line:
        gpt_thought_one_line = fallback_gpt_thought_one_line(title_ko, comment_mood)

    return title_ko, post_summary, comment_mood, gpt_thought_one_line


def sort_key_by_upvotes(item: Dict[str, Any]) -> Tuple[int, int]:
    up = int(item.get("popularity") or item.get("reddit_score") or 0)
    sc = int(item.get("score") or 0)
    return (up, sc)


def _norm_title(s: str) -> str:
    s = clean_text(s).lower()
    s = re.sub(r"[^a-z0-9가-힣 ]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _norm_url(u: str) -> str:
    return clean_text(u).lower().split("?")[0].rstrip("/")


def dedupe_reddit_items_heuristic(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    seen_urls: Set[str] = set()
    seen_titles: Set[str] = set()
    out: List[Dict[str, Any]] = []
    for it in items:
        nu = _norm_url(str(it.get("url", "")))
        nt = _norm_title(str(it.get("title", "")))
        if nu and nu in seen_urls:
            continue
        if nt and nt in seen_titles:
            continue
        if nu:
            seen_urls.add(nu)
        if nt:
            seen_titles.add(nt)
        out.append(it)
    return out


def dedupe_reddit_items_with_gpt(items: List[Dict[str, Any]], model: str) -> Optional[List[Dict[str, Any]]]:
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        return None

    try:
        from openai import OpenAI
    except Exception:
        return None

    compact = []
    for idx, it in enumerate(items, start=1):
        compact.append(
            {
                "id": idx,
                "title": clean_text(str(it.get("title", ""))),
                "url": clean_text(str(it.get("url", ""))),
                "source": clean_text(str(it.get("source", ""))),
                "upvotes": int(it.get("popularity") or it.get("reddit_score") or 0),
                "snippet": clean_text(str(it.get("snippet", "")))[:180],
            }
        )

    prompt = (
        "다음 Reddit 항목 목록에서 중복/동일 이슈를 제거해라. "
        "동일 URL, 매우 유사한 제목, 사실상 같은 포스트(크로스포스트 포함)는 하나만 남긴다. "
        "남길 기준은 upvotes가 높은 항목 우선이다. "
        "반드시 JSON만 출력: {\"keep_ids\":[정수...]}."
    )

    try:
        client = OpenAI(api_key=api_key)
        resp = client.chat.completions.create(
            model=model,
            temperature=0,
            messages=[
                {"role": "system", "content": "너는 중복 제거기다. JSON만 반환한다."},
                {"role": "user", "content": prompt + "\n\n" + json.dumps(compact, ensure_ascii=False)},
            ],
            response_format={"type": "json_object"},
        )
        obj = json.loads(resp.choices[0].message.content or "{}")
        keep_ids = obj.get("keep_ids")
        if not isinstance(keep_ids, list):
            return None
        keep_set = {int(x) for x in keep_ids if str(x).isdigit()}
        out = [it for idx, it in enumerate(items, start=1) if idx in keep_set]
        return out or None
    except Exception:
        return None


def _is_image_url(url: str) -> bool:
    u = url.lower()
    return u.endswith(".jpg") or u.endswith(".jpeg") or u.endswith(".png") or u.endswith(".webp")


def extract_reddit_preview_image_url(post: Dict[str, Any]) -> Optional[str]:
    direct = clean_text(str(post.get("url_overridden_by_dest") or ""))
    hint = clean_text(str(post.get("post_hint") or ""))
    if direct and (_is_image_url(direct) or hint == "image"):
        return direct

    preview = post.get("preview") or {}
    images = preview.get("images") or []
    if images:
        source = (images[0] or {}).get("source") or {}
        u = clean_text(str(source.get("url") or ""))
        if u:
            return html_unescape(u)
    return None


def download_image(url: str, out_path: Path, timeout: int = 20) -> bool:
    if not url:
        return False
    try:
        r = requests.get(url, headers=HEADERS, timeout=timeout)
        r.raise_for_status()
        ctype = (r.headers.get("Content-Type") or "").lower()
        if "image" not in ctype and not _is_image_url(url):
            return False
        out_path.write_bytes(r.content)
        return True
    except Exception:
        return False


def _is_valid_image_file(path: Path, min_bytes: int = 8_000) -> bool:
    try:
        return path.exists() and path.is_file() and path.stat().st_size >= min_bytes
    except Exception:
        return False


def upload_image_to_imgbb(image_path: Path, api_key: str, timeout: int = 40) -> Optional[str]:
    if not api_key or not image_path.exists():
        return None
    try:
        b64 = base64.b64encode(image_path.read_bytes()).decode("ascii")
        r = requests.post(
            "https://api.imgbb.com/1/upload",
            data={"key": api_key, "image": b64, "name": image_path.stem},
            timeout=timeout,
        )
        r.raise_for_status()
        obj = r.json()
        return (((obj or {}).get("data") or {}).get("url")) or None
    except Exception:
        return None


def capture_reddit_post_screenshot(
    post_url: str,
    out_path: Path,
    viewport_width: int = 760,
    viewport_height: int = 1800,
    wait_ms: int = 2500,
    max_capture_height: int = 1500,
) -> bool:
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        return False

    out_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(
                viewport={"width": viewport_width, "height": viewport_height},
                locale="en-US",
                user_agent=USER_AGENT,
            )
            page = context.new_page()
            page.goto(post_url, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(wait_ms)

            # Reddit anti-bot / network-security block page guard.
            # If this is detected, fail fast so caller can fallback to preview download.
            try:
                body_text = (page.locator("body").inner_text(timeout=5000) or "").lower()
                blocked_markers = [
                    "you've been blocked by network security",
                    "you have been blocked by network security",
                    "you've been blocked",
                    "file a ticket below",
                ]
                if any(marker in body_text for marker in blocked_markers):
                    context.close()
                    browser.close()
                    return False
            except Exception:
                pass

            try:
                page.add_style_tag(
                    content="""
                    [data-testid='left-sidebar-container'],
                    [data-testid='right-sidebar-container'],
                    [slot='left-sidebar'],
                    [slot='right-sidebar'],
                    nav[aria-label='Primary'] { display:none !important; }
                    """
                )
            except Exception:
                pass

            for sel in [
                "button:has-text('Accept all')",
                "button:has-text('Accept')",
                "button[aria-label='Close']",
                "button:has-text('Continue')",
            ]:
                try:
                    loc = page.locator(sel)
                    if loc.count() > 0:
                        loc.first.click(timeout=700)
                except Exception:
                    pass

            captured = False
            # Prefer element screenshots (more stable than bounding boxes).
            for sel in [
                "shreddit-post",
                "article[data-testid='post-container']",
                "div[data-testid='post-container']",
                "article",
                "main",
            ]:
                try:
                    loc = page.locator(sel)
                    if loc.count() > 0:
                        try:
                            loc.first.wait_for(state="visible", timeout=5000)
                        except Exception:
                            pass
                        loc.first.screenshot(path=str(out_path), timeout=60000)
                        if _is_valid_image_file(out_path):
                            captured = True
                            break
                except Exception:
                    pass

            if not captured:
                try:
                    page.screenshot(path=str(out_path), full_page=False, timeout=60000)
                except Exception:
                    pass

            context.close()
            browser.close()
        return _is_valid_image_file(out_path)
    except Exception:
        return False


def make_summary_image(path: Path, title_ko: str, title_en: str, post_summary: str, comment_mood: str) -> bool:
    try:
        from PIL import Image, ImageDraw
    except Exception:
        return False

    img = Image.new("RGB", (1080, 1350), "white")
    draw = ImageDraw.Draw(img)
    font = pick_korean_font(size=26)

    y = 40
    margin = 40
    max_chars = 42

    sections = [
        "[Reddit 요약 이미지]",
        "",
        f"제목: {clean_text(title_ko)} ({clean_text(title_en)})",
        "",
        "본문 요약:",
        post_summary,
        "",
        "댓글 분위기:",
        comment_mood,
    ]

    for block in sections:
        if block == "":
            y += 16
            continue
        wrapped: List[str] = []
        for ln in block.splitlines():
            wrapped.extend(textwrap.wrap(ln, width=max_chars) or [""])
        for ln in wrapped:
            draw.text((margin, y), ln, fill="black", font=font)
            y += 44
            if y > 1290:
                break
        if y > 1290:
            break

    img.save(path)
    return True


def make_placeholder_image(path: Path, title_ko: str, title_en: str, post_url: str) -> bool:
    try:
        from PIL import Image, ImageDraw
    except Exception:
        return False

    img = Image.new("RGB", (1080, 720), "white")
    draw = ImageDraw.Draw(img)
    font = pick_korean_font(size=28)

    y = 40
    margin = 40
    max_chars = 48
    blocks = [
        "[Reddit 캡처 실패]",
        "",
        f"제목: {clean_text(title_ko)} ({clean_text(title_en)})",
        "",
        "사유: 접근 차단/네트워크 보안/일시 오류일 수 있어.",
        "",
        "원문 URL:",
        clean_text(post_url),
    ]
    for block in blocks:
        if block == "":
            y += 18
            continue
        for ln in textwrap.wrap(block, width=max_chars) or [block]:
            draw.text((margin, y), ln, fill="black", font=font)
            y += 48
            if y > 680:
                break
        if y > 680:
            break

    img.save(path)
    return True


def render_post_html(item: Dict[str, Any]) -> str:
    title_en = clean_text(item["title"])
    title_ko = clean_text(item.get("title_ko") or title_en)
    url = html_escape(item["url"])
    image_src = html_escape(item.get("image_url_for_post") or "")
    post_summary = html_escape_text(item["post_summary_ko"]).replace("\n", "<br>")
    comment_summary = html_escape_text(item["comment_mood_ko"]).replace("\n", "<br>")
    gpt_thought = html_escape_text(item.get("gpt_thought_one_line", ""))

    # Some DC write endpoints may escape <img> tags; keep rank pages as-is (img tag) for local viewing.
    image_part = (
        f"<p>본문이미지:<br><img src=\"{image_src}\" alt=\"rank image\" style=\"max-width:100%;height:auto;\"></p>"
        if image_src
        else "<p>본문이미지: (사용 가능한 공개 이미지 URL 없음)</p>"
    )
    return (
        "<html><body>"
        + image_part
        + f"<p style=\"font-size:22px;\"><b>제목: {html_escape_text(title_ko)} ({html_escape_text(title_en)})</b></p>"
        + f"<p>업보트: {item.get('score', 0)}</p>"
        + f"<p>댓글: {item.get('num_comments', 0)}</p>"
        + f"<p>원문링크: <a href=\"{url}\">{url}</a></p>"
        + f"<p><b>본문요약</b><br>{post_summary}</p>"
        + f"<p><b>댓글요약</b><br>{comment_summary}</p>"
        + f"<p><b>GPT의 1줄 생각</b><br>{gpt_thought}</p>"
        + "</body></html>"
    )


def render_all_html(
    items: List[Dict[str, Any]],
    image_key: str = "image_rel",
    doc_today_label: Optional[str] = None,
    extracted_range_label: Optional[str] = None,
    include_original_links: bool = True,
    wrap_document: bool = True,
    image_render: str = "img",  # img|link|text|none
) -> str:
    today_label = doc_today_label or datetime.now().strftime("%Y-%m-%d")
    parts: List[str] = []
    if wrap_document:
        parts.append("<html><body>")
    parts.extend(
        [
            "<p style=\"font-size:26px;\"><b>이 글은 GPT로 요약하고 작성되었음을 미리 알립니다</b></p>",
            f"<p style=\"font-size:22px;\"><b>[{html_escape_text(today_label)} REDDIT 커뮤니티 트렌드 요약]</b></p>",
        ]
    )
    if extracted_range_label:
        parts.append(f"<p>추출범위: {html_escape_text(extracted_range_label)}</p>")
    for idx, item in enumerate(items, start=1):
        title_en = clean_text(item["title"])
        title_ko = clean_text(item.get("title_ko") or title_en)
        url = html_escape(item["url"])
        image_rel = html_escape(item.get(image_key) or "")
        post_summary = html_escape_text(item["post_summary_ko"]).replace("\n", "<br>")
        comment_summary = html_escape_text(item["comment_mood_ko"]).replace("\n", "<br>")
        gpt_thought = html_escape_text(item.get("gpt_thought_one_line", ""))

        parts.append(f"<p>{idx}위</p>")
        if image_render == "none":
            parts.append("<p>본문이미지: (생략)</p>")
        elif image_render == "text":
            # Marker should be based on the image key used for posting (e.g. local screenshot path),
            # not image_source_url.
            if str(item.get(image_key, "")).strip():
                parts.append("<p>본문이미지:</p>")
                parts.append("<p>[[[IMAGE_HERE]]]</p>")
            else:
                parts.append("<p>본문이미지: (없음)</p>")
        elif image_render == "link":
            if image_rel:
                parts.append(f"<p>본문이미지: <a href=\"{image_rel}\">이미지 링크</a></p>")
            else:
                parts.append("<p>본문이미지: (없음)</p>")
        else:
            if image_rel:
                parts.append(
                    f"<p>본문이미지:<br><img src=\"{image_rel}\" alt=\"rank image\" style=\"max-width:100%;height:auto;\"></p>"
                )
            else:
                parts.append("<p>본문이미지: (없음)</p>")
        parts.append(f"<p style=\"font-size:22px;\"><b>제목: {html_escape_text(title_ko)} ({html_escape_text(title_en)})</b></p>")
        parts.append(f"<p>업보트: {item.get('score', 0)}</p>")
        parts.append(f"<p>댓글: {item.get('num_comments', 0)}</p>")
        if include_original_links:
            parts.append(f"<p>원문링크: <a href=\"{url}\">{url}</a></p>")
        else:
            # Keep direct original links (manual final review handles filter concerns).
            parts.append(f"<p>원문링크: <a href=\"{url}\">{url}</a></p>")
        parts.append(f"<p><b>본문요약</b><br>{post_summary}</p>")
        parts.append(f"<br><p><b>댓글요약</b><br>{comment_summary}</p>")
        parts.append(f"<br><p><b>GPT의 1줄 생각</b><br>{gpt_thought}</p>")
        parts.append("<p><br></p>")

    parts.append(f"<br><br><p><b>{today_label} 레딧 커뮤니티 트렌드 끝!</b></p>")
    if wrap_document:
        parts.append("</body></html>")
    return "".join(parts)


def main() -> None:
    def progress(message: str) -> None:
        print(f"[progress] {message}", file=sys.stderr, flush=True)

    parser = argparse.ArgumentParser(description="Build DC HTML digest from items_trending.jsonl")
    parser.add_argument("--input", default="items_trending.jsonl")
    parser.add_argument("--output-dir", default="dc_digest_output")
    parser.add_argument("--max-items", type=int, default=15)
    parser.add_argument("--run-main-v6", action="store_true")
    parser.add_argument("--main-script", default="main_v6.py")
    parser.add_argument("--model", default=os.getenv("OPENAI_MODEL", "gpt-5.2"))
    parser.add_argument("--dedupe-mode", choices=["gpt", "heuristic", "off"], default="gpt")
    parser.add_argument("--dedupe-pool", type=int, default=80)
    parser.add_argument("--image-mode", choices=["auto", "screenshot", "preview", "summary"], default="auto")
    parser.add_argument(
        "--auto-summary-fallback",
        action="store_true",
        help="In auto image mode, allow generating a summary image when screenshot/preview fail (default: off).",
    )
    parser.add_argument(
        "--placeholder-image-on-fail",
        action="store_true",
        help="Create a small placeholder image when screenshot/preview fail (default: on).",
    )
    parser.add_argument("--screenshot-width", type=int, default=760)
    parser.add_argument("--screenshot-height", type=int, default=1800)
    parser.add_argument("--screenshot-max-capture-height", type=int, default=1500)
    parser.add_argument("--upload-images", action="store_true")
    args = parser.parse_args()
    if not getattr(args, "placeholder_image_on_fail", False):
        # Keep backward-compatible default: on
        args.placeholder_image_on_fail = True

    root = Path.cwd()
    load_dotenv(root / ".env")
    imgbb_api_key = os.getenv("IMGBB_API_KEY", "")

    if args.run_main_v6:
        run_main_v6(root / args.main_script)

    input_path = root / args.input
    out_dir = root / args.output_dir
    images_dir = out_dir / "images"
    posts_dir = out_dir / "posts"
    out_dir.mkdir(parents=True, exist_ok=True)
    images_dir.mkdir(parents=True, exist_ok=True)
    posts_dir.mkdir(parents=True, exist_ok=True)

    items = load_jsonl(input_path)
    reddit_items = [it for it in items if is_reddit_item(it)]
    reddit_sorted = sorted(reddit_items, key=sort_key_by_upvotes, reverse=True)
    dedupe_pool = reddit_sorted[: max(1, args.dedupe_pool)]

    if args.dedupe_mode == "off":
        deduped = dedupe_pool
    elif args.dedupe_mode == "heuristic":
        deduped = dedupe_reddit_items_heuristic(dedupe_pool)
    else:
        gpt_deduped = dedupe_reddit_items_with_gpt(dedupe_pool, model=args.model)
        deduped = gpt_deduped if gpt_deduped is not None else dedupe_reddit_items_heuristic(dedupe_pool)

    selected = deduped[: args.max_items]
    total = len(selected)
    progress(
        f"작업 시작: 대상 {total}건, image_mode={args.image_mode}, dedupe_mode={args.dedupe_mode}, model={args.model}"
    )
    now_local = datetime.now(KST)
    today_label = now_local.strftime("%Y-%m-%d")

    results: List[Dict[str, Any]] = []
    for idx, it in enumerate(selected, start=1):
        title_en = clean_text(str(it.get("title", "")))
        url = str(it.get("url", ""))
        progress(f"RANK {idx}/{total} 작성중... 제목: {title_en[:80]}")

        progress(f"RANK {idx}: Reddit 본문/댓글 수집중")
        post, comments = fetch_reddit_post_and_comments(url)
        selftext = clean_text(str(post.get("selftext", "")))

        progress(f"RANK {idx}: GPT 요약 생성중")
        gpt_out = summarize_with_gpt(title=title_en, selftext=selftext, comments=comments, model=args.model)
        if gpt_out is None:
            title_ko = title_en
            post_summary = format_summary_lines(fallback_post_summary_ko(title_en, selftext), None)
            comment_mood = format_summary_lines(fallback_comment_mood_ko(comments), None)
            gpt_thought_one_line = fallback_gpt_thought_one_line(title_ko, comment_mood)
            used_model = "fallback"
        else:
            title_ko, post_summary, comment_mood, gpt_thought_one_line = gpt_out
            used_model = args.model

        rank_id = f"rank_{idx:02d}"
        img_name = f"{rank_id}.png"
        img_path = images_dir / img_name

        preview_url = extract_reddit_preview_image_url(post)
        image_ok = False
        image_type = "none"

        if args.image_mode in ("auto", "screenshot"):
            progress(f"RANK {idx}: 스크린샷 캡처 시도")
            image_ok = capture_reddit_post_screenshot(
                url,
                img_path,
                viewport_width=args.screenshot_width,
                viewport_height=args.screenshot_height,
                max_capture_height=args.screenshot_max_capture_height,
            )
            if image_ok:
                image_type = "reddit_screenshot"
                progress(f"RANK {idx}: 스크린샷 캡처 성공")
            else:
                progress(f"RANK {idx}: 스크린샷 캡처 실패")

        if (not image_ok) and args.image_mode in ("auto", "preview", "screenshot"):
            if preview_url:
                progress(f"RANK {idx}: preview 이미지 다운로드 시도")
                image_ok = download_image(preview_url, img_path)
                if image_ok:
                    image_type = "reddit_preview"
                    progress(f"RANK {idx}: preview 이미지 다운로드 성공")
                else:
                    progress(f"RANK {idx}: preview 이미지 다운로드 실패")

        # Summary image: only when explicitly requested, or when auto fallback is enabled.
        if not image_ok:
            allow_summary = args.image_mode == "summary" or (args.image_mode == "auto" and args.auto_summary_fallback)
            if allow_summary:
                progress(f"RANK {idx}: summary 이미지 생성 시도")
                image_ok = make_summary_image(img_path, title_ko, title_en, post_summary, comment_mood)
                if image_ok:
                    image_type = "summary"
                    progress(f"RANK {idx}: summary 이미지 생성 성공")
                else:
                    progress(f"RANK {idx}: summary 이미지 생성 실패")

        if not image_ok and args.placeholder_image_on_fail:
            progress(f"RANK {idx}: placeholder 이미지 생성 시도")
            image_ok = make_placeholder_image(img_path, title_ko, title_en, url)
            if image_ok:
                image_type = "placeholder"
                progress(f"RANK {idx}: placeholder 이미지 생성 성공")
            else:
                progress(f"RANK {idx}: placeholder 이미지 생성 실패")

        # Final safety: don't claim success if file isn't actually there.
        if image_ok and not _is_valid_image_file(img_path):
            image_ok = False
            image_type = "none"

        uploaded_image_url = None
        if image_ok and args.upload_images and imgbb_api_key and image_type not in ("summary", "placeholder"):
            progress(f"RANK {idx}: 이미지 업로드 시도(imgbb)")
            uploaded_image_url = upload_image_to_imgbb(img_path, imgbb_api_key)
            if uploaded_image_url:
                progress(f"RANK {idx}: 이미지 업로드 성공")
            else:
                progress(f"RANK {idx}: 이미지 업로드 실패")

        # For DC posting, prefer uploaded images. Avoid hotlinking to reddit preview URLs.
        image_url_for_post = uploaded_image_url or ""

        created_utc = post.get("created_utc")
        if created_utc:
            try:
                published_at = datetime.fromtimestamp(float(created_utc), tz=timezone.utc).isoformat()
            except Exception:
                published_at = str(it.get("published_at") or "")
        else:
            published_at = str(it.get("published_at") or "")

        result = {
            "rank": idx,
            "title": title_en,
            "title_ko": title_ko,
            "url": url,
            "published_at": published_at,
            "score": int(post.get("score") or it.get("popularity") or 0),
            "num_comments": int(post.get("num_comments") or it.get("reddit_comments") or len(comments)),
            "post_summary_ko": post_summary,
            "comment_mood_ko": comment_mood,
            "gpt_thought_one_line": gpt_thought_one_line,
            "image_rel": f"./images/{img_name}" if image_ok else "",
            "image_rel_post": f"../images/{img_name}" if image_ok else "",
            "image_type": image_type if image_ok else "none",
            "image_source_url": preview_url or "",
            "uploaded_image_url": uploaded_image_url or "",
            "image_url_for_post": image_url_for_post,
            "used_model": used_model,
        }

        (posts_dir / f"{rank_id}.html").write_text(render_post_html(result), encoding="utf-8")
        results.append(result)
        progress(f"RANK {idx}: 완료 (image_type={result['image_type']})")

    # Show extraction coverage range based on all loaded Reddit items,
    # not only final selected ranks (which can be a narrow subset).
    range_points: List[datetime] = []
    for src in reddit_items:
        dt_local = parse_published_at_to_local(str(src.get("published_at", "")))
        if dt_local is not None:
            range_points.append(dt_local)
    if not range_points:
        for r in results:
            dt_local = parse_published_at_to_local(str(r.get("published_at", "")))
            if dt_local is not None:
                range_points.append(dt_local)
    if range_points:
        range_start = min(range_points)
        range_end = max(range_points)
    else:
        range_start = now_local - timedelta(hours=24)
        range_end = now_local
    extracted_range_label = (
        f"{range_start.strftime('%Y-%m-%d %H:%M')} ~ {range_end.strftime('%Y-%m-%d %H:%M')} (KST)"
    )

    progress("통합 HTML 작성중: digest_all.html")
    (out_dir / "digest_all.html").write_text(
        render_all_html(
            results,
            image_key="image_rel",
            doc_today_label=today_label,
            extracted_range_label=extracted_range_label,
            include_original_links=True,
            wrap_document=True,
            image_render="img",
        ),
        encoding="utf-8",
    )
    progress("DC 업로드용 HTML 작성중: digest_for_dc.html")
    (out_dir / "digest_for_dc.html").write_text(
        render_all_html(
            results,
            image_key="image_rel",
            doc_today_label=today_label,
            extracted_range_label=extracted_range_label,
            include_original_links=True,
            wrap_document=False,
            image_render="text",
        ),
        encoding="utf-8",
    )
    progress("manifest.json 작성중")
    (out_dir / "manifest.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    progress("전체 작업 완료")

    print(
        json.dumps(
            {
                "success": True,
                "input": str(input_path),
                "output_dir": str(out_dir),
                "count": len(results),
                "digest_html": str(out_dir / "digest_all.html"),
                "digest_for_dc": str(out_dir / "digest_for_dc.html"),
                "manifest": str(out_dir / "manifest.json"),
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
