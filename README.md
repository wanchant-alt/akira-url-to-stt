---
title: Akira URL to STT
emoji: 🎬
colorFrom: blue
colorTo: indigo
sdk: docker
app_port: 7860
pinned: false
short_description: ถอดเสียงคลิป YouTube/TikTok/IG/FB เป็นข้อความและสรุปไทย
license: mit
---

# akira-url-to-stt

Free, lightweight video-to-text service for the Akira LINE bot.
Pipeline: video link (YouTube / TikTok / Instagram / Facebook) -> yt-dlp -> ffmpeg (mono 16 kHz MP3) -> Gemini free tier -> Thai summary + TXT / SRT / VTT.
Public YouTube clips are read by Gemini directly from the URL (YouTube blocks yt-dlp on data-center IPs).

- GET / : Thai landing page (link to /demo)
- GET /demo : permanent sample result (Thai YouTube clip), survives restarts
- GET /demo/download/{txt|srt|vtt}
- GET /health : {"status":"ok"}
- POST /api/jobs (header X-API-Secret) body {"url":"..."} -> 202 {job_id, status, platform, view_url}
- GET /api/jobs/{job_id} (header X-API-Secret) -> job status JSON
- GET /r/{job_id}?t=<token> : mobile Thai result page (auto-refresh while processing)
- GET /r/{job_id}/download/{txt|srt|vtt}?t=<token> : download files

Env vars / Space secrets: GEMINI_API_KEY, API_SECRET (required); optional GEMINI_MODELS, MAX_DURATION_SEC (default 900), MAX_JOBS (50), PUBLIC_BASE_URL.
Listens on 0.0.0.0 port from PORT (default 7860; Hugging Face Spaces uses 7860, Render uses 10000). Temp files go to /tmp only.
Jobs live in memory + /tmp/stt_jobs (max 50); they disappear on restart.
