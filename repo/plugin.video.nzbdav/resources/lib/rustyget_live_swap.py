# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 nzbdav contributors

"""Hot-swap an active ``rustyget-stream`` playback onto the finished local file."""

import json
import time
from urllib.parse import urlsplit

import xbmc
import xbmcgui

from resources.lib import playback_context, playback_handoff
from resources.lib.http_util import redact_text

LIVE_SWAP_PROPERTY = "nzbdav.live_swap_target"
SWAP_TEARDOWN_GRACE_SECONDS = 10.0
_RUNTIME_ERRORS = (
    AttributeError,
    OSError,
    OverflowError,
    RuntimeError,
    TypeError,
    ValueError,
)
_END_CLAMP_SECONDS = 5.0


def is_rustyget_live_url(url):
    """Return True when ``url`` points at ``rustyget-stream`` live playback."""
    if not isinstance(url, str):
        return False
    lower = url.lower()
    return (
        lower.startswith(("http://", "https://")) and "/rustyget-stream/play/" in lower
    )


def clean_http_url(url):
    """Return ``scheme://netloc/path`` for matching HTTP stream resume keys."""
    parts = urlsplit(str(url or ""))
    if not parts.scheme or not parts.netloc:
        return str(url or "")
    return "{}://{}{}".format(parts.scheme, parts.netloc, parts.path)


def new_player_swap_state():
    """Return per-session mutable live-swap tracking state for NzbdavPlayer."""
    return {
        "paused": False,
        "re_pause": False,
        "teardown_until": 0.0,
        "resume_grace_until": 0.0,
        "had_av_started": False,
        "pending": None,
    }


def consume_swap_teardown(swap_state):
    """Consume one outgoing stop/end callback triggered by a live-to-file swap."""
    now = time.monotonic()
    active = swap_state["teardown_until"] > now
    swap_state["teardown_until"] = 0.0
    return active


def note_playback_resumed(swap_state):
    """Clear pause flags on user resume outside PlayFile's unpause transition."""
    if swap_state["resume_grace_until"] > time.monotonic():
        return
    swap_state["paused"] = False
    swap_state["re_pause"] = False
    pending = swap_state.get("pending")
    if pending is not None and pending[0] == "pause":
        swap_state["pending"] = None


def note_av_started(swap_state):
    """Reset in-flight swap flags on AV start; return whether to re-pause."""
    swap_state["teardown_until"] = 0.0
    swap_state["resume_grace_until"] = 0.0
    swap_state["had_av_started"] = False
    swap_state["paused"] = False
    re_pause = bool(swap_state.get("re_pause"))
    swap_state["re_pause"] = False
    return re_pause


def apply_post_swap_pause(player, xbmc_mod):
    """Restore pause after a pause-triggered swap reopens on the completed file."""
    try:
        if xbmc_mod.getCondVisibility("Player.Paused") is True:
            return
        player.pause()
    except _RUNTIME_ERRORS:
        # Player state or GUI condition may be unavailable right after open.
        pass


def seek_time_to_seconds(raw_time_ms, fallback_seconds=0.0):
    """Convert Kodi ``onPlayBackSeek`` millisecond timestamp to non-negative seconds."""
    try:
        return max(0.0, float(raw_time_ms) / 1000.0)
    except (TypeError, ValueError):
        try:
            return max(0.0, float(fallback_seconds or 0.0))
        except (TypeError, ValueError):
            return 0.0


def current_player_seconds(player, fallback_seconds=0.0):
    """Read current player time in seconds, falling back to ``fallback_seconds``."""
    try:
        if player.isPlaying():
            return max(0.0, float(player.getTime()))
    except _RUNTIME_ERRORS:
        # Player clock unavailable; fall back to last recorded position.
        pass
    try:
        return max(0.0, float(fallback_seconds or 0.0))
    except (TypeError, ValueError):
        return 0.0


def _read_duration_seconds(player, last_duration):
    try:
        total = float(player.getTotalTime())
        if total > 0.0:
            return total
    except _RUNTIME_ERRORS:
        # Total duration unavailable; fall back to cached session duration.
        pass
    try:
        fallback = float(last_duration or 0.0)
        return fallback if fallback > 0.0 else 0.0
    except (TypeError, ValueError):
        return 0.0


def clamp_swap_position(position_seconds, player, last_duration):
    """Keep a swap ``StartOffset`` safely inside known duration."""
    try:
        pos = max(0.0, float(position_seconds))
    except (TypeError, ValueError):
        pos = 0.0
    duration = _read_duration_seconds(player, last_duration)
    if _END_CLAMP_SECONDS < duration <= pos:
        return max(0.0, duration - _END_CLAMP_SECONDS)
    return pos


