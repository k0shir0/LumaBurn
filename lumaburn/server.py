"""Local, offline-first media authoring application. Run with Python 3.11+."""
from __future__ import annotations

import argparse
import copy
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from . import compression, dvdtests, media, setup

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
LOCAL = ROOT / ".local"
TOKEN = secrets.token_urlsafe(32)
LOCK = threading.RLock()
FILE_ADMISSION_LOCK = threading.Lock()
PICKER_LOCK = threading.Lock()
DEVICE_READY = threading.Condition(LOCK)
QUEUE_REVISION = secrets.randbits(48)
LAST_POLL = time.monotonic()
RETIRED_UPLOADS = {}
PENDING_UPLOADS = set()
FILES: dict[str, dict] = {}
DEVICES = {"drives": [], "volumes": [], "events": []}
CURRENT_JOB = None
COMPRESSION_TASK = None
TESTING = False
REFRESHING = False
DEVICE_REFRESH_SECONDS = 10
DEFAULT_OUTPUT = str(LOCAL / "exports")
PORT = 9847
TOOL_SETUP = {"state": "idle", "message": "", "progress": None}


def start_tool_setup():
    # Finish admitted probes before setup takes its queue snapshot. Keep slow
    # probes outside LOCK so status requests remain responsive.
    with FILE_ADMISSION_LOCK, LOCK:
        if TOOL_SETUP["state"] == "running":
            return
        require_idle()
        TOOL_SETUP.update(state="running", message="Checking media tools…", progress=None)
        threading.Thread(target=prepare_tools, daemon=True).start()


def prepare_tools():
    global QUEUE_REVISION

    def update(**changes):
        with LOCK:
            TOOL_SETUP.update(changes)
    try:
        setup.install(update)
        # Files queued after a failed download may have been added without FFprobe.
        with LOCK:
            queued = list(FILES.values())
        for record in queued:
            try:
                metadata = media.probe(Path(record["path"]))
            except OSError:
                continue
            with LOCK:
                if FILES.get(record["id"]) is record:
                    record.pop("error", None)
                    record.update(metadata)
                    QUEUE_REVISION += 1
        update(state="completed", message="Media tools are ready.", progress=100)
    except Exception as exc:
        logger.debug("Tool setup failed.", exc_info=True)
        update(state="failed", message=f"Tool setup could not finish. {exc}", progress=None)
    finally:
        media.tools_status.cache_clear()
        media.ffmpeg_features.cache_clear()


