import pytest

from quiettube.controller import PlaybackController
from quiettube.player import PlayerEvent
from quiettube.storage import Store
from test_models_storage import video


class FakePlayer:
    def __init__(self):
        self.generation = 0
        self.starts = []
        self.options = []
        self.commands = []

    def start(self, *args, **kwargs):
        self.generation += 1
        self.starts.append(args)
        self.options.append(kwargs)

    def stop(self):
        self.generation += 1

    def command(self, command):
        self.commands.append(command)


def build(tmp_path):
    store, player = Store(tmp_path), FakePlayer()
    controller = PlaybackController(store, player)
    controller.add(video(1))
    controller.add(video(2))
    controller.play()
    return store, player, controller


def test_eof_advances_and_marks_completed(tmp_path):
    store, player, controller = build(tmp_path)
    controller.event(PlayerEvent(player.generation, "loaded"))
    controller.event(PlayerEvent(player.generation, "time-pos", 120))
    controller.event(PlayerEvent(player.generation, "finished"))
    assert controller.queue.current.video == video(2)
    assert len(player.starts) == 2
    row = store.db.execute("SELECT completed FROM history WHERE video_id=?", (video(1).id,)).fetchone()
    assert row == (1,)
    controller.close()
    store.close()


def test_error_retains_current_position_and_next_items(tmp_path):
    store, player, controller = build(tmp_path)
    controller.event(PlayerEvent(player.generation, "time-pos", 33))
    controller.event(PlayerEvent(player.generation, "error", "Network unavailable"))
    assert controller.state == "error"
    assert controller.queue.current.video == video(1)
    assert controller.queue.current.position == 33
    assert controller.queue.upcoming[0].video == video(2)
    controller.play()
    assert player.starts[-1][1] == 33
    controller.close()
    store.close()


def test_unexpected_disconnect_keeps_queue_and_stale_eof_cannot_skip(tmp_path):
    store, player, controller = build(tmp_path)
    old_generation = player.generation
    controller.event(PlayerEvent(old_generation, "closed"))
    controller.event(PlayerEvent(old_generation, "finished"))
    assert controller.state == "stopped"
    assert controller.queue.current.video == video(1)
    assert len(player.starts) == 1
    controller.close()
    store.close()


def test_pause_seek_skip_and_end_of_queue(tmp_path):
    store, player, controller = build(tmp_path)
    controller.event(PlayerEvent(player.generation, "loaded"))
    controller.play()
    assert player.commands[-1] == ["cycle", "pause"]
    controller.event(PlayerEvent(player.generation, "pause", True))
    assert controller.state == "paused"
    controller.next()
    assert controller.queue.current.video == video(2)
    controller.event(PlayerEvent(player.generation, "finished"))
    assert controller.queue.current is None
    assert controller.state == "stopped"
    controller.close()
    store.close()


def test_playback_progress_does_not_write_database_on_every_event(tmp_path):
    store, player, controller = build(tmp_path)
    before = store.db.total_changes
    for n in range(200):
        controller.event(PlayerEvent(player.generation, "time-pos", n))
    assert store.db.total_changes == before
    controller.checkpoint()
    assert store.load_queue().current.position == 199
    controller.close()
    store.close()


def test_same_video_reopen_and_reload_keep_position_and_queue_identity(tmp_path):
    store, player, controller = build(tmp_path)
    key = controller.queue.current.key
    upcoming = list(controller.queue.upcoming)
    controller.event(PlayerEvent(player.generation, "time-pos", 235.5))
    controller.event(PlayerEvent(player.generation, "closed"))
    controller.play_now(video(1))
    assert player.starts[-1][1] == 235.5
    assert controller.queue.current.key == key
    assert controller.queue.upcoming == upcoming
    controller.reload()
    assert player.starts[-1][1] == 235.5
    assert store.load_queue().current.position == 235.5
    assert controller.queue.upcoming == upcoming
    controller.close()
    store.close()


def test_pause_saves_resume_position_immediately(tmp_path):
    store, player, controller = build(tmp_path)
    controller.event(PlayerEvent(player.generation, "loaded"))
    controller.event(PlayerEvent(player.generation, "time-pos", 95.25))
    controller.event(PlayerEvent(player.generation, "pause", True))
    assert store.load_queue().current.position == 95.25
    controller.close()
    store.close()


