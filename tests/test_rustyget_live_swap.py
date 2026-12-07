# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 nzbdav contributors

import json
import sys
from unittest.mock import MagicMock, patch

import pytest
import service as svc
from resources.lib import (
    nzbget_api,
    nzbget_resolver,
    playback_context,
    playback_handoff,
    rustyget_live,
    rustyget_live_swap,
)

pytestmark = pytest.mark.usefixtures("stateful_handoff_windows")

MOVIE = {"mediatype": "movie", "title": "Arrival", "tmdb_id": "329865"}


class _Dialog:
    def __init__(self):
        self.detached = False

    def iscanceled(self):
        return False

    def update(self, percent, message=""):
        del percent, message

    def close(self):
        pass


class _Monitor:  # pylint: disable=too-few-public-methods
    def waitForAbort(self, timeout=0.0):
        assert timeout > 0
        return False


def _rusty_settings():
    values = {
        "playback_backend": "1",
        "nzbget_url": "https://rustyget.example.com",
        "nzbget_username": "admin",
        "nzbget_password": "secret-password",
        "nzbget_smb_root": "/storage/rustyget/",
        "download_timeout": "600",
    }
    return lambda key, default="": values.get(key, default)


@pytest.fixture(name="swap_env")
def _swap_env(monkeypatch):
    properties = {}
    home = MagicMock()
    home.getProperty.side_effect = lambda key: properties.get(key, "")
    home.setProperty.side_effect = properties.__setitem__
    home.clearProperty.side_effect = lambda key: properties.pop(key, "")

    gui = MagicMock()
    gui.Window.return_value = home

    def make_item(path="", **_kwargs):
        item = MagicMock()
        item.props = {}
        item.getPath.return_value = path
        item.setProperty.side_effect = item.props.__setitem__
        return item

    gui.ListItem.side_effect = make_item
    xbmc_mod = MagicMock()
    xbmc_mod.Player.return_value = MagicMock()
    xbmc_mod.Monitor.return_value = _Monitor()
    xbmc_mod.getCondVisibility.return_value = False
    plugin = MagicMock()

    monkeypatch.setattr(nzbget_resolver, "xbmcgui", gui)
    monkeypatch.setattr(nzbget_resolver, "xbmc", xbmc_mod)
    monkeypatch.setattr(nzbget_resolver, "xbmcplugin", plugin)
    monkeypatch.setattr(rustyget_live, "xbmc", xbmc_mod)
    monkeypatch.setattr(rustyget_live_swap, "xbmcgui", gui)
    monkeypatch.setattr(rustyget_live_swap, "xbmc", xbmc_mod)
    monkeypatch.setattr(playback_context, "xbmcgui", gui)
    monkeypatch.setattr(playback_handoff, "xbmcgui", gui)
    monkeypatch.setattr(svc, "xbmcgui", gui)
    monkeypatch.setattr(svc, "_HOME_WINDOW", home)
    return home, properties, gui, xbmc_mod


def _start_live_session(home, gui, xbmc_mod, live_url, *, resume_key="", metadata=None):
    item = gui.ListItem(path=live_url)
    with playback_context.handoff(home=home, play_url=live_url) as session:
        playback_context.prepare_playback(
            item,
            metadata if metadata is not None else {},
            home=home,
            session_token=session,
        )
        nzbget_resolver._arm_playback_monitor(live_url, 0.0, resume_key)
    player = svc.NzbdavPlayer()
    player._check_active()
    with patch("service.xbmc", xbmc_mod):
        player.onAVStarted()
    return player, session


