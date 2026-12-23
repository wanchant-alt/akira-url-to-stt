"""Akira URL-to-STT service: video link -> yt-dlp -> ffmpeg -> Gemini (free tier) -> Thai summary + TXT/SRT/VTT.
No secrets are logged. Jobs are kept in memory (LRU) + a small /tmp JSON cache (lost on restart/sleep, which is fine)."""
import base64
import hmac
import html
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
from collections import OrderedDict
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("stt")

API_SECRET = os.environ.get("API_SECRET", "")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODELS = [m.strip() for m in os.environ.get(
    "GEMINI_MODELS", "gemini-3.5-flash-lite,gemini-3.8-flash,gemini-3.1-flash-lite,gemini-2.5-flash").split(",") if m.strip()]
MAX_DURATION_SEC = int(os.environ.get("MAX_DURATION_SEC", "900"))
MAX_JOBS = int(os.environ.get("MAX_JOBS", "50"))
CACHE_DIR = os.environ.get("STT_CACHE_DIR", "/tmp/stt_jobs")
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
AUDIO_BITRATE = os.environ.get("AUDIO_BITRATE", "40k")
YTDLP_COOKIES = os.environ.get("YTDLP_COOKIES_FILE", "")
CLIP_CATEGORIES = ["AI/เทคโนโลยี", "งาน/ราชการ", "การเงิน/ลงทุน", "อาหาร/สูตรอาหาร", "สุขภาพ", "ท่องเที่ยว",
                   "ธุรกิจ/ค้าขาย", "ความรู้/พัฒนาตัวเอง", "ข่าว/สังคม", "บันเทิง", "อื่นๆ"]
YOUTUBE_GEMINI_FALLBACK = os.environ.get("YOUTUBE_GEMINI_FALLBACK", "1") == "1"
YOUTUBE_PREFER_GEMINI = os.environ.get("YOUTUBE_PREFER_GEMINI", "1") == "1"

os.makedirs(CACHE_DIR, exist_ok=True)

app = FastAPI(title="Akira URL-to-STT", docs_url=None, redoc_url=None, openapi_url=None)

# ---------------------------------------------------------------- job store
_jobs: "OrderedDict[str, dict]" = OrderedDict()
_lock = threading.Lock()
_sem = threading.Semaphore(2)  # at most 2 pipelines at once (512 MB free tier)

JOB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,40}$")


def _job_path(job_id: str) -> str:
    return os.path.join(CACHE_DIR, job_id + ".json")


def save_job(job: dict) -> None:
    with _lock:
        _jobs[job["job_id"]] = job
        _jobs.move_to_end(job["job_id"])
        while len(_jobs) > MAX_JOBS:
            old, _ = _jobs.popitem(last=False)
            try:
                os.remove(_job_path(old))
            except OSError:
                pass
    try:
        tmp = _job_path(job["job_id"]) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(job, f, ensure_ascii=False)
        os.replace(tmp, _job_path(job["job_id"]))
    except OSError:
        pass


def get_job(job_id: str):
    if not JOB_ID_RE.match(job_id or ""):
        return None
    with _lock:
        job = _jobs.get(job_id)
        if job:
            _jobs.move_to_end(job_id)
            return job
    try:
        with open(_job_path(job_id), encoding="utf-8") as f:
            job = json.load(f)
        with _lock:
            _jobs[job_id] = job
        return job
    except (OSError, ValueError):
        return None


def update_job(job_id: str, **kw) -> dict:
    job = get_job(job_id)
    if job is None:
        return {}
    job.update(kw)
    job["updated_at"] = time.time()
    save_job(job)
    return job


# ---------------------------------------------------------------- helpers
def base_url(request: Request) -> str:
    if PUBLIC_BASE_URL:
        return PUBLIC_BASE_URL
    proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    host = request.headers.get("x-forwarded-host", request.headers.get("host", request.url.netloc))
    return f"{proto}://{host}".rstrip("/")


def check_secret(given: str) -> None:
    if not API_SECRET:
        raise HTTPException(status_code=503, detail="API_SECRET not configured")
    if not given or not hmac.compare_digest(given.encode(), API_SECRET.encode()):
        raise HTTPException(status_code=401, detail="unauthorized")


PLATFORM_RULES = [
    ("YouTube", re.compile(r"(^|\.)(youtube\.com|youtu\.be|youtube-nocookie\.com)$", re.I)),
    ("TikTok", re.compile(r"(^|\.)tiktok\.com$", re.I)),
    ("Instagram", re.compile(r"(^|\.)(instagram\.com|instagr\.am)$", re.I)),
    ("Facebook", re.compile(r"(^|\.)(facebook\.com|fb\.watch|fb\.com)$", re.I)),
]


