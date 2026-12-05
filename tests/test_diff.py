from dataclasses import replace

import pytest

from spotify_playlist_tracker.diff import compare_snapshots
from spotify_playlist_tracker.models import PlaylistEntry, PlaylistSnapshot, SummaryWebhookTrigger
from spotify_playlist_tracker.settings import DEFAULT_SUMMARY_WEBHOOK_TRIGGERS


def make_entry(position: int, spotify_id: str, *, name: str = "Song", playable: bool | None = True, restriction: str | None = None):
    return PlaylistEntry(
        position=position,
        item_type="track",
        spotify_id=spotify_id,
        uri=f"spotify:track:{spotify_id}",
        name=name,
        artists=("Artist",),
        album="Album",
        duration_ms=180000,
        explicit=False,
        is_local=False,
        added_at="2026-03-09T00:00:00Z",
        added_by="user",
        is_playable=playable,
        restriction_reason=restriction,
    )


def make_snapshot(*entries: PlaylistEntry, fetched_at: str = "2026-03-09T00:00:00Z") -> PlaylistSnapshot:
    return PlaylistSnapshot(
        playlist_id="playlist-1",
        playlist_name="Playlist",
        fetched_at=fetched_at,
        market="US",
        total_items=len(entries),
        snapshot_id=None,
        entries=entries,
    )


def make_blank_entry(position: int, spotify_id: str) -> PlaylistEntry:
    return PlaylistEntry(
        position=position,
        item_type="track",
        spotify_id=spotify_id,
        uri=f"spotify:track:{spotify_id}",
        name=None,
        artists=(),
        album=None,
        is_playable=False,
        restriction_reason="market",
    )


def test_compare_snapshots_detects_add_remove_and_reorder() -> None:
    previous = make_snapshot(make_entry(0, "a", name="Alpha"), make_entry(1, "b"))
    current = make_snapshot(make_entry(0, "b"), make_entry(1, "c", name="Gamma"), fetched_at="2026-03-10T00:00:00Z")

    report = compare_snapshots(previous, current)

    assert len(report.added) == 1
    assert len(report.removed) == 1
    assert len(report.reordered) == 1
    assert report.added[0].after["spotify_id"] == "c"
    assert report.removed[0].before["spotify_id"] == "a"


def test_compare_snapshots_detects_unavailable_and_metadata_change() -> None:
    previous = make_snapshot(make_entry(0, "a", name="Old Name"))
    current = make_snapshot(
        make_entry(0, "a", name="New Name", playable=False, restriction="market"),
        fetched_at="2026-03-10T00:00:00Z",
    )

    report = compare_snapshots(previous, current)

    assert len(report.changed) == 1
    assert len(report.unavailable) == 1
    assert "name" in report.changed[0].changed_fields
    assert report.unavailable[0].after["availability_status"] == "market"


def test_format_markdown_shows_exact_changed_values() -> None:
    previous = make_snapshot(make_entry(254, "a", name="Before Song", playable=True))
    current = make_snapshot(
        make_entry(254, "a", name="Before Song", playable=False, restriction="market"),
        fetched_at="2026-03-10T00:00:00Z",
    )

    report = compare_snapshots(previous, current)
    content = report.format_markdown(current)

    assert "positions 254 -> 254" in content
    assert "    - changes: is_playable: true -> false" in content
    assert "is_playable: true -> false" in content
    assert "restriction_reason: none -> market" in content
    assert "availability_status: available -> market" in content


def test_format_markdown_hides_reordered_section_when_requested() -> None:
    previous = make_snapshot(make_entry(0, "a"), make_entry(1, "b"))
    current = make_snapshot(make_entry(0, "b"), make_entry(1, "a"), fetched_at="2026-03-10T00:00:00Z")

    report = compare_snapshots(previous, current)
    content = report.format_markdown(current, hide_reordered=True)

    assert "| Reordered | 2 |" in content
    assert "## Reordered" not in content
    assert report.matches_summary_webhook_triggers(frozenset({SummaryWebhookTrigger.REORDERED}))
    assert not report.matches_summary_webhook_triggers(frozenset({SummaryWebhookTrigger.CHANGED}))


def test_format_markdown_places_newly_unavailable_before_diff_summary() -> None:
    previous = make_snapshot(make_entry(0, "a", playable=True))
    current = make_snapshot(
        make_entry(0, "a", playable=False, restriction="market"),
        fetched_at="2026-03-10T00:00:00Z",
    )

    report = compare_snapshots(previous, current)
    content = report.format_markdown(current)

    assert "## Newly Unavailable" in content
    assert content.index("## Newly Unavailable") < content.index("## Diff Summary")


