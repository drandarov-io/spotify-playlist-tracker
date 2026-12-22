import json
from dataclasses import replace
from unittest.mock import Mock

import httpx
import pytest

from spotify_playlist_tracker.auth import TokenStore
from spotify_playlist_tracker.cli import _build_unavailable_entry_payload, build_parser, run_check, run_scheduled
from spotify_playlist_tracker.models import DiffReport, PlaylistEntry, PlaylistSnapshot, TokenData
from spotify_playlist_tracker.settings import AppSettings, PathConfig, PlaylistConfig, RuntimeConfig, SpotifyCredentials
from spotify_playlist_tracker.spotify_api import PlaylistFetchResult, SpotifyClient
from spotify_playlist_tracker.storage import SnapshotStore


def build_settings(tmp_path) -> AppSettings:
    return AppSettings(
        spotify=SpotifyCredentials(
            client_id="client",
            client_secret="secret",
            redirect_uri="http://127.0.0.1:8899/callback",
        ),
        playlists=PlaylistConfig(
            playlist_ids=("playlist-1",),
            market="DE",
            include_episodes=False,
        ),
        runtime=RuntimeConfig(
            schedule="daily",
            summary_webhook_url=None,
            webhook_timeout_seconds=15.0,
            auth_bind_host=None,
        ),
        paths=PathConfig(
            root_dir=tmp_path,
            results_dir=tmp_path / "results",
            token_file=tmp_path / "state" / ".auth",
            lost_metadata_file=tmp_path / "state" / "lost_metadata.json",
        ),
    )


def test_check_parser_accepts_raw_output_flag() -> None:
    parser = build_parser()

    args = parser.parse_args(["check", "--raw-output"])

    assert args.command == "check"
    assert args.raw_output is True


def test_checkunavailable_parser_selects_command() -> None:
    parser = build_parser()

    args = parser.parse_args(["checkunavailable"])

    assert args.command == "checkunavailable"


@pytest.mark.parametrize(("with_removal", "force_summary"), [
    pytest.param(False, False, id="id-only"),
    pytest.param(False, True, id="forced-id-only"),
    pytest.param(True, False, id="id-and-removal"),
])
def test_run_check_keeps_id_changes_and_sends_only_for_matching_findings(monkeypatch, tmp_path, capsys, with_removal, force_summary) -> None:
    settings = build_settings(tmp_path)
    settings = replace(settings, runtime=replace(settings.runtime, summary_webhook_url="https://example.test/summary"))
    track = PlaylistEntry(position=436, item_type="track", spotify_id="old", uri="spotify:track:old", name="Song")
    entries = (track,)
    if with_removal:
        entries += (replace(track, position=437, spotify_id="other", uri="spotify:track:other", name="Other"),)
    previous = PlaylistSnapshot("playlist-1", "Playlist", "2026-03-09T00:00:00Z", "DE", len(entries), entries=entries)
    current = replace(
        previous, fetched_at="2026-03-10T00:00:00Z", total_items=1,
        entries=(replace(track, spotify_id="new", uri="spotify:track:new"),),
    )
    SnapshotStore(settings.paths.results_dir).save_snapshot(previous)
    monkeypatch.setattr("spotify_playlist_tracker.cli.get_valid_token", lambda *_: TokenData("access", "refresh", 9999999999))
    monkeypatch.setattr(SpotifyClient, "fetch_playlist_data", lambda *_: PlaylistFetchResult(current, {}))
    post = Mock(return_value=httpx.Response(204))
    monkeypatch.setattr("spotify_playlist_tracker.webhook.httpx.post", post)

    assert run_check(settings, force_summary=force_summary) == 0

    output = capsys.readouterr().out
    markdown = next(settings.paths.results_dir.glob("*_summary.md")).read_text(encoding="utf-8")
    diff = json.loads(next(settings.paths.results_dir.glob("*_diff.json")).read_text(encoding="utf-8"))
    assert diff["changed"][0]["changed_fields"] == ["spotify_id", "uri"]
    assert "positions 436 -> 436" in markdown
    assert "spotify_id: old -> new" in markdown
    assert "uri: spotify:track:old -> spotify:track:new" in markdown
    if with_removal:
        post.assert_called_once()
        payload = post.call_args.kwargs["json"]
        assert payload["markdown"] == markdown
        assert payload["change_counts"] == diff["summary"]
        assert "| Removed | 1 |" in markdown
        assert "Webhook: delivered" in output
    else:
        post.assert_not_called()
        assert "Webhook: skipped" in output
        assert "Webhook: delivered" not in output


