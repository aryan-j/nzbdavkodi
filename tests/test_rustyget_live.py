# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 nzbdav contributors

import base64
import io
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

import pytest
from resources.lib import (
    i18n,
    nzbget_api,
    nzbget_resolver,
    rustyget_live,
    season_pack,
)

pytestmark = pytest.mark.usefixtures("stateful_handoff_windows")


def _settings(values):
    return lambda key, default="": values.get(key, default)


def _rusty_settings(**overrides):
    values = {
        "playback_backend": "1",
        "nzbget_url": "https://rustyget.example.com",
        "nzbget_username": "admin",
        "nzbget_password": "secret-password",
        "nzbget_smb_root": "/storage/rustyget/",
        "download_timeout": "600",
    }
    values.update(overrides)
    return _settings(values)


class _FakeResp:
    def __init__(self, status=200, body=b"", headers=None):
        self.status = status
        self._body = body
        self.headers = (
            {"Accept-Ranges": "none", "Content-Type": "video/x-matroska"}
            if headers is None
            else headers
        )

    def getcode(self):
        return self.status

    def read(self, n=-1):
        if n is None or n < 0:
            return self._body
        return self._body[:n]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        del exc
        return False


class _Dialog:
    def __init__(self, canceled=False, detached=False):
        self.canceled = canceled
        self.detached = detached
        self.updates = []

    def iscanceled(self):
        return self.canceled

    def update(self, percent, message=""):
        self.updates.append((percent, message))

    def close(self):
        pass


class _Monitor:  # pylint: disable=too-few-public-methods
    def __init__(self, aborts_after=999):
        self.calls = 0
        self.aborts_after = aborts_after

    def waitForAbort(self, timeout=0.0):
        assert timeout > 0
        self.calls += 1
        return self.calls >= self.aborts_after


def test_settings_and_i18n_for_rustyget_stream_in_progress():
    repo_root = Path(__file__).resolve().parents[1]
    settings_path = repo_root / "repo/plugin.video.nzbdav/resources/settings.xml"
    tree = ET.parse(str(settings_path))
    setting = None
    for child in tree.getroot().iter("setting"):
        if child.get("id") == "rustyget_stream_in_progress":
            setting = child
            break
    assert setting is not None
    assert setting.get("type") == "boolean"
    assert setting.get("label") == "30809"
    assert setting.get("help") == "30810"
    assert setting.findtext("default") == "true"
    dep = setting.find("./dependencies/dependency")
    assert dep is not None
    assert dep.get("type") == "visible"
    assert dep.get("setting") == "playback_backend"
    assert dep.get("operator") is None
    assert dep.text == "1"

    po_path = (
        repo_root
        / "repo/plugin.video.nzbdav/resources/language"
        / "resource.language.en_gb/strings.po"
    )
    po_text = po_path.read_text(encoding="utf-8")
    assert 'msgctxt "#30809"' in po_text
    assert 'msgctxt "#30810"' in po_text
    with patch.object(i18n, "addon", return_value=None):
        assert i18n.string(30809) == "Stream while downloading"
        assert "rustyget-stream" in i18n.string(30810)


def test_live_stream_enabled_gates():
    ctx_ok = SimpleNamespace(
        stock_nzbget=False, resume_seconds=0.0, settings_getter=_rusty_settings()
    )
    assert rustyget_live.live_stream_enabled(ctx_ok) is True

    ctx_stock = SimpleNamespace(
        stock_nzbget=True, resume_seconds=0.0, settings_getter=_rusty_settings()
    )
    assert rustyget_live.live_stream_enabled(ctx_stock) is False

    ctx_off = SimpleNamespace(
        stock_nzbget=False,
        resume_seconds=0.0,
        settings_getter=_rusty_settings(rustyget_stream_in_progress="false"),
    )
    assert rustyget_live.live_stream_enabled(ctx_off) is False

    ctx_resume = SimpleNamespace(
        stock_nzbget=False, resume_seconds=45.0, settings_getter=_rusty_settings()
    )
    assert rustyget_live.live_stream_enabled(ctx_resume) is False

    ctx_missing_creds = SimpleNamespace(
        stock_nzbget=False,
        resume_seconds=0.0,
        settings_getter=_rusty_settings(nzbget_password=""),
    )
    assert rustyget_live.make_live_probe(ctx_missing_creds) is None

    ctx_unnumbered = SimpleNamespace(
        stock_nzbget=False,
        resume_seconds=0.0,
        episode_context={"type": "episode", "title": "Daily"},
        settings_getter=_rusty_settings(),
    )
    assert rustyget_live.make_live_probe(ctx_unnumbered) is None


