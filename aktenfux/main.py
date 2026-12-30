"""Core document processing pipeline."""
from __future__ import annotations

import logging
import uuid
from datetime import datetime
from pathlib import Path

from aktenfux.archive_check import ArchiveCheckError, validate_archive_root
from aktenfux.config import AktenfuxConfig
from aktenfux.filenames import (
    category_scoped_archive_folder,
    category_to_archive_folder,
    make_suggested_filename,
    make_suggested_folder,
    resolve_collision,
)
from aktenfux.llm import analyze_document
from aktenfux.pdf_metadata import write_pdf_metadata
from aktenfux.pdf_text import extract_text, has_usable_text, is_ignored_file, truncate_text
from aktenfux.schema import SidecarDocument, SplitBoundarySuggestion, SplitPlan, SplitResult
from aktenfux.storage import (
    assert_within_base,
    markdown_path_for,
    move_file_with_sidecar,
    read_sidecar,
    sha256_file,
    sidecar_path_for,
    write_markdown_summary,
    write_sidecar,
)

logger = logging.getLogger(__name__)

# Length of the hex document ID (128-bit UUID → 32 hex chars; we use 16).
_DOC_ID_LENGTH = 16


class ApprovalValidationError(ValueError):
    """Approval cannot proceed until sidecar category data is fixed."""


def _generate_id() -> str:
    return uuid.uuid4().hex[:_DOC_ID_LENGTH]


def process_inbox(config: AktenfuxConfig) -> None:
    """Process all PDFs currently in the inbox folder."""
    inbox = config.inbox_path
    logger.debug(
        "process_inbox config: base_dir=%s ollama_url=%s model=%s timeout=%.0fs "
        "max_chars=%d language=%s dry_run=%s",
        config.base_dir,
        config.ollama_url,
        config.ollama_model,
        config.ollama_timeout,
        config.max_chars_for_llm,
        config.language,
        config.dry_run,
    )
    if not inbox.exists():
        logger.warning("Inbox folder does not exist: %s", inbox)
        return

    pdfs = [p for p in sorted(inbox.glob("*.pdf")) if not is_ignored_file(p)]
    if not pdfs:
        logger.info("No PDFs found in inbox: %s", inbox)
        return

    logger.info("Found %d PDF(s) in inbox.", len(pdfs))

    try:
        import aktenfux.db as db  # noqa: PLC0415
        if config.use_sqlite_index:
            db.initialize_db(config.sqlite_path)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not initialize SQLite: %s", exc)

    from aktenfux.split import SplitError, is_split_output_pending  # noqa: PLC0415

    for pdf in pdfs:
        try:
            if is_split_output_pending(pdf, inbox):
                logger.info("Skipping incomplete split output: %s", pdf.name)
                continue
        except SplitError as exc:
            logger.error("Inbox scan stopped: split publish state is unsafe: %s", exc)
            return
        try:
            _process_single(pdf, config)
        except Exception as exc:  # noqa: BLE001
            logger.error("Failed to process %s: %s", pdf.name, exc)
            if not config.dry_run:
                _move_to_error(pdf, config, reason=str(exc))


