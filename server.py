#!/usr/bin/env python3
"""YouTube Clip Downloader — local web UI for yt-dlp.

Run:  python3 server.py   (or double-click start.command)
Then open http://127.0.0.1:8765
Only listens on 127.0.0.1, so only this computer can use it.
"""
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HOST = "127.0.0.1"
PORT = int(os.environ.get("PORT", "8765"))
BASE = Path(__file__).resolve().parent
DOWNLOADS = BASE / "downloads"
DOWNLOADS.mkdir(exist_ok=True)

JOBS = {}
LOCK = threading.Lock()

TIME_RE = re.compile(r"^\d{1,2}(:\d{1,2}){0,2}$")
RANGE_RE = re.compile(r"Downloading \d+ time ranges?: ([\d.]+)-([\d.]+|inf)")
ITEM_RE = re.compile(r"Downloading item (\d+) of (\d+)")
FF_TIME_RE = re.compile(r"time=(-?)(\d+):(\d+):([\d.]+)")
FF_SPEED_RE = re.compile(r"speed=\s*([\d.]+)x")
BROWSERS = {"chrome", "firefox", "safari", "edge", "opera", "brave"}
QUALITIES = {"best": None, "1080": 1080, "720": 720, "480": 480, "360": 360}


MAX_PARALLEL = 2
SLOTS = threading.Semaphore(MAX_PARALLEL)


def to_seconds(t):
    """'1:18:15' -> 4695.0 ; '' -> None"""
    if not t:
        return None
    sec = 0.0
    for part in t.split(":"):
        sec = sec * 60 + float(part)
    return sec


def _clock(sec):
    """4695 -> '1-18-15', 90 -> '1-30' (no ':' because Windows forbids it in file names)"""
    sec = int(sec)
    h, m, s = sec // 3600, sec % 3600 // 60, sec % 60
    return f"{h}-{m:02d}-{s:02d}" if h else f"{m}-{s:02d}"


def _length(sec):
    """314 -> '5m14s', 300 -> '5mins', 45 -> '45s', 3900 -> '1h5mins'"""
    sec = int(round(sec))
    h, m, s = sec // 3600, sec % 3600 // 60, sec % 60
    if sec < 60:
        return f"{s}s"
    out = f"{h}h" if h else ""
    if s:
        return out + f"{m}m{s:02d}s"
    return out + (f"{m}mins" if m else "")


def section_label(start, end):
    """Text added to the file name of a trimmed clip, e.g. ' 1-18-15 5m14s'."""
    if not (start or end):
        return ""
    a = to_seconds(start) or 0.0
    b = to_seconds(end)
    if b is None:
        return f" {_clock(a)} to-end"
    return f" {_clock(a)} {_length(b - a)}"


def build_cmd(url, mode, quality, start, end, playlist=False, cookies=None):
    sec = section_label(start, end)
    cmd = [
        "yt-dlp", "--newline", "--progress", "--color", "never",
        *(["--cookies-from-browser", cookies] if cookies in BROWSERS else []),
        "--progress-template",
        "download:[PROG]%(progress._percent_str)s|%(progress._speed_str)s|%(progress._eta_str)s"
        "|%(info.playlist_index)s|%(info.n_entries)s",
        "--print", "before_dl:[DUR]%(duration)s",
        "--print", "after_move:[FILE]%(filepath)s",
    ]
    if playlist:
        cmd += ["--yes-playlist", "--ignore-errors",
                "-o", str(DOWNLOADS / "%(playlist_title).100B" / f"%(playlist_index)03d - %(title).120B [%(id)s]{sec}.%(ext)s")]
    else:
        cmd += ["--no-playlist", "-o", str(DOWNLOADS / f"%(title).150B [%(id)s]{sec}.%(ext)s")]
    if mode == "audio":
        cmd += ["-x", "--audio-format", "mp3", "--audio-quality", "0"]
    else:
        h = QUALITIES.get(quality)
        fmt = f"bv*[height<={h}]+ba/b[height<={h}]" if h else "bv*+ba/b"
        cmd += ["-f", fmt, "--merge-output-format", "mp4"]
    if start or end:
        cmd += ["--download-sections", f"*{start or '0'}-{end or 'inf'}",
                "--force-keyframes-at-cuts",
                # --print puts yt-dlp in quiet mode, which also silences ffmpeg;
                # turn ffmpeg's "time=… speed=…" stats back on so we can show progress
                "--downloader-args", "ffmpeg_i:-loglevel error -stats"]
    cmd += ["--", url]
    return cmd