def test_candidate_stream_bases():
    bases_https = rustyget_live.candidate_stream_bases("https://rustyget.example.com")
    assert bases_https == ["https://rustyget.example.com"]
    assert rustyget_live.candidate_stream_bases(
        "https://rustyget.example.com/jsonrpc/"
    ) == ["https://rustyget.example.com"]
    assert rustyget_live.candidate_stream_bases("http://192.0.2.10:6790") == [
        "http://192.0.2.10:6790",
        "http://192.0.2.10:6791",
    ]
    assert rustyget_live.candidate_stream_bases("http://192.0.2.10:6791") == [
        "http://192.0.2.10:6791"
    ]
    assert rustyget_live.candidate_stream_bases("http://[::1]:6790") == [
        "http://[::1]:6790",
        "http://[::1]:6791",
    ]
    assert not rustyget_live.candidate_stream_bases("file:///etc/passwd")
    assert not rustyget_live.candidate_stream_bases("")


def test_make_live_probe_buffering_then_ready_prefers_direct_url(monkeypatch):
    ctx = SimpleNamespace(
        stock_nzbget=False,
        resume_seconds=0.0,
        episode_context=None,
        settings_getter=_rusty_settings(nzbget_url="http://192.0.2.10:6790"),
    )
    calls = []
    responses = [
        {"state": "buffering", "nzbid": 42, "reason": "below_min_head"},
        {
            "state": "ready",
            "nzbid": 42,
            "play_path": "/rustyget-stream/play/42/Movie.mkv?apikey=tok123",
            "direct_url": (
                "http://192.0.2.10:6791/rustyget-stream/play/42/Movie.mkv?apikey=tok123"
            ),
        },
    ]

    def fake_urlopen(req, timeout=0):
        calls.append((req.get_method(), req.full_url, dict(req.headers), timeout))
        if req.get_method() == "HEAD":
            assert req.full_url.startswith("http://192.0.2.10:6791/rustyget-stream/")
            return _FakeResp(status=200)
        payload = responses.pop(0)
        return _FakeResp(status=200, body=json.dumps(payload).encode("utf-8"))

    monkeypatch.setattr(rustyget_live, "_urlopen", fake_urlopen)
    probe = rustyget_live.make_live_probe(ctx)
    assert callable(probe)

    assert probe(42) is None
    with patch.object(rustyget_live.xbmc, "log") as log_mock:
        url = probe(42)
    assert url is not None
    assert url.startswith(
        "http://192.0.2.10:6791/rustyget-stream/play/42/Movie.mkv"
        + "?apikey=tok123&nzbdav_play="
    )
    assert len(calls) == 3
    expected_auth = "Basic " + base64.b64encode(b"admin:secret-password").decode(
        "ascii"
    )
    assert calls[0][2]["Authorization"] == expected_auth
    logged_text = " ".join(str(c.args[0]) for c in log_mock.call_args_list)
    assert "tok123" not in logged_text
    assert "apikey=REDACTED" in logged_text


def test_make_live_probe_https_rejects_plaintext_direct_url(monkeypatch):
    ctx = SimpleNamespace(
        stock_nzbget=False,
        resume_seconds=0.0,
        episode_context=None,
        settings_getter=_rusty_settings(),
    )
    seen = []

    def fake_urlopen(req, timeout=0):
        del timeout
        seen.append((req.get_method(), req.full_url))
        assert req.get_method() == "GET"
        play_path = "/rustyget-stream/play/42/Movie.mkv?apikey=tok123"
        return _FakeResp(
            status=200,
            body=json.dumps(
                {
                    "state": "ready",
                    "nzbid": 42,
                    "play_path": play_path,
                    "direct_url": "http://192.0.2.10:6791" + play_path,
                }
            ).encode("utf-8"),
        )

    def fake_resolve(hostname):
        del hostname
        return {"192.0.2.10"}

    monkeypatch.setattr(rustyget_live, "_urlopen", fake_urlopen)
    monkeypatch.setattr(rustyget_live, "_resolve_host_ips", fake_resolve)
    probe = rustyget_live.make_live_probe(ctx)
    url = probe(42)
    assert seen == [("GET", "https://rustyget.example.com/rustyget-stream/status/42")]
    assert url.startswith(
        "https://rustyget.example.com/rustyget-stream/play/42/Movie.mkv"
        + "?apikey=tok123&nzbdav_play="
    )


