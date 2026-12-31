# Aktenfux architecture

Status: maintained current-state and target-state baseline  
Last reviewed: 2026-10-12

Owner: project maintainers

Aktenfux is intended to be a local-first document processing and review workbench
for OCR-ready PDFs. It extracts embedded text, asks a configured inference
provider for structured proposals, and validates those proposals. Human review
before archival is a target invariant, not a complete current guarantee: lifecycle
root aliases and model-derived destination paths can both bypass review staging.

This document distinguishes the implementation currently present on `main` from
planned architecture. A planned box in a diagram is not a claim that the feature
already exists.

## ELI5

The target design is like a careful clerk. You place a letter in an inbox. The
clerk reads it, writes a suggested label on a separate index card, and puts both
into a review tray. The clerk may suggest where the letter belongs, but only you
may approve moving it into the archive. The current implementation gaps described
below mean this analogy is not yet an unconditional behavior guarantee.

The letter is the original PDF. The index card is the sidecar JSON. The optional
SQLite database is only a catalogue: losing the catalogue must not mean losing
the letter or its authoritative index card.

## Architectural principles

1. **Local first.** Private document content stays on systems explicitly chosen
   by the operator. Local inference is the default security boundary.
2. **Human-controlled archival.** Analysis creates proposals; explicit approval
   performs permanent archival.
3. **Sidecar authority.** The JSON sidecar is the authoritative Aktenfux record
   for a document. SQLite is a derived index only.
4. **Untrusted inputs.** PDFs, OCR text, model output, sidecars, configuration,
   filenames, and synchronized-folder events are validated at their boundaries.
5. **Deterministic filesystem control.** Semantic model output may inform local
   naming functions, but it must not directly control filesystem paths.
6. **Recoverable operations.** File and sidecar changes must be observable,
   retryable, and recoverable after interruption.
7. **One application core.** CLI, review UI, and future MCP tools call the same
   application services rather than reimplementing file operations.
8. **Explainable limits.** Confidence is not certainty, a summary is not the
   source document, and a model suggestion is not a verified fact.

## Current system context

<!-- diagram: current-system-context -->
```mermaid
flowchart TD
    U["Local user"] --> CLI["afu CLI"]
    U --> UI["Loopback split workbench"]
    CLI --> CORE["Aktenfux processing core"]
    UI --> SPLIT["Typed split services"]
    CLI --> SPLIT
    CORE --> PDF["PDF parser libraries"]
    SPLIT --> PDF
    CORE --> OLLAMA["Configured Ollama endpoint"]
    SPLIT --> OLLAMA
    CORE --> STORE["Configured document paths — not fully confined"]
    SPLIT --> STORE
    CORE --> DB[("Configured SQLite path — not fully confined")]
```

The CLI remains the broad interface. A focused browser workbench now exposes
validated split inspection, explicit advisory boundary suggestion, preview, and
execution through the same typed split services as `afu split`; it is not a
general review GUI. The configured
Ollama URL defaults to loopback, but the implementation currently
allows other URLs without an explicit remote-inference opt-in. Configured
document and SQLite paths are also not fully confined to distinct workspace roots.

## Current processing flow

<!-- diagram: current-document-flow -->
```mermaid
flowchart TD
    IN["PDF globbed from configured Inbox path"] --> TEXT["Extract embedded OCR text"]
    TEXT --> HASH["Calculate SHA-256"]
    HASH --> LLM["Two-pass model analysis"]
    LLM --> MODEL["Pydantic validation and coercion"]
    MODEL --> SIDE["Write JSON sidecar"]
    SIDE --> MOVE["Broad base_dir validation during move"]
    MOVE -->|"intended nominal path"| REVIEW["PDF and sidecar in Review"]
    MOVE -->|"current bypass: model path escape or lifecycle-root alias"| BYPASS["Archive before approval — current gap"]
    REVIEW -->|"Approve"| FINAL["Archive or Split staging"]
    REVIEW -->|"Reject"| ERROR["Error folder"]
```

This diagram deliberately reflects the current order. Source-path validation is
not performed before PDF extraction and hashing. A symlink or other unexpected
filesystem object in the configured `_Inbox` path may therefore be read before
the later move check rejects it. Even when that broad check passes, a model-derived
destination can escape `_Review` within `base_dir`, and aliased or overlapping
lifecycle roots can make the review destination an archive location. The explicit bypass
diagram edge shows both current approval bypasses. These are documented security
gaps, not the intended target behavior.

