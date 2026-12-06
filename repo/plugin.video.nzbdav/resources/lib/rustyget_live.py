# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 nzbdav contributors

"""Live in-progress streaming client for Kubernetes ``rustyget-stream``."""

import base64
import http.client
import json
import socket
import threading
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

import xbmc

from resources.lib import nzbget_api, season_pack
from resources.lib.http_util import HTTP_USER_AGENT, redact_text

SETTING_ID = "rustyget_stream_in_progress"
_ALLOWED_SCHEMES = frozenset({"http", "https"})
_STATUS_TIMEOUT = 3.0
_HEAD_TIMEOUT = 1.5
_MAX_STATUS_BYTES = 65536
_BG_POLL_SECONDS = 5.0
_BG_MAX_TICKS = 2880


def _urlopen(req, timeout):
    """Open an http/https request after enforcing the scheme allowlist."""
    scheme = urlsplit(req.full_url).scheme.lower()
    if scheme not in _ALLOWED_SCHEMES:
        raise ValueError("unsupported URL scheme: {!r}".format(scheme))
    # nosemgrep
    return urlopen(req, timeout=timeout)  # nosec B310 — scheme allowlist enforced above


def _response_status(resp):
    status = getattr(resp, "status", None)
    if isinstance(status, int):
        return status
    getcode = getattr(resp, "getcode", None)
    if callable(getcode):
        code = getcode()
        if isinstance(code, int):
            return code
    return None


def live_stream_enabled(ctx):
    """Return True when live in-progress streaming should be probed for ``ctx``."""
    if getattr(ctx, "stock_nzbget", False):
        return False
    try:
        resume_seconds = float(getattr(ctx, "resume_seconds", 0) or 0)
    except (TypeError, ValueError):
        resume_seconds = 0.0
    if resume_seconds > 0.0:
        return False
    from resources.lib import nzbget_resolver

    getter = nzbget_resolver._bind_getter(getattr(ctx, "settings_getter", None))
    value = getter(SETTING_ID, "true")
    return str(value).strip().lower() == "true"


def candidate_stream_bases(nzbget_url):
    """Return ordered candidate ``rustyget-stream`` origin URLs for ``nzbget_url``."""
    base = str(nzbget_url or "").strip().rstrip("/")
    if base.lower().endswith("/jsonrpc"):
        base = base[:-8].rstrip("/")
    parts = urlsplit(base)
    scheme = parts.scheme.lower()
    if scheme not in _ALLOWED_SCHEMES or not parts.netloc:
        return []
    bases = [base]
    hostname = parts.hostname
    if scheme == "http" and hostname and parts.port != 6791:
        host_fmt = "[{}]".format(hostname) if ":" in hostname else hostname
        alt = "http://{}:6791".format(host_fmt)
        if alt not in bases:
            bases.append(alt)
    return bases


def _episode_query(episode_context):
    requested = season_pack.requested_episode(episode_context)
    if not requested:
        return ""
    season, episode = requested
    return urlencode([("season", str(season)), ("episode", str(episode))])


def _resolve_host_ips(hostname):
    """Return resolved IP strings for ``hostname``, or an empty set on failure."""
    if not hostname:
        return set()
    try:
        infos = socket.getaddrinfo(hostname, None)
    except OSError:
        return set()
    return {info[4][0] for info in infos if info and len(info) >= 5 and info[4]}


def _allow_direct_url(working_base, direct_url):
    """Return True when ``direct_url`` targets the same host as ``working_base``."""
    base_parts = urlsplit(working_base or "")
    direct_parts = urlsplit(direct_url or "")
    base_scheme = base_parts.scheme.lower()
    direct_scheme = direct_parts.scheme.lower()
    if direct_scheme not in _ALLOWED_SCHEMES:
        return False
    if base_scheme == "https" and direct_scheme != "https":
        return False
    base_host = (base_parts.hostname or "").lower()
    direct_host = (direct_parts.hostname or "").lower()
    if not base_host or not direct_host:
        return False
    if direct_host == base_host:
        return True
    base_ips = _resolve_host_ips(base_host)
    direct_ips = _resolve_host_ips(direct_host)
    return bool(base_ips and direct_ips and (base_ips & direct_ips))


def _head_ok(url):
    """Return True if ``HEAD url`` identifies a matching video stream response."""
    try:
        req = Request(url, method="HEAD", headers={"User-Agent": HTTP_USER_AGENT})
        with _urlopen(req, timeout=_HEAD_TIMEOUT) as resp:
            if _response_status(resp) != 200:
                return False
            headers = getattr(resp, "headers", None)
            get_header = getattr(headers, "get", None)
            if not callable(get_header):
                return False
            accept_ranges = str(get_header("Accept-Ranges", "") or "").strip().lower()
            content_type = str(get_header("Content-Type", "") or "").strip().lower()
            return accept_ranges == "none" and content_type.startswith("video/")
    except (HTTPError, OSError, ValueError, TypeError, http.client.HTTPException):
        return False


