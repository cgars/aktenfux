"""Pydantic schemas for LLM responses and sidecar JSON documents."""
from __future__ import annotations

import re
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictFloat, StrictInt, field_validator, model_validator


# Maximum characters for the auto-filled short description / summary_short.
# Also used by llm.py as the last-resort fallback length.
DESCRIPTION_SHORT_MAX_CHARS = 120

# ---------------------------------------------------------------------------
# Coercion helpers shared across models
# ---------------------------------------------------------------------------

# Strings a German (or other) LLM might use to express "no value".
_NONE_LIKE_VALUES: frozenset[str] = frozenset({
    "", "null", "none", "n/a", "na", "-", "—", "unbekannt",
    "keine", "keine angabe", "nicht angegeben", "nicht bekannt",
    "unknown", "not available",
})

# Valid DocumentType literals (kept in sync with the Literal below).
_VALID_DOCUMENT_TYPES: frozenset[str] = frozenset({
    "Invoice", "Contract", "Notice", "Policy", "BankStatement",
    "Letter", "Receipt", "Manual", "Other",
})

# German / common aliases → canonical English DocumentType.
_DOCUMENT_TYPE_ALIASES: dict[str, str] = {
    "rechnung": "Invoice",
    "faktura": "Invoice",
    "vertrag": "Contract",
    "rahmenvertrag": "Contract",
    "dienstleistungsvertrag": "Contract",
    "bescheid": "Notice",
    "schreiben": "Letter",
    "brief": "Letter",
    "mitteilung": "Letter",
    "police": "Policy",
    "versicherungspolice": "Policy",
    "kontoauszug": "BankStatement",
    "kontoübersicht": "BankStatement",
    "quittung": "Receipt",
    "kassenbon": "Receipt",
    "kassenzettel": "Receipt",
    "beleg": "Receipt",
    "anleitung": "Manual",
    "handbuch": "Manual",
    "bedienungsanleitung": "Manual",
    "gebrauchsanweisung": "Manual",
    "sonstiges": "Other",
    "anderes": "Other",
}


# ---------------------------------------------------------------------------
# Document type and category enums
# ---------------------------------------------------------------------------

DocumentType = Literal[
    "Invoice",
    "Contract",
    "Notice",
    "Policy",
    "BankStatement",
    "Letter",
    "Receipt",
    "Manual",
    "Other",
]


# ---------------------------------------------------------------------------
# Document integrity / multi-document scan assessment
# ---------------------------------------------------------------------------


RecommendedIntegrityAction = Literal["none", "run_split_detection", "manual_review"]


class DocumentIntegrity(BaseModel):
    """Assessment of whether a PDF may contain multiple logical documents."""

    possible_multi_document_scan: bool
    suspected_document_count: int = Field(ge=1)
    confidence: float = Field(ge=0.0, le=1.0)
    reason: str
    recommended_action: RecommendedIntegrityAction

    @field_validator("confidence", mode="before")
    @classmethod
    def normalize_confidence(cls, v: Any) -> Any:
        """Normalize a percentage confidence value (e.g. 85) to a fraction (0.85)."""
        if isinstance(v, (int, float)) and v > 1.0:
            normalized = v / 100.0
            # Clamp in case the percentage itself is out of range.
            return min(max(normalized, 0.0), 1.0)
        return v


def default_document_integrity() -> DocumentIntegrity:
    """Return the default single-document integrity assessment for sidecars."""

    return DocumentIntegrity(
        possible_multi_document_scan=False,
        suspected_document_count=1,
        confidence=0.0,
        reason="No document integrity assessment was provided.",
        recommended_action="none",
    )


# ---------------------------------------------------------------------------
# Amount sub-model
# ---------------------------------------------------------------------------