def _process_single(pdf: Path, config: AktenfuxConfig) -> None:
    logger.info("Processing: %s", pdf.name)

    # --- Extract OCR text ---
    ocr_text = extract_text(pdf)
    if not has_usable_text(ocr_text):
        logger.warning("No usable OCR text in %s", pdf.name)
        if config.dry_run:
            logger.info("[DRY-RUN] Would move %s to _Error (no OCR text).", pdf.name)
        else:
            _move_to_error(pdf, config, reason="No usable OCR text found.")
        return

    truncated = truncate_text(ocr_text, config.max_chars_for_llm)
    if len(truncated) < len(ocr_text):
        logger.debug(
            "Text truncated for LLM: original=%d chars → %d chars (limit=%d)",
            len(ocr_text),
            len(truncated),
            config.max_chars_for_llm,
        )

    # --- Compute SHA-256 ---
    file_hash = sha256_file(pdf)
    logger.debug("SHA-256 for %s: %s", pdf.name, file_hash)

    warnings: list[str] = []

    # --- Duplicate check (SQLite) ---
    if config.use_sqlite_index:
        try:
            import aktenfux.db as db  # noqa: PLC0415
            existing = db.find_by_sha256(config.sqlite_path, file_hash)
            if existing:
                logger.warning(
                    "Duplicate detected for %s (sha256=%s, existing id=%s).",
                    pdf.name,
                    file_hash,
                    existing["id"],
                )
                warnings.append(
                    f"Duplicate detected (sha256={file_hash}, existing id={existing['id']})."
                )
                # Still proceed but add a warning to the sidecar.
        except Exception as exc:  # noqa: BLE001
            logger.warning("Duplicate check failed: %s", exc)

    # --- Call LLM ---
    analysis = None
    try:
        analysis, llm_warnings = analyze_document(
            truncated,
            base_url=config.ollama_url,
            model=config.ollama_model,
            language=config.language,
            allowed_categories=config.allowed_top_level_categories,
            timeout=config.ollama_timeout,
        )
        warnings.extend(llm_warnings)
    except Exception as exc:  # noqa: BLE001
        logger.error("LLM analysis failed for %s: %s", pdf.name, exc)
        if config.dry_run:
            logger.info("[DRY-RUN] Would move %s to _Error (LLM failure).", pdf.name)
            return
        _move_to_error(pdf, config, reason=f"LLM analysis failed: {exc}")
        return

    if not analysis.category or analysis.category not in config.allowed_top_level_categories:
        analysis.category = None
        warnings.append("No allowed category was selected. Choose a category in _Review before archiving.")

    # --- Log description and warn if still empty after all fallbacks ---
    logger.debug(
        "Analysis for %s: description=%r category=%s confidence=%.0f%%",
        pdf.name,
        analysis.summary_short,
        analysis.category,
        analysis.confidence * 100,
    )
    if not analysis.summary_short.strip():
        logger.warning("summary_short is empty for %s; sidecar will have no description.", pdf.name)

    # --- Patch LLM suggestions if empty ---
    if not analysis.suggested_filename:
        analysis.suggested_filename = make_suggested_filename(
            analysis.document_date,
            analysis.correspondent,
            analysis.document_type,
            analysis.topic,
        )
    if not analysis.suggested_folder and analysis.category is not None:
        analysis.suggested_folder = make_suggested_folder(
            analysis.category,
            analysis.correspondent,
            analysis.topic,
        )

    # --- Build sidecar ---
    existing_sidecar = read_sidecar(pdf)
    doc_id = existing_sidecar.id if existing_sidecar is not None else _generate_id()
    original_path = (
        existing_sidecar.original_path if existing_sidecar is not None else str(pdf)
    )
    review_dest = resolve_collision(config.review_path / analysis.suggested_filename)

    sidecar = SidecarDocument.from_analysis(
        analysis,
        doc_id=doc_id,
        original_path=original_path,
        current_path=str(review_dest),
        sha256=file_hash,
        model=config.ollama_model,
        warnings=warnings,
    )

    if config.dry_run:
        logger.info(
            "[DRY-RUN] %s → _Review/%s (category=%s, confidence=%.0f%%)",
            pdf.name,
            review_dest.name,
            sidecar.category,
            sidecar.confidence * 100,
        )
        # Write the sidecar to the dry-run folder so the LLM analysis is preserved.
        dry_run_dest = config.dry_run_path / sidecar.suggested_filename
        dry_run_json = sidecar_path_for(dry_run_dest)
        sidecar.status = "dry_run"
        sidecar.current_path = str(dry_run_json)
        config.dry_run_path.mkdir(parents=True, exist_ok=True)
        written = write_sidecar(sidecar, dry_run_dest)
        logger.info("[DRY-RUN] Sidecar written to %s", written)
        return

    # --- Write sidecar next to the *current* (inbox) PDF before moving ---
    config.review_path.mkdir(parents=True, exist_ok=True)
    write_sidecar(sidecar, pdf)

    if config.write_markdown_summary:
        write_markdown_summary(sidecar, pdf)

    # --- Move PDF (and sidecar) to _Review ---
    move_file_with_sidecar(
        pdf,
        review_dest,
        base_dir=config.base_dir,
        dry_run=False,
        move_markdown=config.write_markdown_summary,
    )

    # Update sidecar current_path after move.
    sidecar.current_path = str(review_dest)
    write_sidecar(sidecar, review_dest)

    # --- Optional PDF metadata update ---
    if config.write_pdf_metadata:
        try:
            write_pdf_metadata(review_dest, sidecar)
            logger.debug("PDF metadata written to %s", review_dest.name)
        except Exception as exc:  # noqa: BLE001
            logger.warning("PDF metadata update failed for %s: %s", review_dest.name, exc)

    # --- Optional SQLite update ---
    if config.use_sqlite_index:
        try:
            import aktenfux.db as db  # noqa: PLC0415
            db.upsert_document(config.sqlite_path, sidecar)
        except Exception as exc:  # noqa: BLE001
            logger.warning("SQLite update failed: %s", exc)

    logger.info(
        "Processed %s → %s (id=%s)", pdf.name, review_dest.name, doc_id
    )