def test_make_live_probe_rejects_cross_host_direct_url(monkeypatch):
    ctx = SimpleNamespace(
        stock_nzbget=False,
        resume_seconds=0.0,
        episode_context=None,
        settings_getter=_rusty_settings(),
    )
    seen = []

    def fake_urlopen(req, timeout=0):
        del timeout
        seen.append((req.get_method(), req.full_url))
        assert req.get_method() == "GET"
        play_path = "/rustyget-stream/play/42/Movie.mkv?apikey=tok123"
        return _FakeResp(
            status=200,
            body=json.dumps(
                {
                    "state": "ready",
                    "nzbid": 42,
                    "play_path": play_path,
                    "direct_url": "https://192.0.2.10:6791" + play_path,
                }
            ).encode("utf-8"),
        )

    def fake_resolve(hostname):
        return {"203.0.113.5"} if hostname == "rustyget.example.com" else {hostname}

    monkeypatch.setattr(rustyget_live, "_urlopen", fake_urlopen)
    monkeypatch.setattr(rustyget_live, "_resolve_host_ips", fake_resolve)
    probe = rustyget_live.make_live_probe(ctx)
    url = probe(42)
    assert seen == [("GET", "https://rustyget.example.com/rustyget-stream/status/42")]
    assert url.startswith(
        "https://rustyget.example.com/rustyget-stream/play/42/Movie.mkv"
        + "?apikey=tok123&nzbdav_play="
    )


def test_make_live_probe_ignores_non_stream_head_response(monkeypatch):
    ctx = SimpleNamespace(
        stock_nzbget=False,
        resume_seconds=0.0,
        episode_context=None,
        settings_getter=_rusty_settings(),
    )

    def fake_urlopen(req, timeout=0):
        del timeout
        if req.get_method() == "HEAD":
            return _FakeResp(
                status=200,
                headers={"Content-Type": "text/html", "Accept-Ranges": "bytes"},
            )
        play_path = "/rustyget-stream/play/42/Movie.mkv?apikey=tok123"
        return _FakeResp(
            status=200,
            body=json.dumps(
                {
                    "state": "ready",
                    "nzbid": 42,
                    "play_path": play_path,
                    "direct_url": "https://rustyget.example.com" + play_path,
                }
            ).encode("utf-8"),
        )

    monkeypatch.setattr(rustyget_live, "_urlopen", fake_urlopen)
    probe = rustyget_live.make_live_probe(ctx)
    url = probe(42)
    assert url.startswith(
        "https://rustyget.example.com/rustyget-stream/play/42/Movie.mkv"
        + "?apikey=tok123&nzbdav_play="
    )


def test_make_live_probe_returns_none_when_job_finished(monkeypatch):
    ctx = SimpleNamespace(
        stock_nzbget=False,
        resume_seconds=0.0,
        episode_context=None,
        settings_getter=_rusty_settings(),
    )

    def fake_urlopen(req, timeout=0):
        del req, timeout
        return _FakeResp(
            status=200,
            body=json.dumps(
                {
                    "state": "ready",
                    "nzbid": 42,
                    "job_finished": True,
                    "play_path": "/rustyget-stream/play/42/Movie.mkv?apikey=tok123",
                }
            ).encode("utf-8"),
        )

    monkeypatch.setattr(rustyget_live, "_urlopen", fake_urlopen)
    probe = rustyget_live.make_live_probe(ctx)
    assert probe(42) is None