@pytest.mark.parametrize(
    ("status_code", "response_body", "message"),
    [
        (400, '{"error": "invalid_grant", "error_description": "must not appear"}', "Run spotify-playlist-tracker authorize"),
        (401, '{"error": "invalid_client"}', "Check SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET"),
        (503, "not JSON", "Spotify token request failed (HTTP 503)"),
    ],
)
def test_run_check_sends_failure_webhook_when_refresh_fails(monkeypatch, tmp_path, status_code, response_body, message) -> None:
    settings = build_settings(tmp_path)
    settings = AppSettings(
        spotify=settings.spotify,
        playlists=settings.playlists,
        runtime=RuntimeConfig(
            schedule="daily",
            summary_webhook_url="https://example.test/hook",
            summary_webhook_triggers=frozenset(),
            webhook_timeout_seconds=15.0,
            auth_bind_host=None,
            hide_reordered_section=False,
        ),
        paths=settings.paths,
    )

    captured: dict[str, object] = {}

    def fake_failure_webhook(**kwargs):
        captured.update(kwargs)

    token = TokenData(access_token="access", refresh_token="refresh", expires_at=0)
    token_store = TokenStore(settings.paths.token_file)
    token_store.save(token)
    monkeypatch.setattr(
        "spotify_playlist_tracker.auth.httpx.post",
        lambda url, **kwargs: httpx.Response(status_code, text=response_body, request=httpx.Request("POST", url)),
    )
    monkeypatch.setattr("spotify_playlist_tracker.cli.send_failure_webhook", fake_failure_webhook)

    exit_code = run_check(settings)

    assert exit_code == 1
    assert captured["webhook_url"] == "https://example.test/hook"
    assert message in captured["markdown"]
    assert "must not appear" not in captured["markdown"]
    assert token_store.load() == token

    if status_code == 400:
        sleep = Mock(side_effect=KeyboardInterrupt)
        monkeypatch.setattr("spotify_playlist_tracker.cli.time.sleep", sleep)
        captured.clear()
        with pytest.raises(KeyboardInterrupt):
            run_scheduled(settings)
        sleep.assert_called_once()
        assert message in captured["markdown"]


