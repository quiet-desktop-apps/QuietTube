import shutil
import subprocess
import threading
import time
from functools import partial
from http.server import BaseHTTPRequestHandler, SimpleHTTPRequestHandler, ThreadingHTTPServer
from queue import SimpleQueue

import pytest
from PIL import Image, ImageChops, ImageStat

from quiettube.player import MpvPlayer, mpv_command
from quiettube.controller import PlaybackController
from quiettube.models import Video
from quiettube.storage import Store
from quiettube.diagnostics import PlaybackLog
import json

pytestmark = pytest.mark.skipif(not shutil.which("mpv") or not shutil.which("ffmpeg"), reason="mpv and ffmpeg required")


@pytest.fixture
def clip(tmp_path):
    path = tmp_path / "sample.mp4"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                    "color=c=teal:s=320x180:r=15", "-t", "1.2", "-c:v", "mpeg4", str(path)], check=True)
    return path


def wait_for(predicate, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("Expected player event did not arrive")


def test_real_mpv_loads_reports_progress_and_eof(clip):
    events = []
    player = MpvPlayer(events.append)
    try:
        player.start(str(clip), extra_args=["--vo=null", "--ao=null", "--force-window=no"])
        wait_for(lambda: any(event.kind == "finished" for event in events))
        kinds = [event.kind for event in events]
        assert "loaded" in kinds
        assert "time-pos" in kinds
        assert "error" not in kinds
        process = player.process
    finally:
        player.stop()
    assert process.poll() is not None
    assert player.connection is None
    assert player.temp is None


def test_real_mpv_pause_resume_and_seek(clip, tmp_path):
    events = []
    log = PlaybackLog(tmp_path / "logs")
    player = MpvPlayer(events.append, log=log)
    player.SNAPSHOT_INTERVAL = 0.1
    try:
        player.start(str(clip), extra_args=["--vo=null", "--ao=null", "--force-window=no", "--pause=yes"])
        wait_for(lambda: any(event.kind == "loaded" for event in events))
        time.sleep(0.15)
        assert not any(event.kind == "finished" for event in events)
        assert player.command(["seek", 0.4, "absolute"])
        assert player.command(["set_property", "pause", False])
        wait_for(lambda: any(event.kind == "finished" for event in events))
    finally:
        player.stop()
    rows = [json.loads(line) for line in log.path.read_text().splitlines()]
    assert any(row["event"] == "snapshot" and row.get("hwdec-current") == "no" for row in rows)
    assert any(row["event"] == "pause" and row.get("pause") is True for row in rows)
    assert any(row["event"] == "pause" and row.get("pause") is False and row.get("pause_seconds", 0) > 0 for row in rows)
    assert any(row["event"] == "finished" for row in rows)
    assert str(clip) not in log.path.read_text()


def test_real_mpv_reopens_at_requested_position(clip):
    events = []
    player = MpvPlayer(events.append)
    try:
        for _ in range(2):
            events.clear()
            player.start(str(clip), position=0.6,
                         extra_args=["--vo=null", "--ao=null", "--force-window=no", "--pause=yes"])
            wait_for(lambda: any(e.kind == "time-pos" and e.value >= 0.5 for e in events))
            assert not any(e.kind == "error" for e in events)
            player.stop()
    finally:
        player.stop()


def test_rejected_load_command_emits_safe_error_instead_of_waiting(clip):
    class RejectingPlayer(MpvPlayer):
        def command(self, command, request_id=None):
            if isinstance(command, dict) and command.get("name") == "loadfile":
                command = {"name": "quiettube-intentionally-invalid-command"}
            return super().command(command, request_id)

    events = []
    player = RejectingPlayer(events.append)
    try:
        player.start(str(clip), extra_args=["--vo=null", "--ao=null", "--force-window=no"])
        wait_for(lambda: any(event.kind == "error" for event in events))
        assert not any(event.kind == "finished" for event in events)
        assert str(clip) not in str([event.value for event in events if event.kind == "error"])
    finally:
        player.stop()


def test_real_mpv_missing_file_emits_error_not_completion(tmp_path):
    events = []
    player = MpvPlayer(events.append)
    try:
        player.start(str(tmp_path / "missing.mp4"), extra_args=["--vo=null", "--ao=null", "--force-window=no"])
        wait_for(lambda: any(event.kind == "error" for event in events))
        assert not any(event.kind == "finished" for event in events)
    finally:
        player.stop()


@pytest.mark.parametrize("failures,status,expected", [(2, 404, 3), (99, 404, 3), (99, 403, 1), (99, 429, 1)])
def test_media_http_retries_recover_or_stop_with_a_bound(clip, tmp_path, failures, status, expected):
    requests = []
    class Media(SimpleHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            if len(requests) <= failures:
                self.send_error(status)
            else:
                # SimpleHTTPRequestHandler does not implement byte ranges.
                # Serve them so the resume assertion exercises a seekable URL.
                data = clip.read_bytes()
                requested = self.headers.get("Range")
                offset = int(requested.split("=", 1)[1].split("-", 1)[0]) if requested else 0
                self.send_response(206 if requested else 200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Accept-Ranges", "bytes")
                if requested:
                    self.send_header("Content-Range", f"bytes {offset}-{len(data)-1}/{len(data)}")
                self.send_header("Content-Length", str(len(data)-offset))
                self.end_headers()
                self.wfile.write(data[offset:])
        def log_message(self, *args): pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Media, directory=str(tmp_path)))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    events = []
    player = MpvPlayer(events.append)
    try:
        player.start(f"http://127.0.0.1:{server.server_port}/{clip.name}", position=0.6,
                     extra_args=["--vo=null", "--ao=null", "--force-window=no", "--ytdl=no", "--pause=yes"])
        wait_for(lambda: any(e.kind in {"loaded", "error"} for e in events))
        assert len(requests) >= expected if failures == 2 else len(requests) == expected
        if failures == 2:
            assert any(e.kind == "loaded" for e in events)
            wait_for(lambda: any(e.kind == "time-pos" and e.value >= .5 for e in events))
            assert not any(e.kind in {"error", "finished"} for e in events)
        else:
            assert any(e.kind == "error" for e in events)
            assert not any(e.kind in {"loaded", "finished"} for e in events)
    finally:
        player.stop()
        server.shutdown(); server.server_close(); thread.join(timeout=2)


def test_audio_only_load_is_error_and_does_not_consume_queue(tmp_path):
    audio = tmp_path / "audio.wav"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                    "sine=frequency=440:duration=1", str(audio)], check=True)
    events = SimpleQueue()
    class AudioOnly(MpvPlayer):
        def start(self, url, position=0, height=720, session=None):
            return super().start(str(audio), position, height,
                                 extra_args=["--vo=null", "--ao=null", "--force-window=no"])
    store = Store(tmp_path / "store")
    player = AudioOnly(events.put)
    controller = PlaybackController(store, player)
    controller.add(Video("11111111111", "Video whose picture failed"))
    controller.add(Video("22222222222", "Next video"))
    seen = []
    try:
        controller.play()
        before = controller.queue.to_dict()
        def pump():
            while not events.empty():
                event = events.get(); seen.append(event); controller.event(event)
            return controller.state == "error"
        wait_for(pump)
        assert controller.queue.to_dict() == before == store.load_queue().to_dict()
        assert not store.completed_ids()
        assert not any(e.kind in {"loaded", "finished"} for e in seen)
    finally:
        controller.close(); store.close()


