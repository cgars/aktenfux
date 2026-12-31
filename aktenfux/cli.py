"""Typer-based CLI for Aktenfux (afu)."""
from __future__ import annotations

import logging
import re
import sys
from pathlib import Path
from collections.abc import Callable
from typing import Optional

import typer
from rich.console import Console

from aktenfux import __version__

app = typer.Typer(
    name="afu",
    help="Aktenfux – local, privacy-first document assistant for OCR-ready PDFs.",
    add_completion=False,
)
console = Console()
err_console = Console(stderr=True)
_ANSI_ESCAPE_RE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1B\\))")

# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------


def _setup_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )


def _safe_terminal_text(value: object) -> str:
    text = str(value)
    text = _ANSI_ESCAPE_RE.sub("", text)
    text = text.replace("\r", " ").replace("\n", " ").replace("\t", " ")
    text = "".join(character if character.isprintable() else "�" for character in text)
    return " ".join(text.split())


def _print_untrusted_line(prefix: str, value: object) -> None:
    console.print(f"{prefix}{_safe_terminal_text(value)}", markup=False, highlight=False)


# ---------------------------------------------------------------------------
# Config loading helper
# ---------------------------------------------------------------------------


def _load_config(config_path: Optional[Path], dry_run: Optional[bool]):
    """Load config and optionally override dry_run."""
    from aktenfux.config import load_config  # noqa: PLC0415

    try:
        cfg = load_config(config_path)
    except FileNotFoundError as exc:
        err_console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(1) from exc

    if dry_run is not None:
        cfg.dry_run = dry_run

    if cfg.dry_run:
        console.print(
            "[bold red]⚠  CURRENT DRY-RUN IS NOT MUTATION-FREE:[/bold red] PDFs are not moved, "
            "but scan and reprocess dry-run can create/access SQLite state and write a model-named "
            "JSON result that can escape _DryRun and replace another file. Use synthetic, "
            "disposable input only."
        )

    return cfg


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


@app.command()
def version() -> None:
    """Show the Aktenfux version."""
    console.print(f"Aktenfux {__version__}")