def test_seek_after_success_hot_swaps_movie_to_local_file(swap_env):
    _home, properties, _gui, xbmc_mod = swap_env
    live_url = (
        "https://rustyget.example.com/rustyget-stream/play/71/Arrival.2026.mkv"
        + "?apikey=tok71&nzbdav_play=1"
    )
    spawned = []
    orig_watch = rustyget_live.watch_background_completion

    def capture_watch(*args, **kwargs):
        thread = orig_watch(*args, **kwargs)
        spawned.append(thread)
        return thread

    xbmcvfs = sys.modules["xbmcvfs"]

    def fake_exists(path):
        return path in (
            "/storage/rustyget/Arrival.2026/",
            "/storage/rustyget/Arrival.2026/Sample/",
        )

    def fake_listdir(path):
        if path == "/storage/rustyget/Arrival.2026":
            return ["Sample"], ["Arrival.2026.mkv"]
        return [], ["sample.mkv"]

    def fake_stat(path):
        st = MagicMock()
        st.st_size.return_value = 5000000000 if "Arrival.2026.mkv" in path else 50000000
        return st

    def fake_file(_path):
        handle = MagicMock()
        handle.readBytes.return_value = b"mkvdata"
        return handle

    with patch.object(
        nzbget_api, "completed_base_dir", return_value="/fast/downloads"
    ), patch.object(nzbget_api, "append_nzb", return_value=(71, None)), patch.object(
        nzbget_api,
        "group_status",
        return_value={"present": True, "status": "DOWNLOADING", "percent": 10},
    ), patch.object(
        nzbget_api,
        "history_status",
        return_value={
            "present": True,
            "success": True,
            "status": "SUCCESS/ALL",
            "dest_dir": "/fast/downloads/Arrival.2026",
            "nzbid": 71,
            "job_name": "Arrival.2026",
        },
    ), patch.object(
        xbmcvfs, "exists", side_effect=fake_exists
    ), patch.object(
        xbmcvfs, "listdir", side_effect=fake_listdir
    ), patch.object(
        xbmcvfs, "Stat", side_effect=fake_stat
    ), patch.object(
        xbmcvfs, "File", side_effect=fake_file
    ), patch(
        "resources.lib.nzbget_dialog.open_dialog", return_value=_Dialog()
    ), patch(
        "resources.lib.rustyget_live.make_live_probe",
        return_value=MagicMock(return_value=live_url),
    ), patch(
        "resources.lib.rustyget_live.watch_background_completion",
        side_effect=capture_watch,
    ):
        nzbget_resolver.play_nzbget(
            "https://indexer/get?id=71",
            "Arrival.2026",
            params={"_playback_metadata": dict(MOVIE)},
            settings_getter=_rusty_settings(),
        )

        assert len(spawned) == 1
        spawned[0].join(timeout=3)
        assert not spawned[0].is_alive()

    swap_raw = properties.get(rustyget_live_swap.LIVE_SWAP_PROPERTY)
    assert swap_raw
    swap_payload = json.loads(swap_raw)
    assert (
        swap_payload["target_path"] == "/storage/rustyget/Arrival.2026/Arrival.2026.mkv"
    )
    assert swap_payload["stream_url"] == live_url

    player = svc.NzbdavPlayer()
    player.isPlaying = MagicMock(return_value=True)
    player.getTime = MagicMock(return_value=563.0)
    player.getTotalTime = MagicMock(return_value=7000.0)
    player.pause = MagicMock()
    player.play = MagicMock(side_effect=lambda *_args: player.onPlayBackStopped())

    player._check_active()
    with patch("service.xbmc", xbmc_mod):
        player.onAVStarted()

    player.onPlayBackSeek(743381, 180000)

    player.play.assert_called_once()
    played_path, played_item = player.play.call_args.args
    assert played_path == "/storage/rustyget/Arrival.2026/Arrival.2026.mkv"
    assert played_item.props["StartOffset"] == "743.381"
    played_item.getVideoInfoTag.return_value.setTitle.assert_called_with("Arrival")
    assert player._state == svc.PlaybackState.MONITORING
    assert player._stream_url == "/storage/rustyget/Arrival.2026/Arrival.2026.mkv"
    assert player._resume_key == "/storage/rustyget/Arrival.2026/Arrival.2026.mkv"
    assert properties["nzbdav.playing"] == "true"
    assert rustyget_live_swap.LIVE_SWAP_PROPERTY not in properties
    assert json.loads(properties["TMDbHelper.PlayerInfoString"])["tmdb_id"] == "329865"

    # Before onAVStarted, 0.0 from getTime must not clobber 743.381
    player.getTime.return_value = 0.0
    player.tick()
    assert player._last_position == 743.381

    with patch("service.xbmc", xbmc_mod):
        player.onAVStarted()
    player.pause.assert_not_called()

    player.getTime.return_value = 900.0
    player.tick()
    assert player._last_position == 900.0

    with patch("service.resume_store.save_resume") as save_resume:
        player.onPlayBackStopped()

    assert player._state == svc.PlaybackState.IDLE
    save_resume.assert_called_once_with(
        "/storage/rustyget/Arrival.2026/Arrival.2026.mkv",
        900.0,
        duration=7000.0,
    )