def detect_platform(url: str) -> str:
    try:
        p = urlparse(url.strip())
    except ValueError:
        return ""
    if p.scheme not in ("http", "https") or not p.hostname:
        return ""
    for name, rx in PLATFORM_RULES:
        if rx.search(p.hostname):
            return name
    return ""


def fmt_duration(sec) -> str:
    if sec is None:
        return ""
    sec = int(round(float(sec)))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h} ชม. {m} นาที {s} วินาที"
    if m:
        return f"{m} นาที {s} วินาที"
    return f"{s} วินาที"


def ts(sec: float, sep: str) -> str:
    ms_total = max(0, int(round(float(sec) * 1000)))
    h, rem = divmod(ms_total, 3600000)
    m, rem = divmod(rem, 60000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{ms:03d}"


def build_srt(segments) -> str:
    out = []
    for i, sg in enumerate(segments, 1):
        out.append(f"{i}\n{ts(sg['start_sec'], ',')} --> {ts(sg['end_sec'], ',')}\n{sg['text'].strip()}\n")
    return "\n".join(out)


def build_vtt(segments) -> str:
    out = ["WEBVTT\n"]
    for sg in segments:
        out.append(f"{ts(sg['start_sec'], '.')} --> {ts(sg['end_sec'], '.')}\n{sg['text'].strip()}\n")
    return "\n".join(out)


def build_txt(job: dict) -> str:
    lines = [
        f"ชื่อคลิป: {job.get('title') or '-'}",
        f"แพลตฟอร์ม: {job.get('platform') or '-'}",
        f"ความยาว: {job.get('duration_text') or '-'}",
        f"ภาษา: {job.get('language') or '-'}",
        f"หมวดหมู่: {job.get('category') or 'อื่นๆ'}",
        f"ลิงก์: {job.get('url') or '-'}",
        "",
        "===== สรุปภาษาไทย =====",
        job.get("summary") or "-",
        "",
        "===== ข้อความถอดเสียงทั้งหมด =====",
        job.get("transcript") or "-",
        "",
        "AI ถอดเสียงและสรุป อาจมีคลาดเคลื่อน ควรตรวจสอบก่อนนำไปใช้",
    ]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- pipeline
class PipelineError(Exception):
    pass


def run_cmd(args, timeout):
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise PipelineError("ใช้เวลานานเกินไป กรุณาลองใหม่ หรือใช้คลิปที่สั้นลง")


def friendly_ytdlp_error(err: str, platform: str) -> str:
    e = (err or "").lower()
    if "not a bot" in e:
        return f"{platform} ปฏิเสธการดึงไฟล์จากเซิร์ฟเวอร์ชั่วคราว ลองใหม่อีกครั้งภายหลัง หรือใช้คลิปจากแพลตฟอร์มอื่น"
    if "private" in e or "login" in e or "sign in" in e or "cookies" in e or "log in" in e:
        return f"คลิปนี้จาก {platform} ต้องล็อกอินหรือเป็นคลิปส่วนตัว ระบบดึงเสียงไม่ได้ ลองใช้คลิปสาธารณะนะ"
    if "not available" in e or "removed" in e or "404" in e or "does not exist" in e:
        return "ไม่พบคลิปนี้ อาจถูกลบหรือลิงก์ไม่ถูกต้อง"
    if "unsupported url" in e:
        return "ลิงก์นี้ไม่รองรับ"
    if "geo" in e or "country" in e:
        return "คลิปนี้ถูกจำกัดพื้นที่ ระบบดึงเสียงไม่ได้"
    return f"ดึงเสียงจาก {platform} ไม่สำเร็จ ลองใหม่อีกครั้ง หรือลองลิงก์อื่น"


def ytdlp_base():
    args = ["yt-dlp", "--no-playlist", "--no-warnings", "--no-progress", "--socket-timeout", "30"]
    if YTDLP_COOKIES and os.path.exists(YTDLP_COOKIES):
        args += ["--cookies", YTDLP_COOKIES]
    return args


def pipeline(job_id: str) -> None:
    job = get_job(job_id)
    if not job:
        return
    url, platform = job["url"], job["platform"]
    workdir = tempfile.mkdtemp(prefix="stt_")
    with _sem:
        try:
            update_job(job_id, status="processing", step="กำลังอ่านข้อมูลคลิป")
            r = run_cmd(ytdlp_base() + ["--dump-single-json", "--skip-download", url], timeout=90)
            title, duration = "", None
            if r.returncode == 0:
                try:
                    meta = json.loads(r.stdout)
                    if meta.get("_type") == "playlist" and meta.get("entries"):
                        meta = meta["entries"][0]
                    title = str(meta.get("title") or "")[:200]
                    duration = meta.get("duration")
                    if meta.get("is_live"):
                        raise PipelineError("คลิปไลฟ์สดยังถอดเสียงไม่ได้ ลองใช้คลิปที่บันทึกไว้แล้ว")
                except ValueError:
                    pass
            else:
                log.info("metadata failed for %s: %s", job_id, (r.stderr or "").strip()[-600:])
            if duration is not None and float(duration) > MAX_DURATION_SEC:
                raise PipelineError(f"คลิปยาว {fmt_duration(duration)} เกินที่รองรับ (ไม่เกิน {MAX_DURATION_SEC // 60} นาที)")
            update_job(job_id, title=title, duration_sec=duration, duration_text=fmt_duration(duration),
                       step="กำลังดึงเสียงจากคลิป")
            if platform == "YouTube" and YOUTUBE_PREFER_GEMINI:
                # Render's data-center IP is blocked by YouTube, so skip the doomed yt-dlp download (~50 s saved).
                youtube_via_gemini(job_id, url, title, duration)
                return

            out_tpl = os.path.join(workdir, "src.%(ext)s")
            r = run_cmd(ytdlp_base() + ["-f", "bestaudio/best", "--max-filesize", "200M",
                                        "--match-filter", f"duration <=? {MAX_DURATION_SEC}",
                                        "-o", out_tpl, url], timeout=240)
            files = [f for f in os.listdir(workdir) if f.startswith("src.")]
            if r.returncode != 0 or not files:
                err = (r.stderr or "").strip()
                log.info("download failed for %s: %s", job_id, err[-600:])
                if platform == "YouTube" and YOUTUBE_GEMINI_FALLBACK:
                    # YouTube often blocks data-center IPs ("Sign in to confirm you're not a bot").
                    # Gemini free tier can read public YouTube videos straight from the URL.
                    youtube_via_gemini(job_id, url, title, duration)
                    return
                raise PipelineError(friendly_ytdlp_error(err, platform))
            src = os.path.join(workdir, files[0])

            update_job(job_id, step="กำลังแปลงไฟล์เสียง")
            mp3 = os.path.join(workdir, "audio.mp3")
            r = run_cmd(["ffmpeg", "-nostdin", "-y", "-i", src, "-vn", "-ac", "1", "-ar", "16000",
                         "-b:a", AUDIO_BITRATE, "-t", str(MAX_DURATION_SEC + 5), mp3], timeout=180)
            try:
                os.remove(src)
            except OSError:
                pass
            if r.returncode != 0 or not os.path.exists(mp3):
                raise PipelineError("แปลงไฟล์เสียงไม่สำเร็จ คลิปนี้อาจไม่มีเสียง")
            if duration is None:
                pr = run_cmd(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
                              "default=nw=1:nk=1", mp3], timeout=30)
                try:
                    duration = float(pr.stdout.strip())
                    update_job(job_id, duration_sec=duration, duration_text=fmt_duration(duration))
                except ValueError:
                    pass
            with open(mp3, "rb") as f:
                audio = f.read()
            shutil.rmtree(workdir, ignore_errors=True)  # clean temp audio right after conversion

            update_job(job_id, step="กำลังถอดเสียงและสรุปด้วย AI")
            result = gemini_transcribe(audio, title, platform, duration)
            finish_job(job_id, result, duration)
            log.info("job %s done (%s)", job_id, platform)
        except PipelineError as e:
            update_job(job_id, status="failed", step="ไม่สำเร็จ", error=str(e))
            log.info("job %s failed: %s", job_id, e)
        except Exception as e:  # noqa
            update_job(job_id, status="failed", step="ไม่สำเร็จ", error="เกิดข้อผิดพลาดระหว่างถอดเสียง ลองใหม่อีกครั้ง")
            log.warning("job %s crashed: %s: %s", job_id, type(e).__name__, str(e)[:300])
        finally:
            shutil.rmtree(workdir, ignore_errors=True)



