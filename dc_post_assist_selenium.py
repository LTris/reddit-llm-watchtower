import argparse
import json
import base64
import os
import subprocess
import sys
import time
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests
from selenium import webdriver
from selenium.common.exceptions import TimeoutException
from selenium.webdriver.chrome.options import Options as ChromeOptions
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait


def progress(message: str) -> None:
    print(f"[assist] {message}", flush=True)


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


def run_pipeline(max_items: int, image_mode: str, run_main_v6: bool, root: Path) -> None:
    cmd = [
        sys.executable,
        "dc_reddit_digest_pipeline.py",
        "--max-items",
        str(max_items),
        "--image-mode",
        image_mode,
    ]
    if run_main_v6:
        cmd.append("--run-main-v6")
    progress(f"Pipeline run: {' '.join(cmd)}")
    subprocess.run(cmd, cwd=str(root), check=True)


def load_manifest(manifest_path: Path) -> List[Dict[str, Any]]:
    if not manifest_path.exists():
        raise FileNotFoundError(f"manifest not found: {manifest_path}")
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("manifest.json format is invalid (expected list)")
    return data


def load_html_body(html_path: Path) -> str:
    if not html_path.exists():
        return ""
    return html_path.read_text(encoding="utf-8").strip()


def build_subject(subject_prefix: str, count: int) -> str:
    stamp = datetime.now().strftime("%Y-%m-%d")
    return f"[{stamp}] {subject_prefix} TOP{count}"


def build_fallback_text(items: List[Dict[str, Any]]) -> str:
    lines: List[str] = ["Reddit trend digest", ""]
    for item in items:
        rank = item.get("rank", "")
        title_ko = str(item.get("title_ko", "")).strip()
        title = str(item.get("title", "")).strip()
        score = item.get("score", 0)
        comments = item.get("num_comments", 0)
        post_summary = str(item.get("post_summary_ko", "")).strip()
        comment_mood = str(item.get("comment_mood_ko", "")).strip()
        thought = str(item.get("gpt_thought_one_line", "")).strip()
        url = str(item.get("url", "")).strip()

        lines.append(f"[{rank}] {title_ko or title}")
        lines.append(f"- upvotes {score} / comments {comments}")
        if post_summary:
            lines.append(f"- summary: {post_summary}")
        if comment_mood:
            lines.append(f"- comments: {comment_mood}")
        if thought:
            lines.append(f"- thought: {thought}")
        if url:
            lines.append(f"- source: {url}")
        lines.append("")
    return "\n".join(lines).strip()


def _download_source_image(url: str, out_path: Path) -> bool:
    try:
        r = requests.get(url, timeout=30)
        r.raise_for_status()
        ctype = (r.headers.get("Content-Type") or "").lower()
        if "image" not in ctype:
            return False
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(r.content)
        return out_path.exists() and out_path.stat().st_size > 8000
    except Exception:
        return False


def collect_image_paths(items: List[Dict[str, Any]], root: Path, prefer_source_image: bool) -> List[Path]:
    out: List[Path] = []
    for item in items:
        rank = int(item.get("rank") or 0)

        if prefer_source_image:
            src = str(item.get("image_source_url", "")).strip()
            if not src:
                # If source URL is missing, skip this item's image.
                continue
            src_path = (root / "dc_digest_output" / "images" / f"rank_{rank:02d}_source.png").resolve()
            if _download_source_image(src, src_path):
                out.append(src_path)
            # If download fails, skip (do not fallback to local screenshot when source mode is on).
            continue

        rel = str(item.get("image_rel", "")).strip()
        if not rel:
            continue
        path = (root / "dc_digest_output" / rel.replace("./", "")).resolve()
        if path.exists():
            out.append(path)
    return out


def create_driver(
    user_data_dir: Optional[str], profile_directory: Optional[str], headless: bool, mobile_emulation: bool
) -> webdriver.Chrome:
    options = ChromeOptions()
    if user_data_dir:
        options.add_argument(f"--user-data-dir={user_data_dir}")
    if profile_directory:
        options.add_argument(f"--profile-directory={profile_directory}")
    if mobile_emulation:
        options.add_experimental_option("mobileEmulation", {"deviceName": "Pixel 7"})
    if headless:
        options.add_argument("--headless=new")
    options.add_experimental_option("detach", True)
    return webdriver.Chrome(options=options)


def find_first(driver: webdriver.Chrome, selectors: List[Tuple[By, str]], wait_seconds: int = 10):
    wait = WebDriverWait(driver, wait_seconds)
    last_error: Optional[Exception] = None
    for by, sel in selectors:
        try:
            return wait.until(EC.presence_of_element_located((by, sel)))
        except TimeoutException as e:
            last_error = e
            continue
    if last_error:
        raise last_error
    raise TimeoutException("no selector matched")