def test_personal_oauth_playback_never_receives_saved_browser_credentials(tmp_path):
    store, player, controller = build(tmp_path)
    store.cookie_path.write_text('synthetic browser session')
    store.set('account_mode', 'oauth')
    controller.reload()
    assert player.starts[-1][3] is None
    store.set('account_mode', 'browser')
    controller.reload()
    assert player.starts[-1][3] == store.cookie_path
    controller.close()
    store.close()


def test_playback_verification_preserves_oauth_and_queue_until_explicit_retry(tmp_path):
    store, player, controller = build(tmp_path)
    store.set('account_mode', 'oauth')
    store.set('oauth_authorized', True)
    controller.event(PlayerEvent(player.generation, 'time-pos', 75))
    before = controller.queue.to_dict()
    starts = len(player.starts)
    controller.event(PlayerEvent(player.generation, 'error', 'Verification needed', 'verification'))
    assert controller.error_category == 'verification'
    assert controller.queue.to_dict() == before
    assert store.get('oauth_authorized') and store.get('account_mode') == 'oauth'
    assert len(player.starts) == starts
    controller.reload()
    assert controller.error_category == ''
    assert player.starts[-1][1] == 75 and player.starts[-1][3] is None
    controller.close()
    store.close()


def test_oauth_playback_session_is_explicit_separate_and_persistent(tmp_path):
    store, player, controller = build(tmp_path)
    store.set('account_mode', 'oauth')
    store.set('oauth_authorized', True)
    store.cookie_path.write_text('synthetic feed session')
    store.playback_cookie_path.write_text('synthetic playback session')
    controller.queue.current.position = 31
    before = controller.queue.to_dict()
    controller.reload()
    assert player.starts[-1][3] is None  # a file alone is not consent
    store.set('playback_session_enabled', True)
    controller.reload()
    assert player.starts[-1][1] == 31
    assert player.starts[-1][3] == store.playback_cookie_path
    assert controller.queue.to_dict() == before
    controller.close()
    store.close()
    store = Store(tmp_path)
    controller = PlaybackController(store, player)
    controller.play()
    assert player.starts[-1][3] == store.playback_cookie_path
    store.set('playback_session_enabled', False)
    controller.reload()
    assert player.starts[-1][3] is None
    store.set('account_mode', 'browser')
    controller.reload()
    assert player.starts[-1][3] == store.cookie_path
    assert store.get('oauth_authorized')
    controller.close()
    store.close()


def test_history_observations_flush_old_video_before_queue_transition(tmp_path):
    store, player, controller = build(tmp_path)
    events = []
    controller.observe = events.append
    controller.event(PlayerEvent(player.generation, 'loaded'))
    controller.event(PlayerEvent(player.generation, 'time-pos', 22))
    controller.event(PlayerEvent(player.generation, 'pause', True))
    assert events[-1].kind == 'pause' and events[-1].position == 22
    assert not events[-1].playing
    old = controller.queue.current.video.id
    controller.event(PlayerEvent(player.generation, 'finished'))
    assert events[-2].kind == 'boundary' and events[-2].video_id == old
    assert events[-2].position == 22
    assert events[-1].kind == 'start' and events[-1].video_id != old
    count = len(events)
    controller.event(PlayerEvent(player.generation - 1, 'time-pos', 900))
    assert len(events) == count
    controller.close(); store.close()


def test_explicit_close_finishes_live_item_once_and_persists_next(tmp_path):
    from quiettube.models import Video
    store, player, controller = build(tmp_path)
    live = Video('livestream1', 'Synthetic live stream', duration=0)
    controller.queue.current.video = live
    controller.event(PlayerEvent(player.generation, 'loaded'))
    controller.event(PlayerEvent(player.generation, 'time-pos', 42))
    generation = player.generation
    controller.event(PlayerEvent(generation, 'dismissed'))
    assert controller.queue.current.video == video(2)
    assert store.load_queue().current.video == video(2)
    assert live.id in store.completed_ids()
    assert store.db.execute('SELECT position FROM history WHERE video_id=?', (live.id,)).fetchone() == (42,)
    assert len(player.starts) == 2
    for kind in ('dismissed', 'closed', 'finished', 'error'):
        controller.event(PlayerEvent(generation, kind))
    assert controller.queue.current.video == video(2) and len(player.starts) == 2
    controller.close(); store.close()
    store = Store(tmp_path)
    controller = PlaybackController(store, player)
    controller.play()
    assert controller.queue.current.video == video(2)
    assert live.id in store.completed_ids()
    controller.close(); store.close()