YT_ID_RE = re.compile(r"(?:v=|youtu\.be/|shorts/|live/|embed/)([A-Za-z0-9_-]{11})")


def youtube_via_gemini(job_id: str, url: str, title: str, duration) -> None:
    m = YT_ID_RE.search(url)
    canon = f"https://www.youtube.com/watch?v={m.group(1)}" if m else url
    if not title:
        try:
            o = httpx.get("https://www.youtube.com/oembed", params={"url": canon, "format": "json"}, timeout=15)
            if o.status_code == 200:
                title = str(o.json().get("title") or "")[:200]
        except httpx.HTTPError:
            pass
    update_job(job_id, title=title, step="กำลังถอดเสียงและสรุปด้วย AI")
    result = gemini_transcribe(b"", title, "YouTube", duration, youtube_url=canon)
    finish_job(job_id, result, duration)
    log.info("job %s done (YouTube via Gemini URL)", job_id)


def finish_job(job_id: str, result: dict, duration) -> None:
    segments = normalize_segments(result.get("segments"), duration)
    transcript = "\n".join(s["text"] for s in segments).strip()
    summary = str(result.get("summary") or "").strip()
    if not transcript and not summary:
        raise PipelineError("AI ไม่พบเสียงพูดในคลิปนี้")
    if duration is None and segments:
        duration = segments[-1]["end_sec"]
    job = update_job(job_id, language=str(result.get("language") or "").strip() or "ไม่ทราบ",
                     category=pick_category(result.get("category"), (job_title(job_id) + " " + summary + " " + transcript)),
                     summary=summary, segments=segments, transcript=transcript,
                     duration_sec=duration, duration_text=fmt_duration(duration))
    job["files"] = {"txt": build_txt(job), "srt": build_srt(segments), "vtt": build_vtt(segments)}
    job.update(status="done", step="เสร็จแล้ว", error=None)
    save_job(job)