def _fetch_status_json(base, nzbid_int, ep_query, auth_header):
    """Fetch status JSON from one candidate base.

    Returns ``(data_dict, auth_rejected)``.
    """
    status_url = "{}/rustyget-stream/status/{}".format(base.rstrip("/"), nzbid_int)
    if ep_query:
        status_url = "{}?{}".format(status_url, ep_query)
    req = Request(
        status_url,
        headers={"Authorization": auth_header, "User-Agent": HTTP_USER_AGENT},
    )
    try:
        with _urlopen(req, timeout=_STATUS_TIMEOUT) as resp:
            status = _response_status(resp)
            if status is not None and status != 200:
                return None, False
            body = resp.read(_MAX_STATUS_BYTES + 1)
    except HTTPError as exc:
        if exc.code in (401, 403):
            xbmc.log(
                "NeNeTeePee-Stream-Kodi: rustyget-stream auth rejected (HTTP {}) "
                "for {}".format(exc.code, redact_text(status_url)),
                xbmc.LOGWARNING,
            )
            return None, True
        return None, False
    except (OSError, ValueError, TypeError, http.client.HTTPException):
        return None, False

    if len(body) > _MAX_STATUS_BYTES:
        return None, False
    try:
        parsed = json.loads(body.decode("utf-8", errors="replace"))
    except (ValueError, TypeError):
        return None, False
    return (parsed if isinstance(parsed, dict) else None), False


def make_live_probe(ctx):
    """Return a per-resolve ``probe(nzbid) -> stream_url|None`` callable, or None."""
    if not live_stream_enabled(ctx):
        return None
    base_url, user, password, _category = nzbget_api._get_settings(
        getattr(ctx, "settings_getter", None)
    )
    bases = candidate_stream_bases(base_url)
    if not bases or not user or not password:
        return None

    episode_context = getattr(ctx, "episode_context", None)
    if (
        isinstance(episode_context, dict)
        and episode_context.get("type") == "episode"
        and season_pack.requested_episode(episode_context) is None
    ):
        return None

    token = base64.b64encode("{}:{}".format(user, password).encode("utf-8")).decode(
        "ascii"
    )
    auth_header = "Basic " + token
    ep_query = _episode_query(episode_context)
    probe_state = {"working_base": None, "disabled": False}

    def probe(nzbid):
        if probe_state["disabled"]:
            return None
        try:
            nzbid_int = int(nzbid)
        except (TypeError, ValueError):
            return None
        if nzbid_int <= 0:
            return None

        working = probe_state["working_base"]
        targets = [working] if working else bases
        data = None
        for base in targets:
            parsed, auth_rejected = _fetch_status_json(
                base, nzbid_int, ep_query, auth_header
            )
            if auth_rejected:
                probe_state["disabled"] = True
                return None
            if parsed is not None:
                probe_state["working_base"] = base
                data = parsed
                break

        if data is None:
            if probe_state["working_base"] is None:
                probe_state["disabled"] = True
            return None

        if str(data.get("state") or "") != "ready":
            return None
        if data.get("job_finished") is True:
            return None

        working_base = probe_state["working_base"]
        direct_url = str(data.get("direct_url") or "").strip()
        play_path = str(data.get("play_path") or "").strip()
        if (
            direct_url
            and _allow_direct_url(working_base, direct_url)
            and _head_ok(direct_url)
        ):
            chosen = direct_url
        elif play_path.startswith("/"):
            chosen = working_base.rstrip("/") + play_path
        else:
            return None

        from resources.lib import resolver

        busted = resolver._cache_bust_url(chosen)
        xbmc.log(
            "NeNeTeePee-Stream-Kodi: Starting live RustyGet stream {}".format(
                redact_text(busted)
            ),
            xbmc.LOGINFO,
        )
        return busted

    return probe


def _snapshot_completion_spec(pack_context, fallback_category):
    if not isinstance(pack_context, dict):
        return None
    smb_root = str(pack_context.get("smb_root") or "").strip()
    if not smb_root:
        return None
    raw_ep = pack_context.get("episode_context")
    episode_context = dict(raw_ep) if isinstance(raw_ep, dict) else None
    stream_url = str(pack_context.get("stream_url") or "").strip()
    if episode_context is None and not stream_url:
        return None
    return {
        "smb_root": smb_root,
        "category": str(
            pack_context.get("category") or fallback_category or ""
        ).strip(),
        "completed_base": pack_context.get("completed_base"),
        "episode_context": episode_context,
        "stream_url": stream_url,
        "playback_session": str(pack_context.get("playback_session") or "").strip(),
    }