def run_job(job_id, cmd):
    with SLOTS:
        if JOBS[job_id].get("status") == "cancelled":
            return
        JOBS[job_id]["stage"] = "กำลังเริ่ม"
        _run_job(job_id, cmd)


def _set_progress(job, pct, stage):
    """Store progress; in playlist mode, scale one clip's percent to the whole playlist."""
    idx, total = job.get("item", 0), job.get("total", 0)
    if job.get("playlist") and total:
        job["percent"] = ((max(idx, 1) - 1) + pct / 100) / total * 100
        job["stage"] = f"คลิปที่ {idx}/{total} · {stage}"
    else:
        job["percent"] = pct
        job["stage"] = stage


def _section_progress(job, line):
    """Section downloads run through ffmpeg, which reports 'time=HH:MM:SS.xx' instead of a percent."""
    m = FF_TIME_RE.search(line)
    start, end = job.get("sec_start"), job.get("sec_end")
    if end is None and job.get("duration"):
        end = job["duration"]
    if not m or start is None or not end or end <= start:
        if m:
            job["stage"] = "กำลังตัดช่วง"
        return
    length = end - start
    done = 0.0 if m.group(1) else int(m.group(2)) * 3600 + int(m.group(3)) * 60 + float(m.group(4))
    pct = min(done / length * 100, 99.9)
    sp = FF_SPEED_RE.search(line)
    speed = float(sp.group(1)) if sp else 0
    job["speed"] = f"{speed:g}x" if speed else ""
    left = (length - done) / speed if speed else None
    job["eta"] = (f"{int(left // 60):02d}:{int(left % 60):02d}" if left is not None and left >= 0 else "")
    _set_progress(job, pct, "กำลังตัดช่วง")


def _run_job(job_id, cmd):
    job = JOBS[job_id]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, bufsize=1)
    except FileNotFoundError:
        job.update(status="error", error="ไม่พบ yt-dlp ในเครื่อง (ติดตั้งด้วย: brew install yt-dlp)")
        return
    job["pid"] = proc.pid
    for line in proc.stdout:
        line = line.rstrip()
        if not line:
            continue
        with LOCK:
            if line.startswith("[PROG]"):
                parts = [p.strip() for p in line[6:].split("|")] + ["", "", "", "", ""]
                try:
                    pct = float(parts[0].rstrip("%"))
                except ValueError:
                    pct = None
                job["speed"], job["eta"] = parts[1], parts[2]
                if parts[3].isdigit() and parts[4].isdigit():
                    job["item"], job["total"] = int(parts[3]), int(parts[4])
                if pct is not None:
                    _set_progress(job, pct, "กำลังดาวน์โหลด")
            elif "time=" in line and "speed=" in line:
                _section_progress(job, line)
            elif line.startswith("[DUR]"):
                try:
                    job["duration"] = float(line[5:])
                except ValueError:
                    job["duration"] = None
            elif line.startswith("[FILE]"):
                job["file"] = line[6:]
                job["files"] = job.get("files", 0) + 1
            else:
                job["log"].append(line)
                job["log"] = job["log"][-40:]
                m = RANGE_RE.search(line)
                if m:
                    job["sec_start"] = float(m.group(1))
                    job["sec_end"] = None if m.group(2) == "inf" else float(m.group(2))
                    _set_progress(job, 0, "กำลังตัดช่วง")
                m = ITEM_RE.search(line)
                if m:
                    job["item"], job["total"] = int(m.group(1)), int(m.group(2))
                if "Sleeping" in line and "[download]" in line:
                    job["stage"] = "รอ YouTube สักครู่"
                if "[Merger]" in line or "[ExtractAudio]" in line or "[VideoConvertor]" in line:
                    job["stage"] = "กำลังรวม/แปลงไฟล์"
    code = proc.wait()
    with LOCK:
        if job.get("status") == "cancelled":
            return
        errs = [l for l in job["log"] if "ERROR" in l]
        if code == 0:
            job.update(status="done", percent=100, stage="เสร็จแล้ว")
        elif job.get("playlist") and job.get("files"):
            # some videos in the playlist failed (private/removed) but others downloaded
            job.update(status="done", percent=100, stage="เสร็จแล้ว",
                       warning=f"บางคลิปโหลดไม่ได้ ({len(errs)} คลิป) เช่น คลิปส่วนตัวหรือถูกลบ")
        else:
            err = errs[-1] if errs else f"yt-dlp จบด้วยรหัส {code}"
            job.update(status="error", error=err, hint=error_hint(err, job.get("cookies")))