def test_make_live_probe_falls_back_to_play_path_when_head_fails(monkeypatch):
    ctx = SimpleNamespace(
        stock_nzbget=False,
        resume_seconds=0.0,
        episode_context={"type": "episode", "season": 1, "episode": 2},
        settings_getter=_rusty_settings(),
    )
    seen_urls = []

    def fake_urlopen(req, timeout=0):
        del timeout
        seen_urls.append((req.get_method(), req.full_url))
        if req.get_method() == "HEAD":
            raise OSError("LAN direct port blocked")
        play_path = (
            "/rustyget-stream/play/42/Show.S01E02.mkv"
            + "?apikey=tok1&season=1&episode=2"
        )
        return _FakeResp(
            status=200,
            body=json.dumps(
                {
                    "state": "ready",
                    "nzbid": 42,
                    "play_path": play_path,
                    "direct_url": "https://192.0.2.10:6791" + play_path,
                }
            ).encode("utf-8"),
        )

    def fake_resolve(hostname):
        del hostname
        return {"192.0.2.10"}

    monkeypatch.setattr(rustyget_live, "_urlopen", fake_urlopen)
    monkeypatch.setattr(rustyget_live, "_resolve_host_ips", fake_resolve)
    probe = rustyget_live.make_live_probe(ctx)
    url = probe(42)
    assert seen_urls[0] == (
        "GET",
        "https://rustyget.example.com/rustyget-stream/status/42?season=1&episode=2",
    )
    assert url.startswith(
        "https://rustyget.example.com/rustyget-stream/play/42/"
        "Show.S01E02.mkv?apikey=tok1&season=1&episode=2&nzbdav_play="
    )


def test_make_live_probe_discovers_port_6791_and_caches_working_base(monkeypatch):
    ctx = SimpleNamespace(
        stock_nzbget=False,
        resume_seconds=0.0,
        episode_context=None,
        settings_getter=_rusty_settings(nzbget_url="http://192.0.2.10:6790"),
    )
    visited = []

    def fake_urlopen(req, timeout=0):
        del timeout
        visited.append((req.get_method(), req.full_url))
        if ":6790/" in req.full_url:
            raise HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b""))
        return _FakeResp(
            status=200,
            body=json.dumps({"state": "buffering", "nzbid": 42}).encode("utf-8"),
        )

    monkeypatch.setattr(rustyget_live, "_urlopen", fake_urlopen)
    probe = rustyget_live.make_live_probe(ctx)
    assert probe(42) is None
    assert probe(42) is None
    assert visited == [
        ("GET", "http://192.0.2.10:6790/rustyget-stream/status/42"),
        ("GET", "http://192.0.2.10:6791/rustyget-stream/status/42"),
        ("GET", "http://192.0.2.10:6791/rustyget-stream/status/42"),
    ]


@pytest.mark.parametrize(
    "base_url,code,expected_attempts",
    [
        ("https://rustyget.example.com", 401, 1),
        ("https://rustyget.example.com", 404, 1),
        ("http://192.0.2.10:6790", 401, 1),
        ("http://192.0.2.10:6790", 404, 2),
    ],
)
def test_make_live_probe_disables_after_401_or_all_404(
    monkeypatch, base_url, code, expected_attempts
):
    ctx = SimpleNamespace(
        stock_nzbget=False,
        resume_seconds=0.0,
        episode_context=None,
        settings_getter=_rusty_settings(nzbget_url=base_url),
    )
    calls = []

    def fake_urlopen(req, timeout=0):
        del timeout
        calls.append(req.full_url)
        raise HTTPError(req.full_url, code, "Error", {}, io.BytesIO(b""))

    monkeypatch.setattr(rustyget_live, "_urlopen", fake_urlopen)
    probe = rustyget_live.make_live_probe(ctx)
    assert probe(42) is None
    assert len(calls) == expected_attempts
    if base_url.startswith("https://"):
        assert all(u.startswith("https://") for u in calls)
    assert probe(42) is None
    assert len(calls) == expected_attempts