def clear_ready_swap_if_set(home):
    """Clear ``LIVE_SWAP_PROPERTY`` only when it currently holds a value."""
    if home is None:
        return
    try:
        raw = home.getProperty(LIVE_SWAP_PROPERTY)
        if isinstance(raw, str) and raw:
            home.clearProperty(LIVE_SWAP_PROPERTY)
    except _RUNTIME_ERRORS:
        # Best-effort IPC cleanup; GUI shutdown must not block teardown.
        pass


def clear_swap_for_session(home, session):
    """Clear ``LIVE_SWAP_PROPERTY`` only if it belongs to ``session``."""
    if home is None or not session:
        return
    data = _parse_swap_payload(home)
    if data is not None and str(data.get("session") or "") == str(session):
        clear_ready_swap_if_set(home)


def publish_ready_swap(playback_session, stream_url, target_path, home=None):
    """Advertise a verified completed file for the active live HTTP stream."""
    target = str(target_path or "").strip()
    if not target or not is_rustyget_live_url(stream_url):
        return False
    try:
        win = home if home is not None else xbmcgui.Window(10000)
        session_str = str(playback_session or "")
        if session_str and playback_handoff.session_token(win) != session_str:
            return False
        if (
            win.getProperty("nzbdav.playing") != "true"
            and win.getProperty("nzbdav.active") != "true"
        ):
            return False
        payload = json.dumps(
            {
                "session": session_str,
                "stream_url": stream_url,
                "target_path": target,
            }
        )
        win.setProperty(LIVE_SWAP_PROPERTY, payload)
    except _RUNTIME_ERRORS:
        return False
    xbmc.log(
        "NeNeTeePee-Stream-Kodi: Live swap ready -> {}".format(redact_text(target)),
        xbmc.LOGINFO,
    )
    return True


def _parse_swap_payload(home):
    try:
        raw = home.getProperty(LIVE_SWAP_PROPERTY)
    except _RUNTIME_ERRORS:
        return None
    if not isinstance(raw, str) or not raw:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        clear_ready_swap_if_set(home)
        return None
    if not isinstance(data, dict):
        clear_ready_swap_if_set(home)
        return None
    return data


def read_matching_swap_target(home, playback_session, stream_url):
    """Return the completed file path if ``LIVE_SWAP_PROPERTY`` matches this stream."""
    if home is None or not is_rustyget_live_url(stream_url):
        return None
    data = _parse_swap_payload(home)
    if data is None:
        return None
    saved_session = str(data.get("session") or "")
    if saved_session != str(playback_session or ""):
        try:
            if saved_session and playback_handoff.session_token(home) != saved_session:
                clear_ready_swap_if_set(home)
        except _RUNTIME_ERRORS:
            # GUI window unavailable; keep returning None without clearing.
            pass
        return None
    if data.get("stream_url") != stream_url:
        return None
    target_path = str(data.get("target_path") or "").strip()
    return target_path or None


def _snapshot_locked(player, trigger):
    with player._state_lock:
        if getattr(player._state, "value", "") not in ("monitoring", "error"):
            return None
        if not is_rustyget_live_url(player._stream_url):
            return None
        swap = player._live_swap
        if swap["teardown_until"] > time.monotonic():
            return None
        return {
            "session": player._playback_session,
            "generation": player._session_generation,
            "stream_url": player._stream_url,
            "fallback_pos": player._last_position,
            "last_duration": player._last_duration,
            "re_pause": (trigger == "pause") or bool(swap["paused"]),
        }


def _queue_pending_swap(player, home, snap, trigger, position):
    try:
        still_owner = playback_handoff.session_matches(home, snap["session"])
    except _RUNTIME_ERRORS:
        still_owner = False
    if not still_owner:
        return
    with player._state_lock:
        if (
            player._session_generation == snap["generation"]
            and player._stream_url == snap["stream_url"]
        ):
            player._live_swap["pending"] = (trigger, position)


def _commit_swap_state(player, home, snap, target_path, position):
    with player._state_lock:
        try:
            new_pending = home.getProperty("nzbdav.active") == "true"
        except _RUNTIME_ERRORS:
            new_pending = False
        if (
            new_pending
            or getattr(player._state, "value", "") not in ("monitoring", "error")
            or player._session_generation != snap["generation"]
            or player._stream_url != snap["stream_url"]
            or player._live_swap["teardown_until"] > time.monotonic()
        ):
            return None, None
        rollback = {
            "state": player._state,
            "stream_url": player._stream_url,
            "title": player._title,
            "resume_key": player._resume_key,
            "last_position": player._last_position,
            "retry_count": player._retry_count,
            "av_started": player._av_started,
            "play_time": player._play_time,
            "live_swap": dict(player._live_swap),
        }
        now = time.monotonic()
        swap = player._live_swap
        had_started = bool(swap["had_av_started"]) or bool(player._av_started)
        if getattr(player._state, "value", "") == "error":
            player._state = type(player._state)("monitoring")
        player._stream_url = target_path
        player._title = target_path.rsplit("/", 1)[-1] or target_path
        if player._resume_key == clean_http_url(snap["stream_url"]):
            player._resume_key = target_path
        player._last_position = position
        player._retry_count = 0
        player._av_started = False
        player._play_time = now
        swap["teardown_until"] = now + SWAP_TEARDOWN_GRACE_SECONDS
        swap["resume_grace_until"] = (
            now + SWAP_TEARDOWN_GRACE_SECONDS if snap["re_pause"] else 0.0
        )
        swap["had_av_started"] = had_started
        swap["re_pause"] = snap["re_pause"]
        swap["pending"] = None
        return rollback, dict(player._playback_metadata)