def test_stopping_player_does_not_emit_completion(clip):
    events = []
    player = MpvPlayer(events.append)
    player.start(str(clip), extra_args=["--vo=null", "--ao=null", "--force-window=no", "--pause=yes"])
    wait_for(lambda: any(event.kind == "loaded" for event in events))
    player.stop()
    assert not any(event.kind in {"finished", "dismissed"} for event in events)


def test_player_has_explicit_buffer_bounds_and_safe_arguments():
    command = mpv_command("/tmp/test.sock", 720)
    assert "--demuxer-max-bytes=64MiB" in command
    assert "--demuxer-max-back-bytes=8MiB" in command
    assert "--no-config" in command
    assert "--hwdec=no" in command
    assert not any("youtube.com/watch" in arg for arg in command)
    with pytest.raises(ValueError):
        mpv_command("/tmp/test.sock", 999)


def test_compatibility_client_is_explicit_cookie_free_and_keeps_quality_limit(tmp_path):
    normal = mpv_command("/tmp/test.sock", 1080)
    fallback = mpv_command("/tmp/test.sock", 1080, compatibility=True)
    assert not any("player_client=" in arg for arg in normal)
    raw = next(arg for arg in fallback if arg.startswith("--ytdl-raw-options="))
    assert "extractor-args=youtube:player_client=tv_simply" in raw
    assert "cookies=" not in raw
    assert "js-runtimes=node" in raw
    assert "parse-metadata=" in raw
    assert next(arg for arg in fallback if arg.startswith("--ytdl-format=")) == next(
        arg for arg in normal if arg.startswith("--ytdl-format="))
    with pytest.raises(ValueError, match="cookies"):
        mpv_command("/tmp/test.sock", 1080, tmp_path / "synthetic.txt", compatibility=True)
    player = MpvPlayer(lambda event: None)
    with pytest.raises(ValueError, match="cookies"):
        player.start("https://example.invalid", session=tmp_path / "synthetic.txt", compatibility=True)
    assert player.process is None