def find_quick(driver: webdriver.Chrome, selectors: List[Tuple[By, str]]):
    for by, sel in selectors:
        els = driver.find_elements(by, sel)
        if els:
            return els[0]
    return None


def type_into(el, text: str) -> None:
    el.clear()
    el.send_keys(text)


def page_diag(driver: webdriver.Chrome) -> str:
    try:
        return f"url={driver.current_url} title={driver.title}"
    except Exception:
        return "url/title unavailable"


def looks_like_login_page(driver: webdriver.Chrome) -> bool:
    selectors = [
        "input[name='id']",
        "input[name='user_id']",
        "input[name='pw']",
        "input[type='password']",
        "form[action*='login']",
    ]
    for sel in selectors:
        if driver.find_elements(By.CSS_SELECTOR, sel):
            return True
    return False


def find_login_url(driver: webdriver.Chrome, default_write_url: str) -> str:
    anchors = driver.find_elements(By.CSS_SELECTOR, "a[href]")
    for a in anchors:
        try:
            href = (a.get_attribute("href") or "").strip()
        except Exception:
            href = ""
        if "msign.dcinside.com/login" in href.lower():
            return href
    r_url = urllib.parse.quote(default_write_url, safe="")
    return f"https://msign.dcinside.com/login?r_url={r_url}"


def attempt_login(driver: webdriver.Chrome, dc_id: str, dc_password: str) -> bool:
    if not dc_id or not dc_password:
        return False

    id_el = find_quick(
        driver,
        [
            (By.CSS_SELECTOR, "input[name='user_id']"),
            (By.CSS_SELECTOR, "input[name='id']"),
            (By.CSS_SELECTOR, "input[id*='id']"),
            (By.CSS_SELECTOR, "input[type='text']"),
        ],
    )
    pw_el = find_quick(
        driver,
        [
            (By.CSS_SELECTOR, "input[name='pw']"),
            (By.CSS_SELECTOR, "input[name='password']"),
            (By.CSS_SELECTOR, "input[type='password']"),
        ],
    )
    if not id_el or not pw_el:
        return False

    try:
        type_into(id_el, dc_id)
        type_into(pw_el, dc_password)
        pw_el.send_keys(Keys.ENTER)
        WebDriverWait(driver, 8).until(lambda d: not looks_like_login_page(d))
        return True
    except Exception:
        return False


def attempt_login_via_login_page(driver: webdriver.Chrome, dc_id: str, dc_password: str, write_url: str) -> bool:
    if not dc_id or not dc_password:
        return False

    try:
        driver.get(find_login_url(driver, write_url))
    except Exception:
        return False

    id_el = find_quick(
        driver,
        [
            (By.CSS_SELECTOR, "input[name='user_id']"),
            (By.CSS_SELECTOR, "input[name='id']"),
            (By.CSS_SELECTOR, "#id"),
            (By.CSS_SELECTOR, "input[id*='id']"),
            (By.CSS_SELECTOR, "input[type='text']"),
        ],
    )
    pw_el = find_quick(
        driver,
        [
            (By.CSS_SELECTOR, "input[name='pw']"),
            (By.CSS_SELECTOR, "input[name='password']"),
            (By.CSS_SELECTOR, "#pw"),
            (By.CSS_SELECTOR, "input[type='password']"),
        ],
    )
    if not id_el or not pw_el:
        return False

    try:
        type_into(id_el, dc_id)
        type_into(pw_el, dc_password)
        submit = find_quick(
            driver,
            [
                (By.CSS_SELECTOR, "button[type='submit']"),
                (By.CSS_SELECTOR, "input[type='submit']"),
                (By.XPATH, "//button[contains(., '로그인')]"),
                (By.XPATH, "//a[contains(., '로그인')]"),
            ],
        )
        if submit:
            submit.click()
        else:
            pw_el.send_keys(Keys.ENTER)

        WebDriverWait(driver, 8).until(lambda d: not looks_like_login_page(d))
        return True
    except Exception:
        return False


def is_write_page(driver: webdriver.Chrome, gallery_id: str) -> bool:
    url = (driver.current_url or "").lower()
    gid = gallery_id.lower()
    return (f"/write/{gid}" in url) or ("/mgallery/board/write" in url and f"id={gid}" in url)


def set_html_mode(driver: webdriver.Chrome, enabled: bool) -> bool:
    try:
        changed = driver.execute_script(
            """
            const enabled = !!arguments[0];
            const candidates = Array.from(document.querySelectorAll("input[type='checkbox']"));
            let target = null;
            for (const c of candidates) {
              const name = (c.name || "").toLowerCase();
              const id = (c.id || "").toLowerCase();
              const labelText = ((c.closest("label")?.innerText || c.parentElement?.innerText || "")).toLowerCase();
              if (name.includes("html") || id.includes("html") || labelText.includes("html")) {
                target = c;
                break;
              }
            }
            if (!target) return false;
            if (target.checked !== enabled) {
              target.click();
              target.dispatchEvent(new Event("change", { bubbles: true }));
            }
            return true;
            """,
            enabled,
        )
        return bool(changed)
    except Exception:
        return False