def test_pause_after_success_hot_swaps_and_preserves_pause_across_playfile_resumed(
    swap_env,
):
    home, _properties, gui, xbmc_mod = swap_env
    live_url = (
        "https://rustyget.example.com/rustyget-stream/play/72/Film.mkv"
        + "?apikey=tok72&nzbdav_play=2"
    )
    target = "/storage/rustyget/Film/Film.mkv"
    player, session = _start_live_session(
        home,
        gui,
        xbmc_mod,
        live_url,
        resume_key="tmdb:movie:329865",
        metadata=MOVIE,
    )

    assert rustyget_live_swap.publish_ready_swap(session, live_url, target) is True

    player.isPlaying = MagicMock(return_value=True)
    player.getTime = MagicMock(return_value=412.5)
    player.getTotalTime = MagicMock(return_value=5000.0)
    player.pause = MagicMock()

    def fake_play(_path, _item):
        # Simulate PlayFile(bRestart=false): SetPlaySpeed(1) + CloseFile()
        player.onPlayBackResumed()
        player.onPlayBackStopped()

    player.play = MagicMock(side_effect=fake_play)

    player.onPlayBackPaused()

    player.play.assert_called_once()
    assert player.play.call_args.args[0] == target
    assert player.play.call_args.args[1].props["StartOffset"] == "412.5"
    assert player._state == svc.PlaybackState.MONITORING
    assert player._resume_key == "tmdb:movie:329865"

    # Re-pause must trigger once onAVStarted fires when Player.Paused is False
    xbmc_mod.getCondVisibility.return_value = False
    with patch("service.xbmc", xbmc_mod):
        player.onAVStarted()
    player.pause.assert_called_once()

    # Subsequent user pause/resume on the local file does not re-trigger swap
    player.onPlayBackPaused()
    player.onPlayBackResumed()
    assert player.play.call_count == 1

    # Real user stop saves under original release resume_key
    with patch("service.resume_store.save_resume") as save_resume:
        player.onPlayBackStopped()
    save_resume.assert_called_once_with("tmdb:movie:329865", 412.5, duration=5000.0)


def test_pause_before_success_swaps_on_tick_once_completed_file_ready(swap_env):
    home, _properties, gui, xbmc_mod = swap_env
    live_url = (
        "https://rustyget.example.com/rustyget-stream/play/73/Film.mkv"
        + "?apikey=tok73&nzbdav_play=3"
    )
    target = "/storage/rustyget/Film/Film.mkv"
    player, session = _start_live_session(home, gui, xbmc_mod, live_url)

    player.isPlaying = MagicMock(return_value=True)
    player.getTime = MagicMock(return_value=325.0)
    player.getTotalTime = MagicMock(return_value=4000.0)
    player.play = MagicMock()
    player.pause = MagicMock()

    # Pause while still downloading -> no swap target yet
    player.onPlayBackPaused()
    player.play.assert_not_called()

    # Download completes and publishes swap target while player remains paused
    assert rustyget_live_swap.publish_ready_swap(session, live_url, target) is True
    with patch("service.xbmc", xbmc_mod):
        player.tick()

    player.play.assert_called_once()
    assert player.play.call_args.args[0] == target
    assert player.play.call_args.args[1].props["StartOffset"] == "325.0"

    xbmc_mod.getCondVisibility.return_value = False
    with patch("service.xbmc", xbmc_mod):
        player.onAVStarted()
    player.pause.assert_called_once()