@app.command()
def init(
    target: Optional[Path] = typer.Option(
        None,
        "--target",
        "-t",
        help=(
            "Workspace directory in which to create config.yaml and working folders. "
            "Without this option, config.yaml is created in the current directory "
            "with the documented default base_dir."
        ),
    ),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Initialise config.yaml and create the working folders."""
    _setup_logging(verbose)
    from aktenfux.config import init_config, load_config  # noqa: PLC0415

    target_dir = (target or Path.cwd()).resolve()
    config_existed = (target_dir / "config.yaml").exists()
    config_file = init_config(
        target_dir,
        base_dir=target_dir if target is not None else None,
    )

    if config_existed:
        console.print(f"[green]✓[/green] Config file ready: {config_file}")
    else:
        console.print(f"[green]✓[/green] Config created: {config_file}")

    # Create working directories.
    try:
        cfg = load_config(config_file)
    except Exception as exc:  # noqa: BLE001
        err_console.print(f"[red]Could not load config:[/red] {exc}")
        raise typer.Exit(1) from exc

    for folder in cfg.all_working_dirs():
        folder.mkdir(parents=True, exist_ok=True)
        console.print(f"  [dim]folder:[/dim] {folder}")

    console.print("[green]Initialisation complete.[/green]")
    if cfg.dry_run:
        console.print(
            "[yellow]Reminder:[/yellow] dry_run is ON in config.yaml. "
            "Disable it only for deliberate pre-release testing with synthetic, disposable input."
        )


@app.command()
def setup(
    config_path: Optional[Path] = typer.Option(None, "--config", "-c"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Check configuration, folders, Ollama availability, and run a small model test."""
    _setup_logging(verbose)
    from aktenfux.config import load_config  # noqa: PLC0415
    import aktenfux.ollama_manager as om  # noqa: PLC0415

    try:
        cfg = load_config(config_path)
    except FileNotFoundError as exc:
        err_console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(1) from exc

    console.rule("Aktenfux Setup Check")

    # Folders
    ok = True
    for folder in cfg.all_working_dirs():
        exists = folder.exists()
        status = "[green]✓[/green]" if exists else "[red]✗[/red]"
        console.print(f"  {status} {folder}")
        if not exists:
            ok = False

    # Ollama
    running = om.is_ollama_running(cfg.ollama_url)
    if running:
        console.print(f"[green]✓[/green] Ollama is reachable at {cfg.ollama_url}")
    else:
        console.print(
            f"[red]✗[/red] Ollama is not reachable at {cfg.ollama_url}. "
            "Please start Ollama first."
        )
        ok = False

    if running:
        models = om.list_models(cfg.ollama_url)
        if models is None:
            console.print(
                "[red]✗[/red] Could not determine which models are installed; "
                "model discovery failed."
            )
            ok = False
        else:
            model_installed = any(
                m == cfg.ollama_model or m.startswith(cfg.ollama_model + ":")
                for m in models
            )
            if model_installed:
                console.print(f"[green]✓[/green] Model '{cfg.ollama_model}' is installed.")
            else:
                console.print(
                    f"[yellow]![/yellow] Model '{cfg.ollama_model}' is not installed. "
                    "Run 'afu scan' once and you will be prompted to download it."
                )

            console.print("Running quick model test …")
            if om.test_model(cfg.ollama_model, cfg.ollama_url):
                console.print("[green]✓[/green] Model test passed.")
            else:
                console.print("[red]✗[/red] Model test failed.")
                ok = False

    if ok:
        console.print("[green]Setup check passed.[/green]")
    else:
        console.print("[red]Setup check found issues. Please fix them before scanning.[/red]")
        raise typer.Exit(1)


@app.command()
def scan(
    config_path: Optional[Path] = typer.Option(None, "--config", "-c"),
    dry_run: Optional[bool] = typer.Option(None, "--dry-run/--no-dry-run"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Process all PDFs in the _Inbox folder."""
    _setup_logging(verbose)
    cfg = _load_config(config_path, dry_run)

    from aktenfux.main import process_inbox  # noqa: PLC0415
    import aktenfux.ollama_manager as om  # noqa: PLC0415

    if not om.is_ollama_running(cfg.ollama_url):
        err_console.print(
            f"[red]Ollama is not reachable at {cfg.ollama_url}.[/red] "
            "Please start Ollama and try again."
        )
        raise typer.Exit(1)

    if not om.ensure_model(cfg.ollama_model, cfg.ollama_url):
        err_console.print(
            f"[red]Model '{cfg.ollama_model}' is not available.[/red]"
        )
        raise typer.Exit(1)

    process_inbox(cfg)


@app.command()
def review(
    config_path: Optional[Path] = typer.Option(None, "--config", "-c"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """List documents in _Review waiting for approval."""
    _setup_logging(verbose)
    cfg = _load_config(config_path, dry_run=None)

    from aktenfux.review import list_review_documents, print_review_table  # noqa: PLC0415

    sidecars = list_review_documents(cfg.review_path)
    print_review_table(sidecars)


def _process_all_in_review(
    operation,
    action_label: str,
    color: str,
    cfg,
    *,
    should_skip: Callable[[object], bool] | None = None,
    skip_message: str | None = None,
    skipped_exceptions: tuple[type[Exception], ...] = (),
) -> None:
    """Apply *operation* to every document currently in *cfg.review_path*.

    *operation* must accept ``(doc_id, cfg)`` and raise ``FileNotFoundError``
    on failure.  *action_label* is used in status messages (e.g. "Approved").
    *color* is the Rich colour tag used for success messages.
    """
    from aktenfux.review import list_review_documents  # noqa: PLC0415

    sidecars = list_review_documents(cfg.review_path)
    if not sidecars:
        console.print(f"[yellow]No documents in _Review were {action_label.lower()}.[/yellow]")
        return
    errors = 0
    skipped = 0
    for sidecar in sidecars:
        if should_skip is not None and should_skip(sidecar):
            message = skip_message or "Skipped"
            console.print(f"[yellow]↷ {message}: {sidecar.id}[/yellow]")
            skipped += 1
            continue
        try:
            operation(sidecar.id, cfg)
            if cfg.dry_run:
                console.print(f"[dim]Would be {action_label.lower()}: {sidecar.id}[/dim]")
            else:
                console.print(f"[{color}]✓[/{color}] {action_label}: {sidecar.id}")
        except FileNotFoundError as exc:
            err_console.print(f"[red]Error:[/red] {exc}")
            errors += 1
        except skipped_exceptions as exc:
            console.print(f"[yellow]↷ Skipped (approval blocked): {sidecar.id} — {exc}[/yellow]")
            skipped += 1
    if errors:
        raise typer.Exit(1)
    if skipped:
        console.print(f"[yellow]Skipped {skipped} document(s).[/yellow]")


@app.command()
def approve(
    doc_id: Optional[str] = typer.Argument(None, help="Document ID to approve."),
    config_path: Optional[Path] = typer.Option(None, "--config", "-c"),
    dry_run: Optional[bool] = typer.Option(None, "--dry-run/--no-dry-run"),
    all_docs: bool = typer.Option(
        False,
        "--all",
        help=(
            "Bulk-approve reviewed documents: multi-document signals stage to _Split; "
            "manual-review-only items and documents blocked from archival remain in _Review."
        ),
    ),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Move reviewed documents from _Review into Archive or _Split."""
    _setup_logging(verbose)
    cfg = _load_config(config_path, dry_run)

    from aktenfux.main import ApprovalValidationError, approve_document  # noqa: PLC0415
    from aktenfux.routing_policy import RoutingDecision, assess_routing  # noqa: PLC0415

    if all_docs and doc_id is not None:
        err_console.print("[red]Error:[/red] Use either a document ID or --all, not both.")
        raise typer.Exit(1)

    if all_docs:
        _process_all_in_review(
            approve_document,
            "Approved",
            "green",
            cfg,
            should_skip=lambda sidecar: (
                assess_routing(sidecar.document_integrity) == RoutingDecision.MANUAL_REVIEW_REQUIRED
            ),
            skip_message="Skipped (manual review required)",
            skipped_exceptions=(ApprovalValidationError,),
        )
        return

    if doc_id is None:
        err_console.print("[red]Error:[/red] Provide a document ID or use --all.")
        raise typer.Exit(1)

    try:
        approve_document(doc_id, cfg)
        if not cfg.dry_run:
            console.print(f"[green]✓[/green] Approved: {doc_id}")
    except (ApprovalValidationError, FileNotFoundError) as exc:
        err_console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(1) from exc


@app.command()
def reject(
    doc_id: Optional[str] = typer.Argument(None, help="Document ID to reject."),
    config_path: Optional[Path] = typer.Option(None, "--config", "-c"),
    dry_run: Optional[bool] = typer.Option(None, "--dry-run/--no-dry-run"),
    all_docs: bool = typer.Option(False, "--all", help="Reject all documents currently in _Review."),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Move a document from _Review to _Error."""
    _setup_logging(verbose)
    cfg = _load_config(config_path, dry_run)

    from aktenfux.main import reject_document  # noqa: PLC0415

    if all_docs and doc_id is not None:
        err_console.print("[red]Error:[/red] Use either a document ID or --all, not both.")
        raise typer.Exit(1)

    if all_docs:
        _process_all_in_review(reject_document, "Rejected", "yellow", cfg)
        return

    if doc_id is None:
        err_console.print("[red]Error:[/red] Provide a document ID or use --all.")
        raise typer.Exit(1)

    try:
        reject_document(doc_id, cfg)
        if not cfg.dry_run:
            console.print(f"[yellow]✓[/yellow] Rejected: {doc_id}")
    except FileNotFoundError as exc:
        err_console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(1) from exc


@app.command()
def split(
    doc_id: str = typer.Argument(..., help="Document ID staged in _Split."),
    before: list[int] = typer.Option(
        ...,
        "--before",
        help="Page number before which a new document begins (repeatable).",
    ),
    config_path: Optional[Path] = typer.Option(None, "--config", "-c"),
    dry_run: Optional[bool] = typer.Option(None, "--dry-run/--no-dry-run"),
    yes: bool = typer.Option(False, "--yes", help="Execute without interactive confirmation."),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Preview and execute a recoverable split for one staged document."""
    _setup_logging(verbose)
    cfg = _load_config(config_path, dry_run)

    from aktenfux.main import execute_split, plan_split  # noqa: PLC0415
    from aktenfux.split import SplitError  # noqa: PLC0415

    try:
        plan = plan_split(doc_id, before, cfg)
    except (FileNotFoundError, ValueError, SplitError) as exc:
        err_console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(1) from exc

    console.print(f"[bold]Split plan for {plan.document_id}[/bold]")
    console.print(f"Source: {plan.source_filename} ({plan.source_page_count} pages)")
    for part in plan.parts:
        console.print(
            f"  • pages {part.start_page}-{part.end_page} -> "
            f"_Inbox/{part.destination_filename}"
        )

    if cfg.dry_run:
        console.print("[yellow]Dry-run:[/yellow] no files or sidecars were changed.")
        return

    if not yes and not typer.confirm("Execute split exactly as previewed?"):
        console.print("[yellow]Cancelled.[/yellow]")
        return

    try:
        result = execute_split(plan, cfg)
    except (FileNotFoundError, ValueError, RuntimeError, FileExistsError) as exc:
        err_console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(1) from exc

    console.print(f"[green]✓[/green] Split complete (operation {result.operation_id}).")
    for output in result.outputs:
        console.print(
            f"  • _Inbox/{output.filename} "
            f"(pages {output.start_page}-{output.end_page}, sha256={output.sha256})"
        )


@app.command("split-suggest")
def split_suggest(
    doc_id: str = typer.Argument(..., help="Document ID staged in _Split."),
    config_path: Optional[Path] = typer.Option(None, "--config", "-c"),
    dry_run: Optional[bool] = typer.Option(None, "--dry-run/--no-dry-run"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Suggest advisory page-level split boundaries without mutating files."""
    _setup_logging(verbose)
    cfg = _load_config(config_path, dry_run)

    from aktenfux.main import suggest_split_boundaries  # noqa: PLC0415
    from aktenfux.split import SplitError  # noqa: PLC0415

    try:
        suggestion = suggest_split_boundaries(doc_id, cfg)
    except (FileNotFoundError, ValueError, SplitError) as exc:
        err_console.print(
            f"Error: {_safe_terminal_text(exc)}",
            markup=False,
            highlight=False,
        )
        raise typer.Exit(1) from exc

    console.print(f"[bold]Split suggestions for {_safe_terminal_text(suggestion.document_id)}[/bold]")
    _print_untrusted_line("Source sha256: ", suggestion.source_sha256)
    _print_untrusted_line("Source pages: ", suggestion.source_page_count)
    _print_untrusted_line("Provider: ", suggestion.suggestion_provider)
    if suggestion.candidates:
        for candidate in suggestion.candidates:
            _print_untrusted_line(
                "  • ",
                f"Split before page {candidate.before_page} "
                f"(confidence {candidate.confidence:.2f})",
            )
            _print_untrusted_line("    reason: ", candidate.rationale)
            if candidate.evidence:
                for item in candidate.evidence:
                    _print_untrusted_line("    evidence: ", f"p.{item.page}: {item.cue}")
            else:
                _print_untrusted_line("    evidence: ", "no evidence")
    else:
        console.print("No reliable split boundaries were suggested.")
    for warning in suggestion.warnings:
        _print_untrusted_line("Warning: ", warning)
    console.print("[green]No files were changed.[/green]")


@app.command("split-completed")
def split_completed(
    config_path: Optional[Path] = typer.Option(None, "--config", "-c"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """List retained completed split sources."""
    _setup_logging(verbose)
    cfg = _load_config(config_path, dry_run=None)
    from aktenfux.main import list_completed_split_documents  # noqa: PLC0415
    from aktenfux.split import SplitError  # noqa: PLC0415
    from rich.table import Table  # noqa: PLC0415

    try:
        result = list_completed_split_documents(cfg)
    except (FileNotFoundError, ValueError, SplitError) as exc:
        err_console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(1) from exc

    if not result.entries and not result.issues:
        console.print("No retained completed split sources found.")
        return

    if result.entries:
        table = Table(title="Retained completed split sources")
        table.add_column("Document ID", style="cyan")
        table.add_column("Retained PDF")
        table.add_column("Completed at (UTC)")
        table.add_column("Operation")
        table.add_column("Outputs")
        for entry in result.entries:
            table.add_row(
                _safe_terminal_text(entry.document_id),
                _safe_terminal_text(entry.retained_pdf),
                _safe_terminal_text(entry.completed_at_utc),
                _safe_terminal_text(entry.operation_id),
                _safe_terminal_text(", ".join(entry.outputs)),
            )
        console.print(table)

    if result.issues:
        err_console.print("[red]Retained completed-source inspection found issues:[/red]")
        for issue in result.issues:
            _print_untrusted_line("Issue: ", f"{issue.retained_pdf}: {issue.reason}")
        raise typer.Exit(1)


@app.command("split-reconcile-completed")
def split_reconcile_completed(
    config_path: Optional[Path] = typer.Option(None, "--config", "-c"),
    apply: bool = typer.Option(
        False,
        "--apply",
        help="Apply completed-source transitions. Without this flag, only preview.",
    ),
    yes: bool = typer.Option(False, "--yes", help="Do not ask for confirmation when --apply is set."),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Reconcile already-completed split sources left in _Split."""
    _setup_logging(verbose)
    cfg = _load_config(config_path, dry_run=None)
    from aktenfux.main import reconcile_completed_split_sources  # noqa: PLC0415
    from aktenfux.split import SplitError  # noqa: PLC0415

    if apply and not yes:
        if not typer.confirm(
            "Move eligible completed split sources from _Split to _Imported?"
        ):
            console.print("[yellow]Cancelled.[/yellow]")
            return

    try:
        result = reconcile_completed_split_sources(cfg, apply_changes=apply)
    except (FileNotFoundError, ValueError, SplitError) as exc:
        err_console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(1) from exc

    console.print(
        f"Eligible completed sources: {len(result.eligible)}"
        + (f" | Transitioned: {len(result.transitioned)}" if apply else "")
        + f" | Issues: {len(result.issues)}"
    )
    for entry in result.eligible:
        _print_untrusted_line(
            "Eligible: ",
            f"{entry.document_id} -> _Imported/{entry.retained_pdf} (operation {entry.operation_id})",
        )
    for issue in result.issues:
        _print_untrusted_line(
            "Issue: ",
            f"{issue.source_pdf} ({issue.document_id}): {issue.reason}",
        )
    if not apply:
        console.print(
            "[green]Dry-run only.[/green] Re-run with --apply (and optional --yes) to mutate state."
        )
    if result.issues:
        raise typer.Exit(1)


@app.command()
def workbench(
    config_path: Optional[Path] = typer.Option(None, "--config", "-c"),
    host: str = typer.Option("127.0.0.1", "--host", help="Loopback host used by the local split workbench."),
    port: int = typer.Option(8000, "--port", help="Loopback port used by the local split workbench."),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Run the local split workbench on the loopback interface."""
    _setup_logging(verbose)
    from aktenfux.workbench import _validate_loopback_host, create_app  # noqa: PLC0415

    try:
        bind_host = _validate_loopback_host(host)
    except ValueError as exc:
        err_console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(1) from exc

    app_instance = create_app(_load_config(config_path, dry_run=None))
    import uvicorn  # noqa: PLC0415

    console.print(f"[green]Starting split workbench at http://{bind_host}:{port}[/green]")
    uvicorn.run(app_instance, host=bind_host, port=port, log_level="warning")


@app.command()
def reconcile_archive_routing(
    config_path: Optional[Path] = typer.Option(None, "--config", "-c"),
    apply: bool = typer.Option(False, "--apply", help="Move candidates after a preview and confirmation."),
    yes: bool = typer.Option(False, "--yes", help="Confirm the plan automatically with --apply."),
) -> None:
    """Preview or recover previously archived documents whose sidecars require splitting."""
    import json  # noqa: PLC0415
    from collections import Counter  # noqa: PLC0415

    import yaml  # noqa: PLC0415

    from aktenfux.archive_check import ArchiveCheckError  # noqa: PLC0415
    from aktenfux.archive_routing import (  # noqa: PLC0415
        RoutingOutcome,
        apply_archive_routing,
        plan_archive_routing,
    )
    from aktenfux.archive_routing_move import RoutingMoveError  # noqa: PLC0415
    from aktenfux.config import load_config  # noqa: PLC0415

    if yes and not apply:
        err_console.print("--yes requires --apply.")
        raise typer.Exit(2)
    try:
        config = load_config(config_path)
    except (OSError, ValueError, TypeError, RuntimeError, yaml.YAMLError) as exc:
        err_console.print("Archive routing could not read a valid configuration.")
        raise typer.Exit(2) from exc
    try:
        plan = plan_archive_routing(config)
    except (ArchiveCheckError, RoutingMoveError) as exc:
        _print_untrusted_line("Archive routing could not start: ", exc)
        raise typer.Exit(2) from exc

    counts = Counter(entry.outcome for entry in plan.entries)
    console.print(f"Scanned: {plan.scanned}")
    console.print(f"Definitive: {counts[RoutingOutcome.DEFINITIVE]}")
    console.print(f"Ambiguous: {counts[RoutingOutcome.AMBIGUOUS]}")
    console.print(f"Unchanged: {counts[RoutingOutcome.UNCHANGED]}")
    console.print(f"Invalid/errors: {counts[RoutingOutcome.INVALID]}")
    for entry in plan.entries:
        identifier = "" if entry.document_id is None else json.dumps(
            _safe_terminal_text(entry.document_id)[:64], ensure_ascii=True,
        )
        source_text = entry.relative_path.as_posix()
        if entry.outcome != RoutingOutcome.DEFINITIVE and len(source_text) > 500:
            source_text = source_text[:500] + "…"
        source = json.dumps(source_text, ensure_ascii=True)
        target = ""
        if entry.candidate is not None:
            destination = (Path(config.split_dir) / entry.relative_path.name).as_posix()
            target = " -> " + json.dumps(destination, ensure_ascii=True)
        reason = _safe_terminal_text(entry.reason)[:200]
        console.print(
            f"{entry.outcome.value}: {identifier} {source}{target} ({reason})",
            markup=False, highlight=False, soft_wrap=True,
        )

    moved = failed = 0
    if apply and plan.candidates:
        if not yes and not typer.confirm(f"Move or resume {len(plan.candidates)} document(s) as shown?"):
            console.print("Cancelled.")
            return
        try:
            result = apply_archive_routing(plan, config)
        except (ArchiveCheckError, RoutingMoveError) as exc:
            _print_untrusted_line("Apply stopped: ", exc)
            raise typer.Exit(1) from exc
        for entry in result.moved:
            _print_untrusted_line("Moved: ", f"{entry.document_id} {entry.relative_path.name}")
        for entry in result.failures:
            _print_untrusted_line("Move failed: ", f"{entry.document_id} {entry.reason}")
        moved = len(result.moved)
        failed = len(result.failures)
    if apply:
        console.print(f"Moved: {moved}")
        console.print(f"Apply failures: {failed}")
    if failed or counts[RoutingOutcome.INVALID]:
        raise typer.Exit(1)


@app.command()
def reconcile_archive_categories(
    config_path: Optional[Path] = typer.Option(None, "--config", "-c"),
    apply: bool = typer.Option(False, "--apply", help="Move candidates after a preview and confirmation."),
    yes: bool = typer.Option(False, "--yes", help="Confirm the plan automatically with --apply."),
) -> None:
    """Preview or move misfiled archive pairs into their configured category folders."""
    import yaml  # noqa: PLC0415

    from aktenfux.archive_categories import apply_archive_categories, plan_archive_categories  # noqa: PLC0415
    from aktenfux.archive_check import ArchiveCheckError  # noqa: PLC0415
    from aktenfux.archive_routing_move import RoutingMoveError  # noqa: PLC0415
    from aktenfux.config import load_config  # noqa: PLC0415

    if yes and not apply:
        err_console.print("--yes requires --apply.")
        raise typer.Exit(2)
    try:
        config = load_config(config_path)
    except (OSError, ValueError, TypeError, RuntimeError, yaml.YAMLError) as exc:
        err_console.print("Archive category reconciliation could not read a valid configuration.")
        raise typer.Exit(2) from exc
    try:
        plan = plan_archive_categories(config)
    except (ArchiveCheckError, RoutingMoveError) as exc:
        _print_untrusted_line("Archive category reconciliation could not start: ", exc)
        raise typer.Exit(2) from exc

    console.print(f"Ready to move or resume: {len(plan.candidates)}")
    console.print(f"Findings requiring attention: {len(plan.blockers)}")
    for candidate in plan.candidates:
        source = ascii(candidate.archive_relative_path.as_posix())
        target = ascii(candidate.destination_relative_path.as_posix())
        console.print(f"  {source} -> {target}", markup=False, highlight=False, soft_wrap=True)
    for blocker in plan.blockers:
        path = ascii(blocker.relative_path.as_posix())[:500]
        _print_untrusted_line("Skipped: ", f"{path} ({blocker.reason})")

    failures = 0
    if apply:
        moved = 0
        if plan.candidates:
            if not yes and not typer.confirm(f"Move or resume {len(plan.candidates)} document(s) as shown?"):
                console.print("Cancelled.")
                return
            try:
                result = apply_archive_categories(plan, config)
            except (ArchiveCheckError, RoutingMoveError) as exc:
                _print_untrusted_line("Apply stopped: ", exc)
                raise typer.Exit(1) from exc
            moved = len(result.moved)
            failures = len(result.failures)
            for failure in result.failures:
                _print_untrusted_line("Move failed: ", f"{ascii(failure.relative_path.as_posix())} ({failure.reason})")
        console.print(f"Moved: {moved}")
        console.print(f"Apply failures: {failures}")
    if plan.blockers or failures:
        raise typer.Exit(1)


@app.command()
def archive_check(
    config_path: Optional[Path] = typer.Option(None, "--config", "-c"),
    show_paths: bool = typer.Option(
        False, "--show-paths", help="Show archive-relative paths for individual findings.",
    ),
) -> None:
    """Check archive PDF/JSON pairs, hashes, and category placement."""
    from collections import Counter  # noqa: PLC0415

    import yaml  # noqa: PLC0415

    from aktenfux.archive_check import ArchiveCheckError, check_archive  # noqa: PLC0415
    from aktenfux.config import load_config  # noqa: PLC0415

    try:
        config = load_config(config_path)
    except (OSError, ValueError, TypeError, RuntimeError, yaml.YAMLError) as exc:
        err_console.print("[red]Archive check could not read a valid configuration.[/red]")
        raise typer.Exit(2) from exc

    try:
        result = check_archive(config)
    except ArchiveCheckError as exc:
        err_console.print(f"[red]Archive check could not start.[/red] {exc}")
        raise typer.Exit(2) from exc

    console.print(f"PDF candidates: {result.pdf_candidates}")
    console.print(f"Verified pairs: {result.verified_pairs}")
    console.print(f"Findings: {len(result.findings)}")
    for kind, count in sorted(Counter(finding.kind for finding in result.findings).items()):
        console.print(f"  {kind}: {count}")
    if show_paths:
        for finding in result.findings:
            label = repr(finding.relative_path.as_posix())
            if len(label) > 240:
                label = label[:237] + "..."
            if finding.preview_relative_path is not None:
                preview = repr(finding.preview_relative_path.as_posix())
                if len(preview) > 240:
                    preview = preview[:237] + "..."
                label = f"{label} -> {preview}"
            console.print(f"  {finding.kind}: {label}", markup=False, highlight=False)
    if result.findings:
        raise typer.Exit(1)


@app.command()
def status(
    config_path: Optional[Path] = typer.Option(None, "--config", "-c"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Show document counts for each folder."""
    _setup_logging(verbose)
    cfg = _load_config(config_path, dry_run=None)
    from aktenfux.archive_check import _CATEGORY_JOURNAL_DIR  # noqa: PLC0415

    def _count_pdfs(path: Path) -> int:
        if not path.exists():
            return 0
        return sum(1 for _ in path.glob("*.pdf"))

    inbox_n = _count_pdfs(cfg.inbox_path)
    review_n = _count_pdfs(cfg.review_path)
    imported_n = _count_pdfs(cfg.imported_path)
    error_n = _count_pdfs(cfg.error_path)
    archive_n = sum(
        1 for path in cfg.archive_path.rglob("*.pdf")
        if path.relative_to(cfg.archive_path).parts[0] != _CATEGORY_JOURNAL_DIR
    ) if cfg.archive_path.exists() else 0

    from rich.table import Table  # noqa: PLC0415

    table = Table(title="Aktenfux Status")
    table.add_column("Folder", style="cyan")
    table.add_column("Count", justify="right")

    table.add_row("_Inbox", str(inbox_n))
    table.add_row("_Review", str(review_n))
    table.add_row("_Imported", str(imported_n))
    table.add_row("_Error", str(error_n))
    table.add_row("Archive", str(archive_n))

    if cfg.use_sqlite_index and cfg.sqlite_path.exists():
        import aktenfux.db as db  # noqa: PLC0415
        counts = db.count_by_status(cfg.sqlite_path)
        table.add_section()
        for st, cnt in sorted(counts.items()):
            table.add_row(f"  DB: {st}", str(cnt))

    console.print(table)


@app.command()
def reprocess(
    doc_id: str = typer.Argument(..., help="Document ID to re-analyze."),
    config_path: Optional[Path] = typer.Option(None, "--config", "-c"),
    dry_run: Optional[bool] = typer.Option(None, "--dry-run/--no-dry-run"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Re-analyze a document from _Review with the LLM."""
    _setup_logging(verbose)
    cfg = _load_config(config_path, dry_run)

    from aktenfux.main import reprocess_document  # noqa: PLC0415
    import aktenfux.ollama_manager as om  # noqa: PLC0415

    if not om.is_ollama_running(cfg.ollama_url):
        err_console.print(f"[red]Ollama is not reachable at {cfg.ollama_url}.[/red]")
        raise typer.Exit(1)

    try:
        reprocess_document(doc_id, cfg)
        if cfg.dry_run:
            console.print(
                f"[yellow]![/yellow] Reprocess dry-run finished. Depending on the "
                f"processing outcome and configuration, it may have written JSON and "
                f"accessed or created SQLite state: {doc_id}"
            )
        else:
            console.print(
                f"[yellow]![/yellow] Reprocess command finished. The current pipeline "
                f"does not return an outcome receipt; check _Review, _Error, and the "
                f"logs before treating it as successful: {doc_id}"
            )
    except FileNotFoundError as exc:
        err_console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(1) from exc