def error_hint(err, cookies):
    """Plain-language advice for errors people commonly hit."""
    e = err.lower()
    if "sign in to confirm" in e or "429" in e:
        if not cookies:
            return ("YouTube สงสัยว่าเป็นบอท (มักเกิดหลังโหลดเยอะ ๆ) ให้เลือกเบราว์เซอร์ที่ล็อกอิน YouTube ไว้"
                    "ในช่อง \"ใช้การล็อกอิน YouTube จาก\" แล้วกดดาวน์โหลดอีกครั้ง หรือรอสักพักแล้วลองใหม่")
        return ("ใช้การล็อกอินจากเบราว์เซอร์แล้วยังไม่ผ่าน ให้เปิด youtube.com ในเบราว์เซอร์นั้น"
                "ตรวจว่าล็อกอินอยู่ แล้วลองใหม่ หรือรอสักพัก (YouTube จำกัดการโหลดชั่วคราว)")
    if "cookie" in e or "keyring" in e or "decrypt" in e or "operation not permitted" in e:
        if cookies == "safari":
            return ("อ่านคุกกี้ของ Safari ไม่ได้ ต้องให้สิทธิ์ Full Disk Access กับแอป Terminal ก่อน "
                    "(System Settings → Privacy & Security → Full Disk Access) หรือเลือกเบราว์เซอร์อื่น")
        return ("อ่านคุกกี้จากเบราว์เซอร์ไม่ได้ ตรวจว่าติดตั้งและเคยล็อกอิน YouTube ในเบราว์เซอร์นั้น "
                "ถ้ามีหน้าต่างขอรหัสผ่าน Keychain ให้กด Allow แล้วลองใหม่")
    if "private video" in e or "video unavailable" in e:
        return "คลิปนี้เป็นคลิปส่วนตัวหรือถูกลบแล้ว"
    return ""


def run_update(job_id):
    job = JOBS[job_id]
    try:
        exe = shutil.which("yt-dlp") or ""
        if shutil.which("brew") and ("homebrew" in exe.lower() or "linuxbrew" in exe.lower()):
            cmd = ["brew", "upgrade", "yt-dlp"]          # installed with Homebrew
        else:
            cmd = ["yt-dlp", "-U"]                        # standalone binary updates itself
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        if out.returncode != 0 and "pip" in (out.stdout + out.stderr).lower():
            out = subprocess.run([sys.executable, "-m", "pip", "install", "-U", "yt-dlp"],
                                 capture_output=True, text=True, timeout=600)
        ver = subprocess.run(["yt-dlp", "--version"], capture_output=True, text=True).stdout.strip()
        job["log"] = (out.stdout + out.stderr).strip().splitlines()[-15:]
        job.update(status="done" if out.returncode == 0 else "error",
                   version=ver, error="" if out.returncode == 0 else "อัปเดตไม่สำเร็จ")
    except Exception as e:  # noqa: BLE001
        job.update(status="error", error=str(e))