CATEGORY_KEYWORDS = [
    ("AI/เทคโนโลยี", r"\bai\b|เอไอ|ปัญญาประดิษฐ์|เทคโนโลยี|แอป|โปรแกรม|คอมพิวเตอร์|มือถือ|ไอที|ซอฟต์แวร์|chatgpt|gemini"),
    ("งาน/ราชการ", r"ราชการ|หนังสือราชการ|หน่วยงาน|กรม|กระทรวง|พม\.|ประชุม|โครงการ|อบรม|หนังสือ|บันทึกข้อความ|ผู้บริหาร"),
    ("การเงิน/ลงทุน", r"การเงิน|ลงทุน|หุ้น|กองทุน|ดอกเบี้ย|เงินออม|ออมเงิน|หนี้|สินเชื่อ|ภาษี|คริปโต|bitcoin"),
    ("อาหาร/สูตรอาหาร", r"สูตรอาหาร|อาหาร|ทำอาหาร|เมนู|ร้านอาหาร|ขนม|เครื่องดื่ม|วัตถุดิบ|หม่าล่า"),
    ("สุขภาพ", r"สุขภาพ|ออกกำลัง|อาหารเสริม|โรค|หมอ|โรงพยาบาล|ยา|นอนหลับ|โภชนาการ"),
    ("ท่องเที่ยว", r"ท่องเที่ยว|เที่ยว|ทริป|โรงแรม|ที่พัก|ทะเล|ภูเขา|ต่างประเทศ"),
    ("ธุรกิจ/ค้าขาย", r"ธุรกิจ|ค้าขาย|ขายของ|ร้านค้า|การตลาด|ลูกค้า|ยอดขาย|ออนไลน์.*ขาย|startup"),
    ("ความรู้/พัฒนาตัวเอง", r"ความรู้|พัฒนาตัวเอง|ทักษะ|เรียนรู้|ภาษาอังกฤษ|ภาษาไทย|มารยาท|แรงบันดาลใจ|mindset|นิสัย"),
    ("ข่าว/สังคม", r"ข่าว|สังคม|การเมือง|เศรษฐกิจ|เหตุการณ์|รัฐบาล"),
    ("บันเทิง", r"บันเทิง|เพลง|หนัง|ละคร|ซีรีส์|ดารา|เกม|ตลก|คอนเสิร์ต"),
]


def job_title(job_id: str) -> str:
    j = get_job(job_id) or {}
    return str(j.get("title") or "")


def pick_category(value, text: str = "") -> str:
    v = str(value or "").strip()
    for c in CLIP_CATEGORIES:
        if v == c:
            return c
    for c in CLIP_CATEGORIES:
        if v and (v in c or c in v):
            return c
    t = (text or "").lower()
    for c, rx in CATEGORY_KEYWORDS:
        if re.search(rx, t, re.I):
            return c
    return "อื่นๆ"

PROMPT = """คุณเป็นระบบถอดเสียงและสรุปคลิปวิดีโอ
งาน:
1) ถอดเสียงพูดในไฟล์เสียงนี้แบบคำต่อคำ ตามภาษาที่พูดจริง (ถ้าเป็นเพลงหรือไม่มีเสียงพูด ให้บอกในสรุป)
2) แบ่งเป็นช่วง (segment) ช่วงละประมาณ 1 ประโยคหรือ 3-10 วินาที พร้อมเวลาเริ่ม/จบเป็นวินาที (ตัวเลข)
3) ระบุภาษาที่พูด เป็นชื่อภาษาภาษาไทย เช่น "ไทย", "อังกฤษ", "จีน", "ญี่ปุ่น"
4) เขียนสรุปเป็นภาษาไทย: ย่อหน้าสั้น 2-4 ประโยค ตามด้วยบรรทัดว่าง แล้วตามด้วยหัวข้อสำคัญ 3-6 ข้อ แต่ละข้อขึ้นต้นด้วย "• "
5) เลือกหมวดหมู่ของคลิป 1 หมวด จากรายการนี้เท่านั้น: "AI/เทคโนโลยี", "งาน/ราชการ", "การเงิน/ลงทุน", "อาหาร/สูตรอาหาร", "สุขภาพ", "ท่องเที่ยว", "ธุรกิจ/ค้าขาย", "ความรู้/พัฒนาตัวเอง", "ข่าว/สังคม", "บันเทิง", "อื่นๆ"
ตอบเป็น JSON เท่านั้น ตามรูปแบบ:
{"language": "...", "category": "...", "summary": "...", "segments": [{"start_sec": 0.0, "end_sec": 3.5, "text": "..."}]}
ห้ามแต่งเนื้อหาที่ไม่มีในเสียง"""


