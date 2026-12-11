#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
محمّل الفيديو - a small local web app.

Paste a video link -> download it as MP4 (highest available quality)
or as MP3 (320 kbps). Runs on your own machine, saves into ./downloads
and serves the finished file back to the browser.

Usage:  python app.py
"""

import os
import re
import sys
import json
import time
import uuid
import shutil
import socket
import threading
import subprocess
import importlib
import webbrowser
from pathlib import Path
from urllib.parse import quote

def _ensure(mod_name, pip_name):
    try:
        return __import__(mod_name)
    except ImportError:
        pass
    print("[setup] installing %s ..." % pip_name, flush=True)
    for extra in ([], ["--user"]):
        try:
            subprocess.check_call([sys.executable, "-m", "pip", "install",
                                   "--upgrade", "--quiet",
                                   "--disable-pip-version-check", *extra, pip_name])
        except Exception:
            continue
        try:
            importlib.invalidate_caches()
        except Exception:
            pass
        try:
            return __import__(mod_name)
        except ImportError:
            continue
    print("Could not install %s.  Run:  pip install %s" % (pip_name, pip_name))
    raise SystemExit(1)


_ensure("flask", "flask")
_ensure("yt_dlp", "yt-dlp")
_ensure("imageio_ffmpeg", "imageio-ffmpeg")
_ensure("qrcode", "qrcode")

from flask import Flask, request, jsonify, send_from_directory
import yt_dlp


BASE_DIR = Path(__file__).resolve().parent
DOWNLOAD_DIR = BASE_DIR / "downloads"
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

app = Flask(__name__)


# --------------------------------------------------------------------------
# ffmpeg: system binary first, otherwise the one bundled by imageio-ffmpeg
# --------------------------------------------------------------------------
def find_ffmpeg():
    for name in ("ffmpeg", "ffmpeg.exe"):
        found = shutil.which(name)
        if found:
            return found
    try:
        import imageio_ffmpeg
        bundled = imageio_ffmpeg.get_ffmpeg_exe()
        if bundled and Path(bundled).exists():
            return bundled
    except Exception:
        pass
    return None


FFMPEG = find_ffmpeg()


# --------------------------------------------------------------------------
# job registry
# --------------------------------------------------------------------------
JOBS = {}
JOBS_ORDER = []
JOBS_LOCK = threading.Lock()
MAX_JOBS = 60


def new_job(url, mode):
    job_id = uuid.uuid4().hex[:12]
    job = {
        "id": job_id,
        "url": url,
        "mode": mode,
        "state": "queued",
        "percent": None,
        "downloaded": 0,
        "total": None,
        "speed": None,
        "eta": None,
        "title": None,
        "filename": None,
        "filesize": None,
        "quality": None,
        "error": None,
        "stage": "في قائمة الانتظار",
        "started_at": time.time(),
        "finished_at": None,
    }
    with JOBS_LOCK:
        JOBS[job_id] = job
        JOBS_ORDER.append(job_id)
        while len(JOBS_ORDER) > MAX_JOBS:
            JOBS.pop(JOBS_ORDER.pop(0), None)
    return job


def set_job(job_id, **fields):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if job:
            job.update(fields)


def get_job(job_id):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        return dict(job) if job else None


# --------------------------------------------------------------------------
# yt-dlp options
# --------------------------------------------------------------------------
def build_opts(job_id, mode):
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "windowsfilenames": True,
        "concurrent_fragment_downloads": 4,
        "retries": 10,
        "fragment_retries": 10,
        "socket_timeout": 30,
        "outtmpl": {"default": str(DOWNLOAD_DIR / "%(title).110B [%(id)s].%(ext)s")},
        "progress_hooks": [lambda d: progress_hook(job_id, d)],
        "postprocessor_hooks": [lambda d: postprocessor_hook(job_id, d)],
    }

    if FFMPEG:
        opts["ffmpeg_location"] = FFMPEG

    if mode == "audio":
        # best audio only; the mp3 conversion is done by hand below so that
        # it works with ffmpeg alone (imageio-ffmpeg ships no ffprobe)
        opts["format"] = "ba/b"
    else:
        # highest video + highest audio, merged into mp4.
        # "/b" is only used when the site offers no separate streams at all.
        opts["format"] = "bv*+ba/b"
        opts["merge_output_format"] = "mp4/mkv"
    return opts


def progress_hook(job_id, d):
    status = d.get("status")
    if status == "downloading":
        total = d.get("total_bytes") or d.get("total_bytes_estimate")
        done = d.get("downloaded_bytes") or 0
        pct = None
        if total:
            pct = min(done / total * 100.0, 99.4)
        set_job(
            job_id,
            state="downloading",
            stage="جارٍ التحميل",
            percent=pct,
            downloaded=done,
            total=total,
            speed=d.get("speed"),
            eta=d.get("eta"),
        )
    elif status == "finished":
        set_job(job_id, state="processing", stage="جارٍ المعالجة", percent=99.6)


def postprocessor_hook(job_id, d):
    if d.get("status") == "started":
        set_job(job_id, state="processing", stage=pp_stage(d.get("postprocessor")),
                percent=99.6)


def pp_stage(name):
    name = (name or "").lower()
    if "merger" in name:
        return "جارٍ دمج الصوت مع الصورة"
    if "extractaudio" in name or "audio" in name:
        return "جارٍ تحويل الصوت إلى MP3"
    if "remux" in name or "videoconvert" in name or "videoremuxer" in name:
        return "جارٍ تجهيز ملف MP4"
    return "جارٍ المعالجة"


def quality_label(info):
    """Human readable 'what did we actually get' line."""
    parts = []
    h = info.get("height")
    if h:
        label = "%dp" % h
        fps = info.get("fps")
        if fps and float(fps) > 30:
            label += str(int(round(float(fps))))
        parts.append(label)
    elif info.get("resolution"):
        parts.append(str(info["resolution"]))
    vcodec = (info.get("vcodec") or "").split(".")[0]
    acodec = (info.get("acodec") or "").split(".")[0]
    codecs = [c.upper() for c in (vcodec, acodec) if c and c != "none"]
    if codecs:
        parts.append(" · ".join(codecs))
    abr = info.get("abr")
    if not h and abr:
        parts.append("%d kbps" % int(abr))
    return " · ".join(parts) if parts else None


def probe_resolution(path):
    """Read the resolution straight from the file with ffmpeg (no ffprobe needed)."""
    if not FFMPEG:
        return None
    try:
        proc = subprocess.run([FFMPEG, "-hide_banner", "-i", str(path)],
                              capture_output=True, text=True, timeout=30)
    except Exception:
        return None
    out = proc.stderr or ""
    if "Video:" not in out:
        return None
    match = re.search(r"(\d{2,5})x(\d{2,5})", out)
    if not match:
        return None
    return "%sp" % match.group(2)


def pick_output_path(info, since_ts):
    """Find the file yt-dlp actually produced (after merging / mp3 conversion)."""
    entries = [e for e in (info.get("entries") or [info]) if e]
    candidates = []
    for entry in entries:
        for req in entry.get("requested_downloads") or []:
            for key in ("filepath", "_filename"):
                p = req.get(key)
                if p:
                    candidates.append(Path(p))
        for key in ("filepath", "_filename"):
            p = entry.get(key)
            if p:
                candidates.append(Path(p))
    for p in candidates:
        if p.exists() and p.is_file():
            return p

    # fallback: a file carrying this video's id, written by this job
    ids = [str(e.get("id")) for e in entries if e.get("id")]
    fresh = []
    for p in DOWNLOAD_DIR.glob("*"):
        try:
            if p.is_file() and p.stat().st_mtime >= since_ts - 5:
                fresh.append(p)
        except OSError:
            continue
    for p in fresh:
        if any(i and i in p.name for i in ids):
            return p
    return max(fresh, key=lambda p: p.stat().st_mtime) if fresh else None


def friendly_error(raw):
    msg = re.sub(r"^ERROR:\s*", "", (raw or "").strip())
    low = msg.lower()
    if "sign in to confirm" in low or "not a bot" in low or "cookies" in low:
        return ("الموقع طلب تسجيل الدخول للتأكد أنك لست روبوتًا. جرّب مرة أخرى بعد قليل، "
                "أو استخدم رابطًا آخر.")
    if "unsupported url" in low:
        return "هذا الرابط غير مدعوم. تأكد أنه رابط فيديو صحيح."
    if "private video" in low or "login required" in low or "members-only" in low:
        return "هذا الفيديو خاص أو يحتاج تسجيل دخول، لذلك لا يمكن تحميله."
    if "video unavailable" in low or "removed" in low or "not available" in low:
        return "هذا الفيديو غير متاح (ربما محذوف أو محظور في منطقتك)."
    if "age" in low and "restrict" in low:
        return "هذا الفيديو مقيّد بالعمر، لذلك يحتاج تسجيل دخول."
    if "ffmpeg" in low:
        return "مشكلة في ffmpeg (المسؤول عن دمج الصوت والصورة). شغّل run.bat مرة أخرى لتثبيت الحزم."
    if any(k in low for k in ("timed out", "timeout", "connection", "network",
                              "temporary failure", "getaddrinfo", "ssl")):
        return "تعذّر الاتصال بالموقع. تأكد من الإنترنت ثم جرّب مرة أخرى."
    if "no space" in low:
        return "لا توجد مساحة كافية على القرص."
    return "تعذّر التحميل: " + msg[:400]


def ffmpeg_to_mp3(src, dst):
    """Convert any audio file to mp3 320 kbps with the plain ffmpeg binary."""
    cmd = [FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
           "-i", str(src), "-vn", "-map", "0:a:0",
           "-c:a", "libmp3lame", "-b:a", "320k",
           "-id3v2_version", "3", str(dst)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
    except FileNotFoundError:
        raise RuntimeError("ffmpeg غير موجود. شغّل run.bat من جديد لتثبيت الحزم.")
    except subprocess.TimeoutExpired:
        raise RuntimeError("استغرق التحويل وقتًا طويلًا. جرّب فيديو أقصر.")
    if proc.returncode != 0 or not Path(dst).exists():
        err = (proc.stderr or "").strip()
        lines = err.splitlines()
        detail = lines[-1] if lines else "unknown error"
        if "matches no streams" in err or "does not contain any stream" in err:
            raise RuntimeError("هذا الفيديو لا يحتوي على مسار صوتي، لذلك لا يمكن استخراج MP3 منه.")
        raise RuntimeError("فشل تحويل الصوت: " + detail[:250])


def run_job(job_id):
    job = get_job(job_id)
    if not job:
        return
    url, mode = job["url"], job["mode"]
    started = time.time()
    set_job(job_id, state="downloading", stage="جارٍ جلب المعلومات", percent=None)
    try:
        with yt_dlp.YoutubeDL(build_opts(job_id, mode)) as ydl:
            info = ydl.extract_info(url, download=True)
        if info and info.get("entries"):
            info = next((e for e in info["entries"] if e), info)
        path = pick_output_path(info or {}, started)
        if path is None or not path.exists():
            raise RuntimeError("انتهى التحميل لكن لم أجد الملف في مجلد downloads.")

        title = (info or {}).get("title") or path.stem
        quality = quality_label(info or {})
        if not quality and mode == "video":
            quality = probe_resolution(path)

        if mode == "audio":
            src = path
            abr = (info or {}).get("abr")
            if src.suffix.lower() == ".mp3":
                # already mp3: keep the original instead of inflating the bitrate
                path = src
                quality = ("MP3 %d kbps (بدون إعادة ترميز)" % int(abr)) if abr else "MP3"
            else:
                set_job(job_id, state="processing", stage="جارٍ التحويل إلى MP3", percent=99.5)
                target = src.with_suffix(".mp3")
                ffmpeg_to_mp3(src, target)
                try:
                    src.unlink()
                except OSError:
                    pass
                path = target
                quality = "MP3 320 kbps"

        size = path.stat().st_size

        set_job(
            job_id,
            state="done",
            stage="تم",
            percent=100.0,
            title=title,
            filename=path.name,
            filesize=size,
            quality=quality,
            speed=None,
            eta=None,
            finished_at=time.time(),
        )
    except Exception as exc:  # noqa: BLE001 - surface everything to the page
        set_job(
            job_id,
            state="error",
            stage="خطأ",
            error=friendly_error(str(exc)),
            percent=None,
            finished_at=time.time(),
        )


# --------------------------------------------------------------------------
# routes
# --------------------------------------------------------------------------
@app.route("/")
def index():
    return HTML, 200, {"Content-Type": "text/html; charset=utf-8"}


@app.route("/api/download", methods=["POST"])
def api_download():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    mode = data.get("mode") or "video"
    if mode not in ("video", "audio"):
        mode = "video"
    if not re.match(r"^https?://", url, re.I):
        return jsonify({"error": "ألصق رابطًا يبدأ بـ http أو https"}), 400
    if FFMPEG is None:
        return jsonify({"error": "ffmpeg غير موجود. شغّل run.bat لتثبيت الحزم من جديد."}), 500
    job = new_job(url, mode)
    threading.Thread(target=run_job, args=(job["id"],), daemon=True).start()
    return jsonify({"job_id": job["id"]})


@app.route("/api/status/<job_id>")
def api_status(job_id):
    job = get_job(job_id)
    if not job:
        return jsonify({"error": "not found"}), 404
    if job["filename"]:
        job["download_url"] = "/files/" + quote(job["filename"])
    return jsonify(job)


@app.route("/files/<path:name>")
def files(name):
    return send_from_directory(str(DOWNLOAD_DIR), name, as_attachment=True,
                               download_name=os.path.basename(name))


def port_is_free(port):
    """Free means nothing answers there and we can bind it.

    SO_REUSEADDR keeps a recently closed server (TIME_WAIT) from pushing the
    app onto a different port every time it is restarted.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.4)
        try:
            probe.connect(("127.0.0.1", port))
            return False
        except OSError:
            pass
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def free_port(start=5000, tries=25):
    for port in range(start, start + tries):
        if port_is_free(port):
            return port
    return start