class Amount(BaseModel):
    label: str
    amount: float
    currency: str = "EUR"

    @field_validator("amount", mode="before")
    @classmethod
    def parse_german_number(cls, v: Any) -> Any:
        """Accept German-style number strings such as '1.500,00' or '500,99'.

        German convention: dot = thousands separator, comma = decimal separator.
        When both separators appear the dot is treated as the thousands separator
        and the comma as the decimal separator (e.g. "1.500,00" → 1500.0).
        When only a comma appears it is treated as the decimal separator.
        Currency symbols and surrounding whitespace are stripped before parsing.
        Note: when both separators are present this logic always assumes German
        format; English format "1,500.00" yields the same numeric result (1500.0).
        """
        if not isinstance(v, str):
            return v
        # Strip currency symbols, letters, and surrounding whitespace.
        # Hyphen at the start of the character class ensures it is treated as a
        # literal rather than a range indicator.
        cleaned = re.sub(r"[^-\d,.]", "", v.strip())
        if not cleaned:
            return 0.0
        # German format: "1.500,00" – dot is thousands separator, comma is decimal.
        if "," in cleaned and "." in cleaned:
            # Decide format by last separator: 1.500,00 (de) vs 1,500.00 (en)
            if cleaned.rfind(",") > cleaned.rfind("."):
                cleaned = cleaned.replace(".", "").replace(",", ".")
            else:
                cleaned = cleaned.replace(",", "")
        elif "," in cleaned:
            # Comma as decimal separator (e.g. "500,00").
            cleaned = cleaned.replace(",", ".")
        try:
            return float(cleaned)
        except ValueError:
            return 0.0


# ---------------------------------------------------------------------------
# Entities sub-model
# ---------------------------------------------------------------------------


class Entities(BaseModel):
    people: list[str] = Field(default_factory=list)
    organizations: list[str] = Field(default_factory=list)
    addresses: list[str] = Field(default_factory=list)
    contract_numbers: list[str] = Field(default_factory=list)
    invoice_numbers: list[str] = Field(default_factory=list)
    customer_numbers: list[str] = Field(default_factory=list)

    @field_validator(
        "people", "organizations", "addresses",
        "contract_numbers", "invoice_numbers", "customer_numbers",
        mode="before",
    )
    @classmethod
    def coerce_entity_list(cls, v: Any) -> Any:
        """Accept a comma/newline-separated string in place of a list."""
        if isinstance(v, str):
            if not v.strip():
                return []
            return [item.strip() for item in re.split(r"[,\n]", v) if item.strip()]
        if not isinstance(v, list):
            return []
        return v


# ---------------------------------------------------------------------------
# LLM analysis result (what the LLM returns)
# ---------------------------------------------------------------------------


