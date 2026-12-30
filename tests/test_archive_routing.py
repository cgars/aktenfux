"""CLI acceptance tests for reconciliation of existing archive evidence."""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from typer.testing import CliRunner

from aktenfux.cli import app
from aktenfux.config import AktenfuxConfig
from aktenfux.db import initialize_db, upsert_document
from aktenfux.schema import SidecarDocument
from aktenfux.storage import sha256_file, write_sidecar


@pytest.fixture
def workspace(tmp_path):
    settings = {"base_dir": str(tmp_path), "use_sqlite_index": True, "dry_run": False}
    config = AktenfuxConfig(settings)
    config.archive_path.mkdir()
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump(settings), encoding="utf-8")
    return config, config_path


def evidence(multi=False, action="none"):
    return {
        "possible_multi_document_scan": multi,
        "suspected_document_count": 2 if multi else 1,
        "confidence": 0.4,
        "reason": "Synthetic assessment",
        "recommended_action": action,
    }


def pair(path: Path, doc_id: str, integrity=None, **updates):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"%PDF-1.4\nsynthetic test document\n")
    fields = dict(
        id=doc_id, original_path=str(path), current_path=str(path),
        sha256=sha256_file(path), status="approved",
        suggested_folder="Invoices/Nested", suggested_filename=path.name,
        approved_at="2025-01-02T03:04:05+00:00",
    )
    if integrity is not None:
        fields["document_integrity"] = integrity
    fields.update(updates)
    sidecar = SidecarDocument(**fields)
    write_sidecar(sidecar, path)
    return sidecar


def run(config_path, *options, input=None):
    return CliRunner().invoke(
        app, ["reconcile-archive-routing", "--config", str(config_path), *options],
        input=input,
    )


def snapshot(root):
    return {
        str(path.relative_to(root)): (
            ("link", os.readlink(path)) if path.is_symlink()
            else ("dir",) if path.is_dir() else ("file", path.read_bytes())
        )
        for path in root.rglob("*")
    }


def counts(output, **expected):
    for label, count in expected.items():
        assert f"{label}: {count}" in output, output


def test_mixed_dry_run_and_apply_preserve_evidence_and_index(workspace):
    config, config_path = workspace
    archive = config.archive_path
    definitive = archive / "Invoices" / "Nested" / "multi.pdf"
    action = archive / "other.pdf"
    manual = archive / "manual.pdf"
    normal = archive / "normal.pdf"
    legacy = archive / "legacy.pdf"
    first = pair(definitive, "multi-id", evidence(True, "manual_review"))
    second = pair(action, "action-id", evidence(False, "run_split_detection"))
    pair(manual, "manual-id", evidence(False, "manual_review"))
    pair(normal, "normal-id", evidence(False, "none"))
    pair(legacy, "legacy-id")
    initialize_db(config.sqlite_path)
    upsert_document(config.sqlite_path, first)
    before = snapshot(config.base_dir)

    with (
        patch("aktenfux.db._connect", side_effect=AssertionError("dry-run opened database")),
        patch("httpx.Client", side_effect=AssertionError("network")),
        patch("aktenfux.pdf_text.extract_text", side_effect=AssertionError("PDF parsing")),
    ):
        preview = run(config_path)
    assert preview.exit_code == 0, preview.output
    counts(preview.output, Scanned=5, Definitive=2, Ambiguous=1, Unchanged=2)
    for value in ("multi-id", "action-id", "manual-id", "multi.pdf"):
        assert value in preview.output
    assert snapshot(config.base_dir) == before
    assert not config.split_path.exists()

    applied = run(config_path, "--apply", "--yes")
    assert applied.exit_code == 0, applied.output
    for source, original in ((definitive, first), (action, second)):
        destination = config.split_path / source.name
        assert destination.is_file()
        assert not source.exists()
        assert not source.with_suffix(".json").exists()
        moved = json.loads(destination.with_suffix(".json").read_text(encoding="utf-8"))
        assert moved["current_path"] == str(destination)
        assert moved["status"] == "approved"
        for field in ("suggested_folder", "document_integrity", "approved_at", "sha256", "id"):
            assert moved[field] == original.model_dump(mode="json")[field]
    assert manual.exists() and normal.exists() and legacy.exists()
    with sqlite3.connect(config.sqlite_path) as connection:
        row = connection.execute(
            "SELECT current_path, status, approved_at FROM documents WHERE id = ?",
            ("multi-id",),
        ).fetchone()
    assert row == (str(config.split_path / "multi.pdf"), "approved", first.approved_at)
    after = snapshot(config.base_dir)
    again = run(config_path, "--apply", "--yes")
    assert again.exit_code == 0, again.output
    counts(again.output, Scanned=3, Definitive=0, Ambiguous=1, Unchanged=2)
    assert snapshot(config.base_dir) == after