def native(action: str, request: dict | None = None, job=None, timeout=60) -> dict:
    LOCAL.mkdir(exist_ok=True)
    config = LOCAL / ("request-" + uuid.uuid4().hex + ".json")
    config.write_text(json.dumps(request or {}), encoding="utf-8")
    script = ROOT / "native" / "optical.ps1"
    command = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script), "-Action", action, "-RequestPath", str(config)]
    try:
        if job is None:
            response = subprocess.run(command, check=False, capture_output=True, text=True, encoding="utf-8-sig", errors="replace", timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            lines = response.stdout.strip().splitlines()
            if not lines:
                raise RuntimeError(response.stderr.strip() or "The native drive service returned no result.")
            result = json.loads(lines[-1])
            if response.returncode or result.get("ok") is False:
                raise RuntimeError(result.get("error") or response.stderr.strip() or "Native operation failed.")
            return result
        result = None
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8-sig", errors="replace", creationflags=media.process_flags(job.request.get("performance", "gentle") == "gentle")) as process:
            # Disc writes are intentionally not exposed as killable media processes.
            if action == "image":
                job.process = process
            for line in process.stdout:
                if action == "image" and job.cancel.is_set():
                    process.terminate()
                    process.wait(timeout=10)
                    job.process = None
                    raise media.Cancelled("ISO export cancelled.")
                try:
                    event = json.loads(line.strip())
                    if "ok" in event:
                        result = event
                    elif "phase" in event:
                        changes = {k: event[k] for k in ["phase", "progress", "message"] if k in event}
                        raw = changes.get("progress")
                        changes["phase_progress"] = raw
                        ranges = {"imaging": (80, 18), "hashing": (98, 1)} if action == "image" else {"writing": (80, 15), "verifying": (95, 4)}
                        if raw is not None and event["phase"] in ranges:
                            start, span = ranges[event["phase"]]
                            changes["progress"] = round(start + max(0, min(100, float(raw))) / 100 * span, 1)
                        else:
                            changes["progress"] = None
                        job.update(**changes)
                    else:
                        job.log(line.strip())
                except ValueError:
                    job.log(line.strip())
            code = process.wait()
            if action == "image":
                job.process = None
                if job.cancel.is_set():
                    raise media.Cancelled("ISO export cancelled.")
        if code or not result or result.get("ok") is False:
            if result:
                job.update(native_result=result, burned=bool(result.get("burned")), media_may_be_changed=bool(result.get("media_may_be_changed") or result.get("burned")), verification=result.get("verification"))
                job.log(json.dumps(result, ensure_ascii=True))
            message = (result or {}).get("error") or "Native disc operation failed. Check the activity log."
            if result and result.get("media_may_be_changed") and not result.get("burned"):
                message += " The disc may be partially written. Check or replace it before trying again."
            raise RuntimeError(message)
        return result
    finally:
        config.unlink(missing_ok=True)


def refresh_devices(allow_active_job=False, diagnostics=False):
    global DEVICES, REFRESHING
    with LOCK:
        if REFRESHING:
            return False
        if not allow_active_job and CURRENT_JOB and CURRENT_JOB.data["state"] in {"queued", "running"}:
            return False
        if TESTING or (COMPRESSION_TASK and COMPRESSION_TASK.data["state"] in {"queued", "running"}):
            return False
        REFRESHING = True
    try:
        detected = native("inspect", {"diagnostics": diagnostics}, timeout=30)
        with LOCK:
            DEVICES = {key: detected.get(key, []) for key in ["drives", "volumes", "events"]}
    except Exception as exc:
        logger.debug("Device inspection failed.", exc_info=True)
        with LOCK:
            DEVICES = {"drives": [], "volumes": [], "events": [{"message": str(exc), "level": "error"}]}
    finally:
        with LOCK:
            REFRESHING = False
            DEVICE_READY.notify_all()
    return True


def monitor_devices(stop):
    """Detect attachment/media changes while idle; never inspect during a running job."""
    while not stop.is_set():
        if time.monotonic() - LAST_POLL < 3 * DEVICE_REFRESH_SECONDS:
            refresh_devices()
        if stop.wait(DEVICE_REFRESH_SECONDS):
            break


def add_file(path: Path, uploaded=False, upload_id=None):
    global QUEUE_REVISION
    with FILE_ADMISSION_LOCK:
        with LOCK:
            if TOOL_SETUP["state"] == "running":
                raise ValueError("Wait for media tool setup to finish before adding files.")
        path = path.resolve(strict=True)
        if not path.is_file():
            raise ValueError("Only regular files can be added.")
        stamp = media.identity(path.stat())
        record = media.probe(path)
        if media.identity(path.stat()) != stamp:
            raise ValueError("Source changed during inspection. Add it again.")
        record.update(id=upload_id or uuid.uuid4().hex, path=str(path), uploaded=uploaded, identity=stamp)
        with LOCK:
            if record["id"] in FILES:
                raise ValueError("This transfer was already added.")
            FILES[record["id"]] = record
            QUEUE_REVISION += 1
    return public_file(record)


def public_file(file):
    return {k: v for k, v in file.items() if k not in {"path", "uploaded", "identity"}}


def snapshot(revision=None, details=False):
    global LAST_POLL
    with LOCK:
        LAST_POLL = time.monotonic()
        # Devices and native results are replaced as a unit. Copy mutable lists
        # and queue records here, then project public fields outside the lock.
        records = None if revision == str(QUEUE_REVISION) else [f.copy() for f in FILES.values()]
        job = None
        if CURRENT_JOB:
            job = {k: v for k, v in CURRENT_JOB.data.items()
                   if details or k not in {"verification", "native_result", "completed_files"}}
            job["logs"] = list(job["logs"])
            if details:
                job["completed_files"] = list(job.get("completed_files", []))
        result = {"queue_revision": QUEUE_REVISION, "devices": DEVICES, "job": job,
                  "compression": COMPRESSION_TASK.data.copy() if COMPRESSION_TASK else None,
                  "testing": TESTING, "presets": media.PRESETS, "default_output": DEFAULT_OUTPUT,
                  "session_token": TOKEN, "refreshing": REFRESHING, "setup": TOOL_SETUP.copy(),
                  "device_refresh_seconds": DEVICE_REFRESH_SECONDS, "retired_uploads": len(RETIRED_UPLOADS)}
    if records is not None:
        result["files"] = [public_file(f) for f in records]
    result["tools"] = media.tools_status()
    return result


def cleanup_uploads():
    # Only files retired from this session's upload queue are eligible. Never
    # traverse a staging tree or delete a path supplied by the client.
    removed = 0
    with FILE_ADMISSION_LOCK, LOCK:
        require_idle()
        referenced = {Path(record["path"]) for record in FILES.values()}
        for path, stamp in list(RETIRED_UPLOADS.items()):
            if path in referenced:
                continue
            try:
                if (path.parent.parent != LOCAL / "uploads" or path.resolve() != path
                        or not path.is_file() or media.identity(path.stat()) != stamp):
                    del RETIRED_UPLOADS[path]
                    continue
                path.unlink()
            except FileNotFoundError:
                del RETIRED_UPLOADS[path]
                continue
            except OSError:
                continue
            del RETIRED_UPLOADS[path]
            removed += 1
            try:
                path.parent.rmdir()
            except OSError:
                pass  # Leave unrelated files alone.
    return removed


def selected_files(request):
    identifiers = request.get("file_ids")
    if not isinstance(identifiers, list) or any(not isinstance(i, str) for i in identifiers):
        raise ValueError("file_ids must be a list of selected file IDs.")
    if len(identifiers) != len(set(identifiers)):
        raise ValueError("The same file was selected more than once.")
    with LOCK:
        try:
            return [dict(FILES[i]) for i in identifiers]
        except KeyError:
            raise ValueError("A selected file is no longer in the queue.") from None


def validate_usb(destination, volume_id, devices):
    volume_root = r"\\\\\?\\Volume\{[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\}\\"
    if (isinstance(volume_id, str) and re.fullmatch(volume_root, volume_id, re.IGNORECASE)
            and destination == destination.parent and destination.drive):
        for volume in devices.get("volumes", []):
            if (volume.get("letter") == destination.drive.upper() and volume.get("volume_id") == volume_id
                    and volume.get("is_usb") and not volume.get("is_system") and volume.get("read_only") is False
                    and volume.get("filesystem") and volume.get("drive_type") in (2, 3)):
                return volume
    raise ValueError("Selected USB volume changed or is unavailable. Reconnect it or reselect the drive.")


class Job:
    def __init__(self, request, files):
        self.request = copy.deepcopy(request)
        self.files = files
        self.cancel = threading.Event()
        self.process = None
        self.noninterruptible = False
        self.output_path = None
        self.last_progress = 0
        self.data = {"id": uuid.uuid4().hex, "action": self.request.get("action", "prepare"), "preset": self.request.get("preset"), "state": "queued", "phase": "queued", "progress": 0, "phase_progress": None, "message": "Waiting to prepare media", "logs": [], "output_dir": None, "error": None, "noninterruptible": False}

    def update(self, **changes):
        with LOCK:
            if changes.get("phase") != self.data["phase"] and "phase_progress" not in changes:
                changes["phase_progress"] = 100 if changes.get("state") == "completed" else None
            if changes.get("progress") is not None:
                ceiling = 100 if changes.get("state") == "completed" else 99
                self.last_progress = max(self.last_progress, min(ceiling, changes["progress"]))
                changes["progress"] = self.last_progress
            self.data.update(changes)

    def record_output(self, name):
        with LOCK:
            self.data.setdefault("completed_files", []).append(name)
            self.data["completed_count"] = len(self.data["completed_files"])

    def log(self, message):
        if message:
            with LOCK:
                self.data["logs"].append(message[-2000:])
                self.data["logs"] = self.data["logs"][-120:]

    def run(self):
        try:
            self.update(state="running", phase="preflight", message="Checking sources, disc capacity, and output space")
            # Admission marks this job queued before monitor scans can start; finish an older scan first.
            with DEVICE_READY:
                if not DEVICE_READY.wait_for(lambda: not REFRESHING, timeout=35):
                    raise RuntimeError("Device detection is still busy. Try again after it finishes.")
            if self.cancel.is_set():
                raise media.Cancelled("Cancelled before media preparation.")
            if self.request.get("action") == "burn":
                refresh_devices(allow_active_job=True)
            with LOCK:
                devices = copy.deepcopy(DEVICES)
            plan = media.make_plan(self.request, self.files, devices)
            if not plan["can_start"]:
                raise ValueError(" ".join(plan["errors"]))
            destination = Path(self.request.get("output_dir") or DEFAULT_OUTPUT).expanduser().resolve()
            # Every job gets a new folder. No source or previous output is overwritten.
            protected = [ROOT / "app", ROOT / "native", ROOT / "lumaburn", ROOT / "scripts", ROOT / ".git", ROOT / ".agents", ROOT / ".codex"]
            if any(destination == p or p in destination.parents for p in protected):
                raise ValueError("Choose a media output folder outside application source folders.")
            display_destination = destination
            if self.request.get("volume_id") is not None:
                # Refresh after planning and before any destination directories exist.
                if not refresh_devices(allow_active_job=True):
                    raise ValueError("Unable to confirm USB destination. Reselect the drive.")
                with LOCK:
                    devices = DEVICES
                volume = validate_usb(destination, self.request["volume_id"], devices)
                # A drive letter can be reassigned after preflight. All writes
                # must use the verified volume's stable Windows path.
                destination = Path(volume["volume_id"])
                if not destination.is_dir():
                    raise ValueError("Selected USB volume is unavailable. Reconnect it and retry.")
            else:
                if not destination.exists():
                    destination.mkdir(parents=True)
                volume = next((v for v in devices.get("volumes", []) if destination.drive.upper().rstrip("\\") == v.get("letter", "").upper().rstrip("\\")), None)
            if not destination.is_dir():
                raise ValueError("The output location must be a folder.")
            multiplier = 3 if self.request["preset"] == "dvd-video" else 2 if self.request["preset"] == "data-disc" else 1.1
            required = int(plan["estimated_bytes"] * multiplier + 64 * 1024 * 1024)
            if shutil.disk_usage(destination).free < required:
                raise ValueError(f"Not enough free space for conversion and verification. About {required / 1e9:.2f} GB is needed.")
            if volume and volume.get("filesystem", "").upper() == "FAT32" and self.request["preset"] == "usb-original" and any(f["size"] >= 4_294_967_296 for f in self.files):
                raise ValueError("FAT32 cannot hold files of 4 GiB or larger. Choose an exFAT/NTFS location or convert the media.")
            output = destination / (time.strftime("LumaBurn-%Y%m%d-%H%M%S-") + self.data["id"][:6])
            output.mkdir()
            self.output_path = output
            self.update(output_dir=str(display_destination / output.name))
            authored = media.encode_files(self.request, self.files, plan, output, self)
            if self.cancel.is_set():
                raise media.Cancelled("Cancelled before disc writing.")
            if self.request["preset"] in {"dvd-video", "data-disc"}:
                size = sum(p.stat().st_size for p in authored.rglob("*") if p.is_file())
                if size > plan["capacity_bytes"] * 0.98:
                    raise ValueError("The completed media exceeds the disc budget. Nothing was burned; reduce the selection and retry.")
                disc_request = {"recorder_id": self.request.get("recorder_id"), "source_dir": str(authored), "label": media.clean_name(self.request.get("label", "LUMABURN"))[:32], "dvd_video": self.request["preset"] == "dvd-video", "verify": True, "speed": -1, "gentle": self.request.get("performance", "gentle") == "gentle"}
                if self.request.get("action") == "burn":
                    with LOCK:
                        if self.cancel.is_set():
                            raise media.Cancelled("Cancelled before disc writing.")
                        self.noninterruptible = True
                        self.update(phase="burning", progress=None, noninterruptible=True, message="Writing and finalizing the disc. Keep the drive connected.")
                    result = native("burn", disc_request, job=self)
                    self.update(burned=result.get("burned") is True, finalized=result.get("finalized") is True, verification=result)
                    if result.get("burned") is not True or result.get("finalized") is not True:
                        raise RuntimeError("The drive did not confirm writing and finalizing the disc. Check the Activity details.")
                    verification = result.get("verification") or {}
                    if (verification.get("ok") is not True or verification.get("verified") is not True
                            or not verification.get("files_expected")
                            or verification.get("files_verified") != verification.get("files_expected")):
                        raise RuntimeError("Disc read-back did not verify every file. The burn is not marked as successful.")
                    refresh_devices(allow_active_job=True)
                else:
                    self.update(phase="imaging", progress=None, message="Creating an ISO image")
                    disc_request["output_path"] = str(output / "LumaBurn.iso")
                    result = native("image", disc_request, job=self)
                    self.update(image_path=disc_request["output_path"], image_sha256=result.get("sha256"))
            if volume and volume.get("filesystem", "").upper() == "FAT32" and any(p.stat().st_size >= 4_294_967_296 for p in output.rglob("*") if p.is_file()):
                raise ValueError("An output exceeds FAT32's file-size limit. Use exFAT or NTFS.")
            with LOCK:
                if self.cancel.is_set():
                    raise media.Cancelled("Media preparation cancelled.")
                if self.request.get("action") == "burn":
                    message = "Disc written, finalized and read-back verified"
                elif self.data.get("image_path"):
                    message = "ISO saved. No disc was written."
                else:
                    message = "Your media is ready"
                self.update(state="completed", phase="completed", progress=100, message=message)
        except media.Cancelled as exc:
            self.update(state="cancelled", phase="cancelled", message=str(exc), error=None)
        except Exception as exc:
            logger.debug("Media job failed.", exc_info=True)
            self.log(str(exc))
            self.update(state="failed", phase="failed", message="The operation stopped; see the details below", error=str(exc))


class CompressionTask:
    def __init__(self, path, engine):
        self.path, self.engine = path, engine
        self.cancel = threading.Event()
        self.thread = None
        self.data = {"id": uuid.uuid4().hex, "state": "queued", "progress": 0, "engine": engine, "path": str(path), "message": "Waiting to sample files", "error": None}

    def update(self, **changes):
        with LOCK:
            self.data.update(changes)

    def run(self):
        try:
            with DEVICE_READY:
                if not DEVICE_READY.wait_for(lambda: not REFRESHING, timeout=35):
                    raise RuntimeError("Device detection is busy. Try again when it finishes.")
            self.update(state="running")
            result = compression.estimate(self.path, self.engine, {"7z": media.tool_path("7z"), "rar": media.tool_path("rar")}, self.update, self.cancel)
            self.update(**result, state="completed", progress=100, message="Compression estimate ready")
        except media.Cancelled as exc:
            self.update(state="cancelled", message=str(exc))
        except Exception as exc:
            logger.debug("Compression estimate failed.", exc_info=True)
            self.update(state="failed", error=str(exc), message="Compression estimate stopped")


def require_idle():
    # Called under LOCK so tests, estimation, and media preparation cannot race at admission.
    if TOOL_SETUP["state"] == "running":
        raise ValueError("Media tools are being prepared. Wait for setup to finish.")
    if TESTING or (CURRENT_JOB and CURRENT_JOB.data["state"] in {"queued", "running"}) or (COMPRESSION_TASK and COMPRESSION_TASK.data["state"] in {"queued", "running"}):
        raise ValueError("Wait for the current media job, estimate, or disc test to finish.")


def picker(name):
    if not PICKER_LOCK.acquire(blocking=False):
        raise ValueError("A file or folder picker is already open. Finish or cancel it first.")
    try:
        result = subprocess.run(["powershell.exe", "-NoProfile", "-STA", "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "native" / (name + ".ps1"))], check=False, capture_output=True, text=True, encoding="utf-8-sig", errors="replace", timeout=600, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or "The file picker failed.")
        return json.loads(result.stdout.strip())
    finally:
        PICKER_LOCK.release()


class Handler(BaseHTTPRequestHandler):
    server_version = "LumaBurn/0.1"

    def log_message(self, *_):
        pass

    def send_bytes(self, body, content_type="application/json; charset=utf-8", status=200):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        self.end_headers()
        self.wfile.write(body)

    def json(self, result, status=200):
        self.send_bytes(json.dumps(result, ensure_ascii=True).encode(), status=status)

    def validate(self, mutation=False):
        if self.headers.get("Host") != f"127.0.0.1:{PORT}":
            raise PermissionError("Use the app's 127.0.0.1 address.")
        origin = self.headers.get("Origin")
        if origin and origin != f"http://127.0.0.1:{PORT}":
            raise PermissionError("Cross-origin requests are refused.")
        if mutation and not secrets.compare_digest(self.headers.get("X-Luma-Token", ""), TOKEN):
            raise PermissionError("The app session expired. Reload the page.")

    def read_json(self):
        size = int(self.headers.get("Content-Length", "0"))
        if size < 0 or size > 1_048_576:
            raise ValueError("Request too large.")
        result = json.loads(self.rfile.read(size) or b"{}")
        if not isinstance(result, dict):
            raise TypeError("Expected a JSON object.")
        return result

    def do_GET(self):
        try:
            self.validate()
            path = urlsplit(self.path).path
            if path == "/api/state":
                query = parse_qs(urlsplit(self.path).query)
                self.json(snapshot(query.get("revision", [None])[0], query.get("details") == ["1"]))
            elif path == "/api/diagnostics":
                self.json({"devices": DEVICES})
            elif path.startswith("/api/uploads/"):
                upload_id = uuid.UUID(path.rsplit("/", 1)[1]).hex
                with LOCK:
                    committed = bool(FILES.get(upload_id, {}).get("uploaded"))
                    pending = upload_id in PENDING_UPLOADS and not committed
                self.json({"committed": committed, "pending": pending})
            elif path == "/docs/help":
                self.send_bytes((ROOT / "README.md").read_bytes(), "text/plain; charset=utf-8")
            elif path in {"/", "/index.html", "/style.css", "/app.js"}:
                file = ROOT / "app" / ("index.html" if path == "/" else path[1:])
                types = {".html": "text/html", ".css": "text/css", ".js": "text/javascript"}
                self.send_bytes(file.read_bytes(), types[file.suffix] + "; charset=utf-8")
            else:
                self.json({"error": "Not found"}, 404)
        except PermissionError as exc:
            self.json({"error": str(exc)}, 403)
        except (OSError, ValueError) as exc:
            self.json({"error": str(exc)}, 400)

    def do_POST(self):
        global CURRENT_JOB, COMPRESSION_TASK, TESTING, DEVICES
        try:
            self.validate(mutation=True)
            path = urlsplit(self.path).path
            if path == "/api/upload":
                self.upload()
                return
            request = self.read_json()
            if path == "/api/cleanup":
                self.json({"removed": cleanup_uploads()})
            elif path == "/api/diagnostics":
                if not refresh_devices(diagnostics=True):
                    raise ValueError("Wait for the current operation before inspecting the system.")
                self.json({"devices": DEVICES})
            elif path == "/api/refresh":
                media.tools_status.cache_clear()
                media.ffmpeg_features.cache_clear()
                threading.Thread(target=refresh_devices, daemon=True).start()
                self.json({"ok": True})
            elif path == "/api/setup":
                start_tool_setup()
                self.json(snapshot(), 202)
            elif path == "/api/pick-files":
                paths = picker("pick-files").get("paths", [])
                for selected in paths:
                    add_file(Path(selected))
                self.json(snapshot())
            elif path == "/api/pick-folder":
                self.json(picker("pick-folder"))
            elif path == "/api/pick-compression":
                if request.get("kind") == "folder":
                    self.json(picker("pick-folder"))
                elif request.get("kind") == "file":
                    paths = picker("pick-files").get("paths", [])
                    self.json({"path": paths[0] if paths else None})
                else:
                    raise ValueError("Choose file or folder.")
            elif path == "/api/compression/start":
                if request.get("engine", "lzma") not in {"lzma", "7z", "winrar"}:
                    raise ValueError("Choose LZMA, 7-Zip, or WinRAR.")
                if not isinstance(request.get("path"), str) or not request["path"].strip():
                    raise ValueError("Choose a file or folder to estimate.")
                with LOCK:
                    require_idle()
                    COMPRESSION_TASK = CompressionTask(Path(request["path"]).expanduser(), request.get("engine", "lzma"))
                    task = COMPRESSION_TASK
                    task.thread = threading.Thread(target=task.run, daemon=True)
                    task.thread.start()
                    self.json({"compression": copy.deepcopy(task.data)}, 202)
            elif path == "/api/compression/cancel":
                with LOCK:
                    if not COMPRESSION_TASK or COMPRESSION_TASK.data["state"] not in {"queued", "running"}:
                        raise ValueError("No estimate is running.")
                    COMPRESSION_TASK.cancel.set()
                self.json({"ok": True})
            elif path == "/api/open-archiver":
                executable = {"7z": "7zFM", "winrar": "WinRAR"}.get(request.get("engine"))
                executable = media.tool_path(executable) if executable else None
                if not executable:
                    raise ValueError("The selected archiver is not installed. See Help for installation instructions.")
                # These are the visible interactive programs the user explicitly chose to open.
                subprocess.Popen([executable])
                self.json({"ok": True})
            elif path == "/api/tests":
                with LOCK:
                    require_idle()
                    TESTING = True
                try:
                    with DEVICE_READY:
                        if not DEVICE_READY.wait_for(lambda: not REFRESHING, timeout=35):
                            raise ValueError("Device detection is still busy.")
                    location = request.get("path")
                    if location is not None and not isinstance(location, str):
                        raise ValueError("The DVD location must be a folder path.")
                    if not location:
                        detected = native("inspect", timeout=30)
                        with LOCK:
                            DEVICES = {key: detected.get(key, []) for key in ["drives", "volumes", "events"]}
                    with LOCK:
                        drives = copy.deepcopy(DEVICES["drives"])
                    drive = next((d for d in drives if d["id"] == request.get("recorder_id")), drives[0] if drives and not request.get("recorder_id") else None)
                    self.json(dvdtests.inspect(Path(location).expanduser() if location else None, drive))
                finally:
                    with LOCK:
                        TESTING = False
            elif path == "/api/plan":
                with LOCK:
                    devices = copy.deepcopy(DEVICES)
                self.json(media.make_plan(request, selected_files(request), devices))
            elif path == "/api/jobs":
                if request.get("action", "prepare") not in {"prepare", "burn"}:
                    raise ValueError("Choose prepare or burn.")
                request.setdefault("action", "prepare")
                request.setdefault("preset", "dvd-video")
                files = selected_files(request)
                plan = media.make_plan(request, files, DEVICES)
                with LOCK:
                    require_idle()
                    if files != selected_files(request):
                        raise ValueError("The queue changed. Check the selection and retry.")
                    if not plan["can_start"]:
                        raise ValueError(" ".join(plan["errors"]))
                    CURRENT_JOB = Job(request, files)
                    job = CURRENT_JOB
                    threading.Thread(target=job.run, daemon=True).start()
                    self.json({"job": copy.deepcopy(job.data)}, 202)
            elif path.endswith("/cancel") and path.startswith("/api/jobs/"):
                with LOCK:
                    job = CURRENT_JOB
                    if not job or path != f"/api/jobs/{job.data['id']}/cancel":
                        raise ValueError("Job not found.")
                    if job.data["state"] not in {"queued", "running"}:
                        raise ValueError("This job has already finished.")
                    if job.noninterruptible:
                        raise ValueError("Disc writing and verification cannot be interrupted safely. Wait for completion.")
                    job.cancel.set()
                    if job.process and job.process.poll() is None:
                        job.process.terminate()
                    self.json({"ok": True})
            elif path == "/api/open-output":
                with LOCK:
                    job = CURRENT_JOB
                    output = job.data.get("output_dir") if job else None
                output = Path(output or DEFAULT_OUTPUT).resolve()
                if not output.is_dir():
                    raise ValueError("There is no output folder yet.")
                if job and job.output_path and not output.samefile(job.output_path):
                    raise ValueError("The output drive changed. Reconnect it before opening the folder.")
                os.startfile(str(output))
                self.json({"ok": True})
            else:
                self.json({"error": "Not found"}, 404)
        except PermissionError as exc:
            self.json({"error": str(exc)}, 403)
        except (BrokenPipeError, ConnectionResetError):
            # The client can reconcile a committed upload by its transfer ID.
            return
        except (ValueError, TypeError, OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            self.json({"error": str(exc)}, 400)

    def upload(self):
        size = int(self.headers.get("Content-Length", "0"))
        if size <= 0 or size > 100_000_000_000:
            raise ValueError("Select a nonempty file smaller than 100 GB.")
        name = media.clean_name(unquote(self.headers.get("X-File-Name", "media")))
        upload_id = self.headers.get("X-Upload-Id")
        if upload_id:
            upload_id = uuid.UUID(upload_id).hex
            with LOCK:
                existing = FILES.get(upload_id)
                if not existing:
                    if upload_id in PENDING_UPLOADS:
                        raise ValueError("This upload is still being processed.")
                    PENDING_UPLOADS.add(upload_id)
            if existing:
                if not existing["uploaded"] or existing["name"] != name or existing["size"] != size:
                    raise ValueError("The upload ID belongs to another file.")
                self.json({"file": public_file(existing)}, 200)
                return
        staging = LOCAL / "uploads" / uuid.uuid4().hex
        file = staging / name
        try:
            staging.mkdir(parents=True)
            try:
                if shutil.disk_usage(staging).free < size + 64 * 1024 * 1024:
                    raise ValueError("Not enough staging space. Use Add files to select originals without copying them.")
                self.connection.settimeout(60)
                remaining = size
                with file.open("xb") as output:
                    while remaining:
                        block = self.rfile.read(min(4 * 1024 * 1024, remaining))
                        if not block:
                            raise ValueError("The file transfer was interrupted.")
                        output.write(block)
                        remaining -= len(block)
                record = add_file(file, uploaded=True, upload_id=upload_id)
            except Exception:
                file.unlink(missing_ok=True)
                staging.rmdir()
                raise
        finally:
            if upload_id:
                with LOCK:
                    PENDING_UPLOADS.discard(upload_id)
        # A lost response cannot roll back ownership of an admitted file.
        self.json({"file": record}, 201)

    def do_DELETE(self):
        global QUEUE_REVISION
        try:
            self.validate(mutation=True)
            path = urlsplit(self.path).path
            if not path.startswith("/api/files/"):
                self.json({"error": "Not found"}, 404)
                return
            with LOCK:
                removed = FILES.pop(path.rsplit("/", 1)[1], None)
                if removed:
                    QUEUE_REVISION += 1
                    if removed.get("uploaded"):
                        RETIRED_UPLOADS[Path(removed["path"])] = removed["identity"]
            if not removed:
                raise ValueError("File not found.")
            # Uploaded source data is retained for immutable running job snapshots.
            self.json({"ok": True})
        except PermissionError as exc:
            self.json({"error": str(exc)}, 403)
        except ValueError as exc:
            self.json({"error": str(exc)}, 400)


def main():
    global PORT
    parser = argparse.ArgumentParser(description="LumaBurn local media studio")
    parser.add_argument("--port", type=int, default=9847)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    PORT = args.port
    LOCAL.mkdir(exist_ok=True)
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    start_tool_setup()
    stop_monitor = threading.Event()
    device_thread = threading.Thread(target=monitor_devices, args=(stop_monitor,), daemon=True)
    device_thread.start()
    print(f"LumaBurn is running at http://127.0.0.1:{PORT}", flush=True)
    if not args.no_browser:
        webbrowser.open(f"http://127.0.0.1:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        if CURRENT_JOB and CURRENT_JOB.data["state"] == "running" and CURRENT_JOB.noninterruptible:
            print("Waiting for the disc operation to finish before closing.", flush=True)
            while CURRENT_JOB.data["state"] == "running":
                time.sleep(1)
        elif CURRENT_JOB and CURRENT_JOB.data["state"] in {"queued", "running"}:
            CURRENT_JOB.cancel.set()
            if CURRENT_JOB.process and CURRENT_JOB.process.poll() is None:
                CURRENT_JOB.process.terminate()
    finally:
        stop_monitor.set()
        if COMPRESSION_TASK and COMPRESSION_TASK.data["state"] in {"queued", "running"}:
            COMPRESSION_TASK.cancel.set()
            if COMPRESSION_TASK.thread:
                # Let the worker terminate the compressor and remove its disposable sample folder.
                COMPRESSION_TASK.thread.join()
        server.server_close()


if __name__ == "__main__":
    main()