def test_run_check_skips_diff_file_and_emits_raw_output_when_no_changes(monkeypatch, tmp_path, capsys) -> None:
    settings = build_settings(tmp_path)
    snapshot = PlaylistSnapshot(
        playlist_id="playlist-1",
        playlist_name="Playlist",
        fetched_at="2026-03-10T00:00:00Z",
        market="DE",
        total_items=0,
        entries=(),
    )
    report = DiffReport(
        playlist_id="playlist-1",
        playlist_name="Playlist",
        generated_at="2026-03-10T00:00:00Z",
        current_snapshot_at="2026-03-10T00:00:00Z",
        previous_snapshot_at="2026-03-09T00:00:00Z",
        market="DE",
        is_initial_run=False,
    )

    class FakeStore:
        def __init__(self, _results_dir):
            self.save_diff_called = False

        def load_latest_snapshot(self, _playlist_id):
            return snapshot

        def save_snapshot(self, _snapshot):
            return tmp_path / "results" / "snapshot.json"

        def save_raw(self, _fetched_at, _playlist_name, _playlist_id, _payload):
            return tmp_path / "results" / "raw.json"

        def save_diff(self, _report):
            self.save_diff_called = True
            return tmp_path / "results" / "diff.json"

        def save_summary(self, _report, _snapshot):
            return tmp_path / "results" / "summary.md"

    fake_store = FakeStore(tmp_path / "results")

    class FakeSpotifyClient:
        def __init__(self, _settings, _token):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def fetch_playlist_data(self, _playlist_id):
            class Result:
                def __init__(self, snapshot):
                    self.snapshot = snapshot
                    self.raw_payload = {"metadata": {"id": snapshot.playlist_id}, "item_pages": []}

            return Result(snapshot)

    monkeypatch.setattr(
        "spotify_playlist_tracker.cli.get_valid_token",
        lambda settings, token_store: TokenData(
            access_token="access",
            refresh_token="refresh",
            expires_at=9999999999,
        ),
    )
    monkeypatch.setattr("spotify_playlist_tracker.cli.SnapshotStore", lambda _path: fake_store)
    monkeypatch.setattr("spotify_playlist_tracker.cli.SpotifyClient", FakeSpotifyClient)
    monkeypatch.setattr("spotify_playlist_tracker.cli.compare_snapshots", lambda previous, current: report)

    exit_code = run_check(settings, raw_output=True)
    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert fake_store.save_diff_called is False
    assert payload["playlist_id"] == "playlist-1"
    assert payload["files"]["snapshot"]["name"] == "snapshot.json"
    assert payload["files"]["raw"]["name"] == "raw.json"
    assert payload["files"]["diff"] is None
    assert payload["files"]["summary"] is None


def test_run_check_default_output_lists_files_without_console_summary(monkeypatch, tmp_path, capsys) -> None:
    settings = build_settings(tmp_path)
    snapshot = PlaylistSnapshot(
        playlist_id="playlist-1",
        playlist_name="Playlist",
        fetched_at="2026-03-10T00:00:00Z",
        market="DE",
        total_items=0,
        entries=(),
    )
    report = DiffReport(
        playlist_id="playlist-1",
        playlist_name="Playlist",
        generated_at="2026-03-10T00:00:00Z",
        current_snapshot_at="2026-03-10T00:00:00Z",
        previous_snapshot_at="2026-03-09T00:00:00Z",
        market="DE",
        is_initial_run=False,
    )

    class FakeStore:
        def __init__(self, _results_dir):
            pass

        def load_latest_snapshot(self, _playlist_id):
            return snapshot

        def save_snapshot(self, _snapshot):
            return tmp_path / "results" / "snapshot.json"

        def save_raw(self, _fetched_at, _playlist_name, _playlist_id, _payload):
            return tmp_path / "results" / "raw.json"

        def save_diff(self, _report):
            return tmp_path / "results" / "diff.json"

        def save_summary(self, _report, _snapshot):
            return tmp_path / "results" / "summary.md"

    class FakeSpotifyClient:
        def __init__(self, _settings, _token):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def fetch_playlist_data(self, _playlist_id):
            class Result:
                def __init__(self, snapshot):
                    self.snapshot = snapshot
                    self.raw_payload = {"metadata": {"id": snapshot.playlist_id}, "item_pages": []}

            return Result(snapshot)

    monkeypatch.setattr(
        "spotify_playlist_tracker.cli.get_valid_token",
        lambda settings, token_store: TokenData(
            access_token="access",
            refresh_token="refresh",
            expires_at=9999999999,
        ),
    )
    monkeypatch.setattr("spotify_playlist_tracker.cli.SnapshotStore", lambda _path: FakeStore(_path))
    monkeypatch.setattr("spotify_playlist_tracker.cli.SpotifyClient", FakeSpotifyClient)
    monkeypatch.setattr("spotify_playlist_tracker.cli.compare_snapshots", lambda previous, current: report)

    exit_code = run_check(settings)
    output = capsys.readouterr().out

    assert exit_code == 0
    assert "Snapshot:" in output
    assert "Raw:" in output
    assert "Compared" not in output
    assert "Added:" not in output


