"""Unit tests for src/dedup.py — file-backed store, no network."""

import json
from pathlib import Path

import pytest

from src.dedup import ProcessedIdStore


def test_empty_store_starts_with_no_ids(tmp_path: Path):
    store = ProcessedIdStore(tmp_path / "ids.json")
    assert len(store) == 0
    assert not store.is_processed(123)


def test_mark_persists_id(tmp_path: Path):
    path = tmp_path / "ids.json"
    store = ProcessedIdStore(path)
    store.mark(42)
    assert store.is_processed(42)
    assert path.exists()


def test_mark_survives_reload(tmp_path: Path):
    """A fresh ProcessedIdStore reading the same path must see prior marks."""
    path = tmp_path / "ids.json"
    store1 = ProcessedIdStore(path)
    store1.mark(42)
    store1.mark(99)

    store2 = ProcessedIdStore(path)
    assert store2.is_processed(42)
    assert store2.is_processed(99)
    assert not store2.is_processed(7)
    assert len(store2) == 2


def test_mark_idempotent(tmp_path: Path):
    path = tmp_path / "ids.json"
    store = ProcessedIdStore(path)
    store.mark(42)
    store.mark(42)
    store.mark(42)
    assert len(store) == 1


def test_corrupt_file_starts_empty(tmp_path: Path, caplog):
    """A truncated/garbage JSON file must not crash startup. We log and
    start fresh — losing dedup state is preferable to losing the daemon."""
    path = tmp_path / "ids.json"
    path.write_text("not valid json {{{")

    with caplog.at_level("ERROR"):
        store = ProcessedIdStore(path)

    assert len(store) == 0
    assert "dedup_load_failed" in caplog.text


def test_invalid_payload_starts_empty(tmp_path: Path, caplog):
    """Same recovery path if processed list contains non-int values."""
    path = tmp_path / "ids.json"
    path.write_text(json.dumps({"processed": ["abc", "def"]}))

    with caplog.at_level("ERROR"):
        store = ProcessedIdStore(path)

    assert len(store) == 0
    assert "dedup_load_invalid" in caplog.text


def test_atomic_write_leaves_no_tmp_file(tmp_path: Path):
    """Successful save renames the .tmp file over the target — no .tmp
    artifact should remain in the directory."""
    path = tmp_path / "ids.json"
    store = ProcessedIdStore(path)
    store.mark(42)

    tmp_files = list(tmp_path.glob("*.tmp"))
    assert tmp_files == []


def test_save_format_is_sorted_json(tmp_path: Path):
    """The on-disk format is {'processed': [<sorted ints>]}. Sorted means
    a diff between two snapshots is meaningful (no spurious reorderings)."""
    path = tmp_path / "ids.json"
    store = ProcessedIdStore(path)
    store.mark(99)
    store.mark(42)
    store.mark(77)

    data = json.loads(path.read_text(encoding="utf-8"))
    assert data == {"processed": [42, 77, 99]}


def test_creates_parent_directory_on_save(tmp_path: Path):
    """First-run case: data/ might not exist yet. Save must create it."""
    path = tmp_path / "subdir_that_does_not_exist" / "ids.json"
    store = ProcessedIdStore(path)
    store.mark(42)
    assert path.exists()