Scan dry-run follows the analysis path without moving the original PDF.
`reprocess --dry-run` calls the same processing function for a PDF already in
`_Review`. With SQLite enabled, scan initializes or updates the schema once a
PDF is present, and either path can query the duplicate index after usable OCR;
those operations can create or access the configured database. Only a successful
analysis creates `_DryRun` and writes a model-named sidecar there. Those
conditional state changes violate the target dry-run invariant. A likely
multi-document scan is staged as a direct PDF/sidecar pair in `_Split` only
after approval; its suggested archive folder remains sidecar metadata and does
not create a nested split location. The current pipeline does not silently split
it. A dedicated `afu split` command now previews
typed split plans and executes them only after explicit confirmation.

## Intended secure processing flow

<!-- diagram: target-document-flow -->
```mermaid
flowchart TD
    IN["Candidate in Inbox"] --> GUARD["Validate type, root, symlink, size and limits"]
    GUARD --> SNAP["Open stable input and calculate identity hash"]
    SNAP --> TEXT["Extract page-aware OCR evidence"]
    TEXT --> INF["Local-first inference gateway"]
    INF --> VALID["Validate structured proposal"]
    VALID --> DERIVE["Derive safe names and exact target roots locally"]
    DERIVE --> STAGE["Atomically stage PDF and sidecar for review"]
    STAGE --> HUMAN["Human review and explicit command"]
    HUMAN -->|"Approve"| FINAL["Recoverable archive or Split staging"]
    HUMAN -->|"Reject"| ERROR["Recoverable Error staging"]
```

The target flow validates the source before reading it, separates model-proposed
semantics from trusted path derivation, preserves page-level evidence, and treats
the PDF plus sidecar as one recoverable document unit. In dry-run mode it stops
before staging and returns the proposal and planned changes without persisting
artifacts, index rows, or lifecycle state.

## Current components

| Component | Current responsibility | Boundary notes |
|---|---|---|
| `config.py` | Load configuration and construct workspace paths | Directory names, `sqlite_path`, and inference URL require stronger validation; the index path is not currently confined to an exact approved root. |
| `pdf_text.py` | Extract embedded text with pypdf and optional pdfplumber | Processes hostile PDFs without explicit size/page/time limits. |
| `pdf_metadata.py` | Configurable PDF metadata rewriting | Disabled by default but currently opt-in through configuration; unsupported for the first release because it changes file bytes without refreshing the stored hash. |
| `llm.py` | Two-pass summarization and structured extraction | Analysis and repair use the configured category list. OCR and model output are untrusted. The configured HTTP endpoint may be remote. |
| `ollama_manager.py` | Check, list, pull, and test models | Model downloads require confirmation; network boundary must remain explicit. |
| `schema.py` | Validate analysis and sidecar models | Validation normalizes shape, not factual correctness. |
| `filenames.py` | Generate and sanitize names | Must become the sole authority for trusted destination names. |
| `storage.py` | Hashing, sidecar I/O, path checks, and moves | Writes and paired moves are not currently transactional. |
| `db.py` | Optional status and duplicate index | Derived in principle; automatic rebuild and pre-access exact-root validation for the configured index path are not implemented on `main`. |
| `main.py` | Processing, approve, reject, and reprocess orchestration | Mixes application policy and I/O sequencing. |
| `review.py` | Resolve and display review records | Sidecar data remains untrusted even when locally stored. |
| `archive_check.py` | Inspect nested archive PDF/JSON pairs and return typed compatibility findings | Uses the configured archive root, bounded sidecar reads, and streamed file hashes. Sidecar paths are compared lexically with discovered locations. |
| `routing_policy.py` | Classify sidecar integrity evidence for individual approval, bulk approval and archive reconciliation | An explicit split signal takes precedence over manual review. Numeric confidence does not change routing. |
| `archive_routing.py` and `archive_routing_move.py` | Plan historical split corrections and recover confirmed pairs into `_Split` | The confirmed plan and journal bind each source to its observed filesystem identity as well as its hash. Apply checks those identities under the writer lock and before staging and removing each source. |
| `archive_categories.py` | Plan category corrections and resume interrupted corrections within Archive | Uses the same category preview as the archive inventory and the same publication engine as routing reconciliation, with a separate category journal and writer lock inside Archive. |
| `split.py` | Suggest advisory boundaries and plan/execute explicit PDF splits with provenance, staging, retry state, and completed-source retention | Suggestions are bounded typed output tied to exact source hash/page count and remain non-mutating advisory data; execution publishes deterministic direct-child `_Inbox` outputs, then transitions completed source pairs out of active `_Split` into retained `_Imported` state. |
| `workbench.py` | Serve the local split adapter, static browser controller, exact one-page PDF previews, and explicit suggestion requests | Loopback bind validation, trusted Hosts, per-process CSRF token, exact same-origin writes, streaming request limit, strict DTOs, in-flight suppression, and exact-plan confirmation; page previews are generated in memory and do not mutate the source; no remote or multi-user deployment. |
| `workbench.js` | Request selected source pages, suggestion candidates, and manage boundary apply/preview/confirmation state | The native viewer receives only one source page, so its own navigation cannot diverge from the Aktenfux page; no CDN assets; untrusted values use text nodes; document/source/boundary changes invalidate stale suggestion, preview, and confirmation state. |
| `cli.py` | User commands and terminal presentation | Bulk actions need explicit consequence handling. |