class DocumentAnalysis(BaseModel):
    """Validated LLM response for a single document."""

    document_date: str | None = None
    correspondent: str | None = None
    document_type: DocumentType = "Other"
    topic: str = ""
    category: str | None = None
    tags: list[str] = Field(default_factory=list)

    summary_short: str = ""
    summary: str = ""
    key_points: list[str] = Field(default_factory=list)

    action_required: bool = False
    action_summary: str | None = None
    deadline: str | None = None

    amounts: list[Amount] = Field(default_factory=list)
    entities: Entities = Field(default_factory=Entities)

    suggested_folder: str = ""
    suggested_filename: str = ""
    confidence: Annotated[float, Field(ge=0.0, le=1.0)] = 0.0
    document_integrity: DocumentIntegrity

    @field_validator("category", mode="before")
    @classmethod
    def omit_non_string_category(cls, value: Any) -> str | None:
        return value if isinstance(value, str) else None

    @field_validator("document_type", mode="before")
    @classmethod
    def coerce_document_type(cls, v: Any) -> Any:
        """Map German/unknown type names to valid DocumentType; fall back to 'Other'."""
        if not isinstance(v, str):
            return "Other"
        if v in _VALID_DOCUMENT_TYPES:
            return v
        v_lower = v.lower().strip()
        # Accept valid types regardless of case (e.g. "invoice" → "Invoice").
        for canonical in _VALID_DOCUMENT_TYPES:
            if canonical.lower() == v_lower:
                return canonical
        # Try German / alias mapping.
        mapped = _DOCUMENT_TYPE_ALIASES.get(v_lower)
        if mapped:
            return mapped
        return "Other"

    @field_validator("confidence", mode="before")
    @classmethod
    def normalize_confidence(cls, v: Any) -> Any:
        """Normalize a percentage confidence value (e.g. 85) to a fraction (0.85)."""
        if isinstance(v, (int, float)) and v > 1.0:
            normalized = v / 100.0
            # Clamp in case the percentage itself is out of range.
            return min(max(normalized, 0.0), 1.0)
        return v

    @field_validator("document_date", "deadline", mode="before")
    @classmethod
    def empty_string_to_none(cls, v: Any) -> Any:
        if isinstance(v, str) and v.lower().strip() in _NONE_LIKE_VALUES:
            return None
        return v

    @field_validator("tags", "key_points", mode="before")
    @classmethod
    def coerce_to_string_list(cls, v: Any) -> Any:
        """Accept a comma/newline-separated string in place of a list."""
        if isinstance(v, str):
            if not v.strip():
                return []
            return [item.strip() for item in re.split(r"[,\n]", v) if item.strip()]
        if not isinstance(v, list):
            return []
        return v

    @field_validator("amounts", mode="before")
    @classmethod
    def coerce_amounts_list(cls, v: Any) -> Any:
        """Silently drop amount entries that are not dict-like, rather than failing."""
        if not isinstance(v, list):
            return []
        return [item for item in v if isinstance(item, (dict, Amount))]

    @field_validator("key_points")
    @classmethod
    def limit_key_points(cls, v: list[str]) -> list[str]:
        return v[:5]

    @model_validator(mode="after")
    def action_summary_requires_action_required(self) -> "DocumentAnalysis":
        if not self.action_required:
            self.action_summary = None
        return self

    @model_validator(mode="after")
    def ensure_summary_short(self) -> "DocumentAnalysis":
        """Fill summary_short from summary when the LLM leaves it blank."""
        if not self.summary_short and self.summary:
            self.summary_short = self.summary[:DESCRIPTION_SHORT_MAX_CHARS].rstrip()
        return self


# ---------------------------------------------------------------------------
# Sidecar document (stored as JSON next to the PDF)
# ---------------------------------------------------------------------------


DocumentStatus = Literal["review", "approved", "rejected", "error", "dry_run"]
SplitOperationState = Literal["in_progress", "completed"]


def _validate_boundary_list(value: list[int]) -> list[int]:
    normalized = sorted(set(value))
    if not normalized:
        raise ValueError("At least one boundary is required.")
    if normalized != value:
        raise ValueError("boundaries must be sorted and unique.")
    if normalized[0] < 2:
        raise ValueError("boundary values must be >= 2.")
    return value


def _validate_page_range(start_page: int, end_page: int) -> None:
    if start_page > end_page:
        raise ValueError("start_page must be less than or equal to end_page.")


class SplitPartPlan(BaseModel):
    """Planned output part for a split operation."""

    part_number: int = Field(ge=1, le=999)
    start_page: int = Field(ge=1)
    end_page: int = Field(ge=1)
    destination_filename: str = Field(min_length=1, max_length=255)

    @model_validator(mode="after")
    def validate_page_range(self) -> "SplitPartPlan":
        _validate_page_range(self.start_page, self.end_page)
        return self


class SplitOutputRecord(BaseModel):
    """Recorded output for split provenance."""

    part_number: int = Field(ge=1, le=999)
    start_page: int = Field(ge=1)
    end_page: int = Field(ge=1)
    filename: str = Field(min_length=1, max_length=255)
    sha256: str | None = Field(default=None, min_length=64, max_length=64)

    @model_validator(mode="after")
    def validate_page_range(self) -> "SplitOutputRecord":
        _validate_page_range(self.start_page, self.end_page)
        return self