def gemini_transcribe(audio: bytes, title: str, platform: str, duration, youtube_url: str = "") -> dict:
    if not GEMINI_API_KEY:
        raise PipelineError("ระบบยังไม่ได้ตั้งค่า AI")
    hint = f"ชื่อคลิป: {title or '-'} | แพลตฟอร์ม: {platform} | ความยาว: {fmt_duration(duration) or '-'}"
    if youtube_url:
        media = {"file_data": {"file_uri": youtube_url}}
    else:
        media = {"inline_data": {"mime_type": "audio/mp3", "data": base64.b64encode(audio).decode()}}
    gen = {"responseMimeType": "application/json", "temperature": 0.1}
    if youtube_url:
        gen["mediaResolution"] = "MEDIA_RESOLUTION_LOW"
    body = {
        "contents": [{"role": "user", "parts": [media, {"text": PROMPT + "\n" + hint}]}],
        "generationConfig": gen,
    }
    last = ""
    with httpx.Client(timeout=httpx.Timeout(240.0, connect=20.0)) as client:
        for model in GEMINI_MODELS:
            for attempt in range(2):
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
                try:
                    resp = client.post(url, json=body, headers={"x-goog-api-key": GEMINI_API_KEY})
                except httpx.HTTPError as e:
                    last = f"{model}: network {type(e).__name__}"
                    time.sleep(2)
                    continue
                if resp.status_code == 200:
                    data = resp.json()
                    try:
                        parts = data["candidates"][0]["content"]["parts"]
                        text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
                    except (KeyError, IndexError):
                        last = f"{model}: empty response"
                        break
                    parsed = parse_json_loose(text)
                    if parsed is not None:
                        log.info("gemini ok with %s", model)
                        return parsed
                    last = f"{model}: bad json"
                    break
                last = f"{model}: HTTP {resp.status_code}"
                log.info("gemini %s -> HTTP %s", model, resp.status_code)
                if resp.status_code in (429, 500, 503):
                    time.sleep(3)
                    continue
                break  # 400/403/404 -> next model
    log.warning("gemini failed: %s", last)
    if "429" in last:
        raise PipelineError("โควตา AI ฟรีเต็มชั่วคราว ลองใหม่อีกครั้งภายหลัง")
    raise PipelineError("AI ถอดเสียงไม่สำเร็จ ลองใหม่อีกครั้ง")


def parse_json_loose(text: str):
    t = (text or "").strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t)
    try:
        v = json.loads(t)
        return v if isinstance(v, dict) else None
    except ValueError:
        i, j = t.find("{"), t.rfind("}")
        if i >= 0 and j > i:
            try:
                v = json.loads(t[i:j + 1])
                return v if isinstance(v, dict) else None
            except ValueError:
                return None
    return None


def normalize_segments(segs, duration):
    out = []
    if not isinstance(segs, list):
        return out
    for s in segs:
        if not isinstance(s, dict):
            continue
        text = str(s.get("text") or "").strip()
        if not text:
            continue
        st = to_sec(s.get("start_sec", s.get("start")))
        en = to_sec(s.get("end_sec", s.get("end")))
        out.append({"start_sec": st, "end_sec": en, "text": text})
    prev_end = 0.0
    for i, s in enumerate(out):
        if s["start_sec"] is None:
            s["start_sec"] = prev_end
        if s["start_sec"] < prev_end - 0.5:
            s["start_sec"] = prev_end
        if s["end_sec"] is None or s["end_sec"] <= s["start_sec"]:
            nxt = out[i + 1]["start_sec"] if i + 1 < len(out) and out[i + 1]["start_sec"] is not None else None
            s["end_sec"] = nxt if nxt and nxt > s["start_sec"] else s["start_sec"] + max(1.5, len(s["text"]) * 0.08)
        prev_end = s["end_sec"]
    return out


