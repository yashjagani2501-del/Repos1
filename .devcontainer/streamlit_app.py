#!/usr/bin/env python3
"""
Hindi Story Audio Studio — Free Public Web App (Streamlit Community Cloud)
--------------------------------------------------------------------------
Deploy 100% free for everyone on Streamlit Community Cloud:
1. Upload `streamlit_app.py` and `requirements.txt` to a free public GitHub repo.
2. Go to https://share.streamlit.io -> Sign in with GitHub -> Create app.
3. Pick your repo and `streamlit_app.py`, then click Deploy.
"""

from __future__ import annotations

import asyncio
import io
import re
import time
import urllib.parse
import zipfile
from typing import Any

import edge_tts
import requests
import streamlit as st
import trafilatura
from bs4 import BeautifulSoup
from deep_translator import GoogleTranslator

try:
    from curl_cffi import requests as curl_requests  # type: ignore
except ImportError:
    curl_requests = None

try:
    import cloudscraper  # type: ignore
except ImportError:
    cloudscraper = None

MAX_LINKS = 60
MIN_SPEED = 0.5
MAX_SPEED = 2.0

HINDI_VOICES = {
    "Swara — Female (Natural Hindi)": "hi-IN-SwaraNeural",
    "Madhur — Male (Natural Hindi)": "hi-IN-MadhurNeural",
}

PRESET_SPEEDS = ["0.75x", "1.0x", "1.25x", "1.5x", "1.75x", "2.0x"]

REQUEST_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,hi;q=0.8",
    "Referer": "https://www.google.com/",
}


def parse_story_links(raw_text: str, max_links: int = MAX_LINKS) -> tuple[list[str], int]:
    """Extract, normalize, deduplicate, and cap pasted URLs at `max_links`."""
    tokens = re.split(r"[\s,;]+", (raw_text or "").strip())
    seen: set[str] = set()
    urls: list[str] = []

    for token in tokens:
        cleaned = token.strip().strip("\"'<>()[]{}")
        if not cleaned:
            continue
        if cleaned.lower().startswith("www."):
            cleaned = "https://" + cleaned
        parsed = urllib.parse.urlparse(cleaned)
        if parsed.scheme in ("http", "https") and parsed.netloc and "." in parsed.netloc:
            if cleaned not in seen:
                seen.add(cleaned)
                urls.append(cleaned)

    if len(urls) > max_links:
        return urls[:max_links], len(urls) - max_links
    return urls, 0


def speed_to_edge_rate(speed: float) -> str:
    clamped = max(MIN_SPEED, min(MAX_SPEED, float(speed)))
    pct = int(round((clamped - 1.0) * 100))
    return f"{pct:+d}%"


def slugify_filename(text: str, max_len: int = 42) -> str:
    slug = re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_").lower()
    return slug[:max_len].strip("_") or "story"


def extract_story_from_html(html: str, url: str = "") -> tuple[str, str]:
    soup = BeautifulSoup(html, "html.parser")

    h1 = soup.find("h1")
    if h1 and h1.get_text(strip=True):
        title = h1.get_text(" ", strip=True)
    elif soup.title and soup.title.get_text(strip=True):
        title = soup.title.get_text(" ", strip=True)
    else:
        parsed = urllib.parse.urlparse(url)
        title = parsed.path.strip("/").split("/")[-1] or parsed.netloc or "Untitled Story"

    extracted = trafilatura.extract(
        html,
        include_comments=False,
        include_tables=False,
        favor_recall=True,
    )
    if extracted and len(extracted.strip()) >= 120:
        return title, extracted.strip()

    for tag in soup(
        ["script", "style", "noscript", "iframe", "svg", "nav", "footer", "header", "aside", "form"]
    ):
        tag.decompose()

    candidates = soup.find_all(["article", "main", "div", "section"])
    best_container = soup.body or soup
    best_score = 0
    for node in candidates:
        paragraphs = node.find_all("p", recursive=True)
        score = sum(
            len(p.get_text(" ", strip=True))
            for p in paragraphs
            if len(p.get_text(strip=True)) >= 25
        )
        if score > best_score:
            best_score = score
            best_container = node

    paragraphs = [
        re.sub(r"\s+", " ", p.get_text(" ", strip=True))
        for p in best_container.find_all("p")
    ]
    paragraphs = [p for p in paragraphs if len(p) >= 20]

    if not paragraphs:
        raw_lines = [line.strip() for line in best_container.get_text("\n").splitlines()]
        paragraphs = [line for line in raw_lines if len(line) >= 30]

    return title, "\n\n".join(paragraphs).strip()