def get_html_mode_state(driver: webdriver.Chrome) -> Optional[bool]:
    try:
        state = driver.execute_script(
            """
            const candidates = Array.from(document.querySelectorAll("input[type='checkbox']"));
            for (const c of candidates) {
              const name = (c.name || "").toLowerCase();
              const id = (c.id || "").toLowerCase();
              const labelText = ((c.closest("label")?.innerText || c.parentElement?.innerText || "")).toLowerCase();
              if (name.includes("html") || id.includes("html") || labelText.includes("html")) {
                return !!c.checked;
              }
            }
            return null;
            """
        )
        if state is None:
            return None
        return bool(state)
    except Exception:
        return None


def fill_html_source_field(driver: webdriver.Chrome, html_content: str) -> bool:
    try:
        source_ok = driver.execute_script(
            """
            const html = arguments[0] || "";
            const codable = document.querySelector("textarea.note-codable");
            if (codable) {
              codable.value = html;
              codable.dispatchEvent(new Event("input", { bubbles: true }));
              codable.dispatchEvent(new Event("change", { bubbles: true }));
              return true;
            }
            const memo = document.querySelector("textarea[name='memo'], textarea#memo, textarea[name='content']");
            if (memo) {
              memo.value = html;
              memo.dispatchEvent(new Event("input", { bubbles: true }));
              memo.dispatchEvent(new Event("change", { bubbles: true }));
              return true;
            }
            return false;
            """,
            html_content,
        )
        return bool(source_ok)
    except Exception:
        return False


def get_rendered_content_len(driver: webdriver.Chrome) -> int:
    try:
        n = driver.execute_script(
            """
            const note = document.querySelector(".note-editable");
            if (note) return (note.innerText || "").trim().length;
            const memo = document.querySelector("textarea[name='memo'], textarea#memo, textarea[name='content']");
            if (memo) return (memo.value || "").trim().length;
            return 0;
            """
        )
        return int(n or 0)
    except Exception:
        return 0


def apply_summernote_code(driver: webdriver.Chrome, html_content: str) -> bool:
    try:
        ok = driver.execute_script(
            """
            const html = arguments[0] || "";
            try {
              if (window.jQuery && jQuery("#memo").length && typeof jQuery("#memo").summernote === "function") {
                jQuery("#memo").summernote("code", html);
                return true;
              }
            } catch (e) {}
            return false;
            """,
            html_content,
        )
        return bool(ok)
    except Exception:
        return False


def fill_content_field(driver: webdriver.Chrome, content: str, raw_html_mode: bool = False) -> bool:
    try:
        js_ok = driver.execute_script(
            """
            const text = arguments[0] || "";
            const rawHtmlMode = !!arguments[1];
            const safeHtml = text
              .split("\\n")
              .map(line => line === "" ? "<br>" : line.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;"))
              .join("<br>");

            const memo = document.querySelector("textarea[name='memo'], textarea#memo, textarea[name='content']");
            if (memo) {
              memo.value = text;
              memo.dispatchEvent(new Event("input", { bubbles: true }));
              memo.dispatchEvent(new Event("change", { bubbles: true }));
            }

            const note = document.querySelector(".note-editable[contenteditable='true'], .note-editable, .fr-element[contenteditable='true']");
            if (note) {
              if (rawHtmlMode) {
                note.textContent = text;
              } else {
                note.innerHTML = safeHtml;
              }
              note.dispatchEvent(new Event("input", { bubbles: true }));
              note.dispatchEvent(new Event("keyup", { bubbles: true }));
              note.dispatchEvent(new Event("change", { bubbles: true }));
              return true;
            }

            const ce = document.querySelector("[contenteditable='true'][data-ph], [contenteditable='true']");
            if (ce) {
              ce.innerText = text;
              ce.dispatchEvent(new Event("input", { bubbles: true }));
              ce.dispatchEvent(new Event("change", { bubbles: true }));
              return true;
            }
            return !!memo;
            """,
            content,
            raw_html_mode,
        )
        if js_ok:
            return True
    except Exception:
        pass

    textarea_selectors: List[Tuple[By, str]] = [
        (By.CSS_SELECTOR, "textarea[name='memo']"),
        (By.CSS_SELECTOR, "textarea[name='content']"),
        (By.CSS_SELECTOR, "#memo"),
        (By.CSS_SELECTOR, "textarea"),
    ]
    rich_selectors: List[Tuple[By, str]] = [
        (By.CSS_SELECTOR, "[contenteditable='true']"),
        (By.CSS_SELECTOR, "div[role='textbox']"),
        (By.CSS_SELECTOR, ".ql-editor"),
        (By.CSS_SELECTOR, ".ck-editor__editable"),
    ]

    for selectors in (textarea_selectors, rich_selectors):
        try:
            el = find_first(driver, selectors, wait_seconds=3)
            if selectors is textarea_selectors:
                type_into(el, content)
            else:
                driver.execute_script("arguments[0].focus();", el)
                el.send_keys(content)
            return True
        except Exception:
            pass

    return False


