#!/usr/bin/env python3
"""Local multi-platform web UI for downloading media with youtube-dl."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import shutil
import sys
import threading
import time
import uuid
import webbrowser

ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import youtube_dl  # noqa: E402
from youtube_dl.version import __version__ as YTDL_VERSION  # noqa: E402


def get_default_output_dir():
    """Return ~/Downloads/youtube-dl, creating it if missing."""
    target_dir = Path.home() / "Downloads" / "youtube-dl"
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return str(target_dir)


def find_ffmpeg():
    """Return path to ffmpeg if installed on PATH or standard Homebrew locations."""
    found = shutil.which("ffmpeg")
    if found:
        return found
    for candidate in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"):
        try:
            if Path(candidate).is_file():
                return candidate
        except OSError:
            pass
    return None


DEFAULT_OUTPUT_DIR = get_default_output_dir()
MAX_CONCURRENT_DOWNLOADS = 3

# Extensible platform registry: add custom extractors/handlers per platform here later.
PLATFORMS = [
    {
        "id": "auto",
        "name": "All / Auto",
        "badge": "Auto",
        "placeholder": "https://www.youtube.com/watch?v=...\nPaste one or multiple URLs (one per line)",
        "hint": "Automatically detects the platform from each URL.",
        "ready": True,
        "domains": [],
    },
    {
        "id": "youtube",
        "name": "YouTube",
        "badge": "YouTube",
        "placeholder": "https://www.youtube.com/watch?v=...\nhttps://youtu.be/...",
        "hint": "Supports 4K/1080p video, dubbed audio languages, subtitles, and playlists.",
        "ready": True,
        "domains": ["youtube.com", "youtu.be", "music.youtube.com"],
    },
    {
        "id": "facebook",
        "name": "Facebook",
        "badge": "Facebook",
        "placeholder": "https://www.facebook.com/watch/?v=...\nhttps://fb.watch/...",
        "hint": "Uses youtube-dl's Facebook extractor (dedicated adapter can be plugged in later).",
        "ready": True,
        "domains": ["facebook.com", "fb.watch", "m.facebook.com"],
    },
    {
        "id": "instagram",
        "name": "Instagram",
        "badge": "Instagram",
        "placeholder": "https://www.instagram.com/reel/...\nhttps://www.instagram.com/p/...",
        "hint": "Uses youtube-dl's Instagram extractor (dedicated adapter can be plugged in later).",
        "ready": True,
        "domains": ["instagram.com"],
    },
    {
        "id": "x",
        "name": "X / Twitter",
        "badge": "X",
        "placeholder": "https://x.com/.../status/...",
        "hint": "Uses youtube-dl's Twitter/X extractor.",
        "ready": True,
        "domains": ["twitter.com", "x.com"],
    },
]

JOBS_LOCK = threading.Lock()
NAMING_LOCK = threading.Lock()
ACTIVE_TARGET_STEMS = set()
JOBS = {}
JOB_ORDER = []
DOWNLOAD_EXECUTOR = ThreadPoolExecutor(max_workers=MAX_CONCURRENT_DOWNLOADS)


def detect_platform(url, selected_platform="auto"):
    """Detect platform metadata from URL or explicit user selection."""
    lowered = (url or "").lower()
    for plat in PLATFORMS:
        if any(domain in lowered for domain in plat["domains"]):
            return plat["id"], plat["badge"]
    if selected_platform and selected_platform != "auto":
        for plat in PLATFORMS:
            if plat["id"] == selected_platform:
                return plat["id"], plat["badge"]
    return "web", "Web"


def parse_urls(raw_input):
    """Split newline/whitespace-separated URLs while preserving order and removing duplicates."""
    if isinstance(raw_input, list):
        candidates = []
        for item in raw_input:
            candidates.extend(re.split(r"[\r\n]+", str(item or "")))
    else:
        candidates = re.split(r"[\r\n]+", str(raw_input or ""))

    seen = set()
    urls = []
    for line in candidates:
        cleaned = line.strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        urls.append(cleaned)
    return urls


class JobLogger:
    """Capture youtube-dl log output into a job record."""

    def __init__(self, job_id):
        self.job_id = job_id

    def _append(self, level, msg):
        line = f"[{level}] {msg}" if level else str(msg)
        with JOBS_LOCK:
            job = JOBS.get(self.job_id)
            if job is not None:
                job["logs"].append(line)
                if len(job["logs"]) > 200:
                    job["logs"] = job["logs"][-200:]

    def debug(self, msg):
        text = str(msg)
        if text.startswith("[download]") and "%" in text:
            return
        self._append("", text)

    def warning(self, msg):
        self._append("WARN", msg)

    def error(self, msg):
        self._append("ERROR", msg)


def estimate_size_bytes(fmt, duration):
    """Return (size_bytes, is_approx) for a youtube-dl format entry."""
    exact = fmt.get("filesize")
    if exact:
        return int(exact), False
    approx = fmt.get("filesize_approx")
    if approx:
        return int(approx), True
    tbr = fmt.get("tbr") or fmt.get("vbr") or fmt.get("abr")
    if tbr and duration:
        return int((float(tbr) * 1000.0 / 8.0) * float(duration)), True
    return None, False


def _pick_best_audio(audio_formats, preferred_ext=None, language=None):
    """Pick the highest-bitrate audio-only format, optionally filtering by language/ext."""
    candidates = audio_formats
    if language:
        lang_matches = [f for f in audio_formats if f.get("language") == language]
        if lang_matches:
            candidates = lang_matches
    if not candidates:
        return None
    if preferred_ext:
        matching = [f for f in candidates if f.get("ext") == preferred_ext]
        if matching:
            return matching[0]
    return candidates[0]


def _collect_audio_languages(audio_formats, duration):
    """Extract sorted audio languages and per-language best sizes."""
    lang_pref = {}
    for fmt in audio_formats:
        lang = fmt.get("language")
        if not lang:
            continue
        pref = fmt.get("language_preference")
        pref_val = pref if pref is not None else -1
        if lang not in lang_pref or pref_val > lang_pref[lang]:
            lang_pref[lang] = pref_val

    ordered_langs = sorted(lang_pref.keys(), key=lambda c: (-lang_pref[c], c))
    audio_languages = []
    sizes_by_lang = {}
    for code in ordered_langs:
        label = f"{code} (Default)" if lang_pref[code] > 0 else code
        audio_languages.append({"code": code, "label": label})
        best_any = _pick_best_audio(audio_formats, None, code)
        best_m4a = _pick_best_audio(audio_formats, "m4a", code)
        best_webm = _pick_best_audio(audio_formats, "webm", code)
        sizes_by_lang[code] = {
            "any": list(estimate_size_bytes(best_any, duration)) if best_any else [None, False],
            "m4a": list(estimate_size_bytes(best_m4a, duration)) if best_m4a else [None, False],
            "webm": list(estimate_size_bytes(best_webm, duration)) if best_webm else [None, False],
        }
    return audio_languages, sizes_by_lang


def _collect_subtitle_languages(info):
    """Extract manual and auto-generated subtitle language options."""
    subs = info.get("subtitles") or {}
    auto_subs = info.get("automatic_captions") or {}
    items = []
    seen = set()
    for code in sorted(subs.keys()):
        if code == "live_chat":
            continue
        seen.add(code)
        items.append({"code": code, "auto": False, "label": code})
    for code in sorted(auto_subs.keys()):
        if code == "live_chat" or code in seen:
            continue
        items.append({"code": code, "auto": True, "label": f"{code} (auto)"})
    return items


def _codec_hint(vcodec):
    """Return a concise human-readable video codec / player compatibility hint."""
    vc = (vcodec or "").lower()
    if vc.startswith("avc") or "h264" in vc:
        return "H.264 (QuickTime OK)"
    if vc.startswith("hev") or vc.startswith("hvc"):
        return "HEVC (QuickTime OK)"
    if vc.startswith("vp9") or vc.startswith("vp09"):
        return "VP9 (use VLC/IINA)"
    if vc.startswith("av01"):
        return "AV1 (use VLC/IINA)"
    return vcodec or ""


def categorize_formats(raw_formats, duration):
    """Build Audio, Video, and Other tables with estimated file sizes."""
    has_ffmpeg = find_ffmpeg() is not None
    audio_raw = []
    combined_raw = []
    video_only_raw = []

    for fmt in raw_formats or []:
        vcodec = fmt.get("vcodec") or ""
        acodec = fmt.get("acodec") or ""
        ext = (fmt.get("ext") or "").lower()
        if ext == "mhtml" or fmt.get("format_note") == "storyboard":
            continue
        if vcodec == "none" and acodec != "none":
            audio_raw.append(fmt)
        elif vcodec != "none" and acodec == "none":
            video_only_raw.append(fmt)
        elif vcodec != "none" and acodec != "none":
            combined_raw.append(fmt)

    audio_raw.sort(
        key=lambda f: (
            f.get("language_preference") if f.get("language_preference") is not None else 0,
            f.get("abr") or f.get("tbr") or 0,
        ),
        reverse=True,
    )
    best_audio = _pick_best_audio(audio_raw)
    best_m4a = _pick_best_audio(audio_raw, "m4a")
    best_webm = _pick_best_audio(audio_raw, "webm")
    audio_languages, audio_sizes_by_lang = _collect_audio_languages(audio_raw, duration)

    video_items = []
    seen_video_keys = set()

    combined_sorted = sorted(
        combined_raw,
        key=lambda f: (f.get("height") or 0, 1 if f.get("ext") == "mp4" else 0, f.get("tbr") or 0),
        reverse=True,
    )
    for fmt in combined_sorted:
        height = fmt.get("height")
        ext = fmt.get("ext") or "mp4"
        res_label = f"{height}p" if height else (fmt.get("format_note") or "Video")
        size_bytes, is_approx = estimate_size_bytes(fmt, duration)
        key = (res_label, ext, "single")
        if key in seen_video_keys:
            continue
        seen_video_keys.add(key)
        hint = _codec_hint(fmt.get("vcodec"))
        video_items.append(
            {
                "file_type": f"{res_label} (.{ext})",
                "format_label": f"Single file • {hint}" if hint else "Single file",
                "format_id": fmt.get("format_id") or "",
                "preset": "",
                "size_bytes": size_bytes,
                "size_approx": is_approx,
                "height": height or 0,
                "ext_rank": 1 if ext == "mp4" else 0,
                "requires_ffmpeg": False,
            }
        )

    video_only_sorted = sorted(
        video_only_raw,
        key=lambda f: (
            f.get("height") or 0,
            1 if f.get("ext") == "mp4" else 0,
            1 if "avc" in (f.get("vcodec") or "").lower() else 0,
            f.get("tbr") or 0,
        ),
        reverse=True,
    )
    for fmt in video_only_sorted:
        height = fmt.get("height")
        ext = fmt.get("ext") or "mp4"
        res_label = f"{height}p" if height else (fmt.get("format_note") or "Video")
        key = (res_label, ext, "merged")
        if key in seen_video_keys or (res_label, ext, "single") in seen_video_keys:
            continue
        seen_video_keys.add(key)

        paired_audio = best_m4a if ext == "mp4" else (best_webm if ext == "webm" else best_audio)
        vid_size, vid_approx = estimate_size_bytes(fmt, duration)
        aud_size, aud_approx = estimate_size_bytes(paired_audio, duration) if paired_audio else (None, False)
        if vid_size is not None and aud_size is not None:
            total_size = vid_size + aud_size
            is_approx = vid_approx or aud_approx
        else:
            total_size = vid_size
            is_approx = True if vid_size is not None else False

        vid_id = fmt.get("format_id") or ""
        aud_id = paired_audio.get("format_id") if paired_audio else "bestaudio"
        combined_id = f"{vid_id}+{aud_id}" if vid_id else "bestvideo+bestaudio/best"
        hint = _codec_hint(fmt.get("vcodec"))
        fmt_desc = f"Auto • {hint}" if hint else "Auto"
        video_items.append(
            {
                "file_type": f"{res_label} (.{ext})",
                "format_label": fmt_desc if has_ffmpeg else f"Needs ffmpeg ({hint or 'Video+Audio'})",
                "format_id": combined_id,
                "video_id": vid_id,
                "ext": ext,
                "vid_size": vid_size,
                "vid_approx": vid_approx,
                "preset": "",
                "size_bytes": total_size,
                "size_approx": is_approx,
                "height": height or 0,
                "ext_rank": 1 if ext == "mp4" else 0,
                "requires_ffmpeg": True,
            }
        )

    video_items.sort(key=lambda item: (item["height"], item["ext_rank"], 0 if item["requires_ffmpeg"] else 1), reverse=True)

    audio_items = []
    if audio_raw or combined_raw:
        mp3_size = int((192.0 * 1000.0 / 8.0) * float(duration)) if duration else None
        audio_items.append(
            {
                "file_type": "MP3 - 192kbps (.mp3)",
                "format_label": "Auto" if has_ffmpeg else "Needs ffmpeg",
                "format_id": "",
                "preset": "audio_mp3",
                "size_bytes": mp3_size,
                "size_approx": True if mp3_size else False,
                "requires_ffmpeg": True,
            }
        )

    for fmt in audio_raw:
        ext = fmt.get("ext") or "m4a"
        abr = fmt.get("abr") or fmt.get("tbr")
        bitrate = f"{int(round(abr))}kbps" if abr else (fmt.get("format_note") or "Audio")
        lang = fmt.get("language") or ""
        fmt_id = fmt.get("format_id") or ""
        selector = f"[format_id={fmt_id}][language={lang}]" if (fmt_id and lang) else fmt_id
        size_bytes, is_approx = estimate_size_bytes(fmt, duration)
        audio_items.append(
            {
                "file_type": f"{bitrate} (.{ext})" + (f" [{lang}]" if lang else ""),
                "format_label": f"Lang: {lang} • ID {fmt_id}" if lang else f"ID {fmt_id}",
                "format_id": selector,
                "language": lang,
                "preset": "",
                "size_bytes": size_bytes,
                "size_approx": is_approx,
                "requires_ffmpeg": False,
            }
        )

    other_items = []
    for fmt in raw_formats or []:
        ext = fmt.get("ext") or "?"
        height = fmt.get("height")
        vcodec = fmt.get("vcodec") or "unknown"
        acodec = fmt.get("acodec") or "unknown"
        if vcodec == "none" and acodec != "none":
            kind = "Audio only"
            label = f"{int(round(fmt.get('abr')))}kbps (.{ext})" if fmt.get("abr") else f"Audio (.{ext})"
        elif vcodec != "none" and acodec == "none":
            kind = "Video only"
            label = f"{height}p (.{ext})" if height else f"{fmt.get('format_note') or 'Video'} (.{ext})"
        elif vcodec != "none" and acodec != "none":
            kind = "Video + Audio"
            label = f"{height}p (.{ext})" if height else f"{fmt.get('format_note') or 'Media'} (.{ext})"
        else:
            kind = fmt.get("format_note") or "Other"
            label = f"{kind} (.{ext})"
        lang = fmt.get("language") or ""
        fmt_id = fmt.get("format_id") or ""
        selector = f"[format_id={fmt_id}][language={lang}]" if (fmt_id and lang) else fmt_id
        size_bytes, is_approx = estimate_size_bytes(fmt, duration)
        other_items.append(
            {
                "file_type": label + (f" [{lang}]" if lang else ""),
                "format_label": f"{kind} • {lang + ' • ' if lang else ''}ID {fmt_id}",
                "format_id": selector,
                "preset": "",
                "size_bytes": size_bytes,
                "size_approx": is_approx,
                "requires_ffmpeg": False,
            }
        )

    return {
        "video": video_items,
        "audio": audio_items,
        "other": other_items,
        "audio_languages": audio_languages,
        "audio_sizes_by_lang": audio_sizes_by_lang,
    }


def build_ydl_opts(
    preset,
    custom_format,
    output_dir,
    noplaylist,
    audio_lang="",
    sub_lang="",
    sub_auto=False,
    progress_hook=None,
    logger=None,
):
    """Build YoutubeDL options dictionary from UI settings."""
    out_dir = Path(output_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    opts = {
        "outtmpl": str(out_dir / "%(title)s-%(id)s.%(ext)s"),
        "noplaylist": bool(noplaylist),
        "nocheckcertificate": False,
        "ignoreerrors": False,
    }
    ffmpeg_path = find_ffmpeg()
    if ffmpeg_path:
        opts["ffmpeg_location"] = ffmpeg_path
    if logger is not None:
        opts["logger"] = logger
    if progress_hook is not None:
        opts["progress_hooks"] = [progress_hook]

    lang_filter = f"[language={audio_lang.strip()}]" if audio_lang and audio_lang.strip() else ""

    if custom_format:
        opts["format"] = custom_format.strip()
    elif preset == "best_merge":
        opts["format"] = (
            f"bestvideo+bestaudio{lang_filter}/bestvideo+bestaudio/best"
            if lang_filter
            else "bestvideo+bestaudio/best"
        )
    elif preset == "1080p_mp4":
        opts["format"] = (
            f"bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]{lang_filter}/"
            f"bestvideo[height<=1080]+bestaudio{lang_filter}/"
            "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=1080]+bestaudio/best[height<=1080]/best"
        )
    elif preset == "720p_mp4":
        opts["format"] = (
            f"bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]{lang_filter}/"
            "best[height<=720][ext=mp4]/bestvideo[height<=720]+bestaudio/best[height<=720]/best"
        )
    elif preset == "mp4":
        opts["format"] = (
            f"bestvideo[ext=mp4]+bestaudio[ext=m4a]{lang_filter}/"
            f"bestvideo[ext=mp4]+bestaudio{lang_filter}/"
            "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best"
        )
    elif preset == "audio_mp3":
        opts["format"] = f"bestaudio{lang_filter}/bestaudio/best" if lang_filter else "bestaudio/best"
        opts["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }
        ]
    elif preset == "audio_best":
        opts["format"] = f"bestaudio{lang_filter}/bestaudio/best" if lang_filter else "bestaudio/best"
    else:
        opts["format"] = f"best{lang_filter}/best" if lang_filter else "best"

    if sub_lang and sub_lang.strip():
        clean_sub = sub_lang.strip()
        if sub_auto:
            opts["writeautomaticsub"] = True
        else:
            opts["writesubtitles"] = True
        opts["subtitleslangs"] = [clean_sub]
        opts["subtitlesformat"] = "srt/vtt/best"

    return opts


def reserve_unique_stem(parent_dir, base_stem, check_exts):
    """Return a non-colliding filename stem (base, base-1, base-2, ...) and reserve it."""
    exts = [e for e in check_exts if e]
    with NAMING_LOCK:
        idx = 0
        while True:
            candidate = base_stem if idx == 0 else f"{base_stem}-{idx}"
            key = str(parent_dir / candidate)
            exists = key in ACTIVE_TARGET_STEMS or any(
                (parent_dir / f"{candidate}{ext}").exists()
                or (parent_dir / f"{candidate}{ext}.part").exists()
                for ext in exts
            )
            if not exists:
                ACTIVE_TARGET_STEMS.add(key)
                return candidate, key
            idx += 1


def _resolve_unique_outtmpl(opts, url, preset, custom_format):
    """Probe target filename and update opts['outtmpl'] to name-1 if a file already exists."""
    probe_opts = {
        "outtmpl": opts["outtmpl"],
        "noplaylist": opts.get("noplaylist", True),
        "nocheckcertificate": opts.get("nocheckcertificate", False),
        "format": opts.get("format", "best"),
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
    }
    if opts.get("ffmpeg_location"):
        probe_opts["ffmpeg_location"] = opts["ffmpeg_location"]

    with youtube_dl.YoutubeDL(probe_opts) as probe:
        info = probe.extract_info(url, download=False)

    if not isinstance(info, dict) or info.get("_type") == "playlist":
        return None, None

    prepared = Path(probe.prepare_filename(info))
    check_exts = {prepared.suffix}
    if preset == "audio_mp3":
        check_exts.add(".mp3")
    elif "+" in (custom_format or "") or preset in ("best_merge", "mp4", "1080p_mp4", "720p_mp4"):
        check_exts.update({".mp4", ".mkv", ".webm"})

    unique_stem, reserved_key = reserve_unique_stem(prepared.parent, prepared.stem, check_exts)
    if unique_stem != prepared.stem:
        escaped_stem = unique_stem.replace("%", "%%")
        opts["outtmpl"] = str(prepared.parent / f"{escaped_stem}.%(ext)s")
    return reserved_key, info.get("title")


def run_download_job(
    job_id,
    url,
    preset,
    custom_format,
    output_dir,
    noplaylist,
    audio_lang="",
    sub_lang="",
    sub_auto=False,
):
    """Execute a download job inside the bounded thread pool."""
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if job is None:
            return
        job["status"] = "extracting"

    def progress_hook(data):
        status = data.get("status")
        with JOBS_LOCK:
            current = JOBS.get(job_id)
            if current is None:
                return
            if status == "downloading":
                current["status"] = "downloading"
                downloaded = data.get("downloaded_bytes") or 0
                total = data.get("total_bytes") or data.get("total_bytes_estimate") or 0
                current["downloaded_bytes"] = downloaded
                current["total_bytes"] = total
                current["percent"] = round((downloaded / total) * 100, 1) if total else None
                current["speed"] = data.get("speed")
                current["eta"] = data.get("eta")
                if data.get("filename"):
                    current["filename"] = data["filename"]
            elif status == "finished":
                current["status"] = "postprocessing"
                current["percent"] = 100.0
                if data.get("filename"):
                    current["filename"] = data["filename"]

    logger = JobLogger(job_id)
    reserved_key = None
    try:
        opts = build_ydl_opts(
            preset=preset,
            custom_format=custom_format,
            output_dir=output_dir,
            noplaylist=noplaylist,
            audio_lang=audio_lang,
            sub_lang=sub_lang,
            sub_auto=sub_auto,
            progress_hook=progress_hook,
            logger=logger,
        )
        reserved_key, probed_title = _resolve_unique_outtmpl(opts, url, preset, custom_format)
        if probed_title:
            with JOBS_LOCK:
                if job_id in JOBS:
                    JOBS[job_id]["title"] = probed_title

        with youtube_dl.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            title = info.get("title") if isinstance(info, dict) else None
            filename = (
                ydl.prepare_filename(info)
                if isinstance(info, dict) and info.get("_type") != "playlist"
                else None
            )
            if preset == "audio_mp3" and filename:
                filename = str(Path(filename).with_suffix(".mp3"))
        with JOBS_LOCK:
            current = JOBS[job_id]
            if title:
                current["title"] = title
            if filename:
                current["filename"] = filename
            current["status"] = "finished"
            current["percent"] = 100.0
            current["finished_at"] = time.time()
    except Exception as exc:
        with JOBS_LOCK:
            current = JOBS[job_id]
            current["status"] = "error"
            current["error"] = str(exc)
            current["finished_at"] = time.time()
    finally:
        if reserved_key:
            with NAMING_LOCK:
                ACTIVE_TARGET_STEMS.discard(reserved_key)


def inspect_url(url, noplaylist=True, platform="auto"):
    """Fetch metadata and categorized formats with sizes without downloading."""
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": bool(noplaylist),
        "skip_download": True,
    }
    with youtube_dl.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)

    if not isinstance(info, dict):
        raise ValueError("Could not extract metadata for this URL.")

    duration = info.get("duration")
    is_playlist = info.get("_type") == "playlist"
    if is_playlist:
        tabs = {
            "video": [],
            "audio": [],
            "other": [],
            "audio_languages": [],
            "audio_sizes_by_lang": {},
        }
        subtitle_languages = []
    else:
        tabs = categorize_formats(info.get("formats") or [], duration)
        subtitle_languages = _collect_subtitle_languages(info)

    plat_id, plat_badge = detect_platform(url, platform)
    return {
        "url": url,
        "platform": plat_id,
        "platform_badge": plat_badge,
        "title": info.get("title") or url,
        "uploader": info.get("uploader") or "",
        "duration": duration,
        "thumbnail": info.get("thumbnail") or "",
        "is_playlist": is_playlist,
        "entry_count": len(info.get("entries") or []) if is_playlist else 1,
        "has_ffmpeg": find_ffmpeg() is not None,
        "audio_languages": tabs.pop("audio_languages", []),
        "audio_sizes_by_lang": tabs.pop("audio_sizes_by_lang", {}),
        "subtitle_languages": subtitle_languages,
        "tabs": tabs,
    }


def enqueue_downloads(urls, preset, custom_format, output_dir, noplaylist, audio_lang="", sub_lang="", sub_auto=False, title_hint="", selected_platform="auto"):
    """Validate and enqueue one or more download jobs."""
    requires_merge = ("+" in (custom_format or "")) or (
        preset in ("best_merge", "1080p_mp4", "720p_mp4", "mp4", "audio_mp3")
    )
    if requires_merge and find_ffmpeg() is None:
        raise ValueError(
            "ffmpeg is not installed, so merged Video+Audio or MP3 downloads cannot be combined. "
            "Install it with `brew install ffmpeg`, or pick 'Best (Single file)'."
        )

    job_ids = []
    for url in urls:
        plat_id, plat_badge = detect_platform(url, selected_platform)
        job_id = uuid.uuid4().hex[:10]
        with JOBS_LOCK:
            JOBS[job_id] = {
                "id": job_id,
                "url": url,
                "platform": plat_id,
                "platform_badge": plat_badge,
                "preset": preset,
                "custom_format": custom_format,
                "output_dir": output_dir,
                "noplaylist": noplaylist,
                "audio_lang": audio_lang,
                "sub_lang": sub_lang,
                "sub_auto": sub_auto,
                "title": title_hint if (len(urls) == 1 and title_hint) else url,
                "status": "queued",
                "percent": None,
                "downloaded_bytes": 0,
                "total_bytes": 0,
                "speed": None,
                "eta": None,
                "filename": None,
                "error": None,
                "logs": [],
                "created_at": time.time(),
            }
            JOB_ORDER.append(job_id)
        job_ids.append(job_id)
        DOWNLOAD_EXECUTOR.submit(
            run_download_job,
            job_id,
            url,
            preset,
            custom_format,
            output_dir,
            noplaylist,
            audio_lang,
            sub_lang,
            sub_auto,
        )
    return job_ids


HTML_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Media Downloader</title>
  <style>
    :root {
      --bg: #f1f5f9;
      --card: #ffffff;
      --border: #e2e8f0;
      --text: #0f172a;
      --muted: #64748b;
      --primary: #0f172a;
      --accent: #2563eb;
      --green: #16a34a;
      --green-hover: #15803d;
      --danger: #dc2626;
      --tab-active: #f8fafc;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
      padding: 24px 16px 56px;
    }
    .container { max-width: 920px; margin: 0 auto; }
    header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 16px;
      flex-wrap: wrap;
      gap: 10px;
    }
    .brand { display: flex; align-items: center; gap: 10px; }
    .brand-logo {
      width: 34px;
      height: 34px;
      border-radius: 9px;
      background: linear-gradient(135deg, #2563eb, #16a34a);
      color: #ffffff;
      display: grid;
      place-items: center;
      font-weight: 800;
      font-size: 1rem;
    }
    h1 { margin: 0; font-size: 1.35rem; letter-spacing: -0.02em; }
    .meta { color: var(--muted); font-size: 0.85rem; }

    .platform-bar {
      display: flex;
      gap: 8px;
      flex-wrap: wrap;
      margin-bottom: 14px;
    }
    .plat-pill {
      background: #ffffff;
      color: #475569;
      border: 1px solid var(--border);
      border-radius: 999px;
      padding: 7px 14px;
      font-size: 0.86rem;
      font-weight: 600;
      cursor: pointer;
      transition: all 0.15s ease;
    }
    .plat-pill:hover { border-color: #94a3b8; color: var(--text); }
    .plat-pill.active {
      background: var(--primary);
      color: #ffffff;
      border-color: var(--primary);
    }

    .banner {
      background: #fffbeb;
      border: 1px solid #fde68a;
      color: #92400e;
      padding: 10px 14px;
      border-radius: 10px;
      font-size: 0.86rem;
      margin-bottom: 14px;
    }
    .card {
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 20px;
      margin-bottom: 16px;
      box-shadow: 0 1px 3px rgba(15, 23, 42, 0.05);
    }
    label {
      display: block;
      font-size: 0.82rem;
      color: var(--muted);
      margin-bottom: 6px;
      font-weight: 600;
    }
    textarea, input[type="text"], select {
      width: 100%;
      padding: 10px 12px;
      border-radius: 8px;
      border: 1px solid #cbd5e1;
      background: #ffffff;
      color: var(--text);
      font-size: 0.94rem;
      font-family: inherit;
    }
    textarea {
      resize: vertical;
      min-height: 70px;
      line-height: 1.45;
    }
    textarea:focus, input:focus, select:focus {
      outline: 2px solid var(--accent);
      outline-offset: 1px;
    }
    .input-head {
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 6px;
      gap: 8px;
      flex-wrap: wrap;
    }
    .input-head label { margin-bottom: 0; }
    .url-counter {
      font-size: 0.78rem;
      font-weight: 600;
      color: var(--accent);
      background: #eff6ff;
      padding: 2px 8px;
      border-radius: 999px;
    }
    .actions-bar {
      display: flex;
      gap: 10px;
      margin-top: 12px;
      flex-wrap: wrap;
      align-items: end;
    }
    .actions-bar .preset-wrap { min-width: 220px; flex: 1; }
    .settings-grid {
      display: grid;
      grid-template-columns: 1.3fr auto;
      gap: 14px;
      align-items: end;
      margin-top: 14px;
      padding-top: 14px;
      border-top: 1px solid #f1f5f9;
    }
    @media (max-width: 640px) {
      .settings-grid { grid-template-columns: 1fr; }
    }
    .checkbox {
      display: flex;
      align-items: center;
      gap: 8px;
      color: var(--text);
      font-size: 0.87rem;
      cursor: pointer;
      margin: 0;
      padding-bottom: 10px;
      font-weight: 500;
    }
    button {
      padding: 10px 16px;
      border: none;
      border-radius: 8px;
      font-size: 0.9rem;
      font-weight: 600;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 6px;
      transition: background 0.15s ease;
    }
    button.primary { background: var(--primary); color: #ffffff; }
    button.primary:hover { background: #1e293b; }
    button.secondary { background: #e2e8f0; color: #0f172a; }
    button.secondary:hover { background: #cbd5e1; }
    button.ghost { background: transparent; color: var(--muted); padding: 6px 10px; font-size: 0.82rem; border: 1px solid var(--border); }
    button.ghost:hover { background: #f8fafc; color: var(--text); }
    button.dl-btn { background: var(--green); color: #ffffff; padding: 8px 16px; font-size: 0.88rem; }
    button.dl-btn:hover { background: var(--green-hover); }
    button.dl-btn:disabled { background: #cbd5e1; color: #475569; }
    button:disabled { opacity: 0.7; cursor: not-allowed; }

    .video-preview {
      display: flex;
      gap: 16px;
      align-items: center;
      margin-bottom: 16px;
      flex-wrap: wrap;
    }
    .video-preview img {
      width: 150px;
      height: 84px;
      object-fit: cover;
      border-radius: 8px;
      border: 1px solid var(--border);
      background: #e2e8f0;
    }
    .video-title { font-weight: 700; font-size: 1.03rem; margin-bottom: 4px; }

    .lang-bar {
      display: flex;
      gap: 14px;
      flex-wrap: wrap;
      margin-bottom: 14px;
      padding: 12px;
      background: #f8fafc;
      border: 1px solid var(--border);
      border-radius: 8px;
    }
    .lang-bar > div { flex: 1; min-width: 200px; }

    .tabs {
      display: flex;
      border-bottom: 1px solid var(--border);
      margin: 0;
      padding: 0;
      gap: 4px;
    }
    .tab-btn {
      background: transparent;
      color: #475569;
      border: 1px solid transparent;
      border-bottom: none;
      border-radius: 8px 8px 0 0;
      padding: 10px 18px;
      font-weight: 600;
      font-size: 0.92rem;
      margin-bottom: -1px;
    }
    .tab-btn:hover { background: #f8fafc; }
    .tab-btn.active {
      background: var(--tab-active);
      border-color: var(--border);
      border-bottom-color: var(--tab-active);
      color: #0f172a;
    }
    .tab-btn.active .tab-icon { color: #e11d48; }

    .table-wrap {
      border: 1px solid var(--border);
      border-top: none;
      border-radius: 0 0 8px 8px;
      overflow-x: auto;
    }
    table { width: 100%; border-collapse: collapse; background: #ffffff; }
    th, td {
      text-align: left;
      padding: 12px 14px;
      border-bottom: 1px solid var(--border);
      border-right: 1px solid var(--border);
      font-size: 0.92rem;
    }
    th:last-child, td:last-child { border-right: none; }
    tr:last-child td { border-bottom: none; }
    th { font-weight: 600; font-size: 0.82rem; color: #475569; background: #f8fafc; }
    .size-cell { font-weight: 700; white-space: nowrap; }
    .muted-note { color: var(--muted); font-size: 0.85rem; }

    .job {
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 14px;
      margin-top: 12px;
      background: #f8fafc;
    }
    .job-head {
      display: flex;
      justify-content: space-between;
      gap: 10px;
      align-items: center;
      flex-wrap: wrap;
    }
    .job-title-wrap { display: flex; align-items: center; gap: 8px; flex: 1; min-width: 200px; flex-wrap: wrap; }
    .job-title { font-weight: 600; word-break: break-word; font-size: 0.94rem; }
    .plat-tag {
      font-size: 0.7rem;
      font-weight: 700;
      padding: 2px 7px;
      border-radius: 6px;
      background: #e2e8f0;
      color: #334155;
      text-transform: uppercase;
    }
    .badge {
      font-size: 0.72rem;
      padding: 3px 9px;
      border-radius: 999px;
      text-transform: uppercase;
      font-weight: 700;
      background: #e2e8f0;
      color: #334155;
    }
    .badge.finished { background: #dcfce7; color: #166534; }
    .badge.error { background: #fee2e2; color: #991b1b; }
    .badge.downloading, .badge.extracting, .badge.postprocessing {
      background: #dbeafe;
      color: #1d4ed8;
    }
    .progress-wrap {
      height: 8px;
      background: #e2e8f0;
      border-radius: 999px;
      overflow: hidden;
      margin: 10px 0 6px;
    }
    .progress-bar {
      height: 100%;
      background: var(--green);
      width: 0%;
      transition: width 0.2s ease;
    }
    .job-sub { font-size: 0.82rem; color: var(--muted); word-break: break-all; }
    .error-text { color: #b91c1c; font-size: 0.84rem; margin-top: 6px; white-space: pre-wrap; }
    .job-actions { display: flex; gap: 8px; margin-top: 8px; align-items: center; }
    details { margin-top: 8px; }
    summary { cursor: pointer; font-size: 0.8rem; color: var(--muted); }
    pre {
      background: #0f172a;
      color: #e2e8f0;
      padding: 10px;
      border-radius: 6px;
      overflow-x: auto;
      font-size: 0.78rem;
      max-height: 180px;
      margin: 8px 0 0;
    }
  </style>
</head>
<body>
  <div class="container">
    <header>
      <div class="brand">
        <div class="brand-logo">↓</div>
        <div>
          <h1>Media Downloader</h1>
          <div class="meta" id="platform-hint">Loading...</div>
        </div>
      </div>
      <div class="meta" id="version-meta">Loading...</div>
    </header>

    <div class="platform-bar" id="platform-bar"></div>

    <div class="banner" id="ffmpeg-banner" style="display: none;">
      <strong>ffmpeg not found.</strong> Only <strong>Best (Single file)</strong> formats and raw audio work without merging. For 1080p/4K merging or MP3 conversion, run <code>brew install ffmpeg</code>.
    </div>

    <div class="card">
      <form id="lookup-form">
        <div class="input-head">
          <label for="url">Paste 1 URL (to choose format &amp; size) or Multiple URLs (one per line)</label>
          <span class="url-counter" id="url-counter" style="display: none;"></span>
        </div>
        <textarea id="url" placeholder="https://www.youtube.com/watch?v=...&#10;Paste one or multiple URLs (one per line)" required></textarea>

        <div class="actions-bar">
          <button type="submit" class="primary" id="fetch-btn">Get Formats &amp; Sizes</button>
          <div class="preset-wrap">
            <label for="batch-preset">Quick / Multi-Download Quality</label>
            <select id="batch-preset">
              <option value="best">Best (Single file — no ffmpeg needed)</option>
              <option value="1080p_mp4">1080p MP4 (Video + Audio)</option>
              <option value="720p_mp4">720p MP4 (Video + Audio)</option>
              <option value="best_merge">Best Available (Video + Audio)</option>
              <option value="audio_mp3">Audio Only (MP3 192kbps)</option>
            </select>
          </div>
          <button type="button" class="dl-btn" id="multi-dl-btn">⬇ Download Now</button>
          <button type="button" class="ghost" id="clear-input-btn">Clear Input</button>
        </div>

        <div class="settings-grid">
          <div>
            <label for="output_dir">Save To Folder</label>
            <input id="output_dir" type="text" />
          </div>
          <label class="checkbox">
            <input id="noplaylist" type="checkbox" checked />
            Single video only (skip playlist)
          </label>
        </div>
      </form>
    </div>

    <div class="card" id="formats-card" style="display: none;">
      <div id="lookup-status" class="muted-note"></div>

      <div id="formats-content" style="display: none;">
        <div class="video-preview">
          <img id="video-thumb" alt="Thumbnail" style="display: none;" />
          <div>
            <div class="video-title" id="video-title"></div>
            <div class="meta" id="video-meta"></div>
          </div>
        </div>

        <div id="playlist-box" style="display: none; margin-bottom: 12px;">
          <button type="button" class="dl-btn" id="download-playlist-btn">⬇ Download Playlist (Best)</button>
        </div>

        <div class="lang-bar" id="lang-bar" style="display: none;">
          <div id="audio-lang-wrap" style="display: none;">
            <label for="audio-lang">Audio Language</label>
            <select id="audio-lang"></select>
          </div>
          <div id="sub-lang-wrap" style="display: none;">
            <label for="sub-lang">Subtitles Language (optional)</label>
            <select id="sub-lang"></select>
          </div>
        </div>

        <div id="tabs-section">
          <div class="tabs" role="tablist">
            <button type="button" class="tab-btn" data-tab="audio"><span class="tab-icon">♫</span> Audio</button>
            <button type="button" class="tab-btn active" data-tab="video"><span class="tab-icon">▶</span> Video</button>
            <button type="button" class="tab-btn" data-tab="other"><span class="tab-icon">⊞</span> Other</button>
          </div>
          <div class="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>File type</th>
                  <th>Size</th>
                  <th>Format</th>
                  <th>Action</th>
                </tr>
              </thead>
              <tbody id="formats-tbody"></tbody>
            </table>
          </div>
        </div>
      </div>
    </div>

    <div class="card">
      <div class="job-head">
        <div style="display: flex; align-items: baseline; gap: 10px;">
          <h2 style="margin: 0; font-size: 1.05rem;">Downloads</h2>
          <span class="meta" id="job-count">0 jobs</span>
        </div>
        <button type="button" class="ghost" id="clear-done-btn">Clear Completed</button>
      </div>
      <div id="jobs-list">
        <div class="meta" style="margin-top: 12px;">No downloads started yet.</div>
      </div>
    </div>
  </div>

  <script>
    const urlInput = document.getElementById("url");
    const urlCounter = document.getElementById("url-counter");
    const outputDirInput = document.getElementById("output_dir");
    const noplaylistInput = document.getElementById("noplaylist");
    const batchPresetSelect = document.getElementById("batch-preset");
    const fetchBtn = document.getElementById("fetch-btn");
    const multiDlBtn = document.getElementById("multi-dl-btn");
    const clearInputBtn = document.getElementById("clear-input-btn");
    const clearDoneBtn = document.getElementById("clear-done-btn");
    const platformBar = document.getElementById("platform-bar");
    const platformHint = document.getElementById("platform-hint");
    const formatsCard = document.getElementById("formats-card");
    const lookupStatus = document.getElementById("lookup-status");
    const formatsContent = document.getElementById("formats-content");
    const videoThumb = document.getElementById("video-thumb");
    const videoTitle = document.getElementById("video-title");
    const videoMeta = document.getElementById("video-meta");
    const playlistBox = document.getElementById("playlist-box");
    const tabsSection = document.getElementById("tabs-section");
    const formatsTbody = document.getElementById("formats-tbody");
    const langBar = document.getElementById("lang-bar");
    const audioLangWrap = document.getElementById("audio-lang-wrap");
    const audioLangSelect = document.getElementById("audio-lang");
    const subLangWrap = document.getElementById("sub-lang-wrap");
    const subLangSelect = document.getElementById("sub-lang");
    const jobsList = document.getElementById("jobs-list");
    const jobCount = document.getElementById("job-count");
    const openLogs = new Set();

    let platforms = [];
    let selectedPlatform = "auto";
    let currentVideo = null;
    let activeTab = "video";
    let hasFfmpeg = false;
    let trackedInputJobIds = new Set();

    function parseInputUrls() {
      const lines = urlInput.value.split(/[\\r\\n]+/).map((s) => s.trim()).filter(Boolean);
      return Array.from(new Set(lines));
    }

    function updateUrlCounter() {
      const urls = parseInputUrls();
      if (urls.length > 1) {
        urlCounter.style.display = "inline-block";
        urlCounter.textContent = `${urls.length} URLs ready`;
        multiDlBtn.textContent = `⬇ Download All (${urls.length})`;
      } else {
        urlCounter.style.display = "none";
        multiDlBtn.textContent = "⬇ Download Now";
      }
    }

    urlInput.addEventListener("input", () => {
      trackedInputJobIds.clear();
      updateUrlCounter();
    });

    clearInputBtn.addEventListener("click", () => {
      trackedInputJobIds.clear();
      urlInput.value = "";
      updateUrlCounter();
      urlInput.focus();
    });

    function formatBytes(bytes, approx = false) {
      if (!bytes) return "Unknown";
      const units = ["B", "KB", "MB", "GB"];
      let i = 0;
      let val = bytes;
      while (val >= 1024 && i < units.length - 1) {
        val /= 1024;
        i++;
      }
      return `${approx ? "~" : ""}${val.toFixed(1)} ${units[i]}`;
    }

    function formatDuration(sec) {
      if (!sec && sec !== 0) return "";
      const total = Math.floor(sec);
      const h = Math.floor(total / 3600);
      const m = Math.floor((total % 3600) / 60);
      const s = total % 60;
      return h ? `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}` : `${m}:${String(s).padStart(2, "0")}`;
    }

    function escapeHtml(str) {
      return String(str || "").replace(/[&<>"']/g, (c) => ({
        "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
      }[c]));
    }

    function renderPlatforms() {
      platformBar.innerHTML = platforms.map((p) => `
        <button type="button" class="plat-pill ${p.id === selectedPlatform ? "active" : ""}" data-plat="${escapeHtml(p.id)}">
          ${escapeHtml(p.name)}
        </button>
      `).join("");
      const active = platforms.find((p) => p.id === selectedPlatform) || platforms[0];
      if (active) {
        platformHint.textContent = active.hint;
        urlInput.placeholder = active.placeholder;
      }
      for (const btn of platformBar.querySelectorAll(".plat-pill")) {
        btn.addEventListener("click", () => {
          selectedPlatform = btn.getAttribute("data-plat");
          renderPlatforms();
        });
      }
    }

    async function loadStatus() {
      const res = await fetch("/api/status");
      const data = await res.json();
      hasFfmpeg = Boolean(data.has_ffmpeg);
      platforms = data.platforms || [];
      renderPlatforms();
      document.getElementById("version-meta").textContent = `youtube-dl ${data.version} • Max ${data.max_concurrent} concurrent`;
      if (!outputDirInput.value) {
        outputDirInput.value = data.default_output_dir;
      }
      document.getElementById("ffmpeg-banner").style.display = hasFfmpeg ? "none" : "block";
    }

    function getEffectiveRow(row) {
      const selectedAudioLang = audioLangSelect.value;
      if (!selectedAudioLang || !currentVideo) return row;

      if (activeTab === "video" && row.requires_ffmpeg && row.video_id) {
        const ext = row.ext === "mp4" ? "m4a" : (row.ext === "webm" ? "webm" : "any");
        const langSizes = (currentVideo.audio_sizes_by_lang || {})[selectedAudioLang] || {};
        const picked = (langSizes[ext] && langSizes[ext][0]) ? langSizes[ext] : (langSizes.any || [null, false]);
        const audSize = picked[0];
        const audApprox = picked[1];

        let sizeBytes = row.vid_size;
        let sizeApprox = true;
        if (row.vid_size != null && audSize != null) {
          sizeBytes = row.vid_size + audSize;
          sizeApprox = Boolean(row.vid_approx || audApprox);
        }
        const prefAudio = ext === "m4a"
          ? `${row.video_id}+bestaudio[language=${selectedAudioLang}][ext=m4a]/${row.video_id}+bestaudio[language=${selectedAudioLang}]/${row.format_id}`
          : ext === "webm"
            ? `${row.video_id}+bestaudio[language=${selectedAudioLang}][ext=webm]/${row.video_id}+bestaudio[language=${selectedAudioLang}]/${row.format_id}`
            : `${row.video_id}+bestaudio[language=${selectedAudioLang}]/${row.format_id}`;

        return {
          ...row,
          format_id: prefAudio,
          size_bytes: sizeBytes,
          size_approx: sizeApprox,
          format_label: `${row.format_label} • Lang: ${selectedAudioLang}`,
        };
      }
      return row;
    }

    function renderTabRows() {
      if (!currentVideo || currentVideo.is_playlist) return;
      let rawRows = (currentVideo.tabs && currentVideo.tabs[activeTab]) || [];
      const selectedAudioLang = audioLangSelect.value;
      if (activeTab === "audio" && selectedAudioLang) {
        rawRows = rawRows.filter((r) => r.preset === "audio_mp3" || !r.language || r.language === selectedAudioLang);
      }
      const rows = rawRows.map(getEffectiveRow);
      if (!rows.length) {
        formatsTbody.innerHTML = '<tr><td colspan="4" class="muted-note">No formats available in this category.</td></tr>';
        return;
      }
      formatsTbody.innerHTML = rows.map((row, idx) => {
        const blocked = Boolean(row.requires_ffmpeg && !hasFfmpeg);
        const btnText = blocked ? "Needs ffmpeg" : "⬇ Download";
        return `
        <tr>
          <td>${escapeHtml(row.file_type)}</td>
          <td class="size-cell">${escapeHtml(formatBytes(row.size_bytes, row.size_approx))}</td>
          <td>${escapeHtml(row.format_label)}</td>
          <td>
            <button type="button" class="dl-btn row-dl-btn" data-idx="${idx}" ${blocked ? 'disabled title="Install ffmpeg first: brew install ffmpeg"' : ""}>${btnText}</button>
          </td>
        </tr>
      `;
      }).join("");

      for (const btn of formatsTbody.querySelectorAll(".row-dl-btn")) {
        btn.addEventListener("click", async () => {
          const item = rows[Number(btn.getAttribute("data-idx"))];
          if (!item || !currentVideo) return;
          const subVal = subLangSelect.value;
          let subLang = "";
          let subAuto = false;
          if (subVal) {
            const parsed = JSON.parse(subVal);
            subLang = parsed.code || "";
            subAuto = Boolean(parsed.auto);
          }
          await startDownloads({
            urls: [currentVideo.url],
            preset: item.preset || "",
            custom_format: item.format_id || "",
            audio_lang: audioLangSelect.value || "",
            sub_lang: subLang,
            sub_auto: subAuto,
            title_hint: `${currentVideo.title} (${item.file_type})`,
            trackInput: true,
          });
        });
      }
    }

    audioLangSelect.addEventListener("change", renderTabRows);

    for (const tabBtn of document.querySelectorAll(".tab-btn")) {
      tabBtn.addEventListener("click", () => {
        activeTab = tabBtn.getAttribute("data-tab");
        for (const b of document.querySelectorAll(".tab-btn")) {
          b.classList.toggle("active", b === tabBtn);
        }
        renderTabRows();
      });
    }

    async function startDownloads({
      urls,
      preset = "best",
      custom_format = "",
      audio_lang = "",
      sub_lang = "",
      sub_auto = false,
      title_hint = "",
      trackInput = false,
    }) {
      const res = await fetch("/api/download", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          urls,
          preset,
          custom_format,
          audio_lang,
          sub_lang,
          sub_auto,
          title_hint,
          platform: selectedPlatform,
          output_dir: outputDirInput.value.trim(),
          noplaylist: noplaylistInput.checked,
        }),
      });
      const data = await res.json();
      if (!res.ok) {
        alert(data.error || "Failed to start download");
        return false;
      }
      if (trackInput && Array.isArray(data.job_ids)) {
        for (const id of data.job_ids) {
          trackedInputJobIds.add(id);
        }
      }
      currentVideo = null;
      formatsCard.style.display = "none";
      formatsContent.style.display = "none";
      await refreshJobs();
      return true;
    }

    document.getElementById("lookup-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const urls = parseInputUrls();
      if (!urls.length) return;
      if (urls.length > 1) {
        alert("Multiple URLs detected. Click 'Download All' to download all of them, or keep 1 URL to inspect formats and sizes.");
        return;
      }
      const url = urls[0];

      fetchBtn.disabled = true;
      fetchBtn.textContent = "Fetching...";
      formatsCard.style.display = "block";
      formatsContent.style.display = "none";
      lookupStatus.style.display = "block";
      lookupStatus.textContent = "Fetching available formats and sizes...";

      try {
        const res = await fetch("/api/inspect", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ url, noplaylist: noplaylistInput.checked, platform: selectedPlatform }),
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || "Failed to inspect URL");

        currentVideo = data;
        if (typeof data.has_ffmpeg === "boolean") {
          hasFfmpeg = data.has_ffmpeg;
          document.getElementById("ffmpeg-banner").style.display = hasFfmpeg ? "none" : "block";
        }
        lookupStatus.style.display = "none";
        formatsContent.style.display = "block";

        if (data.thumbnail) {
          videoThumb.src = data.thumbnail;
          videoThumb.style.display = "block";
        } else {
          videoThumb.style.display = "none";
        }
        videoTitle.textContent = data.title;
        const metaParts = [data.platform_badge, data.uploader, formatDuration(data.duration)].filter(Boolean);
        if (data.is_playlist) metaParts.push(`Playlist (${data.entry_count} items)`);
        videoMeta.textContent = metaParts.join(" • ");

        if (data.is_playlist) {
          playlistBox.style.display = "block";
          tabsSection.style.display = "none";
          langBar.style.display = "none";
        } else {
          playlistBox.style.display = "none";
          tabsSection.style.display = "block";

          const audioLangs = data.audio_languages || [];
          const subLangs = data.subtitle_languages || [];
          audioLangSelect.innerHTML = '<option value="">Default / Auto</option>';
          for (const lang of audioLangs) {
            const opt = document.createElement("option");
            opt.value = lang.code;
            opt.textContent = lang.label;
            audioLangSelect.appendChild(opt);
          }
          audioLangWrap.style.display = audioLangs.length ? "block" : "none";

          subLangSelect.innerHTML = '<option value="">None</option>';
          for (const sub of subLangs) {
            const opt = document.createElement("option");
            opt.value = JSON.stringify({ code: sub.code, auto: sub.auto });
            opt.textContent = sub.label;
            subLangSelect.appendChild(opt);
          }
          subLangWrap.style.display = subLangs.length ? "block" : "none";
          langBar.style.display = (audioLangs.length || subLangs.length) ? "flex" : "none";

          activeTab = "video";
          for (const b of document.querySelectorAll(".tab-btn")) {
            b.classList.toggle("active", b.getAttribute("data-tab") === "video");
          }
          renderTabRows();
        }
      } catch (err) {
        lookupStatus.textContent = `Error: ${err.message}`;
      } finally {
        fetchBtn.disabled = false;
        fetchBtn.textContent = "Get Formats & Sizes";
      }
    });

    document.getElementById("download-playlist-btn").addEventListener("click", async () => {
      if (!currentVideo) return;
      await startDownloads({
        urls: [currentVideo.url],
        preset: "best",
        title_hint: currentVideo.title,
        trackInput: true,
      });
    });

    multiDlBtn.addEventListener("click", async () => {
      const urls = parseInputUrls();
      if (!urls.length) {
        urlInput.focus();
        return;
      }
      multiDlBtn.disabled = true;
      try {
        await startDownloads({
          urls,
          preset: batchPresetSelect.value,
          trackInput: true,
        });
      } finally {
        multiDlBtn.disabled = false;
      }
    });

    clearDoneBtn.addEventListener("click", async () => {
      await fetch("/api/jobs/clear", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
      await refreshJobs();
    });

    async function retryJob(jobId) {
      await fetch("/api/jobs/retry", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ job_id: jobId }),
      });
      await refreshJobs();
    }

    async function refreshJobs() {
      const res = await fetch("/api/jobs");
      const data = await res.json();
      const jobs = data.jobs || [];

      // Keep URL input intact until all tracked jobs from that submission finish cleanly.
      if (trackedInputJobIds.size > 0) {
        const byId = new Map(jobs.map((j) => [j.id, j]));
        let allKnown = true;
        let anyActive = false;
        let anyError = false;
        for (const id of trackedInputJobIds) {
          const job = byId.get(id);
          if (!job) {
            allKnown = false;
            continue;
          }
          if (job.status === "error") {
            anyError = true;
          } else if (job.status !== "finished") {
            anyActive = true;
          }
        }
        if (allKnown && !anyActive) {
          trackedInputJobIds.clear();
          if (!anyError) {
            urlInput.value = "";
            updateUrlCounter();
          }
        }
      }

      jobCount.textContent = `${jobs.length} job${jobs.length === 1 ? "" : "s"}`;
      if (!jobs.length) {
        jobsList.innerHTML = '<div class="meta" style="margin-top: 12px;">No downloads started yet.</div>';
        return;
      }
      jobsList.innerHTML = jobs.map((job) => {
        const pct = job.percent != null ? `${job.percent}%` : "";
        const bytesInfo = job.total_bytes
          ? `${formatBytes(job.downloaded_bytes)} / ${formatBytes(job.total_bytes)}`
          : (job.downloaded_bytes ? formatBytes(job.downloaded_bytes) : "");
        const speed = job.speed ? `${formatBytes(job.speed)}/s` : "";
        const eta = job.eta != null ? `ETA ${job.eta}s` : "";
        const stats = [pct, bytesInfo, speed, eta].filter(Boolean).join(" • ");
        const barWidth = job.percent != null ? job.percent : (job.status === "finished" ? 100 : (job.status === "queued" ? 5 : 15));
        const logs = (job.logs || []).join("\\n");
        const isOpen = openLogs.has(job.id) ? "open" : "";
        return `
          <div class="job">
            <div class="job-head">
              <div class="job-title-wrap">
                <span class="plat-tag">${escapeHtml(job.platform_badge || "Web")}</span>
                <div class="job-title">${escapeHtml(job.title || job.url)}</div>
              </div>
              <span class="badge ${escapeHtml(job.status)}">${escapeHtml(job.status)}</span>
            </div>
            <div class="progress-wrap"><div class="progress-bar" style="width:${barWidth}%"></div></div>
            <div class="job-sub">${escapeHtml(stats || job.url)}</div>
            ${job.filename ? `<div class="job-sub">File: ${escapeHtml(job.filename)}</div>` : ""}
            ${job.error ? `<div class="error-text">${escapeHtml(job.error)}</div>` : ""}
            ${job.status === "error" ? `<div class="job-actions"><button type="button" class="ghost retry-btn" data-job-id="${escapeHtml(job.id)}">↻ Retry</button></div>` : ""}
            ${logs ? `<details ${isOpen} data-job-id="${escapeHtml(job.id)}"><summary>Logs (${job.logs.length})</summary><pre>${escapeHtml(logs)}</pre></details>` : ""}
          </div>
        `;
      }).join("");

      for (const btn of jobsList.querySelectorAll(".retry-btn")) {
        btn.addEventListener("click", () => retryJob(btn.getAttribute("data-job-id")));
      }
      for (const det of jobsList.querySelectorAll("details[data-job-id]")) {
        det.addEventListener("toggle", () => {
          const id = det.getAttribute("data-job-id");
          if (det.open) openLogs.add(id);
          else openLogs.delete(id);
        });
      }
    }

    loadStatus();
    refreshJobs();
    setInterval(refreshJobs, 1000);
  </script>
</body>
</html>
"""