## Current command and artifact behavior

This matrix is an implementation inventory, not a target guarantee. Each row
traces the CLI entry point through helper calls, including preflight work,
conditional branches, and early returns. "Possible" means configuration or
runtime outcome controls the effect; it must not be reported as an effect that
definitely occurred. Configuration-dependent commands can stop during config
loading before their downstream row applies. This prevents one command variant
from being mistaken for the behavior of every command.

| Command path | Current reads or external calls | Current writes or moves | Important current gap |
|---|---|---|---|
| `afu version` | Package version | Terminal output only | No document or external-system effect. |
| `afu init [--target DIRECTORY]` | Configuration template and any existing config | For a new explicit target: create the target, write `config.yaml` there with that absolute target as `base_dir`, then create every configured working directory below it. An existing config remains authoritative and is not rewritten. Without `--target`, the template keeps its documented default `base_dir`. | Directory settings are used before pairwise root, traversal, link, or overlap validation. |
| `afu setup` | Configured paths; Ollama reachability; when reachable, model discovery. Discovery failure stops setup without a generation test; successful discovery continues to the generation test. | No Aktenfux document artifact; effects internal to the configured service are not observed by the CLI. | A successful setup check does not validate lifecycle-root safety or prove release readiness, and a non-loopback endpoint is contacted as configured. |
| `afu archive-check` | Load configuration and validate archive-root separation. Enumerate entries, validate regular unlinked pairs, read bounded sidecars, and hash the matching PDFs. For verified pairs, check the configured category and observe potential destination collisions before reporting a preview. Invalid config/root stops the check. | Terminal report only. Default output contains counts and codes. Opt-in paths and preview destinations are archive-relative. | Pair and target checks are sequential observations of a quiet archive. No PDF parsing, migration, index access, or inference. |
| `afu reconcile-archive-routing` | Validate the archive and split roots, inspect nested archive pairs and pending journals, verify sidecar and file identity, and preflight direct-child destination claims. | Terminal plan and counts only. Invalid or colliding entries are reported. | Uses the current filesystem observations of a quiet workspace and existing sidecar evidence. The preview performs no index access, PDF parsing or inference. |
| `afu reconcile-archive-routing --apply` | Show the same plan. After confirmation, compare with a fresh plan, then validate each source, or its pending recovery journal, before publication. Declining returns before writes. | Serialize reconciliation writers with an operating-system lock. Stage verified artifacts, publish without replacement using hard links, verify the destination pair, remove the source artifacts, update the existing optional index row and finish recovery. The result reports each moved or failed item. | Interrupted operation records remain available for retry and the active split queue hides unfinished operations. Source bytes and sidecar provenance are preserved and the moved sidecar records its new path. |
| `afu reconcile-archive-categories` | Validate the Archive root, read category journals and verified archive pairs, and check proposed folders and claims. PDF and optional Markdown bytes are hashed. | Terminal plan and findings with archive-relative paths. | Unknown or unapproved categories and ambiguous paths require manual handling. Planning makes no SQLite connection and never invokes PDF parsing or inference. |
| `afu reconcile-archive-categories --apply` | Show the plan and revalidate it after confirmation. The shared publication engine checks the exact source identities, configured target and destination files again under the category writer lock. | Stage verified artifacts in `.archive-category-transition`. Create missing category directories, publish without replacement, verify the outputs, remove the originals, update any existing optional SQLite row and finish the journal. Declining returns before writes. | Journals support retry. The archive inventory skips private staging, while publication may temporarily leave findings for partial pairs at their public paths. Operate on a quiet archive. |
| `afu scan --dry-run` | Before inbox inspection: Ollama reachability, then model discovery when reachable. Unreachable or failed discovery stops. An installed model continues; a missing model prompts. Decline stops. Acceptance streams a pull: failure or a stream without explicit success stops; explicit success is followed by re-listing, and only a verified installed model continues. With any PDF: optional SQLite initialization, then parsing. After usable OCR: hash, optional duplicate-index query, and inference. | A failed or incomplete pull may leave partial model state at Ollama. A verified pull persists the model even if the inbox is empty. Other stopped preflight paths do not request a model-store write. With any PDF and indexing enabled: SQLite directory/database/schema access. After successful analysis: `_DryRun` and model-named JSON. | Not mutation-free; untrusted names can escape `_DryRun` and overwrite another JSON file. Model acquisition still occurs before Aktenfux knows whether document work exists, and external partial pull state is not recoverably managed. |
| `afu scan --no-dry-run` | Same Ollama preflight as scan dry-run, then inbox PDF, companions, parser, inference, and optional index when work exists | Possible confirmed Ollama model download; pre-move JSON/Markdown; PDF/companions to Review or Error; optional metadata/index | Pre-read confinement, sibling overwrite, destination alias, approval-bypass, and partial-transition gaps remain. Model preflight occurs before inbox inspection. |
| `afu review` | Review directory entries and sidecars | Terminal output only by design | Untrusted sidecar values and validation failures can expose or spoof terminal content. |
| `afu approve --no-dry-run` | Locate the review PDF/sidecar. Split eligibility takes precedence. For archive approval, check the exact category against current settings and validate its destination. Bulk approval also skips manual-review-only items. | Missing or disallowed categories block archive writes. On success, sequential move to the derived category destination or `_Split`, then sidecar rewrite and optional metadata/index updates. | Interruption can split the document unit. The suggested archive folder remains sidecar metadata while the document awaits splitting. |
| `afu reject --no-dry-run` and non-dry-run scan error handling | Review or inbox PDF/sidecar | Error directory creation; PDF and JSON move to Error; sidecar rewrite for explicit rejection | With Markdown output enabled, the sensitive `.md` companion is deterministically left behind; transitions are sequential. |
| `afu status` | Lifecycle paths and existing optional SQLite index | Terminal output only by design | Configured roots/index identity are not validated before access; untrusted paths reach terminal output. |
| `afu reprocess --dry-run` | Ollama reachability, then Review directory/sidecar lookup and PDF parsing. After usable OCR: hash, optional duplicate-index query, and inference. | With usable OCR and indexing enabled: possible SQLite directory/database access. On early no-OCR or inference failure: no JSON. After successful analysis: `_DryRun` and model-named JSON. | Same successful-analysis escape/overwrite and mutation hazards as scan dry-run. The CLI cannot currently return an observed-effect receipt, so it must describe these as possible rather than completed effects. |
| `afu reprocess --no-dry-run` | Ollama reachability, then Review PDF/sidecar, parser, inference, and optional index | On successful analysis: sidecar/optional Markdown rewrite and a second move from Review; optional metadata/index. On no-OCR or inference failure: move to Error. | Re-enters the scan pipeline; model paths can bypass Review and sequential writes/moves can leave partial state. The application returns no structured outcome receipt, so the CLI cannot safely claim success and directs the user to Review, Error, and logs. |
| `afu approve --dry-run` | Review PDF/sidecar, split or archive routing policy, and destination checks | Terminal/log proposal only. The approval service returns before directory creation, moves, sidecar rewrite, metadata, or index updates. | Approval checks depend on the files and active configuration seen during the preview. |
| `afu reject --dry-run` | Review PDF/sidecar and destination existence checks | Terminal/log proposal only; the current implementation returns before creating `_Error` | Still depends on untrusted sidecars; regression coverage must prove the destination directory and artifacts remain absent. |
| `afu split --dry-run` | Validate `_Split` as a direct non-link `base_dir` child; read its PDF + sidecar by document ID; compare the opened PDF SHA-256 with the authoritative sidecar; read page count and normalize boundaries | Terminal preview only | No split outputs or provenance writes are allowed in dry-run. |
| `afu split --no-dry-run` | Validate distinct `_Split`/`_Inbox`/`_Imported` roots before access, then perform the split dry-run reads plus source-identity revalidation from a single-open snapshot | Split-provenance sidecar updates, staged part generation under `_Inbox/.split-staging/<operation-id>/`, then exclusive no-overwrite publish into `_Inbox` behind a durable batch journal. Hard-link publication is atomic where supported; a tested exclusive fallback supports filesystems without hard links. After durable completion, the source transition writes `_Imported/.split-completed-transition/<operation-id>/transition-state.json`, stages source PDF/JSON there, publishes deterministic retained names in `_Imported`, then removes source artifacts from `_Split` and finalizes cleanup. | Direct-root constraints require `_Split`, `_Inbox`, and `_Imported` to be distinct direct children; cross-directory split batching remains out of scope. Completed operations refuse republish of missing consumed outputs to avoid duplicate downstream processing. Completed-source transition recovery resumes by journal state and fails closed on ambiguity/collision. |
| `afu split-completed` | Validate configured `_Split` and `_Imported` paths and read retained completed source pairs and provenance. | Terminal output only | The `_Split` directory may be absent. Invalid retained artifacts produce bounded per-item issues. |
| `afu split-reconcile-completed` | Validate `_Split`/`_Inbox`/`_Imported`, inspect completed provenance and transition journals, and verify outputs and retained destinations. Journal validation accounts for recoverable partial source pairs, including when `_Split` is absent. | Dry-run preview by default. With explicit confirmation, resume or complete eligible journal/source transitions into `_Imported`. | Unsafe or unresolved states are reported for manual recovery with exit status 1. A run can report both successful transitions and unresolved findings. Reruns are idempotent. |
| `afu split-suggest` | Validate `_Split` direct-child root; resolve one document by stable ID; open a validated source snapshot; read bounded page-level evidence; call configured inference provider through typed boundary; re-open and compare source identity before returning | Terminal output only (`No files were changed.`) | Read-only for Aktenfux state. Suggestions are advisory untrusted data, printed as sanitized plain text, and cannot execute a split by themselves. |
| `afu workbench` read paths | Bind to an explicitly validated loopback address; serve the local page/controller; validate `_Split`; list typed document summaries; serve an exact validated PDF or an in-memory one-page preview for the selected source page | HTTP responses and terminal startup message only; one-page preview bytes are not persisted | The native PDF renderer can vary by browser, but it receives only the Aktenfux-selected source page and therefore cannot create an independent document-page state; this is a single-user local boundary and not an authenticated remote service. |
| `afu workbench` suggest | Validate Host, per-process CSRF token, same Origin/Host/port when Origin is present, streaming body size, and strict document ID; run blocking suggestion work off the event loop; suppress duplicate in-flight requests per document; compare returned source identity to the current snapshot before responding | Ephemeral in-memory in-flight state only | Suggestion requests can perform configured inference/network work but never write document, sidecar, or split outputs. Timeout/failure/cancellation clears in-flight state; stale same-ID source changes are rejected and require a fresh request. |
| `afu workbench` preview | Validate Host, per-process CSRF token, same Origin/Host/port when Origin is present, streaming body size, strict document ID and boundary list; call `plan_split` | Ephemeral in-memory latest-preview state with a new one-time token | Restarting the process discards previews; even an identical replacement preview invalidates the prior token, and changing a document/boundary or any execution failure requires a fresh preview and confirmation. |
| `afu workbench` execute | Repeat the adapter checks; require literal confirmation, exact preview token and complete plan; revalidate the source and prior operation state | Same recoverable `_Split` sidecar, `_Inbox` staging/journal, and output effects as `afu split --no-dry-run`; ephemeral in-flight/completion state | Cancellation and all exceptions clear in-flight state and invalidate the matching preview. The API is unsupported beyond loopback and provides no user accounts. |