def test_rendered_vp9_hls_frames_survive_start_and_seek(tmp_path):
    """Check actual pixels, not merely loaded/time-pos events, on the HLS path."""
    playlist = tmp_path / "sample.m3u8"
    reference = tmp_path / "reference.png"
    source = "smptebars=size=320x180:rate=15"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", source,
                    "-t", "4", "-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8",
                    "-g", "15", "-pix_fmt", "yuv420p", "-hls_segment_type", "fmp4",
                    "-hls_time", "1", "-hls_list_size", "0", str(playlist)], check=True)
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", source,
                    "-frames:v", "1", str(reference)], check=True)

    class Files(SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Files, directory=str(tmp_path)))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    events = []
    player = MpvPlayer(events.append)
    try:
        player.start(f"http://127.0.0.1:{server.server_port}/sample.m3u8",
                     extra_args=["--vo=x11", "--ao=null", "--pause=yes", "--ytdl=no"])
        wait_for(lambda: any(e.kind == "loaded" for e in events))
        player.command(["observe_property", 4, "hwdec-current"])
        wait_for(lambda: any(e.kind == "hwdec-current" for e in events))
        assert next(e.value for e in events if e.kind == "hwdec-current") == "no"
        for index in range(2):
            if index:
                player.command(["seek", 2.2, "absolute+exact"])
                wait_for(lambda: any(e.kind == "time-pos" and e.value >= 2.2 for e in events))
            target = tmp_path / f"frame-{index}.png"
            player.command(["screenshot-to-file", str(target), "video"])

            def rendered():
                try:
                    with Image.open(target) as frame:
                        frame.load()
                    return True
                except (OSError, ValueError):
                    return False

            wait_for(rendered)
            with Image.open(target) as actual, Image.open(reference) as expected:
                assert actual.size == expected.size
                difference = ImageChops.difference(actual.convert("RGB"), expected.convert("RGB"))
                # Lossy encoding and colour conversion allow a small tolerance.
                assert max(ImageStat.Stat(difference).mean) < 6
        assert not any(e.kind == "error" for e in events)
    finally:
        player.stop()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_real_http_rejection_reports_safe_reason():
    class Forbidden(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_error(403)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Forbidden)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    events = []
    player = MpvPlayer(events.append)
    try:
        player.start(f"http://127.0.0.1:{server.server_port}/video?token=SECRET",
                     extra_args=["--vo=null", "--ao=null", "--force-window=no", "--ytdl=no"])
        wait_for(lambda: any(e.kind == "error" for e in events))
        errors = [e.value for e in events if e.kind == "error"]
        assert "HTTP 403" in errors[-1]
        assert "SECRET" not in errors[-1]
        assert not any(e.kind == "finished" for e in events)
    finally:
        player.stop()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.parametrize("recover_public", [False, True])