def _restore_swap_state(player, generation, rollback):
    with player._state_lock:
        if player._session_generation != generation:
            return
        player._state = rollback["state"]
        player._stream_url = rollback["stream_url"]
        player._title = rollback["title"]
        player._resume_key = rollback["resume_key"]
        player._last_position = rollback["last_position"]
        player._retry_count = rollback["retry_count"]
        player._av_started = rollback["av_started"]
        player._play_time = rollback["play_time"]
        player._live_swap = dict(rollback["live_swap"])


def _launch_swapped_player(player, gui_mod, target_path, position, metadata, ctx_args):
    home, session = ctx_args
    li = gui_mod.ListItem(path=target_path)
    if position > 0.0:
        li.setProperty("StartOffset", str(position))
    playback_context.prepare_playback(li, metadata, home=home, session_token=session)
    player.play(target_path, li)


def execute_live_swap(player, home, gui_mod, trigger, target_seconds=None):
    """Switch active ``rustyget-stream`` playback onto the finished local file."""
    snap = _snapshot_locked(player, trigger)
    if snap is None:
        return False
    target_path = read_matching_swap_target(home, snap["session"], snap["stream_url"])
    if not target_path:
        return False
    raw_pos = (
        current_player_seconds(player, snap["fallback_pos"])
        if target_seconds is None
        else target_seconds
    )
    position = clamp_swap_position(raw_pos, player, snap["last_duration"])
    with playback_handoff.handoff(
        home=home, expected_session=snap["session"]
    ) as session:
        if session is None:
            _queue_pending_swap(player, home, snap, trigger, position)
            return False
        rollback, metadata = _commit_swap_state(
            player, home, snap, target_path, position
        )
        if rollback is None:
            return False
        try:
            _launch_swapped_player(
                player, gui_mod, target_path, position, metadata, (home, session)
            )
        except _RUNTIME_ERRORS as exc:
            _restore_swap_state(player, snap["generation"], rollback)
            clear_ready_swap_if_set(home)
            xbmc.log(
                "NeNeTeePee-Stream-Kodi: Live swap failed for {}: {}".format(
                    redact_text(target_path), redact_text(str(exc))
                ),
                xbmc.LOGWARNING,
            )
            return False
    clear_ready_swap_if_set(home)
    xbmc.log(
        "NeNeTeePee-Stream-Kodi: Swapped live stream to completed file {} "
        "at {:.1f}s ({})".format(redact_text(target_path), position, trigger),
        xbmc.LOGINFO,
    )
    return True


def check_tick_swap(player, home, gui_mod, xbmc_mod=None):
    """Expire stale swap timers and run any deferred or paused live swap."""
    xbmc_ref = xbmc if xbmc_mod is None else xbmc_mod
    now = time.monotonic()
    with player._state_lock:
        swap = player._live_swap
        if swap["teardown_until"] and swap["teardown_until"] <= now:
            swap["teardown_until"] = 0.0
        if swap["resume_grace_until"] and swap["resume_grace_until"] <= now:
            swap["resume_grace_until"] = 0.0
        stream_url = player._stream_url
        session = player._playback_session
        pending = swap.get("pending")
        paused = bool(swap["paused"])
        if not is_rustyget_live_url(stream_url):
            swap["pending"] = None
            return False
        if pending is not None and pending[0] == "pause" and not paused:
            swap["pending"] = None
            pending = None

    if pending is not None:
        return execute_live_swap(
            player, home, gui_mod, pending[0], target_seconds=pending[1]
        )
    if paused:
        return execute_live_swap(player, home, gui_mod, "pause")
    if read_matching_swap_target(home, session, stream_url):
        try:
            if xbmc_ref.getCondVisibility("Player.Paused") is True:
                with player._state_lock:
                    player._live_swap["paused"] = True
                return execute_live_swap(player, home, gui_mod, "pause")
        except _RUNTIME_ERRORS:
            # GUI condition query failed; leave tick loop unaffected.
            pass
    return False