## Current implementation gap inventory

This table groups known gaps by execution surface so fixes and tests cover whole
classes rather than isolated examples.

| Surface | Current behavior | Required release-gate behavior |
|---|---|---|
| Configuration | Lifecycle directory names, `sqlite_path`, and `ollama_url` are not fully constrained. Roots may be equal, nested, absolute, or filesystem aliases; `_Review` can therefore alias `Archive` and bypass approval. Boolean/numeric values are loosely coerced; for example, quoted `"false"` is truthy and can enable a feature. | Validate a strict typed schema before I/O; reject wrong scalar/collection types; require lifecycle/index roots to be pairwise distinct, non-overlapping, non-symlink relative children of `base_dir`; enforce loopback inference for the first release. |
| Model preflight | Scan checks Ollama before inbox inspection. Discovery failure now stops without offering a pull; missing-model decline stops; failed or incomplete pulls stop and may leave partial external state. The stream must report explicit success, after which the model is re-listed and must be verified before document processing continues. | Make model acquisition an explicit setup operation, not an implicit scan effect; provide bounded safe progress, cleanup/recovery guidance, and tests for every discovery, confirmation, pull, and verification outcome. |
| Candidate intake | PDF parsing, hashing, and inference occur before exact-inbox confinement. | Validate regular file, link status, exact root, size, and stable identity before any content access or transmission. |
| Scan and reprocess dry-run | With indexing enabled, scan initializes SQLite once any PDF is present; reprocess can create/access it after usable OCR. Both create `_DryRun` and write or overwrite an untrusted model-named JSON file only after successful analysis; reprocess does so from a document already in `_Review`. Scan additionally performs Ollama reachability preflight and, when reachable, model listing before inbox inspection; after confirmation it can persist a missing model even when the inbox is empty. | Every dry-run-capable command performs only its documented reads and no persistent document, sidecar, index, or lifecycle write or move. Treat any separately confirmed model acquisition as an explicit precondition rather than an invisible scan effect; cover scan, reprocess, approve, and reject separately in tests. |
| Normal scan | Pre-move JSON and optional Markdown writes can overwrite same-stem inbox siblings; wrong model extensions can make PDF and companion destinations identical; model-derived destinations can escape `_Review` within `base_dir` and bypass approval. | Locally derived destinations and canonical extensions; independently validated, pairwise-distinct artifact paths; collision-safe atomic no-overwrite staging of the whole document unit. |
| Review and lifecycle commands | Persisted sidecar validation errors can expose values; companion symlinks can escape independently of a confined PDF; model-derived paths and sequential moves remain trusted too broadly. With Markdown enabled, rejection and scan error handling move PDF/JSON but deterministically leave the sensitive `.md` companion in its prior lifecycle area. | Redacted diagnostics; strict sidecar schema/lifecycle validation; locally derived destinations; independent exact-root/link/type/identity checks for every artifact; every transition moves or recoverably accounts for the complete PDF/JSON/Markdown unit. |
| Logging | INFO can expose complete paths; WARNING/ERROR exceptions can expose values; DEBUG can expose summaries, raw responses, and PDF metadata. | Content-free structured diagnostic codes at every level; sensitive diagnostics require an explicit, bounded export workflow. |
| SQLite | Even nominal reads use a connection helper that can create parent directories or the database; the configured path is not confined and can alias a lifecycle root or document artifact. | Dedicated non-overlapping index location and identity validation before access; read-only operations cannot create state; tested rebuild and reconciliation. |
| Schema boundaries | Most model/sidecar strings and collections are unbounded; malformed amounts become zero and other invalid values are silently coerced or dropped. | Strict size/shape limits and explicit invalid/proposed/confirmed states for consequential values. |
| Terminal output | Untrusted model, sidecar, filename, and endpoint text reaches Rich, logs, and raw output without consistent control-character escaping or bounds. | Escape controls, disable markup for evidence, bound output, and keep trusted prompts visually separate. |
| PDF metadata | Opt-in rewriting changes bytes after the recorded hash, logs metadata values at DEBUG, and uses a predictable non-exclusive sibling temporary path. | Unsupported and disabled until a later ADR defines coherent integrity, secure temporary-file handling, provenance, logging, and recovery semantics. |
| Timestamps | Lifecycle timestamps are local and timezone-naive. | Canonical timezone-aware UTC plus explicit legacy migration semantics. |
| Toolchain | CI actions and npm graph are pinned; the renderer invokes only the lockfile-installed local Mermaid binary and fails closed when it is absent. | Preserve the fail-closed resolver and cover missing or non-executable local binaries with regression tests; dependency updates remain explicit reviewed changes. |
| Python and model supply chain | Runtime/build dependencies have open lower bounds without a lock; model artifacts lack recorded integrity provenance. | Reproducible locked Python graph, vulnerability review, and verified/versioned model provenance. |

