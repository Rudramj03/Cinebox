import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

import libtorrent as lt
from flask import (
    Flask,
    Response,
    abort,
    jsonify,
    render_template,
    request,
    send_from_directory,
)
from werkzeug.utils import secure_filename

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
THUMB_DIR = BASE_DIR / "thumbnails"
THUMB_META_PATH = THUMB_DIR / "meta.json"
TORRENT_STATE_PATH = BASE_DIR / "torrents_state.json"
PROGRESS_PATH = BASE_DIR / "watch_progress.json"

PANELS = {
    "movies": "Movies",
    "series": "Series",
    "anime": "Anime",
}

# Panels with folder browsing (breadcrumbs, subfolder creation, per-folder
# uploads/downloads). The /api/<panel>/browse and /api/<panel>/folders routes
# only exist for these.
BROWSE_PANELS = ("anime", "series")

TORRENT_KEY = "torrents"
SUBTITLE_KEY = "subtitles"

# Folders configurable from the UI: the video panels plus the torrent
# download folder and the subtitle folder. Kept separate from PANELS so the
# video-library template loop (upload button, video grid, thumbnails, ...)
# isn't applied to them.
FOLDER_PANELS = {**PANELS, TORRENT_KEY: "Torrents", SUBTITLE_KEY: "Subtitles"}

VIDEO_EXTENSIONS = {
    ".mp4", ".mkv", ".avi", ".mov", ".webm", ".m4v",
    ".flv", ".wmv", ".ts", ".mpg", ".mpeg",
}

SUBTITLE_EXTENSIONS = {".srt", ".ass", ".ssa", ".vtt", ".sub"}

# Extensions accepted by the generic /upload/<panel> route, per panel.
UPLOAD_EXTENSIONS = {**{key: VIDEO_EXTENSIONS for key in PANELS}, SUBTITLE_KEY: SUBTITLE_EXTENSIONS}

DEFAULT_FOLDERS = {
    "movies": str(BASE_DIR / "library" / "movies"),
    "anime": str(BASE_DIR / "library" / "anime"),
    "series": str(BASE_DIR / "library" / "series"),
    # Torrents land straight in the Movies folder by default so downloads
    # show up in the Movies panel without extra setup. Change via
    # "Add / Change Folder" on the Torrents tab (e.g. to the Anime folder).
    TORRENT_KEY: str(BASE_DIR / "library" / "movies"),
    SUBTITLE_KEY: str(BASE_DIR / "library" / "subtitles"),
}

FFMPEG_BIN = shutil.which("ffmpeg")
FFPROBE_BIN = shutil.which("ffprobe")

# Internet Archive's public catalog of freely-licensed / public-domain movies
# (not a general torrent index — items outside the "movies" mediatype, or
# under copyright, don't show up here).
ARCHIVE_SEARCH_URL = "https://archive.org/advancedsearch.php"
ARCHIVE_DOWNLOAD_BASE = "https://archive.org/download"
ARCHIVE_THUMB_BASE = "https://archive.org/services/img"
ARCHIVE_IDENTIFIER_RE = re.compile(r"[A-Za-z0-9._-]+")
# Lucene metacharacters that would let a search term close the title:(...)
# clause and escape the "movies only" filter the query is built around.
ARCHIVE_QUERY_UNSAFE_RE = re.compile(r'[()"\\:]')

app = Flask(__name__)
# No fixed upload cap — library files are routinely several GB. The guard
# against filling the disk is the free-space check in upload() instead.
app.config["MAX_CONTENT_LENGTH"] = None

# Refuse an upload that would leave less than this free, so a full disk never
# takes out torrents, thumbnail generation or the config writes.
UPLOAD_FREE_SPACE_MARGIN = 1 * 1024 ** 3  # 1 GB

_meta_lock = threading.Lock()


def load_config():
    if CONFIG_PATH.exists():
        try:
            data = json.loads(CONFIG_PATH.read_text())
        except (json.JSONDecodeError, OSError):
            data = {}
    else:
        data = {}

    changed = False
    for panel in FOLDER_PANELS:
        if panel not in data or not data[panel].get("folder"):
            data.setdefault(panel, {})
            data[panel]["folder"] = DEFAULT_FOLDERS[panel]
            changed = True

    if changed:
        save_config(data)

    return data


def save_config(data):
    CONFIG_PATH.write_text(json.dumps(data, indent=2))


def get_panel_folder(panel):
    if panel not in FOLDER_PANELS:
        abort(404, description="Unknown panel")
    config = load_config()
    folder = Path(config[panel]["folder"])
    return folder


def human_size(num_bytes):
    step = 1024.0
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if num_bytes < step:
            return f"{num_bytes:.0f} {unit}" if unit == "B" else f"{num_bytes:.1f} {unit}"
        num_bytes /= step
    return f"{num_bytes:.1f} PB"


def human_duration(seconds):
    if not seconds or seconds < 0:
        return None
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def resolve_safe_path(panel, filename):
    """Resolve filename inside the panel's folder, blocking path traversal."""
    folder = get_panel_folder(panel).resolve()
    candidate = (folder / filename).resolve()
    if folder not in candidate.parents and candidate != folder:
        abort(400, description="Invalid path")
    if not str(candidate).startswith(str(folder) + os.sep):
        abort(400, description="Invalid path")
    return folder, candidate


# ---------------- Thumbnails & duration metadata ----------------

def hash_path(path):
    return hashlib.sha1(str(path.resolve()).encode("utf-8")).hexdigest()[:20]


def load_thumb_meta():
    if THUMB_META_PATH.exists():
        try:
            return json.loads(THUMB_META_PATH.read_text())
        except (json.JSONDecodeError, OSError):
            return {}
    return {}


def save_thumb_meta(meta):
    THUMB_DIR.mkdir(parents=True, exist_ok=True)
    THUMB_META_PATH.write_text(json.dumps(meta))


def probe_duration(video_path):
    if not FFPROBE_BIN:
        return None
    try:
        result = subprocess.run(
            [FFPROBE_BIN, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(video_path)],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=15, check=False,
        )
        value = result.stdout.decode().strip()
        return float(value) if value else None
    except (subprocess.SubprocessError, ValueError, OSError):
        return None


