import atexit
import errno
import glob
import os
import shutil
import threading
import time
import uuid
from urllib.parse import urlparse

import yt_dlp
from flask import Flask, jsonify, render_template, request, send_file
from yt_dlp.utils import DownloadCancelled, UnsupportedError

HOST = "127.0.0.1"
PORT = 5000

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024  # request bodies are tiny JSON

DOWNLOAD_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "downloads")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

# yt-dlp format selectors. Used both to quote sizes and to download, so they agree.
FORMATS = {
    "best_mp4": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
    "1080p": "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[height<=1080][ext=mp4]/best",
    "720p": "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/best[height<=720][ext=mp4]/best",
    "mp3": "bestaudio/best",
}
MP3_KBPS = 320
MAX_URL_LENGTH = 2048
MAX_CONCURRENT_JOBS = 2
KEEP_SAVED_SECONDS = 10 * 60  # so "Save it again" works
KEEP_IDLE_SECONDS = 60 * 60  # stopped, failed or never collected
# Only requests addressed to this machine are served. This blocks DNS-rebinding
# attacks, where a hostile web page points its own domain at 127.0.0.1.
ALLOWED_HOSTS = {HOST, "localhost", f"{HOST}:{PORT}", f"localhost:{PORT}"}

PARTIAL_SUFFIXES = (".part", ".ytdl", ".temp")

_job_slots = threading.BoundedSemaphore(MAX_CONCURRENT_JOBS)
_jobs = {}
_jobs_lock = threading.Lock()

if shutil.which("ffmpeg") is None:
    app.logger.warning(
        "ffmpeg was not found on PATH. MP3 conversion and MP4 merging will fail. "
        "Install it with: brew install ffmpeg"
    )