def _parse_jina_reader_output(markdown_text: str, url: str) -> tuple[str, str]:
    """Parse title and clean story text from r.jina.ai reader output."""
    title = ""
    body_text = markdown_text

    title_match = re.search(r"^Title:\s*(.+)$", markdown_text, flags=re.MULTILINE)
    if title_match:
        title = title_match.group(1).strip()

    content_marker = "Markdown Content:"
    if content_marker in markdown_text:
        body_text = markdown_text.split(content_marker, 1)[1].strip()

    # Strip markdown links/images/formatting noise while keeping story prose
    body_text = re.sub(r"!\[[^\]]*\]\([^)]+\)", "", body_text)
    body_text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", body_text)
    lines = [
        line.strip()
        for line in body_text.splitlines()
        if len(line.strip()) >= 25 and not line.strip().startswith(("*", "-", "|", "#"))
    ]
    cleaned_body = "\n\n".join(lines).strip()
    if not title:
        parsed = urllib.parse.urlparse(url)
        title = parsed.path.strip("/").split("/")[-1] or parsed.netloc or "Untitled Story"
    return title, cleaned_body


def fetch_story(url: str, timeout: int = 22) -> tuple[str, str]:
    """Fetch story HTML using browser-impersonating fallbacks to handle 403 bot blocks."""
    errors: list[str] = []

    # Tier 1: curl_cffi with Chrome TLS fingerprint (best for Cloudflare / novel sites)
    if curl_requests is not None:
        try:
            resp = curl_requests.get(
                url,
                impersonate="chrome",
                headers={"Accept-Language": "en-US,en;q=0.9,hi;q=0.8"},
                timeout=timeout,
            )
            if resp.status_code == 200 and resp.text:
                title, body = extract_story_from_html(resp.text, url=url)
                if len(body) >= 40:
                    return title, body
            else:
                errors.append(f"curl_cffi HTTP {resp.status_code}")
        except Exception as exc:
            errors.append(f"curl_cffi: {exc}")

    # Tier 2: cloudscraper (handles Cloudflare JS challenges)
    if cloudscraper is not None:
        try:
            scraper = cloudscraper.create_scraper(
                browser={"browser": "chrome", "platform": "windows", "mobile": False}
            )
            resp = scraper.get(url, headers=REQUEST_HEADERS, timeout=timeout)
            if resp.status_code == 200 and resp.text:
                resp.encoding = resp.apparent_encoding or resp.encoding or "utf-8"
                title, body = extract_story_from_html(resp.text, url=url)
                if len(body) >= 40:
                    return title, body
            else:
                errors.append(f"cloudscraper HTTP {resp.status_code}")
        except Exception as exc:
            errors.append(f"cloudscraper: {exc}")

    # Tier 3: Standard requests
    try:
        resp = requests.get(url, headers=REQUEST_HEADERS, timeout=timeout)
        if resp.status_code == 200 and resp.text:
            resp.encoding = resp.apparent_encoding or resp.encoding or "utf-8"
            title, body = extract_story_from_html(resp.text, url=url)
            if len(body) >= 40:
                return title, body
        else:
            errors.append(f"requests HTTP {resp.status_code}")
    except Exception as exc:
        errors.append(f"requests: {exc}")

    # Tier 4: Jina Reader fallback (works when datacenter IPs get 403)
    try:
        jina_url = f"https://r.jina.ai/{url}"
        resp = requests.get(
            jina_url,
            headers={"User-Agent": REQUEST_HEADERS["User-Agent"], "Accept": "text/plain"},
            timeout=25,
        )
        if resp.status_code == 200 and resp.text:
            title, body = _parse_jina_reader_output(resp.text, url=url)
            if len(body) >= 40:
                return title, body
        else:
            errors.append(f"reader fallback HTTP {resp.status_code}")
    except Exception as exc:
        errors.append(f"reader fallback: {exc}")

    raise RuntimeError(
        "Site blocked automated access (" + "; ".join(errors[:3]) + "). "
        "You can copy the story text into the 'Paste Story Text' tab instead."
    )