def test_run_checkunavailable_saves_only_unavailable_summary(monkeypatch, tmp_path, capsys) -> None:
    settings = build_settings(tmp_path)
    snapshot = PlaylistSnapshot(
        playlist_id="playlist-1",
        playlist_name="Playlist",
        fetched_at="2026-03-10T00:00:00Z",
        market="DE",
        total_items=2,
        entries=(
            PlaylistEntry(
                position=0,
                item_type="track",
                spotify_id="track-1",
                uri="spotify:track:track-1",
                name=None,
                artists=(),
                album=None,
                is_playable=False,
                restriction_reason="market",
            ),
            PlaylistEntry(
                position=1,
                item_type="track",
                spotify_id="track-1",
                uri="spotify:track:track-1",
                name=None,
                artists=(),
                album=None,
                is_playable=False,
                restriction_reason="market",
            ),
        ),
    )

    class FakeStore:
        def __init__(self, _results_dir):
            self.saved_payload = None
            self.saved_markdown = None

        def save_snapshot(self, _snapshot):
            raise AssertionError("save_snapshot should not be called")

        def save_raw(self, *_args, **_kwargs):
            raise AssertionError("save_raw should not be called")

        def save_diff(self, _report):
            raise AssertionError("save_diff should not be called")

        def save_summary(self, _report, _snapshot):
            raise AssertionError("save_summary should not be called")

        def save_unavailable_summary(self, _generated_at, _playlist_name, _playlist_id, payload):
            self.saved_payload = payload
            return tmp_path / "results" / "unavailable_summary.json"

        def save_unavailable_summary_markdown(self, _generated_at, _playlist_name, _playlist_id, content):
            self.saved_markdown = content
            return tmp_path / "results" / "unavailable_summary.md"

    fake_store = FakeStore(tmp_path / "results")

    class FakeSpotifyClient:
        def __init__(self, _settings, _token):
            self.lookup_ids = []

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def fetch_playlist_snapshot(self, _playlist_id):
            return snapshot

        def fetch_tracks_metadata(self, track_ids):
            self.lookup_ids = list(track_ids)
            return {
                "track-1": {
                    "id": "track-1",
                    "name": "Recovered Song",
                    "artists": [{"name": "Recovered Artist"}],
                    "available_markets": ["US", "FR"],
                    "restrictions": {"reason": "market"},
                }
            }

    fake_client = FakeSpotifyClient(settings, "access")

    monkeypatch.setattr(
        "spotify_playlist_tracker.cli.get_valid_token",
        lambda settings, token_store: TokenData(
            access_token="access",
            refresh_token="refresh",
            expires_at=9999999999,
        ),
    )
    monkeypatch.setattr("spotify_playlist_tracker.cli.SnapshotStore", lambda _path: fake_store)
    monkeypatch.setattr("spotify_playlist_tracker.cli.SpotifyClient", lambda _settings, _token: fake_client)

    from spotify_playlist_tracker.cli import run_check_unavailable

    exit_code = run_check_unavailable(settings)
    output = capsys.readouterr().out

    assert exit_code == 0
    assert fake_client.lookup_ids == ["track-1", "track-1"]
    assert fake_store.saved_payload is not None
    assert fake_store.saved_markdown is not None
    assert fake_store.saved_payload["unavailable_count"] == 2
    assert fake_store.saved_payload["lookup_track_count"] == 1
    assert fake_store.saved_payload["items"][0]["name"] == "Recovered Song"
    assert fake_store.saved_payload["items"][0]["market_lookup"]["available_market_count"] == 2
    assert "| URI | Name | Artists | Album | Available markets | Explanation |" in fake_store.saved_markdown