def _move_to_error(pdf: Path, config: AktenfuxConfig, reason: str = "") -> None:
    """Move a PDF to the _Error folder."""
    config.error_path.mkdir(parents=True, exist_ok=True)
    dest = resolve_collision(config.error_path / pdf.name)
    move_file_with_sidecar(
        pdf,
        dest,
        base_dir=config.base_dir,
        dry_run=False,
        move_markdown=False,
    )
    logger.info("Moved %s to _Error: %s", pdf.name, reason)


def _approval_target_paths(sidecar: SidecarDocument, config: AktenfuxConfig) -> tuple[Path, Path]:
    """Return the destination directory and PDF for an approved document.

    Documents with a positive split recommendation are staged directly in
    _Split so the split service and workbench can enforce their direct-child
    boundary. The untrusted suggested archive folder remains recorded in the
    authoritative sidecar as metadata rather than controlling this move.
    """
    integrity = sidecar.document_integrity
    if (
        integrity.recommended_action == "run_split_detection"
        or integrity.possible_multi_document_scan
    ):
        return config.split_path, resolve_collision(config.split_path / sidecar.suggested_filename)
    return _archive_target_paths_for_sidecar(sidecar, config)


def _archive_target_paths_for_sidecar(
    sidecar: SidecarDocument, config: AktenfuxConfig,
) -> tuple[Path, Path]:
    category = sidecar.category
    allowed_categories = config.allowed_top_level_categories
    if not category or category not in allowed_categories:
        allowed = ", ".join(allowed_categories)
        reason = "is not allowed by current config.yaml" if category else "is missing"
        raise ApprovalValidationError(
            f"Cannot approve archive move: sidecar category {reason} "
            f"(allowed_top_level_categories: {allowed}). "
            "Keep this document in _Review and either update the sidecar category "
            "to an allowed value or update config.yaml before approving again."
        )

    try:
        archive_root = validate_archive_root(config, allow_missing=True)
    except ArchiveCheckError as exc:
        raise ApprovalValidationError(f"Cannot approve archive move: {exc}") from exc

    try:
        category_root = archive_root / category_to_archive_folder(
            category, allowed_categories=allowed_categories,
        )
        target_dir = archive_root / category_scoped_archive_folder(
            category, sidecar.suggested_folder, allowed_categories=allowed_categories,
        )
    except ValueError as exc:
        raise ApprovalValidationError(
            f"Cannot approve archive move: {exc} Review the allowed_top_level_categories in config.yaml."
        ) from exc

    filename = sidecar.suggested_filename
    if (
        any(character in filename for character in "/\\:\0")
        or Path(filename).suffix != ".pdf"
    ):
        raise ApprovalValidationError(
            "Cannot approve archive move: suggested_filename must be a single PDF filename. "
            "Correct the sidecar in _Review before approving again."
        )

    proposed_pdf = target_dir / filename
    _require_category_destination(proposed_pdf, category_root)
    target_pdf = resolve_collision(proposed_pdf, is_occupied=_archive_candidate_occupied)
    _require_category_destination(target_pdf, category_root)
    _require_category_destination(sidecar_path_for(target_pdf), category_root)
    _require_category_destination(markdown_path_for(target_pdf), category_root)
    return target_dir, target_pdf


def _archive_candidate_occupied(pdf: Path) -> bool:
    for path in (pdf, sidecar_path_for(pdf), markdown_path_for(pdf)):
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ApprovalValidationError(
                "Cannot approve archive move: could not inspect the destination and companion files."
            ) from exc
        return True
    return False


def _require_category_destination(path: Path, category_root: Path) -> None:
    try:
        resolved_root = category_root.resolve()
        resolved = path.resolve()
        if resolved_root == category_root and resolved == path and resolved.is_relative_to(resolved_root):
            return
    except (OSError, RuntimeError, ValueError):
        pass
    raise ApprovalValidationError(
        "Cannot approve archive move: derived destination is outside the approved category "
        "folder or uses a filesystem alias. Check the archive and the sidecar in _Review."
    )


