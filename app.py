import base64
import http.server
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse
import uuid
import zipfile
from collections import defaultdict
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DOWNLOADS_DIR = BASE_DIR / "downloads"
DOWNLOADS_DIR.mkdir(exist_ok=True)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("ytdl")

YOUTUBE_RE = re.compile(
    r"^https?://(www\.|m\.|music\.)?(youtube\.com/(watch\?.*v=|shorts/|embed/|playlist\?list=)|youtu\.be/)[\w\-?=&%/]+"
)
IG_RE = re.compile(
    r"^https?://(www\.|m\.)?instagram\.com/(p|reel|reels|tv|stories|s)/[\w.\-/?=&%]+$"
)

# In-memory stores
INFO_CACHE = {}  # url -> (timestamp, data)
CACHE_TTL = 600  # 10 minutes
RATE_LIMIT = defaultdict(list)  # ip -> [timestamps]
JOBS = {}  # job_id -> {status, progress, speed, eta, filename, downloadUrl, error}
JOBS_LOCK = threading.Lock()


def is_valid_youtube_url(url: str) -> bool:
    return bool(YOUTUBE_RE.match(url))


def check_rate_limit(ip: str, limit: int = 30, window: int = 60) -> bool:
    now = time.time()
    RATE_LIMIT[ip] = [t for t in RATE_LIMIT[ip] if now - t < window]
    if len(RATE_LIMIT[ip]) >= limit:
        return False
    RATE_LIMIT[ip].append(now)
    return True


COOKIES_FILE = None
_raw_cookies = os.environ.get("YTDLP_COOKIES", "").strip()
if _raw_cookies:
    try:
        if "# Netscape HTTP Cookie File" not in _raw_cookies and "\t" not in _raw_cookies:
            _raw_cookies = base64.b64decode(_raw_cookies).decode("utf-8", errors="replace")
        _cpath = Path(tempfile.gettempdir()) / "yt_cookies.txt"
        _cpath.write_text(_raw_cookies, encoding="utf-8")
        COOKIES_FILE = str(_cpath)
        log.info("Loaded YTDLP_COOKIES from environment.")
    except Exception as e:
        log.warning(f"Failed to parse YTDLP_COOKIES: {e}")

YTDLP_PROXY = os.environ.get("YTDLP_PROXY", "").strip()
HAS_NODE = shutil.which("node") is not None

YT_CLIENT_STRATEGIES = [
    None,
    "youtube:player_client=tv_embedded,web_embedded",
    "youtube:player_client=ios,mweb",
    "youtube:player_client=tv,android,web",
]


def build_ytdlp_base_cmd(is_youtube: bool = True, extractor_args: str | None = None) -> list[str]:
    cmd = ["yt-dlp", "--no-warnings"]
    if HAS_NODE:
        cmd += ["--js-runtimes", "node"]
    if YTDLP_PROXY:
        cmd += ["--proxy", YTDLP_PROXY]
    if COOKIES_FILE:
        cmd += ["--cookies", COOKIES_FILE]
    if is_youtube and extractor_args:
        cmd += ["--extractor-args", extractor_args]
    return cmd


def friendly_error(stderr: str) -> str:
    s = stderr.lower()
    if "private video" in s:
        return "This video is private and cannot be downloaded."
    if "sign in to confirm your age" in s or "age-restricted" in s:
        return "This video is age-restricted and requires sign-in."
    if "sign in to confirm you're not a bot" in s or "confirm you’re not a bot" in s:
        return "YouTube blocked this server IP with a bot check. Configure YTDLP_COOKIES or YTDLP_PROXY on the server."
    if "failed to extract any player response" in s:
        return "YouTube temporarily blocked player extraction from this server IP. Please retry or configure YTDLP_COOKIES / YTDLP_PROXY."
    if "video unavailable" in s or "not available" in s:
        return "This video is unavailable or has been removed."
    if "copyright" in s:
        return "This video is blocked due to copyright restrictions."
    return stderr.strip().splitlines()[-1] if stderr.strip() else "Download failed."


def cleanup_worker():
    """Delete temporary downloaded files older than 20 minutes."""
    while True:
        time.sleep(300)
        cutoff = time.time() - 1200
        for f in DOWNLOADS_DIR.iterdir():
            try:
                if f.is_file() and f.stat().st_mtime < cutoff:
                    f.unlink()
                    log.info(f"Cleaned up expired file: {f.name}")
            except Exception as e:
                log.warning(f"Cleanup error for {f}: {e}")