## Data ownership and recoverability

| Data | Authority | Rebuildable today? | Sensitivity and notes |
|---|---|---:|---|
| Original PDF | User-controlled filesystem | No | Primary private record; immutable by default. |
| Sidecar JSON | Aktenfux source of truth | No | Contains summaries, entities, paths, amounts, deadlines, model proposals, and warnings; current repair warnings may embed document-derived values from validation exceptions and require redaction. Current `processed_at` and `approved_at` values are timezone-naive local timestamps, so their meaning can be ambiguous across hosts and daylight-saving transitions. |
| Markdown summary | Derived presentation | Yes, from sidecar | Optional and sensitive. |
| SQLite index | Derived index | Not automatically | Must contain no unique state; rebuild capability remains planned. |
| OCR text in memory | Derived transient data | Yes | Private; not stored in the sidecar by default. |
| Model response | Untrusted input | Yes | Debug logging can persist the complete response; even without debug, Pydantic exceptions can expose document-derived values in normal logs and can be copied into persistent sidecar repair warnings. Target diagnostics must use redacted codes and bounded context. |
| PDF metadata | Optional embedded derivative | Only with care | Rewrites PDF bytes and may travel when the PDF is shared. |
| Archive layout | Target: human-approved organization | From PDF and sidecar | Current lifecycle-root aliases and model-derived path escapes can place documents in `Archive` before approval; wrong moves can impose significant recovery cost. |