def test_close_last_item_finishes_without_reopening_and_reports_actual_position(tmp_path):
    store, player, controller = build(tmp_path)
    controller.queue.upcoming.clear()
    observations = []
    controller.observe = observations.append
    controller.event(PlayerEvent(player.generation, 'loaded'))
    controller.event(PlayerEvent(player.generation, 'time-pos', 12))
    controller.event(PlayerEvent(player.generation, 'dismissed'))
    assert controller.queue.current is None and controller.state == 'stopped'
    assert store.load_queue().current is None
    assert video(1).id in store.completed_ids()
    assert observations[-1].kind == 'boundary' and observations[-1].position == 12
    controller.play()
    assert len(player.starts) == 1
    controller.close(); store.close()


def test_pause_stop_reload_and_app_shutdown_never_finish_current(tmp_path):
    store, player, controller = build(tmp_path)
    controller.event(PlayerEvent(player.generation, 'loaded'))
    controller.event(PlayerEvent(player.generation, 'time-pos', 60))
    controller.event(PlayerEvent(player.generation, 'pause', True))
    before = controller.queue.to_dict()
    controller.stop()
    assert store.load_queue().to_dict() == before
    controller.reload()
    assert player.starts[-1][1] == 60
    controller.close()
    assert store.load_queue().to_dict() == before
    assert not store.completed_ids()
    store.close()


@pytest.mark.parametrize("last_item", [False, True])
def test_paused_close_retains_item_and_position_across_app_restart(tmp_path, last_item):
    store, player, controller = build(tmp_path)
    if last_item:
        controller.queue.upcoming.clear()
    observed = []
    controller.observe = observed.append
    controller.event(PlayerEvent(player.generation, "loaded"))
    controller.event(PlayerEvent(player.generation, "time-pos", 765.5))
    controller.event(PlayerEvent(player.generation, "pause", True))
    before = controller.queue.to_dict()
    starts = len(player.starts)
    generation = player.generation
    event = PlayerEvent(generation, "dismissed")
    assert not controller.completes_current(event)
    controller.event(event)
    assert controller.state == "stopped"
    assert controller.queue.to_dict() == before == store.load_queue().to_dict()
    assert len(player.starts) == starts
    assert not store.completed_ids()
    assert observed[-1].kind == "boundary" and observed[-1].position == 765.5
    assert not observed[-1].playing
    for kind in ("finished", "dismissed", "closed", "time-pos"):
        controller.event(PlayerEvent(generation, kind, 0))
    assert controller.queue.to_dict() == before
    controller.close(); store.close()
    store = Store(tmp_path)
    controller = PlaybackController(store, player)
    assert controller.queue.to_dict() == before
    controller.play()
    assert len(player.starts) == starts + 1
    assert player.starts[-1][1] == 765.5
    assert controller.queue.to_dict() == before
    controller.close(); store.close()


def test_close_during_loading_retains_unplayed_item(tmp_path):
    store, player, controller = build(tmp_path)
    before = controller.queue.to_dict()
    controller.event(PlayerEvent(player.generation, "dismissed"))
    assert controller.state == "stopped"
    assert controller.queue.to_dict() == before
    assert not store.completed_ids()
    controller.close(); store.close()


def test_pause_before_loaded_is_retained_when_player_closes(tmp_path):
    store, player, controller = build(tmp_path)
    controller.event(PlayerEvent(player.generation, "pause", True))
    controller.event(PlayerEvent(player.generation, "loaded"))
    assert controller.state == "paused"
    before = controller.queue.to_dict()
    controller.event(PlayerEvent(player.generation, "dismissed"))
    assert controller.queue.to_dict() == before
    assert not store.completed_ids()
    controller.play()
    controller.event(PlayerEvent(player.generation, "loaded"))
    assert controller.state == "playing"
    controller.close(); store.close()