def to_sec(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    try:
        if ":" in s:
            parts = [float(p) for p in s.split(":")]
            total = 0.0
            for p in parts:
                total = total * 60 + p
            return total
        return float(s)
    except ValueError:
        return None


# ---------------------------------------------------------------- API
class JobIn(BaseModel):
    url: str


@app.api_route("/health", methods=["GET", "HEAD"])
def health():
    return {"status": "ok"}


@app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
def root():
    body = """<div class="hero"><h1>🎬 Akira ถอดเสียงคลิปวิดีโอ</h1><div class="sub">สถานะระบบ: ✅ พร้อมใช้งาน</div>
<div class="meta"><span class="chip">📺 YouTube</span><span class="chip">🎵 TikTok</span><span class="chip">📸 Instagram</span><span class="chip">📘 Facebook</span></div></div>
<div class="card"><h2>วิธีใช้งานผ่าน LINE บอท Akira</h2>
<p class="summary">1. ส่งลิงก์คลิปจาก YouTube (พร้อมคำว่า "ถอดเสียง"), TikTok, Instagram หรือ Facebook เข้าแชต LINE บอท Akira
2. บอทจะตอบกลับทันทีพร้อมปุ่ม "🔄 ดูผลลัพธ์ใน LINE" และลิงก์หน้าเว็บที่รีเฟรชเอง
3. เมื่อเสร็จแล้วสามารถอ่านสรุปภาษาไทย คัดลอกข้อความ หรือดาวน์โหลดไฟล์ TXT / SRT / VTT ได้เลย</p>
<div class="btns"><a class="btn primary" href="/demo">👀 ดูตัวอย่างผลลัพธ์</a></div>
<p class="muted">หมายเหตุ: หากเซิร์ฟเวอร์พักอยู่ ครั้งแรกอาจใช้เวลาปลุกสักครู่</p></div>"""
    return HTMLResponse(page_shell("Akira ถอดเสียงคลิปวิดีโอ", body, False), headers=NO_STORE)


@app.post("/api/jobs", status_code=202)
def create_job(body: JobIn, request: Request, x_api_secret: str = Header(default="")):
    check_secret(x_api_secret)
    url = (body.url or "").strip()
    if len(url) > 2000:
        raise HTTPException(status_code=400, detail="url too long")
    platform = detect_platform(url)
    if not platform:
        raise HTTPException(status_code=400, detail="unsupported url (YouTube, TikTok, Instagram, Facebook only)")
    job_id = secrets.token_urlsafe(9)
    token = secrets.token_urlsafe(18)
    job = {
        "job_id": job_id, "token": token, "url": url, "platform": platform,
        "status": "queued", "step": "รอเริ่มทำงาน", "title": "", "duration_sec": None, "duration_text": "",
        "language": "", "summary": "", "segments": [], "transcript": "", "files": {}, "error": None,
        "created_at": time.time(), "updated_at": time.time(),
    }
    save_job(job)
    threading.Thread(target=pipeline, args=(job_id,), daemon=True).start()
    view_url = f"{base_url(request)}/r/{job_id}?t={token}"
    return JSONResponse(status_code=202, content={"job_id": job_id, "status": "queued", "platform": platform,
                                                  "view_url": view_url})


def job_public(job: dict, base: str) -> dict:
    view = f"{base}/r/{job['job_id']}?t={job['token']}"
    dl = {f: f"{base}/r/{job['job_id']}/download/{f}?t={job['token']}" for f in ("txt", "srt", "vtt")}
    tr = job.get("transcript") or ""
    return {
        "job_id": job["job_id"], "status": job["status"], "step": job.get("step", ""),
        "platform": job.get("platform", ""), "title": job.get("title", ""),
        "duration_sec": job.get("duration_sec"), "duration_text": job.get("duration_text", ""),
        "language": job.get("language", ""), "category": job.get("category", "") or ("อื่นๆ" if job.get("status") == "done" else ""),
        "summary": job.get("summary", ""),
        "transcript_preview": tr[:600], "transcript": tr, "url": job.get("url", ""),
        "view_url": view, "download_urls": dl, "error": job.get("error"),
    }


@app.get("/api/jobs/{job_id}")
def job_status(job_id: str, request: Request, x_api_secret: str = Header(default="")):
    check_secret(x_api_secret)
    job = get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="job not found")
    return job_public(job, base_url(request))


def check_view(job_id: str, t: str):
    job = get_job(job_id)
    if not job or not t or not hmac.compare_digest(str(t).encode(), str(job["token"]).encode()):
        return None
    return job


@app.get("/r/{job_id}/download/{fmt}")
def download(job_id: str, fmt: str, t: str = ""):
    job = check_view(job_id, t)
    if not job:
        return PlainTextResponse("ไม่พบผลลัพธ์ หรือลิงก์ไม่ถูกต้อง", status_code=404)
    if fmt not in ("txt", "srt", "vtt"):
        return PlainTextResponse("รูปแบบไฟล์ไม่ถูกต้อง", status_code=400)
    if job["status"] != "done":
        return PlainTextResponse("ยังถอดเสียงไม่เสร็จ", status_code=409)
    content = (job.get("files") or {}).get(fmt, "")
    mime = {"txt": "text/plain", "srt": "application/x-subrip", "vtt": "text/vtt"}[fmt]
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", job.get("title") or "transcript")[:40].strip("_") or "transcript"
    fname = f"{safe}_{job_id}.{fmt}"
    return Response(content=content.encode("utf-8"), media_type=f"{mime}; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{fname}"',
                             "Cache-Control": "no-store"})