"Rebuildable in principle" is not the same as "rebuildable today." Until an
index rebuild command exists and is tested, loss or drift of SQLite requires
manual recovery even though no unique business state should live there.

## Trust boundaries

| Boundary | Trust transition | Required rule |
|---|---|---|
| Inbox filesystem → Aktenfux | External or synchronized files enter the process | Validate the resolved source, type, size, page count, and stability before parsing. |
| PDF bytes → parser | Complex hostile format enters dependency code | Bound resources, fail closed, and preserve the input. |
| OCR text → model prompt | Document content enters an instruction-following system | Treat all OCR instructions as quoted document data, never authority. |
| Model response → domain model | Probabilistic output becomes structured data | Validate shape, retain uncertainty, and distinguish proposal from fact. |
| Semantic proposal → filesystem | Suggested meaning influences file placement | Derive names locally and validate against the exact destination root. |
| Config → network endpoint | Operator configuration chooses data destination | Local-only by default; remote transfer requires explicit informed opt-in. |
| Sidecar → review decision | Generated or edited data influences the user | Show origin, evidence, confidence, warnings, and conflicts. |
| CLI/UI/MCP → application command | An interface requests state change | Centralize policy; preview and confirm consequential writes. |
| Browser page → local workbench API | A local web origin requests PDF reads or split writes | Trusted loopback Host; per-process CSRF token; exact Origin/Host/port match for browser writes; bounded typed requests; CSP and text-only untrusted rendering. |
| Workspace → sync/backup/export | Sensitive artifacts leave process control | Document confidentiality, race, retention, and recovery assumptions. |