class Refusal(Exception):
    """A link we can read but will not download, such as a playlist."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def explain(exc):
    """Name the reason a link failed, so the page can say what to do about it."""
    if isinstance(exc, Refusal):
        return exc.code
    cause = getattr(exc, "exc_info", None)
    cause = cause[1] if cause and cause[1] else exc
    if isinstance(cause, UnsupportedError):
        return "unsupported"
    if getattr(cause, "errno", None) == errno.ENOSPC:
        return "disk_full"
    text = str(exc).lower()
    for code, phrases in (
        ("disk_full", ("no space left",)),
        ("unsupported", ("unsupported url",)),
        ("sign_in", ("private", "sign in", "log in", "login", "cookies", "members-only", "http error 401")),
        ("gone", ("unavailable", "removed", "deleted", "does not exist", "http error 404", "http error 410")),
        ("network", ("timed out", "connection", "resolve", "unreachable", "network", "getaddrinfo",
                     "incompleteread", "bytes read", "unable to download webpage: <urlopen")),
    ):
        if any(phrase in text for phrase in phrases):
            return code
    return "unknown"


def base_options():
    return {
        "noplaylist": True,
        "quiet": True,
        "noprogress": True,
        "socket_timeout": 20,
        "retries": 3,
        "fragment_retries": 3,
        # By default yt-dlp skips pieces it cannot fetch and calls the shorter file finished.
        # Failing instead means a dropped connection can be resumed, not saved with holes in it.
        "skip_unavailable_fragments": False,
    }


def single_video(info):
    """Unwrap a one-item playlist, which is how some sites describe a single post."""
    if info.get("_type") in ("playlist", "multi_video"):
        entries = [e for e in info.get("entries") or [] if e]
        if len(entries) != 1:
            raise Refusal("playlist" if entries else "gone")
        info = entries[0]
    if info.get("is_live"):
        raise Refusal("live")
    return info


def expected_bytes(info):
    """Best guess at the size of the streams yt-dlp picked, or None."""
    total = 0
    for part in info.get("requested_formats") or [info]:
        size = part.get("filesize") or part.get("filesize_approx")
        if not size and part.get("tbr") and info.get("duration"):
            size = part["tbr"] * 1000 / 8 * info["duration"]
        if not size:
            return None
        total += size
    return int(total)


def quote_sizes(ydl, info):
    """What each format would weigh, and the picture height it would really have.

    Choices that would fetch the very same file are folded into the first of them.
    """
    quotes, seen = [], set()
    for name, spec in FORMATS.items():
        try:
            picked = ydl._select_formats(info.get("formats") or [info], ydl.build_format_selector(spec))
        except Exception:
            # Still offer the format, just without a size
            app.logger.exception("Could not quote format %s", name)
            quotes.append({"format": name, "bytes": None, "height": None})
            continue
        if not picked:
            continue
        if name != "mp3":
            if picked[-1].get("format_id") in seen:
                continue
            seen.add(picked[-1].get("format_id"))
        chosen = {**picked[-1], "duration": info.get("duration")}
        size, height = expected_bytes(chosen), chosen.get("height")
        if name == "mp3":
            size = int(info["duration"] * MP3_KBPS * 1000 / 8) if info.get("duration") else None
            height = None
        quotes.append({"format": name, "bytes": size, "height": height})
    return quotes


class Job:
    """One download. It can be stopped and resumed: partial files stay until it is discarded."""

    def __init__(self, url, fmt):
        self.id = uuid.uuid4().hex
        self.url, self.fmt = url, fmt
        self.state = "starting"  # starting, downloading, converting, ready, stopped, error
        self.error = None
        self.path = None
        self.parts = {}  # stream file name -> (bytes so far, bytes in all)
        self.expected = None
        self.speed = None
        self.stop = threading.Event()
        self.discarded = False
        self.sent = False
        self.touched = time.monotonic()

    @property
    def running(self):
        return self.state in ("starting", "downloading", "converting")

    def set_state(self, state, error=None):
        self.state, self.error, self.touched = state, error, time.monotonic()

    def snapshot(self):
        parts = list(self.parts.values())
        done = sum(p[0] for p in parts)
        total = max(sum(p[1] or 0 for p in parts), self.expected or 0, done) or None
        eta = int((total - done) / self.speed) if total and self.speed else None
        return {
            "id": self.id, "format": self.fmt, "state": self.state, "error": self.error,
            "stopping": self.running and self.stop.is_set(), "sent": self.sent,
            "done": done, "total": total, "eta": eta,
            "name": self.download_name if self.path else None,
            "size": os.path.getsize(self.path) if self.path and os.path.exists(self.path) else None,
        }

    @property
    def download_name(self):
        return os.path.basename(self.path).split("_", 1)[-1]

    def files(self):
        # The id is hex, but DOWNLOAD_DIR is arbitrary, so escape glob characters in it
        return glob.glob(os.path.join(glob.escape(DOWNLOAD_DIR), f"{self.id}_*"))

    def remove_files(self):
        self.path = None
        for path in self.files():
            try:
                os.remove(path)
            except OSError:
                app.logger.exception("Could not remove %s", path)

    def on_progress(self, d):
        if self.stop.is_set():
            raise DownloadCancelled("Stopped by the user")
        if d["status"] in ("downloading", "finished"):
            self.state = "downloading"
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            self.parts[d.get("filename")] = (int(d.get("downloaded_bytes") or total or 0), int(total or 0))
            self.speed = d.get("speed") or self.speed

    def on_convert(self, d):
        if d["status"] == "started":
            self.state = "converting"

    def options(self):
        options = {
            **base_options(),
            "format": FORMATS[self.fmt],
            # Cut long titles by bytes: file systems refuse names over 255
            "outtmpl": os.path.join(DOWNLOAD_DIR.replace("%", "%%"), f"{self.id}_%(title).180B.%(ext)s"),
            "progress_hooks": [self.on_progress],
            "postprocessor_hooks": [self.on_convert],
        }
        if self.fmt == "mp3":
            options["postprocessors"] = [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": str(MP3_KBPS),
            }]
        else:
            options["merge_output_format"] = "mp4"
        return options

    def find_output(self, info):
        for item in info.get("requested_downloads") or []:
            path = item.get("filepath")
            if path and os.path.isfile(path):
                return path
        wanted = ".mp3" if self.fmt == "mp3" else ".mp4"
        files = [p for p in self.files() if not p.endswith(PARTIAL_SUFFIXES)]
        files = [p for p in files if p.lower().endswith(wanted)] or files
        return max(files, key=os.path.getsize) if files else None

    def run(self):
        """Runs in its own thread and always gives its download slot back."""
        try:
            with yt_dlp.YoutubeDL(self.options()) as ydl:
                info = single_video(ydl.extract_info(self.url, download=False))
                self.expected = expected_bytes(info)
                if self.stop.is_set():
                    raise DownloadCancelled("Stopped by the user")
                info = ydl.process_ie_result(info, download=True)
            if self.stop.is_set():
                raise DownloadCancelled("Stopped by the user")
            self.path = self.find_output(info)
            if self.path is None:
                raise RuntimeError("Download finished but no output file was found")
            self.set_state("ready")
        except DownloadCancelled:
            self.set_state("stopped")
        except Exception as exc:
            app.logger.exception("Download failed (format=%s)", self.fmt)
            self.set_state("error", explain(exc))
        finally:
            self.speed = None
            _job_slots.release()
            if self.discarded:
                self.remove_files()

    def start(self):
        """Start or resume. Returns False when every download slot is taken."""
        if not _job_slots.acquire(blocking=False):
            return False
        self.stop.clear()
        self.set_state("starting")
        threading.Thread(target=self.run, daemon=True).start()
        return True

    def discard(self):
        with _jobs_lock:
            _jobs.pop(self.id, None)
        self.discarded = True
        self.stop.set()
        if not self.running:
            self.remove_files()


def sweep():
    """Delete the files of downloads nobody came back for."""
    now = time.monotonic()
    with _jobs_lock:
        jobs = list(_jobs.values())
    for job in jobs:
        keep = KEEP_SAVED_SECONDS if job.sent else KEEP_IDLE_SECONDS
        if not job.running and now - job.touched > keep:
            job.discard()


def sweep_forever():
    while True:
        time.sleep(60)
        sweep()


def clear_leftovers():
    """Remove files a previous run left behind. Only names this app makes: a job id, then _."""
    for path in glob.glob(os.path.join(glob.escape(DOWNLOAD_DIR), "[0-9a-f]" * 32 + "_*")):
        try:
            os.remove(path)
        except OSError:
            app.logger.exception("Could not remove %s", path)


@atexit.register
def discard_all():
    for job in list(_jobs.values()):
        job.discard()
        job.remove_files()


def error(code, status):
    return jsonify({"error": code}), status


def body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def clean_url(data):
    """The link from a request body, or None if it is not one we accept."""
    url = data.get("url")
    if not isinstance(url, str):
        return None
    url = url.strip()
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    if len(url) > MAX_URL_LENGTH or parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    return url


@app.before_request
def only_local_hosts():
    if request.host not in ALLOWED_HOSTS:
        return error("bad_host", 400)


@app.errorhandler(404)
def not_found(_e):
    return error("not_found", 404)


@app.errorhandler(405)
def method_not_allowed(_e):
    return error("bad_method", 405)


@app.errorhandler(413)
def too_large(_e):
    return error("bad_link", 413)


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/look", methods=["POST"])
def look():
    """Read a link without downloading it: its title, and what each format weighs."""
    url = clean_url(body())
    if url is None:
        return error("bad_link", 400)
    if shutil.which("ffmpeg") is None:
        return error("no_ffmpeg", 503)
    try:
        # Two items are enough to tell a playlist from a single post
        with yt_dlp.YoutubeDL({**base_options(), "playlist_items": "1:2"}) as ydl:
            info = single_video(ydl.extract_info(url, download=False))
            sizes = quote_sizes(ydl, info)
        if not sizes:
            raise Refusal("gone")
        return jsonify({"title": info.get("title") or url, "duration": info.get("duration"), "sizes": sizes})
    except Exception as exc:
        app.logger.exception("Could not read the link")
        return error(explain(exc), 422)


@app.route("/jobs", methods=["POST"])
def create_job():
    data = body()
    url, fmt = clean_url(data), data.get("format")
    if url is None:
        return error("bad_link", 400)
    if not isinstance(fmt, str) or fmt not in FORMATS:
        return error("bad_format", 400)
    if shutil.which("ffmpeg") is None:
        return error("no_ffmpeg", 503)
    job = Job(url, fmt)
    if not job.start():
        return error("busy", 429)
    with _jobs_lock:
        _jobs[job.id] = job
    return jsonify(job.snapshot()), 202


@app.route("/jobs/<job_id>", methods=["GET", "DELETE"])
def one_job(job_id):
    job = _jobs.get(job_id)
    if job is None:
        return error("not_found", 404)
    if request.method == "DELETE":
        job.discard()
        return "", 204
    return jsonify(job.snapshot())


@app.route("/jobs/<job_id>/stop", methods=["POST"])
def stop_job(job_id):
    job = _jobs.get(job_id)
    if job is None:
        return error("not_found", 404)
    job.stop.set()
    return jsonify(job.snapshot())


@app.route("/jobs/<job_id>/resume", methods=["POST"])
def resume_job(job_id):
    job = _jobs.get(job_id)
    if job is None:
        return error("not_found", 404)
    if job.state in ("stopped", "error") and not job.start():
        return error("busy", 429)
    return jsonify(job.snapshot())


@app.route("/jobs/<job_id>/file")
def job_file(job_id):
    job = _jobs.get(job_id)
    if job is None or job.state != "ready" or not job.path or not os.path.isfile(job.path):
        return error("not_found", 404)
    if request.method == "GET":
        job.sent, job.touched = True, time.monotonic()
    return send_file(job.path, as_attachment=True, download_name=job.download_name)


if __name__ == "__main__":
    clear_leftovers()
    threading.Thread(target=sweep_forever, daemon=True).start()
    app.run(host=HOST, port=PORT, threaded=True)