def reveal(file=None):
    """Show a downloaded file (or the downloads folder) in Finder / Explorer / file manager."""
    system = platform.system()
    if system == "Darwin":
        subprocess.run(["open", "-R", file] if file else ["open", str(DOWNLOADS)])
    elif system == "Windows":
        subprocess.run(["explorer", f"/select,{file}"] if file else ["explorer", str(DOWNLOADS)])
    else:
        subprocess.run(["xdg-open", str(Path(file).parent if file else DOWNLOADS)])


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, data, code=200):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def _same_origin(self):
        origin = self.headers.get("Origin")
        return origin in (None, f"http://{HOST}:{PORT}", f"http://localhost:{PORT}")

    def do_GET(self):
        u = urlparse(self.path)
        if u.path in ("/", "/index.html"):
            body = (BASE / "index.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif u.path == "/api/status":
            jid = parse_qs(u.query).get("id", [""])[0]
            with LOCK:
                job = JOBS.get(jid)
                data = {k: v for k, v in job.items() if k != "pid"} if job else None
            self._json(data or {"error": "ไม่พบงานนี้"}, 200 if data else 404)
        elif u.path == "/api/version":
            ver = subprocess.run(["yt-dlp", "--version"], capture_output=True, text=True).stdout.strip()
            self._json({"version": ver, "folder": str(DOWNLOADS)})
        else:
            self.send_error(404)

    def do_POST(self):
        if not self._same_origin():
            return self._json({"error": "forbidden"}, 403)
        path = urlparse(self.path).path
        try:
            data = self._body()
        except json.JSONDecodeError:
            return self._json({"error": "ข้อมูลไม่ถูกต้อง"}, 400)

        if path == "/api/download":
            urls = data.get("urls") or [data.get("url") or ""]
            urls = list(dict.fromkeys(u.strip() for u in urls if u and u.strip()))
            if not urls:
                return self._json({"error": "ยังไม่ได้ใส่ลิงก์"}, 400)
            bad = [u for u in urls if not re.match(r"^https?://\S+$", u)]
            if bad:
                return self._json({"error": "ลิงก์ไม่ถูกต้อง: " + bad[0]}, 400)
            playlist = bool(data.get("playlist"))
            # "1.18.15" and "1:18:15" both mean 1 h 18 min 15 s
            start = (data.get("start") or "").strip().replace(".", ":")
            end = (data.get("end") or "").strip().replace(".", ":")
            for t, raw in ((start, data.get("start")), (end, data.get("end"))):
                if t and not TIME_RE.match(t):
                    return self._json({"error": f"รูปแบบเวลาไม่ถูกต้อง: {raw.strip()} (ใช้ เช่น 1:30, 1.30 หรือ 1:18:15, 1.18.15)"}, 400)
            if start and end and to_seconds(end) <= to_seconds(start):
                return self._json({"error": "เวลาจบต้องมากกว่าเวลาเริ่ม"}, 400)
            mode = "audio" if data.get("mode") == "audio" else "video"
            quality = data.get("quality") if data.get("quality") in QUALITIES else "1080"
            cookies = data.get("cookies") if data.get("cookies") in BROWSERS else None
            jobs = []
            for url in urls:
                jid = uuid.uuid4().hex[:10]
                JOBS[jid] = {"id": jid, "status": "running", "percent": 0, "speed": "", "eta": "",
                             "stage": "รอคิว", "file": "", "files": 0, "log": [], "error": "",
                             "warning": "", "url": url, "playlist": playlist,
                             "sec_start": (to_seconds(start) or 0.0) if (start or end) else None,
                             "sec_end": to_seconds(end)}
                JOBS[jid]["cookies"] = cookies
                cmd = build_cmd(url, mode, quality, start, end, playlist, cookies)
                threading.Thread(target=run_job, args=(jid, cmd), daemon=True).start()
                jobs.append({"id": jid, "url": url})
            return self._json({"jobs": jobs})

        if path == "/api/cancel":
            job = JOBS.get(data.get("id", ""))
            if job and job["status"] == "running":
                job["status"] = "cancelled"
                if job.get("pid"):
                    try:
                        os.kill(job["pid"], 15)
                    except ProcessLookupError:
                        pass
            return self._json({"ok": True})

        if path == "/api/open-folder":
            f = data.get("file")
            ok = bool(f) and Path(f).resolve().is_relative_to(DOWNLOADS) and Path(f).exists()
            reveal(f if ok else None)
            return self._json({"ok": True})

        if path == "/api/update":
            jid = uuid.uuid4().hex[:10]
            JOBS[jid] = {"id": jid, "status": "running", "log": [], "error": ""}
            threading.Thread(target=run_update, args=(jid,), daemon=True).start()
            return self._json({"id": jid})

        self.send_error(404)


def main():
    url = f"http://{HOST}:{PORT}"
    try:
        server = ThreadingHTTPServer((HOST, PORT), Handler)
    except OSError:
        print(f"เซิร์ฟเวอร์เปิดอยู่แล้ว → {url}")
        webbrowser.open(url)
        return
    print(f"YouTube Clip Downloader พร้อมใช้งานที่ {url}")
    print(f"ไฟล์จะถูกบันทึกที่ {DOWNLOADS}")
    print("ปิดหน้าต่างนี้ (หรือกด Ctrl+C) เพื่อหยุดโปรแกรม")
    threading.Timer(0.6, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