def test_confirmation_declined_does_not_mutate(workspace):
    config, config_path = workspace
    pair(config.archive_path / "multi.pdf", "multi-id", evidence(True))
    before = snapshot(config.base_dir)
    result = run(config_path, "--apply", input="n\n")
    assert result.exit_code == 0, result.output
    assert "multi-id" in result.output
    assert snapshot(config.base_dir) == before
    assert not config.split_path.exists()
    assert not config.sqlite_path.exists()


@pytest.mark.parametrize("damage", ["missing", "invalid", "path", "hash"])
def test_unverifiable_pairs_are_reported_and_never_moved(workspace, damage):
    config, config_path = workspace
    pdf = config.archive_path / "multi.pdf"
    pair(pdf, "multi-id", evidence(True))
    sidecar = pdf.with_suffix(".json")
    if damage == "missing":
        sidecar.unlink()
    elif damage == "invalid":
        sidecar.write_text("{bad", encoding="utf-8")
    else:
        data = json.loads(sidecar.read_text(encoding="utf-8"))
        data["current_path" if damage == "path" else "sha256"] = (
            str(config.base_dir / "elsewhere.pdf") if damage == "path" else "0" * 64
        )
        sidecar.write_text(json.dumps(data), encoding="utf-8")
    before = snapshot(config.base_dir)
    result = run(config_path, "--apply", "--yes")
    assert result.exit_code == 1, result.output
    counts(result.output, **{"Invalid/errors": 1})
    assert snapshot(config.base_dir) == before


@pytest.mark.parametrize("link", ["directory", "pdf", "sidecar"])
def test_links_are_never_followed(workspace, link):
    config, config_path = workspace
    outside = config.base_dir / "outside" / "multi.pdf"
    pair(outside, "outside-id", evidence(True))
    target = config.archive_path / "multi.pdf"
    try:
        if link == "directory":
            (config.archive_path / "linked").symlink_to(outside.parent, target_is_directory=True)
        elif link == "pdf":
            target.symlink_to(outside)
            target.with_suffix(".json").write_bytes(outside.with_suffix(".json").read_bytes())
        else:
            pair(target, "inside-id", evidence(True))
            target.with_suffix(".json").unlink()
            target.with_suffix(".json").symlink_to(outside.with_suffix(".json"))
    except OSError:
        pytest.skip("Symlinks unavailable")
    before = snapshot(config.base_dir)
    result = run(config_path, "--apply", "--yes")
    assert result.exit_code == 1, result.output
    assert "outside-id" not in result.output
    assert snapshot(config.base_dir) == before


@pytest.mark.parametrize("suffix", [".pdf", ".json", ".md"])
def test_destination_collision_never_overwrites(workspace, suffix):
    config, config_path = workspace
    pair(config.archive_path / "nested" / "multi.pdf", "multi-id", evidence(True))
    config.split_path.mkdir()
    collision = config.split_path / ("multi" + suffix)
    collision.write_bytes(b"existing artifact")
    before = snapshot(config.base_dir)
    result = run(config_path, "--apply", "--yes")
    assert result.exit_code == 1, result.output
    assert "multi-id" in result.output
    assert snapshot(config.base_dir) == before


def test_two_candidates_with_same_destination_fail_closed(workspace):
    config, config_path = workspace
    pair(config.archive_path / "one" / "same.pdf", "one-id", evidence(True))
    pair(config.archive_path / "two" / "same.pdf", "two-id", evidence(True))
    before = snapshot(config.base_dir)
    result = run(config_path, "--apply", "--yes")
    assert result.exit_code == 1, result.output
    assert snapshot(config.base_dir) == before


def test_source_changed_at_confirmation_is_not_moved(workspace):
    config, config_path = workspace
    pdf = config.archive_path / "multi.pdf"
    pair(pdf, "multi-id", evidence(True))
    import typer

    def change_then_confirm(*args, **kwargs):
        pdf.write_bytes(pdf.read_bytes() + b"changed")
        return True

    with patch.object(typer, "confirm", side_effect=change_then_confirm) as confirm:
        result = run(config_path, "--apply")
    assert confirm.called, result.output
    assert result.exit_code == 1, result.output
    assert pdf.exists()
    assert not (config.split_path / pdf.name).exists()


