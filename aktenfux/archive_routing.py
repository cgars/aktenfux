"""Plan and apply archive routing corrections from existing sidecar evidence."""
from __future__ import annotations

import os
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path

from pydantic import ValidationError

from aktenfux.archive_check import (
    ArchiveFinding,
    _name_key,
    _open_archive_file,
    read_verified_archive_pair,
    scan_archive_pairs,
    validate_archive_root,
)
from aktenfux.archive_routing_move import (
    RouteCandidate,
    RoutingMoveError,
    list_pending_candidates,
    move_candidate,
    validate_candidate,
)
from aktenfux.config import AktenfuxConfig
from aktenfux.routing_policy import RoutingDecision, assess_routing
from aktenfux.schema import SidecarDocument
from aktenfux.storage import markdown_path_for, sha256_stream


class RoutingOutcome(StrEnum):
    DEFINITIVE = "definitive"
    AMBIGUOUS = "ambiguous"
    UNCHANGED = "unchanged"
    INVALID = "invalid"


@dataclass(frozen=True)
class RoutingEntry:
    relative_path: Path
    outcome: RoutingOutcome
    reason: str
    document_id: str | None = None
    candidate: RouteCandidate | None = None
    source_seals: tuple[tuple[int, ...], ...] = ()
    pending: bool = False


@dataclass(frozen=True)
class ArchiveRoutingPlan:
    scanned: int
    entries: tuple[RoutingEntry, ...]

    @property
    def candidates(self) -> tuple[RoutingEntry, ...]:
        return tuple(entry for entry in self.entries if entry.outcome == RoutingOutcome.DEFINITIVE)


@dataclass(frozen=True)
class ArchiveRoutingResult:
    moved: tuple[RoutingEntry, ...]
    failures: tuple[RoutingEntry, ...]


def _file_seal(snapshot: os.stat_result) -> tuple[int, ...]:
    return (
        snapshot.st_dev, snapshot.st_ino, snapshot.st_size,
        snapshot.st_mtime_ns, snapshot.st_ctime_ns,
    )


def _inspect_routing_pair(root: Path, pdf: Path, sidecar: Path) -> RoutingEntry | list[ArchiveFinding]:
    verified, findings = read_verified_archive_pair(root, pdf, sidecar)
    if verified is None:
        return findings
    document = verified.document
    relative = pdf.relative_to(root)
    decision = assess_routing(document.document_integrity)
    if decision == RoutingDecision.MANUAL_REVIEW_REQUIRED:
        return RoutingEntry(relative, RoutingOutcome.AMBIGUOUS, "manual review only", document.id)
    if decision == RoutingDecision.ARCHIVE_ELIGIBLE:
        return RoutingEntry(relative, RoutingOutcome.UNCHANGED, "no split evidence", document.id)

    seals = [_file_seal(verified.pdf_snapshot), _file_seal(verified.sidecar_snapshot)]
    markdown_digest = None
    markdown = markdown_path_for(pdf)
    try:
        markdown.lstat()
    except FileNotFoundError:
        pass
    except OSError:
        return RoutingEntry(relative, RoutingOutcome.INVALID, "Markdown could not be inspected", document.id)
    else:
        try:
            with _open_archive_file(root, markdown) as stream:
                markdown_digest = sha256_stream(stream)
                seals.append(_file_seal(os.fstat(stream.fileno())))
        except OSError:
            return RoutingEntry(relative, RoutingOutcome.INVALID, "Markdown is unsafe or unreadable", document.id)
    candidate = RouteCandidate(
        archive_relative_path=relative,
        document_id=document.id,
        pdf_sha256=document.sha256.lower(),
        sidecar_sha256=verified.sidecar_sha256,
        markdown_sha256=markdown_digest,
    )
    return RoutingEntry(
        relative, RoutingOutcome.DEFINITIVE, "sidecar requires splitting",
        document.id, candidate, tuple(seals),
    )


def _existing_split_documents(split: Path) -> tuple[set[str], dict[str, set[str]]]:
    """Observe names and document IDs without creating the split directory."""
    try:
        children = list(split.iterdir())
    except FileNotFoundError:
        return set(), {}
    except OSError as exc:
        raise RoutingMoveError("Could not inspect the split directory.") from exc
    names = {_name_key(child.name) for child in children}
    ids: dict[str, set[str]] = {}
    for child in children:
        if child.suffix.lower() != ".json":
            continue
        try:
            with _open_archive_file(split, child) as stream:
                payload = stream.read(1024 * 1024 + 1)
            if len(payload) > 1024 * 1024:
                continue
            document = SidecarDocument.model_validate_json(payload)
        except (OSError, ValidationError):
            continue
        ids.setdefault(document.id, set()).add(_name_key(child.name))
    return names, ids


