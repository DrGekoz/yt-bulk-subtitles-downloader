# Changelog

## Unreleased

- Add a resumable, noninteractive YTBSD batch command. The original interactive wizard is unchanged.
- Add opt-in native captions through YouTube's public Show transcript panel in an isolated Chrome instance. The panel can provide captions when the separate timed-text route replies HTTP 429.
- Add explicit, ordered Chrome proxy routing. Browser-caption proxy failures are reported rather than silently retried on a direct connection. Native cue starts come from the visible panel; cue ends are inferred.
- Add opt-in local speech-to-text when native captions are unavailable. Saved receipts distinguish native YouTube captions from locally generated transcripts.
- Prefer explicitly original YouTube audio during local transcription so a lower-bitrate auto-dub does not take priority.
- Add English-first batch mode: refresh and rotate public proxy candidates per run, qualify English captions per video, and save route receipts before optional original-audio transcription.
