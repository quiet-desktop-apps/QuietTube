from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

from .storage import atomic_private_write
from .diagnostics import codec_name


@dataclass(frozen=True)
class PlayerEvent:
    generation: int
    kind: str
    value: object = None
    category: str = ""


def playback_format(height: int) -> str:
    if height not in {480, 720, 1080, 1440, 2160}:
        raise ValueError("Unsupported playback quality")
    # Some YouTube videos advertise direct streams that reject playback with
    # HTTP 403, while their HLS streams work. Keep both audio and video on HLS
    # when available, with direct streams for videos that don't offer HLS.
    video = f"bestvideo[height<={height}]"
    combined = f"best[height<={height}]"
    return (f"{video}[protocol^=m3u8]+bestaudio[protocol^=m3u8]/"
            f"{combined}[protocol^=m3u8]/{video}+bestaudio/{combined}")


class PlaybackDiagnostics:
    """Retain only a fixed error category, never raw logs or signed media URLs.

    Generic warnings are context only. An explicit HLS segment-discard warning
    is an integrity failure: stop before skipped content becomes watch progress.
    Only structured end-file events can signal completion.
    """

    MESSAGES = {
        "segments": "The stream skipped unavailable video segments. Playback stopped to avoid missing part of the video. Try Start over or another quality.",
        "forbidden": "YouTube rejected the media stream (HTTP 403). Try Play again for a fresh stream.",
        "missing": "The media server returned HTTP 404 for the selected stream. This does not mean your session expired or the video was deleted. Retry later, or keep it for later and play next.",
        "limited": "YouTube is limiting requests (HTTP 429). Wait a few minutes before retrying.",
        "account": "YouTube requires a website session for this video. See Playback help for connection options.",
        "verification": "YouTube blocked playback with a browser-verification challenge. Signing in with Google OAuth again will not resolve it. See Playback help.",
        "network": "The media server could not be reached. Check your connection and retry.",
        "format": "YouTube returned no playable stream at this quality. This does not prove your session has expired. Try another quality or update the extractor with setup.sh.",
        "stream": "The selected video/audio stream could not be opened. A recently ended live stream may not be ready for playback. Retry later, or skip this video to continue the queue.",
        "metadata": "mpv could not read the video stream metadata. Retry, or skip this video to continue your queue.",
        "decode": "The video decoder reported a problem. Use Reload video to retry at your current position.",
        "unknown": "Playback failed. Use Playback help, or run setup.sh to check for extractor updates.",
    }

    def __init__(self):
        self.category = "unknown"

    @staticmethod
    def segment_discarded(prefix: str, message: str) -> bool:
        # FFmpeg wording is not a stable API; keep this deliberately narrow.
        # HTTP 403 alone can concern an optional request and is not sufficient.
        return prefix.startswith("ffmpeg") and bool(re.search(
            r"\bSegment \d+ of playlist \d+ failed too many times, skipping\b",
            message[:16_384], re.IGNORECASE))

    def observe(self, message: str):
        # Higher-priority errors are not overwritten by generic follow-up logs.
        message = message[:16_384].lower()
        category = "unknown"
        if "not a bot" in message:
            category = "verification"
        elif re.search(r"(?:http(?: error)?|server returned)\s+403\b", message):
            category = "forbidden"
        elif re.search(r"(?:http(?: error)?|server returned)\s+404\b", message):
            category = "missing"
        elif re.search(r"(?:http(?: error)?|server returned)\s+429\b", message):
            category = "limited"
        elif any(value in message for value in ("sign in to", "login required", "authentication required")):
            category = "account"
        elif any(value in message for value in ("connection timed out", "failed to resolve", "network is unreachable")):
            category = "network"
        elif "edl: could not open source file" in message:
            category = "stream"
        elif "failed to parse json data" in message:
            category = "metadata"
        elif "requested format is not available" in message:
            category = "format"
        elif any(value in message for value in ("error decoding", "invalid frame", "corrupt", "failed to decode")):
            category = "decode"
        priority = ("unknown", "format", "stream", "metadata", "decode", "network", "missing", "account", "forbidden", "verification", "limited")
        if priority.index(category) > priority.index(self.category):
            self.category = category
        return category

    def error(self) -> str:
        return self.MESSAGES[self.category] + " Your video, position and queue are preserved."


