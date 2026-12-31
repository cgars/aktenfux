"""Recoverable, no-overwrite publication of approved Archive documents."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path, PureWindowsPath
from typing import BinaryIO

from pydantic import ValidationError

from aktenfux import db
from aktenfux.archive_check import (
    _CATEGORY_JOURNAL_DIR,
    _MAX_SIDECAR_BYTES,
    _category_findings,
    _check_directory,
    _is_link,
    _name_key,
    _open_archive_file,
    _same_snapshot,
    VerifiedArchivePair,
    validate_archive_root,
)
from aktenfux.config import AktenfuxConfig
from aktenfux.routing_policy import RoutingDecision, assess_routing
from aktenfux.schema import SidecarDocument
from aktenfux.split import _validate_lifecycle_root, _write_bytes_exclusive, _write_json_atomic
from aktenfux.storage import markdown_path_for, paths_overlap, sha256_stream

_JOURNAL_DIR = ".archive-routing-transition"
_JOURNAL_NAME = "transition-state.json"
_LOCK_NAME = "writer.lock"
_JOURNAL_LIMIT = 16 * 1024
_HASH = re.compile(r"[a-f0-9]{64}")
_DOCUMENT_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_SUFFIXES = (".pdf", ".md", ".json")
_PHASES = ("publishing", "cleaning", "finalizing")
_TEMPORARY = re.compile(r"\.(transition-state\.json|payload\.(?:pdf|md|json))\.[a-z0-9_]{8}\.tmp")


class RoutingMoveError(ValueError):
    """The routing move could not safely proceed."""


@dataclass(frozen=True)
class SourceSeal:
    device: int
    inode: int
    size: int
    mtime_ns: int
    ctime_ns: int

    @classmethod
    def from_stat(cls, metadata: os.stat_result) -> SourceSeal:
        return cls(
            metadata.st_dev, metadata.st_ino, metadata.st_size,
            metadata.st_mtime_ns, metadata.st_ctime_ns,
        )


@dataclass(frozen=True)
class RouteCandidate:
    archive_relative_path: Path
    document_id: str
    pdf_sha256: str
    sidecar_sha256: str
    markdown_sha256: str | None = None
    pdf_seal: SourceSeal = field(kw_only=True)
    sidecar_seal: SourceSeal = field(kw_only=True)
    markdown_seal: SourceSeal | None = field(default=None, kw_only=True)
    category_destination: Path | None = field(default=None, kw_only=True)

    @property
    def destination_relative_path(self) -> Path:
        return self.category_destination or Path(self.archive_relative_path.name)


def capture_candidate(
    archive: Path, pdf: Path, verified: VerifiedArchivePair, *,
    category_destination: Path | None = None,
) -> RouteCandidate:
    """Bind the verified pair and its optional Markdown to the proposed move."""
    markdown_digest = None
    markdown_seal = None
    markdown = markdown_path_for(pdf)
    try:
        markdown.lstat()
    except FileNotFoundError:
        pass
    else:
        with _open_archive_file(archive, markdown) as stream:
            markdown_digest = sha256_stream(stream)
            markdown_seal = SourceSeal.from_stat(os.fstat(stream.fileno()))
    return RouteCandidate(
        archive_relative_path=pdf.relative_to(archive),
        document_id=verified.document.id,
        pdf_sha256=verified.document.sha256.lower(),
        sidecar_sha256=verified.sidecar_sha256,
        markdown_sha256=markdown_digest,
        pdf_seal=SourceSeal.from_stat(verified.pdf_snapshot),
        sidecar_seal=SourceSeal.from_stat(verified.sidecar_snapshot),
        markdown_seal=markdown_seal,
        category_destination=category_destination,
    )


@dataclass(frozen=True)
class _Artifact:
    suffix: str
    source: Path
    destination: Path
    stage: Path
    source_hash: str | None
    destination_hash: str | None
    source_seal: SourceSeal | None


@dataclass(frozen=True)
class _Journal:
    candidate: RouteCandidate
    sidecar_destination_hash: str
    phase: str


@dataclass(frozen=True)
class _Move:
    archive: Path
    target_root: Path
    operation: Path
    journal: _Journal
    artifacts: tuple[_Artifact, ...]
    sidecar_bytes: bytes | None
    index_path: Path | None
    allowed_categories: list[str]

    @property
    def target_directory(self) -> Path:
        return self.artifacts[0].destination.parent


def _valid_seal(seal: SourceSeal) -> bool:
    return (
        isinstance(seal, SourceSeal)
        and all(type(value) is int for value in asdict(seal).values())
        and min(seal.device, seal.inode, seal.size) >= 0
    )


def _valid_relative_pdf(relative: Path) -> bool:
    return (
        not relative.is_absolute() and relative.suffix == ".pdf"
        and len(relative.as_posix().encode("utf-8")) <= 4096
        and _name_key(relative.parts[0]) != _name_key(_CATEGORY_JOURNAL_DIR)
        and not any(
            part in {".", ".."} or part.endswith((".", " "))
            or PureWindowsPath(part).is_reserved()
            or any(character in '\\:<>|?*"\0' or ord(character) < 32 for character in part)
            for part in relative.parts
        )
    )


def _validate_candidate_input(candidate: RouteCandidate) -> None:
    source = candidate.archive_relative_path
    target = candidate.category_destination
    if (
        not _valid_relative_pdf(source)
        or (target is not None and (
            not _valid_relative_pdf(target) or len(target.parts) < 2
            or target.name != source.name or _name_key(source.as_posix()) == _name_key(target.as_posix())
        ))
        or not _DOCUMENT_ID.fullmatch(candidate.document_id)
        or not _HASH.fullmatch(candidate.pdf_sha256)
        or not _HASH.fullmatch(candidate.sidecar_sha256)
        or not _valid_seal(candidate.pdf_seal)
        or not _valid_seal(candidate.sidecar_seal)
        or (candidate.markdown_sha256 is None) != (candidate.markdown_seal is None)
        or (candidate.markdown_seal is not None and not _valid_seal(candidate.markdown_seal))
        or (candidate.markdown_sha256 is not None and not _HASH.fullmatch(candidate.markdown_sha256))
    ):
        raise RoutingMoveError("Archive routing candidate has an invalid path or identity.")


def _candidate_payload(candidate: RouteCandidate) -> dict[str, object]:
    payload = {
        "archive_relative_path": candidate.archive_relative_path.as_posix(),
        "document_id": candidate.document_id,
        "pdf_sha256": candidate.pdf_sha256,
        "sidecar_sha256": candidate.sidecar_sha256,
        "markdown_sha256": candidate.markdown_sha256,
        "pdf_seal": asdict(candidate.pdf_seal),
        "sidecar_seal": asdict(candidate.sidecar_seal),
        "markdown_seal": asdict(candidate.markdown_seal) if candidate.markdown_seal is not None else None,
    }
    if candidate.category_destination is not None:
        payload["category_destination"] = candidate.category_destination.as_posix()
    return payload


def _operation_name(relative_path: str) -> str:
    # All variants of the same destination share a reservation.
    return hashlib.sha256(_name_key(relative_path).encode("utf-8")).hexdigest()


def _roots(config: AktenfuxConfig) -> tuple[Path, Path]:
    _check_directory(config.base_dir, config.base_dir)
    archive = validate_archive_root(config)
    split = _validate_lifecycle_root(
        base_dir=config.base_dir, root=config.split_path, configured_name=config.split_dir,
        label="split", must_exist=False,
    )
    if split != config.split_path or any(
        character in config.split_dir for character in "/\\:\0"
    ):
        raise RoutingMoveError("Split must be a direct child of the workspace.")
    for other in (
        config.inbox_path, config.review_path, config.imported_path,
        config.error_path, config.dry_run_path, archive,
    ):
        if (
            paths_overlap(split, other)
            or paths_overlap(split, other.resolve())
            or (split.exists() and other.exists() and split.samefile(other))
        ):
            raise RoutingMoveError("Split overlaps another lifecycle directory.")
    return archive, split


def _metadata(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _regular(metadata: os.stat_result, links: int = 1) -> bool:
    return not _is_link(metadata) and stat.S_ISREG(metadata.st_mode) and metadata.st_nlink == links


def _matching_names(directory: Path, stem: str) -> set[str]:
    return {
        entry.name for entry in directory.iterdir()
        if entry.suffix.lower() in _SUFFIXES and _name_key(entry.stem) == _name_key(stem)
    }


def _read_bounded(stream: BinaryIO, limit: int) -> bytes:
    payload = stream.read(limit + 1)
    if len(payload) > limit:
        raise RoutingMoveError("Archive routing metadata exceeds its size limit.")
    return payload


def _unique_json_fields(items: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in items:
        if key in result:
            raise RoutingMoveError("Archive routing metadata contains duplicate fields.")
        result[key] = value
    return result


def _temporary_artifacts(operation: Path) -> dict[Path, Path]:
    """Recognize private temporary siblings created by the split atomic writers."""
    temporary = {}
    for entry in operation.iterdir():
        match = _TEMPORARY.fullmatch(entry.name)
        if match is None:
            continue
        target = operation / match[1]
        metadata = entry.lstat()
        target_metadata = _metadata(target)
        if not (
            _regular(metadata) or (
                _regular(metadata, 2) and target_metadata is not None
                and _regular(target_metadata, 2) and os.path.samestat(metadata, target_metadata)
            )
        ):
            raise RoutingMoveError("Archive routing temporary artifact is unsafe.")
        temporary[entry] = target
    return temporary


def _temporary_link(operation: Path, target: Path) -> Path:
    links = [
        path for path, linked_target in _temporary_artifacts(operation).items()
        if linked_target == target and path.lstat().st_nlink == 2
    ]
    if len(links) != 1:
        raise RoutingMoveError("Archive routing artifact has an unexpected hard link.")
    return links[0]


@contextmanager
def _open_linked_file(root: Path, path: Path, alias: Path) -> Iterator[BinaryIO]:
    """Read an artifact linked only to its known private staging or temporary file."""
    for entry in (path, alias):
        _check_directory(root, entry.parent)
    initial = path.lstat()
    other = alias.lstat()
    if not (_regular(initial, 2) and _regular(other, 2) and os.path.samestat(initial, other)):
        raise RoutingMoveError("Archive routing linked artifact has an unsafe identity.")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        if not _same_snapshot(initial, os.fstat(stream.fileno())):
            raise RoutingMoveError("Archive routing linked artifact changed during opening.")
        yield stream
    for entry in (path, alias):
        _check_directory(root, entry.parent)
        if not _same_snapshot(initial, entry.lstat()):
            raise RoutingMoveError("Archive routing linked artifact changed during reading.")


def _open_operation_file(root: Path, path: Path) -> AbstractContextManager[BinaryIO]:
    if path.lstat().st_nlink == 2:
        return _open_linked_file(root, path, _temporary_link(path.parent, path))
    return _open_archive_file(root, path)


def _discard_temporaries(move: _Move) -> None:
    _check_directory(move.target_root, move.operation)
    for path in _temporary_artifacts(move.operation):
        path.unlink()
    _sync_directory(move.operation)


def _read_journal(target_root: Path, operation: Path) -> _Journal | None:
    if _metadata(operation) is None:
        return None
    _check_directory(target_root, operation)
    path = operation / _JOURNAL_NAME
    if _metadata(path) is None:
        journal_temps = {
            entry for entry, target in _temporary_artifacts(operation).items() if target == path
        }
        if set(operation.iterdir()) - journal_temps:
            raise RoutingMoveError("Archive routing staging has no journal.")
        return None
    try:
        with _open_operation_file(target_root, path) as stream:
            value = json.loads(_read_bounded(stream, _JOURNAL_LIMIT), object_pairs_hook=_unique_json_fields)
        if type(value["version"]) is int and value["version"] == 1:
            raise RoutingMoveError("Archive routing journal version 1 has no source identity seals.")
        paths = value["candidate"]
        candidate = RouteCandidate(
            Path(paths["archive_relative_path"]), paths["document_id"], paths["pdf_sha256"],
            paths["sidecar_sha256"], paths["markdown_sha256"],
            pdf_seal=SourceSeal(**paths["pdf_seal"]),
            sidecar_seal=SourceSeal(**paths["sidecar_seal"]),
            markdown_seal=(
                SourceSeal(**paths["markdown_seal"]) if paths["markdown_seal"] is not None else None
            ),
            category_destination=(
                Path(paths["category_destination"]) if "category_destination" in paths else None
            ),
        )
        _validate_candidate_input(candidate)
        journal = _Journal(candidate, value["sidecar_destination_hash"], value["phase"])
        if (
            value != _journal_payload(journal)
            or type(value["version"]) is not int
            or not _HASH.fullmatch(journal.sidecar_destination_hash)
            or journal.phase not in _PHASES
            or (candidate.category_destination is not None) != (
                operation.parent.name == _CATEGORY_JOURNAL_DIR
            )
            or operation.name != _operation_name(candidate.destination_relative_path.as_posix())
        ):
            raise RoutingMoveError("Archive routing journal is invalid.")
        return journal
    except RoutingMoveError:
        raise
    except (OSError, UnicodeError, KeyError, TypeError, RecursionError, ValueError) as exc:
        raise RoutingMoveError("Archive routing journal is invalid or unsafe.") from exc


def _journal_payload(journal: _Journal) -> dict[str, object]:
    return {
        "version": 2,
        "candidate": _candidate_payload(journal.candidate),
        "sidecar_destination_hash": journal.sidecar_destination_hash,
        "phase": journal.phase,
    }


def list_pending_candidates(
    config: AktenfuxConfig, *, categories: bool = False,
) -> tuple[RouteCandidate, ...]:
    """Read validated journals without creating any recovery artifacts."""
    try:
        if categories:
            target_root = validate_archive_root(config)
            operations = target_root / _CATEGORY_JOURNAL_DIR
        else:
            _, target_root = _roots(config)
            operations = target_root / _JOURNAL_DIR
        if _metadata(operations) is None:
            return ()
        _check_directory(target_root, operations)
        candidates = []
        for operation in sorted(operations.iterdir()):
            if operation.name == _LOCK_NAME:
                continue
            if not _HASH.fullmatch(operation.name):
                raise RoutingMoveError("Archive routing journal directory contains an unsafe entry.")
            journal = _read_journal(target_root, operation)
            if journal is not None:
                candidates.append(journal.candidate)
        return tuple(candidates)
    except RoutingMoveError:
        raise
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise RoutingMoveError("Could not safely read the archive routing journals.") from exc


def is_archive_routing_pending(split: Path, pdf_name: str) -> bool:
    """Check the destination reservation without accessing Archive."""
    try:
        operations = split / _JOURNAL_DIR
        if _metadata(operations) is None:
            return False
        _check_directory(split, operations)
        return _read_journal(split, operations / _operation_name(pdf_name)) is not None
    except RoutingMoveError:
        raise
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise RoutingMoveError("Could not verify an archive routing destination reservation.") from exc


def _read_sidecar(
    payload: bytes, path: Path, candidate: RouteCandidate,
    archive: Path, allowed_categories: list[str],
) -> SidecarDocument:
    try:
        document = SidecarDocument.model_validate_json(payload)
    except ValidationError as exc:
        raise RoutingMoveError("Archive routing sidecar is invalid.") from exc
    if (
        document.id != candidate.document_id or document.status != "approved"
        or Path(document.current_path) != path
        or document.sha256.lower() != candidate.pdf_sha256
    ):
        raise RoutingMoveError("Archive routing sidecar identity or approval changed.")
    decision = assess_routing(document.document_integrity)
    if candidate.category_destination is None:
        if document.split_operations or decision != RoutingDecision.SPLIT_REQUIRED:
            raise RoutingMoveError("Archive routing split evidence changed.")
    else:
        findings = _category_findings(
            archive, archive / candidate.archive_relative_path, document, allowed_categories,
        )
        if (
            decision != RoutingDecision.ARCHIVE_ELIGIBLE
            or not any(f.preview_relative_path == candidate.category_destination for f in findings)
        ):
            raise RoutingMoveError("Archive category or its configured destination changed.")
    return document


def _check_source_seal(metadata: os.stat_result, seal: SourceSeal | None) -> None:
    if not _regular(metadata) or SourceSeal.from_stat(metadata) != seal:
        raise RoutingMoveError("Archive routing source identity changed.")


@contextmanager
def _open_sealed_source(
    root: Path, path: Path, seal: SourceSeal | None,
) -> Iterator[BinaryIO]:
    with _open_archive_file(root, path) as stream:
        _check_source_seal(os.fstat(stream.fileno()), seal)
        yield stream
    _check_directory(root, path.parent)
    _check_source_seal(path.lstat(), seal)


def _destination_sidecar(
    archive: Path, source: Path, destination: Path, candidate: RouteCandidate,
    allowed_categories: list[str],
) -> bytes:
    with _open_sealed_source(archive, source.with_suffix(".json"), candidate.sidecar_seal) as stream:
        payload = _read_bounded(stream, _MAX_SIDECAR_BYTES)
    if hashlib.sha256(payload).hexdigest() != candidate.sidecar_sha256:
        raise RoutingMoveError("Source sidecar hash changed.")
    _read_sidecar(payload, source, candidate, archive, allowed_categories)
    value = json.loads(payload, object_pairs_hook=_unique_json_fields)
    value["current_path"] = str(destination)
    updated = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(updated) > _MAX_SIDECAR_BYTES:
        raise RoutingMoveError("Moved sidecar would exceed its size limit.")
    return updated


def _source_metadata(move: _Move, artifact: _Artifact) -> os.stat_result | None:
    _check_directory(move.archive, artifact.source.parent)
    initial = _metadata(artifact.source)
    if initial is None:
        if move.journal.phase == "publishing" and artifact.source_hash is not None:
            raise RoutingMoveError("Archive routing source artifact disappeared.")
        return None
    if artifact.source_hash is None or move.journal.phase == "finalizing":
        raise RoutingMoveError("Unexpected archive routing source artifact.")
    _check_source_seal(initial, artifact.source_seal)
    return initial


def _verify_source(move: _Move, artifact: _Artifact) -> os.stat_result | None:
    initial = _source_metadata(move, artifact)
    if initial is None:
        return None
    with _open_sealed_source(move.archive, artifact.source, artifact.source_seal) as stream:
        digest = sha256_stream(stream)
        if digest != artifact.source_hash or not _same_snapshot(initial, os.fstat(stream.fileno())):
            raise RoutingMoveError("Archive routing source hash or identity changed.")
    return initial


def _check_category_directory(root: Path, directory: Path, *, create: bool = False) -> bool:
    """Validate existing components and optionally create the exact missing directories."""
    current = root
    _check_directory(root, current)
    for component in directory.relative_to(root).parts:
        names = {path.name for path in current.iterdir() if _name_key(path.name) == _name_key(component)}
        if names - {component}:
            raise RoutingMoveError("Archive category directory has a case or Unicode collision.")
        parent = current
        current = parent / component
        if not names:
            if not create:
                return False
            current.mkdir(exist_ok=True)
            _sync_directory(parent)
        _check_directory(root, current)
    return True


def _target_directory_exists(move: _Move, *, create: bool = False) -> bool:
    if move.journal.candidate.category_destination is not None:
        return _check_category_directory(move.target_root, move.target_directory, create=create)
    if _metadata(move.target_root) is None:
        return False
    _check_directory(move.target_root, move.target_directory)
    return True


def _verify_output(
    move: _Move, artifact: _Artifact, *, required: bool,
) -> SidecarDocument | None:
    destination = artifact.destination
    stage = artifact.stage
    destination_exists = _target_directory_exists(move)
    if _metadata(move.operation) is not None:
        _check_directory(move.target_root, move.operation)
    target_stat = _metadata(destination) if destination_exists else None
    stage_stat = _metadata(stage)
    if artifact.destination_hash is None:
        if target_stat is not None or stage_stat is not None:
            raise RoutingMoveError("Archive routing destination collision or unexpected staged file.")
        return
    if target_stat is None and (required or move.journal.phase != "publishing"):
        raise RoutingMoveError("Previously published archive routing destination is missing.")
    if target_stat is not None and stage_stat is None and move.journal.phase != "finalizing":
        raise RoutingMoveError("Archive routing destination collision.")
    if target_stat is not None and stage_stat is not None:
        if not (
            _regular(stage_stat, 2) and _regular(target_stat, 2)
            and os.path.samestat(target_stat, stage_stat)
        ):
            raise RoutingMoveError("Archive routing destination collision.")
        opener = _open_linked_file(move.target_root, destination, stage)
    elif target_stat is not None:
        opener = _open_archive_file(move.target_root, destination)
    elif stage_stat is not None:
        opener = _open_operation_file(move.target_root, stage)
    else:
        return
    with opener as stream:
        payload = _read_bounded(stream, _MAX_SIDECAR_BYTES) if artifact.suffix == ".json" else None
        digest = hashlib.sha256(payload).hexdigest() if payload is not None else sha256_stream(stream)
    if digest != artifact.destination_hash:
        raise RoutingMoveError("Archive routing staged or published artifact hash mismatch.")
    if payload is not None:
        return _read_sidecar(
            payload, move.artifacts[0].destination, move.journal.candidate,
            move.archive, move.allowed_categories,
        )
    return None


def _verify_destinations(move: _Move, *, required: bool) -> None:
    if _target_directory_exists(move):
        allowed = {artifact.destination.name for artifact in move.artifacts}
        stem = move.artifacts[0].destination.stem
        if _matching_names(move.target_directory, stem) - allowed:
            raise RoutingMoveError("Archive routing destination collision.")
    for artifact in move.artifacts:
        _verify_output(move, artifact, required=required)


def _index_path(config: AktenfuxConfig) -> Path | None:
    if not config.use_sqlite_index:
        return None
    path = config.sqlite_path
    _check_directory(config.base_dir, config.base_dir)
    if (
        path.parent != config.base_dir
        or any(paths_overlap(path, root) for root in config.all_working_dirs())
    ):
        raise RoutingMoveError("Archive routing SQLite index must be a separate direct workspace file.")
    for suffix in ("", "-journal", "-wal", "-shm"):
        entry = path.with_name(path.name + suffix)
        if any(paths_overlap(entry, root) for root in config.all_working_dirs()):
            raise RoutingMoveError("Archive routing SQLite index or companion overlaps a lifecycle root.")
        metadata = _metadata(entry)
        if metadata is not None and not _regular(metadata):
            raise RoutingMoveError("Archive routing SQLite index or companion is unsafe.")
    return path if _metadata(path) is not None else None


def _preflight(
    candidate: RouteCandidate, config: AktenfuxConfig, *, validate_index: bool = False,
) -> tuple[_Move, bool]:
    _validate_candidate_input(candidate)
    if candidate.category_destination is None:
        archive, target_root = _roots(config)
        staging = _JOURNAL_DIR
    else:
        _check_directory(config.base_dir, config.base_dir)
        archive = target_root = validate_archive_root(config)
        staging = _CATEGORY_JOURNAL_DIR
        _check_category_directory(archive, archive / staging)
    relative = candidate.destination_relative_path
    operation = target_root / staging / _operation_name(relative.as_posix())
    if _metadata(operation.parent) is not None:
        _check_directory(target_root, operation.parent)
    journal = _read_journal(target_root, operation)
    if journal is not None and journal.candidate != candidate:
        raise RoutingMoveError("Archive routing candidate differs from the pending journal.")
    established = journal is not None
    source = archive / candidate.archive_relative_path
    destination = target_root / relative
    _check_directory(archive, source.parent)
    if _matching_names(source.parent, source.stem) - {source.with_suffix(s).name for s in _SUFFIXES}:
        raise RoutingMoveError("Archive routing source has ambiguous companions.")

    sidecar = None
    if _metadata(source.with_suffix(".json")) is not None:
        sidecar = _destination_sidecar(
            archive, source, destination, candidate, config.allowed_top_level_categories,
        )
    if sidecar is None and (journal is None or journal.phase == "publishing"):
        raise RoutingMoveError("Archive routing source sidecar disappeared.")
    if sidecar is not None:
        sidecar_hash = hashlib.sha256(sidecar).hexdigest()
        if journal is None:
            journal = _Journal(candidate, sidecar_hash, "publishing")
        elif sidecar_hash != journal.sidecar_destination_hash:
            raise RoutingMoveError("Archive routing journal disagrees with the source sidecar.")
    assert journal is not None
    artifact_hashes = {
        ".pdf": (candidate.pdf_sha256, candidate.pdf_sha256, candidate.pdf_seal),
        ".md": (candidate.markdown_sha256, candidate.markdown_sha256, candidate.markdown_seal),
        ".json": (candidate.sidecar_sha256, journal.sidecar_destination_hash, candidate.sidecar_seal),
    }
    artifacts = tuple(
        _Artifact(
            suffix, source.with_suffix(suffix), destination.with_suffix(suffix),
            operation / ("payload" + suffix), *artifact_hashes[suffix],
        )
        for suffix in _SUFFIXES
    )
    index_path = _index_path(config) if validate_index else None
    move = _Move(
        archive, target_root, operation, journal, artifacts, sidecar, index_path,
        config.allowed_top_level_categories,
    )
    for artifact in artifacts:
        _verify_source(move, artifact)
    _verify_destinations(move, required=journal.phase != "publishing")
    return move, established


def validate_candidate(candidate: RouteCandidate, config: AktenfuxConfig) -> None:
    """Check a confirmed or pending transition without writing artifacts or SQLite."""
    try:
        _preflight(candidate, config)
    except RoutingMoveError:
        raise
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise RoutingMoveError("Could not validate archive routing sources and destinations safely.") from exc


def _sync_directory(path: Path) -> None:
    # Windows does not expose a directory file descriptor through os.open.
    if os.name == "nt":
        return
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def _lock_operations(target_root: Path, staging: str = _JOURNAL_DIR) -> Iterator[None]:
    """Serialize mutating actors without leaving a stale lock after process death."""
    operations = target_root / staging
    if staging == _CATEGORY_JOURNAL_DIR:
        _check_category_directory(target_root, operations, create=True)
    else:
        for directory in (target_root, operations):
            directory.mkdir(exist_ok=True)
            _check_directory(target_root, directory)
            _sync_directory(directory.parent)
    lock = operations / _LOCK_NAME
    initial = _metadata(lock)
    if initial is not None and not _regular(initial):
        raise RoutingMoveError("Archive routing writer lock is unsafe.")
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(lock, flags, 0o600)
    try:
        _check_directory(target_root, operations)
        opened = os.fstat(fd)
        on_disk = lock.lstat()
        if not (_regular(opened) and _regular(on_disk) and os.path.samestat(opened, on_disk)):
            raise RoutingMoveError("Archive routing writer lock changed during opening.")
        try:
            if os.name == "nt":
                import msvcrt  # noqa: PLC0415

                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl  # noqa: PLC0415

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RoutingMoveError(
                "Could not acquire the archive routing writer lock. Retry after other writers finish."
            ) from exc
        yield
    finally:
        os.close(fd)


def _persist_phase(move: _Move, phase: str) -> None:
    _check_directory(move.target_root, move.operation)
    journal_path = move.operation / _JOURNAL_NAME
    _write_json_atomic(
        journal_path, _journal_payload(_Journal(
            move.journal.candidate, move.journal.sidecar_destination_hash, phase,
        )),
    )
    _sync_directory(move.operation)


def _start(move: _Move) -> None:
    _check_directory(move.target_root, move.operation.parent)
    move.operation.mkdir(exist_ok=True)
    _check_directory(move.target_root, move.operation)
    _sync_directory(move.operation.parent)
    _discard_temporaries(move)
    journal_path = move.operation / _JOURNAL_NAME
    payload = json.dumps(_journal_payload(move.journal), indent=2).encode("utf-8")
    _write_bytes_exclusive(journal_path, payload)
    _sync_directory(move.operation)


def _stage(move: _Move, artifact: _Artifact) -> None:
    _check_directory(move.target_root, move.operation)
    _source_metadata(move, artifact)
    if artifact.destination_hash is None or _metadata(artifact.stage) is not None:
        return
    if artifact.suffix == ".json":
        assert move.sidecar_bytes is not None
        _write_bytes_exclusive(artifact.stage, move.sidecar_bytes)
    else:
        with _open_sealed_source(move.archive, artifact.source, artifact.source_seal) as stream:
            _write_bytes_exclusive(artifact.stage, stream)
    _sync_directory(move.operation)
    _verify_output(move, artifact, required=False)


def _publish(move: _Move, artifact: _Artifact) -> None:
    _verify_output(move, artifact, required=False)
    if artifact.destination_hash is None or _metadata(artifact.destination) is not None:
        return
    try:
        os.link(artifact.stage, artifact.destination, follow_symlinks=False)
    except FileExistsError as exc:
        raise RoutingMoveError("Archive routing destination collision.") from exc
    except (OSError, NotImplementedError) as exc:
        raise RoutingMoveError(
            "Archive routing publication needs exclusive hard links at the destination. Archive originals remain."
        ) from exc
    _sync_directory(move.target_directory)
    _verify_output(move, artifact, required=True)


def _clean_sources(move: _Move, config: AktenfuxConfig) -> None:
    for artifact in move.artifacts:
        _verify_destinations(move, required=True)
        initial = _verify_source(move, artifact)
        if initial is not None:
            current = _source_metadata(move, artifact)
            if current is None or not _same_snapshot(initial, current):
                raise RoutingMoveError("Archive routing source changed before cleanup.")
            artifact.source.unlink()
            _sync_directory(artifact.source.parent)
    index_path = _index_path(config)
    if index_path != move.index_path:
        raise RoutingMoveError("Archive routing SQLite index changed during reconciliation.")
    if index_path is not None:
        document = _verify_output(move, move.artifacts[-1], required=True)
        assert document is not None
        db.update_status(
            index_path, document.id, "approved", current_path=document.current_path,
            approved_at=document.approved_at,
        )


def _finalize(move: _Move) -> None:
    for artifact in move.artifacts:
        _verify_output(move, artifact, required=True)
        if _metadata(artifact.stage) is not None:
            artifact.stage.unlink()
            _sync_directory(move.operation)
    _verify_destinations(move, required=True)
    if set(move.operation.iterdir()) != {move.operation / _JOURNAL_NAME}:
        raise RoutingMoveError("Archive routing operation contains unexpected staging artifacts.")
    (move.operation / _JOURNAL_NAME).unlink()
    _sync_directory(move.operation)
    move.operation.rmdir()
    _sync_directory(move.operation.parent)


def move_candidate(candidate: RouteCandidate, config: AktenfuxConfig) -> None:
    """Publish a validated pair, then clean only the verified Archive originals."""
    try:
        initial, _ = _preflight(candidate, config, validate_index=True)
        with _lock_operations(initial.target_root, initial.operation.parent.name):
            move, established = _preflight(candidate, config, validate_index=True)
            if established:
                _discard_temporaries(move)
            else:
                _start(move)
            if move.journal.phase == "publishing":
                for artifact in move.artifacts:
                    _stage(move, artifact)
                for artifact in move.artifacts:
                    _verify_source(move, artifact)
                _target_directory_exists(move, create=True)
                for artifact in move.artifacts:
                    for original in move.artifacts:
                        _source_metadata(move, original)
                    _publish(move, artifact)
                _verify_destinations(move, required=True)
                _sync_directory(move.target_directory)
                for artifact in move.artifacts:
                    _source_metadata(move, artifact)
                _persist_phase(move, "cleaning")
                move, _ = _preflight(candidate, config, validate_index=True)
            if move.journal.phase == "cleaning":
                _clean_sources(move, config)
                _persist_phase(move, "finalizing")
                move, _ = _preflight(candidate, config, validate_index=True)
            _finalize(move)
    except RoutingMoveError:
        raise
    except sqlite3.Error as exc:
        raise RoutingMoveError(
            "Archive routing SQLite update failed. Rerun reconciliation to resume the verified pair."
        ) from exc
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise RoutingMoveError(
            "Archive routing move interrupted or unsafe. Rerun reconciliation to inspect recovery."
        ) from exc