# Image-based subtitle codecs (bitmap overlays) can't be converted to the
# text-based WebVTT format <track> requires, so they're left out of the list.
BITMAP_SUBTITLE_CODECS = {"dvd_subtitle", "hdmv_pgs_subtitle", "dvb_subtitle", "xsub"}


def probe_subtitle_streams(video_path):
    if not FFPROBE_BIN:
        return []
    try:
        result = subprocess.run(
            [FFPROBE_BIN, "-v", "error", "-select_streams", "s",
             "-show_entries", "stream=index,codec_name:stream_tags=language,title",
             "-of", "json", str(video_path)],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=15, check=False,
        )
        data = json.loads(result.stdout.decode() or "{}")
    except (subprocess.SubprocessError, ValueError, OSError):
        return []

    tracks = []
    for stream in data.get("streams", []):
        if stream.get("codec_name") in BITMAP_SUBTITLE_CODECS:
            continue
        tags = stream.get("tags", {})
        tracks.append({
            "index": stream["index"],
            "language": tags.get("language", "und"),
            "title": tags.get("title", ""),
        })
    return tracks


# Audio codecs browsers' native <video> can decode. Anything else (most
# commonly E-AC-3/AC-3 "Dolby Digital(+)" or DTS on WEB-DL releases) plays
# picture-only with no sound in Chrome/Firefox/Safari.
BROWSER_COMPATIBLE_AUDIO_CODECS = {"aac", "mp3", "flac", "opus", "vorbis"}


def probe_audio_codec(video_path):
    if not FFPROBE_BIN:
        return None
    try:
        result = subprocess.run(
            [FFPROBE_BIN, "-v", "error", "-select_streams", "a:0",
             "-show_entries", "stream=codec_name",
             "-of", "default=noprint_wrappers=1:nokey=1", str(video_path)],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=15, check=False,
        )
        codec = result.stdout.decode().strip()
        return codec or None
    except (subprocess.SubprocessError, OSError):
        return None