def test_run_check_sends_destructive_unavailable_alarm(monkeypatch, tmp_path) -> None:
    settings = build_settings(tmp_path)
    settings = AppSettings(
        spotify=settings.spotify,
        playlists=settings.playlists,
        runtime=RuntimeConfig(
            schedule="daily",
            summary_webhook_url="https://example.test/summary",
            summary_webhook_triggers=frozenset(),
            webhook_timeout_seconds=15.0,
            auth_bind_host=None,
            hide_reordered_section=False,
            destructive_unavailable_webhook_url="https://example.test/alarm",
        ),
        paths=settings.paths,
    )
    previous = PlaylistSnapshot(
        playlist_id="playlist-1",
        playlist_name="Playlist",
        fetched_at="2026-03-09T00:00:00Z",
        market="DE",
        total_items=1,
        entries=(
            PlaylistEntry(
                position=0,
                item_type="track",
                spotify_id="track-1",
                uri="spotify:track:track-1",
                name="Before Song",
                artists=("Artist",),
                album="Album",
                duration_ms=180000,
                explicit=False,
                is_local=False,
                added_at="2026-03-09T00:00:00Z",
                added_by="user",
                is_playable=True,
                restriction_reason=None,
            ),
        ),
    )
    current = PlaylistSnapshot(
        playlist_id="playlist-1",
        playlist_name="Playlist",
        fetched_at="2026-03-10T00:00:00Z",
        market="DE",
        total_items=1,
        entries=(
            PlaylistEntry(
                position=0,
                item_type="track",
                spotify_id="track-1",
                uri="spotify:track:track-1",
                name=None,
                artists=(),
                album=None,
                duration_ms=0,
                explicit=False,
                is_local=False,
                added_at="2026-03-09T00:00:00Z",
                added_by="user",
                is_playable=False,
                restriction_reason="market",
            ),
        ),
    )

    class FakeStore:
        def __init__(self, _results_dir):
            pass

        def load_latest_snapshot(self, _playlist_id):
            return previous

        def save_snapshot(self, _snapshot):
            return tmp_path / "results" / "snapshot.json"

        def save_raw(self, _fetched_at, _playlist_name, _playlist_id, _payload):
            return tmp_path / "results" / "raw.json"

        def save_diff(self, _report):
            return tmp_path / "results" / "diff.json"

        def save_summary(self, _report, _snapshot, hide_reordered=False, lost_tracks=None):
            summary_path = tmp_path / "results" / "summary.md"
            summary_path.parent.mkdir(parents=True, exist_ok=True)
            summary_path.write_text("# Summary", encoding="utf-8")
            return summary_path

    class FakeSpotifyClient:
        def __init__(self, _settings, _token):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def fetch_playlist_data(self, _playlist_id):
            class Result:
                def __init__(self, snapshot):
                    self.snapshot = snapshot
                    self.raw_payload = {"metadata": {"id": snapshot.playlist_id}, "item_pages": []}

            return Result(current)

    captured_alarm: dict[str, object] = {}

    def fake_alarm_webhook(**kwargs):
        captured_alarm.update(kwargs)

    monkeypatch.setattr(
        "spotify_playlist_tracker.cli.get_valid_token",
        lambda settings, token_store: TokenData(
            access_token="access",
            refresh_token="refresh",
            expires_at=9999999999,
        ),
    )
    monkeypatch.setattr("spotify_playlist_tracker.cli.SnapshotStore", lambda _path: FakeStore(_path))
    monkeypatch.setattr("spotify_playlist_tracker.cli.SpotifyClient", FakeSpotifyClient)
    send_summary = Mock()
    monkeypatch.setattr("spotify_playlist_tracker.cli.send_summary_webhook", send_summary)
    monkeypatch.setattr("spotify_playlist_tracker.cli.send_destructive_unavailable_webhook", fake_alarm_webhook)

    exit_code = run_check(settings)

    assert exit_code == 0
    send_summary.assert_not_called()
    assert captured_alarm["webhook_url"] == "https://example.test/alarm"
    assert "Alert in Playlist" == captured_alarm["title"]
    assert "Playlist" == captured_alarm["playlist_name"]
    assert "Before Song - Artist" in captured_alarm["markdown"]
    assert captured_alarm["metadata"]["destructive_unavailable_count"] == 1


