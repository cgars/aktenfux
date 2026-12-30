"""Interruption and collision tests for the Archive → Split transition."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from dataclasses import asdict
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
        pdf_seal=routing.SourceSeal.from_stat(pdf.lstat()),
        sidecar_seal=routing.SourceSeal.from_stat(sidecar.lstat()),
        markdown_seal=routing.SourceSeal.from_stat(markdown.lstat()),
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
import json
import sys
from pathlib import Path
from aktenfux.archive_routing_move import RouteCandidate, RoutingMoveError, SourceSeal, move_candidate
from aktenfux.config import AktenfuxConfig

config = AktenfuxConfig({"base_dir": sys.argv[1]})
pdf, sidecar, markdown = (SourceSeal(**json.loads(value)) for value in sys.argv[7:])
candidate = RouteCandidate(
    Path(sys.argv[2]), *sys.argv[3:7], pdf_seal=pdf, sidecar_seal=sidecar, markdown_seal=markdown,
)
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
                json.dumps(asdict(candidate.pdf_seal)), json.dumps(asdict(candidate.sidecar_seal)),
                json.dumps(asdict(candidate.markdown_seal)),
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


def replace_with_identical_bytes(path):
    replacement = path.with_suffix(".replacement")
    replacement.write_bytes(path.read_bytes())
    replacement.replace(path)
    return routing.SourceSeal.from_stat(path.lstat())


@pytest.mark.parametrize("suffix", [".pdf", ".json", ".md"])
def test_identical_replacement_after_locked_preflight_is_preserved(archived_pair, monkeypatch, suffix):
    config, candidate, source, _ = archived_pair
    original_start = routing._start
    victim = source.with_suffix(suffix)
    replacement_seal = None

    def replace_after_start(move):
        nonlocal replacement_seal
        original_start(move)
        replacement_seal = replace_with_identical_bytes(victim)

    monkeypatch.setattr(routing, "_start", replace_after_start)
    with pytest.raises(routing.RoutingMoveError, match="identity changed"):
        routing.move_candidate(candidate, config)
    assert routing.SourceSeal.from_stat(victim.lstat()) == replacement_seal
    assert not (config.split_path / source.name).exists()
    assert routing.list_pending_candidates(config) == (candidate,)


def test_resume_rejects_identical_source_replacement(archived_pair, monkeypatch):
    config, candidate, source, _ = archived_pair
    with monkeypatch.context() as patch:
        def stop(*args):
            raise SimulatedInterruption

        patch.setattr(routing, "_stage", stop)
        with pytest.raises(SimulatedInterruption):
            routing.move_candidate(candidate, config)

    replacement = replace_with_identical_bytes(source)
    pending, = routing.list_pending_candidates(config)
    assert pending == candidate
    with pytest.raises(routing.RoutingMoveError, match="identity changed"):
        routing.move_candidate(pending, config)
    assert routing.SourceSeal.from_stat(source.lstat()) == replacement


def test_identical_replacement_after_cleanup_read_is_preserved(archived_pair, monkeypatch):
    config, candidate, source, _ = archived_pair
    original_verify = routing._verify_source
    original_cleanup = routing._clean_sources
    replacement = None

    def clean_with_replacement(move, active_config):
        with monkeypatch.context() as patch:
            patch.setattr(routing, "_verify_source", replace_after_verify)
            original_cleanup(move, active_config)

    def replace_after_verify(move, artifact):
        nonlocal replacement
        metadata = original_verify(move, artifact)
        if move.journal.phase == "cleaning" and artifact.source == source and replacement is None:
            replacement = replace_with_identical_bytes(source)
        return metadata

    monkeypatch.setattr(routing, "_clean_sources", clean_with_replacement)
    with pytest.raises(routing.RoutingMoveError, match="source changed before cleanup|identity changed"):
        routing.move_candidate(candidate, config)
    assert routing.SourceSeal.from_stat(source.lstat()) == replacement
    assert routing.list_pending_candidates(config) == (candidate,)


def test_missing_source_after_publication_stays_in_publishing_recovery(archived_pair, monkeypatch):
    config, candidate, source, _ = archived_pair
    verify_destinations = routing._verify_destinations
    relocated = source.with_suffix(".hold")

    def relocate_after_published(move, *, required):
        verify_destinations(move, required=required)
        if required and move.journal.phase == "publishing":
            source.rename(relocated)

    monkeypatch.setattr(routing, "_verify_destinations", relocate_after_published)
    with pytest.raises(routing.RoutingMoveError, match="source artifact disappeared"):
        routing.move_candidate(candidate, config)

    journal, = config.split_path.rglob("transition-state.json")
    assert json.loads(journal.read_text(encoding="utf-8"))["phase"] == "publishing"
    assert source.with_suffix(".json").exists()
    assert source.with_suffix(".md").exists()
    assert relocated.exists()
    assert list_split_documents(config) == []


def test_legacy_journal_cannot_authorize_source_cleanup(archived_pair, monkeypatch):
    config, candidate, source, _ = archived_pair
    with monkeypatch.context() as patch:
        def stop(*args):
            raise SimulatedInterruption

        patch.setattr(routing, "_stage", stop)
        with pytest.raises(SimulatedInterruption):
            routing.move_candidate(candidate, config)
    journal, = config.split_path.rglob("transition-state.json")
    contents = json.loads(journal.read_text(encoding="utf-8"))
    contents["version"] = 1
    for name in ("pdf_seal", "sidecar_seal", "markdown_seal"):
        del contents["candidate"][name]
    journal.write_text(json.dumps(contents), encoding="utf-8")
    with pytest.raises(routing.RoutingMoveError, match="version 1 has no source identity seals"):
        routing.list_pending_candidates(config)
    with pytest.raises(routing.RoutingMoveError, match="version 1 has no source identity seals"):
        routing.move_candidate(candidate, config)
    assert source.exists()
