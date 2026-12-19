import pytest
from yt_dlp import YoutubeDL

from quiettube.player import PlaybackDiagnostics, playback_format


def stream(ident, height=None, *, hls=False, combined=False):
    return {
        "format_id": ident, "url": f"https://example.invalid/{ident}",
        "ext": "mp4" if height else "m4a",
        "protocol": "m3u8_native" if hls else "https", "height": height,
        "vcodec": "avc1" if height else "none",
        "acodec": "aac" if height is None or combined else "none",
    }


def select(formats, height=720):
    with YoutubeDL({"quiet": True, "cachedir": False, "format": playback_format(height)}) as ydl:
        info = ydl.process_ie_result({
            "id": "fixture", "title": "Synthetic stream selection", "formats": formats,
            "extractor": "fixture", "webpage_url": "https://example.invalid/watch",
        }, download=False)
    return [f["format_id"] for f in info.get("requested_formats", [info])]


@pytest.mark.parametrize("height", [480, 720, 1080, 1440, 2160])
def test_prefers_hls_video_and_audio_with_resolution_limit(height):
    formats = [stream("direct-audio"), stream("hls-audio", hls=True)]
    for resolution in (480, 720, 1080, 1440, 2160):
        formats += [stream(f"direct-{resolution}", resolution), stream(f"hls-{resolution}", resolution, hls=True)]
    assert select(formats, height) == [f"hls-{height}", "hls-audio"]


def test_falls_back_to_direct_when_hls_not_offered():
    assert select([stream("audio"), stream("720", 720), stream("1080", 1080)]) == ["720", "audio"]


def test_prefers_combined_hls_without_separate_audio():
    assert select([stream("audio"), stream("direct", 720),
                   stream("combined", 720, hls=True, combined=True)]) == ["combined"]


def test_incomplete_hls_pair_falls_back_to_playable_direct_pair():
    assert select([stream("audio"), stream("direct", 720),
                   stream("silent-hls", 720, hls=True)]) == ["direct", "audio"]


def test_combined_direct_fallback():
    assert select([stream("combined", 360, combined=True)]) == ["combined"]


@pytest.mark.parametrize("message,category", [
    ("[ffmpeg] HTTP error 403 Forbidden", "forbidden"),
    ("Server returned 403 Forbidden", "forbidden"),
    ("[ffmpeg] https: HTTP error 404 Not Found", "missing"),
    ("Server returned 404 Not Found", "missing"),
    ("HTTP error 429 Too Many Requests", "limited"),
    ("Sign in to confirm your age", "account"),
    ("Connection timed out", "network"),
    ("Requested format is not available", "format"),
    ("Unrecognized error at https://example.invalid/?sig=secret403", "unknown"),
])
def test_error_classification_never_exposes_raw_diagnostics(message, category):
    diagnostics = PlaybackDiagnostics()
    diagnostics.observe(message + " https://media.invalid/?token=PRIVATE Cookie: SECRET")
    assert diagnostics.category == category
    assert "PRIVATE" not in diagnostics.error()
    assert "SECRET" not in diagnostics.error()
    assert "https://" not in diagnostics.error()
    assert "preserved" in diagnostics.error()


def test_repeated_logs_retain_only_category_and_do_not_hide_specific_error():
    diagnostics = PlaybackDiagnostics()
    diagnostics.observe("HTTP error 403 Forbidden")
    for _ in range(10_000):
        diagnostics.observe("Failed to open https://example.invalid/?secret=123")
    assert vars(diagnostics) == {"category": "forbidden"}


def test_missing_media_survives_followup_errors_but_not_account_or_rate_limits():
    diagnostics = PlaybackDiagnostics()
    diagnostics.observe("HTTP error 404 Not Found")
    diagnostics.observe("EDL: Could not open source file 'https://media.invalid/?sig=SECRET'")
    diagnostics.observe("No video or audio streams selected.")
    assert diagnostics.category == "missing"
    assert "SECRET" not in diagnostics.error()
    diagnostics.observe("Sign in to confirm your age")
    assert diagnostics.category == "account"
    diagnostics.observe("HTTP error 404 Not Found")
    assert diagnostics.category == "account"
    diagnostics.observe("HTTP error 429 Too Many Requests")
    assert diagnostics.category == "limited"


@pytest.mark.parametrize("prefix,message,discarded", [
    ("ffmpeg/demuxer", "[hls @ 0x123] Segment 0 of playlist 0 failed too many times, skipping", True),
    ("ffmpeg", "Segment 32 of playlist 1 failed too many times, skipping", True),
    ("ffmpeg", "HTTP error 403 Forbidden", False),
    ("ffmpeg", "Failed to open segment 0 of playlist 0", False),
    ("ffmpeg", "Segment 0 of playlist 0 failed; retrying", False),
    ("ytdl_hook", "Segment 0 of playlist 0 failed too many times, skipping", False),
])
def test_only_explicit_ffmpeg_segment_discard_is_an_integrity_failure(prefix, message, discarded):
    assert PlaybackDiagnostics.segment_discarded(prefix, message) == discarded


@pytest.mark.parametrize('message', [
    "Sign in to confirm you're not a bot. Use --cookies-from-browser.",
    'Sign in to confirm you’re not a bot. Authentication required.',
])
def test_bot_challenge_is_not_mistaken_for_expired_oauth(message):
    diagnostics = PlaybackDiagnostics()
    assert diagnostics.observe(message + ' https://media.invalid/?token=SECRET') == 'verification'
    diagnostics.observe('Authentication required')
    diagnostics.observe('Requested format is not available')
    assert diagnostics.category == 'verification'
    assert 'OAuth again will not resolve' in diagnostics.error()
    assert 'Reconnect your account' not in diagnostics.error()
    assert 'SECRET' not in diagnostics.error()