def _check_destination_conflicts(entries: list[RoutingEntry], split: Path) -> list[RoutingEntry]:
    occupied_names, occupied_ids = _existing_split_documents(split)
    ids = Counter(entry.document_id for entry in entries if entry.document_id is not None)
    names = Counter(
        _name_key(entry.relative_path.stem)
        for entry in entries if entry.candidate is not None
    )
    checked = []
    for entry in entries:
        if entry.candidate is not None:
            folded_stem = _name_key(entry.relative_path.stem)
            target_names = {folded_stem + suffix for suffix in (".pdf", ".json", ".md")}
            same_id = occupied_ids.get(entry.candidate.document_id, set())
            expected_pending = {folded_stem + ".json"} if entry.pending else set()
            if ids[entry.document_id] > 1 or same_id - expected_pending:
                entry = replace(entry, outcome=RoutingOutcome.INVALID, reason="duplicate document ID")
            elif names[folded_stem] > 1 or (not entry.pending and target_names & occupied_names):
                entry = replace(entry, outcome=RoutingOutcome.INVALID, reason="destination collision")
        checked.append(entry)
    return checked


def plan_archive_routing(config: AktenfuxConfig) -> ArchiveRoutingPlan:
    """Discover and classify archived pairs without updating any workspace files."""
    root = validate_archive_root(config)
    # Journal discovery also validates the Split root and its separation from Archive.
    pending = {item.archive_relative_path: item for item in list_pending_candidates(config)}
    entries: list[RoutingEntry] = []

    def inspect(archive: Path, pdf: Path, sidecar: Path) -> list[ArchiveFinding]:
        if pdf.relative_to(archive) in pending:
            return []
        entry = _inspect_routing_pair(archive, pdf, sidecar)
        if isinstance(entry, list):
            return entry
        entries.append(entry)
        return []

    inventory = scan_archive_pairs(root, inspect)
    pending_paths = {
        candidate.archive_relative_path.with_suffix(suffix)
        for candidate in pending.values() for suffix in (".pdf", ".json", ".md")
    }
    inventory_issues: dict[Path, set[str]] = defaultdict(set)
    for finding in inventory.findings:
        relative = finding.relative_path
        if relative in pending_paths:
            continue
        if relative.suffix.lower() in {".json", ".md"}:
            relative = relative.with_suffix(".pdf")
        inventory_issues[relative].add(finding.kind)
    for index, entry in enumerate(entries):
        if entry.outcome == RoutingOutcome.INVALID:
            inventory_issues[entry.relative_path].add(entry.reason)
            entries[index] = replace(
                entry, reason=", ".join(sorted(inventory_issues.pop(entry.relative_path))),
            )
    entries.extend(
        RoutingEntry(relative, RoutingOutcome.INVALID, ", ".join(sorted(reasons)))
        for relative, reasons in inventory_issues.items()
    )
    for relative, candidate in pending.items():
        entries.append(RoutingEntry(
            relative, RoutingOutcome.DEFINITIVE, "interrupted move can be resumed",
            candidate.document_id, candidate, pending=True,
        ))

    checked = []
    for entry in _check_destination_conflicts(entries, config.split_path):
        if entry.outcome == RoutingOutcome.DEFINITIVE and entry.candidate is not None:
            try:
                validate_candidate(entry.candidate, config)
            except RoutingMoveError as exc:
                entry = replace(entry, outcome=RoutingOutcome.INVALID, reason=str(exc))
        checked.append(entry)
    checked.sort(key=lambda entry: (entry.relative_path.as_posix(), entry.reason))
    return ArchiveRoutingPlan(inventory.pdf_candidates, tuple(checked))


def apply_archive_routing(plan: ArchiveRoutingPlan, config: AktenfuxConfig) -> ArchiveRoutingResult:
    """Revalidate the confirmed plan before any move, with a receipt for each item."""
    if plan != plan_archive_routing(config):
        raise RoutingMoveError("The archive routing plan changed. Run a fresh preview before applying.")
    moved = []
    failures = []
    for entry in plan.candidates:
        assert entry.candidate is not None
        try:
            move_candidate(entry.candidate, config)
        except RoutingMoveError as exc:
            failures.append(replace(entry, outcome=RoutingOutcome.INVALID, reason=str(exc)))
        else:
            moved.append(entry)
    return ArchiveRoutingResult(tuple(moved), tuple(failures))