def get_editor_element_for_paste(driver: webdriver.Chrome):
    selectors = [
        (By.CSS_SELECTOR, ".note-editable[contenteditable='true']"),
        (By.CSS_SELECTOR, ".note-editable"),
        (By.CSS_SELECTOR, "[contenteditable='true'][data-ph]"),
        (By.CSS_SELECTOR, "[contenteditable='true']"),
        (By.CSS_SELECTOR, "textarea[name='memo']"),
        (By.CSS_SELECTOR, "textarea[name='content']"),
        (By.CSS_SELECTOR, "#memo"),
        (By.CSS_SELECTOR, "textarea"),
    ]
    for by, sel in selectors:
        els = driver.find_elements(by, sel)
        if els:
            return els[0]
    return None


def move_caret_to_top(driver: webdriver.Chrome) -> bool:
    editor = get_editor_element_for_paste(driver)
    if editor is None:
        return False
    try:
        driver.execute_script(
            """
            const el = arguments[0];
            el.focus();
            if (el.isContentEditable) {
              const sel = window.getSelection();
              const range = document.createRange();
              range.selectNodeContents(el);
              range.collapse(true);
              sel.removeAllRanges();
              sel.addRange(range);
            } else if (typeof el.selectionStart === "number") {
              el.selectionStart = 0;
              el.selectionEnd = 0;
            }
            """,
            editor,
        )
        editor.send_keys(Keys.CONTROL, Keys.HOME)
        return True
    except Exception:
        return False


def move_caret_to_image_marker(driver: webdriver.Chrome, marker: str = "[[[IMAGE_HERE]]]") -> bool:
    try:
        placed = driver.execute_script(
            """
            const marker = arguments[0];
            const root = document.querySelector(".note-editable") || document.querySelector("[contenteditable='true']");
            if (root) {
              const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
              let node = null;
              while ((node = walker.nextNode())) {
                const idx = (node.nodeValue || "").indexOf(marker);
                if (idx >= 0) {
                  const sel = window.getSelection();
                  const range = document.createRange();
                  // Select marker text so paste can replace marker at exact position.
                  range.setStart(node, idx);
                  range.setEnd(node, idx + marker.length);
                  sel.removeAllRanges();
                  sel.addRange(range);
                  return true;
                }
              }
            }

            const memo = document.querySelector("textarea[name='memo'], textarea#memo, textarea[name='content']");
            if (memo) {
              const i = memo.value.indexOf(marker);
              if (i >= 0) {
                memo.selectionStart = i;
                memo.selectionEnd = i + marker.length;
                memo.focus();
                return true;
              }
            }
            return false;
            """,
            marker,
        )
        return bool(placed)
    except Exception:
        return False


def consume_first_image_marker_and_place_caret(driver: webdriver.Chrome, marker: str = "[[[IMAGE_HERE]]]") -> bool:
    """
    Remove the first marker token and place a collapsed caret at that exact position.
    This avoids image insertion being treated as inline text between letters.
    """
    try:
        placed = driver.execute_script(
            """
            const marker = arguments[0];
            const root = document.querySelector(".note-editable") || document.querySelector("[contenteditable='true']");
            if (root) {
              const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
              let node = null;
              while ((node = walker.nextNode())) {
                const text = node.nodeValue || "";
                const idx = text.indexOf(marker);
                if (idx < 0) continue;

                const before = text.slice(0, idx);
                const after = text.slice(idx + marker.length);
                node.nodeValue = before + after;

                const sel = window.getSelection();
                const range = document.createRange();
                const caretPos = before.length;
                range.setStart(node, caretPos);
                range.collapse(true);
                sel.removeAllRanges();
                sel.addRange(range);

                const note = document.querySelector(".note-editable");
                if (note) {
                  note.dispatchEvent(new Event("input", { bubbles: true }));
                  note.dispatchEvent(new Event("change", { bubbles: true }));
                }
                return true;
              }
            }

            const memo = document.querySelector("textarea[name='memo'], textarea#memo, textarea[name='content']");
            if (memo) {
              const i = memo.value.indexOf(marker);
              if (i >= 0) {
                memo.value = memo.value.slice(0, i) + memo.value.slice(i + marker.length);
                memo.selectionStart = i;
                memo.selectionEnd = i;
                memo.focus();
                memo.dispatchEvent(new Event("input", { bubbles: true }));
                memo.dispatchEvent(new Event("change", { bubbles: true }));
                return true;
              }
            }
            return false;
            """,
            marker,
        )
        return bool(placed)
    except Exception:
        return False