def lan_ips():
    ips = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        if ip and not ip.startswith("127."):
            ips.append(ip)
    except Exception:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip not in ips and not ip.startswith("127."):
                ips.append(ip)
    except Exception:
        pass
    return ips


def print_qr(url):
    try:
        import qrcode
    except Exception:
        return
    try:
        qr = qrcode.QRCode(border=1)
        qr.add_data(url)
        qr.make(fit=True)
        qr.print_ascii(invert=True)
    except Exception:
        pass


def main():
    port = int(os.environ.get("PORT") or os.environ.get("VIDGRAB_PORT") or free_port())
    url = "http://127.0.0.1:%d" % port
    print("=" * 58)
    print("  محمّل الفيديو يعمل الآن")
    print("  افتح المتصفح على:  %s" % url)
    print("  لإيقاف التطبيق: أغلق هذه النافذة")
    print("=" * 58)
    if FFMPEG:
        print("ffmpeg: %s" % FFMPEG)
    else:
        print("تحذير: ffmpeg غير موجود، الدمج والتحويل إلى MP3 لن يعملا.")
    print("مجلد الملفات: %s" % DOWNLOAD_DIR)
    lan = lan_ips()
    if lan:
        phone_url = "http://%s:%d" % (lan[0], port)
        print("-" * 58)
        print("  من الموبايل على نفس الواي فاي:  %s" % phone_url)
        print_qr(phone_url)
        print("-" * 58)
    if not os.environ.get("VIDGRAB_NO_BROWSER") and not os.environ.get("CODESPACES"):
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    app.run(host="0.0.0.0", port=port, threaded=True, debug=False, use_reloader=False)