PAGE_CSS = """
*{box-sizing:border-box}body{margin:0;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','Noto Sans Thai',Tahoma,sans-serif;background:#f4f6fb;color:#1f2937}
.wrap{max-width:720px;margin:0 auto;padding:16px}
.hero{background:#1e2a46;color:#fff;border-radius:16px;padding:18px 18px 16px}
.hero h1{font-size:20px;margin:0 0 6px}.hero .sub{color:#bec8dc;font-size:13px;word-break:break-word}
.card{background:#fff;border-radius:16px;padding:16px;margin-top:14px;box-shadow:0 1px 3px rgba(0,0,0,.06)}
.card h2{font-size:16px;margin:0 0 10px;color:#1e2a46}
.meta{display:flex;flex-wrap:wrap;gap:8px;margin-top:10px}
.chip.cat{background:#fff4d6;color:#7a4b00;font-weight:600}.chip{background:#eef2f8;color:#1e2a46;border-radius:999px;padding:4px 10px;font-size:13px}
.summary{white-space:pre-wrap;line-height:1.65;font-size:15px}
.transcript{line-height:1.7;font-size:15px;max-height:60vh;overflow:auto;background:#fafbfe;border:1px solid #e5e7eb;border-radius:10px;padding:12px;white-space:pre-wrap}
.btns{display:flex;flex-wrap:wrap;gap:8px;margin-top:12px}
.btn{flex:1 1 30%;min-width:96px;text-align:center;border:0;border-radius:12px;padding:12px 10px;font-size:15px;font-weight:600;text-decoration:none;cursor:pointer}
.btn.primary{background:#2563eb;color:#fff}.btn.dl{background:#eef2f8;color:#1e2a46}
.spin{width:42px;height:42px;border:4px solid #dbe3f3;border-top-color:#2563eb;border-radius:50%;animation:s 1s linear infinite;margin:10px auto}
@keyframes s{to{transform:rotate(360deg)}}
.center{text-align:center}.muted{color:#6b7280;font-size:13px}
.err{background:#fdecec;color:#c0392b;border-radius:12px;padding:12px}
.foot{color:#9ca3af;font-size:12px;text-align:center;margin:18px 0}
.seg{margin:0 0 8px}.seg .t{color:#6b7280;font-size:12px;margin-right:6px}
"""


def page_shell(title: str, body: str, refresh: bool) -> str:
    meta = '<meta http-equiv="refresh" content="4">' if refresh else ""
    return f"""<!doctype html><html lang="th"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">{meta}
<meta name="robots" content="noindex,nofollow"><title>{html.escape(title)}</title><style>{PAGE_CSS}</style></head>
<body><div class="wrap">{body}<div class="foot">AI ถอดเสียงและสรุป อาจมีคลาดเคลื่อน ควรตรวจสอบก่อนนำไปใช้</div></div></body></html>"""


NO_STORE = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex"}


@app.get("/r/{job_id}", response_class=HTMLResponse)
def result_page(job_id: str, t: str = ""):
    return render_result(job_id, t)