def test_missing_hls_opening_segments_never_become_watch_progress(tmp_path, recover_public):
    """Real FFmpeg skips rejected segments unless QuietTube catches the discard."""
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                    "testsrc2=size=160x90:rate=15", "-t", "6", "-c:v", "libx264",
                    "-preset", "ultrafast", "-g", "15", "-sc_threshold", "0",
                    "-hls_time", "1", "-hls_list_size", "0", str(tmp_path / "sample.m3u8")], check=True)

    class Files(SimpleHTTPRequestHandler):
        def do_GET(self):
            broken = self.path.startswith("/broken/")
            self.path = "/" + self.path.split("/", 2)[-1]
            if broken and self.path in {"/sample0.ts", "/sample1.ts"}:
                self.send_error(403)
            else:
                super().do_GET()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Files, directory=str(tmp_path)))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    events = SimpleQueue()

    class LocalPlayer(MpvPlayer):
        def start(self, url, position=0, height=720, session=None, *, compatibility=False):
            route = "working" if recover_public and session is None else "broken"
            return super().start(f"http://127.0.0.1:{server.server_port}/{route}/sample.m3u8",
                                 position, height,
                                 extra_args=["--vo=null", "--ao=null", "--force-window=no", "--ytdl=no"])

    store = Store(tmp_path / "store")
    if recover_public:
        store.cookie_path.write_text("synthetic session")
    player = LocalPlayer(events.put)
    observations = []
    controller = PlaybackController(store, player, observe=observations.append)
    controller.add(Video("11111111111", "Synthetic HLS"))
    controller.add(Video("22222222222", "Next item"))
    seen = []
    try:
        controller.play()
        first_generation = player.generation

        def pump():
            while not events.empty():
                event = events.get()
                seen.append(event)
                controller.event(event)
            if recover_public:
                return controller.state == "playing" and controller.queue.current.position > 0.1
            return controller.state == "error"

        wait_for(pump, timeout=15)
        failures = [e for e in seen if e.kind == "error"]
        assert len(failures) == (1 if recover_public else 2)
        assert failures[0].category == "segments"
        assert failures[0].generation == first_generation
        assert not any(e.kind in {"finished", "dismissed"} for e in seen)
        assert not any(e.kind == "time-pos" and e.value >= 1 for e in seen)
        assert all(o.position < 1 for o in observations)
        assert controller.queue.current.video.id == "11111111111"
        assert controller.queue.upcoming[0].video.id == "22222222222"
        assert not store.completed_ids()
        if recover_public:
            assert any(e.kind == "loaded" and e.generation != first_generation for e in seen)
    finally:
        controller.close()
        store.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def queued_player(tmp_path, clip):
    events = SimpleQueue()

    class LocalPlayer(MpvPlayer):
        def start(self, url, position=0, height=720, session=None):
            path = tmp_path / "missing.mp4" if url.endswith("00000000000") else clip
            return super().start(str(path), position, height,
                                 extra_args=["--vo=null", "--ao=null", "--force-window=no"])

    store = Store(tmp_path / "store")
    player = LocalPlayer(events.put)
    controller = PlaybackController(store, player)
    seen = []

    def pump_until(predicate):
        def pump():
            while not events.empty():
                event = events.get()
                seen.append(event)
                controller.event(event)
            return predicate()
        wait_for(pump, timeout=12)

    return store, player, controller, seen, pump_until