def run_download_job(job_id: str, payload: dict):
    url = payload["url"]
    mode = payload.get("mode", "video")
    ext = payload.get("ext", "mp4")
    height = payload.get("height")
    start_time = (payload.get("start") or "").strip()
    end_time = (payload.get("end") or "").strip()
    sub_lang = payload.get("subLang")

    out_template = str(DOWNLOADS_DIR / f"{job_id}_%(title)s.%(ext)s")
    is_yt = is_valid_youtube_url(url)
    strategies = YT_CLIENT_STRATEGIES if is_yt else [None]

    def build_dl_cmd(extractor_args: str | None) -> list[str]:
        cmd = build_ytdlp_base_cmd(is_youtube=is_yt, extractor_args=extractor_args) + ["--no-playlist", "--newline"]
        if start_time or end_time:
            section = f"*{start_time or '0'}-{end_time or 'inf'}"
            cmd += ["--download-sections", section, "--force-keyframes-at-cuts"]

        if mode == "audio":
            audio_fmt = "m4a" if ext == "m4a" else "mp3"
            cmd += ["-x", "--audio-format", audio_fmt, "--audio-quality", "0"]
        else:
            if ext == "webm":
                fmt = f"bestvideo[height<={height}][ext=webm]+bestaudio[ext=webm]/best[height<={height}]" if height else "bestvideo[ext=webm]+bestaudio[ext=webm]/best"
                cmd += ["-f", fmt, "--merge-output-format", "webm"]
            else:
                fmt = f"bestvideo[height<={height}]+bestaudio/best[height<={height}]" if height else "bestvideo+bestaudio/best"
                cmd += ["-f", fmt, "--merge-output-format", "mp4"]

        if sub_lang:
            cmd += ["--write-subs", "--write-auto-subs", "--sub-langs", sub_lang, "--sub-format", "srt/vtt"]

        cmd += ["-o", out_template, "--print", "after_move:filepath", url]
        return cmd

    try:
        filepath = None
        last_err = ""
        prog_re = re.compile(r"\[download\]\s+(\d+(?:\.\d+)?)%.*?at\s+(\S+)\s+ETA\s+(\S+)")

        for strat in strategies:
            cmd = build_dl_cmd(strat)
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
            filepath = None
            err_lines = []

            for line in proc.stdout:
                m = prog_re.search(line)
                if m:
                    with JOBS_LOCK:
                        JOBS[job_id]["progress"] = float(m.group(1))
                        JOBS[job_id]["speed"] = m.group(2)
                        JOBS[job_id]["eta"] = m.group(3)
                elif line.strip() and not line.startswith("["):
                    candidate = Path(line.strip())
                    if candidate.exists():
                        filepath = candidate
                    else:
                        err_lines.append(line.strip())

            proc.wait()
            if proc.returncode == 0 and filepath:
                break
            last_err = "\n".join(err_lines)
            log.warning(f"Download strategy {strat} failed for {url}: {last_err}")

        if not filepath:
            with JOBS_LOCK:
                JOBS[job_id]["status"] = "error"
                JOBS[job_id]["error"] = friendly_error(last_err) if last_err else "Download failed or video is restricted."
            return

        with JOBS_LOCK:
            JOBS[job_id]["status"] = "done"
            JOBS[job_id]["progress"] = 100.0
            JOBS[job_id]["filename"] = filepath.name
            JOBS[job_id]["downloadUrl"] = f"/downloads/{urllib.parse.quote(filepath.name)}"
    except Exception as e:
        with JOBS_LOCK:
            JOBS[job_id]["status"] = "error"
            JOBS[job_id]["error"] = str(e)


