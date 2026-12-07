"""Headless caption batches with an opt-in local speech-to-text fallback."""
from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.parse import parse_qs, urlsplit

VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}\Z")
CIRCUIT_ERRORS = {"IpBlocked", "RequestBlocked", "TooManyRequests"}


def video_id(item):
    value = item.strip()
    if VIDEO_ID.fullmatch(value):
        return value
    u = urlsplit(value)
    if u.scheme != "https" or u.username or u.password:
        raise ValueError(f"Not a supported YouTube video: {value!r}")
    if u.hostname in {"youtube.com", "www.youtube.com", "m.youtube.com"} and u.path == "/watch":
        values = parse_qs(u.query).get("v", [])
        v = values[0] if len(values) == 1 else ""
    elif u.hostname == "youtu.be":
        v = u.path.removeprefix("/")
    else:
        v = ""
    if not VIDEO_ID.fullmatch(v):
        raise ValueError(f"Not a supported YouTube video: {value!r}")
    return v


def clean_segments(raw):
    out = []
    previous = -1.0
    for x in raw:
        text = " ".join(str(x["text"]).split())
        if not text:
            continue
        start, duration = float(x["start"]), float(x["duration"])
        if not (math.isfinite(start) and math.isfinite(duration) and start >= 0 and duration > 0 and start >= previous):
            raise ValueError("Malformed or out-of-order transcript timing")
        out.append({"start": start, "duration": duration, "text": text})
        previous = start
    if not out:
        raise ValueError("Backend returned no nonempty timed speech segments")
    return out