@pytest.mark.parametrize("status,category", [(403, "forbidden"), (404, "missing")])
@pytest.mark.parametrize("compatibility_required", [False, True])
def test_real_http_failure_recovers_public_at_saved_position(clip, tmp_path, status, category, compatibility_required):
    class Forbidden(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_error(status)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Forbidden)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    events = SimpleQueue()

    class LocalPlayer(MpvPlayer):
        def start(self, url, position=0, height=720, session=None, *, compatibility=False):
            rejected = session or (compatibility_required and not compatibility)
            source = f"http://127.0.0.1:{server.server_port}/rejected" if rejected else str(clip)
            return super().start(source, position, height,
                                 compatibility=compatibility,
                                 extra_args=["--vo=null", "--ao=null", "--force-window=no", "--ytdl=no"])

    store = Store(tmp_path / "store")
    store.cookie_path.write_text("synthetic session")
    log = PlaybackLog(tmp_path / "logs")
    player = LocalPlayer(events.put, log=log)
    controller = PlaybackController(store, player)
    controller.add(Video("11111111111", "Synthetic clip"))
    controller.add(Video("22222222222", "Next item"))
    controller.queue.advance()
    controller.queue.current.position = 0.5
    key = controller.queue.current.key
    seen = []
    try:
        controller.play()

        def pump():
            while not events.empty():
                event = events.get()
                seen.append(event)
                controller.event(event)
            return controller.state == "playing" and controller.queue.current.position >= 0.6

        wait_for(pump)
        assert [e.category for e in seen if e.kind == "error"] == [category] * (2 if compatibility_required else 1)
        rows = [json.loads(line) for line in log.path.read_text().splitlines()]
        assert any(row["event"] == "error" and row.get("category") == category for row in rows)
        assert "http://" not in log.path.read_text()
        assert not any(e.kind in {"finished", "dismissed"} for e in seen)
        assert controller.public_retry
        assert controller.compatibility_retry == compatibility_required
        assert any(row.get("compatibility") for row in rows) == compatibility_required
        assert controller.queue.current.key == key
        assert controller.queue.upcoming[0].video.id == "22222222222"
        assert not store.completed_ids()
        assert store.cookie_path.read_text() == "synthetic session"
    finally:
        controller.close()
        store.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_real_queue_plays_two_consecutive_videos(clip, tmp_path):
    store, player, controller, seen, pump = queued_player(tmp_path, clip)
    try:
        for ident in ("11111111111", "22222222222"):
            controller.add(Video(ident, "Local queue clip"))
        controller.play()
        pump(lambda: controller.queue.current is None)
        assert controller.state == "stopped"
        assert len({e.generation for e in seen if e.kind == "loaded"}) == 2
        assert len([e for e in seen if e.kind == "finished"]) == 2
        assert not any(e.kind == "error" for e in seen)
        assert store.db.execute("SELECT count(*) FROM history WHERE completed=1").fetchone() == (2,)
    finally:
        controller.close()
        store.close()


def test_real_queue_failure_preserves_items_and_play_now_recovers(clip, tmp_path):
    store, player, controller, seen, pump = queued_player(tmp_path, clip)
    try:
        for ident in ("11111111111", "00000000000", "22222222222"):
            controller.add(Video(ident, "Local recovery clip"))
        controller.play()
        pump(lambda: controller.state == "error")
        failed_key = controller.queue.current.key
        upcoming_key = controller.queue.upcoming[0].key
        assert controller.queue.current.video.id == "00000000000"
        assert store.load_queue().current.key == failed_key
        controller.play_now(Video("33333333333", "Replacement clip"))
        pump(lambda: controller.state == "playing")
        assert controller.queue.current.video.id == "33333333333"
        assert [item.key for item in controller.queue.upcoming] == [failed_key, upcoming_key]
        assert len({e.generation for e in seen if e.kind == "loaded"}) == 2
    finally:
        controller.close()
        store.close()


def test_real_mpv_verification_failure_has_safe_typed_category(tmp_path):
    """Real mpv hook + a synthetic extractor; never contact YouTube or a real account."""
    import sys
    fake = tmp_path / 'synthetic-extractor'
    fake.write_text('#!' + sys.executable + '\nimport sys\nsys.stderr.write("ERROR: Sign in to confirm you are not a bot. https://media.invalid/?token=SECRET\\n")\nsys.exit(1)\n')
    fake.chmod(0o700)
    class Unavailable(BaseHTTPRequestHandler):
        def do_GET(self): self.send_error(404)
        def log_message(self, *args): pass
    server = ThreadingHTTPServer(('127.0.0.1', 0), Unavailable)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    events = []
    log = PlaybackLog(tmp_path / 'logs')
    player = MpvPlayer(events.append, log=log)
    try:
        player.start(f'ytdl://http://127.0.0.1:{server.server_port}/video', extra_args=[
            '--vo=null', '--ao=null', '--force-window=no', f'--script-opts=ytdl_hook-ytdl_path={fake}'])
        wait_for(lambda: any(e.kind == 'error' for e in events))
        errors = [e for e in events if e.kind == 'error']
        assert errors[-1].category == 'verification'
        assert 'OAuth again will not resolve' in errors[-1].value
        assert not any(e.kind == 'finished' for e in events)
        assert 'SECRET' not in str(events) + log.path.read_text()
        rows = [json.loads(line) for line in log.path.read_text().splitlines()]
        assert any(r['event'] == 'error' and r.get('category') == 'verification' for r in rows)
    finally:
        player.stop()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.parametrize("command", [["quit"], ["keypress", "CLOSE_WIN"]])