class RequestHandler(BaseHTTPRequestHandler):
    """HTTP handler for the media downloader web UI."""

    def log_message(self, format, *args):
        return

    def _send_json(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        return json.loads(raw.decode("utf-8"))

    def do_GET(self):
        if self.path == "/":
            body = HTML_PAGE.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if self.path == "/api/status":
            self._send_json(
                HTTPStatus.OK,
                {
                    "version": YTDL_VERSION,
                    "default_output_dir": DEFAULT_OUTPUT_DIR,
                    "has_ffmpeg": find_ffmpeg() is not None,
                    "max_concurrent": MAX_CONCURRENT_DOWNLOADS,
                    "platforms": PLATFORMS,
                },
            )
            return

        if self.path == "/api/jobs":
            with JOBS_LOCK:
                ordered = [dict(JOBS[jid]) for jid in reversed(JOB_ORDER) if jid in JOBS]
            self._send_json(HTTPStatus.OK, {"jobs": ordered})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_POST(self):
        try:
            payload = self._read_json()
        except Exception:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid JSON body"})
            return

        if self.path == "/api/inspect":
            url = (payload.get("url") or "").strip()
            if not url:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "URL is required"})
                return
            try:
                info = inspect_url(
                    url,
                    noplaylist=payload.get("noplaylist", True),
                    platform=payload.get("platform", "auto"),
                )
                self._send_json(HTTPStatus.OK, info)
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if self.path == "/api/download":
            raw_urls = payload.get("urls") if payload.get("urls") is not None else payload.get("url")
            urls = parse_urls(raw_urls)
            if not urls:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "At least one URL is required"})
                return

            output_dir = (payload.get("output_dir") or DEFAULT_OUTPUT_DIR).strip() or DEFAULT_OUTPUT_DIR
            preset = payload.get("preset") or "best"
            custom_format = payload.get("custom_format") or ""
            noplaylist = payload.get("noplaylist", True)
            audio_lang = (payload.get("audio_lang") or "").strip()
            sub_lang = (payload.get("sub_lang") or "").strip()
            sub_auto = bool(payload.get("sub_auto", False))
            title_hint = (payload.get("title_hint") or "").strip()
            selected_platform = (payload.get("platform") or "auto").strip()

            try:
                job_ids = enqueue_downloads(
                    urls=urls,
                    preset=preset,
                    custom_format=custom_format,
                    output_dir=output_dir,
                    noplaylist=noplaylist,
                    audio_lang=audio_lang,
                    sub_lang=sub_lang,
                    sub_auto=sub_auto,
                    title_hint=title_hint,
                    selected_platform=selected_platform,
                )
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            self._send_json(HTTPStatus.ACCEPTED, {"job_id": job_ids[0], "job_ids": job_ids})
            return

        if self.path == "/api/jobs/clear":
            with JOBS_LOCK:
                to_remove = [jid for jid, j in JOBS.items() if j.get("status") in ("finished", "error")]
                for jid in to_remove:
                    JOBS.pop(jid, None)
                JOB_ORDER[:] = [jid for jid in JOB_ORDER if jid in JOBS]
            self._send_json(HTTPStatus.OK, {"cleared": len(to_remove)})
            return

        if self.path == "/api/jobs/retry":
            old_id = (payload.get("job_id") or "").strip()
            with JOBS_LOCK:
                old = dict(JOBS.get(old_id) or {})
            if not old:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Job not found"})
                return
            try:
                job_ids = enqueue_downloads(
                    urls=[old["url"]],
                    preset=old.get("preset") or "best",
                    custom_format=old.get("custom_format") or "",
                    output_dir=old.get("output_dir") or DEFAULT_OUTPUT_DIR,
                    noplaylist=old.get("noplaylist", True),
                    audio_lang=old.get("audio_lang") or "",
                    sub_lang=old.get("sub_lang") or "",
                    sub_auto=bool(old.get("sub_auto", False)),
                    title_hint=old.get("title") or "",
                    selected_platform=old.get("platform") or "auto",
                )
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            self._send_json(HTTPStatus.ACCEPTED, {"job_id": job_ids[0], "job_ids": job_ids})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})


def main():
    parser = argparse.ArgumentParser(description="Run the media downloader local web UI.")
    parser.add_argument("--host", default="127.0.0.1", help="Host to bind (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="Port to bind (default: 8765)")
    parser.add_argument("--no-browser", action="store_true", help="Do not open a browser automatically")
    args = parser.parse_args()

    try:
        server = ThreadingHTTPServer((args.host, args.port), RequestHandler)
    except OSError:
        server = ThreadingHTTPServer((args.host, 0), RequestHandler)

    actual_port = server.server_address[1]
    url = f"http://{args.host}:{actual_port}/"
    print(f"Media Downloader UI running at {url}")
    print(f"Default download folder: {DEFAULT_OUTPUT_DIR}")
    print("Press Ctrl+C to stop.")

    if not args.no_browser:
        threading.Timer(0.4, webbrowser.open, args=(url,)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping server...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