def remove_first_image_marker(driver: webdriver.Chrome, marker: str = "[[[IMAGE_HERE]]]") -> bool:
    try:
        removed = driver.execute_script(
            """
            const marker = arguments[0];
            const note = document.querySelector(".note-editable");
            if (note && (note.innerHTML || "").includes(marker)) {
              note.innerHTML = note.innerHTML.replace(marker, "");
              return true;
            }
            const memo = document.querySelector("textarea[name='memo'], textarea#memo, textarea[name='content']");
            if (memo && (memo.value || "").includes(marker)) {
              memo.value = memo.value.replace(marker, "");
              memo.dispatchEvent(new Event("input", { bubbles: true }));
              memo.dispatchEvent(new Event("change", { bubbles: true }));
              return true;
            }
            return false;
            """,
            marker,
        )
        return bool(removed)
    except Exception:
        return False


def count_image_markers(driver: webdriver.Chrome, marker: str = "[[[IMAGE_HERE]]]") -> int:
    try:
        n = driver.execute_script(
            """
            const marker = arguments[0];
            const countIn = (s, m) => {
              if (!s || !m) return 0;
              let c = 0, i = 0;
              while (true) {
                const k = s.indexOf(m, i);
                if (k < 0) break;
                c += 1;
                i = k + m.length;
              }
              return c;
            };
            const note = document.querySelector(".note-editable");
            if (note) return countIn(note.innerText || note.textContent || "", marker);
            const memo = document.querySelector("textarea[name='memo'], textarea#memo, textarea[name='content']");
            if (memo) return countIn(memo.value || "", marker);
            return 0;
            """,
            marker,
        )
        return int(n or 0)
    except Exception:
        return 0


def get_editor_image_count(driver: webdriver.Chrome) -> int:
    try:
        n = driver.execute_script(
            """
            const note = document.querySelector(".note-editable");
            if (note) return note.querySelectorAll("img").length;
            const memo = document.querySelector("textarea[name='memo'], textarea#memo, textarea[name='content']");
            if (memo) {
              const m = (memo.value || "").match(/<img\\b/gi);
              return m ? m.length : 0;
            }
            return 0;
            """
        )
        return int(n or 0)
    except Exception:
        return 0


def remove_all_image_markers(driver: webdriver.Chrome, marker: str = "[[[IMAGE_HERE]]]") -> None:
    try:
        driver.execute_script(
            """
            const marker = arguments[0];
            const note = document.querySelector(".note-editable");
            if (note) {
              note.innerHTML = (note.innerHTML || "").split(marker).join("");
            }
            const memo = document.querySelector("textarea[name='memo'], textarea#memo, textarea[name='content']");
            if (memo) {
              memo.value = (memo.value || "").split(marker).join("");
              memo.dispatchEvent(new Event("input", { bubbles: true }));
              memo.dispatchEvent(new Event("change", { bubbles: true }));
            }
            """,
            marker,
        )
    except Exception:
        pass


def set_clipboard_image_windows(image_path: Path) -> bool:
    p = str(image_path.resolve()).replace("'", "''")
    ps = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        "Add-Type -AssemblyName System.Drawing; "
        f"$img=[System.Drawing.Image]::FromFile('{p}'); "
        "[System.Windows.Forms.Clipboard]::SetImage($img); "
        "$img.Dispose();"
    )
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-STA", "-Command", ps],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except Exception:
        return False


def _mime_from_image_path(image_path: Path) -> str:
    ext = image_path.suffix.lower()
    if ext in (".jpg", ".jpeg"):
        return "image/jpeg"
    if ext == ".webp":
        return "image/webp"
    if ext == ".gif":
        return "image/gif"
    return "image/png"


def insert_selected_marker_image_data_url(driver: webdriver.Chrome, image_path: Path) -> bool:
    try:
        b = image_path.read_bytes()
        if not b:
            return False
        mime = _mime_from_image_path(image_path)
        data_url = f"data:{mime};base64,{base64.b64encode(b).decode('ascii')}"
        ok = driver.execute_script(
            """
            const dataUrl = arguments[0];
            const sel = window.getSelection ? window.getSelection() : null;
            if (!sel || sel.rangeCount < 1) return false;
            const range = sel.getRangeAt(0);
            range.deleteContents();
            const img = document.createElement("img");
            img.src = dataUrl;
            img.alt = "rank image";
            img.style.maxWidth = "100%";
            img.style.height = "auto";
            range.insertNode(img);
            range.setStartAfter(img);
            range.collapse(true);
            sel.removeAllRanges();
            sel.addRange(range);
            const note = document.querySelector(".note-editable");
            if (note) {
              note.dispatchEvent(new Event("input", { bubbles: true }));
              note.dispatchEvent(new Event("change", { bubbles: true }));
            }
            return true;
            """,
            data_url,
        )
        return bool(ok)
    except Exception:
        return False