def approve_document(doc_id: str, config: AktenfuxConfig) -> None:
    """Move a reviewed document from _Review to Archive or _Split."""
    from aktenfux.review import find_document_by_id  # noqa: PLC0415

    result = find_document_by_id(config.review_path, doc_id)
    if result is None:
        logger.error("Document '%s' not found in _Review.", doc_id)
        raise FileNotFoundError(f"Document '{doc_id}' not found in _Review.")

    pdf_path, sidecar = result

    target_dir, target_pdf = _approval_target_paths(sidecar, config)
    assert_within_base(target_pdf, config.base_dir)

    if config.dry_run:
        logger.info("[DRY-RUN] Would approve %s → %s", pdf_path.name, target_pdf)
        return

    target_dir.mkdir(parents=True, exist_ok=True)
    move_file_with_sidecar(
        pdf_path,
        target_pdf,
        base_dir=config.base_dir,
        dry_run=False,
        move_markdown=config.write_markdown_summary,
    )

    # Update sidecar after move.
    sidecar.status = "approved"
    sidecar.current_path = str(target_pdf)
    sidecar.approved_at = datetime.now().isoformat(timespec="seconds")
    write_sidecar(sidecar, target_pdf)

    # --- Optional PDF metadata update ---
    if config.write_pdf_metadata:
        try:
            write_pdf_metadata(target_pdf, sidecar)
            logger.debug("PDF metadata written to %s", target_pdf.name)
        except Exception as exc:  # noqa: BLE001
            logger.warning("PDF metadata update failed for %s: %s", target_pdf.name, exc)

    if config.use_sqlite_index:
        try:
            import aktenfux.db as db  # noqa: PLC0415
            db.update_status(
                config.sqlite_path,
                doc_id,
                "approved",
                current_path=str(target_pdf),
                approved_at=sidecar.approved_at,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("SQLite update failed: %s", exc)

    logger.info("Approved %s → %s", pdf_path.name, target_pdf)


def reject_document(doc_id: str, config: AktenfuxConfig) -> None:
    """Move a reviewed document from _Review to _Error."""
    from aktenfux.review import find_document_by_id  # noqa: PLC0415

    result = find_document_by_id(config.review_path, doc_id)
    if result is None:
        logger.error("Document '%s' not found in _Review.", doc_id)
        raise FileNotFoundError(f"Document '{doc_id}' not found in _Review.")

    pdf_path, sidecar = result

    dest_pdf = resolve_collision(config.error_path / pdf_path.name)

    if config.dry_run:
        logger.info("[DRY-RUN] Would reject %s → _Error", pdf_path.name)
        return

    config.error_path.mkdir(parents=True, exist_ok=True)
    move_file_with_sidecar(
        pdf_path,
        dest_pdf,
        base_dir=config.base_dir,
        dry_run=False,
        move_markdown=False,
    )

    sidecar.status = "rejected"
    sidecar.current_path = str(dest_pdf)
    write_sidecar(sidecar, dest_pdf)

    if config.use_sqlite_index:
        try:
            import aktenfux.db as db  # noqa: PLC0415
            db.update_status(
                config.sqlite_path,
                doc_id,
                "rejected",
                current_path=str(dest_pdf),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("SQLite update failed: %s", exc)

    logger.info("Rejected %s → _Error", pdf_path.name)


def reprocess_document(doc_id: str, config: AktenfuxConfig) -> None:
    """Re-analyze a document from _Review."""
    from aktenfux.review import find_document_by_id  # noqa: PLC0415

    result = find_document_by_id(config.review_path, doc_id)
    if result is None:
        raise FileNotFoundError(f"Document '{doc_id}' not found in _Review.")

    pdf_path, _old_sidecar = result
    logger.info("Reprocessing %s …", pdf_path.name)
    _process_single(pdf_path, config)


def plan_split(document_id: str, boundaries: list[int], config: AktenfuxConfig) -> SplitPlan:
    """Create a split plan for a document staged in _Split."""
    from aktenfux.split import plan_split as _plan_split  # noqa: PLC0415

    return _plan_split(document_id, boundaries, config)


def execute_split(plan: SplitPlan, config: AktenfuxConfig) -> SplitResult:
    """Execute a previously previewed split plan."""
    from aktenfux.split import execute_split as _execute_split  # noqa: PLC0415

    return _execute_split(plan, config)


def suggest_split_boundaries(document_id: str, config: AktenfuxConfig) -> SplitBoundarySuggestion:
    """Suggest advisory split boundaries for one _Split document."""
    from aktenfux.split import suggest_split_boundaries as _suggest_split_boundaries  # noqa: PLC0415

    return _suggest_split_boundaries(document_id, config)


def list_completed_split_documents(config: AktenfuxConfig) -> "CompletedSplitListResult":
    """List retained completed split sources from _Imported."""
    from aktenfux.split import list_completed_split_documents as _list_completed  # noqa: PLC0415

    return _list_completed(config)


def reconcile_completed_split_sources(
    config: AktenfuxConfig,
    *,
    apply_changes: bool,
) -> "CompletedSplitReconcileResult":
    """Reconcile already-completed split sources that still reside in _Split."""
    from aktenfux.split import reconcile_completed_split_sources as _reconcile  # noqa: PLC0415

    return _reconcile(config, apply_changes=apply_changes)
