"""Tests for the --all flag on the approve and reject CLI commands."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from typer.testing import CliRunner

from aktenfux.cli import app
from aktenfux.config import AktenfuxConfig
from aktenfux.main import approve_document
from aktenfux.schema import SidecarDocument
from aktenfux.storage import read_sidecar, sha256_file
from aktenfux.workbench import create_app

runner = CliRunner()


def _make_config(base_dir: Path) -> AktenfuxConfig:
    """Return a non-dry-run config rooted at *base_dir*."""
    return AktenfuxConfig(
        {
            "base_dir": str(base_dir),
            "dry_run": False,
            "use_sqlite_index": False,
        }
    )


def _write_sidecar(
    directory: Path,
    pdf_name: str,
    doc_id: str,
    *,
    document_integrity: dict[str, object] | None = None,
    category: str = "Other",
    suggested_folder: str | None = None,
) -> Path:
    """Create a minimal PDF and its sidecar JSON in *directory*."""
    directory.mkdir(parents=True, exist_ok=True)
    pdf = directory / pdf_name
    pdf.write_bytes(b"%PDF-1.4 fake")

    sidecar_kwargs = {}
    if document_integrity is not None:
        sidecar_kwargs["document_integrity"] = document_integrity

    sidecar_data = SidecarDocument(
        id=doc_id,
        original_path=str(pdf),
        current_path=str(pdf),
        sha256="a" * 64,
        suggested_filename=pdf_name,
        category=category,
        suggested_folder=suggested_folder if suggested_folder is not None else category,
        status="review",
        **sidecar_kwargs,
    )
    pdf.with_suffix(".json").write_text(
        sidecar_data.model_dump_json(indent=2), encoding="utf-8"
    )
    return pdf


# ---------------------------------------------------------------------------
# approve --all
# ---------------------------------------------------------------------------


class TestApproveAll:
    def test_approves_all_documents(self, tmp_path):
        cfg = _make_config(tmp_path)
        review_dir = cfg.review_path
        _write_sidecar(review_dir, "doc1.pdf", "aaaa000000000001")
        _write_sidecar(review_dir, "doc2.pdf", "bbbb000000000002")

        with patch("aktenfux.cli._load_config", return_value=cfg):
            result = runner.invoke(app, ["approve", "--all"])

        assert result.exit_code == 0, result.output
        assert "aaaa000000000001" in result.output
        assert "bbbb000000000002" in result.output
        # Documents should have moved out of _Review
        assert not (review_dir / "doc1.pdf").exists()
        assert not (review_dir / "doc2.pdf").exists()
        assert (cfg.archive_path / "Other" / "doc1.pdf").exists()
        assert (cfg.archive_path / "Other" / "doc2.pdf").exists()


    def test_approve_all_routes_split_recommendations_to_split_folder(self, tmp_path):
        cfg = _make_config(tmp_path)
        review_dir = cfg.review_path
        _write_sidecar(review_dir, "normal.pdf", "normal000000001")
        _write_sidecar(
            review_dir,
            "split.pdf",
            "split00000000002",
            document_integrity={
                "possible_multi_document_scan": True,
                "suspected_document_count": 2,
                "confidence": 0.93,
                "reason": "The scan appears to contain two separate letters.",
                "recommended_action": "run_split_detection",
            },
        )

        with patch("aktenfux.cli._load_config", return_value=cfg):
            result = runner.invoke(app, ["approve", "--all"])

        assert result.exit_code == 0, result.output
        assert "normal000000001" in result.output
        assert "split00000000002" in result.output
        assert (cfg.archive_path / "Other" / "normal.pdf").exists()
        assert (cfg.split_path / "split.pdf").exists()
        assert not (cfg.archive_path / "split.pdf").exists()
        assert not (review_dir / "normal.pdf").exists()
        assert not (review_dir / "split.pdf").exists()

    def test_approve_split_recommendation_moves_document_to_split_folder(self, tmp_path):
        cfg = _make_config(tmp_path)
        review_dir = cfg.review_path
        _write_sidecar(
            review_dir,
            "split-me.pdf",
            "split00000000001",
            document_integrity={
                "possible_multi_document_scan": True,
                "suspected_document_count": 2,
                "confidence": 0.92,
                "reason": "Two distinct documents appear in this scan.",
                "recommended_action": "run_split_detection",
            },
        )

        approve_document("split00000000001", cfg)

        split_pdf = cfg.split_path / "split-me.pdf"
        assert split_pdf.exists()
        assert not (cfg.archive_path / "split-me.pdf").exists()
        moved_sidecar = read_sidecar(split_pdf)
        assert moved_sidecar is not None
        assert moved_sidecar.status == "approved"
        assert moved_sidecar.current_path == str(split_pdf)

    def test_approve_manual_review_with_possible_multi_document_moves_to_split_folder(self, tmp_path):
        cfg = _make_config(tmp_path)
        review_dir = cfg.review_path
        _write_sidecar(
            review_dir,
            "possible-multi.pdf",
            "split00000000003",
            document_integrity={
                "possible_multi_document_scan": True,
                "suspected_document_count": 2,
                "confidence": 0.55,
                "reason": "Low confidence but could contain multiple documents.",
                "recommended_action": "manual_review",
            },
        )

        approve_document("split00000000003", cfg)

        split_pdf = cfg.split_path / "possible-multi.pdf"
        assert split_pdf.exists()
        assert not (cfg.archive_path / "possible-multi.pdf").exists()
        assert not (review_dir / "possible-multi.pdf").exists()
        moved_sidecar = read_sidecar(split_pdf)
        assert moved_sidecar is not None
        assert moved_sidecar.status == "approved"
        assert moved_sidecar.current_path == str(split_pdf)

    def test_approve_all_routes_possible_multi_document_manual_review_to_split_folder(self, tmp_path):
        cfg = _make_config(tmp_path)
        review_dir = cfg.review_path
        _write_sidecar(
            review_dir,
            "possible-multi-all.pdf",
            "split00000000004",
            document_integrity={
                "possible_multi_document_scan": True,
                "suspected_document_count": 2,
                "confidence": 0.55,
                "reason": "Low confidence but could contain multiple documents.",
                "recommended_action": "manual_review",
            },
        )

        with patch("aktenfux.cli._load_config", return_value=cfg):
            result = runner.invoke(app, ["approve", "--all"])

        assert result.exit_code == 0, result.output
        assert "split00000000004" in result.output
        assert (cfg.split_path / "possible-multi-all.pdf").exists()
        assert not (cfg.archive_path / "possible-multi-all.pdf").exists()
        assert not (review_dir / "possible-multi-all.pdf").exists()

    def test_approve_all_skips_manual_review_without_multi_document_signal(self, tmp_path):
        cfg = _make_config(tmp_path)
        review_dir = cfg.review_path
        _write_sidecar(
            review_dir,
            "manual-only.pdf",
            "manual0000000001",
            document_integrity={
                "possible_multi_document_scan": False,
                "suspected_document_count": 1,
                "confidence": 0.55,
                "reason": "Needs manual review due to low confidence.",
                "recommended_action": "manual_review",
            },
        )

        with patch("aktenfux.cli._load_config", return_value=cfg):
            result = runner.invoke(app, ["approve", "--all"])

        assert result.exit_code == 0, result.output
        assert "Skipped (manual review required): manual0000000001" in result.output
        assert "Approved: manual0000000001" not in result.output
        assert (review_dir / "manual-only.pdf").exists()
        assert (review_dir / "manual-only.json").exists()
        assert not (cfg.archive_path / "manual-only.pdf").exists()
        assert not (cfg.split_path / "manual-only.pdf").exists()

    def test_approve_single_manual_review_without_multi_document_signal_archives(self, tmp_path):
        cfg = _make_config(tmp_path)
        review_dir = cfg.review_path
        _write_sidecar(
            review_dir,
            "manual-single.pdf",
            "manual0000000004",
            document_integrity={
                "possible_multi_document_scan": False,
                "suspected_document_count": 1,
                "confidence": 0.5,
                "reason": "Low confidence requires manual review.",
                "recommended_action": "manual_review",
            },
        )

        with patch("aktenfux.cli._load_config", return_value=cfg):
            result = runner.invoke(app, ["approve", "manual0000000004"])

        assert result.exit_code == 0, result.output
        assert "Approved: manual0000000004" in result.output
        assert not (review_dir / "manual-single.pdf").exists()
        assert (cfg.archive_path / "Other" / "manual-single.pdf").exists()
        assert not (cfg.split_path / "manual-single.pdf").exists()

    def test_approve_all_mixed_batch_routes_and_skips_correctly(self, tmp_path):
        cfg = _make_config(tmp_path)
        review_dir = cfg.review_path
        _write_sidecar(review_dir, "normal-mixed.pdf", "normal0000000001")
        _write_sidecar(
            review_dir,
            "possible-mixed.pdf",
            "split00000000005",
            document_integrity={
                "possible_multi_document_scan": True,
                "suspected_document_count": 2,
                "confidence": 0.55,
                "reason": "Low confidence but possible multi-document scan.",
                "recommended_action": "manual_review",
            },
        )
        _write_sidecar(
            review_dir,
            "manual-mixed.pdf",
            "manual0000000002",
            document_integrity={
                "possible_multi_document_scan": False,
                "suspected_document_count": 1,
                "confidence": 0.4,
                "reason": "Insufficient confidence; manual review required.",
                "recommended_action": "manual_review",
            },
        )

        with patch("aktenfux.cli._load_config", return_value=cfg):
            result = runner.invoke(app, ["approve", "--all"])

        assert result.exit_code == 0, result.output
        assert (cfg.archive_path / "Other" / "normal-mixed.pdf").exists()
        assert (cfg.split_path / "possible-mixed.pdf").exists()
        assert (review_dir / "manual-mixed.pdf").exists()
        assert "Approved: normal0000000001" in result.output
        assert "Approved: split00000000005" in result.output
        assert "Skipped (manual review required): manual0000000002" in result.output
        assert "Approved: manual0000000002" not in result.output

    def test_approve_all_dry_run_mixed_batch_keeps_files_and_matches_routing(self, tmp_path):
        cfg = _make_config(tmp_path)
        cfg.dry_run = True
        review_dir = cfg.review_path
        _write_sidecar(review_dir, "normal-dry.pdf", "normal0000000002")
        _write_sidecar(
            review_dir,
            "possible-dry.pdf",
            "split00000000006",
            document_integrity={
                "possible_multi_document_scan": True,
                "suspected_document_count": 2,
                "confidence": 0.55,
                "reason": "Low confidence but possible multi-document scan.",
                "recommended_action": "manual_review",
            },
        )
        _write_sidecar(
            review_dir,
            "manual-dry.pdf",
            "manual0000000003",
            document_integrity={
                "possible_multi_document_scan": False,
                "suspected_document_count": 1,
                "confidence": 0.4,
                "reason": "Insufficient confidence; manual review required.",
                "recommended_action": "manual_review",
            },
        )

        with patch("aktenfux.cli._load_config", return_value=cfg):
            result = runner.invoke(app, ["approve", "--all"])

        assert result.exit_code == 0, result.output
        assert "Would be approved: normal0000000002" in result.output
        assert "Would be approved: split00000000006" in result.output
        assert "Skipped (manual review required): manual0000000003" in result.output
        assert "Would be approved: manual0000000003" not in result.output
        assert (review_dir / "normal-dry.pdf").exists()
        assert (review_dir / "possible-dry.pdf").exists()
        assert (review_dir / "manual-dry.pdf").exists()
        assert not (cfg.archive_path / "normal-dry.pdf").exists()
        assert not (cfg.split_path / "possible-dry.pdf").exists()

    def test_approved_nested_archive_suggestion_is_visible_to_workbench(self, tmp_path):
        cfg = _make_config(tmp_path)
        cfg.review_path.mkdir(parents=True)
        source_pdf = cfg.review_path / "energy-bundle.pdf"
        writer = PdfWriter()
        for _ in range(6):
            writer.add_blank_page(width=595, height=842)
        with source_pdf.open("wb") as stream:
            writer.write(stream)
        sidecar = SidecarDocument(
            id="splitnested00001",
            original_path=str(source_pdf),
            current_path=str(source_pdf),
            sha256=sha256_file(source_pdf),
            suggested_folder="Invoices/Nordlicht-Energie",
            suggested_filename="2026-10-15_Nordlicht-Energie_Rechnung.pdf",
            status="review",
            document_integrity={
                "possible_multi_document_scan": True,
                "suspected_document_count": 2,
                "confidence": 0.97,
                "reason": "Two unrelated documents are present.",
                "recommended_action": "run_split_detection",
            },
        )
        source_pdf.with_suffix(".json").write_text(
            sidecar.model_dump_json(indent=2), encoding="utf-8"
        )

        approve_document(sidecar.id, cfg)

        staged_pdf = cfg.split_path / sidecar.suggested_filename
        assert staged_pdf.is_file()
        assert not (cfg.split_path / sidecar.suggested_folder).exists()
        staged_sidecar = read_sidecar(staged_pdf)
        assert staged_sidecar is not None
        assert staged_sidecar.current_path == str(staged_pdf)
        assert staged_sidecar.suggested_folder == sidecar.suggested_folder
        with TestClient(
            create_app(cfg), base_url="http://127.0.0.1:8000"
        ) as client:
            response = client.get("/api/split/documents")
            assert response.status_code == 200, response.text
            assert [document["id"] for document in response.json()] == [sidecar.id]

    def test_approve_routes_valid_category_even_when_suggested_folder_top_level_differs(self, tmp_path):
        cfg = _make_config(tmp_path)
        review_dir = cfg.review_path
        _write_sidecar(
            review_dir,
            "category-route.pdf",
            "category000000001",
            category="Taxes",
            suggested_folder="Invoices/Test-GmbH",
        )

        approve_document("category000000001", cfg)

        assert (cfg.archive_path / "Taxes" / "Test-GmbH" / "category-route.pdf").exists()
        assert not (cfg.archive_path / "Invoices" / "Test-GmbH" / "category-route.pdf").exists()

    def test_approve_all_routes_existing_review_sidecar_by_validated_category(self, tmp_path):
        cfg = _make_config(tmp_path)
        review_dir = cfg.review_path
        _write_sidecar(
            review_dir,
            "bulk-route.pdf",
            "category000000002",
            category="Taxes",
            suggested_folder="Invoices/Test-GmbH",
        )

        with patch("aktenfux.cli._load_config", return_value=cfg):
            result = runner.invoke(app, ["approve", "--all"])

        assert result.exit_code == 0, result.output
        assert (cfg.archive_path / "Taxes" / "Test-GmbH" / "bulk-route.pdf").exists()
        assert not (cfg.archive_path / "Invoices" / "Test-GmbH" / "bulk-route.pdf").exists()

    def test_approve_rejects_unknown_category_when_other_not_allowed(self, tmp_path):
        cfg = _make_config(tmp_path)
        cfg.allowed_top_level_categories = ["Taxes"]
        review_dir = cfg.review_path
        _write_sidecar(
            review_dir,
            "unknown-category.pdf",
            "category000000003",
            category="Invoices",
            suggested_folder="Invoices/Test-GmbH",
        )

        with patch("aktenfux.cli._load_config", return_value=cfg):
            result = runner.invoke(app, ["approve", "category000000003"])

        assert result.exit_code == 1, result.output
        assert "is not allowed" in result.output
        assert "config.yaml" in result.output
        assert "update the sidecar category" in result.output
        assert (review_dir / "unknown-category.pdf").exists()
        assert not any(cfg.archive_path.rglob("unknown-category.pdf"))

    def test_approve_all_skips_unknown_category_and_continues(self, tmp_path):
        cfg = _make_config(tmp_path)
        cfg.allowed_top_level_categories = ["Taxes"]
        review_dir = cfg.review_path
        _write_sidecar(
            review_dir,
            "blocked.pdf",
            "category000000004",
            category="Invoices",
            suggested_folder="Invoices/Blocked",
        )
        _write_sidecar(
            review_dir,
            "accepted.pdf",
            "category000000005",
            category="Taxes",
            suggested_folder="Taxes/Accepted",
        )

        with patch("aktenfux.cli._load_config", return_value=cfg):
            result = runner.invoke(app, ["approve", "--all"])

        assert result.exit_code == 0, result.output
        assert "Skipped (approval blocked): category000000004" in result.output
        assert (review_dir / "blocked.pdf").exists()
        assert not any(cfg.archive_path.rglob("blocked.pdf"))
        assert not (review_dir / "accepted.pdf").exists()
        assert (cfg.archive_path / "Taxes" / "Accepted" / "accepted.pdf").exists()

    def test_approve_accepts_other_only_when_other_is_allowed(self, tmp_path):
        cfg = _make_config(tmp_path)
        cfg.allowed_top_level_categories = ["Taxes", "Other"]
        review_dir = cfg.review_path
        _write_sidecar(
            review_dir,
            "other-valid.pdf",
            "category000000006",
            category="Other",
            suggested_folder="Invoices/Test-GmbH",
        )

        approve_document("category000000006", cfg)

        assert (cfg.archive_path / "Other" / "Test-GmbH" / "other-valid.pdf").exists()
        assert not (review_dir / "other-valid.pdf").exists()

    @pytest.mark.parametrize("bulk", [False, True], ids=["single", "bulk"])
    def test_approval_keeps_legacy_sidecar_without_explicit_category_in_review(self, tmp_path, bulk):
        cfg = _make_config(tmp_path)
        cfg.allowed_top_level_categories = ["Taxes", "Other"]
        document_id = "legacy0000000001"
        pdf = _write_sidecar(cfg.review_path, "legacy.pdf", document_id)
        sidecar = pdf.with_suffix(".json")
        payload = json.loads(sidecar.read_text(encoding="utf-8"))
        del payload["category"]
        sidecar.write_text(json.dumps(payload), encoding="utf-8")
        original_sidecar = sidecar.read_bytes()

        with patch("aktenfux.cli._load_config", return_value=cfg):
            result = runner.invoke(app, ["approve", "--all" if bulk else document_id])

        assert result.exit_code == (0 if bulk else 1), result.output
        assert "update the sidecar category" in result.output
        assert pdf.is_file() and sidecar.read_bytes() == original_sidecar
        assert not cfg.archive_path.exists()

    def test_approval_revalidates_legacy_category_against_current_config(self, tmp_path):
        cfg = _make_config(tmp_path)
        cfg.allowed_top_level_categories = ["Taxes", "Other"]
        document_id = "legacy0000000002"
        pdf = _write_sidecar(cfg.review_path, "legacy.pdf", document_id, category="Taxes ")
        sidecar = pdf.with_suffix(".json")
        original_sidecar = sidecar.read_bytes()

        with patch("aktenfux.cli._load_config", return_value=cfg):
            result = runner.invoke(app, ["approve", document_id])

        assert result.exit_code == 1, result.output
        assert "is not allowed" in result.output
        assert pdf.is_file() and sidecar.read_bytes() == original_sidecar
        assert not cfg.archive_path.exists()

    def test_archive_approval_preserves_a_preexisting_sidecar(self, tmp_path):
        cfg = _make_config(tmp_path)
        document_id = "archive000000001"
        pdf = _write_sidecar(cfg.review_path, "letter.pdf", document_id, category="Taxes")
        category = cfg.archive_path / "Taxes"
        category.mkdir(parents=True)
        existing_sidecar = category / "letter.json"
        existing_sidecar.write_bytes(b'{"synthetic": "original sidecar"}')

        with patch("aktenfux.cli._load_config", return_value=cfg):
            result = runner.invoke(app, ["approve", document_id])

        assert result.exit_code == 0, result.output
        assert existing_sidecar.read_bytes() == b'{"synthetic": "original sidecar"}'
        assert not pdf.exists() and not (category / pdf.name).exists()
        archived_pdf = category / "letter_001.pdf"
        assert archived_pdf.is_file()
        assert read_sidecar(archived_pdf).current_path == str(archived_pdf)

    def test_empty_review_prints_message(self, tmp_path):
        cfg = _make_config(tmp_path)
        cfg.review_path.mkdir(parents=True, exist_ok=True)

        with patch("aktenfux.cli._load_config", return_value=cfg):
            result = runner.invoke(app, ["approve", "--all"])

        assert result.exit_code == 0
        assert "No documents" in result.output

    def test_dry_run_does_not_move_files(self, tmp_path):
        cfg = _make_config(tmp_path)
        cfg.dry_run = True
        review_dir = cfg.review_path
        _write_sidecar(review_dir, "doc1.pdf", "cccc000000000003")

        with patch("aktenfux.cli._load_config", return_value=cfg):
            result = runner.invoke(app, ["approve", "--all"])

        assert result.exit_code == 0
        # In dry-run the file must still be in _Review
        assert (review_dir / "doc1.pdf").exists()
        # Dry-run should still report which document would be processed
        assert "cccc000000000003" in result.output


# ---------------------------------------------------------------------------
# reject --all
# ---------------------------------------------------------------------------


class TestRejectAll:
    def test_rejects_all_documents(self, tmp_path):
        cfg = _make_config(tmp_path)
        review_dir = cfg.review_path
        _write_sidecar(review_dir, "doc1.pdf", "dddd000000000004")
        _write_sidecar(review_dir, "doc2.pdf", "eeee000000000005")

        with patch("aktenfux.cli._load_config", return_value=cfg):
            result = runner.invoke(app, ["reject", "--all"])

        assert result.exit_code == 0, result.output
        assert "dddd000000000004" in result.output
        assert "eeee000000000005" in result.output
        # Documents should have moved out of _Review
        assert not (review_dir / "doc1.pdf").exists()
        assert not (review_dir / "doc2.pdf").exists()
        # Documents should be in _Error
        assert (cfg.error_path / "doc1.pdf").exists()
        assert (cfg.error_path / "doc2.pdf").exists()

    def test_empty_review_prints_message(self, tmp_path):
        cfg = _make_config(tmp_path)
        cfg.review_path.mkdir(parents=True, exist_ok=True)

        with patch("aktenfux.cli._load_config", return_value=cfg):
            result = runner.invoke(app, ["reject", "--all"])

        assert result.exit_code == 0
        assert "No documents" in result.output

    def test_dry_run_does_not_move_files(self, tmp_path):
        cfg = _make_config(tmp_path)
        cfg.dry_run = True
        review_dir = cfg.review_path
        _write_sidecar(review_dir, "doc1.pdf", "ffff000000000006")

        with patch("aktenfux.cli._load_config", return_value=cfg):
            result = runner.invoke(app, ["reject", "--all"])

        assert result.exit_code == 0
        # In dry-run the file must still be in _Review
        assert (review_dir / "doc1.pdf").exists()
        # A proposal-only rejection must not create the destination directory.
        assert not cfg.error_path.exists()
        # Dry-run should still report which document would be processed
        assert "ffff000000000006" in result.output

    def test_reject_all_rejects_manual_review_without_multi_document_signal(self, tmp_path):
        cfg = _make_config(tmp_path)
        review_dir = cfg.review_path
        _write_sidecar(
            review_dir,
            "reject-manual-only.pdf",
            "manual0000000005",
            document_integrity={
                "possible_multi_document_scan": False,
                "suspected_document_count": 1,
                "confidence": 0.45,
                "reason": "Insufficient confidence; manual review recommended.",
                "recommended_action": "manual_review",
            },
        )

        with patch("aktenfux.cli._load_config", return_value=cfg):
            result = runner.invoke(app, ["reject", "--all"])

        assert result.exit_code == 0, result.output
        assert "Rejected: manual0000000005" in result.output
        assert not (review_dir / "reject-manual-only.pdf").exists()
        assert (cfg.error_path / "reject-manual-only.pdf").exists()


# ---------------------------------------------------------------------------
# Missing doc_id and no --all → error
# ---------------------------------------------------------------------------


class TestMissingArgument:
    def test_approve_no_id_no_all_exits_with_error(self, tmp_path):
        cfg = _make_config(tmp_path)

        with patch("aktenfux.cli._load_config", return_value=cfg):
            result = runner.invoke(app, ["approve"])

        assert result.exit_code != 0

    def test_reject_no_id_no_all_exits_with_error(self, tmp_path):
        cfg = _make_config(tmp_path)

        with patch("aktenfux.cli._load_config", return_value=cfg):
            result = runner.invoke(app, ["reject"])

        assert result.exit_code != 0