def mpv_command(socket_path: str, height: int, session: Path | None = None,
                *, compatibility: bool = False) -> list[str]:
    if compatibility and session:
        raise ValueError("Compatibility playback must not receive account cookies")
    selected_format = playback_format(height)
    extractor = Path(sys.executable).parent / "yt-dlp"
    if not extractor.exists():
        extractor = Path(shutil.which("yt-dlp") or "yt-dlp")
    command = [
        "mpv", "--no-config", "--idle=yes", "--force-window=yes",
        "--title=QuietTube — ${media-title}", f"--input-ipc-server={socket_path}",
        # Automatic GPU decoding can report success while displaying corrupt
        # VP9 frames. Software decoding keeps the HLS fix without that path.
        "--hwdec=no", "--cache=yes", "--cache-secs=20",
        # A fresh YouTube playlist can intermittently return 404, then work at
        # the same URL. FFmpeg's 0, 1, 3... backoff stops above this limit: two
        # retries, rather than repeatedly restarting extraction/the whole item.
        "--stream-lavf-o=reconnect_on_http_error=404,reconnect_delay_max=2",
        "--demuxer-max-bytes=64MiB", "--demuxer-max-back-bytes=8MiB",
        "--save-position-on-quit=no", "--keep-open=no", "--autofit=960x540",
        f"--ytdl-format={selected_format}",
        f"--script-opts=ytdl_hook-ytdl_path={extractor}",
        "--msg-level=all=no",
    ]
    # Ended live streams can contain tens of MB of fragment lists for every
    # alternative format. Drop only unselected formats after selection, keeping
    # requested_formats/fragments intact for mpv's DASH/EDL playback.
    raw_options = "js-runtimes=node,parse-metadata=after_video::(?P<formats>)"
    if compatibility:
        # A different supported extractor client can offer usable streams when
        # the default clients' media URLs fail. Availability/quality may be lower.
        raw_options += ",extractor-args=youtube:player_client=tv_simply"
    if session:
        raw_options += f",cookies={session}"
    command.append(f"--ytdl-raw-options={raw_options}")
    return command