def chunk_text(text: str, max_chars: int = 4200) -> list[str]:
    paragraphs = [p.strip() for p in re.split(r"\n{2,}", text) if p.strip()]
    chunks: list[str] = []
    current = ""

    def flush() -> None:
        nonlocal current
        if current.strip():
            chunks.append(current.strip())
            current = ""

    for para in paragraphs:
        if len(para) <= max_chars:
            if len(current) + len(para) + 2 <= max_chars:
                current = f"{current}\n\n{para}".strip()
            else:
                flush()
                current = para
        else:
            flush()
            sentences = re.split(r"(?<=[.!?।])\s+", para)
            for sent in sentences:
                if len(sent) > max_chars:
                    words = sent.split()
                    buf = ""
                    for w in words:
                        if len(buf) + len(w) + 1 <= max_chars:
                            buf = f"{buf} {w}".strip()
                        else:
                            if buf:
                                chunks.append(buf)
                            buf = w
                    if buf:
                        chunks.append(buf)
                elif len(current) + len(sent) + 1 <= max_chars:
                    current = f"{current} {sent}".strip()
                else:
                    flush()
                    current = sent
            flush()
    flush()
    return chunks


def translate_to_hindi(text: str) -> str:
    translator = GoogleTranslator(source="auto", target="hi")
    chunks = chunk_text(text, max_chars=4200)
    translated_parts: list[str] = []

    for idx, chunk in enumerate(chunks):
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                out = translator.translate(chunk)
                if out:
                    translated_parts.append(out.strip())
                break
            except Exception as exc:
                last_err = exc
                time.sleep(1.2 * (attempt + 1))
        else:
            raise RuntimeError(f"Translation failed on chunk {idx + 1}: {last_err}")

        if idx < len(chunks) - 1:
            time.sleep(0.25)

    return "\n\n".join(translated_parts).strip()


async def _synthesize_edge_tts_bytes(text: str, voice: str, speed: float) -> bytes:
    rate = speed_to_edge_rate(speed)
    communicate = edge_tts.Communicate(text=text, voice=voice, rate=rate)
    audio_chunks: list[bytes] = []
    async for chunk in communicate.stream():
        if chunk["type"] == "audio":
            audio_chunks.append(chunk["data"])
    return b"".join(audio_chunks)


def generate_hindi_audio_bytes(text: str, voice: str, speed: float) -> bytes:
    return asyncio.run(_synthesize_edge_tts_bytes(text=text, voice=voice, speed=speed))


def parse_selected_speeds(selected_labels: list[str], custom_speed: str) -> list[float]:
    speeds: list[float] = []
    for lbl in selected_labels or []:
        try:
            val = round(max(MIN_SPEED, min(MAX_SPEED, float(lbl.replace("x", "")))), 2)
            if val not in speeds:
                speeds.append(val)
        except ValueError:
            continue

    if custom_speed and custom_speed.strip():
        try:
            c = round(max(MIN_SPEED, min(MAX_SPEED, float(custom_speed.strip()))), 2)
            if c not in speeds:
                speeds.append(c)
        except ValueError:
            pass

    return sorted(speeds)


# ---------------------------------------------------------------------------
# Streamlit UI
# ---------------------------------------------------------------------------
st.set_page_config(page_title="Hindi Story Audio Studio", layout="wide")
st.title("Hindi Story Audio Studio")
st.caption(
    "Paste up to 60 story links (or paste story text directly if a site blocks bots). "
    "Each story is translated into Hindi and converted into downloadable Hindi MP3 audios at your chosen speeds."
)

col1, col2, col3 = st.columns([1.2, 1.8, 1])
with col1:
    voice_label = st.selectbox("Hindi Narrator Voice", list(HINDI_VOICES.keys()))
