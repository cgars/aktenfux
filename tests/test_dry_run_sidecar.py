"""Tests for dry-run sidecar writing in the processing pipeline."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from aktenfux.config import AktenfuxConfig
from aktenfux.main import ApprovalValidationError, _process_single, approve_document
from aktenfux.schema import DocumentAnalysis, SidecarDocument
from aktenfux.storage import sidecar_path_for


def _make_config(base_dir: Path, dry_run: bool = True) -> AktenfuxConfig:
    return AktenfuxConfig(
        {
            "base_dir": str(base_dir),
            "dry_run": dry_run,
            "use_sqlite_index": False,
        }
    )


def _fake_analysis() -> DocumentAnalysis:
    return DocumentAnalysis(
        document_date="2026-01-15",
        correspondent="Test GmbH",
        document_type="Invoice",
        topic="Software License",
        category="Invoices",
        confidence=0.85,
        suggested_filename="2026-01-15_Test-GmbH_Invoice_Software-License.pdf",
        suggested_folder="Invoices/Test-GmbH/Software",
        summary_short="Test invoice",
        document_integrity={
            "possible_multi_document_scan": False,
            "suspected_document_count": 1,
            "confidence": 0.91,
            "reason": "The document appears to have one consistent sender and topic.",
            "recommended_action": "none",
        },
    )


class TestDryRunSidecar:
    def _make_pdf(self, directory: Path, name: str = "scan.pdf") -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        pdf = directory / name
        pdf.write_bytes(b"%PDF-1.4 fake content")
        return pdf

    @patch("aktenfux.main.analyze_document")
    @patch("aktenfux.main.extract_text", return_value="Some invoice text " * 50)
    def test_dry_run_writes_sidecar_to_dry_run_folder(
        self, mock_extract, mock_analyze, tmp_path
    ):
        mock_analyze.return_value = (_fake_analysis(), [])
        config = _make_config(tmp_path, dry_run=True)
        pdf = self._make_pdf(config.inbox_path)

        _process_single(pdf, config)

        dry_run_dir = config.dry_run_path
        assert dry_run_dir.exists(), "DryRun folder should be created"
        json_files = list(dry_run_dir.glob("*.json"))
        assert len(json_files) == 1, "Exactly one sidecar JSON should be written"
        # current_path inside the sidecar should point to the JSON file itself
        data = json.loads(json_files[0].read_text(encoding="utf-8"))
        assert data["current_path"].endswith(".json")

    @patch("aktenfux.main.analyze_document")
    @patch("aktenfux.main.extract_text", return_value="Some invoice text " * 50)
    def test_dry_run_sidecar_has_dry_run_status(
        self, mock_extract, mock_analyze, tmp_path
    ):
        mock_analyze.return_value = (_fake_analysis(), [])
        config = _make_config(tmp_path, dry_run=True)
        pdf = self._make_pdf(config.inbox_path)

        _process_single(pdf, config)

        json_files = list(config.dry_run_path.glob("*.json"))
        data = json.loads(json_files[0].read_text(encoding="utf-8"))
        assert data["status"] == "dry_run"

    @patch("aktenfux.main.analyze_document")
    @patch("aktenfux.main.extract_text", return_value="Some invoice text " * 50)
    def test_dry_run_does_not_move_pdf(
        self, mock_extract, mock_analyze, tmp_path
    ):
        mock_analyze.return_value = (_fake_analysis(), [])
        config = _make_config(tmp_path, dry_run=True)
        pdf = self._make_pdf(config.inbox_path)

        _process_single(pdf, config)

        assert pdf.exists(), "PDF must not be moved in dry_run mode"
        assert not any(config.review_path.glob("*.pdf")), "Review folder must stay empty"

    @patch("aktenfux.main.analyze_document")
    @patch("aktenfux.main.extract_text", return_value="Some invoice text " * 50)
    def test_non_dry_run_does_not_write_to_dry_run_folder(
        self, mock_extract, mock_analyze, tmp_path
    ):
        mock_analyze.return_value = (_fake_analysis(), [])
        config = _make_config(tmp_path, dry_run=False)
        pdf = self._make_pdf(config.inbox_path)

        _process_single(pdf, config)

        if config.dry_run_path.exists():
            assert not any(config.dry_run_path.glob("*.json")), (
                "No sidecar should be written to dry_run folder in non-dry-run mode"
            )

    @patch("aktenfux.main.analyze_document")
    @patch("aktenfux.main.extract_text", return_value="Some invoice text " * 50)
    def test_processing_marks_non_allowed_category_as_unclassified(
        self, mock_extract, mock_analyze, tmp_path
    ):
        analysis = _fake_analysis()
        analysis.category = "Invoices"
        mock_analyze.return_value = (analysis, [])
        config = _make_config(tmp_path, dry_run=False)
        config.allowed_top_level_categories = ["Taxes"]
        pdf = self._make_pdf(config.inbox_path)

        _process_single(pdf, config)

        reviewed_pdf = config.review_path / analysis.suggested_filename
        sidecar = SidecarDocument.model_validate_json(
            sidecar_path_for(reviewed_pdf).read_text(encoding="utf-8")
        )
        assert sidecar.category is None


@pytest.mark.parametrize(
    ("category_fields", "allowlist", "expected"),
    [
        ({"category": None}, ["Taxes"], None),
        ({}, ["Taxes", "Other"], None),
        ({"category": "Invoices"}, ["Taxes", "Other"], None),
        ({"category": "taxes"}, ["Taxes"], None),
        ({"category": "Other"}, ["Taxes"], None),
        ({"category": "Other"}, ["Taxes", "Other"], "Other"),
    ],
    ids=["null", "missing", "unknown", "wrong-case", "other-not-allowed", "explicit-other"],
)
def test_scan_preserves_reviewable_metadata_and_requires_an_allowed_category(
    tmp_path, monkeypatch, category_fields, allowlist, expected
):
    config = _make_config(tmp_path, dry_run=False)
    config.allowed_top_level_categories = allowlist
    config.inbox_path.mkdir()
    pdf = config.inbox_path / "source.pdf"
    pdf_bytes = b"%PDF-1.4 synthetic document"
    pdf.write_bytes(pdf_bytes)
    analysis = _fake_analysis().model_dump(exclude={"category"})
    analysis.update(category_fields)
    analysis["suggested_folder"] = ""
    expected_response = json.dumps(analysis)
    monkeypatch.setattr("aktenfux.main.extract_text", lambda _: "Synthetic invoice text " * 10)
    with patch(
        "aktenfux.llm._call_ollama",
        side_effect=["A synthetic invoice.", expected_response, expected_response],
    ):
        _process_single(pdf, config)

    reviewed_pdf = config.review_path / analysis["suggested_filename"]
    assert reviewed_pdf.is_file(), "The scan should leave the document in review."
    reviewed_sidecar = sidecar_path_for(reviewed_pdf)
    original_sidecar = reviewed_sidecar.read_bytes()
    sidecar = SidecarDocument.model_validate_json(original_sidecar)
    assert reviewed_pdf.read_bytes() == pdf_bytes
    assert not pdf.exists()
    assert sidecar.status == "review"
    assert sidecar.summary_short == analysis["summary_short"]
    assert sidecar.correspondent == analysis["correspondent"]
    assert sidecar.category == expected

    if expected is None:
        assert any("category" in warning.lower() for warning in sidecar.warnings)
        with pytest.raises(ApprovalValidationError, match="update the sidecar category"):
            approve_document(sidecar.id, config)
        assert reviewed_sidecar.read_bytes() == original_sidecar
        assert reviewed_pdf.read_bytes() == pdf_bytes
        assert not config.archive_path.exists()
    else:
        approve_document(sidecar.id, config)
        archived_pdf, = (config.archive_path / "Other").rglob("*.pdf")
        assert archived_pdf.read_bytes() == pdf_bytes