class SplitProvenanceRecord(BaseModel):
    """Versioned provenance for a split operation on a source document."""

    schema_version: int = Field(default=1, ge=1, le=1)
    operation_id: str = Field(min_length=8, max_length=64)
    source_sha256: str = Field(min_length=64, max_length=64)
    source_page_count: int = Field(ge=2)
    boundaries: list[int] = Field(min_length=1)
    outputs: list[SplitOutputRecord] = Field(min_length=1)
    state: SplitOperationState
    created_at_utc: str = Field(min_length=20, max_length=40)
    completed_at_utc: str | None = Field(default=None, min_length=20, max_length=40)

    @field_validator("boundaries")
    @classmethod
    def validate_boundaries(cls, value: list[int]) -> list[int]:
        return _validate_boundary_list(value)


class SplitPlan(BaseModel):
    """Read-only split preview bound to an exact source identity."""

    operation_id: str = Field(min_length=8, max_length=64)
    document_id: str = Field(min_length=1, max_length=128)
    source_filename: str = Field(min_length=1, max_length=255)
    source_sha256: str = Field(min_length=64, max_length=64)
    source_page_count: int = Field(ge=2)
    boundaries: list[int] = Field(min_length=1)
    parts: list[SplitPartPlan] = Field(min_length=2)

    @field_validator("boundaries")
    @classmethod
    def validate_boundaries(cls, value: list[int]) -> list[int]:
        return _validate_boundary_list(value)


class SplitPartResult(BaseModel):
    """Executed split output details."""

    part_number: int = Field(ge=1, le=999)
    start_page: int = Field(ge=1)
    end_page: int = Field(ge=1)
    filename: str = Field(min_length=1, max_length=255)
    sha256: str = Field(min_length=64, max_length=64)

    @model_validator(mode="after")
    def validate_page_range(self) -> "SplitPartResult":
        _validate_page_range(self.start_page, self.end_page)
        return self


class SplitResult(BaseModel):
    """Result of executing a split plan."""

    operation_id: str = Field(min_length=8, max_length=64)
    document_id: str = Field(min_length=1, max_length=128)
    source_filename: str = Field(min_length=1, max_length=255)
    source_sha256: str = Field(min_length=64, max_length=64)
    source_page_count: int = Field(ge=2)
    boundaries: list[int] = Field(min_length=1)
    outputs: list[SplitPartResult] = Field(min_length=2)
    completed_at_utc: str = Field(min_length=20, max_length=40)