@pytest.mark.parametrize("state", ["paused", "stopped", "error"])
def test_remove_current_preserves_upcoming_without_autoplay_or_completion(tmp_path, state):
    store, player, controller = build(tmp_path)
    controller.event(PlayerEvent(player.generation, "loaded"))
    controller.event(PlayerEvent(player.generation, "time-pos", 123))
    controller.event(PlayerEvent(player.generation, "pause", True))
    if state == "stopped":
        controller.event(PlayerEvent(player.generation, "dismissed"))
    elif state == "error":
        controller.event(PlayerEvent(player.generation, "error", "Unavailable", "network"))
    old_generation = player.generation
    upcoming = [item.to_dict() for item in controller.queue.upcoming]
    starts = len(player.starts)
    controller.remove_current()
    assert controller.queue.current is None
    assert [item.to_dict() for item in controller.queue.upcoming] == upcoming
    assert controller.state == "stopped" and controller.error == ""
    assert not store.completed_ids()
    assert store.db.execute("SELECT position, completed FROM history WHERE video_id=?", (video(1).id,)).fetchone() == (123, 0)
    assert store.load_queue().to_dict() == controller.queue.to_dict()
    controller.event(PlayerEvent(old_generation, "finished"))
    controller.remove_current()  # no current item: no consumption of upcoming
    assert len(player.starts) == starts
    controller.play()
    assert controller.queue.current.video == video(2)
    assert player.starts[-1][1] == 0
    controller.close(); store.close()


def test_explicit_restart_discards_only_current_resume_point(tmp_path):
    store, player, controller = build(tmp_path)
    controller.event(PlayerEvent(player.generation, 'time-pos', 6569))
    controller.event(PlayerEvent(player.generation, 'error', 'Unavailable'))
    old_generation = player.generation
    key = controller.queue.current.key
    upcoming = [item.to_dict() for item in controller.queue.upcoming]
    controller.restart_current()
    assert player.starts[-1][1] == 0
    assert controller.queue.current.key == key
    assert controller.queue.current.position == 0
    assert store.load_queue().current.position == 0
    assert [item.to_dict() for item in controller.queue.upcoming] == upcoming
    assert not store.completed_ids()
    controller.event(PlayerEvent(old_generation, 'error', 'Stale failure'))
    assert controller.state == 'loading'
    controller.close(); store.close()


@pytest.mark.parametrize("category", ["segments", "format", "forbidden", "missing"])
@pytest.mark.parametrize("mode", ["browser", "oauth"])
def test_recoverable_start_error_tries_each_source_once_preserving_account_and_queue(tmp_path, category, mode):
    store, player, controller = build(tmp_path)
    store.set("account_mode", mode)
    store.set("playback_session_enabled", True)
    store.set("share_watch_history", True)
    store.cookie_path.write_text("synthetic feed session")
    session = store.playback_session()
    session.write_text("synthetic session")
    controller.queue.current.position = 42
    controller.reload()
    assert player.starts[-1][3] == session
    before = controller.queue.to_dict()
    old_generation = player.generation
    controller.event(PlayerEvent(old_generation, "time-pos", 0))
    controller.event(PlayerEvent(old_generation, "error", "Unavailable stream", category))
    assert controller.state == "loading"
    assert player.starts[-1][1] == 42
    assert player.starts[-1][3] is None
    assert controller.queue.to_dict() == before
    assert session.read_text() == "synthetic session"
    assert store.get("account_mode") == mode
    assert store.get("share_watch_history") is True
    assert player.starts[-1][2] == 720
    controller.event(PlayerEvent(old_generation, "time-pos", 190))
    controller.event(PlayerEvent(old_generation, "finished"))
    assert controller.queue.to_dict() == before
    starts = len(player.starts)
    controller.event(PlayerEvent(player.generation, "error", "Unavailable again", category))
    assert controller.state == "loading"
    assert controller.compatibility_retry
    assert player.options[-1] == {"compatibility": True}
    assert player.starts[-1] == (video(1).url, 42, 720, None)
    assert len(player.starts) == starts + 1
    controller.event(PlayerEvent(player.generation, "time-pos", 0))
    controller.event(PlayerEvent(player.generation, "error", "Alternate failed", category))
    assert controller.state == "error"
    assert len(player.starts) == starts + 1
    assert store.load_queue().to_dict() == before
    assert not store.completed_ids()
    controller.close(); store.close()