# --------------------------------------------------------------------------
# the page
# --------------------------------------------------------------------------
HTML = r"""<!doctype html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>محمّل الفيديو</title>
<style>
  :root{
    --bg:#070a12;
    --panel:rgba(17,24,39,.72);
    --line:rgba(255,255,255,.09);
    --txt:#e9edf7;
    --muted:#8e9bb5;
    --a1:#7c5cff;
    --a2:#22d3ee;
    --ok:#34d399;
    --err:#fb7185;
  }
  *{box-sizing:border-box}
  html,body{height:100%}
  body{
    margin:0;
    display:grid;
    place-items:center;
    padding:32px 18px;
    color:var(--txt);
    font-family:"Segoe UI",Tahoma,"Noto Sans Arabic","Dubai",system-ui,-apple-system,sans-serif;
    background:
      radial-gradient(1100px 520px at 85% -12%, rgba(124,92,255,.28), transparent 62%),
      radial-gradient(900px 480px at 6% 108%, rgba(34,211,238,.16), transparent 58%),
      var(--bg);
    -webkit-font-smoothing:antialiased;
  }
  .card{
    width:100%;
    max-width:640px;
    background:var(--panel);
    border:1px solid var(--line);
    border-radius:24px;
    padding:38px 34px 26px;
    box-shadow:0 30px 70px -30px rgba(0,0,0,.9), inset 0 1px 0 rgba(255,255,255,.06);
    backdrop-filter:blur(18px);
  }
  header{text-align:center;margin-bottom:28px}
  .mark{
    width:54px;height:54px;margin:0 auto 16px;
    display:grid;place-items:center;
    border-radius:16px;
    background:linear-gradient(140deg,var(--a1),var(--a2));
    box-shadow:0 14px 30px -12px rgba(124,92,255,.85);
  }
  .mark svg{width:26px;height:26px;stroke:#fff;fill:none;stroke-width:2.2;stroke-linecap:round;stroke-linejoin:round}
  h1{font-size:26px;margin:0 0 8px;letter-spacing:-.2px;font-weight:700}
  header p{margin:0;color:var(--muted);font-size:14.5px}

  .field{
    position:relative;
    display:flex;align-items:center;
    background:rgba(6,9,17,.75);
    border:1px solid var(--line);
    border-radius:14px;
    transition:border-color .18s, box-shadow .18s;
  }
  .field:focus-within{
    border-color:rgba(124,92,255,.75);
    box-shadow:0 0 0 4px rgba(124,92,255,.14);
  }
  .field input{
    flex:1;min-width:0;
    background:transparent;border:0;outline:0;
    color:var(--txt);
    font:inherit;font-size:15px;
    padding:16px 18px;
    text-align:left;
  }
  .field input::placeholder{color:#5b6884}
  .paste{
    flex:none;
    margin:0 6px;
    background:rgba(255,255,255,.06);
    color:var(--muted);
    border:1px solid transparent;
    border-radius:9px;
    padding:9px 14px;
    font:inherit;font-size:12.5px;line-height:1.6;white-space:nowrap;
    cursor:pointer;
    transition:.16s;
  }
  .paste:hover{background:rgba(255,255,255,.11);color:var(--txt)}

  .actions{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-top:14px}
  button.big{
    font:inherit;font-size:15.5px;font-weight:600;
    border:0;border-radius:14px;
    padding:16px 12px;
    cursor:pointer;
    transition:transform .14s, box-shadow .2s, opacity .2s, background .2s;
    display:flex;align-items:center;justify-content:center;gap:8px;
  }
  button.big:active{transform:translateY(1px)}
  .primary{
    color:#0a0714;
    background:linear-gradient(135deg,var(--a1) 0%,#9b8bff 45%,var(--a2) 100%);
    box-shadow:0 16px 34px -16px rgba(124,92,255,.9);
  }
  .primary:hover{box-shadow:0 20px 40px -14px rgba(124,92,255,1)}
  .secondary{
    color:var(--txt);
    background:rgba(255,255,255,.07);
    border:1px solid var(--line)!important;
  }
  .secondary:hover{background:rgba(255,255,255,.12)}
  button.big:disabled{opacity:.45;cursor:not-allowed;box-shadow:none}

  .hidden{display:none!important}

  .progress{margin-top:22px}
  .bar{
    height:9px;border-radius:99px;
    background:rgba(255,255,255,.07);
    overflow:hidden;
  }
  .bar span{
    display:block;height:100%;width:0%;
    border-radius:99px;
    background:linear-gradient(90deg,var(--a1),var(--a2));
    transition:width .35s ease;
  }
  .bar.indet span{
    width:38%!important;
    animation:sweep 1.15s ease-in-out infinite;
  }
  @keyframes sweep{
    0%{transform:translateX(-120%)}
    100%{transform:translateX(320%)}
  }
  .meta{
    display:flex;justify-content:space-between;gap:10px;
    margin-top:10px;font-size:13px;color:var(--muted);
  }
  .meta .strong{color:var(--txt);font-variant-numeric:tabular-nums}
  .meta.sub{margin-top:4px;font-size:12.5px}

  .result{
    margin-top:22px;
    display:flex;align-items:center;gap:14px;
    background:rgba(52,211,153,.08);
    border:1px solid rgba(52,211,153,.28);
    border-radius:16px;
    padding:16px;
  }
  .result .ok{
    flex:none;width:38px;height:38px;border-radius:11px;
    display:grid;place-items:center;
    background:rgba(52,211,153,.16);color:var(--ok);
    font-size:19px;
  }
  .result .info{flex:1;min-width:0}
  .result .info strong{
    display:block;font-size:14px;font-weight:600;
    white-space:nowrap;overflow:hidden;text-overflow:ellipsis;
  }
  .result .info span{
    display:block;color:var(--muted);font-size:12.5px;margin-top:3px;
    direction:ltr;text-align:right;unicode-bidi:isolate;
  }
  .save{
    flex:none;
    text-decoration:none;
    color:#04120c;font-weight:700;font-size:13.5px;
    background:linear-gradient(135deg,#34d399,#22d3ee);
    border-radius:11px;padding:11px 18px;
    transition:filter .18s;
  }
  .save:hover{filter:brightness(1.08)}

  .error{
    margin-top:20px;
    background:rgba(251,113,133,.09);
    border:1px solid rgba(251,113,133,.3);
    color:#ffd0d6;
    border-radius:14px;
    padding:14px 16px;
    font-size:13.5px;line-height:1.7;
  }

  footer{
    margin-top:24px;padding-top:16px;
    border-top:1px solid var(--line);
    text-align:center;color:#64708a;font-size:12px;line-height:1.9;
  }
  footer code{
    background:rgba(255,255,255,.06);border-radius:5px;
    padding:1px 6px;color:#9fb0cc;font-family:ui-monospace,Consolas,monospace;font-size:11.5px;
  }
  @media (max-width:520px){
    .card{padding:28px 20px 20px;border-radius:20px}
    .actions{grid-template-columns:1fr}
    h1{font-size:22px}
  }
</style>
</head>
<body>
<main class="card">
  <header>
    <div class="mark" aria-hidden="true">
      <svg viewBox="0 0 24 24"><path d="M12 3v12"/><path d="M7 11l5 5 5-5"/><path d="M4 20h16"/></svg>
    </div>
    <h1>محمّل الفيديو</h1>
    <p>ألصق رابط الفيديو ثم اختر الصيغة</p>
  </header>

  <div class="field">
    <input id="url" type="text" dir="ltr" spellcheck="false" autocomplete="off"
           placeholder="https://www.youtube.com/watch?v=...">
    <button class="paste" id="paste" type="button">لصق</button>
  </div>

  <div class="actions">
    <button class="big primary" id="btnVideo" type="button">MP4 أعلى جودة</button>
    <button class="big secondary" id="btnAudio" type="button">MP3 صوت</button>
  </div>

  <section class="progress hidden" id="progress">
    <div class="bar" id="bar"><span id="fill"></span></div>
    <div class="meta">
      <span class="strong" id="stage">جارٍ التحضير</span>
      <span class="strong" id="pct">0%</span>
    </div>
    <div class="meta sub">
      <span id="speed"></span>
      <span id="size"></span>
    </div>
  </section>

  <section class="result hidden" id="result">
    <div class="ok">✓</div>
    <div class="info">
      <strong id="fname" dir="auto"></strong>
      <span id="fmeta"></span>
    </div>
    <a class="save" id="save" href="#" download>حفظ الملف</a>
  </section>

  <section class="error hidden" id="error"></section>

  <footer>
    يعمل على جهازك فقط · الملفات تُحفظ في مجلد <code>downloads</code> بجانب التطبيق
  </footer>
</main>

<script>
(function () {
  var $ = function (id) { return document.getElementById(id); };
  var input = $('url'), btnVideo = $('btnVideo'), btnAudio = $('btnAudio');
  var progress = $('progress'), bar = $('bar'), fill = $('fill');
  var stageEl = $('stage'), pctEl = $('pct'), speedEl = $('speed'), sizeEl = $('size');
  var result = $('result'), fname = $('fname'), fmeta = $('fmeta'), save = $('save');
  var errorBox = $('error');
  var pollTimer = null, active = null;

  function fmtBytes(n) {
    if (!n && n !== 0) return '';
    var u = ['B', 'KB', 'MB', 'GB'], i = 0, v = n;
    while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
    return (v >= 100 || i === 0 ? Math.round(v) : v.toFixed(1)) + ' ' + u[i];
  }
  function fmtSpeed(bps) {
    if (!bps) return '';
    return 'السرعة ' + fmtBytes(bps) + '/ث';
  }
  function fmtEta(s) {
    if (s === null || s === undefined) return '';
    s = Math.round(s);
    if (s < 60) return s + ' ثانية';
    var m = Math.floor(s / 60), r = s % 60;
    return m + ' دقيقة' + (r ? ' و' + r + ' ثانية' : '');
  }

  function resetUI() {
    progress.classList.remove('hidden');
    result.classList.add('hidden');
    errorBox.classList.add('hidden');
    bar.classList.remove('indet');
    fill.style.width = '0%';
    stageEl.textContent = 'جارٍ التحضير';
    pctEl.textContent = '';
    speedEl.textContent = '';
    sizeEl.textContent = '';
  }

  function setBusy(busy) {
    btnVideo.disabled = busy;
    btnAudio.disabled = busy;
    input.disabled = busy;
  }

  function showError(msg) {
    clearInterval(pollTimer);
    setBusy(false);
    progress.classList.add('hidden');
    errorBox.textContent = msg;
    errorBox.classList.remove('hidden');
  }

  function start(mode) {
    var url = input.value.trim();
    if (!url) {
      input.focus();
      errorBox.textContent = 'ألصق رابط الفيديو أولًا.';
      errorBox.classList.remove('hidden');
      return;
    }
    if (!/^https?:\/\//i.test(url)) {
      errorBox.textContent = 'الرابط لازم يبدأ بـ http أو https';
      errorBox.classList.remove('hidden');
      return;
    }
    errorBox.classList.add('hidden');
    resetUI();
    setBusy(true);
    stageEl.textContent = 'جارٍ التحضير';
    bar.classList.add('indet');

    fetch('/api/download', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ url: url, mode: mode })
    }).then(function (r) {
      return r.json().then(function (d) { return { ok: r.ok, d: d }; });
    }).then(function (res) {
      if (!res.ok || res.d.error) { showError(res.d.error || 'تعذّر بدء التحميل'); return; }
      active = res.d.job_id;
      clearInterval(pollTimer);
      pollTimer = setInterval(function () { poll(active); }, 700);
      poll(active);
    }).catch(function () {
      showError('تعذّر الاتصال بالتطبيق. تأكد أن نافذة app.py لا تزال مفتوحة.');
    });
  }

  function poll(id) {
    fetch('/api/status/' + id).then(function (r) { return r.json(); }).then(function (j) {
      if (j.error) { showError('انتهت الجلسة، جرّب من جديد.'); return; }

      if (j.state === 'downloading' || j.state === 'processing' || j.state === 'queued') {
        stageEl.textContent = j.stage || 'جارٍ التحميل';
        if (j.percent === null || j.percent === undefined) {
          bar.classList.add('indet');
          pctEl.textContent = j.total ? fmtBytes(j.total) : '';
        } else {
          bar.classList.remove('indet');
          var p = Math.max(0, Math.min(100, j.percent));
          fill.style.width = p.toFixed(1) + '%';
          pctEl.textContent = (j.state === 'processing' ? '…' : p.toFixed(0) + '%');
        }
        speedEl.innerHTML = j.speed ? 'السرعة <bdi dir="ltr">' + fmtBytes(j.speed) + '/ث</bdi>' : '';
        var bits = [];
        if (j.total) bits.push(fmtBytes(j.downloaded || 0) + ' من ' + fmtBytes(j.total));
        else if (j.downloaded) bits.push(fmtBytes(j.downloaded));
        if (j.eta) bits.push('الباقي ' + fmtEta(j.eta));
        sizeEl.textContent = bits.join(' · ');
      }

      if (j.state === 'done') {
        clearInterval(pollTimer);
        bar.classList.remove('indet');
        fill.style.width = '100%';
        setBusy(false);
        progress.classList.add('hidden');
        fname.textContent = j.title || j.filename;
        var meta = [];
        if (j.quality) meta.push(j.quality);
        if (j.filesize) meta.push(fmtBytes(j.filesize));
        meta.push(j.filename.split('.').pop().toUpperCase());
        fmeta.textContent = meta.join(' · ');
        save.href = j.download_url;
        save.setAttribute('download', j.filename);
        result.classList.remove('hidden');
      }

      if (j.state === 'error') {
        showError(j.error || 'حدث خطأ غير متوقع.');
      }
    }).catch(function () { /* keep polling through a hiccup */ });
  }

  btnVideo.addEventListener('click', function () { start('video'); });
  btnAudio.addEventListener('click', function () { start('audio'); });
  input.addEventListener('keydown', function (e) {
    if (e.key === 'Enter') { e.preventDefault(); start('video'); }
  });
  $('paste').addEventListener('click', function () {
    if (navigator.clipboard && navigator.clipboard.readText) {
      navigator.clipboard.readText().then(function (t) {
        if (t) { input.value = t.trim(); }
        input.focus();
      }).catch(function () { input.focus(); });
    } else {
      input.focus();
    }
  });
})();
</script>
</body>
</html>
"""


if __name__ == "__main__":
    main()