class SplitBoundaryEvidence(BaseModel):
    """Bounded page-level cue explaining a suggested split boundary."""

    model_config = ConfigDict(extra="forbid", strict=True)

    page: StrictInt = Field(ge=1, le=5000)
    cue: str = Field(min_length=1, max_length=240)

    @field_validator("cue")
    @classmethod
    def validate_cue(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("cue must not be blank.")
        return value


class SplitBoundaryCandidate(BaseModel):
    """One advisory proposal to split before a page."""

    model_config = ConfigDict(extra="forbid", strict=True)

    before_page: StrictInt = Field(ge=2, le=5000)
    confidence: StrictFloat = Field(ge=0.0, le=1.0, allow_inf_nan=False)
    rationale: str = Field(min_length=1, max_length=240)
    evidence: list[SplitBoundaryEvidence] = Field(default_factory=list, max_length=8)

    @field_validator("rationale")
    @classmethod
    def validate_rationale(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("rationale must not be blank.")
        return value


class SplitBoundarySuggestion(BaseModel):
    """Read-only boundary suggestions bound to one exact source snapshot."""

    model_config = ConfigDict(extra="forbid", strict=True)

    document_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    source_sha256: str = Field(min_length=64, max_length=64, pattern=r"^[a-f0-9]{64}$")
    source_page_count: StrictInt = Field(ge=1, le=5000)
    suggestion_provider: str = Field(min_length=1, max_length=120)
    candidates: list[SplitBoundaryCandidate] = Field(default_factory=list, max_length=64)
    warnings: list[str] = Field(default_factory=list, max_length=32)

    @field_validator("suggestion_provider")
    @classmethod
    def validate_suggestion_provider(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("suggestion_provider must not be blank.")
        return value

    @field_validator("warnings")
    @classmethod
    def validate_warnings(cls, value: list[str]) -> list[str]:
        for warning in value:
            if not warning.strip() or len(warning) > 240:
                raise ValueError("warnings must contain non-empty bounded strings.")
        return value

    @model_validator(mode="after")
    def validate_candidates(self) -> "SplitBoundarySuggestion":
        boundaries = [candidate.before_page for candidate in self.candidates]
        if any(boundary > self.source_page_count for boundary in boundaries):
            raise ValueError("candidate boundaries must be within source_page_count.")
        if boundaries != sorted(boundaries) or len(set(boundaries)) != len(boundaries):
            raise ValueError("candidate boundaries must be sorted and unique.")
        for candidate in self.candidates:
            for evidence in candidate.evidence:
                if evidence.page > self.source_page_count:
                    raise ValueError("evidence page must be within source_page_count.")
        return self


class SplitBoundaryProviderResponse(BaseModel):
    """Strict provider payload before source-bound wrapping."""

    model_config = ConfigDict(extra="forbid", strict=True)

    candidates: list[SplitBoundaryCandidate] = Field(default_factory=list, max_length=64)
    warnings: list[str] = Field(default_factory=list, max_length=32)

    @field_validator("warnings")
    @classmethod
    def validate_warnings(cls, value: list[str]) -> list[str]:
        for warning in value:
            if not warning.strip() or len(warning) > 240:
                raise ValueError("warnings must contain non-empty bounded strings.")
        return value

    @model_validator(mode="after")
    def validate_candidates(self) -> "SplitBoundaryProviderResponse":
        boundaries = [candidate.before_page for candidate in self.candidates]
        if boundaries != sorted(boundaries) or len(set(boundaries)) != len(boundaries):
            raise ValueError("candidate boundaries must be sorted and unique.")
        return self


class SidecarDocument(BaseModel):
    """The full sidecar JSON record stored alongside each PDF."""

    id: str
    original_path: str
    current_path: str
    sha256: str

    # Classification from LLM
    document_date: str | None = None
    correspondent: str | None = None
    document_type: DocumentType = "Other"
    category: str | None = None
    topic: str = ""
    tags: list[str] = Field(default_factory=list)

    # Summaries
    summary_short: str = ""
    summary: str = ""
    key_points: list[str] = Field(default_factory=list)

    # Actions
    action_required: bool = False
    action_summary: str | None = None
    deadline: str | None = None

    # Financials
    amounts: list[Amount] = Field(default_factory=list)
    entities: Entities = Field(default_factory=Entities)

    # Archive suggestions
    suggested_folder: str = ""
    suggested_filename: str = ""
    confidence: float = 0.0
    document_integrity: DocumentIntegrity = Field(default_factory=default_document_integrity)

    # Processing metadata
    model: str = ""
    processed_at: str = Field(
        default_factory=lambda: datetime.now().isoformat(timespec="seconds")
    )
    status: DocumentStatus = "review"
    warnings: list[str] = Field(default_factory=list)
    approved_at: str | None = None
    error_message: str | None = None
    split_operations: list[SplitProvenanceRecord] = Field(default_factory=list)

    @classmethod
    def from_analysis(
        cls,
        analysis: DocumentAnalysis,
        *,
        doc_id: str,
        original_path: str,
        current_path: str,
        sha256: str,
        model: str,
        warnings: list[str] | None = None,
    ) -> "SidecarDocument":
        return cls(
            id=doc_id,
            original_path=original_path,
            current_path=current_path,
            sha256=sha256,
            document_date=analysis.document_date,
            correspondent=analysis.correspondent,
            document_type=analysis.document_type,
            category=analysis.category,
            topic=analysis.topic,
            tags=analysis.tags,
            summary_short=analysis.summary_short,
            summary=analysis.summary,
            key_points=analysis.key_points,
            action_required=analysis.action_required,
            action_summary=analysis.action_summary,
            deadline=analysis.deadline,
            amounts=analysis.amounts,
            entities=analysis.entities,
            suggested_folder=analysis.suggested_folder,
            suggested_filename=analysis.suggested_filename,
            confidence=analysis.confidence,
            document_integrity=analysis.document_integrity,
            model=model,
            warnings=warnings or [],
        )