def test_format_markdown_newly_unavailable_uses_previous_track_identity_when_current_is_blank() -> None:
    previous = make_snapshot(make_entry(0, "a", name="Before Song"))
    current = make_snapshot(
        PlaylistEntry(
            position=0,
            item_type="track",
            spotify_id="a",
            uri="spotify:track:a",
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
        fetched_at="2026-03-10T00:00:00Z",
    )

    report = compare_snapshots(previous, current)
    content = report.format_markdown(current)

    assert "- Before Song - Artist; positions 0 -> 0; market (metadata removed by Spotify)" in content


def test_format_markdown_newly_unavailable_non_destructive_keeps_plain_reason() -> None:
    previous = make_snapshot(make_entry(0, "a", name="Before Song", playable=True))
    current = make_snapshot(
        make_entry(0, "a", name="Before Song", playable=False, restriction="market"),
        fetched_at="2026-03-10T00:00:00Z",
    )

    report = compare_snapshots(previous, current)
    content = report.format_markdown(current)

    assert "- Before Song - Artist; positions 0 -> 0; market" in content
    assert "metadata removed by Spotify" not in content


def test_format_markdown_omits_newly_unavailable_section_when_empty() -> None:
    previous = make_snapshot(make_entry(0, "a"))
    current = make_snapshot(make_entry(0, "a"), fetched_at="2026-03-10T00:00:00Z")

    report = compare_snapshots(previous, current)
    content = report.format_markdown(current)

    assert "## Newly Unavailable" not in content


def test_format_markdown_labels_blank_unavailable_track_with_former_identity() -> None:
    previous = make_snapshot(make_entry(0, "a", name="Before Song"))
    current = make_snapshot(make_blank_entry(0, "a"), fetched_at="2026-03-10T00:00:00Z")
    lost_tracks = {"a": {"name": "Before Song", "artists": ["Artist"]}}

    report = compare_snapshots(previous, current)
    content = report.format_markdown(current, lost_tracks=lost_tracks)

    assert "| Unknown (Before Song) | Unknown (Artist) | market |" in content


def test_format_markdown_keeps_plain_unknown_for_blank_track_without_former_identity() -> None:
    previous = make_snapshot(make_blank_entry(0, "a"))
    current = make_snapshot(make_blank_entry(0, "a"), fetched_at="2026-03-10T00:00:00Z")

    report = compare_snapshots(previous, current)
    content = report.format_markdown(current)

    assert "| Unknown | Unknown | market |" in content
    assert "Unknown (" not in content


def test_format_markdown_labels_removed_blank_track_with_former_identity() -> None:
    previous = make_snapshot(make_blank_entry(0, "a"), make_entry(1, "b"))
    current = make_snapshot(make_entry(0, "b"), fetched_at="2026-03-10T00:00:00Z")
    lost_tracks = {"a": {"name": "Before Song", "artists": ["Artist"]}}

    report = compare_snapshots(previous, current)
    content = report.format_markdown(current, lost_tracks=lost_tracks)

    assert "- Unknown (Before Song) - Unknown (Artist); positions 0 -> -" in content


def test_format_markdown_shows_exact_artist_list_change() -> None:
    previous = make_snapshot(make_entry(141, "a", name="Song"))
    current_entry = PlaylistEntry(
        position=141,
        item_type="track",
        spotify_id="a",
        uri="spotify:track:a",
        name="Song",
        artists=("Artist One", "Artist Two"),
        album="Album",
        duration_ms=180000,
        explicit=False,
        is_local=False,
        added_at="2026-03-09T00:00:00Z",
        added_by="user",
        is_playable=True,
        restriction_reason=None,
    )
    current = make_snapshot(current_entry, fetched_at="2026-03-10T00:00:00Z")

    report = compare_snapshots(previous, current)
    content = report.format_markdown(current)

    assert "artists: Artist -> Artist One, Artist Two" in content


def test_compare_snapshots_handles_initial_run() -> None:
    current = make_snapshot(make_entry(0, "a"))

    report = compare_snapshots(None, current)

    assert report.is_initial_run is True
    assert not report.added
    assert report.matches_summary_webhook_triggers(frozenset({SummaryWebhookTrigger.BASELINE}))
    assert not report.matches_summary_webhook_triggers(frozenset({SummaryWebhookTrigger.ADDED}))


def test_added_only_diff_creates_summary() -> None:
    previous = make_snapshot(make_entry(0, "a"))
    current = make_snapshot(
        make_entry(0, "a"),
        make_entry(1, "b"),
        fetched_at="2026-03-10T00:00:00Z",
    )

    report = compare_snapshots(previous, current)

    assert len(report.added) == 1
    assert report.should_create_summary is True
    assert not report.matches_summary_webhook_triggers(DEFAULT_SUMMARY_WEBHOOK_TRIGGERS)
    assert report.matches_summary_webhook_triggers(frozenset({SummaryWebhookTrigger.ADDED}))


def test_removed_diff_creates_summary() -> None:
    previous = make_snapshot(make_entry(0, "a"), make_entry(1, "b"))
    current = make_snapshot(make_entry(0, "a"), fetched_at="2026-03-10T00:00:00Z")

    report = compare_snapshots(previous, current)

    assert len(report.removed) == 1
    assert report.should_create_summary is True


def test_force_summary_overrides_no_change_behavior() -> None:
    previous = make_snapshot(make_entry(0, "a"))
    current = make_snapshot(make_entry(0, "a"), fetched_at="2026-03-10T00:00:00Z")

    report = compare_snapshots(previous, current)

    assert report.has_changes is False
    assert report.should_create_summary is False
    assert report.should_create_summary_for(True) is True
    assert not report.matches_summary_webhook_triggers(frozenset(SummaryWebhookTrigger))


@pytest.mark.parametrize(("updates", "id_only"), [
    ({"spotify_id": "new"}, True),
    ({"uri": "spotify:track:new"}, True),
    ({"spotify_id": "new", "uri": "spotify:track:new", "linked_from_id": "old"}, True),
    ({"spotify_id": "new", "uri": "spotify:track:new", "album": "New Album"}, False),
])
def test_summary_webhook_distinguishes_id_only_from_other_metadata(updates, id_only) -> None:
    track = make_entry(436, "old")
    report = compare_snapshots(make_snapshot(track), make_snapshot(replace(track, **updates)))

    assert report.matches_summary_webhook_triggers(frozenset({SummaryWebhookTrigger.ID_ONLY})) is id_only
    assert report.matches_summary_webhook_triggers(frozenset({SummaryWebhookTrigger.CHANGED})) is not id_only


def test_relinked_track_shows_as_changed_not_added_removed() -> None:
    """When Spotify relinks a track to a new ID but name+artists stay the same,
    it should appear as Changed (not as a Remove + Add pair)."""
    previous = make_snapshot(
        make_entry(0, "old-id", name="No Pasaran!!!", playable=False, restriction="market"),
    )
    current = make_snapshot(
        make_entry(0, "new-id", name="No Pasaran!!!", playable=True),
        fetched_at="2026-03-10T00:00:00Z",
    )

    report = compare_snapshots(previous, current)

    assert len(report.added) == 0
    assert len(report.removed) == 0
    assert len(report.changed) == 1
    assert "spotify_id" in report.changed[0].changed_fields
    assert report.changed[0].before["spotify_id"] == "old-id"
    assert report.changed[0].after["spotify_id"] == "new-id"


def test_relinked_track_detected_as_unavailable_when_applicable() -> None:
    """A relinked track that transitions to unavailable should also appear in unavailable."""
    previous = make_snapshot(
        make_entry(0, "old-id", name="Song", playable=True),
    )
    current = make_snapshot(
        make_entry(0, "new-id", name="Song", playable=False, restriction="market"),
        fetched_at="2026-03-10T00:00:00Z",
    )

    report = compare_snapshots(previous, current)

    assert len(report.added) == 0
    assert len(report.removed) == 0
    assert len(report.changed) == 1
    assert len(report.unavailable) == 1
    assert report.matches_summary_webhook_triggers(frozenset({SummaryWebhookTrigger.UNAVAILABLE}))
    assert not report.matches_summary_webhook_triggers(frozenset({SummaryWebhookTrigger.ID_ONLY}))


def test_different_name_different_id_still_shows_as_added_removed() -> None:
    """Tracks with different IDs AND different names should remain as Add + Remove."""
    previous = make_snapshot(make_entry(0, "old-id", name="Old Song"))
    current = make_snapshot(
        make_entry(0, "new-id", name="New Song"),
        fetched_at="2026-03-10T00:00:00Z",
    )

    report = compare_snapshots(previous, current)

    assert len(report.added) == 1
    assert len(report.removed) == 1
    assert len(report.changed) == 0