class MpvPlayer:
    SNAPSHOT_INTERVAL = 10
    ERROR_LOG_DRAIN_SECONDS = 0.5
    SNAPSHOT_PROPERTIES = ("audio-pts", "avsync", "decoder-frame-drop-count", "frame-drop-count",
                           "demuxer-cache-duration", "paused-for-cache", "seeking",
                           "video-codec", "hwdec-current", "current-vo")

    def __init__(self, callback, log=None):
        self.callback = callback
        self.log = log
        self.generation = 0
        self.process = None
        self.connection = None
        self.temp = None
        self.thread = None
        self.send_lock = threading.Lock()

    def _emit(self, generation, kind, value=None, category=""):
        if generation == self.generation:
            if kind in {"loaded", "closed", "dismissed", "finished", "error"}:
                self._log(kind, generation, category=category)
            self.callback(PlayerEvent(generation, kind, value, category))

    def _log(self, event, generation, **fields):
        if self.log:
            self.log.write(event, generation, **fields)

    def start(self, url: str, position: float = 0, height: int = 720,
              session: Path | None = None, extra_args: list[str] | None = None,
              *, compatibility: bool = False) -> int:
        if compatibility and session:
            raise ValueError("Compatibility playback must not receive account cookies")
        self.stop()
        generation = self.generation
        self._log("start", generation, position=position, height=height,
                  session_playback=bool(session and session.is_file()), compatibility=compatibility)
        self.temp = tempfile.TemporaryDirectory(prefix="quiettube-player-")
        socket_path = str(Path(self.temp.name) / "mpv.sock")
        private_session = None
        if session and session.is_file():
            private_session = Path(self.temp.name) / "youtube.txt"
            atomic_private_write(private_session, session.read_bytes())
        try:
            process = subprocess.Popen(
                mpv_command(socket_path, height, private_session, compatibility=compatibility) + (extra_args or []),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError:
            self.temp.cleanup()
            self.temp = None
            self._emit(generation, "error", "mpv is not installed or could not start. Run setup.sh.")
            return generation
        self.process = process
        self.thread = threading.Thread(target=self._listen,
            args=(process, socket_path, generation, url, position), daemon=True)
        self.thread.start()
        return generation

    def _listen(self, process, socket_path, generation, url, position):
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        diagnostics = PlaybackDiagnostics()
        error_deadline = None
        try:
            deadline = time.monotonic() + 12
            while generation == self.generation:
                try:
                    connection.connect(socket_path)
                    break
                except (FileNotFoundError, ConnectionRefusedError):
                    if process.poll() is not None or time.monotonic() > deadline:
                        self._emit(generation, "error", "The video player could not open its control connection.")
                        return
                    time.sleep(0.04)
            if generation != self.generation:
                return
            connection.settimeout(0.25)
            self.connection = connection
            self.command(["request_log_messages", "warn"])
            for index, name in enumerate(("time-pos", "duration", "pause"), 1):
                self.command(["observe_property", index, name])
            # mpv 0.38 added a positional index before options. Named arguments
            # preserve the start position on both Ubuntu's 0.37 and newer mpv.
            if not self.command({"name": "loadfile", "url": url, "flags": "replace",
                                 "options": {"start": str(max(0, position))}}, request_id=100):
                self._emit(generation, "error", "The video player could not accept the playback request.")
                return
            buffer = b""
            ended = False
            checking_video = False
            video_verified = False
            pending_position = None
            snapshot = {}
            pending_snapshot = set()
            next_snapshot = 0
            pause_started = None
            last_warning = None
            warning_at = 0
            while generation == self.generation:
                if error_deadline is not None and time.monotonic() >= error_deadline:
                    self._emit(generation, "error", diagnostics.error(), diagnostics.category)
                    return
                if error_deadline is None and self.log and time.monotonic() >= next_snapshot:
                    if pending_snapshot:
                        self._log("snapshot", generation, **snapshot)
                    pending_snapshot = set(range(len(self.SNAPSHOT_PROPERTIES)))
                    for index, prop in enumerate(self.SNAPSHOT_PROPERTIES):
                        self.command(["get_property", prop], request_id=1000 + index)
                    next_snapshot = time.monotonic() + self.SNAPSHOT_INTERVAL
                try:
                    chunk = connection.recv(65536)
                except socket.timeout:
                    if error_deadline is not None:
                        break
                    if process.poll() is not None:
                        break
                    continue
                if not chunk:
                    break
                buffer += chunk
                if len(buffer) > 1024 * 1024:
                    self._emit(generation, "error", "The player sent an oversized response.")
                    return
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    name = event.get("event")
                    request = event.get("request_id")
                    # end-file establishes failure, but mpv prioritizes core
                    # events over its separate log queue. Drain late diagnostics
                    # briefly; do not accept progress/EOF for the failed stream.
                    if error_deadline is not None and name != "log-message":
                        continue
                    if request == 100 and event.get("error") != "success":
                        ended = True
                        self._emit(generation, "error", "The video player rejected the playback request. Check your mpv installation. Your queue is preserved.")
                        return
                    if request == 101 and checking_video:
                        checking_video = False
                        if event.get("error") == "success" and event.get("data"):
                            video_verified = True
                            self._emit(generation, "loaded")
                            if pending_position is not None:
                                self._emit(generation, "time-pos", pending_position)
                                pending_position = None
                        else:
                            # mpv can load just the audio after its video URL
                            # fails. Never count that as a successfully watched
                            # video or allow its eventual EOF to consume it.
                            if diagnostics.category == "unknown":
                                diagnostics.category = "stream"
                            ended = True
                            error_deadline = time.monotonic() + self.ERROR_LOG_DRAIN_SECONDS
                        continue
                    if isinstance(request, int) and 1000 <= request < 1000 + len(self.SNAPSHOT_PROPERTIES):
                        index = request - 1000
                        prop = self.SNAPSHOT_PROPERTIES[index]
                        value = event.get("data")
                        snapshot[prop] = codec_name(value) if prop == "video-codec" else value
                        pending_snapshot.discard(index)
                        if not pending_snapshot:
                            self._log("snapshot", generation, **snapshot)
                    if name == "log-message":
                        if diagnostics.segment_discarded(str(event.get("prefix", "")), str(event.get("text", ""))):
                            # Do not process subsequent progress/EOF from this
                            # damaged stream, even if buffered in the same read.
                            self.command(["set_property", "pause", True])
                            self._emit(generation, "error", PlaybackDiagnostics.MESSAGES["segments"]
                                       + " Your video, position and queue are preserved.", "segments")
                            return
                        category = diagnostics.observe(str(event.get("text", "")))
                        now = time.monotonic()
                        if category != last_warning or now - warning_at >= 10:
                            self._log("warning", generation, category=category)
                            last_warning, warning_at = category, now
                    elif name == "file-loaded":
                        next_snapshot = 0
                        checking_video = True
                        video_verified = False
                        pending_position = None
                        if not self.command(["get_property", "video-codec"], request_id=101):
                            self._emit(generation, "error", "The player could not verify its video track. Your queue is preserved.")
                            return
                    elif name in {"seek", "playback-restart"}:
                        self._log("seek" if name == "seek" else "seeked", generation, **snapshot)
                    elif name == "property-change" and event.get("data") is not None:
                        if checking_video and event.get("name") == "time-pos":
                            pending_position = event["data"]
                            continue
                        if event["name"] in {"time-pos", "duration", "pause"}:
                            snapshot[event["name"]] = event["data"]
                        if event["name"] == "pause":
                            now = time.monotonic()
                            elapsed = now - pause_started if pause_started is not None else 0
                            if event["data"]:
                                pause_started = now
                            else:
                                pause_started = None
                            self._log("pause", generation, **snapshot, pause_seconds=elapsed)
                            next_snapshot = 0
                        self._emit(generation, event["name"], event["data"])
                    elif name == "end-file":
                        reason = event.get("reason")
                        if ended:
                            continue
                        if reason == "quit":
                            # A normal player-window close/q is an explicit dismissal.
                            # App-owned stop/reload has already invalidated generation.
                            ended = True
                            self._emit(generation, "dismissed")
                            return
                        elif reason == "eof":
                            ended = True
                            if not video_verified:
                                if diagnostics.category == "unknown":
                                    diagnostics.category = "stream"
                                error_deadline = time.monotonic() + self.ERROR_LOG_DRAIN_SECONDS
                            else:
                                self._emit(generation, "finished")
                        elif reason == "error":
                            ended = True
                            error_deadline = time.monotonic() + self.ERROR_LOG_DRAIN_SECONDS
            if error_deadline is not None:
                self._emit(generation, "error", diagnostics.error(), diagnostics.category)
            elif not ended:
                self._emit(generation, "closed")
        except OSError:
            if error_deadline is not None:
                self._emit(generation, "error", diagnostics.error(), diagnostics.category)
            else:
                self._emit(generation, "closed")
        finally:
            self._log("ipc_closed", generation, exit_code=process.poll())
            connection.close()
            if generation == self.generation:
                self.connection = None

    def command(self, command: list | dict, request_id=None) -> bool:
        with self.send_lock:
            if not self.connection:
                return False
            try:
                message = {"command": command}
                if request_id is not None:
                    message["request_id"] = request_id
                self.connection.sendall((json.dumps(message) + "\n").encode())
                return True
            except OSError:
                return False

    def stop(self):
        if self.process:
            self._log("stop", self.generation)
        self.generation += 1
        process, self.process = self.process, None
        if self.connection:
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self.connection = None
        if process and process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=2)
            except ProcessLookupError:
                pass
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(timeout=1)
        self.thread = None
        self.connection = None
        if self.temp:
            self.temp.cleanup()
            self.temp = None