with col2:
    selected_speeds = st.multiselect(
        "Audio Speeds to Generate",
        options=PRESET_SPEEDS,
        default=["1.0x", "1.25x"],
    )
with col3:
    custom_speed = st.text_input("Optional Custom Speed (0.5–2.0)", placeholder="e.g. 1.15")

tab_links, tab_text = st.tabs(["From Story Links (Max 60)", "Paste Story Text Directly"])

with tab_links:
    raw_links = st.text_area(
        "Story Links (one per line, max 60 links)",
        height=180,
        placeholder="https://example.com/story-1\nhttps://example.com/story-2\n... (up to 60 links)",
    )

    parsed_urls, dropped_count = parse_story_links(raw_links, max_links=MAX_LINKS)
    if dropped_count > 0:
        st.warning(
            f"{len(parsed_urls) + dropped_count} links detected — max limit is {MAX_LINKS}. "
            f"The extra {dropped_count} link(s) will be skipped."
        )
    else:
        st.info(f"**{len(parsed_urls)} / {MAX_LINKS} links ready**")

    if st.button("Translate & Generate Hindi Audios", type="primary", use_container_width=True):
        speeds = parse_selected_speeds(selected_speeds, custom_speed)
        if not parsed_urls:
            st.error("Please paste at least one valid http:// or https:// story link.")
        elif not speeds:
            st.error("Please select at least one speed (or enter a custom speed between 0.5 and 2.0).")
        else:
            voice = HINDI_VOICES[voice_label]
            progress_bar = st.progress(0.0)
            status_text = st.empty()

            results: list[dict[str, Any]] = []
            zip_buf = io.BytesIO()

            with zipfile.ZipFile(zip_buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
                for idx, url in enumerate(parsed_urls, start=1):
                    status_text.markdown(f"**Story {idx}/{len(parsed_urls)}:** Fetching story...")
                    progress_bar.progress((idx - 1) / len(parsed_urls))
                    try:
                        title, body = fetch_story(url)
                        status_text.markdown(
                            f"**Story {idx}/{len(parsed_urls)}:** Translating *{title}* to Hindi..."
                        )
                        hindi_title = translate_to_hindi(title) if title else ""
                        hindi_body = translate_to_hindi(body)
                        full_hindi = (
                            f"{hindi_title}\n\n{hindi_body}".strip() if hindi_title else hindi_body
                        )

                        slug = slugify_filename(title)
                        prefix = f"{idx:02d}_{slug}"
                        txt_name = f"{prefix}_hindi.txt"
                        txt_content = (
                            f"Source URL: {url}\nOriginal Title: {title}\n"
                            f"Hindi Title: {hindi_title}\n\n{hindi_body}\n"
                        )
                        zf.writestr(txt_name, txt_content.encode("utf-8"))

                        audios: list[dict[str, Any]] = []
                        for spd in speeds:
                            spd_tag = f"{spd:.2f}x"
                            status_text.markdown(
                                f"**Story {idx}/{len(parsed_urls)}:** Generating Hindi audio ({spd_tag})..."
                            )
                            mp3_bytes = generate_hindi_audio_bytes(full_hindi, voice=voice, speed=spd)
                            mp3_name = f"{prefix}_hi_{spd_tag}.mp3"
                            zf.writestr(mp3_name, mp3_bytes)
                            audios.append(
                                {
                                    "speed_label": spd_tag,
                                    "filename": mp3_name,
                                    "data": mp3_bytes,
                                }
                            )

                        results.append(
                            {
                                "index": idx,
                                "url": url,
                                "title": title,
                                "hindi_title": hindi_title or title,
                                "hindi_text": full_hindi,
                                "txt_name": txt_name,
                                "txt_content": txt_content,
                                "audios": audios,
                                "error": "",
                            }
                        )
                    except Exception as exc:
                        results.append(
                            {
                                "index": idx,
                                "url": url,
                                "title": "",
                                "hindi_title": "",
                                "hindi_text": "",
                                "txt_name": "",
                                "txt_content": "",
                                "audios": [],
                                "error": str(exc),
                            }
                        )

                    progress_bar.progress(idx / len(parsed_urls))

            status_text.markdown("**Batch complete!**")
            st.session_state["batch_results"] = results
            st.session_state["batch_zip"] = zip_buf.getvalue()

with tab_text:
    manual_title = st.text_input("Story Title (optional)", placeholder="Chapter 1")
    manual_text = st.text_area("Paste Story Text Here", height=220)
    if st.button("Translate Pasted Text & Generate Audios", type="primary", use_container_width=True):
        speeds = parse_selected_speeds(selected_speeds, custom_speed)
        if not manual_text.strip():
            st.error("Please paste some story text first.")
        elif not speeds:
            st.error("Please select at least one speed.")
        else:
            voice = HINDI_VOICES[voice_label]
            with st.spinner("Translating to Hindi and generating MP3 audios..."):
                title = manual_title.strip() or "Pasted Story"
                hindi_title = translate_to_hindi(title)
                hindi_body = translate_to_hindi(manual_text.strip())
                full_hindi = f"{hindi_title}\n\n{hindi_body}".strip()

                slug = slugify_filename(title)
                txt_name = f"01_{slug}_hindi.txt"
                txt_content = f"Original Title: {title}\nHindi Title: {hindi_title}\n\n{hindi_body}\n"

                zip_buf = io.BytesIO()
                audios: list[dict[str, Any]] = []
                with zipfile.ZipFile(zip_buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
                    zf.writestr(txt_name, txt_content.encode("utf-8"))
                    for spd in speeds:
                        spd_tag = f"{spd:.2f}x"
                        mp3_bytes = generate_hindi_audio_bytes(full_hindi, voice=voice, speed=spd)
                        mp3_name = f"01_{slug}_hi_{spd_tag}.mp3"
                        zf.writestr(mp3_name, mp3_bytes)
                        audios.append({"speed_label": spd_tag, "filename": mp3_name, "data": mp3_bytes})

                st.session_state["batch_results"] = [
                    {
                        "index": 1,
                        "url": "Pasted Text",
                        "title": title,
                        "hindi_title": hindi_title or title,
                        "hindi_text": full_hindi,
                        "txt_name": txt_name,
                        "txt_content": txt_content,
                        "audios": audios,
                        "error": "",
                    }
                ]
                st.session_state["batch_zip"] = zip_buf.getvalue()

# Render persisted results across reruns
if st.session_state.get("batch_results"):
    results = st.session_state["batch_results"]
    done_cnt = sum(1 for r in results if not r["error"])
    err_cnt = len(results) - done_cnt

    st.divider()
    st.subheader(
        f"Results: {done_cnt} / {len(results)} stories ready"
        + (f" ({err_cnt} failed)" if err_cnt else "")
    )

    if done_cnt > 0 and st.session_state.get("batch_zip"):
        st.download_button(
            label="Download All Hindi Audios + Text (.zip)",
            data=st.session_state["batch_zip"],
            file_name="hindi_stories_audio_batch.zip",
            mime="application/zip",
            type="primary",
        )

    for item in results:
        if item["error"]:
            st.error(f"#{item['index']} ({item['url']}) — Failed: {item['error']}")
            continue

        with st.expander(f"#{item['index']} · {item['hindi_title']}", expanded=(item["index"] == 1)):
            st.caption(item["url"])
            for audio in item["audios"]:
                a_col, d_col = st.columns([4, 1.2])
                with a_col:
                    st.markdown(f"**Speed: {audio['speed_label']}**")
                    st.audio(audio["data"], format="audio/mp3")
                with d_col:
                    st.download_button(
                        label=f"Download {audio['speed_label']}",
                        data=audio["data"],
                        file_name=audio["filename"],
                        mime="audio/mpeg",
                        key=f"dl_{item['index']}_{audio['speed_label']}",
                    )

            st.download_button(
                label="Download Hindi Story (.txt)",
                data=item["txt_content"].encode("utf-8"),
                file_name=item["txt_name"],
                mime="text/plain",
                key=f"txt_{item['index']}",
            )
            st.text_area(
                "Hindi Translation Preview",
                value=item["hindi_text"][:2000] + ("..." if len(item["hindi_text"]) > 2000 else ""),
                height=160,
                key=f"prev_{item['index']}",
            )