## Application service boundary

<!-- diagram: target-components -->
```mermaid
flowchart TD
    CLI["CLI"] --> APP["Application services"]
    UI["Split workbench"] --> SPLIT["Typed split services"]
    REVIEW["Broader review UI — planned"] --> APP
    MCP["MCP adapter — planned"] --> APP
    CLI --> SPLIT
    APP --> DOC["Document and evidence pipeline"]
    APP --> COMMANDS["Review and archive commands"]
    SPLIT --> STORE["PDFs and sidecars"]
    SPLIT --> INF
    DOC --> INF["Inference provider interface"]
    INF --> OLLAMA["Ollama default"]
    INF --> LOCAL["Other explicitly configured local provider"]
    DOC --> DATA["PDFs, sidecars and derived index"]
    COMMANDS --> DATA
```

The application layer owns use cases such as scan, inspect, approve, reject,
reprocess, and later split. Interfaces present commands and results; they do not
move files, update sidecars, or decide authorization independently.

The future MCP adapter is a separate trust boundary. Its first release should
expose read-only inspection. Write tools require explicit, narrowly scoped
commands, exact document identifiers, previews, confirmation, audit events, and
no arbitrary filesystem or SQL access.

## Security and privacy baseline

The maintained [threat assessment](threat-model.md) defines assets, actors,
threats, required controls, verification, and release gates. Its controls are
requirements, not claims that they are already implemented.

The following architecture invariants apply:

- No input is trusted solely because it is inside `base_dir`.
- All source validation occurs before opening, parsing, hashing, or transmitting.
- All destination validation uses the exact allowed root for the operation.
- All lifecycle and index roots are pairwise distinct, non-overlapping,
  non-symlink children of `base_dir`, and are validated before any I/O.
- PDF, JSON, and Markdown paths have canonical extensions, are independently
  confined and link-checked, and are pairwise distinct by normalized path and
  filesystem identity before any operation begins.
- LLM output never directly authorizes a write or supplies a trusted path.
- No document enters `Archive` without an explicit human-approved command.
- Dry-run returns a proposal without persisting or mutating any document,
  sidecar, Markdown, index, or lifecycle state.
- PDF bytes remain unchanged by default. Metadata rewriting is unsupported for
  the first release and requires a later ADR with coherent integrity and recovery
  semantics before it may be enabled.
- Sidecar updates and paired PDF/sidecar moves are atomic or recoverably journaled.
- SQLite contains no state that cannot be recovered from authoritative artifacts.
- Logs exclude OCR text, complete model responses, extracted values, and document
  paths by default.
- New lifecycle timestamps use timezone-aware UTC in one canonical serialized
  format; legacy naive timestamps remain explicitly timezone-unknown until
  migrated from reliable external evidence.
- Planned interfaces do not become alternative sources of business logic.

## Quality attributes

| Attribute | Architectural response |
|---|---|
| Security | Exact-root confinement, local-first inference, hostile-input handling, explicit writes. |
| Privacy | Data minimization, local defaults, sensitive-artifact guidance, redacted telemetry. |
| Reliability | Atomic writes, recoverable commands, collision handling, stable IDs. |
| Explainability | Sidecars, evidence references, warnings, confidence, human review. |
| Portability | Python core, `pathlib`, no operating-system-specific core workflow. |
| Maintainability | Shared application services, typed models, ADRs, synchronized documentation. |
| Performance | Bounded parsing/inference, page-aware processing, resumable derived indexes. |