def test_user_resumed_before_success_cancels_deferred_pause_swap(swap_env):
    home, _properties, gui, xbmc_mod = swap_env
    live_url = (
        "https://rustyget.example.com/rustyget-stream/play/74/Film.mkv"
        + "?apikey=tok74&nzbdav_play=4"
    )
    player, session = _start_live_session(home, gui, xbmc_mod, live_url)

    player.isPlaying = MagicMock(return_value=True)
    player.getTime = MagicMock(return_value=120.0)
    player.play = MagicMock()

    player.onPlayBackPaused()
    player.onPlayBackResumed()
    assert (
        rustyget_live_swap.publish_ready_swap(
            session, live_url, "/storage/rustyget/Film/Film.mkv"
        )
        is True
    )
    with patch("service.xbmc", xbmc_mod):
        player.tick()

    player.play.assert_not_called()


def test_seek_before_success_preserves_seconds_not_raw_milliseconds(swap_env):
    home, _properties, gui, xbmc_mod = swap_env
    live_url = (
        "https://rustyget.example.com/rustyget-stream/play/75/Film.mkv"
        + "?apikey=tok75&nzbdav_play=5"
    )
    player, _session = _start_live_session(home, gui, xbmc_mod, live_url)

    player.isPlaying = MagicMock(return_value=True)
    player.getTime = MagicMock(return_value=600.0)
    player.getTotalTime = MagicMock(return_value=7000.0)
    player.play = MagicMock()

    player.onPlayBackSeek(1210094, 600000)

    player.play.assert_not_called()
    assert player._last_position == 600.0


def test_chapter_seek_and_overshoot_seek_clamp_swap_offset(swap_env):
    home, _properties, gui, xbmc_mod = swap_env
    live_url = (
        "https://rustyget.example.com/rustyget-stream/play/76/Film.mkv"
        + "?apikey=tok76&nzbdav_play=6"
    )
    target = "/storage/rustyget/Film/Film.mkv"
    player, session = _start_live_session(home, gui, xbmc_mod, live_url)

    player.isPlaying = MagicMock(return_value=True)
    player.getTime = MagicMock(return_value=840.0)
    player.getTotalTime = MagicMock(return_value=3600.0)
    player.play = MagicMock()

    assert rustyget_live_swap.publish_ready_swap(session, live_url, target) is True
    # Overshoot seek (3700s vs 3600s duration) clamps to 3595.0
    player.onPlayBackSeek(3700000, 300000)
    assert player.play.call_args.args[1].props["StartOffset"] == "3595.0"

    # Re-arm live state to exercise chapter seek path
    player._stream_url = live_url
    player._live_swap = rustyget_live_swap.new_player_swap_state()
    assert rustyget_live_swap.publish_ready_swap(session, live_url, target) is True
    player.onPlayBackSeekChapter(3)
    assert player.play.call_count == 2
    assert player.play.call_args.args[0] == target
    assert player.play.call_args.args[1].props["StartOffset"] == "840.0"


def test_swap_rejects_stale_session_and_stopped_session(swap_env):
    home, properties, gui, xbmc_mod = swap_env
    live_url = (
        "https://rustyget.example.com/rustyget-stream/play/77/Film.mkv"
        + "?apikey=tok77&nzbdav_play=7"
    )
    target = "/storage/rustyget/Film/Film.mkv"
    player, session = _start_live_session(home, gui, xbmc_mod, live_url)

    # Wrong session cannot publish
    assert (
        rustyget_live_swap.publish_ready_swap("other-session", live_url, target)
        is False
    )
    assert rustyget_live_swap.LIVE_SWAP_PROPERTY not in properties

    # Stale swap payload for another session is ignored and cleaned up
    properties[rustyget_live_swap.LIVE_SWAP_PROPERTY] = json.dumps(
        {"session": "old-session", "stream_url": live_url, "target_path": target}
    )
    player.play = MagicMock()
    player.onPlayBackSeek(500000, 100000)
    player.play.assert_not_called()
    assert rustyget_live_swap.LIVE_SWAP_PROPERTY not in properties

    # Stopped session blocks late publish
    player.onPlayBackStopped()
    assert "nzbdav.playing" not in properties
    assert rustyget_live_swap.publish_ready_swap(session, live_url, target) is False