class Handler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(BASE_DIR), **kwargs)

    def _send_json(self, status: int, data: dict):
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/api/progress/"):
            job_id = self.path.split("/api/progress/")[-1].strip()
            with JOBS_LOCK:
                job = JOBS.get(job_id)
            if not job:
                return self._send_json(404, {"error": "Job not found"})
            return self._send_json(200, job)
        return super().do_GET()

    def do_POST(self):
        ip = self.client_address[0]
        if not check_rate_limit(ip):
            return self._send_json(429, {"error": "Too many requests. Please wait a minute."})

        length = int(self.headers.get("Content-Length", 0))
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return self._send_json(400, {"error": "Invalid JSON"})

        if self.path == "/api/info":
            url = (payload.get("url") or "").strip()
            if not is_valid_youtube_url(url):
                return self._send_json(400, {"error": "Please enter a valid YouTube URL."})

            cached = INFO_CACHE.get(url)
            if cached and time.time() - cached[0] < CACHE_TTL:
                return self._send_json(200, cached[1])

            try:
                res = None
                for strat in YT_CLIENT_STRATEGIES:
                    cmd = build_ytdlp_base_cmd(is_youtube=True, extractor_args=strat) + ["--dump-json", "--no-playlist", url]
                    res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
                    if res.returncode == 0 and res.stdout.strip():
                        break
                    log.warning(f"Info strategy {strat} failed for {url}: {res.stderr.strip()}")
                if not res or res.returncode != 0:
                    return self._send_json(400, {"error": friendly_error(res.stderr if res else "")})

                info = json.loads(res.stdout)
                formats_map = {}
                for f in info.get("formats", []):
                    h = f.get("height")
                    if f.get("vcodec") != "none" and h:
                        size = f.get("filesize") or f.get("filesize_approx") or 0
                        if h not in formats_map or size > formats_map[h]:
                            formats_map[h] = size

                qualities = [
                    {"height": h, "sizeMB": round(s / (1024 * 1024), 1) if s else None}
                    for h, s in sorted(formats_map.items(), reverse=True)
                ]
                data = {
                    "title": info.get("title", "Video"),
                    "thumbnail": info.get("thumbnail", ""),
                    "duration": info.get("duration_string", ""),
                    "uploader": info.get("uploader", ""),
                    "qualities": qualities,
                    "subtitles": list((info.get("subtitles") or {}).keys())[:10],
                }
                INFO_CACHE[url] = (time.time(), data)
                return self._send_json(200, data)
            except Exception as e:
                return self._send_json(500, {"error": str(e)})

        if self.path == "/api/playlist":
            url = (payload.get("url") or "").strip()
            if not is_valid_youtube_url(url):
                return self._send_json(400, {"error": "Invalid YouTube playlist URL."})
            try:
                res = subprocess.run(
                    ["yt-dlp", "--flat-playlist", "--dump-single-json", "--no-warnings", url],
                    capture_output=True, text=True, timeout=90
                )
                if res.returncode != 0:
                    return self._send_json(400, {"error": friendly_error(res.stderr)})
                pl = json.loads(res.stdout)
                entries = [
                    {"id": e.get("id"), "title": e.get("title"), "url": f"https://www.youtube.com/watch?v={e.get('id')}"}
                    for e in (pl.get("entries") or [])[:50] if e.get("id")
                ]
                return self._send_json(200, {"title": pl.get("title", "Playlist"), "entries": entries})
            except Exception as e:
                return self._send_json(500, {"error": str(e)})

        if self.path == "/api/download":
            url = (payload.get("url") or "").strip()
            if not is_valid_youtube_url(url):
                return self._send_json(400, {"error": "Invalid YouTube URL."})
            job_id = uuid.uuid4().hex[:10]
            with JOBS_LOCK:
                JOBS[job_id] = {"status": "running", "progress": 0.0, "speed": "-", "eta": "-"}
            threading.Thread(target=run_download_job, args=(job_id, payload), daemon=True).start()
            return self._send_json(202, {"jobId": job_id})

        if self.path == "/api/zip":
            files = payload.get("filenames") or []
            zip_name = f"ytdl_bundle_{uuid.uuid4().hex[:6]}.zip"
            zip_path = DOWNLOADS_DIR / zip_name
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
                for fn in files:
                    p = DOWNLOADS_DIR / Path(fn).name
                    if p.exists():
                        zf.write(p, arcname=p.name)
            return self._send_json(200, {"filename": zip_name, "downloadUrl": f"/downloads/{zip_name}"})

        if self.path == "/api/ig/info":
            url = (payload.get("url") or "").strip().split("?")[0]
            if not IG_RE.match(url):
                return self._send_json(400, {"error": "Please enter a valid public instagram.com URL."})
            cached = INFO_CACHE.get(url)
            if cached and time.time() - cached[0] < CACHE_TTL:
                return self._send_json(200, cached[1])
            try:
                res = subprocess.run(["yt-dlp", "--dump-json", "--no-warnings", url], capture_output=True, text=True, timeout=60)
                if res.returncode != 0:
                    return self._send_json(400, {"error": friendly_error(res.stderr)})
                info = json.loads(res.stdout.splitlines()[0])
                ig_type = "Reel" if "/reel" in url else "Story" if "/stories/" in url else "IGTV" if "/tv/" in url else "Post"
                data = {
                    "type": ig_type,
                    "title": info.get("title") or "Instagram Post",
                    "username": info.get("uploader") or info.get("channel") or "instagram_user",
                    "caption": info.get("description") or "",
                    "thumbnail": info.get("thumbnail") or "",
                    "duration": info.get("duration_string") or "",
                }
                INFO_CACHE[url] = (time.time(), data)
                return self._send_json(200, data)
            except Exception as e:
                return self._send_json(500, {"error": str(e)})

        if self.path == "/api/ig/download":
            url = (payload.get("url") or "").strip().split("?")[0]
            if not IG_RE.match(url):
                return self._send_json(400, {"error": "Invalid Instagram URL."})
            job_id = uuid.uuid4().hex[:10]
            with JOBS_LOCK:
                JOBS[job_id] = {"status": "running", "progress": 0.0, "speed": "-", "eta": "-"}
            threading.Thread(target=run_download_job, args=(job_id, {**payload, "url": url}), daemon=True).start()
            return self._send_json(202, {"jobId": job_id})

        if self.path == "/api/report":
            log.warning(f"ABUSE REPORT from {ip}: {payload}")
            return self._send_json(200, {"ok": True, "message": "Report submitted. Thank you."})

        self._send_json(404, {"error": "Not found"})


if __name__ == "__main__":
    threading.Thread(target=cleanup_worker, daemon=True).start()
    port = int(os.environ.get("PORT", 8000))
    log.info(f"YouTube Downloader running at http://0.0.0.0:{port}")
    http.server.ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