## Near-term decisions and delivery order

1. Adopt this documentation baseline and synchronize it with the implementation.
2. Fix pre-read source validation, exact-root validation, and deterministic path
   derivation.
3. Define atomic sidecar writes and recoverable paired moves.
4. Remove or keep disabled PDF metadata rewriting for the first release.
5. Add PDF resource limits and enforce local-only inference for the first release.
6. Implement and test SQLite rebuild before calling the index recoverable.
7. Introduce provider-neutral inference while retaining the local-only default.
8. Add page-level evidence and hierarchical long-document processing.
9. Expand the focused split workbench into broader review capabilities only
   through application services and a separate write-capability review.
10. Add MCP read tools, then separately review any proposed write tools.
11. Introduce canonical timezone-aware UTC lifecycle timestamps and migrate or
    explicitly mark legacy naive sidecar values without guessing their offset.

Remote inference is outside the first-release boundary. Bulk approval, including
`approve --all`, must display the exact item count and require an additional
confirmation before any move begins.

Older branches and draft work must be reconciled before new layers are presented
as current functionality.

## Diagram maintenance

Named Mermaid blocks in this file and the threat model are the editable diagram
source. The renderer must discover each `<!-- diagram: name -->` block, validate it with a pinned
Mermaid version, and publish SVG artifacts in CI. Generated renderings are not
committed.

Update the relevant diagram whenever a component, trust boundary, persistence
mechanism, inference provider, interface, data authority, or material data flow
changes. The same pull request must update this document and the threat model
when their claims are affected.

Third-party CI actions are pinned to reviewed, immutable commit SHAs. Update
them only in a scoped dependency pull request that records the corresponding
upstream release or tag, verifies the selected commit SHA, and successfully
renders the diagrams before merge.

Mermaid CLI is a development-only CI dependency declared at an exact version in
`package.json`; `package-lock.json` pins its transitive graph and integrity
hashes, and CI installs that graph with `npm ci`. The renderer invokes only the
installed local binary by its explicit platform-specific path and fails when it
is absent, so rendering cannot resolve npm packages dynamically.
CI installs the Chrome Headless Shell revision selected by the lockfile-pinned
Puppeteer version before rendering.
Mermaid launches a browser and parses maintained diagram source, making updates
security-relevant: each scoped dependency pull request must review the lockfile
diff and `npm audit`, record the upstream release and security impact, and render
all diagrams successfully before merge. Version 11.17.0 replaces 11.12.0 because
the latter's locked Puppeteer graph contained high-severity `extract-zip`
advisories.

## Change-verification harness

`scripts/verify.py` is the canonical cross-platform pre-push and CI entry point.
It runs the full Python tests, compiles Python sources, checks the workbench
JavaScript syntax, runs dependency-free Node behavior tests, invokes repository checks,
and checks unstaged, staged, and committed branch diffs for whitespace errors.
`scripts/check_repository.py` validates inline and reference-style relative
Markdown links, table column counts with optional edge pipes, named Mermaid
source discovery for top-level backtick and tilde fences, and
runtime artifacts at any nested lifecycle depth. It examines committed and
staged Git blob bytes and modes independently from unignored working files, so
replacing or deleting a staged database, symlink, or invalid Markdown document
in the worktree cannot hide the object that would be pushed. The optional `make
verify` target only delegates to the Python entry point. Running the harness
reads repository sources, documentation, Git metadata, complete proposed
Markdown blobs, and the first bytes of other proposed Git objects; its
compilation and test subprocesses may write
ignored `__pycache__`, `.pyc`, and `.pytest_cache` developer artifacts. Tests
also create, write, move, and remove synthetic PDFs, sidecars, SQLite databases,
and lifecycle directories inside pytest-managed temporary roots. They do not
contact the user's configured Ollama endpoint or access the user's configured
lifecycle directories.

.github/workflows/verification.yml` runs the same command for every pull
request and push to `main`. Its checkout, Python, and Node setup actions are
pinned to immutable reviewed commits. FastAPI and Uvicorn use reviewed minor
ranges, and the repository check rejects removing their upper bounds. Other
Python dependencies are still resolved from open version ranges, so the project
does not yet provide a completely reproducible or offline installation. The CI
installation step downloads packages and writes only to the ephemeral runner
environment; no dependency cache is configured. `httpx2` is test-only and
bounded to the reviewed Starlette TestClient-compatible minor series.
`reportlab` is development-only, bounded to its current major version, and is
used solely by the explicitly invoked synthetic E2E-UAT fixture generator; no
Aktenfux runtime command imports it. Its transitive graph remains part of the
unlocked development and CI supply chain.
Actual Mermaid rendering remains in the separately gated architecture workflow.