def timecode(value):
    ms = round(value * 1000)
    seconds, ms = divmod(ms, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{ms:03d}"


def atomic_text(path, content):
    temp = path.with_name(f".{path.name}.{os.getpid()}.new")
    try:
        temp.write_text(content, encoding="utf-8")
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def read_verified(dest, v):
    try:
        record = json.loads((dest / "receipt.json").read_text(encoding="utf-8"))
        segments = clean_segments(json.loads((dest / "segments.json").read_text(encoding="utf-8")))
        if record.get("video_id") == v and record.get("segments") == len(segments) and record.get("source") in {"youtube_captions", "local_asr"} and all((dest / x).stat().st_size for x in ("transcript.srt", "timestamps.txt")):
            return record
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return None


def save_result(out, v, raw, details):
    segments = clean_segments(raw)
    dest = out / v
    dest.mkdir(exist_ok=True)
    receipt = {**details, "video_id": v, "youtube_url": f"https://www.youtube.com/watch?v={v}", "segments": len(segments)}
    atomic_text(dest / "segments.json", json.dumps(segments, ensure_ascii=False, indent=2) + "\n")
    atomic_text(dest / "transcript.srt", "\n\n".join(f'{n}\n{timecode(s["start"])} --> {timecode(s["start"] + s["duration"])}\n{s["text"]}' for n, s in enumerate(segments, 1)) + "\n")
    atomic_text(dest / "timestamps.txt", "\n".join(f'{timecode(s["start"])} {s["text"]}' for s in segments) + "\n")
    atomic_text(dest / "receipt.json", json.dumps(receipt, ensure_ascii=False, indent=2) + "\n")
    checked = read_verified(dest, v)
    if checked != receipt:
        raise OSError(f"Written transcript failed readback: {v}")
    return receipt


def fetch_captions(v, *, proxy=None, english_only=False):
    import requests
    from youtube_transcript_api import NoTranscriptFound, YouTubeTranscriptApi
    from youtube_transcript_api.proxies import GenericProxyConfig

    class TimedSession(requests.Session):
        def request(self, *args, **kwargs):
            kwargs.setdefault("timeout", (5, 12))
            return super().request(*args, **kwargs)

    with TimedSession() as session:
        session.trust_env = False
        config = GenericProxyConfig(http_url=proxy, https_url=proxy) if proxy else None
        available = YouTubeTranscriptApi(http_client=session, proxy_config=config).list(v)
        if english_only:
            english = [t for t in available if re.fullmatch(r"en(?:-[a-z0-9]+)*", t.language_code.casefold())]
            if not english:
                raise ValueError("No native English caption track is listed")
            track = min(english, key=lambda t: (t.is_generated, t.language_code.casefold() != "en"))
        else:
            try:
                track = available.find_transcript(["en"])
            except NoTranscriptFound:
                alternative = list(available)
                if not alternative:
                    raise
                track = alternative[0]
        result = track.fetch()
        return result.to_raw_data(), {"source": "youtube_captions", "language": result.language_code, "auto_generated_by_youtube": result.is_generated}


class LocalASR:
    def __init__(self, args):
        self.args = args
        self.model = None
        uvx = shutil.which("uvx")
        if args.yt_dlp:
            self.downloader = [str(Path(args.yt_dlp).resolve(strict=True))]
        elif uvx:
            self.downloader = [uvx, "--with", "yt-dlp[default]", "yt-dlp"]
        else:
            self.downloader = [sys.executable, "-m", "yt_dlp"]
        if not shutil.which("node"):
            raise RuntimeError("Node.js is required for the YouTube extractor")

    def __call__(self, v, out):
        from faster_whisper import WhisperModel

        if self.model is None:
            self.model = WhisperModel(self.args.model, device="cpu", compute_type="int8", cpu_threads=self.args.cpu_threads, local_files_only=True)
        with TemporaryDirectory(prefix=".ytbsd-audio-", dir=out) as raw:
            tmp = Path(raw)
            # yt-dlp marks explicitly original YouTube audio with language_preference=10.
            # Plain worstaudio can select an automatic dub on multilingual videos.
            audio_format = "worstaudio[acodec!=none][language_preference>=10]/worstaudio[acodec!=none]/bestaudio[acodec!=none]"
            command = self.downloader + ["--ignore-config", "--js-runtimes", "node", "--socket-timeout", "10", "--retries", "1", "--fragment-retries", "1", "--no-playlist", "--quiet", "--no-progress", "--no-warnings", "--no-simulate", "-f", audio_format, "-o", str(tmp / "%(id)s.audio.%(ext)s"), f"https://www.youtube.com/watch?v={v}"]
            done = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=self.args.download_timeout)
            media = [p for p in tmp.glob(f"{v}.audio.*") if p.is_file() and p.stat().st_size and not p.name.endswith((".part", ".ytdl"))]
            if done.returncode or len(media) != 1:
                detail = next((line for line in reversed(done.stderr.splitlines()) if line.strip()), "audio file missing")
                raise RuntimeError(f"yt-dlp: {detail[:450]}")
            chunks, info = self.model.transcribe(str(media[0]), language=self.args.language, vad_filter=True, beam_size=2, condition_on_previous_text=False)
            segments = [{"start": s.start, "duration": s.end - s.start, "text": s.text} for s in chunks]
        return segments, {"source": "local_asr", "model": self.args.model, "language": info.language, "audio_duration_seconds": info.duration}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("video", nargs="*", help="YouTube IDs or public watch URLs")
    p.add_argument("--input", type=Path, help="One ID or URL per line; blank and # lines ignored")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--audio-fallback", action="store_true", help="Use local faster-whisper if native captions are unavailable; disclose local_asr in receipt")
    p.add_argument("--audio-only", action="store_true", help="Skip YouTube's subtitle API and generate a local transcript")
    p.add_argument("--english-first", action="store_true", help="Refresh the public proxy list, then try native English captions for every new video before any optional audio fallback")
    p.add_argument("--fresh-proxy-attempts", type=int, default=4, help="Maximum fresh public proxies tried per video in English-first mode")
    p.add_argument("--browser-captions", action="store_true", help="Read native captions from YouTube's public transcript panel in isolated Chrome")
    p.add_argument("--caption-proxy", action="append", default=[], help="Explicit unauthenticated proxy (repeatable); English-first mode also tries the refreshed list and direct routes")
    p.add_argument("--chrome-path", help="Optional Chrome executable for --browser-captions")
    p.add_argument("--browser-timeout", type=int, default=28, help="Maximum seconds waiting for the transcript panel, per route")
    p.add_argument("--model", default="small", help="Pre-cached faster-whisper model or local path")
    p.add_argument("--language", default=None, help="Optional source language, e.g. en; default auto-detect")
    p.add_argument("--cpu-threads", type=int, default=4)
    p.add_argument("--limit", type=int, default=0, help="Maximum new attempts, after skipping verified files; 0 = all")
    p.add_argument("--delay", type=float, default=1.5, help="Minimum seconds between new attempts")
    p.add_argument("--download-timeout", type=int, default=150)
    p.add_argument("--yt-dlp", help="Optional explicit yt-dlp executable path")
    a = p.parse_args(argv)
    if (a.browser_captions or a.english_first) and a.audio_only:
        p.error("--audio-only cannot be combined with a caption-first mode")
    if (a.caption_proxy and not (a.browser_captions or a.english_first)) or (a.chrome_path and not a.browser_captions):
        p.error("--caption-proxy requires a browser or English-first mode; --chrome-path requires --browser-captions")
    if not 1 <= a.fresh_proxy_attempts <= 20:
        p.error("--fresh-proxy-attempts must be between 1 and 20")
    if a.browser_timeout <= 0:
        p.error("--browser-timeout must be positive")
    caption_fetch = fetch_captions
    if a.browser_captions and not a.english_first:
        import ytbsd_browser
        try:
            proxies = list(dict.fromkeys(ytbsd_browser.normalize_proxy(x) for x in a.caption_proxy)) or [None]
        except ValueError as exc:
            p.error(str(exc))

        def browser_fetch(v):
            failures = []
            for number, proxy in enumerate(proxies, 1):
                try:
                    raw, detail = ytbsd_browser.fetch(v, a.out, a.chrome_path, proxy, a.browser_timeout)
                    return raw, {**detail, 'configured_proxy_number': number} if proxy else detail
                except Exception as exc:
                    failures.append(f'{type(exc).__name__}: {exc}')
            raise ytbsd_browser.PanelError('; '.join(failures))
        caption_fetch = browser_fetch
    if min(a.limit, a.delay) < 0 or min(a.cpu_threads, a.download_timeout) <= 0:
        p.error("limit/delay must be nonnegative and thread count/download timeout positive")
    values = list(a.video)
    if a.input:
        values.extend(line.strip() for line in a.input.read_text(encoding="utf-8-sig").splitlines() if line.strip() and not line.lstrip().startswith("#"))
    try:
        ids = list(dict.fromkeys(video_id(line) for line in values))
    except ValueError as exc:
        p.error(str(exc))
    if not ids:
        p.error("Provide IDs/URLs or --input")
    a.out = a.out.resolve()
    a.out.mkdir(parents=True, exist_ok=True)
    refresh = None
    english_routes = None
    if a.english_first:
        from ytbsd_proxies import SOURCE, fetch_public_proxies
        from ytbsd_browser import fetch as browser_panels, normalize_proxy
        from collections import deque

        try:
            trusted = list(dict.fromkeys(normalize_proxy(x) for x in a.caption_proxy))
        except ValueError as exc:
            p.error(str(exc))
        try:
            fresh = [f"http://{x}" for x in fetch_public_proxies()]
            refresh = {"source": SOURCE, "fresh_candidates": len(fresh)}
        except (ValueError, OSError) as exc:
            fresh = []
            refresh = {"source": SOURCE, "fresh_candidates": 0, "error": type(exc).__name__}
        print(f"English caption proxy refresh: {json.dumps(refresh)}", flush=True)
        public = deque(x for x in fresh if x not in trusted)

        def fetch_english(v):
            seen = []
            paths = [("configured_proxy", x) for x in trusted]
            public_paths = list(public)[:a.fresh_proxy_attempts]
            paths += [("fresh_public_proxy", x) for x in public_paths]
            paths += [("direct_api", None)]
            for label, proxy in paths:
                try:
                    raw, details = fetch_captions(v, proxy=proxy, english_only=True)
                    details = {**details, "route": label}
                    raw = clean_segments(raw)
                except Exception as exc:
                    kind = type(exc).__name__
                    seen.append({"route": label, "status": "failed", "error": kind})
                    if label == "fresh_public_proxy" and proxy is not None:
                        public.remove(proxy)
                        if kind not in CIRCUIT_ERRORS | {"ProxyError", "SSLError", "ConnectTimeout", "ConnectionError"}:
                            public.append(proxy)
                    continue
                seen.append({"route": label, "status": "saved"})
                return (raw, details), seen
            if a.browser_captions:
                for proxy in [*trusted, None]:
                    label = "configured_browser_proxy" if proxy else "direct_browser_panel"
                    try:
                        raw, details = browser_panels(v, a.out, a.chrome_path, proxy, a.browser_timeout, english_only=True)
                        raw = clean_segments(raw)
                    except Exception as exc:
                        seen.append({"route": label, "status": "failed", "error": type(exc).__name__, "reason": str(exc)[:200] if proxy is None else "Configured proxy did not return verified native English captions"})
                        continue
                    seen.append({"route": label, "status": "saved"})
                    return (raw, details), seen
            return None, seen
        english_routes = fetch_english
    asr = LocalASR(a) if a.audio_fallback or a.audio_only else None
    circuit_open = a.audio_only
    attempts = 0
    report = {"queued": len(ids), "existing": 0, "attempted": 0, "new": 0, "failed": 0, "pending": 0, "sources": {}}
    if refresh is not None:
        report["proxy_refresh"] = refresh
    for v in ids:
        old = read_verified(a.out / v, v)
        if old:
            report["existing"] += 1
            continue
        if (a.limit and attempts >= a.limit) or (circuit_open and asr is None):
            report["pending"] += 1
            continue
        if attempts and a.delay:
            time.sleep(a.delay)
        attempts += 1
        report["attempted"] += 1
        caption_error = None
        caption_attempts = []
        try:
            pair = None
            if english_routes is not None:
                pair, caption_attempts = english_routes(v)
                if pair is None:
                    caption_error = "No usable English captions after trying the configured routes"
                    if asr is not None:
                        print(f"{v}: English caption attempts failed; trying original audio", flush=True)
            elif not circuit_open:
                try:
                    segments, details = caption_fetch(v)
                    pair = (clean_segments(segments), details)
                except Exception as exc:
                    caption_error = f'{type(exc).__name__}: {exc}' if a.browser_captions else type(exc).__name__
                    if caption_error in CIRCUIT_ERRORS:
                        circuit_open = True
                        print(f"{v}: YouTube captions {caption_error}; caption circuit paused for this run", flush=True)
            if pair is None:
                if asr is None:
                    raise RuntimeError(caption_error or "YouTube captions unavailable")
                pair = asr(v, a.out)
            raw, details = pair
            if caption_error:
                details["caption_error"] = caption_error
            if caption_attempts:
                details = {**details, "english_caption_attempts": caption_attempts}
            receipt = save_result(a.out, v, raw, details)
            report["new"] += 1
            report["sources"][receipt["source"]] = report["sources"].get(receipt["source"], 0) + 1
            event = {**receipt, "status": "saved"}
            print(f'{v}: {receipt["source"]} | {receipt["segments"]} timed segments', flush=True)
        except Exception as exc:
            report["failed"] += 1
            event = {"video_id": v, "status": "failed", "error": f"{type(exc).__name__}: {exc}", "caption_error": caption_error}
            if caption_attempts:
                event["english_caption_attempts"] = caption_attempts
            print(f'{v}: {event["error"]}', file=sys.stderr, flush=True)
        with (a.out / "attempts.jsonl").open("a", encoding="utf-8") as log:
            log.write(json.dumps(event, ensure_ascii=False) + "\n")
    assert report["queued"] == report["existing"] + report["new"] + report["failed"] + report["pending"]
    atomic_text(a.out / "last-run.json", json.dumps(report, indent=2) + "\n")
    print(json.dumps(report), flush=True)
    return 1 if report["failed"] or report["pending"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