def test_resolve_and_play_nzbget_streams_live_on_ready():
    dialog = _Dialog()
    live_url = (
        "http://192.0.2.10:6791/rustyget-stream/play/41/Film.mkv"
        + "?apikey=secret123&nzbdav_play=1"
    )
    probe_fn = MagicMock(return_value=live_url)
    fake_li = MagicMock()
    with patch.object(
        nzbget_api, "completed_base_dir", return_value="/fast/downloads"
    ), patch.object(nzbget_api, "append_nzb", return_value=(41, None)), patch.object(
        nzbget_api,
        "group_status",
        return_value={"present": True, "status": "DOWNLOADING", "percent": 5},
    ), patch(
        "resources.lib.nzbget_dialog.open_dialog", return_value=dialog
    ), patch(
        "resources.lib.rustyget_live.make_live_probe", return_value=probe_fn
    ), patch(
        "resources.lib.rustyget_live.watch_background_completion"
    ) as watch_bg, patch(
        "resources.lib.nzbget_resolver.xbmcplugin.setResolvedUrl"
    ) as resolved, patch(
        "resources.lib.nzbget_resolver.xbmcgui.ListItem", return_value=fake_li
    ):
        nzbget_resolver.resolve_and_play_nzbget(
            7,
            {
                "nzburl": "https://indexer/get?id=1",
                "title": "Film.2026",
                "_download_pubdate": "Mon, 01 Dec 2026 00:00:00 +0000",
                "_download_size": 1000,
            },
            settings_getter=_rusty_settings(),
        )

    assert resolved.call_count == 1
    assert resolved.call_args.args[:2] == (7, True)
    fake_li.setContentLookup.assert_called_once_with(False)
    fake_li.setMimeType.assert_called_once_with("video/x-matroska")
    watch_bg.assert_called_once()
    assert watch_bg.call_args.args[0] == 41

    home = nzbget_resolver.xbmcgui.Window(10000)
    assert home.getProperty("nzbdav.stream_url") == live_url
    assert home.getProperty("nzbdav.stream_title") == "Film.mkv"
    assert (
        home.getProperty("nzbdav.resume_key")
        == "http://192.0.2.10:6791/rustyget-stream/play/41/Film.mkv"
    )


def test_play_nzbget_streams_live_via_player_play():
    dialog = _Dialog()
    live_url = (
        "https://rustyget.example.com/rustyget-stream/play/55/Show.S01E01.mp4"
        + "?apikey=s1&nzbdav_play=9"
    )
    fake_li = MagicMock()
    with patch.object(
        nzbget_api, "completed_base_dir", return_value="/fast/downloads"
    ), patch.object(nzbget_api, "append_nzb", return_value=(55, None)), patch.object(
        nzbget_api,
        "group_status",
        return_value={"present": True, "status": "DOWNLOADING", "percent": 3},
    ), patch(
        "resources.lib.nzbget_dialog.open_dialog", return_value=dialog
    ), patch(
        "resources.lib.rustyget_live.make_live_probe",
        return_value=MagicMock(return_value=live_url),
    ), patch(
        "resources.lib.rustyget_live.watch_background_completion"
    ) as watch_bg, patch.object(
        sys.modules["xbmc"], "Player"
    ) as player_cls, patch(
        "resources.lib.nzbget_resolver.xbmcplugin.setResolvedUrl"
    ) as resolved, patch(
        "resources.lib.nzbget_resolver.xbmcgui.ListItem", return_value=fake_li
    ):
        nzbget_resolver.play_nzbget(
            "https://indexer/get?id=2",
            "Show.S01E01",
            settings_getter=_rusty_settings(),
        )

    resolved.assert_not_called()
    player_cls.return_value.play.assert_called_once()
    assert player_cls.return_value.play.call_args.args[0] == live_url
    fake_li.setContentLookup.assert_called_once_with(False)
    fake_li.setMimeType.assert_called_once_with("video/mp4")
    watch_bg.assert_called_once()


def test_poll_skips_live_probe_while_paused_then_streams_on_resume():
    dialog = _Dialog()
    groups = [
        {"present": True, "status": "PAUSED", "percent": 0},
        {"present": True, "status": "DOWNLOADING", "percent": 12},
    ]
    probe = MagicMock(
        return_value="http://192.0.2.10:6791/rustyget-stream/play/7/a.mkv?apikey=x"
    )
    with patch.object(nzbget_api, "group_status", side_effect=groups):
        result = nzbget_resolver.poll_nzbget_job(
            7,
            dialog,
            _Monitor(),
            60,
            settings_getter=_rusty_settings(),
            interval=0.01,
            fleet={"live_probe": probe},
        )
    assert result["outcome"] == "streaming"
    assert result["nzbid"] == 7
    probe.assert_called_once_with(7)


