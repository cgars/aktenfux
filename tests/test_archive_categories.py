"""Acceptance tests for category reconciliation using synthetic archived pairs."""
from __future__ import annotations

import json
import os

import pytest
from typer.testing import CliRunner

from aktenfux import archive_routing_move
from aktenfux.archive_check import check_archive
from aktenfux.cli import app
from aktenfux.db import get_document, initialize_db, upsert_document
from tests.test_archive_routing import evidence, pair, snapshot, workspace


def run(config_path, *options, input=None):
    return CliRunner().invoke(
        app, ["reconcile-archive-categories", "--config", str(config_path), *options],
        input=input,
    )


def misfiled(config, name="sample.pdf", **updates):
    source = config.archive_path / "Old" / name
    fields = {"category": "Invoices", "suggested_folder": "Old/2026", **updates}
    document = pair(source, source.stem, **fields)
    return source, config.archive_path / "Invoices" / "2026" / name, document


def test_preview_and_decline_leave_archive_and_index_untouched(workspace, monkeypatch):
    config, config_path = workspace
    misfiled(config)
    before = snapshot(config.base_dir)

    def forbidden(*args, **kwargs):
        pytest.fail("Preview must use only filesystem observations")

    monkeypatch.setattr("aktenfux.db._connect", forbidden)
    monkeypatch.setattr("httpx.Client", forbidden)
    monkeypatch.setattr("aktenfux.pdf_text.extract_text", forbidden)
    preview = run(config_path)
    decline = run(config_path, "--apply", input="n\n")

    for result in (preview, decline):
        assert result.exit_code == 0, result.output
        assert "Old/sample.pdf" in result.output
        assert "Invoices/2026/sample.pdf" in result.output
        assert str(config.base_dir) not in result.output
    assert "Cancelled" in decline.output
    assert snapshot(config.base_dir) == before


def test_apply_preserves_all_artifacts_and_updates_existing_index(workspace):
    config, config_path = workspace
    source, target, document = misfiled(config)
    pdf_before = source.read_bytes()
    sidecar = source.with_suffix(".json")
    data = json.loads(sidecar.read_text())
    data["historical_extension"] = ["keep"]
    sidecar.write_text(json.dumps(data))
    source.with_suffix(".md").write_bytes(b"synthetic note")
    initialize_db(config.sqlite_path)
    upsert_document(config.sqlite_path, document)

    result = run(config_path, "--apply", "--yes")

    assert result.exit_code == 0, result.output
    assert "Moved: 1" in result.output
    assert target.read_bytes() == pdf_before
    assert target.with_suffix(".md").read_bytes() == b"synthetic note"
    assert all(not source.with_suffix(suffix).exists() for suffix in (".pdf", ".json", ".md"))
    assert json.loads(target.with_suffix(".json").read_text()) == {
        **data, "current_path": str(target),
    }
    assert get_document(config.sqlite_path, document.id)["current_path"] == str(target)
    assert not check_archive(config).findings

    before_retry = snapshot(config.base_dir)
    retry = run(config_path, "--apply", "--yes")
    assert retry.exit_code == 0, retry.output
    assert "Moved: 0" in retry.output
    assert snapshot(config.base_dir) == before_retry


def test_collisions_disallowed_categories_and_split_candidates_stay_in_place(workspace):
    config, config_path = workspace
    occupied, target, _ = misfiled(config, "occupied.pdf")
    target.parent.mkdir(parents=True)
    target.with_suffix(".md").write_bytes(b"occupied companion")
    unknown, _, _ = misfiled(config, "unknown.pdf", category="Former Category")
    split, _, _ = misfiled(config, "split.pdf", integrity=evidence(True))
    before = snapshot(config.base_dir)

    result = run(config_path, "--apply", "--yes")

    assert result.exit_code == 1, result.output
    assert "category_preview_collision" in result.output
    assert "category_not_allowed" in result.output
    assert "split" in result.output
    assert occupied.exists() and unknown.exists() and split.exists()
    assert snapshot(config.base_dir) == before


def test_interrupted_publication_resumes_without_exposing_staging_as_archive_pairs(
    workspace, monkeypatch,
):
    config, config_path = workspace
    source, target, _ = misfiled(config)
    publish = archive_routing_move._publish

    def stop_after_pdf(move, artifact):
        publish(move, artifact)
        if artifact.suffix == ".pdf":
            raise OSError("synthetic interruption")

    with monkeypatch.context() as changes:
        changes.setattr(archive_routing_move, "_publish", stop_after_pdf)
        first = run(config_path, "--apply", "--yes")
    assert first.exit_code == 1, first.output
    assert source.exists() and target.exists()
    assert all(
        "payload" not in finding.relative_path.as_posix()
        for finding in check_archive(config).findings
    )

    retry = run(config_path, "--apply", "--yes")
    assert retry.exit_code == 0, retry.output
    assert "Moved: 1" in retry.output
    assert target.with_suffix(".json").exists() and not source.exists()
    assert not config.sqlite_path.exists()


def test_interrupted_cleanup_resumes_after_partial_source_removal(workspace, monkeypatch):
    config, config_path = workspace
    source, target, _ = misfiled(config)
    unlink = type(source).unlink

    def interrupt_sidecar(path, *args, **kwargs):
        if path == source.with_suffix(".json"):
            raise OSError("synthetic cleanup interruption")
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as changes:
        changes.setattr(type(source), "unlink", interrupt_sidecar)
        first = run(config_path, "--apply", "--yes")
    assert first.exit_code == 1, first.output
    assert not source.exists() and source.with_suffix(".json").exists()
    assert target.exists() and target.with_suffix(".json").exists()

    retry = run(config_path, "--apply", "--yes")
    assert retry.exit_code == 0, retry.output
    assert "Moved: 1" in retry.output
    assert not source.with_suffix(".json").exists()
    assert not check_archive(config).findings


def test_two_sources_claiming_same_target_are_both_skipped(workspace):
    config, config_path = workspace
    first, target, _ = misfiled(config)
    second = config.archive_path / "Earlier" / first.name
    pair(second, "second", category="Invoices", suggested_folder="Earlier/2026")
    before = snapshot(config.base_dir)

    result = run(config_path, "--apply", "--yes")

    assert result.exit_code == 1, result.output
    assert result.output.count("category_preview_collision") == 2
    assert not target.exists()
    assert snapshot(config.base_dir) == before


def test_category_destination_rejects_case_aliases_and_links(workspace):
    config, config_path = workspace
    source, target, _ = misfiled(config)
    other = config.base_dir / "outside"
    other.mkdir()
    alias = config.archive_path / "invoices"
    try:
        alias.symlink_to(other, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are unavailable")
    before = snapshot(config.base_dir)

    result = run(config_path, "--apply", "--yes")

    assert result.exit_code == 1, result.output
    assert source.exists() and not target.exists()
    assert snapshot(config.base_dir) == before


def test_byte_identical_replacement_after_apply_revalidation_is_refused(workspace, monkeypatch):
    from aktenfux import archive_categories

    config, config_path = workspace
    source, target, _ = misfiled(config)
    apply_move = archive_categories.move_candidate
    kept = source.with_suffix(".hold")

    def change_file(candidate, settings):
        data = source.read_bytes()
        os.replace(source, kept)
        source.write_bytes(data)
        apply_move(candidate, settings)

    monkeypatch.setattr(archive_categories, "move_candidate", change_file)
    result = run(config_path, "--apply", "--yes")
    assert result.exit_code == 1, result.output
    assert "source identity changed" in result.output
    assert source.read_bytes() == kept.read_bytes()
    assert not target.exists()