def test_run_check_records_lost_metadata_and_labels_summary(monkeypatch, tmp_path) -> None:
    settings = build_settings(tmp_path)
    previous = PlaylistSnapshot(
        playlist_id="playlist-1",
        playlist_name="Playlist",
        fetched_at="2026-03-09T00:00:00Z",
        market="DE",
        total_items=1,
        entries=(
            PlaylistEntry(
                position=0,
                item_type="track",
                spotify_id="track-1",
                uri="spotify:track:track-1",
                name="Before Song",
                artists=("Artist",),
                album="Album",
                is_playable=True,
            ),
        ),
    )
    current = PlaylistSnapshot(
        playlist_id="playlist-1",
        playlist_name="Playlist",
        fetched_at="2026-03-10T00:00:00Z",
        market="DE",
        total_items=1,
        entries=(
            PlaylistEntry(
                position=0,
                item_type="track",
                spotify_id="track-1",
                uri="spotify:track:track-1",
                name=None,
                artists=(),
                album=None,
                is_playable=False,
                restriction_reason="market",
            ),
        ),
    )
    SnapshotStore(settings.paths.results_dir).save_snapshot(previous)

    class FakeSpotifyClient:
        def __init__(self, _settings, _token):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def fetch_playlist_data(self, _playlist_id):
            class Result:
                def __init__(self, snapshot):
                    self.snapshot = snapshot
                    self.raw_payload = {"metadata": {"id": snapshot.playlist_id}, "item_pages": []}

            return Result(current)

    monkeypatch.setattr(
        "spotify_playlist_tracker.cli.get_valid_token",
        lambda settings, token_store: TokenData(
            access_token="access",
            refresh_token="refresh",
            expires_at=9999999999,
        ),
    )
    monkeypatch.setattr("spotify_playlist_tracker.cli.SpotifyClient", FakeSpotifyClient)

    exit_code = run_check(settings)
    registry = json.loads(settings.paths.lost_metadata_file.read_text(encoding="utf-8"))
    summary = next((tmp_path / "results").glob("*_summary.md")).read_text(encoding="utf-8")

    assert exit_code == 0
    assert registry == {
        "track-1": {
            "name": "Before Song",
            "artists": ["Artist"],
            "album": "Album",
            "uri": "spotify:track:track-1",
            "last_seen_at": "2026-03-09T00:00:00Z",
            "lost_at": "2026-03-10T00:00:00Z",
            "playlists": {"playlist-1": "Playlist"},
        }
    }
    assert "| Unknown (Before Song) | Unknown (Artist) | market |" in summary


def test_unavailable_entry_payload_labels_blank_track_with_former_identity() -> None:
    entry = PlaylistEntry(
        position=0,
        item_type="track",
        spotify_id="track-1",
        uri="spotify:track:track-1",
        name=None,
        artists=(),
        is_playable=False,
        restriction_reason="market",
    )
    lost_tracks = {"track-1": {"name": "Former Song", "artists": ["Former Artist", "Guest"]}}

    labeled = _build_unavailable_entry_payload(entry, "DE", None, lost_tracks)
    unlabeled = _build_unavailable_entry_payload(entry, "DE", None, {})

    assert labeled["name"] == "Unknown (Former Song)"
    assert labeled["artists"] == ["Unknown (Former Artist, Guest)"]
    assert unlabeled["name"] == "Unknown"
    assert unlabeled["artists"] == ["Unknown"]