def test_poll_failover_before_ready_streams_promoted_backup():
    dialog = _Dialog()
    statuses = [
        {"present": False, "status": "", "percent": 0},
        {"present": True, "status": "DOWNLOADING", "percent": 8},
    ]
    probe = MagicMock(
        side_effect=lambda nid: (
            "http://192.0.2.10:6791/rustyget-stream/play/42/b.mkv?apikey=x"
            if nid == 42
            else None
        )
    )
    with patch.object(nzbget_api, "group_status", side_effect=statuses), patch.object(
        nzbget_api,
        "history_status",
        return_value={"present": True, "success": False, "status": "FAILURE/HEALTH"},
    ), patch.object(
        nzbget_api,
        "history_success_by_dupekey",
        return_value={"present": False},
    ), patch.object(
        nzbget_api,
        "active_group_by_dupekey",
        return_value={"present": True, "nzbid": 42, "status": "QUEUED", "percent": 0},
    ):
        result = nzbget_resolver.poll_nzbget_job(
            41,
            dialog,
            _Monitor(),
            60,
            settings_getter=_rusty_settings(),
            interval=0.01,
            dupe_key="k",
            fleet={
                "owned_nzbids": lambda: [41, 42],
                "preexisting_successes": (),
                "live_probe": probe,
            },
        )
    assert result == {
        "outcome": "streaming",
        "stream_url": "http://192.0.2.10:6791/rustyget-stream/play/42/b.mkv?apikey=x",
        "nzbid": 42,
    }


def test_cancel_and_detach_before_ready():
    cancel_dialog = _Dialog(canceled=True)
    with patch.object(
        nzbget_api, "completed_base_dir", return_value="/fast/downloads"
    ), patch.object(nzbget_api, "append_nzb", return_value=(81, None)), patch(
        "resources.lib.nzbget_dialog.open_dialog", return_value=cancel_dialog
    ), patch(
        "resources.lib.nzbget_resolver._cancel_jobs_in_background"
    ) as cancel_bg, patch(
        "resources.lib.nzbget_resolver.xbmcplugin.setResolvedUrl"
    ) as resolved:
        nzbget_resolver.resolve_and_play_nzbget(
            5,
            {"nzburl": "https://indexer/81", "title": "Cancel.Me"},
            settings_getter=_rusty_settings(),
        )
    assert resolved.call_args.args[:2] == (5, False)
    cancel_bg.assert_called_once()
    assert cancel_bg.call_args.args[0] == [81]

    detach_dialog = _Dialog(detached=True)
    with patch.object(
        nzbget_api, "completed_base_dir", return_value="/fast/downloads"
    ), patch.object(nzbget_api, "append_nzb", return_value=(82, None)), patch(
        "resources.lib.nzbget_dialog.open_dialog", return_value=detach_dialog
    ), patch(
        "resources.lib.nzbget_resolver._cancel_jobs_in_background"
    ) as cancel_bg, patch.object(
        sys.modules["xbmc"], "Player"
    ) as player_cls:
        nzbget_resolver.play_nzbget(
            "https://indexer/82",
            "Keep.Running",
            settings_getter=_rusty_settings(),
        )
    cancel_bg.assert_not_called()
    player_cls.return_value.play.assert_not_called()


