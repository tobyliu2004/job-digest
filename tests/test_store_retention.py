"""Seen-keys must outlive the postings they cover.

Summer-internship postings stay listed for most of a year. A key pruned while
its posting is still open makes that posting "new" again and re-sends it.
"""

from datetime import datetime, timedelta, timezone

from src.store import RETENTION_DAYS, SeenStore


def _stamp(days_ago):
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()


def test_a_key_from_last_july_survives_into_spring(tmp_path):
    store = SeenStore(tmp_path / "seen.json")
    store.add(["gh:acme:1"], when=_stamp(270))   # July -> April
    store.save()
    assert SeenStore(tmp_path / "seen.json").has_any(["gh:acme:1"])


def test_retention_covers_a_full_recruiting_cycle():
    assert RETENTION_DAYS >= 365


def test_truly_ancient_keys_are_still_pruned(tmp_path):
    store = SeenStore(tmp_path / "seen.json")
    store.add(["gh:acme:old"], when=_stamp(RETENTION_DAYS + 5))
    store.add(["gh:acme:new"])
    store.save()
    reloaded = SeenStore(tmp_path / "seen.json")
    assert not reloaded.has_any(["gh:acme:old"])
    assert reloaded.has_any(["gh:acme:new"])
