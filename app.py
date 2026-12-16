import http.server
import json
import os
import re
import subprocess
import urllib.parse
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DOWNLOADS_DIR = BASE_DIR / "downloads"
DOWNLOADS_DIR.mkdir(exist_ok=True)


def sanitize_filename(name: str) -> str:
    return re.sub(r'[\\/*?:"<>|]', "_", name).strip()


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

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            return self._send_json(400, {"error": "Invalid JSON"})

        url = (payload.get("url") or "").strip()
        if not url:
            return self._send_json(400, {"error": "YouTube URL is required"})

        if self.path == "/api/info":
            try:
                res = subprocess.run(
                    ["yt-dlp", "--dump-json", "--no-playlist", "--no-warnings", url],
                    capture_output=True,
                    text=True,
                    timeout=90,
                )
                if res.returncode != 0:
                    return self._send_json(400, {"error": res.stderr.strip() or "Failed to fetch video info"})

                info = json.loads(res.stdout)
                heights = sorted(
                    {
                        f.get("height")
                        for f in info.get("formats", [])
                        if f.get("vcodec") != "none" and f.get("height")
                    },
                    reverse=True,
                )
                return self._send_json(
                    200,
                    {
                        "title": info.get("title", "Video"),
                        "thumbnail": info.get("thumbnail", ""),
                        "duration": info.get("duration_string", ""),
                        "uploader": info.get("uploader", ""),
                        "heights": heights,
                    },
                )
            except Exception as e:
                return self._send_json(500, {"error": str(e)})

        if self.path == "/api/download":
            mode = payload.get("mode", "video")
            height = payload.get("height")

            try:
                out_template = str(DOWNLOADS_DIR / "%(title)s [%(id)s].%(ext)s")
                if mode == "audio":
                    cmd = [
                        "yt-dlp",
                        "--no-playlist",
                        "-x",
                        "--audio-format",
                        "mp3",
                        "--audio-quality",
                        "0",
                        "-o",
                        out_template,
                        "--print",
                        "after_move:filepath",
                        url,
                    ]
                else:
                    fmt = (
                        f"bestvideo[height<={height}]+bestaudio/best[height<={height}]"
                        if height
                        else "bestvideo+bestaudio/best"
                    )
                    cmd = [
                        "yt-dlp",
                        "--no-playlist",
                        "-f",
                        fmt,
                        "--merge-output-format",
                        "mp4",
                        "-o",
                        out_template,
                        "--print",
                        "after_move:filepath",
                        url,
                    ]

                res = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
                if res.returncode != 0:
                    return self._send_json(400, {"error": res.stderr.strip() or "Download failed"})

                filepath = Path(res.stdout.strip().splitlines()[-1])
                rel = urllib.parse.quote(filepath.name)
                return self._send_json(
                    200,
                    {
                        "filename": filepath.name,
                        "downloadUrl": f"/downloads/{rel}",
                    },
                )
            except Exception as e:
                return self._send_json(500, {"error": str(e)})

        self._send_json(404, {"error": "Not found"})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    print(f"YouTube Downloader running at http://0.0.0.0:{port}")
    http.server.ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