def test_swap_retries_after_handoff_lock_contention_and_rolls_back_on_play_error(
    swap_env, monkeypatch
):
    home, properties, gui, xbmc_mod = swap_env
    live_url = (
        "https://rustyget.example.com/rustyget-stream/play/78/Film.mkv"
        + "?apikey=tok78&nzbdav_play=8"
    )
    target = "/storage/rustyget/Film/Film.mkv"
    player, session = _start_live_session(home, gui, xbmc_mod, live_url, metadata=MOVIE)

    assert rustyget_live_swap.publish_ready_swap(session, live_url, target) is True
    player.isPlaying = MagicMock(return_value=True)
    player.getTime = MagicMock(return_value=200.0)
    player.getTotalTime = MagicMock(return_value=3600.0)
    player.play = MagicMock()

    # Hold snapshot lock so handoff yields None during seek -> deferred to next tick
    with playback_handoff.snapshot_guard(wait=True) as locked:
        assert locked is True
        player.onPlayBackSeek(900000, 700000)
    player.play.assert_not_called()
    assert player._live_swap["pending"] == ("seek", 900.0)

    # Next tick succeeds cleanly
    with patch("service.xbmc", xbmc_mod):
        player.tick()
    player.play.assert_called_once()
    assert player.play.call_args.args[1].props["StartOffset"] == "900.0"

    # Now test rollback if player.play raises RuntimeError
    player._stream_url = live_url
    player._last_position = 250.0
    player.getTime.return_value = 250.0
    player._av_started = True
    player._live_swap = rustyget_live_swap.new_player_swap_state()
    assert rustyget_live_swap.publish_ready_swap(session, live_url, target) is True
    player.play = MagicMock(side_effect=RuntimeError("player busy"))

    player.onPlayBackSeek(1100000, 850000)
    assert player._stream_url == live_url
    assert player._last_position == 250.0
    assert json.loads(properties["TMDbHelper.PlayerInfoString"])["tmdb_id"] == "329865"
    assert rustyget_live_swap.LIVE_SWAP_PROPERTY not in properties
    monkeypatch.undo()