def render_result(job_id: str, t: str, job=None, demo: bool = False):
    if job is None:
        job = check_view(job_id, t)
    if not job:
        return HTMLResponse(page_shell("ไม่พบผลลัพธ์",
            '<div class="card center"><h2>❓ ไม่พบผลลัพธ์</h2><p class="muted">ลิงก์อาจไม่ถูกต้อง หรือผลลัพธ์หมดอายุ (เซิร์ฟเวอร์รีสตาร์ท)<br>ส่งลิงก์คลิปเข้า Akira อีกครั้งได้เลย</p></div>',
            False), status_code=404, headers=NO_STORE)
    e = html.escape
    plat = e(job.get("platform") or "")
    status = job["status"]
    if status in ("queued", "processing"):
        body = f"""<div class="hero"><h1>🎬 กำลังถอดเสียงคลิป...</h1><div class="sub">{plat}</div></div>
<div class="card center"><div class="spin"></div><h2>{e(job.get('step') or 'กำลังทำงาน')}</h2>
<p class="muted">หน้านี้จะรีเฟรชเองทุก 4 วินาที ปกติใช้เวลาประมาณ 30 วินาที – 2 นาที<br>ปิดหน้านี้แล้วกลับมาเปิดใหม่ได้</p></div>"""
        return HTMLResponse(page_shell("กำลังถอดเสียงคลิป", body, True), headers=NO_STORE)
    if status == "failed":
        body = f"""<div class="hero"><h1>⚠️ ถอดเสียงไม่สำเร็จ</h1><div class="sub">{plat}</div></div>
<div class="card"><div class="err">{e(job.get('error') or 'เกิดข้อผิดพลาด')}</div>
<p class="muted">ส่งลิงก์คลิปเข้า Akira อีกครั้งเพื่อลองใหม่ได้</p></div>"""
        return HTMLResponse(page_shell("ถอดเสียงไม่สำเร็จ", body, False), headers=NO_STORE)
    dl_base = "/demo/download" if demo else f"/r/{e(job_id)}/download"
    q = "" if demo else f"?t={e(job['token'])}"
    tok = e(job["token"])
    segs = job.get("segments") or []
    if segs:
        tr_html = "".join(
            f'<p class="seg"><span class="t">{ts(s["start_sec"], ".")[:8]}</span>{e(s["text"])}</p>' for s in segs)
    else:
        tr_html = e(job.get("transcript") or "-")
    copy_text = json.dumps((job.get("summary") or "") + "\n\n" + (job.get("transcript") or ""), ensure_ascii=False)
    copy_text = copy_text.replace("</", "<\\/")
    jid = e(job_id)
    body = f"""<div class="hero">{'<div class="sub" style="margin-bottom:6px">📌 ตัวอย่างผลลัพธ์จริง (เปิดดูได้ตลอด ไม่หมดอายุ)</div>' if demo else ''}<h1>✅ ถอดเสียงเรียบร้อย</h1><div class="sub">{e(job.get('title') or '')}</div>
<div class="meta"><span class="chip">📺 {plat}</span><span class="chip">⏱ {e(job.get('duration_text') or '-')}</span><span class="chip">🗣 {e(job.get('language') or '-')}</span><span class="chip cat">🏷️ {e(job.get('category') or 'อื่นๆ')}</span></div></div>
<div class="card"><h2>📝 สรุปภาษาไทย</h2><div class="summary">{e(job.get('summary') or '-')}</div></div>
<div class="card"><h2>📄 ข้อความถอดเสียงทั้งหมด</h2><div class="transcript" id="tr">{tr_html}</div>
<div class="btns"><button class="btn primary" id="copy" onclick="cp()">📋 คัดลอกข้อความ</button></div>
<div class="btns"><a class="btn dl" href="{dl_base}/txt{q}">⬇️ TXT</a><a class="btn dl" href="{dl_base}/srt{q}">⬇️ SRT</a><a class="btn dl" href="{dl_base}/vtt{q}">⬇️ VTT</a></div></div>
<script>
var COPY_TEXT = {copy_text};
function cp(){{var b=document.getElementById('copy');
function ok(){{b.textContent='✅ คัดลอกแล้ว';setTimeout(function(){{b.textContent='📋 คัดลอกข้อความ'}},2000)}}
function fb(){{var ta=document.createElement('textarea');ta.value=COPY_TEXT;document.body.appendChild(ta);ta.select();try{{document.execCommand('copy');ok()}}catch(e){{}}document.body.removeChild(ta)}}
if(navigator.clipboard&&navigator.clipboard.writeText){{navigator.clipboard.writeText(COPY_TEXT).then(ok,fb)}}else{{fb()}}}}
</script>"""
    return HTMLResponse(page_shell("ผลถอดเสียงคลิป", body, False), headers=NO_STORE)


# ---------------------------------------------------------------- permanent demo
DEMO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "demo_data.json")


def demo_job():
    try:
        with open(DEMO_PATH, encoding="utf-8") as f:
            job = json.load(f)
    except (OSError, ValueError):
        return None
    job["files"] = dict(job.get("files") or {})
    job["files"]["txt"] = build_txt(job)
    return job


@app.api_route("/demo", methods=["GET", "HEAD"], response_class=HTMLResponse)
def demo_page():
    job = demo_job()
    if not job:
        return HTMLResponse(page_shell("ไม่พบตัวอย่าง", '<div class="card center"><h2>❓ ไม่พบตัวอย่าง</h2></div>', False),
                            status_code=404)
    return render_result("demo", "", job=job, demo=True)


@app.get("/demo/download/{fmt}")
def demo_download(fmt: str):
    job = demo_job()
    if not job:
        return PlainTextResponse("ไม่พบตัวอย่าง", status_code=404)
    if fmt not in ("txt", "srt", "vtt"):
        return PlainTextResponse("รูปแบบไฟล์ไม่ถูกต้อง", status_code=400)
    content = job["files"].get(fmt, "")
    mime = {"txt": "text/plain", "srt": "application/x-subrip", "vtt": "text/vtt"}[fmt]
    return Response(content=content.encode("utf-8"), media_type=f"{mime}; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="akira_demo.{fmt}"'})