def test_real_mpv_quit_emits_dismissal_not_disconnect_or_eof(clip, tmp_path, command):
    events = []
    log = PlaybackLog(tmp_path/'logs')
    player = MpvPlayer(events.append, log=log)
    try:
        player.start(str(clip), extra_args=['--vo=null', '--ao=null', '--force-window=no', '--pause=yes'])
        wait_for(lambda: any(e.kind == 'loaded' for e in events))
        assert player.command(command)
        wait_for(lambda: any(e.kind == 'dismissed' for e in events))
        wait_for(lambda: player.process.poll() is not None)
        assert [e.kind for e in events if e.kind in {'dismissed','finished','closed','error'}] == ['dismissed']
        assert any(json.loads(line)['event'] == 'dismissed' for line in log.path.read_text().splitlines())
    finally:
        player.stop()


def test_real_mpv_crash_keeps_current_queue_item(clip, tmp_path):
    store, player, controller, seen, pump = queued_player(tmp_path, clip)
    try:
        controller.add(Video('11111111111', 'Local interrupted video'))
        controller.add(Video('22222222222', 'Next local video'))
        controller.play()
        pump(lambda: controller.state == 'playing')
        player.command(['set_property', 'pause', True])
        pump(lambda: controller.state == 'paused')
        key = controller.queue.current.key
        player.process.kill()
        pump(lambda: controller.state == 'stopped')
        assert controller.queue.current.key == key
        assert len(controller.queue.upcoming) == 1
        assert not store.completed_ids()
        assert not any(e.kind == 'dismissed' for e in seen)
    finally:
        controller.close(); store.close()


@pytest.mark.parametrize("command", [["quit"], ["keypress", "CLOSE_WIN"]])
def test_real_paused_close_retains_queue_and_reopens_at_saved_position(clip, tmp_path, command):
    store, player, controller, seen, pump = queued_player(tmp_path, clip)
    try:
        controller.add(Video("11111111111", "Pause and resume"))
        controller.add(Video("22222222222", "Next clip"))
        controller.play()
        pump(lambda: controller.state == "playing")
        assert player.command(["set_property", "pause", True])
        pump(lambda: controller.state == "paused")
        assert player.command(["seek", 0.4, "absolute+exact"])
        pump(lambda: controller.queue.current.position >= 0.35)
        before = controller.queue.to_dict()
        process = player.process
        first_generation = player.generation
        assert player.command(command)
        pump(lambda: controller.state == "stopped")
        assert process.poll() is not None
        assert controller.queue.to_dict() == before == store.load_queue().to_dict()
        assert not store.completed_ids()
        assert sum(e.kind == "dismissed" for e in seen) == 1
        controller.play()
        pump(lambda: controller.state == "playing" and controller.queue.current.position >= 0.35)
        assert player.generation != first_generation
        assert controller.queue.current.key == before["current"]["key"]
        assert controller.queue.upcoming[0].video.id == "22222222222"
    finally:
        controller.close(); store.close()


def test_real_mpv_close_advances_to_next_video_without_returning(clip, tmp_path):
    store, player, controller, seen, pump = queued_player(tmp_path, clip)
    try:
        controller.add(Video('11111111111', 'Synthetic live item', duration=0))
        controller.add(Video('22222222222', 'Next local video'))
        controller.play()
        pump(lambda: controller.state == 'playing')
        first_generation = player.generation
        assert player.command(['quit'])
        pump(lambda: controller.queue.current is not None and controller.queue.current.video.id == '22222222222'
             and controller.state == 'playing')
        assert '11111111111' in store.completed_ids()
        pump(lambda: controller.queue.current is None)
        assert sum(e.kind == 'dismissed' for e in seen) == 1
        assert sum(e.kind == 'finished' for e in seen) == 1
        assert len({e.generation for e in seen if e.kind == 'loaded'}) == 2
        assert player.generation != first_generation
    finally:
        controller.close(); store.close()