def test_seek_after_success_hot_swaps_season_pack_episode(swap_env, tmp_path):
    from resources.lib import season_pack

    home, properties, _gui, xbmc_mod = swap_env
    live_url = (
        "https://rustyget.example.com/rustyget-stream/play/79/Show.S01E02.mkv"
        + "?apikey=tok79&season=1&episode=2&nzbdav_play=9"
    )
    spawned = []
    orig_watch = rustyget_live.watch_background_completion

    def capture_watch(*args, **kwargs):
        thread = orig_watch(*args, **kwargs)
        spawned.append(thread)
        return thread

    xbmcvfs = sys.modules["xbmcvfs"]

    def fake_stat(path):
        del path
        st = MagicMock()
        st.st_size.return_value = 3000000000
        return st

    def fake_file(_path):
        handle = MagicMock()
        handle.readBytes.return_value = b"mkvdata"
        return handle

    with patch.object(
        season_pack, "_catalog_dir", return_value=str(tmp_path)
    ), patch.object(
        nzbget_api, "completed_base_dir", return_value="/fast/downloads"
    ), patch.object(
        nzbget_api, "append_nzb", return_value=(79, None)
    ), patch.object(
        nzbget_api,
        "group_status",
        return_value={"present": True, "status": "DOWNLOADING", "percent": 15},
    ), patch.object(
        nzbget_api,
        "history_status",
        return_value={
            "present": True,
            "success": True,
            "status": "SUCCESS/ALL",
            "dest_dir": "/fast/downloads/Show.S01",
            "nzbid": 79,
            "job_name": "Show.S01",
        },
    ), patch.object(
        xbmcvfs, "exists", side_effect=lambda p: p == "/storage/rustyget/Show.S01/"
    ), patch.object(
        xbmcvfs,
        "listdir",
        side_effect=lambda p: (
            ([], ["Show.S01E01.mkv", "Show.S01E02.mkv"])
            if p == "/storage/rustyget/Show.S01"
            else ([], [])
        ),
    ), patch.object(
        xbmcvfs, "Stat", side_effect=fake_stat
    ), patch.object(
        xbmcvfs, "File", side_effect=fake_file
    ), patch(
        "resources.lib.nzbget_dialog.open_dialog", return_value=_Dialog()
    ), patch(
        "resources.lib.rustyget_live.make_live_probe",
        return_value=MagicMock(return_value=live_url),
    ), patch(
        "resources.lib.rustyget_live.watch_background_completion",
        side_effect=capture_watch,
    ):
        nzbget_resolver.resolve_and_play_nzbget(
            7,
            {
                "nzburl": "https://indexer/get?id=79",
                "title": "Show.S01",
                "_episode_context": {
                    "type": "episode",
                    "title": "Show",
                    "tvdb": "55555",
                    "season": 1,
                    "episode": 2,
                },
            },
            settings_getter=_rusty_settings(),
        )
        assert len(spawned) == 1
        spawned[0].join(timeout=3)
        assert not spawned[0].is_alive()

    payload = json.loads(properties[rustyget_live_swap.LIVE_SWAP_PROPERTY])
    assert payload["target_path"] == "/storage/rustyget/Show.S01/Show.S01E02.mkv"

    player = svc.NzbdavPlayer()
    player.isPlaying = MagicMock(return_value=True)
    player.getTime = MagicMock(return_value=150.0)
    player.getTotalTime = MagicMock(return_value=3000.0)
    player.play = MagicMock()
    player._check_active()
    with patch("service.xbmc", xbmc_mod):
        player.onAVStarted()

    player.onPlayBackSeek(450000, 300000)
    player.play.assert_called_once()
    assert player.play.call_args.args[0] == "/storage/rustyget/Show.S01/Show.S01E02.mkv"
    assert player.play.call_args.args[1].props["StartOffset"] == "450.0"


def test_swap_resets_error_state_and_retired_session_cleans_property(swap_env):
    home, properties, gui, xbmc_mod = swap_env
    live_url = (
        "https://rustyget.example.com/rustyget-stream/play/80/Film.mkv"
        + "?apikey=tok80&nzbdav_play=10"
    )
    target = "/storage/rustyget/Film/Film.mkv"
    player, session = _start_live_session(home, gui, xbmc_mod, live_url)

    player.isPlaying = MagicMock(return_value=True)
    player.getTime = MagicMock(return_value=300.0)
    player.getTotalTime = MagicMock(return_value=3600.0)
    player.play = MagicMock()

    # Retired session cleans up any armed swap property
    assert rustyget_live_swap.publish_ready_swap(session, live_url, target) is True
    assert rustyget_live_swap.LIVE_SWAP_PROPERTY in properties
    with playback_context.handoff(
        home=home, monitored=False, play_url="https://other/stream"
    ) as new_sess:
        playback_context.prepare_playback(
            gui.ListItem(path="https://other/stream"),
            {},
            home=home,
            session_token=new_sess,
        )
    player._retire_replaced_session()
    assert rustyget_live_swap.LIVE_SWAP_PROPERTY not in properties

    # Swapping while in ERROR state transitions back to MONITORING
    player2, session2 = _start_live_session(home, gui, xbmc_mod, live_url)
    player2.isPlaying = MagicMock(return_value=True)
    player2.getTime = MagicMock(return_value=300.0)
    player2.getTotalTime = MagicMock(return_value=3600.0)
    player2._state = svc.PlaybackState.ERROR
    player2.play = MagicMock(side_effect=RuntimeError("boom"))
    assert rustyget_live_swap.publish_ready_swap(session2, live_url, target) is True
    player2.onPlayBackSeek(600000, 300000)
    assert player2._state == svc.PlaybackState.ERROR

    player2.play = MagicMock()
    assert rustyget_live_swap.publish_ready_swap(session2, live_url, target) is True
    player2.onPlayBackSeek(600000, 300000)
    assert player2._state == svc.PlaybackState.MONITORING
