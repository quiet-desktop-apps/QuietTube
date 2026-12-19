"""Controlled IPC ordering: mpv queues diagnostics separately from core events."""
import json
import socket
from types import SimpleNamespace

import pytest

from quiettube.diagnostics import PlaybackLog
from quiettube.player import MpvPlayer


@pytest.mark.parametrize("ending", [b"", socket.timeout(), OSError("Disconnected")])
@pytest.mark.parametrize("warning_first", [False, True])
def test_terminal_failure_drains_diagnostics_and_ignores_late_progress(
        tmp_path, monkeypatch, ending, warning_first):
    failure = {"event": "end-file", "reason": "error"}
    warning = {"event": "log-message", "prefix": "ffmpeg", "text":
               "HTTP error 404 Not Found https://media.invalid/?token=SECRET"}
    order = [warning, failure] if warning_first else [failure, warning]
    order += [{"event": "file-loaded"},
              {"event": "property-change", "name": "time-pos", "data": 0},
              {"event": "end-file", "reason": "eof"},
              {"event": "log-message", "prefix": "cplayer", "text": "No streams selected."}]
    # Separate reads reproduce logs arriving after end-file, not just one batch.
    chunks = iter([(json.dumps(event) + "\n").encode() for event in order] + [ending])

    class Connection:
        def connect(self, path): pass
        def settimeout(self, timeout): pass
        def sendall(self, data): pass
        def close(self): pass
        def recv(self, size):
            chunk = next(chunks)
            if isinstance(chunk, Exception):
                raise chunk
            return chunk

    monkeypatch.setattr("quiettube.player.socket.socket", lambda *args: Connection())
    events = []
    log = PlaybackLog(tmp_path / "logs")
    player = MpvPlayer(events.append, log=log)
    player._listen(SimpleNamespace(poll=lambda: None), "unused.sock", 0, "synthetic", 45)
    assert [(event.kind, event.category) for event in events] == [("error", "missing")]
    assert "SECRET" not in str(events) + log.path.read_text()
    assert player.connection is None


def test_terminal_failure_drain_is_bounded_even_with_continuous_logs(monkeypatch):
    tick = 0
    def now():
        nonlocal tick
        tick += 0.05
        return tick
    reads = 0
    class Connection:
        def connect(self, path): pass
        def settimeout(self, timeout): pass
        def sendall(self, data): pass
        def close(self): pass
        def recv(self, size):
            nonlocal reads
            reads += 1
            event = ({"event": "end-file", "reason": "error"} if reads == 1 else
                     {"event": "log-message", "text": "Unrecognized warning"})
            return (json.dumps(event) + "\n").encode()
    monkeypatch.setattr("quiettube.player.socket.socket", lambda *args: Connection())
    monkeypatch.setattr("quiettube.player.time.monotonic", now)
    events = []
    player = MpvPlayer(events.append)
    player._listen(SimpleNamespace(poll=lambda: None), "unused.sock", 0, "synthetic", 0)
    assert [(event.kind, event.category) for event in events] == [("error", "unknown")]
    assert reads < 10


@pytest.mark.parametrize("codec,early_eof", [("h264", False), (None, False), ("h264", True), ("h264", "before_load")])
def test_video_must_be_verified_before_progress_or_completion(monkeypatch, codec, early_eof):
    messages = [{"event": "file-loaded"},
                {"event": "property-change", "name": "time-pos", "data": 42}]
    if early_eof:
        messages.insert(0 if early_eof == "before_load" else len(messages), {"event": "end-file", "reason": "eof"})
    messages += [{"request_id": 101, "error": "success" if codec else "property unavailable", "data": codec},
                 {"event": "end-file", "reason": "eof"}]
    chunks = iter([(json.dumps(message) + "\n").encode() for message in messages] + [b""])
    class Connection:
        def connect(self, path): pass
        def settimeout(self, timeout): pass
        def sendall(self, data): pass
        def close(self): pass
        def recv(self, size): return next(chunks)
    monkeypatch.setattr("quiettube.player.socket.socket", lambda *args: Connection())
    events = []
    player = MpvPlayer(events.append)
    player._listen(SimpleNamespace(poll=lambda: None), "unused.sock", 0, "synthetic", 42)
    if codec and not early_eof:
        assert [e.kind for e in events] == ["loaded", "time-pos", "finished"]
        assert events[1].value == 42
    else:
        assert [(e.kind, e.category) for e in events] == [("error", "stream")]
