"""Interruption and collision tests for the Archive → Split transition."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest
from pypdf import PdfWriter

from aktenfux import archive_routing_move as routing
from aktenfux.config import AktenfuxConfig
from aktenfux.split import SplitError, get_split_document_snapshot, list_split_documents


@pytest.fixture
def archived_pair(tmp_path):
    config = AktenfuxConfig({"base_dir": str(tmp_path)})
    relative = Path("nested") / "packet.pdf"
    pdf = config.archive_path / relative
    pdf.parent.mkdir(parents=True)
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.write(pdf)
    digest = hashlib.sha256(pdf.read_bytes()).hexdigest()
    metadata = {
        "id": "test-packet",
        "original_path": str(pdf),
        "current_path": str(pdf),
        "sha256": digest,
        "status": "approved",
        "approved_at": "2025-01-02T03:04:05+00:00",
        "suggested_folder": "nested",
        "unknown_field": {"kept": True},
        "document_integrity": {
            "possible_multi_document_scan": True, "suspected_document_count": 2,
            "confidence": 0.4, "reason": "Synthetic evidence", "recommended_action": "manual_review",
        },
    }
    sidecar = pdf.with_suffix(".json")
    sidecar.write_text(json.dumps(metadata), encoding="utf-8")
    markdown = pdf.with_suffix(".md")
    markdown.write_bytes(b"synthetic summary")
    candidate = routing.RouteCandidate(
        relative, metadata["id"], digest, hashlib.sha256(sidecar.read_bytes()).hexdigest(),
        hashlib.sha256(markdown.read_bytes()).hexdigest(),
    )
    return config, candidate, pdf, metadata


def assert_completed(config, source, metadata):
    destination = config.split_path / source.name
    assert hashlib.sha256(destination.read_bytes()).hexdigest() == metadata["sha256"]
    assert destination.with_suffix(".md").read_bytes() == b"synthetic summary"
    assert json.loads(destination.with_suffix(".json").read_bytes()) == {
        **metadata, "current_path": str(destination),
    }
    assert destination.stat().st_nlink == 1
    assert destination.with_suffix(".json").stat().st_nlink == 1
    assert not any(source.with_suffix(suffix).exists() for suffix in (".pdf", ".json", ".md"))
    assert routing.list_pending_candidates(config) == ()


class SimulatedInterruption(BaseException):
    pass


@pytest.mark.parametrize("effect", ["publication", "source_cleanup", "release", "before_commit"])
def test_resume_after_effect_without_a_followup_write(archived_pair, monkeypatch, effect):
    config, candidate, source, metadata = archived_pair
    destination = config.split_path / source.name
    if effect == "publication":
        real_link = routing.os.link

        def interrupt_after_link(stage, target, **kwargs):
            real_link(stage, target, **kwargs)
            if target == destination:
                raise SimulatedInterruption

        with monkeypatch.context() as patch:
            patch.setattr(routing.os, "link", interrupt_after_link)
            with pytest.raises(SimulatedInterruption):
                routing.move_candidate(candidate, config)
        assert not destination.with_suffix(".json").exists()
        assert source.exists()
    else:
        real_unlink = Path.unlink

        def interrupt_after_unlink(path, *args, **kwargs):
            if effect == "before_commit" and path.name == "transition-state.json":
                raise SimulatedInterruption
            real_unlink(path, *args, **kwargs)
            if (
                effect == "source_cleanup" and path == source
                or effect == "release" and path.name == "payload.pdf" and path != source
            ):
                raise SimulatedInterruption

        with monkeypatch.context() as patch:
            patch.setattr(Path, "unlink", interrupt_after_unlink)
            with pytest.raises(SimulatedInterruption):
                routing.move_candidate(candidate, config)

    assert routing.list_pending_candidates(config) == (candidate,)
    assert list_split_documents(config) == []
    with pytest.raises(SplitError, match="not found"):
        get_split_document_snapshot(config, candidate.document_id)
    routing.validate_candidate(candidate, config)
    routing.move_candidate(candidate, config)
    assert_completed(config, source, metadata)
    assert [entry.document_id for entry in list_split_documents(config)] == [candidate.document_id]


def test_matching_collision_during_publication_is_never_adopted(archived_pair, monkeypatch):
    config, candidate, source, _ = archived_pair
    destination = config.split_path / source.name
    real_link = routing.os.link

    def insert_collision(stage, target, **kwargs):
        if target == destination:
            target.write_bytes(source.read_bytes())
        return real_link(stage, target, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(routing.os, "link", insert_collision)
        with pytest.raises(routing.RoutingMoveError, match="collision"):
            routing.move_candidate(candidate, config)

    assert source.exists() and source.with_suffix(".json").exists()
    assert destination.read_bytes() == source.read_bytes()
    assert routing.list_pending_candidates(config) == (candidate,)
    with pytest.raises(routing.RoutingMoveError, match="collision"):
        routing.move_candidate(candidate, config)
    assert not destination.with_suffix(".json").exists()


def test_refuse_corrupted_published_pdf_and_keep_source(archived_pair, monkeypatch):
    config, candidate, source, _ = archived_pair
    destination = config.split_path / source.name
    real_link = routing.os.link

    def interrupt_after_link(stage, target, **kwargs):
        real_link(stage, target, **kwargs)
        if target == destination:
            raise SimulatedInterruption

    with monkeypatch.context() as patch:
        patch.setattr(routing.os, "link", interrupt_after_link)
        with pytest.raises(SimulatedInterruption):
            routing.move_candidate(candidate, config)
    destination.write_bytes(b"changed")
    with pytest.raises(routing.RoutingMoveError, match="hash"):
        routing.move_candidate(candidate, config)
    assert source.exists() and source.with_suffix(".md").exists()
    assert not destination.with_suffix(".json").exists()


@pytest.mark.parametrize("effect", ["initial_draft", "initial_link", "staged_link", "phase_draft"])
def test_resume_with_owned_temporary_residue(archived_pair, monkeypatch, effect):
    config, candidate, source, metadata = archived_pair
    real_link = routing.os.link
    real_replace = Path.replace
    real_unlink = Path.unlink
    journal = "transition-state.json"
    target_name = "payload.pdf" if effect == "staged_link" else journal
    interrupted = False

    def stop_after_link(stage, target, **kwargs):
        nonlocal interrupted
        if target.name == target_name and effect != "phase_draft":
            if effect != "initial_draft":
                real_link(stage, target, **kwargs)
            interrupted = True
            raise SimulatedInterruption
        return real_link(stage, target, **kwargs)

    def stop_before_replace(path, target):
        nonlocal interrupted
        if effect == "phase_draft" and target.name == journal:
            interrupted = True
            raise SimulatedInterruption
        return real_replace(path, target)

    def leave_temporary(path, *args, **kwargs):
        if interrupted and path.name.startswith(f".{target_name}.") and path.suffix == ".tmp":
            raise SimulatedInterruption
        return real_unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(routing.os, "link", stop_after_link)
        patch.setattr(Path, "replace", stop_before_replace)
        patch.setattr(Path, "unlink", leave_temporary)
        with pytest.raises(SimulatedInterruption):
            routing.move_candidate(candidate, config)
    retained_temps = tuple(config.split_path.rglob("*.tmp"))
    assert len(retained_temps) == 1
    expected_pending = () if effect == "initial_draft" else (candidate,)
    assert routing.list_pending_candidates(config) == expected_pending
    routing.validate_candidate(candidate, config)
    assert retained_temps[0].exists()
    routing.move_candidate(candidate, config)
    assert_completed(config, source, metadata)


def test_failed_sqlite_update_preserves_recovery_and_resumes(archived_pair, monkeypatch):
    config, candidate, source, metadata = archived_pair
    config.use_sqlite_index = True
    routing.db.initialize_db(config.sqlite_path)
    document = routing.SidecarDocument.model_validate(metadata)
    routing.db.upsert_document(config.sqlite_path, document)
    with monkeypatch.context() as patch:
        def fail_update(*args, **kwargs):
            raise routing.sqlite3.OperationalError("synthetic busy database")

        patch.setattr(routing.db, "update_status", fail_update)
        with pytest.raises(routing.RoutingMoveError, match="SQLite update failed"):
            routing.move_candidate(candidate, config)

    assert not source.exists()
    assert routing.list_pending_candidates(config) == (candidate,)
    assert list_split_documents(config) == []
    routing.move_candidate(candidate, config)
    assert_completed(config, source, metadata)
    indexed = routing.db.get_document(config.sqlite_path, document.id)
    assert indexed["current_path"] == str(config.split_path / source.name)
    assert indexed["approved_at"] == document.approved_at


def test_invalid_journal_is_explicit_and_never_resumed(archived_pair, monkeypatch):
    config, candidate, source, _ = archived_pair
    with monkeypatch.context() as patch:
        def fail_after_journal(*args):
            raise SimulatedInterruption

        patch.setattr(routing, "_stage", fail_after_journal)
        with pytest.raises(SimulatedInterruption):
            routing.move_candidate(candidate, config)
    journal, = config.split_path.rglob("transition-state.json")
    journal.write_bytes(b'{"candidate": {"archive_relative_path": "../outside.pdf"}}')
    with pytest.raises(routing.RoutingMoveError, match="journal is invalid"):
        routing.list_pending_candidates(config)
    with pytest.raises(routing.RoutingMoveError, match="journal is invalid"):
        routing.move_candidate(candidate, config)
    assert source.exists()


def test_other_process_cannot_also_acquire_the_writer_lock(archived_pair):
    config, candidate, source, metadata = archived_pair
    script = """