def _requested_live_episode(episode_context):
    if not isinstance(episode_context, dict):
        return True, None
    requested = season_pack.requested_episode(episode_context)
    if requested is None:
        return False, None
    return True, requested


def _resolve_completed_live_video(
    monitor, completed_id, completed_name, dest_dir, spec
):
    """Verify completed video readability, catalog season packs, and return path."""
    import time

    from resources.lib import episode_inventory, nzbget_resolver, season_pack_recording

    smb_folder = nzbget_resolver.nzbget_smb_target(
        spec["smb_root"],
        dest_dir,
        spec["category"],
        spec["completed_base"],
    )
    if not smb_folder:
        return None
    ok_ep, requested = _requested_live_episode(spec["episode_context"])
    if not ok_ep:
        return None

    budget = nzbget_resolver._SMB_RESOLVE_BUDGET
    interval = nzbget_resolver._SMB_LIST_RETRY_INTERVAL
    deadline = time.monotonic() + budget
    last_complete = None
    unreadable_path = None
    while True:
        rows, complete = nzbget_resolver._smb_video_scan_in_tree(smb_folder)
        inventory = episode_inventory.build_video_inventory(rows, requested=requested)
        if complete:
            last_complete = inventory
        selected = inventory.selected_path if complete else None
        if selected is not None:
            if nzbget_resolver._smb_video_is_readable(selected):
                if spec["episode_context"] is not None:
                    season_pack_recording.record_completed_inventory(
                        "nzbget",
                        completed_id,
                        completed_name,
                        dest_dir,
                        spec["episode_context"],
                        inventory,
                    )
                return selected
            unreadable_path = selected
        elif (
            complete
            and unreadable_path is not None
            and all(vf.path != unreadable_path for vf in inventory.files)
        ):
            unreadable_path = None

        if time.monotonic() >= deadline:
            if (
                spec["episode_context"] is not None
                and unreadable_path is None
                and last_complete is not None
            ):
                season_pack_recording.record_completed_inventory(
                    "nzbget",
                    completed_id,
                    completed_name,
                    dest_dir,
                    spec["episode_context"],
                    last_complete,
                )
            return None
        if monitor.waitForAbort(interval):
            return None


def watch_background_completion(  # pylint: disable=too-many-arguments
    nzbid, title, download_identity, dupe, settings_getter=None, pack_context=None
):
    """Record ledger, season-pack catalog, and swap target on completion."""
    from resources.lib import nzbget_resolver, rustyget_live_swap

    url, user, password, category = nzbget_api._get_settings(settings_getter)
    snapshot = {
        "nzbget_url": url,
        "nzbget_username": user,
        "nzbget_password": password,
        "nzbget_category": category,
    }

    def _snap_getter(key, default=""):
        return snapshot.get(key, default)

    pubdate, size = download_identity or (None, None)
    spec = _snapshot_completion_spec(pack_context, category)

    def _record_success(monitor, hist):
        completed_id = hist.get("nzbid", nzbid)
        nzbget_resolver.record_download(title, pubdate, size)
        nzbget_resolver._record_fleet_pubdates(dupe, title, completed_id)
        if spec is None or not hist.get("dest_dir"):
            return
        selected = _resolve_completed_live_video(
            monitor,
            completed_id,
            hist.get("job_name") or title,
            hist["dest_dir"],
            spec,
        )
        if selected and spec["stream_url"]:
            rustyget_live_swap.publish_ready_swap(
                spec["playback_session"],
                spec["stream_url"],
                selected,
            )

    def _watch():
        monitor = xbmc.Monitor()
        try:
            for _ in range(_BG_MAX_TICKS):
                hist = nzbget_api.history_status(nzbid, settings_getter=_snap_getter)
                if hist.get("present"):
                    if hist.get("success"):
                        _record_success(monitor, hist)
                    return
                if monitor.waitForAbort(_BG_POLL_SECONDS):
                    return
        except Exception as exc:  # pylint: disable=broad-except
            xbmc.log(
                "NeNeTeePee-Stream-Kodi: rustyget-stream ledger watcher error: "
                "{}".format(redact_text(str(exc))),
                xbmc.LOGWARNING,
            )

    try:
        thread = threading.Thread(
            target=_watch, name="nzbdav-rustyget-bg-ledger", daemon=True
        )
        thread.start()
        return thread
    except Exception as exc:  # pylint: disable=broad-except
        xbmc.log(
            "NeNeTeePee-Stream-Kodi: failed to start rustyget-stream ledger watcher: "
            "{}".format(exc),
            xbmc.LOGWARNING,
        )
        return None