def _wait_for_image_count_increase(
    driver: webdriver.Chrome,
    before_count: int,
    checks: int = 12,
    interval_sec: float = 0.35,
) -> bool:
    for _ in range(max(1, checks)):
        time.sleep(max(0.05, interval_sec))
        if get_editor_image_count(driver) > before_count:
            return True
    return False


def paste_images_into_editor(
    driver: webdriver.Chrome,
    image_paths: List[Path],
    use_data_url_paste: bool = False,
    max_retries_per_image: int = 3,
) -> bool:
    if not image_paths:
        return False
    editor = get_editor_element_for_paste(driver)
    if editor is None:
        return False

    try:
        driver.execute_script("arguments[0].scrollIntoView({block:'start'});", editor)
        driver.execute_script("arguments[0].focus();", editor)
    except Exception:
        pass

    pasted_any = False
    failed_items: List[str] = []
    total = len(image_paths)

    for idx, img in enumerate(image_paths, start=1):
        time.sleep(0.6)
        success = False

        for attempt in range(1, max(1, max_retries_per_image) + 1):
            marker_ok = move_caret_to_image_marker(driver)
            if not marker_ok:
                progress(f"paste stop: marker not found at {idx}/{total} ({img.name})")
                failed_items.append(img.name)
                success = False
                break

            editor = get_editor_element_for_paste(driver)
            if editor is None:
                progress(f"paste stop: editor not found at {idx}/{total} ({img.name})")
                failed_items.append(img.name)
                success = False
                break

            try:
                driver.execute_script("arguments[0].scrollIntoView({block:'center'});", editor)
                driver.execute_script("arguments[0].focus();", editor)
            except Exception:
                pass

            before = get_editor_image_count(driver)
            inserted = False

            if use_data_url_paste and attempt == 1:
                # Optional path: inline data URL insertion (can bloat HTML source).
                inserted = insert_selected_marker_image_data_url(driver, img)
                if inserted:
                    time.sleep(0.25)
            if not inserted:
                if not set_clipboard_image_windows(img):
                    progress(f"paste attempt {attempt}/{max_retries_per_image} clipboard set failed: {img.name}")
                    continue
                try:
                    editor.send_keys(Keys.CONTROL, "v")
                except Exception:
                    progress(f"paste attempt {attempt}/{max_retries_per_image} Ctrl+V send failed: {img.name}")
                    continue

            if _wait_for_image_count_increase(driver, before):
                remove_first_image_marker(driver)
                pasted_any = True
                success = True
                break

            progress(f"paste attempt {attempt}/{max_retries_per_image} no image detected: {img.name}")

        if not success and img.name not in failed_items:
            failed_items.append(img.name)

    if failed_items:
        preview = ", ".join(failed_items[:5])
        if len(failed_items) > 5:
            preview += ", ..."
        progress(f"paste failed items: {len(failed_items)} ({preview})")

    return pasted_any


def upload_images_at_marker(driver: webdriver.Chrome, image_paths: List[Path]) -> bool:
    if not image_paths:
        return False

    uploaded_any = False
    for img in image_paths:
        time.sleep(0.6)
        if not consume_first_image_marker_and_place_caret(driver):
            break
        editor = get_editor_element_for_paste(driver)
        if editor is not None:
            try:
                driver.execute_script("arguments[0].focus();", editor)
            except Exception:
                pass
        before = get_editor_image_count(driver)

        try:
            file_inputs = driver.find_elements(By.CSS_SELECTOR, "input[type='file']")
            target = None
            for fi in file_inputs:
                accept = (fi.get_attribute("accept") or "").lower()
                if ("image" in accept) or (accept == ""):
                    target = fi
                    break
            if target is None and file_inputs:
                target = file_inputs[0]
            if target is None:
                continue

            target.send_keys(str(img))
            ok = False
            for _ in range(16):
                time.sleep(0.5)
                if get_editor_image_count(driver) > before:
                    ok = True
                    break
            if ok:
                uploaded_any = True
        except Exception:
            continue

    return uploaded_any