import sys
from pathlib import Path
from aktenfux.archive_routing_move import RouteCandidate, RoutingMoveError, move_candidate
from aktenfux.config import AktenfuxConfig

config = AktenfuxConfig({"base_dir": sys.argv[1]})
candidate = RouteCandidate(Path(sys.argv[2]), *sys.argv[3:])
try:
    move_candidate(candidate, config)
except RoutingMoveError as exc:
    if "writer lock" not in str(exc):
        raise
else:
    raise AssertionError("second writer acquired the lock")
"""
    before = [source.with_suffix(suffix).read_bytes() for suffix in (".pdf", ".json", ".md")]
    with routing._lock_operations(config.split_path):
        concurrent = subprocess.run(
            [
                sys.executable, "-c", script, str(config.base_dir),
                str(candidate.archive_relative_path), candidate.document_id, candidate.pdf_sha256,
                candidate.sidecar_sha256, candidate.markdown_sha256,
            ],
            capture_output=True, text=True, timeout=15, check=False,
        )
        assert concurrent.returncode == 0, concurrent.stderr
        assert [source.with_suffix(suffix).read_bytes() for suffix in (".pdf", ".json", ".md")] == before
        assert not (config.split_path / source.name).exists()
        routing.validate_candidate(candidate, config)
        assert routing.list_pending_candidates(config) == ()

    routing.move_candidate(candidate, config)
    assert_completed(config, source, metadata)