def test_missing_archive_is_not_a_successful_empty_scan(workspace):
    config, config_path = workspace
    config.archive_path.rmdir()
    result = run(config_path)
    assert result.exit_code == 2, result.output
    assert not config.archive_path.exists()
    assert not config.sqlite_path.exists()


def test_invalid_configuration_does_not_create_workspace_artifacts(workspace):
    config, config_path = workspace
    config_path.write_text("base_dir: [", encoding="utf-8")
    before = snapshot(config.base_dir)
    result = run(config_path, "--apply", "--yes")
    assert result.exit_code == 2, result.output
    assert snapshot(config.base_dir) == before


def test_preview_reports_nested_location_and_destination(workspace):
    config, config_path = workspace
    pair(config.archive_path / "Invoices" / "2026" / "bundle.pdf", "bundle-id", evidence(True))
    result = run(config_path)
    assert result.exit_code == 0, result.output
    assert "bundle-id" in result.output
    assert "Invoices" in result.output and "2026" in result.output, result.output
    assert "_Split" in result.output and "bundle.pdf" in result.output, result.output


def test_preview_preserves_distinct_destination_spacing(workspace):
    config, config_path = workspace
    pair(config.archive_path / "a  b.pdf", "double-space", evidence(True))
    pair(config.archive_path / "a b.pdf", "single-space", evidence(True))

    result = run(config_path)

    assert result.exit_code == 0, result.output
    assert '"_Split/a  b.pdf"' in result.output
    assert '"_Split/a b.pdf"' in result.output


def test_unverifiable_pair_counts_once_with_each_finding(workspace):
    config, config_path = workspace
    pair(
        config.archive_path / "multi.pdf", "multi-id", evidence(True),
        current_path="prior.pdf", sha256="0" * 64,
    )

    result = run(config_path)

    assert result.exit_code == 1, result.output
    counts(result.output, Scanned=1, **{"Invalid/errors": 1})
    assert "path_mismatch" in result.output
    assert "hash_mismatch" in result.output


def test_identical_source_replacement_at_confirmation_is_refused(workspace):
    config, config_path = workspace
    pdf = config.archive_path / "multi.pdf"
    pair(pdf, "multi-id", evidence(True))
    import typer

    def replace_then_confirm(*args, **kwargs):
        replacement = pdf.with_suffix(".replacement")
        replacement.write_bytes(pdf.read_bytes())
        replacement.replace(pdf)
        return True

    with patch.object(typer, "confirm", side_effect=replace_then_confirm) as confirm:
        result = run(config_path, "--apply")
    assert confirm.called, result.output
    assert result.exit_code == 1, result.output
    assert pdf.exists() and pdf.with_suffix(".json").exists()
    assert not (config.split_path / pdf.name).exists()


def test_existing_split_document_id_under_different_name_is_refused(workspace):
    config, config_path = workspace
    pair(config.archive_path / "multi.pdf", "duplicate-id", evidence(True))
    pair(config.split_path / "different.pdf", "duplicate-id", evidence(True))
    before = snapshot(config.base_dir)
    result = run(config_path, "--apply", "--yes")
    assert result.exit_code == 1, result.output
    assert "duplicate-id" in result.output
    assert snapshot(config.base_dir) == before


def test_replacement_after_plan_comparison_before_move_is_refused(workspace):
    config, config_path = workspace
    pdf = config.archive_path / "multi.pdf"
    pair(pdf, "multi-id", evidence(True))
    import aktenfux.archive_routing as routing

    move_candidate = routing.move_candidate
    replaced = []

    def replace_before_preflight(candidate, cfg):
        replacement = pdf.with_suffix(".replacement")
        replacement.write_bytes(pdf.read_bytes())
        replacement.replace(pdf)
        replaced.append(True)
        return move_candidate(candidate, cfg)

    with patch.object(routing, "move_candidate", side_effect=replace_before_preflight):
        result = run(config_path, "--apply", "--yes")
    assert replaced
    assert result.exit_code == 1, result.output
    assert pdf.exists() and pdf.with_suffix(".json").exists()
    assert not (config.split_path / pdf.name).exists()
