# YTBSD

Bulk subtitle downloader for YouTube videos, playlists, and channels. The interactive wizard remains in `ytbsd.py`; the repeatable headless workflow reads IDs or public video URLs and writes one folder per video. It can read native captions from YouTube's public transcript panel when the caption API rejects a request.

## Batch on Windows

```bat
ytbsd-batch.bat --input videos.txt --out "F:\Music Research\transcripts" --browser-captions
```

`videos.txt` takes one video ID or HTTPS watch/short link per line. Blank lines and `#` comments are ignored. You can also pass video IDs on the command line. The Windows wrapper uses uv and Python 3.12, including a PyAV version compatible with the audio decoder. Audio fallback uses `yt-dlp` via uvx, Node.js, FFmpeg for container fixups, and a locally cached faster-whisper `small` model. Use `--model PATH` to point to another installed CTranslate2 model. It runs on CPU by default and does not take over an existing GPU workflow.

`--browser-captions` uses an isolated headless Chrome profile, reads the public Show transcript panel, and closes Chrome afterward. It does not sign in or use your existing Chrome profile. For a proxy you operate or trust, add `--caption-proxy http://host:port`; repeat the flag to specify alternate routes. Without the flag, Chrome connects directly. With the flag, caption requests do not fall back to a direct connection. Don't combine this with `--audio-fallback` if all traffic must go through your proxies: the optional yt-dlp audio fallback is separate and does not inherit these Chrome proxy flags.

Native panel transcripts preserve the caption text and displayed start timestamps. SRT end timestamps are inferred, not exact cue timings. Some videos may not expose public captions or the current panel layout; errors are recorded and not counted as downloads. Keep generated and native outputs in separate directories if you want to re-fetch videos already transcribed locally.

- Without `--audio-fallback`, only YouTube captions are accepted. Once YouTube blocks the captions route, remaining videos are left pending rather than hammered with identical requests.
- `--audio-fallback` generates local speech-to-text from publicly accessible audio when native captions cannot be retrieved. It prefers the audio track marked original by YouTube, if available. Use `--language` only when the spoken language is known. The receipt says `local_asr`, never `youtube_captions`. No media is saved after transcription. Review technical words and plugin names against the video; neither captions nor ASR prove what was visibly demonstrated.
- `--audio-only` skips the caption request. `--limit N` limits new attempts without counting verified files. A duplicate video ID is queued once, even if passed with different supported URL forms.
- Each successful folder contains `segments.json`, `transcript.srt`, `timestamps.txt`, and a verified `receipt.json`. `last-run.json` distinguishes saved, resumed, failed, and pending; `attempts.jsonl` retains route outcomes. Nonzero exit status means the input was not fully covered. Run again with the same output directory to resume. Use only one writer per output directory.

Compatible plain Python invocation: `python ytbsd.py batch --help`. Existing wizard launchers, settings and proxy files are not modified by the headless mode.
