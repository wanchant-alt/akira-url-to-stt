# akira-url-to-stt

Free, lightweight video-to-text service for the Akira LINE bot.
Pipeline: video link (YouTube / TikTok / Instagram / Facebook) -> yt-dlp -> ffmpeg (mono 16 kHz MP3) -> Gemini free tier -> Thai summary + TXT / SRT / VTT.

- `GET /health` -> `{"status":"ok"}`
- `POST /api/jobs` (header `X-API-Secret`) body `{"url":"..."}` -> 202 `{job_id, status, platform, view_url}`
- `GET /api/jobs/{job_id}` (header `X-API-Secret`) -> job status JSON
- `GET /r/{job_id}?t=<token>` -> mobile Thai result page (auto-refresh while processing)
- `GET /r/{job_id}/download/{txt|srt|vtt}?t=<token>` -> download files

Env vars: `GEMINI_API_KEY`, `API_SECRET` (required); optional `GEMINI_MODELS`, `MAX_DURATION_SEC` (default 900), `MAX_JOBS` (50), `PUBLIC_BASE_URL`.
Jobs live in memory + `/tmp/stt_jobs` (max 50); they disappear when the free instance sleeps/restarts.
