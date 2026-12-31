"""Reconcile misfiled archive pairs with the configured category folders."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from aktenfux.archive_check import (
    ArchiveFinding,
    FindingKind,
    _category_findings,
    _name_key,
    read_verified_archive_pair,
    scan_archive_pairs,
    validate_archive_root,
)
from aktenfux.archive_routing_move import (
    RouteCandidate,
    RoutingMoveError,
    capture_candidate,
    list_pending_candidates,
    move_candidate,
    validate_candidate,
)
from aktenfux.config import AktenfuxConfig
from aktenfux.routing_policy import RoutingDecision, assess_routing


@dataclass(frozen=True)
class CategoryBlocker:
    relative_path: Path
    reason: str


@dataclass(frozen=True)
class ArchiveCategoryPlan:
    candidates: tuple[RouteCandidate, ...]
    blockers: tuple[CategoryBlocker, ...]


@dataclass(frozen=True)
class ArchiveCategoryResult:
    moved: tuple[Path, ...]
    failures: tuple[CategoryBlocker, ...]


def plan_archive_categories(config: AktenfuxConfig) -> ArchiveCategoryPlan:
    """Inspect verified category destinations and recoverable journals without mutation."""
    root = validate_archive_root(config)
    pending = list_pending_candidates(config, categories=True)
    pending_files: set[Path] = set()
    pending_names: set[str] = set()
    pending_directories: set[str] = set()
    for candidate in pending:
        for pdf in (candidate.archive_relative_path, candidate.destination_relative_path):
            names = {pdf.with_suffix(suffix) for suffix in (".pdf", ".json", ".md")}
            keys = {_name_key(path.as_posix()) for path in names}
            if pending_names & keys:
                raise RoutingMoveError("Archive category journals have overlapping file claims.")
            pending_files.update(names)
            pending_names.update(keys)
        pending_directories.update(
            _name_key(parent.as_posix()) for parent in candidate.destination_relative_path.parents
        )

    ids = Counter(candidate.document_id for candidate in pending)
    proposed: dict[Path, RouteCandidate] = {}
    blockers: list[CategoryBlocker] = []

    def inspect(archive: Path, pdf: Path, sidecar: Path) -> list[ArchiveFinding]:
        relative = pdf.relative_to(archive)
        if relative in pending_files:
            return []
        verified, findings = read_verified_archive_pair(archive, pdf, sidecar)
        if verified is None:
            return findings
        document = verified.document
        ids[document.id] += 1
        findings = _category_findings(archive, pdf, document, config.allowed_top_level_categories)
        for finding in findings:
            target = finding.preview_relative_path
            if target is None:
                continue
            decision = assess_routing(document.document_integrity)
            if decision != RoutingDecision.ARCHIVE_ELIGIBLE:
                blockers.append(CategoryBlocker(relative, decision.value))
                return []
            try:
                proposed[relative] = capture_candidate(
                    archive, pdf, verified, category_destination=target,
                )
            except OSError:
                blockers.append(CategoryBlocker(relative, "Markdown is unsafe or unreadable"))
                return []
        return findings

    inventory = scan_archive_pairs(root, inspect)
    candidates = list(pending)
    for finding in inventory.findings:
        if finding.relative_path in pending_files:
            continue
        if finding.preview_relative_path is not None:
            candidates.append(proposed[finding.relative_path])
        elif finding.kind != FindingKind.CATEGORY_FOLDER_MISMATCH:
            blockers.append(CategoryBlocker(finding.relative_path, finding.kind.value))

    ready = []
    for candidate in candidates:
        relative = candidate.archive_relative_path
        if ids[candidate.document_id] > 1:
            blockers.append(CategoryBlocker(relative, "duplicate document ID"))
            continue
        if candidate not in pending:
            target = candidate.destination_relative_path
            names = {_name_key(target.with_suffix(suffix).as_posix()) for suffix in (".pdf", ".json", ".md")}
            parents = {_name_key(parent.as_posix()) for parent in target.parents}
            if names & (pending_names | pending_directories) or parents & pending_names:
                blockers.append(CategoryBlocker(relative, "destination reserved by an interrupted move"))
                continue
        try:
            validate_candidate(candidate, config)
        except RoutingMoveError as exc:
            blockers.append(CategoryBlocker(relative, str(exc)))
        else:
            ready.append(candidate)

    ready.sort(key=lambda candidate: candidate.archive_relative_path.as_posix())
    blockers.sort(key=lambda item: (item.relative_path.as_posix(), item.reason))
    return ArchiveCategoryPlan(tuple(ready), tuple(blockers))


def apply_archive_categories(plan: ArchiveCategoryPlan, config: AktenfuxConfig) -> ArchiveCategoryResult:
    """Revalidate the confirmed plan and publish each eligible pair through the journal."""
    if plan != plan_archive_categories(config):
        raise RoutingMoveError("The category plan changed. Run a fresh preview before applying.")
    moved = []
    failures = []
    for candidate in plan.candidates:
        try:
            move_candidate(candidate, config)
        except RoutingMoveError as exc:
            failures.append(CategoryBlocker(candidate.archive_relative_path, str(exc)))
        else:
            moved.append(candidate.destination_relative_path)
    return ArchiveCategoryResult(tuple(moved), tuple(failures))