@pytest.mark.parametrize("category", ["segments", "format", "forbidden", "missing"])
def test_public_stream_failure_tries_compatibility_once_and_next_item_resets(tmp_path, category):
    store, player, controller = build(tmp_path)
    starts = len(player.starts)
    controller.event(PlayerEvent(player.generation, "error", "Unavailable", category))
    assert controller.state == "loading" and controller.compatibility_retry
    assert player.options[-1] == {"compatibility": True}
    assert player.starts[-1][3] is None
    controller.event(PlayerEvent(player.generation, "error", "Unavailable", category))
    assert controller.state == "error"
    assert len(player.starts) == starts + 1
    store.cookie_path.write_text("synthetic session")
    controller.reload()
    assert not controller.compatibility_retry
    controller.event(PlayerEvent(player.generation, "error", "Missing segment", "segments"))
    assert player.starts[-1][3] is None
    controller.event(PlayerEvent(player.generation, "error", "Unavailable", category))
    assert controller.compatibility_retry
    controller.event(PlayerEvent(player.generation, "loaded"))
    controller.event(PlayerEvent(player.generation, "time-pos", 1.5))
    controller.event(PlayerEvent(player.generation, "finished"))
    assert controller.queue.current.video == video(2)
    assert player.starts[-1][3] == store.cookie_path
    assert not controller.public_retry and not controller.compatibility_retry
    assert player.options[-1] == {}
    controller.close(); store.close()


@pytest.mark.parametrize("category", ["segments", "format", "forbidden", "missing"])
def test_failure_after_pause_preserves_position_without_automatic_restart(tmp_path, category):
    store, player, controller = build(tmp_path)
    store.cookie_path.write_text("synthetic session")
    controller.reload()
    controller.event(PlayerEvent(player.generation, "loaded"))
    controller.event(PlayerEvent(player.generation, "time-pos", 123))
    controller.event(PlayerEvent(player.generation, "pause", True))
    starts = len(player.starts)
    controller.event(PlayerEvent(player.generation, "error", "Unavailable stream", category))
    assert len(player.starts) == starts
    assert controller.state == "error"
    assert controller.queue.current.position == 123
    assert not store.completed_ids()
    controller.close(); store.close()


@pytest.mark.parametrize("category", ["limited", "verification", "account", "network", "unknown"])
def test_other_failures_with_saved_session_do_not_trigger_automatic_retries(tmp_path, category):
    store, player, controller = build(tmp_path)
    store.cookie_path.write_text("synthetic session")
    controller.queue.current.position = 38
    controller.reload()
    before = controller.queue.to_dict()
    starts = len(player.starts)
    controller.event(PlayerEvent(player.generation, "error", "Unavailable", category))
    assert len(player.starts) == starts
    assert controller.state == "error"
    assert controller.queue.to_dict() == before
    assert controller.error_category == category
    controller.close(); store.close()


@pytest.mark.parametrize("full", [False, True])
def test_defer_keeps_item_position_and_order_across_restart_even_when_full(tmp_path, full):
    store, player, controller = build(tmp_path)
    # Duplicate video IDs must still retain separate queue item identities.
    for _ in range(controller.queue.MAX_ITEMS - 1 if full else 1):
        controller.queue.add(video(1))
    controller.event(PlayerEvent(player.generation, "loaded"))
    controller.event(PlayerEvent(player.generation, "time-pos", 95))
    controller.event(PlayerEvent(player.generation, "error", "Unavailable", "missing"))
    failed = controller.queue.current.to_dict()
    upcoming = [item.to_dict() for item in controller.queue.upcoming]
    old_generation = player.generation
    controller.defer_current()
    expected = {"current": upcoming[0], "upcoming": upcoming[1:] + [failed]}
    assert controller.queue.to_dict() == expected == store.load_queue().to_dict()
    assert len(controller.queue.upcoming) <= controller.queue.MAX_ITEMS
    assert controller.state == "loading" and not controller.error
    assert not store.completed_ids()
    for kind in ("finished", "time-pos", "error", "dismissed"):
        controller.event(PlayerEvent(old_generation, kind, 0))
    assert controller.queue.to_dict() == expected
    controller.close(); store.close()
    store = Store(tmp_path)
    controller = PlaybackController(store, player)
    assert controller.queue.to_dict() == expected
    while len(controller.queue.upcoming) > 1:
        controller.queue.remove(controller.queue.upcoming[0].key)
    controller.next()
    assert controller.queue.current.to_dict() == failed
    assert player.starts[-1][1] == 95
    assert not store.completed_ids()
    controller.close(); store.close()


def test_defer_without_current_or_next_is_noop(tmp_path):
    store, player, controller = build(tmp_path)
    controller.queue.upcoming.clear()
    controller.save()
    before = controller.queue.to_dict()
    starts = len(player.starts)
    controller.defer_current()
    assert controller.queue.to_dict() == before == store.load_queue().to_dict()
    controller.remove_current()
    controller.defer_current()
    assert controller.queue.current is None
    assert len(player.starts) == starts
    controller.close(); store.close()