def test_watch_background_completion_records_on_success_only():
    monitor = _Monitor(aborts_after=99)
    hist_seq = [
        {"present": False, "success": False, "status": ""},
        {"present": True, "success": True, "status": "SUCCESS/ALL", "nzbid": 42},
    ]
    dupe = {
        "backups": [
            {
                "_nzbid": 42,
                "title": "Backup.Name",
                "pubdate": "Tue, 02 Dec 2026 00:00:00 +0000",
            }
        ]
    }
    with patch.object(
        rustyget_live.xbmc, "Monitor", return_value=monitor
    ), patch.object(nzbget_api, "history_status", side_effect=hist_seq), patch.object(
        nzbget_resolver, "record_download"
    ) as rec_dl, patch.object(
        nzbget_api.xbmcaddon,
        "Addon",
        side_effect=RuntimeError("Addon must not be called off-thread"),
    ):
        t = rustyget_live.watch_background_completion(
            42,
            "Pick.Name",
            ("Mon, 01 Dec 2026 00:00:00 +0000", 2048),
            dupe,
            _rusty_settings(),
        )
        t.join(timeout=2)

    assert rec_dl.call_args_list[0].args == (
        "Pick.Name",
        "Mon, 01 Dec 2026 00:00:00 +0000",
        2048,
    )
    assert rec_dl.call_args_list[1].args == (
        "Backup.Name",
        "Tue, 02 Dec 2026 00:00:00 +0000",
    )

    monitor2 = _Monitor(aborts_after=99)
    with patch.object(
        rustyget_live.xbmc, "Monitor", return_value=monitor2
    ), patch.object(
        nzbget_api,
        "history_status",
        return_value={"present": True, "success": False, "status": "FAILURE/PAR"},
    ), patch.object(
        nzbget_resolver, "record_download"
    ) as rec_dl2:
        t2 = rustyget_live.watch_background_completion(
            43,
            "Fail.Name",
            ("Mon, 01 Dec 2026 00:00:00 +0000", 2048),
            None,
            _rusty_settings(),
        )
        t2.join(timeout=2)
    rec_dl2.assert_not_called()


def test_live_stream_records_completed_season_pack_for_subsequent_episode_reuse(
    tmp_path,
):
    dialog = _Dialog()
    live_url = (
        "https://rustyget.example.com/rustyget-stream/play/61/Show.S01E01.mkv"
        + "?apikey=t1"
    )
    spawned = []
    orig_watch = rustyget_live.watch_background_completion

    def _capture_watch(*args, **kwargs):
        thread = orig_watch(*args, **kwargs)
        spawned.append(thread)
        return thread

    xbmcvfs = sys.modules["xbmcvfs"]

    def fake_exists(path):
        return path == "/storage/rustyget/Show.S01/"

    def fake_listdir(path):
        if path == "/storage/rustyget/Show.S01":
            return [], ["Show.S01E01.mkv", "Show.S01E02.mkv"]
        return [], []

    def fake_stat(path):
        del path
        st = MagicMock()
        st.st_size.return_value = 5000000000
        return st

    def fake_file(path):
        del path
        handle = MagicMock()
        handle.readBytes.return_value = b"mkvdata"
        return handle

    fake_li = MagicMock()
    with patch.object(
        season_pack, "_catalog_dir", return_value=str(tmp_path)
    ), patch.object(
        nzbget_api, "completed_base_dir", return_value="/fast/downloads"
    ), patch.object(
        nzbget_api, "append_nzb", return_value=(61, None)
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
            "nzbid": 61,
            "job_name": "Show.S01",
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
        "resources.lib.nzbget_dialog.open_dialog", return_value=dialog
    ), patch(
        "resources.lib.rustyget_live.make_live_probe",
        return_value=MagicMock(return_value=live_url),
    ), patch(
        "resources.lib.rustyget_live.watch_background_completion",
        side_effect=_capture_watch,
    ), patch(
        "resources.lib.nzbget_resolver.xbmcplugin.setResolvedUrl"
    ), patch(
        "resources.lib.nzbget_resolver.xbmcgui.ListItem", return_value=fake_li
    ), patch.object(
        nzbget_api.xbmcaddon,
        "Addon",
        side_effect=RuntimeError("Addon must not be called off-thread"),
    ):
        nzbget_resolver.resolve_and_play_nzbget(
            9,
            {
                "nzburl": "https://indexer/get?id=61",
                "title": "Show.S01",
                "_download_pubdate": "Mon, 01 Dec 2026 00:00:00 +0000",
                "_download_size": 10000,
                "_episode_context": {
                    "type": "episode",
                    "title": "Show",
                    "tvdb": "12345",
                    "season": 1,
                    "episode": 1,
                },
            },
            settings_getter=_rusty_settings(),
        )

        assert len(spawned) == 1
        spawned[0].join(timeout=3)
        assert not spawned[0].is_alive()
        found = season_pack.find_for_episode(
            {
                "type": "episode",
                "title": "Show",
                "tvdb": "12345",
                "season": 1,
                "episode": 2,
            },
            "nzbget",
        )
    assert found is not None
    assert found["job_id"] == "61"
    assert found["episodes"] == [1, 2]
    assert found["folder"] == "/fast/downloads/Show.S01"
