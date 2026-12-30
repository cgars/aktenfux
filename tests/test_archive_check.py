from __future__ import annotations

import os
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from pypdf import PdfWriter
from typer.testing import CliRunner

from aktenfux.archive_check import FindingKind, check_archive
from aktenfux.cli import app
from aktenfux.config import AktenfuxConfig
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


def _pdf(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.write(path)
    return path


def _pair(
    path: Path,
    *,
    category: str | None = "Other",
    suggested_folder: str | None = None,
    suggested_filename: str | None = None,
    **updates,
) -> Path:
    pdf = _pdf(path)
    fields = {
        "id": "synthetic-document",
        "current_path": str(pdf),
        "original_path": str(pdf),
        "sha256": sha256_file(pdf),
        "status": "approved",
        "category": category,
        "suggested_folder": suggested_folder if suggested_folder is not None else category or "",
        "suggested_filename": suggested_filename if suggested_filename is not None else pdf.name,
    }
    fields.update(updates)
    write_sidecar(SidecarDocument(**fields), pdf)
    return pdf


def _snapshot(workspace: Path):
    return {
        path.relative_to(workspace): path.read_bytes() if path.is_file() else None
        for path in workspace.rglob("*")
    }


def test_cli_checks_nested_archive_without_writing_or_calling_services(workspace):
    config, config_path = workspace
    good = _pair(
        config.archive_path / "Invoices" / "2026" / "sample.pdf",
        category="Invoices",
        suggested_folder="Invoices/2026",
    )
    changed = _pair(
        config.archive_path / "Invoices" / "broken [red]  sample.pdf",
        category="Invoices",
        suggested_folder="Invoices",
    )
    changed.write_bytes(changed.read_bytes() + b"\n% changed")
    before = _snapshot(config.base_dir)

    with (
        patch("aktenfux.db._connect") as connect,
        patch("httpx.Client") as http_client,
        patch("aktenfux.pdf_text.extract_text") as extract_text,
    ):
        args = ["archive-check", "--config", str(config_path)]
        runner = CliRunner()
        result = runner.invoke(app, args)
        details = runner.invoke(app, [*args, "--show-paths"])

    for run in (result, details):
        assert run.exit_code == 1, run.output
        assert "PDF candidates: 2" in run.output
        assert "Verified pairs: 1" in run.output
        assert "hash_mismatch: 1" in run.output
        assert str(config.base_dir) not in run.output
    assert good.name not in result.output
    assert changed.name not in result.output
    assert changed.name in details.output
    assert _snapshot(config.base_dir) == before
    connect.assert_not_called()
    http_client.assert_not_called()
    extract_text.assert_not_called()


def test_cli_distinguishes_empty_from_missing_archive(workspace):
    config, config_path = workspace
    args = ["archive-check", "--config", str(config_path)]
    runner = CliRunner()

    empty = runner.invoke(app, args)
    assert empty.exit_code == 0, empty.output
    assert "PDF candidates: 0" in empty.output

    config.archive_path.rmdir()
    missing = runner.invoke(app, args)
    assert missing.exit_code == 2, missing.output
    assert "could not start" in missing.output
    assert "Verified pairs" not in missing.output


def test_cli_verifies_current_sidecar_without_schema_version(workspace):
    config, config_path = workspace
    _pair(
        config.archive_path / "Other" / "sample.pdf",
        category="Other",
        suggested_folder="Other",
    )

    result = CliRunner().invoke(app, ["archive-check", "--config", str(config_path)])

    assert result.exit_code == 0, result.output
    assert "PDF candidates: 1" in result.output
    assert "Verified pairs: 1" in result.output
    assert "Findings: 0" in result.output


def test_reports_incomplete_malformed_and_stale_pairs(workspace):
    config, _ = workspace
    archive = config.archive_path
    _pdf(archive / "pdf-only.pdf")
    (archive / "json-only.json").write_text("{}", encoding="utf-8")
    invalid = _pdf(archive / "invalid.pdf")
    invalid.with_suffix(".json").write_text("{ invalid", encoding="utf-8")
    oversized = _pdf(archive / "oversized.pdf")
    oversized.with_suffix(".json").write_bytes(b" " * (1024 * 1024 + 1))
    _pair(
        archive / "Other" / "old-path.pdf",
        category="Other",
        suggested_folder="Other",
        current_path="old-workspace/old-path.pdf",
        status="review",
    )
    _pair(
        archive / "Other" / "bad-hash.pdf",
        category="Other",
        suggested_folder="Other",
        sha256="unknown",
    )

    result = check_archive(config)

    assert result.pdf_candidates == 5
    assert result.verified_pairs == 0
    assert Counter(f.kind for f in result.findings) == {
        FindingKind.MISSING_SIDECAR: 1,
        FindingKind.MISSING_PDF: 1,
        FindingKind.INVALID_SIDECAR: 2,
        FindingKind.SIDECAR_TOO_LARGE: 1,
        FindingKind.PATH_MISMATCH: 1,
        FindingKind.STATUS_MISMATCH: 1,
    }


@pytest.mark.parametrize("archive_dir", ["../Archive", "nested/Archive", "nested\\Archive"])
def test_cli_rejects_archive_outside_direct_workspace_child(workspace, archive_dir):
    config, config_path = workspace
    config_path.write_text(
        yaml.safe_dump({"base_dir": str(config.base_dir), "archive_dir": archive_dir}),
        encoding="utf-8",
    )

    result = CliRunner().invoke(app, ["archive-check", "--config", str(config_path)])

    assert result.exit_code == 2, result.output
    assert "direct child" in result.output
    assert archive_dir not in result.output


def test_cli_rejects_archive_that_overlaps_review(workspace):
    config, config_path = workspace
    config_path.write_text(
        yaml.safe_dump({"base_dir": str(config.base_dir), "review_dir": "Archive/Review"}),
        encoding="utf-8",
    )
    result = CliRunner().invoke(app, ["archive-check", "--config", str(config_path)])
    assert result.exit_code == 2, result.output
    assert "overlaps another lifecycle directory" in result.output


def test_cli_rejects_linked_archive_root(workspace):
    config, config_path = workspace
    archive = config.archive_path
    outside = config.base_dir / "SyntheticOtherArchive"
    archive.rename(outside)
    try:
        archive.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Directory links are unavailable on this filesystem")

    with patch("aktenfux.archive_check.os.open") as open_file:
        result = CliRunner().invoke(app, ["archive-check", "--config", str(config_path)])

    assert result.exit_code == 2, result.output
    assert "directory without links" in " ".join(result.output.split())
    open_file.assert_not_called()


def test_reports_linked_entries_without_reading_them(workspace):
    config, _ = workspace
    archive = config.archive_path
    outside = _pair(config.base_dir / "outside" / "outside.pdf")
    _pdf(archive / "linked.pdf")
    try:
        (archive / "outside-folder").symlink_to(outside.parent, target_is_directory=True)
        (archive / "linked.json").symlink_to(outside.with_suffix(".json"))
        os.link(outside, archive / "hard-link.pdf")
    except OSError:
        pytest.skip("Links are unavailable on this filesystem")

    with patch("aktenfux.archive_check.os.open") as open_file:
        result = check_archive(config)

    assert result.verified_pairs == 0
    assert {f.relative_path.name for f in result.findings if f.kind == FindingKind.UNSAFE_ENTRY} == {
        "linked.json", "outside-folder", "hard-link.pdf",
    }
    open_file.assert_not_called()


def test_reports_case_ambiguous_companions(workspace):
    config, _ = workspace
    original = _pair(
        config.archive_path / "Other" / "sample.pdf",
        category="Other",
        suggested_folder="Other",
    )
    duplicate = config.archive_path / "Other" / "Sample.json"
    if duplicate.exists():
        pytest.skip("Filesystem does not distinguish case variants")
    duplicate.write_bytes(original.with_suffix(".json").read_bytes())

    result = check_archive(config)
    assert result.verified_pairs == 0
    assert {finding.kind for finding in result.findings} == {FindingKind.AMBIGUOUS_PAIR}


def test_directory_read_failure_is_a_finding_and_other_pairs_continue(workspace):
    config, _ = workspace
    blocked = config.archive_path / "Unavailable"
    blocked.mkdir()
    _pair(
        config.archive_path / "Other" / "sample.pdf",
        category="Other",
        suggested_folder="Other",
    )
    original_iterdir = Path.iterdir

    def iterdir(path):
        if path == blocked:
            raise PermissionError("synthetic test failure")
        return original_iterdir(path)

    with patch.object(Path, "iterdir", iterdir):
        result = check_archive(config)

    assert result.verified_pairs == 1
    assert [(f.kind, f.relative_path) for f in result.findings] == [
        (FindingKind.DIRECTORY_UNAVAILABLE, Path("Unavailable"))
    ]


def test_changing_pdf_is_a_finding(workspace):
    config, _ = workspace
    pdf = _pair(
        config.archive_path / "Other" / "sample.pdf",
        category="Other",
        suggested_folder="Other",
    )
    from aktenfux.storage import sha256_stream

    def change_after_hash(stream):
        digest = sha256_stream(stream)
        with pdf.open("ab") as writer:
            writer.write(b"\n% changed during check")
        return digest

    with patch("aktenfux.archive_check.sha256_stream", side_effect=change_after_hash):
        result = check_archive(config)

    assert result.verified_pairs == 0
    assert [(f.kind, f.relative_path) for f in result.findings] == [
        (FindingKind.UNREADABLE_OR_CHANGED, Path("Other/sample.pdf"))
    ]


def test_reports_invalid_category_and_wrong_category_folder_with_preview(workspace):
    config, _ = workspace
    invalid = _pair(
        config.archive_path / "Invoices" / "invalid-category.pdf",
        category="Legacy",
        suggested_folder="Legacy/Test",
        suggested_filename="invalid-category.pdf",
    )
    wrong = _pair(
        config.archive_path / "Invoices" / "wrong-folder.pdf",
        category="Taxes",
        suggested_folder="Invoices/Test-GmbH",
        suggested_filename="wrong-folder.pdf",
    )

    result = check_archive(config)

    by_kind = Counter(f.kind for f in result.findings)
    assert by_kind[FindingKind.CATEGORY_NOT_ALLOWED] == 1
    assert by_kind[FindingKind.CATEGORY_FOLDER_MISMATCH] == 1
    assert by_kind[FindingKind.PATH_MISMATCH] == 0
    mismatch = next(f for f in result.findings if f.kind == FindingKind.CATEGORY_FOLDER_MISMATCH)
    assert mismatch.relative_path == wrong.relative_to(config.archive_path)
    assert mismatch.preview_relative_path == Path("Taxes/Test-GmbH/wrong-folder.pdf")
    invalid_finding = next(f for f in result.findings if f.kind == FindingKind.CATEGORY_NOT_ALLOWED)
    assert invalid_finding.relative_path == invalid.relative_to(config.archive_path)
    assert invalid_finding.preview_relative_path is None


def test_reports_preview_collision_for_wrong_category_folder(workspace):
    config, _ = workspace
    _pair(
        config.archive_path / "Invoices" / "needs-fix.pdf",
        category="Taxes",
        suggested_folder="Invoices/Client-A",
        suggested_filename="needs-fix.pdf",
    )
    _pair(
        config.archive_path / "Taxes" / "Client-A" / "needs-fix.pdf",
        category="Taxes",
        suggested_folder="Taxes/Client-A",
        suggested_filename="needs-fix.pdf",
    )
    before = _snapshot(config.base_dir)

    result = check_archive(config)

    assert Counter(f.kind for f in result.findings)[FindingKind.CATEGORY_PREVIEW_COLLISION] == 1
    collision = next(f for f in result.findings if f.kind == FindingKind.CATEGORY_PREVIEW_COLLISION)
    assert collision.relative_path == Path("Invoices/needs-fix.pdf")
    assert all(f.preview_relative_path is None for f in result.findings)
    assert _snapshot(config.base_dir) == before


@pytest.mark.parametrize(
    ("sidecar_update", "finding_kind"),
    [
        ({"sha256": "0" * 64}, FindingKind.HASH_MISMATCH),
        ({"status": "review"}, FindingKind.STATUS_MISMATCH),
        ({"current_path": "prior-location.pdf"}, FindingKind.PATH_MISMATCH),
    ],
)
def test_category_preview_requires_a_verified_pair(workspace, sidecar_update, finding_kind):
    config, _ = workspace
    _pair(
        config.archive_path / "Invoices" / "sample.pdf",
        category="Taxes",
        suggested_folder="Invoices/Client",
        **sidecar_update,
    )

    result = check_archive(config)

    assert result.verified_pairs == 0
    assert [finding.kind for finding in result.findings] == [finding_kind]
    assert all(finding.preview_relative_path is None for finding in result.findings)


def test_category_preview_preserves_the_archived_basename(workspace):
    config, _ = workspace
    _pair(
        config.archive_path / "already-renamed.pdf",
        category="Taxes",
        suggested_folder="Invoices/Client",
        suggested_filename="original-suggestion.pdf",
    )

    result = check_archive(config)

    finding, = result.findings
    assert finding.kind == FindingKind.CATEGORY_FOLDER_MISMATCH
    assert finding.preview_relative_path == Path("Taxes/Client/already-renamed.pdf")


@pytest.mark.parametrize("category", [None, "", " Taxes", "taxes"])
def test_archive_category_must_exactly_match_the_allowlist(workspace, category):
    config, _ = workspace
    _pair(config.archive_path / "Invoices" / "sample.pdf", category=category)

    result = check_archive(config)

    finding, = result.findings
    assert finding.kind == FindingKind.CATEGORY_NOT_ALLOWED
    assert finding.preview_relative_path is None


@pytest.mark.parametrize("occupied_name", ["sample.json", "SAMPLE.JSON", "sample.md"])
def test_category_preview_detects_existing_companions(workspace, occupied_name):
    config, _ = workspace
    _pair(
        config.archive_path / "Invoices" / "sample.pdf",
        category="Taxes",
        suggested_folder="Invoices/Client",
    )
    target_folder = config.archive_path / "Taxes" / "Client"
    target_folder.mkdir(parents=True)
    (target_folder / occupied_name).write_bytes(b"synthetic companion")
    before = _snapshot(config.base_dir)

    result = check_archive(config)

    assert any(finding.kind == FindingKind.CATEGORY_PREVIEW_COLLISION for finding in result.findings)
    assert all(finding.preview_relative_path is None for finding in result.findings)
    assert _snapshot(config.base_dir) == before


def test_category_preview_detects_competing_targets(workspace):
    config, _ = workspace
    for wrong_folder in ("Invoices", "Other"):
        _pair(
            config.archive_path / wrong_folder / "sample.pdf",
            category="Taxes",
            suggested_folder=f"{wrong_folder}/Client",
        )

    result = check_archive(config)

    assert {
        finding.relative_path.as_posix()
        for finding in result.findings
        if finding.kind == FindingKind.CATEGORY_PREVIEW_COLLISION
    } == {"Invoices/sample.pdf", "Other/sample.pdf"}
    assert all(finding.preview_relative_path is None for finding in result.findings)


@pytest.mark.parametrize("claimed_directory", ["Client.pdf", "CLIENT.JSON", "Client.md"])
def test_category_preview_detects_file_and_directory_claims(workspace, claimed_directory):
    config, _ = workspace
    _pair(config.archive_path / "Invoices" / "Client.pdf", category="Taxes")
    _pair(
        config.archive_path / "Other" / "nested.pdf",
        category="Taxes",
        suggested_folder=f"Other/{claimed_directory}",
    )
    _pair(config.archive_path / "Invoices" / "other.pdf", category="Taxes")
    before = _snapshot(config.base_dir)

    result = check_archive(config)

    assert {
        finding.relative_path.as_posix()
        for finding in result.findings
        if finding.kind == FindingKind.CATEGORY_PREVIEW_COLLISION
    } == {"Invoices/Client.pdf", "Other/nested.pdf"}
    assert [
        finding.preview_relative_path
        for finding in result.findings
        if finding.preview_relative_path is not None
    ] == [Path("Taxes/other.pdf")]
    assert _snapshot(config.base_dir) == before


def test_category_preview_rejects_a_linked_destination_folder(workspace):
    config, _ = workspace
    _pair(
        config.archive_path / "Invoices" / "sample.pdf",
        category="Taxes",
        suggested_folder="Invoices/Client",
    )
    (config.base_dir / "outside").mkdir()
    try:
        (config.archive_path / "Taxes").symlink_to(
            config.base_dir / "outside", target_is_directory=True
        )
    except OSError:
        pytest.skip("Directory links are unavailable on this filesystem")
    original_iterdir = Path.iterdir

    def iterdir(path):
        assert path != config.archive_path / "Taxes"
        return original_iterdir(path)

    with patch.object(Path, "iterdir", iterdir):
        result = check_archive(config)

    assert any(finding.kind == FindingKind.UNSAFE_ENTRY for finding in result.findings)
    assert any(finding.kind == FindingKind.CATEGORY_PREVIEW_UNAVAILABLE for finding in result.findings)
    assert all(finding.preview_relative_path is None for finding in result.findings)


def test_cli_show_paths_includes_preview_destination(workspace):
    config, config_path = workspace
    _pair(
        config.archive_path / "Invoices" / "preview-me.pdf",
        category="Taxes",
        suggested_folder="Invoices/Client-B",
        suggested_filename="preview-me.pdf",
    )

    result = CliRunner().invoke(
        app,
        ["archive-check", "--config", str(config_path), "--show-paths"],
    )

    assert result.exit_code == 1, result.output
    assert "category_folder_mismatch: 'Invoices/preview-me.pdf'" in result.output
    assert "'Taxes/Client-B/preview-me.pdf'" in result.output