def generate_thumbnail(video_path, thumb_path, duration):
    if not FFMPEG_BIN:
        return False

    seek_time = 1.0
    if duration:
        seek_time = min(max(duration * 0.1, 0), 15.0)

    for attempt_seek in (seek_time, 0):
        try:
            result = subprocess.run(
                [FFMPEG_BIN, "-y", "-ss", str(attempt_seek), "-i", str(video_path),
                 "-frames:v", "1", "-vf", "scale=320:-2", "-q:v", "4", str(thumb_path)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=25, check=False,
            )
            if result.returncode == 0 and thumb_path.exists() and thumb_path.stat().st_size > 0:
                return True
        except (subprocess.SubprocessError, OSError):
            pass

    thumb_path.unlink(missing_ok=True)
    return False


def get_or_build_meta(video_path):
    """Return {duration, has_thumb} for a video, (re)generating if the file changed."""
    key = hash_path(video_path)
    stat = video_path.stat()

    with _meta_lock:
        meta = load_thumb_meta()
        entry = meta.get(key)
        if (
            entry and entry.get("mtime") == stat.st_mtime and entry.get("size") == stat.st_size
            and "audio_codec" in entry
        ):
            return entry

    duration = probe_duration(video_path)
    thumb_path = THUMB_DIR / f"{key}.jpg"
    THUMB_DIR.mkdir(parents=True, exist_ok=True)
    has_thumb = generate_thumbnail(video_path, thumb_path, duration)
    audio_codec = probe_audio_codec(video_path)

    entry = {
        "mtime": stat.st_mtime,
        "size": stat.st_size,
        "duration": duration,
        "has_thumb": has_thumb,
        "audio_codec": audio_codec,
        "audio_compatible": audio_codec is None or audio_codec in BROWSER_COMPATIBLE_AUDIO_CODECS,
    }

    with _meta_lock:
        meta = load_thumb_meta()
        meta[key] = entry
        save_thumb_meta(meta)

    return entry


def discard_meta(video_path):
    key = hash_path(video_path)
    thumb_path = THUMB_DIR / f"{key}.jpg"
    thumb_path.unlink(missing_ok=True)
    with _meta_lock:
        meta = load_thumb_meta()
        if key in meta:
            del meta[key]
            save_thumb_meta(meta)


# ---------------- Watch progress ----------------

# Playback positions live in watch_progress.json, keyed "<panel>/<relpath>".
# A position near the start (<5s) or near the end (>=95%) isn't worth
# resuming, so those saves delete the entry instead — finishing a video
# removes it from Continue Watching automatically.

_progress_lock = threading.Lock()


def load_watch_progress():
    if PROGRESS_PATH.exists():
        try:
            return json.loads(PROGRESS_PATH.read_text())
        except (json.JSONDecodeError, OSError):
            return {}
    return {}


def save_watch_progress(data):
    try:
        PROGRESS_PATH.write_text(json.dumps(data))
    except OSError:
        pass


def discard_progress(panel, name):
    with _progress_lock:
        data = load_watch_progress()
        if data.pop(f"{panel}/{name}", None) is not None:
            save_watch_progress(data)


def move_progress(panel, old_name, new_name):
    with _progress_lock:
        data = load_watch_progress()
        entry = data.pop(f"{panel}/{old_name}", None)
        if entry is not None:
            data[f"{panel}/{new_name}"] = entry
            save_watch_progress(data)


# ---------------- Torrents ----------------

class TorrentManager:
    """Thin wrapper around a libtorrent session: add magnets, poll status,
    pause/resume/remove. Torrents are re-added (and their pieces rechecked
    against disk) from `torrents_state.json` on startup so a pm2 restart
    doesn't silently drop in-progress downloads."""

    def __init__(self):
        self.session = lt.session()
        self.session.apply_settings({
            "listen_interfaces": "0.0.0.0:6881",
            "enable_dht": True,
            "enable_lsd": True,
            "enable_upnp": True,
            "enable_natpmp": True,
        })
        self.lock = threading.Lock()
        self.torrents = {}  # info_hash -> {"handle": handle, "magnet": str, "save_path": str}
        self._filtered = set()  # info_hashes already had their file priorities applied
        self.rejected = []  # names of torrents removed for containing no video files
        self._load_state()

    def _load_state(self):
        if not TORRENT_STATE_PATH.exists():
            return
        try:
            entries = json.loads(TORRENT_STATE_PATH.read_text())
        except (json.JSONDecodeError, OSError):
            return
        for entry in entries:
            try:
                self._add(entry["magnet"], entry["save_path"], persist=False)
            except Exception:
                pass

    def _save_state(self):
        entries = [
            {"magnet": info["magnet"], "save_path": info["save_path"]}
            for info in self.torrents.values()
        ]
        try:
            TORRENT_STATE_PATH.write_text(json.dumps(entries))
        except OSError:
            pass

    def _register(self, handle, magnet, save_path, persist):
        info_hash = str(handle.info_hash())
        with self.lock:
            self.torrents[info_hash] = {
                "handle": handle, "magnet": magnet, "save_path": str(save_path),
            }
            if persist:
                self._save_state()
        return info_hash

    def _add(self, magnet, save_path, persist):
        params = lt.parse_magnet_uri(magnet)
        params.save_path = str(save_path)
        params.flags &= ~lt.torrent_flags.paused
        handle = self.session.add_torrent(params)
        return self._register(handle, magnet, save_path, persist)

    def add_magnet(self, magnet, save_path):
        return self._add(magnet, save_path, persist=True)

    def add_torrent_file(self, torrent_data, save_path):
        """Add a torrent from raw .torrent file bytes (e.g. fetched from
        Internet Archive) rather than a magnet link. The equivalent magnet
        URI is derived from the handle so it persists/resumes exactly like
        a magnet-added torrent."""
        info = lt.torrent_info(torrent_data)
        params = lt.add_torrent_params()
        params.ti = info
        params.save_path = str(save_path)
        params.flags &= ~lt.torrent_flags.paused
        handle = self.session.add_torrent(params)
        magnet = lt.make_magnet_uri(handle)
        return self._register(handle, magnet, save_path, persist=True)

    def _apply_video_filter(self, info_hash, handle):
        """Once a torrent's file list is known, deselect any non-video file
        so it's never downloaded. If it turns out there are no video files
        at all, drop the torrent entirely (and its downloaded data)."""
        if info_hash in self._filtered:
            return
        status = handle.status()
        if not status.has_metadata:
            return
        self._filtered.add(info_hash)

        files = handle.torrent_file().files()
        has_video = False
        for i in range(files.num_files()):
            if Path(files.file_path(i)).suffix.lower() in VIDEO_EXTENSIONS:
                has_video = True
            else:
                handle.file_priority(i, 0)

        if not has_video:
            with self.lock:
                self.rejected.append(status.name or "torrent")
            self.remove(info_hash, delete_files=True)

    def pop_rejected(self):
        with self.lock:
            rejected, self.rejected = self.rejected, []
        return rejected

    def list_torrents(self):
        result = []
        with self.lock:
            items = list(self.torrents.items())
        for info_hash, info in items:
            handle = info["handle"]
            if not handle.is_valid():
                continue
            self._apply_video_filter(info_hash, handle)
            with self.lock:
                still_present = info_hash in self.torrents
            if not still_present:
                continue
            s = handle.status()
            downloaded = s.total_wanted_done
            total = s.total_wanted
            eta = None
            if s.download_rate > 0 and total > downloaded:
                eta = (total - downloaded) / s.download_rate
            result.append({
                "id": info_hash,
                "name": s.name or "(fetching metadata)",
                "state": str(s.state),
                "progress": round(s.progress * 100, 1),
                "download_rate": s.download_rate,
                "download_rate_human": f"{human_size(s.download_rate)}/s",
                "upload_rate": s.upload_rate,
                "upload_rate_human": f"{human_size(s.upload_rate)}/s",
                "size_done_human": human_size(downloaded),
                "size_total_human": human_size(total) if total else None,
                "num_peers": s.num_peers,
                "num_seeds": s.num_seeds,
                "paused": s.paused,
                "is_finished": s.is_finished,
                "eta_human": human_duration(eta),
                "save_path": info["save_path"],
            })
        result.sort(key=lambda t: t["name"].lower())
        return result

    def set_paused(self, info_hash, paused):
        with self.lock:
            info = self.torrents.get(info_hash)
        if not info:
            return False
        if paused:
            info["handle"].pause()
        else:
            info["handle"].resume()
        return True

    def remove(self, info_hash, delete_files):
        with self.lock:
            info = self.torrents.pop(info_hash, None)
            if info:
                self._save_state()
        if not info:
            return False
        flags = lt.options_t.delete_files if delete_files else 0
        self.session.remove_torrent(info["handle"], flags)
        return True


torrent_manager = TorrentManager()


# ---------------- Transcode limits ----------------

# ffmpeg transcodes (subtitle burn / audio fix) are by far the most expensive
# thing this server does — one libx264 encode saturates the box on its own.
# Cap how many can run at once across *both* job managers; without it, a
# caller can start one job per library file and take the machine down.
MAX_CONCURRENT_TRANSCODES = 1

# A transcode writes a second, full-size copy of the video next to the
# original, so require the input's size plus this much headroom to be free
# before starting one. A full disk also breaks torrents and config writes.
TRANSCODE_FREE_SPACE_MARGIN = 2 * 1024 ** 3  # 2 GB

_transcode_gate = threading.Semaphore(MAX_CONCURRENT_TRANSCODES)


class TranscodeBusy(Exception):
    """Raised by a job manager when MAX_CONCURRENT_TRANSCODES is reached."""


def check_transcode_space(video_path, output_dir):
    """Return an error message if there isn't room for the output, else None."""
    try:
        needed = video_path.stat().st_size + TRANSCODE_FREE_SPACE_MARGIN
        free = shutil.disk_usage(output_dir).free
    except OSError:
        return None
    if free < needed:
        return (f"not enough free disk space — this needs about "
                f"{human_size(needed)}, only {human_size(free)} is free")
    return None


# ---------------- Subtitle burning ----------------

class SubtitleJobManager:
    """Runs ffmpeg in a background thread to hard-burn a subtitle file into
    a video (permanent, so it shows up in Cinebox's plain <video> player
    without needing track selection). Jobs are in-memory only — a restart
    drops job history, but never touches partially-written output files
    (ffmpeg only replaces the destination on success)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.jobs = {}  # job_id -> job dict

    def start_burn(self, video_panel, video_path, subtitle_path, output_path):
        job_id = uuid.uuid4().hex[:12]
        job = {
            "id": job_id,
            "video_panel": video_panel,
            "input_name": video_path.name,
            "output_name": output_path.name,
            "subtitle_name": subtitle_path.name,
            "status": "running",
            "progress": 0.0,
            "error": None,
            "proc": None,
            "cancel_requested": False,
            "_video_path": str(video_path),
        }
        with self.lock:
            if any(
                j["status"] == "running" and j["_video_path"] == job["_video_path"]
                for j in self.jobs.values()
            ):
                return None
            if not _transcode_gate.acquire(blocking=False):
                raise TranscodeBusy
            self.jobs[job_id] = job
        threading.Thread(
            target=self._run, args=(job_id, video_path, subtitle_path, output_path), daemon=True,
        ).start()
        return job_id

    def _run(self, job_id, video_path, subtitle_path, output_path):
        duration = probe_duration(video_path) or 0
        tmp_sub = None
        try:
            # Copy the subtitle to a plain-ASCII temp path so it never needs
            # escaping inside ffmpeg's subtitles filter (which treats ':' as
            # a filter-option separator and chokes on spaces/parentheses).
            tmp_sub = Path(tempfile.gettempdir()) / f"cinebox_sub_{job_id}{subtitle_path.suffix.lower()}"
            shutil.copyfile(subtitle_path, tmp_sub)

            cmd = [
                FFMPEG_BIN, "-y", "-i", str(video_path),
                "-vf", f"subtitles='{tmp_sub}'",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                "-c:a", "copy",
                "-progress", "pipe:1", "-nostats",
                str(output_path),
            ]
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
            )
            with self.lock:
                # A cancel could have been requested between job creation and
                # the process actually starting — honor it immediately.
                if self.jobs[job_id]["cancel_requested"]:
                    proc.terminate()
                else:
                    self.jobs[job_id]["proc"] = proc
            for line in proc.stdout:
                line = line.strip()
                if line.startswith("out_time_ms=") and duration:
                    try:
                        micros = int(line.split("=", 1)[1])
                        pct = min(99.0, (micros / 1_000_000) / duration * 100)
                        with self.lock:
                            self.jobs[job_id]["progress"] = round(pct, 1)
                    except ValueError:
                        pass
            returncode = proc.wait()

            with self.lock:
                job = self.jobs[job_id]
                job["proc"] = None
                if job["cancel_requested"]:
                    job["status"] = "cancelled"
                    output_path.unlink(missing_ok=True)
                elif returncode == 0 and output_path.exists() and output_path.stat().st_size > 0:
                    job["status"] = "done"
                    job["progress"] = 100.0
                else:
                    job["status"] = "error"
                    job["error"] = f"ffmpeg exited with code {returncode}"
                    output_path.unlink(missing_ok=True)
        except OSError as exc:
            with self.lock:
                self.jobs[job_id]["status"] = "error"
                self.jobs[job_id]["error"] = str(exc)
                self.jobs[job_id]["proc"] = None
        finally:
            _transcode_gate.release()
            if tmp_sub is not None:
                tmp_sub.unlink(missing_ok=True)

    def list_jobs(self):
        with self.lock:
            jobs = []
            for job in self.jobs.values():
                job = dict(job)
                job.pop("proc", None)
                job.pop("_video_path", None)
                jobs.append(job)
            return jobs

    def cancel_job(self, job_id):
        with self.lock:
            job = self.jobs.get(job_id)
            if not job or job["status"] != "running":
                return False
            job["cancel_requested"] = True
            proc = job["proc"]
        if proc is not None:
            proc.terminate()
        return True


subtitle_job_manager = SubtitleJobManager()


# ---------------- Audio fix ----------------

class AudioFixJobManager:
    """Remuxes a video whose audio codec browsers can't decode (e.g. E-AC-3/
    AC-3 "Dolby Digital(+)" from WEB-DL releases) into a new file: the video
    stream is copied as-is (fast, no re-encode) and the audio is converted to
    AAC. Same in-memory job lifecycle as SubtitleJobManager, including
    cancellation."""

    def __init__(self):
        self.lock = threading.Lock()
        self.jobs = {}

    def start(self, video_panel, video_path, output_path):
        job_id = uuid.uuid4().hex[:12]
        job = {
            "id": job_id,
            "video_panel": video_panel,
            "input_name": video_path.name,
            "output_name": output_path.name,
            "status": "running",
            "progress": 0.0,
            "error": None,
            "proc": None,
            "cancel_requested": False,
            "_video_path": str(video_path),
        }
        with self.lock:
            if any(
                j["status"] == "running" and j["_video_path"] == job["_video_path"]
                for j in self.jobs.values()
            ):
                return None
            if not _transcode_gate.acquire(blocking=False):
                raise TranscodeBusy
            self.jobs[job_id] = job
        threading.Thread(
            target=self._run, args=(job_id, video_path, output_path), daemon=True,
        ).start()
        return job_id

    def _run(self, job_id, video_path, output_path):
        duration = probe_duration(video_path) or 0
        try:
            cmd = [
                FFMPEG_BIN, "-y", "-i", str(video_path),
                "-map", "0:v", "-map", "0:a", "-map", "0:s?",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-c:s", "copy",
                "-progress", "pipe:1", "-nostats",
                str(output_path),
            ]
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
            )
            with self.lock:
                if self.jobs[job_id]["cancel_requested"]:
                    proc.terminate()
                else:
                    self.jobs[job_id]["proc"] = proc
            for line in proc.stdout:
                line = line.strip()
                if line.startswith("out_time_ms=") and duration:
                    try:
                        micros = int(line.split("=", 1)[1])
                        pct = min(99.0, (micros / 1_000_000) / duration * 100)
                        with self.lock:
                            self.jobs[job_id]["progress"] = round(pct, 1)
                    except ValueError:
                        pass
            returncode = proc.wait()

            with self.lock:
                job = self.jobs[job_id]
                job["proc"] = None
                if job["cancel_requested"]:
                    job["status"] = "cancelled"
                    output_path.unlink(missing_ok=True)
                elif returncode == 0 and output_path.exists() and output_path.stat().st_size > 0:
                    job["status"] = "done"
                    job["progress"] = 100.0
                else:
                    job["status"] = "error"
                    job["error"] = f"ffmpeg exited with code {returncode}"
                    output_path.unlink(missing_ok=True)
        except OSError as exc:
            with self.lock:
                self.jobs[job_id]["status"] = "error"
                self.jobs[job_id]["error"] = str(exc)
                self.jobs[job_id]["proc"] = None
        finally:
            _transcode_gate.release()

    def list_jobs(self):
        with self.lock:
            jobs = []
            for job in self.jobs.values():
                job = dict(job)
                job.pop("proc", None)
                job.pop("_video_path", None)
                jobs.append(job)
            return jobs

    def cancel_job(self, job_id):
        with self.lock:
            job = self.jobs.get(job_id)
            if not job or job["status"] != "running":
                return False
            job["cancel_requested"] = True
            proc = job["proc"]
        if proc is not None:
            proc.terminate()
        return True


audio_fix_job_manager = AudioFixJobManager()


# ---------------- Routes ----------------

@app.after_request
def set_security_headers(resp):
    """Baseline hardening headers. No CSP yet — the theme-flash-prevention
    script in index.html is inline, so a policy would need a nonce first."""
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    return resp


@app.route("/")
def index():
    return render_template("index.html", panels=PANELS)


def build_video_entry(entry, folder):
    stat = entry.stat()
    meta = get_or_build_meta(entry)
    return {
        "name": entry.relative_to(folder).as_posix(),
        "size": stat.st_size,
        "size_human": human_size(stat.st_size),
        "ext": entry.suffix.lower().lstrip("."),
        "mtime": stat.st_mtime,
        "duration": meta.get("duration"),
        "duration_human": human_duration(meta.get("duration")),
        "has_thumb": bool(meta.get("has_thumb")),
        "audio_codec": meta.get("audio_codec"),
        "audio_compatible": meta.get("audio_compatible", True),
    }


@app.route("/api/videos/<panel>")
def api_videos(panel):
    folder = get_panel_folder(panel)
    folder.mkdir(parents=True, exist_ok=True)

    # Recursive: torrent downloads often land inside their own subfolder
    # (e.g. "My Movie/My Movie.mp4"), so a flat listing would miss them.
    videos = []
    for entry in sorted(folder.rglob("*"), key=lambda p: str(p.relative_to(folder)).lower()):
        if entry.is_file() and entry.suffix.lower() in VIDEO_EXTENSIONS:
            videos.append(build_video_entry(entry, folder))

    return jsonify({
        "panel": panel,
        "folder": str(folder),
        "videos": videos,
    })


def rel_posix(path, folder):
    """Like path.relative_to(folder).as_posix(), but "" (not ".") at the root."""
    return "" if path == folder else path.relative_to(folder).as_posix()


@app.route("/api/<any(anime, series):panel>/browse")
def api_browse_panel(panel):
    folder = get_panel_folder(panel)
    folder.mkdir(parents=True, exist_ok=True)

    rel = (request.args.get("path") or "").strip().strip("/\\")
    current = resolve_safe_path(panel, rel)[1] if rel else folder

    if not current.is_dir():
        abort(404)

    folders = []
    videos = []
    for entry in sorted(current.iterdir(), key=lambda p: p.name.lower()):
        if entry.name.startswith("."):
            continue
        if entry.is_dir():
            folders.append({"name": entry.name, "path": rel_posix(entry, folder)})
        elif entry.is_file() and entry.suffix.lower() in VIDEO_EXTENSIONS:
            videos.append(build_video_entry(entry, folder))

    parent = None
    if current != folder:
        parent = rel_posix(current.parent, folder)

    return jsonify({
        "path": rel_posix(current, folder),
        "parent": parent,
        "folders": folders,
        "videos": videos,
    })


@app.route("/api/<any(anime, series):panel>/folders", methods=["GET", "POST"])
def api_panel_folders(panel):
    folder = get_panel_folder(panel)
    folder.mkdir(parents=True, exist_ok=True)

    if request.method == "GET":
        subfolders = []
        for entry in sorted(folder.rglob("*"), key=lambda p: str(p.relative_to(folder)).lower()):
            if entry.is_dir() and not entry.name.startswith("."):
                rel = entry.relative_to(folder).as_posix()
                subfolders.append({"path": rel, "depth": rel.count("/")})
        return jsonify({"folders": subfolders})

    payload = request.get_json(silent=True) or {}
    parent_rel = (payload.get("parent") or "").strip().strip("/\\")
    name = (payload.get("name") or "").strip()

    safe_name = secure_filename(name)
    if not safe_name:
        return jsonify({"error": "invalid folder name"}), 400

    parent_dir = resolve_safe_path(panel, parent_rel)[1] if parent_rel else folder

    if not parent_dir.is_dir():
        return jsonify({"error": "parent folder does not exist"}), 400

    new_dir = parent_dir / safe_name
    try:
        new_dir.mkdir(parents=False, exist_ok=True)
    except OSError as exc:
        return jsonify({"error": str(exc)}), 400

    return jsonify({"path": new_dir.relative_to(folder).as_posix()})


@app.route("/api/<any(anime, series):panel>/folders/<path:relpath>", methods=["DELETE"])
def api_panel_delete_folder(panel, relpath):
    folder = get_panel_folder(panel)
    _, target = resolve_safe_path(panel, relpath)

    if target == folder:
        return jsonify({"error": "cannot delete the root folder"}), 400
    if not target.is_dir():
        abort(404)

    shutil.rmtree(target)
    return jsonify({"deleted": relpath})


@app.route("/api/subtitle-files")
def api_subtitle_files():
    folder = get_panel_folder(SUBTITLE_KEY)
    folder.mkdir(parents=True, exist_ok=True)

    subtitles = []
    for entry in sorted(folder.rglob("*"), key=lambda p: str(p.relative_to(folder)).lower()):
        if entry.is_file() and entry.suffix.lower() in SUBTITLE_EXTENSIONS:
            stat = entry.stat()
            subtitles.append({
                "name": entry.relative_to(folder).as_posix(),
                "size": stat.st_size,
                "size_human": human_size(stat.st_size),
                "mtime": stat.st_mtime,
            })

    return jsonify({"folder": str(folder), "subtitles": subtitles})


@app.route("/api/subtitle-files/<path:filename>", methods=["DELETE"])
def delete_subtitle_file(filename):
    _, candidate = resolve_safe_path(SUBTITLE_KEY, filename)
    if not candidate.is_file():
        abort(404)
    candidate.unlink()
    return jsonify({"deleted": filename})


@app.route("/thumb/<panel>/<path:filename>")
def thumb(panel, filename):
    folder, candidate = resolve_safe_path(panel, filename)
    if not candidate.is_file():
        abort(404)
    meta = get_or_build_meta(candidate)
    if not meta.get("has_thumb"):
        abort(404)
    key = hash_path(candidate)
    return send_from_directory(THUMB_DIR, f"{key}.jpg", conditional=True)


@app.route("/api/disk")
def api_disk():
    usage = shutil.disk_usage(BASE_DIR)
    return jsonify({
        "total": usage.total,
        "used": usage.used,
        "free": usage.free,
        "total_human": human_size(usage.total),
        "used_human": human_size(usage.used),
        "free_human": human_size(usage.free),
        "percent_used": round(usage.used / usage.total * 100, 1),
    })


@app.route("/api/folder/<panel>", methods=["GET"])
def api_get_folder(panel):
    if panel not in FOLDER_PANELS:
        abort(404)
    folder = get_panel_folder(panel)
    return jsonify({"panel": panel, "folder": str(folder)})




@app.route("/upload/<panel>", methods=["POST"])
def upload(panel):
    if panel not in UPLOAD_EXTENSIONS:
        abort(404)
    allowed_extensions = UPLOAD_EXTENSIONS[panel]

    folder = get_panel_folder(panel)
    folder.mkdir(parents=True, exist_ok=True)

    subfolder = (request.form.get("subfolder") or "").strip().strip("/\\")
    if subfolder:
        _, dest_dir = resolve_safe_path(panel, subfolder)
        if not dest_dir.is_dir():
            return jsonify({"error": "target subfolder does not exist"}), 400
    else:
        dest_dir = folder

    incoming = request.content_length
    if incoming:
        try:
            free = shutil.disk_usage(folder).free
        except OSError:
            free = None
        if free is not None and incoming + UPLOAD_FREE_SPACE_MARGIN > free:
            return jsonify({
                "error": f"not enough free disk space — {human_size(incoming)} incoming, "
                         f"only {human_size(free)} free"
            }), 507

    files = request.files.getlist("file")
    if not files:
        return jsonify({"error": "no files provided"}), 400

    saved = []
    skipped = []
    for f in files:
        if not f or not f.filename:
            continue
        filename = secure_filename(f.filename)
        ext = Path(filename).suffix.lower()
        if ext not in allowed_extensions:
            skipped.append(f.filename)
            continue
        dest = dest_dir / filename
        f.save(dest)
        saved.append(dest.relative_to(folder).as_posix())
        if panel in PANELS:
            try:
                get_or_build_meta(dest)
            except OSError:
                pass

    return jsonify({"saved": saved, "skipped": skipped})


@app.route("/stream/<panel>/<path:filename>")
def stream(panel, filename):
    folder, candidate = resolve_safe_path(panel, filename)
    if not candidate.is_file():
        abort(404)
    return send_from_directory(folder, filename, conditional=True)


@app.route("/download/<panel>/<path:filename>")
def download(panel, filename):
    folder, candidate = resolve_safe_path(panel, filename)
    if not candidate.is_file():
        abort(404)
    return send_from_directory(folder, filename, as_attachment=True, conditional=True)


@app.route("/api/subtitle-tracks/<panel>/<path:filename>")
def api_subtitle_tracks(panel, filename):
    _, candidate = resolve_safe_path(panel, filename)
    if not candidate.is_file():
        abort(404)
    return jsonify({"tracks": probe_subtitle_streams(candidate)})


@app.route("/api/subtitle-track/<panel>/<path:filename>")
def api_subtitle_track_vtt(panel, filename):
    stream_index = request.args.get("index", type=int)
    if stream_index is None:
        abort(400)
    _, candidate = resolve_safe_path(panel, filename)
    if not candidate.is_file() or not FFMPEG_BIN:
        abort(404)

    try:
        result = subprocess.run(
            [FFMPEG_BIN, "-v", "error", "-i", str(candidate),
             "-map", f"0:{stream_index}", "-c:s", "webvtt", "-f", "webvtt", "pipe:1"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=30, check=False,
        )
    except (subprocess.SubprocessError, OSError):
        abort(500)

    if result.returncode != 0 or not result.stdout:
        abort(500)
    return Response(result.stdout, mimetype="text/vtt")


@app.route("/api/videos/<panel>/<path:filename>", methods=["DELETE"])
def delete_video(panel, filename):
    folder, candidate = resolve_safe_path(panel, filename)
    if not candidate.is_file():
        abort(404)
    discard_meta(candidate)
    discard_progress(panel, filename)
    candidate.unlink()
    return jsonify({"deleted": filename})


@app.route("/api/videos/<panel>/<path:filename>", methods=["PATCH"])
def rename_video(panel, filename):
    folder, candidate = resolve_safe_path(panel, filename)
    if not candidate.is_file():
        abort(404)

    payload = request.get_json(silent=True) or {}
    new_name = secure_filename((payload.get("new_name") or "").strip())

    if not new_name:
        return jsonify({"error": "new_name is required"}), 400

    ext = Path(new_name).suffix.lower()
    if ext not in VIDEO_EXTENSIONS:
        return jsonify({"error": f"unsupported extension: {ext or '(none)'}"}), 400

    new_path = candidate.parent / new_name
    if new_path.exists() and new_path != candidate:
        return jsonify({"error": "a file with that name already exists"}), 409

    discard_meta(candidate)
    candidate.rename(new_path)
    move_progress(panel, filename, new_path.relative_to(folder).as_posix())
    return jsonify({"old_name": filename, "new_name": new_name})


@app.route("/api/progress")
def api_progress():
    """All resumable positions, newest first. Entries whose video file has
    disappeared (deleted outside the rename/delete routes, e.g. a removed
    anime folder) are pruned here."""
    config = load_config()
    with _progress_lock:
        data = load_watch_progress()
        entries = []
        changed = False
        for key in list(data):
            panel, _, name = key.partition("/")
            valid = panel in PANELS and name
            if valid and not (Path(config[panel]["folder"]) / name).is_file():
                valid = False
            if not valid:
                del data[key]
                changed = True
                continue
            entries.append({"panel": panel, "name": name, **data[key]})
        if changed:
            save_watch_progress(data)
    entries.sort(key=lambda e: e.get("updated", 0), reverse=True)
    return jsonify({"progress": entries})


@app.route("/api/progress/<panel>/<path:filename>", methods=["POST"])
def api_save_progress(panel, filename):
    if panel not in PANELS:
        abort(404)
    _, candidate = resolve_safe_path(panel, filename)
    if not candidate.is_file():
        abort(404)

    payload = request.get_json(silent=True) or {}
    try:
        position = float(payload["position"])
    except (KeyError, TypeError, ValueError):
        return jsonify({"error": "position is required"}), 400
    duration = payload.get("duration")
    duration = float(duration) if isinstance(duration, (int, float)) and duration > 0 else None

    finished = duration is not None and position >= duration * 0.95
    key = f"{panel}/{filename}"
    with _progress_lock:
        data = load_watch_progress()
        if finished or position < 5:
            data.pop(key, None)
        else:
            data[key] = {
                "position": round(position, 1),
                "duration": duration,
                "updated": time.time(),
            }
        save_watch_progress(data)
    return jsonify({"saved": not finished and position >= 5})


@app.route("/api/progress/<panel>/<path:filename>", methods=["DELETE"])
def api_delete_progress(panel, filename):
    if panel not in PANELS:
        abort(404)
    discard_progress(panel, filename)
    return jsonify({"deleted": filename})


@app.route("/api/torrents", methods=["GET"])
def api_list_torrents():
    torrents = torrent_manager.list_torrents()
    return jsonify({"torrents": torrents, "rejected": torrent_manager.pop_rejected()})


def resolve_torrent_dest(payload):
    """Resolve a torrent's destination folder from dest_panel/dest_subfolder,
    falling back to the Movies folder when unspecified."""
    dest_panel = payload.get("dest_panel") or "movies"
    if dest_panel not in PANELS:
        return None, ("invalid destination", 400)

    if dest_panel in BROWSE_PANELS:
        dest_subfolder = (payload.get("dest_subfolder") or "").strip().strip("/\\")
        if dest_subfolder:
            _, folder = resolve_safe_path(dest_panel, dest_subfolder)
            if not folder.is_dir():
                return None, ("target subfolder does not exist", 400)
            return folder, None

    return get_panel_folder(dest_panel), None


@app.route("/api/torrents", methods=["POST"])
def api_add_torrent():
    payload = request.get_json(silent=True) or {}
    magnet = (payload.get("magnet") or "").strip()

    if not magnet.lower().startswith("magnet:?"):
        return jsonify({"error": "please provide a valid magnet: link"}), 400

    folder, error = resolve_torrent_dest(payload)
    if error:
        return jsonify({"error": error[0]}), error[1]
    folder.mkdir(parents=True, exist_ok=True)

    try:
        torrent_id = torrent_manager.add_magnet(magnet, folder)
    except Exception as exc:
        return jsonify({"error": f"could not add magnet: {exc}"}), 400

    return jsonify({"id": torrent_id})


@app.route("/api/torrents/<torrent_id>/pause", methods=["POST"])
def api_pause_torrent(torrent_id):
    if not torrent_manager.set_paused(torrent_id, True):
        abort(404)
    return jsonify({"id": torrent_id, "paused": True})


@app.route("/api/torrents/<torrent_id>/resume", methods=["POST"])
def api_resume_torrent(torrent_id):
    if not torrent_manager.set_paused(torrent_id, False):
        abort(404)
    return jsonify({"id": torrent_id, "paused": False})


@app.route("/api/torrents/<torrent_id>", methods=["DELETE"])
def api_delete_torrent(torrent_id):
    delete_files = request.args.get("delete_files") == "1"
    if not torrent_manager.remove(torrent_id, delete_files):
        abort(404)
    return jsonify({"deleted": torrent_id})


@app.route("/api/archive/search")
def api_archive_search():
    query = ARCHIVE_QUERY_UNSAFE_RE.sub(" ", request.args.get("q") or "").strip()
    if not query:
        return jsonify({"error": "q is required"}), 400
    try:
        page = max(1, int(request.args.get("page", 1)))
    except ValueError:
        page = 1

    params = [
        ("q", f"title:({query}) AND mediatype:(movies)"),
        ("fl[]", "identifier"),
        ("fl[]", "title"),
        ("fl[]", "year"),
        ("fl[]", "description"),
        ("fl[]", "downloads"),
        ("sort[]", "downloads desc"),
        ("rows", "24"),
        ("page", str(page)),
        ("output", "json"),
    ]
    url = f"{ARCHIVE_SEARCH_URL}?{urllib.parse.urlencode(params)}"

    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Cinebox/1.0"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
        return jsonify({"error": f"archive.org search failed: {exc}"}), 502

    docs = data.get("response", {}).get("docs", [])
    results = []
    for doc in docs:
        identifier = doc.get("identifier")
        if not identifier:
            continue
        description = doc.get("description")
        if isinstance(description, list):
            description = description[0] if description else None
        results.append({
            "identifier": identifier,
            "title": doc.get("title") or identifier,
            "year": doc.get("year"),
            "description": description,
            "thumbnail": f"{ARCHIVE_THUMB_BASE}/{identifier}",
            "archive_url": f"https://archive.org/details/{identifier}",
        })

    return jsonify({
        "query": query,
        "page": page,
        "total": data.get("response", {}).get("numFound", 0),
        "results": results,
    })


@app.route("/api/archive/download", methods=["POST"])
def api_archive_download():
    payload = request.get_json(silent=True) or {}
    identifier = (payload.get("identifier") or "").strip()
    if not identifier or not ARCHIVE_IDENTIFIER_RE.fullmatch(identifier):
        return jsonify({"error": "invalid or missing identifier"}), 400

    torrent_url = f"{ARCHIVE_DOWNLOAD_BASE}/{identifier}/{identifier}_archive.torrent"
    try:
        req = urllib.request.Request(torrent_url, headers={"User-Agent": "Cinebox/1.0"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            torrent_data = resp.read()
    except (urllib.error.URLError, OSError) as exc:
        return jsonify({"error": f"could not fetch torrent from archive.org: {exc}"}), 502

    folder = get_panel_folder(TORRENT_KEY)
    folder.mkdir(parents=True, exist_ok=True)

    try:
        torrent_id = torrent_manager.add_torrent_file(torrent_data, folder)
    except Exception as exc:
        return jsonify({"error": f"could not add torrent: {exc}"}), 400

    return jsonify({"id": torrent_id})


@app.route("/api/subtitles/burn", methods=["POST"])
def api_burn_subtitle():
    if not FFMPEG_BIN:
        return jsonify({"error": "ffmpeg is not installed on the server"}), 400

    payload = request.get_json(silent=True) or {}
    video_panel = payload.get("video_panel")
    video_filename = (payload.get("video_filename") or "").strip()
    subtitle_filename = (payload.get("subtitle_filename") or "").strip()

    if video_panel not in PANELS:
        return jsonify({"error": "invalid video panel"}), 400
    if not video_filename or not subtitle_filename:
        return jsonify({"error": "video_filename and subtitle_filename are required"}), 400

    _, video_path = resolve_safe_path(video_panel, video_filename)
    if not video_path.is_file():
        return jsonify({"error": "video file not found"}), 404

    _, subtitle_path = resolve_safe_path(SUBTITLE_KEY, subtitle_filename)
    if not subtitle_path.is_file():
        return jsonify({"error": "subtitle file not found"}), 404

    output_path = video_path.with_name(f"{video_path.stem} [subtitled]{video_path.suffix}")
    counter = 2
    while output_path.exists():
        output_path = video_path.with_name(f"{video_path.stem} [subtitled {counter}]{video_path.suffix}")
        counter += 1

    space_error = check_transcode_space(video_path, output_path.parent)
    if space_error:
        return jsonify({"error": space_error}), 507

    try:
        job_id = subtitle_job_manager.start_burn(video_panel, video_path, subtitle_path, output_path)
    except TranscodeBusy:
        return jsonify({"error": "Another transcode is already running — try again when it finishes"}), 429
    if job_id is None:
        return jsonify({"error": "A subtitle job is already running for this video"}), 409
    return jsonify({"job_id": job_id})


@app.route("/api/subtitles/jobs")
def api_subtitle_jobs():
    return jsonify({"jobs": subtitle_job_manager.list_jobs()})


@app.route("/api/subtitles/jobs/<job_id>/cancel", methods=["POST"])
def api_cancel_subtitle_job(job_id):
    if not subtitle_job_manager.cancel_job(job_id):
        abort(404)
    return jsonify({"id": job_id, "status": "cancelled"})


@app.route("/api/audio-fix", methods=["POST"])
def api_audio_fix():
    if not FFMPEG_BIN:
        return jsonify({"error": "ffmpeg is not installed on the server"}), 400

    payload = request.get_json(silent=True) or {}
    video_panel = payload.get("video_panel")
    video_filename = (payload.get("video_filename") or "").strip()

    if video_panel not in PANELS:
        return jsonify({"error": "invalid video panel"}), 400
    if not video_filename:
        return jsonify({"error": "video_filename is required"}), 400

    _, video_path = resolve_safe_path(video_panel, video_filename)
    if not video_path.is_file():
        return jsonify({"error": "video file not found"}), 404

    output_path = video_path.with_name(f"{video_path.stem} [AAC audio]{video_path.suffix}")
    counter = 2
    while output_path.exists():
        output_path = video_path.with_name(f"{video_path.stem} [AAC audio {counter}]{video_path.suffix}")
        counter += 1

    space_error = check_transcode_space(video_path, output_path.parent)
    if space_error:
        return jsonify({"error": space_error}), 507

    try:
        job_id = audio_fix_job_manager.start(video_panel, video_path, output_path)
    except TranscodeBusy:
        return jsonify({"error": "Another transcode is already running — try again when it finishes"}), 429
    if job_id is None:
        return jsonify({"error": "An audio-fix job is already running for this video"}), 409
    return jsonify({"job_id": job_id})


@app.route("/api/audio-fix/jobs")
def api_audio_fix_jobs():
    return jsonify({"jobs": audio_fix_job_manager.list_jobs()})


@app.route("/api/audio-fix/jobs/<job_id>/cancel", methods=["POST"])
def api_cancel_audio_fix_job(job_id):
    if not audio_fix_job_manager.cancel_job(job_id):
        abort(404)
    return jsonify({"id": job_id, "status": "cancelled"})


if __name__ == "__main__":
    load_config()
    # Loopback only — nginx (cinebox.conf) terminates TLS and proxies here.
    # Binding 0.0.0.0 would put the app one security-group rule away from
    # being reachable in plaintext on port 5000.
    app.run(host="127.0.0.1", port=5000, threaded=True)