def main() -> None:
    parser = argparse.ArgumentParser(description="Run digest pipeline and prefill DC write form with Selenium.")
    parser.add_argument("--gallery-id", default="chatgpt")
    parser.add_argument("--max-items", type=int, default=10)
    parser.add_argument("--image-mode", choices=["auto", "screenshot", "preview", "summary"], default="screenshot")
    parser.add_argument("--run-main-v6", action="store_true")
    parser.add_argument("--skip-pipeline", action="store_true")
    parser.add_argument("--manifest", default="dc_digest_output/manifest.json")
    parser.add_argument("--html-input", default="dc_digest_output/digest_for_dc.html")
    parser.add_argument("--subject-prefix", default="REDDIT 커뮤 트렌드 요약")
    parser.add_argument("--write-url", default="")
    parser.add_argument("--user-data-dir", default="")
    parser.add_argument("--profile-directory", default="")
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--wait-login", action="store_true")
    parser.add_argument("--dc-id", default="")
    parser.add_argument("--dc-password", default="")
    parser.add_argument("--no-mobile-emulation", action="store_true")
    parser.add_argument(
        "--image-insert-mode",
        choices=["upload", "paste", "both"],
        default="upload",
        help="Image insert mode: upload, paste, or both",
    )
    parser.add_argument(
        "--upload-marker-fallback",
        action="store_true",
        default=False,
        help="When upload bulk fails, try slower marker-based upload fallback (default: off).",
    )
    parser.add_argument(
        "--paste-data-url",
        action="store_true",
        default=False,
        help="In paste mode, try inline data URL image insertion first (default: off).",
    )
    parser.add_argument(
        "--upload-failover-to-paste",
        action="store_true",
        default=True,
        help="When upload mode fails, try paste mode automatically (default: on).",
    )
    parser.add_argument(
        "--no-upload-failover-to-paste",
        dest="upload_failover_to_paste",
        action="store_false",
        help="Disable automatic paste fallback when upload mode fails.",
    )
    parser.add_argument("--prefer-source-image", action="store_true", default=False)
    parser.add_argument(
        "--cleanup-leftover-markers",
        action="store_true",
        default=False,
        help="Remove unresolved [[[IMAGE_HERE]]] markers automatically (default: keep for manual fixing)",
    )
    args = parser.parse_args()

    root = Path.cwd()
    load_dotenv(root / ".env")
    manifest_path = (root / args.manifest).resolve()
    html_path = (root / args.html_input).resolve()

    if not args.skip_pipeline:
        run_pipeline(
            max_items=args.max_items,
            image_mode=args.image_mode,
            run_main_v6=args.run_main_v6,
            root=root,
        )
    else:
        progress("Skip pipeline (--skip-pipeline)")

    items = load_manifest(manifest_path)
    if not items:
        raise RuntimeError("manifest has no items")

    subject = build_subject(args.subject_prefix, len(items))
    html_content = load_html_body(html_path)
    content = html_content if html_content else build_fallback_text(items)
    image_paths = collect_image_paths(items, root, prefer_source_image=args.prefer_source_image)

    progress(f"manifest loaded: {len(items)}")
    progress(f"image files detected: {len(image_paths)}")

    write_url = args.write_url.strip() or f"https://gall.dcinside.com/mgallery/board/write/?id={args.gallery_id}"
    dc_id = args.dc_id.strip() or os.getenv("DC_ID", "") or os.getenv("DCINSIDE_ID", "")
    dc_password = args.dc_password.strip() or os.getenv("DC_PASSWORD", "") or os.getenv("DCINSIDE_PASSWORD", "")

    progress(f"open browser: {write_url}")
    use_mobile_emulation = (not args.no_mobile_emulation) and ("m.dcinside.com" in write_url.lower())

    driver = create_driver(
        user_data_dir=args.user_data_dir.strip() or None,
        profile_directory=args.profile_directory.strip() or None,
        headless=args.headless,
        mobile_emulation=use_mobile_emulation,
    )
    driver.get(write_url)
    progress(f"page: {page_diag(driver)}")

    if (looks_like_login_page(driver) or not is_write_page(driver, args.gallery_id)) and dc_id and dc_password:
        progress("login detected: trying .env credentials")
        logged_in = attempt_login(driver, dc_id, dc_password)
        if not logged_in:
            progress("inline login failed, retry via login page")
            logged_in = attempt_login_via_login_page(driver, dc_id, dc_password, write_url)
        progress("login success" if logged_in else "login automation failed")
        if logged_in:
            driver.get(write_url)
            progress(f"write page revisit: {page_diag(driver)}")

    if args.wait_login:
        progress("if login required, login in browser then press Enter in terminal")
        input()

    progress("fill subject/content")
    subject_el = find_first(
        driver,
        [
            (By.CSS_SELECTOR, "input[name='subject']"),
            (By.CSS_SELECTOR, "#subject"),
            (By.CSS_SELECTOR, "input[id*='subject']"),
        ],
    )
    type_into(subject_el, subject)

    progress("HTML mode ON")
    if not set_html_mode(driver, True):
        progress("HTML mode toggle not found")
    progress(f"HTML mode state: {get_html_mode_state(driver)}")

    html_in_ok = fill_html_source_field(driver, content)
    if not html_in_ok:
        html_in_ok = fill_content_field(driver, content, raw_html_mode=True)
    if not html_in_ok:
        if looks_like_login_page(driver):
            raise RuntimeError(
                "Could not find content element. Looks like login page. Use --wait-login or logged-in profile."
            )
        raise RuntimeError(f"Could not find content element. Current page: {page_diag(driver)}")
    progress("HTML source input done")

    progress("HTML mode OFF")
    set_html_mode(driver, False)
    progress(f"HTML mode state: {get_html_mode_state(driver)}")
    rendered_len = get_rendered_content_len(driver)
    progress(f"Rendered content length: {rendered_len}")
    if rendered_len < 30:
        progress("Rendered content looks empty, fallback with summernote API")
        if apply_summernote_code(driver, content):
            rendered_len = get_rendered_content_len(driver)
            progress(f"Rendered content length after fallback: {rendered_len}")
    progress("subject/content done")

    if image_paths:
        inserted = False
        markers_before_insert = count_image_markers(driver)

        if args.image_insert_mode in ("upload", "both"):
            progress("try image upload")
            try:
                before = get_editor_image_count(driver)
                file_input = find_first(
                    driver,
                    [
                        (By.CSS_SELECTOR, "input[type='file'][multiple]"),
                        (By.CSS_SELECTOR, "input[type='file']"),
                    ],
                    wait_seconds=4,
                )
                send_value = "\n".join(str(p) for p in image_paths)
                file_input.send_keys(send_value)
                ok = False
                for _ in range(20):
                    time.sleep(0.4)
                    if get_editor_image_count(driver) > before:
                        ok = True
                        break
                if ok:
                    inserted = True
                    progress("image upload done (bulk)")
                else:
                    progress("image upload bulk failed (no image detected), try marker mode")
            except Exception:
                progress("image upload bulk failed (exception), try marker mode")

            if (not inserted) and args.upload_marker_fallback:
                uploaded = upload_images_at_marker(driver, image_paths)
                if uploaded:
                    inserted = True
                    progress("image upload done (marker fallback)")
                else:
                    progress("image upload marker fallback failed")
            elif not inserted:
                progress("image upload failed; marker fallback disabled (use --upload-marker-fallback to enable)")

            if (not inserted) and args.upload_failover_to_paste and args.image_insert_mode == "upload":
                progress("upload failed; auto failover to image paste (Ctrl+V)")
                pasted = paste_images_into_editor(driver, image_paths, use_data_url_paste=args.paste_data_url)
                if pasted:
                    inserted = True
                    progress("image paste done (upload failover)")
                else:
                    progress("image paste failed (upload failover)")

        if args.image_insert_mode in ("paste", "both"):
            progress("try image paste (Ctrl+V)")
            pasted = paste_images_into_editor(driver, image_paths, use_data_url_paste=args.paste_data_url)
            if pasted:
                inserted = True
                progress("image paste done")
                remain_after_paste = count_image_markers(driver)
                if remain_after_paste > 0:
                    progress(f"markers left after paste: {remain_after_paste}, try upload fallback")
                    # Avoid reusing already-handled images from the front.
                    used_estimate = max(0, markers_before_insert - remain_after_paste)
                    remaining_image_paths = image_paths[used_estimate:] if used_estimate < len(image_paths) else []
                    uploaded_more = upload_images_at_marker(driver, remaining_image_paths)
                    if uploaded_more:
                        inserted = True
                        progress("image upload fallback done")
                    else:
                        progress("image upload fallback failed")
            else:
                progress("image paste failed")
                progress("fallback: try image upload at marker")
                uploaded = upload_images_at_marker(driver, image_paths)
                if uploaded:
                    inserted = True
                    progress("image upload fallback done")
                else:
                    progress("image upload fallback failed")

        if not inserted:
            progress("image insert failed (manual attach needed)")
        remaining_markers = count_image_markers(driver)
        progress(f"remaining image markers: {remaining_markers}")
        if remaining_markers > 0:
            if args.cleanup_leftover_markers:
                progress("cleanup remaining [[[IMAGE_HERE]]] markers")
                remove_all_image_markers(driver)
                progress(f"remaining image markers after cleanup: {count_image_markers(driver)}")
            else:
                progress("leftover markers kept for manual fix (--cleanup-leftover-markers to auto-remove)")
    else:
        progress("no images to insert")
        remove_all_image_markers(driver)

    progress("automation done; submit button is NOT clicked")
    progress("review in browser and submit manually")


if __name__ == "__main__":
    main()
