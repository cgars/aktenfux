# Aktenfux

> A local, privacy-first document assistant for OCR-ready PDFs.

Aktenfux (`afu`) reads OCR text from PDF files, analyzes documents via an Ollama endpoint, creates summaries, extracts metadata, and suggests filenames and archive locations. The default endpoint is local, but the current MVP does not enforce that boundary: configuring a LAN or internet URL transmits OCR text and summaries to that endpoint. The target lifecycle permanently archives documents only after **explicit user review**. The current MVP neither enforces distinct, non-overlapping lifecycle roots nor prevents model-supplied filenames and folders from escaping `_Review` within `base_dir`; either gap can bypass that boundary.

---

## 1. What is Aktenfux?

- A local tool for analyzing and sorting PDF documents.
- Uses **existing OCR text** already embedded in the PDF (no cloud OCR).
- Defaults to a **local LLM via Ollama** – no API key is required.
- Documents remain on your machine only while `ollama_url` is a loopback endpoint. The current MVP accepts non-loopback URLs, which send document-derived content to another host.
- Target behavior is conservative: files are staged in `_Review` first, then approved by you. Until lifecycle-root validation and locally derived destination paths are implemented, unsafe configuration or a model-derived path can bypass this guarantee.
- Works with ScanSnap scans or any OCR-processed PDF.
- Normally writes scan results to a human-readable **sidecar JSON** beside the PDF; current interrupted or partial operations can separate the pair.
- Optional **SQLite index** for status tracking and duplicate detection.

---

## 2. Initial Development Quick Start

### Prerequisites

1. **Python 3.12** or later
2. **Ollama** – install from <https://ollama.com>
3. Pull a model manually (models can be several GB):
   ```bash
   ollama pull qwen3:8b
   ```

### Installation

```bash
# Clone the repository
git clone https://github.com/cgars/aktenfux.git
cd aktenfux

# Create and activate a virtual environment
python -m venv .venv
source .venv/bin/activate      # Linux / macOS
# .venv\Scripts\activate       # Windows

# Install dependencies
pip install -r requirements.txt

# Install the package in editable mode (activates the `afu` command)
pip install -e .
```

### First Run

```bash
# Create config.yaml and working folders
afu init

# Or initialise a self-contained workspace at an explicit location. The target
# is created if needed; config.yaml uses it as base_dir and folders are created
# below it.
afu init --target /path/to/Aktenfux

# Edit config.yaml if needed (e.g. adjust base_dir).
# Keep ollama_url on loopback; other endpoints receive OCR text and summaries.
# dry_run is ON by default, but current scan and reprocess dry-run still write
# model-named JSON and may access/create SQLite state. They are not safe for real
# documents until the documented release gate is fixed.

# Verify your setup (Ollama, model, folders)
afu setup

# Test with synthetic, disposable input only. Before checking the inbox, scan
# contacts Ollama and, when reachable, discovers models. Discovery failure now
# stops safely; a genuinely missing model can prompt for a persistent download.
# The PDF is not moved, but after successful analysis the current MVP writes a
# JSON result whose model-supplied name can escape _DryRun.
afu scan --dry-run

# Non-dry-run import moves files. This pre-release path still has documented
# release blockers; use synthetic, disposable input only.
afu scan --no-dry-run

# Review documents that reached _Review
afu review

# Approve a document (moves it to Archive)
afu approve <id>

# Reject a document (moves it to _Error)
afu reject <id>

# Show folder counts
afu status

# Open the loopback-only split workbench for documents already in _Split
afu workbench

# Ask for advisory page-level split boundary suggestions for one _Split document
afu split-suggest <id>
```

For a true synthetic end-to-end UAT, install the development extras and create
the input only through the initialized inbox:

```bash
pip install -e ".[dev]"
python scripts/create_e2e_uat_pdf.py --workspace /path/to/Aktenfux
afu scan --config /path/to/Aktenfux/config.yaml --no-dry-run
```

The helper creates one OCR-readable six-page PDF containing two unrelated
logical documents with an expected boundary before page 4. It creates no
sidecar and does not modify configuration or lifecycle state; those effects
must occur through the normal scan, review, approval, workbench, and split
workflow for the UAT to pass. It refuses to overwrite an existing PDF.

All commands are also available as:

```bash
python -m aktenfux scan
python -m aktenfux review
python -m aktenfux approve <id>
```

---

## 3. Folder Structure

```
<base_dir>/               (default: ~/Documents/Aktenfux)
├── _Inbox/               Drop new PDFs here
├── _Review/              Waiting for your approval
├── _Imported/            Retained completed split sources (read-only lifecycle)
├── _Error/               Files that could not be processed
├── _Split/               Approved scans recommended for splitting
└── Archive/
    └── <category>/
        └── <correspondent>/
            └── <topic>/
                ├── 2026-06-20_HUK-COBURG_Invoice_Car-Insurance.pdf
                └── 2026-06-20_HUK-COBURG_Invoice_Car-Insurance.json
```

---

## 4. Configuration

Copy `config.example.yaml` to `config.yaml` (or run `afu init`) and adjust as needed:

`afu init --target <directory>` creates a new self-contained workspace: it
creates the directory if necessary, writes `config.yaml` there with an absolute
`base_dir` pointing to that directory, and creates the working folders below
it. If `config.yaml` already exists there, Aktenfux preserves it and uses its
configured `base_dir`. Without `--target`, `afu init` keeps the documented
default below for backward compatibility.

| Key | Default | Description |
|-----|---------|-------------|
| `base_dir` | `~/Documents/Aktenfux` | Root folder for all working directories |
| `ollama_url` | `http://localhost:11434` | Ollama endpoint. Keep it on loopback; a LAN/internet URL receives OCR text and summaries, potentially over plaintext HTTP. |
| `ollama_model` | `qwen3:8b` | Model to use for analysis |
| `dry_run` | `true` | PDFs are not moved, but current scan and reprocess dry-run can create/access SQLite state and persist model-named JSON; they are not mutation-free. |
| `split_dir` | `_Split` | Folder for approved documents recommended for split detection |
| `max_chars_for_llm` | `12000` | OCR text truncation limit |
| `language` | `de` | Summary language (`de` or `en`) |
| `write_markdown_summary` | `false` | Write a sensitive `.md` summary next to sidecar JSON. Current reject/error paths can leave it orphaned in the prior lifecycle area. |
| `use_sqlite_index` | `false` | Enable optional SQLite index |

Current MVP warning: keep every lifecycle directory setting simple, relative, unique, and non-overlapping. In particular, `_Review` must not equal, contain, or sit inside `Archive`; this validation is a release gate rather than an implemented guarantee. Keep YAML booleans unquoted: the current loose coercion treats a non-empty string such as `"false"` as true and can enable a feature unexpectedly.

---

## 5. CLI Reference

| Command | Description |
|---------|-------------|
| `afu init [--target DIRECTORY]` | Create config.yaml and working folders; an explicit target becomes the base directory for a new config |
| `afu setup` | Check Ollama, model, and folder setup |
| `afu scan` | Process PDFs from `_Inbox` |
| `afu scan --dry-run` | Before inbox inspection, contact Ollama and discover models. Discovery failure or a declined pull stops. An accepted pull can fail with partial external state; its stream must report explicit success, after which the model is re-listed and must be verified. With any PDF and indexing enabled, the current MVP initializes/accesses SQLite; after successful analysis it writes unsafe model-named JSON (synthetic data only). |
| `afu review` | List documents awaiting approval |
| `afu approve <id>` | Archive a reviewed document in its configured category, or stage it directly in `_Split` when split detection is recommended or a possible multi-document scan is flagged |
| `afu split <id> --before N [--before M ...]` | Preview and, after explicit confirmation, split one staged `_Split` PDF into `_Inbox` part PDFs |
| `afu split-suggest <id>` | Read-only advisory suggestion of likely “split before page N” boundaries for one staged `_Split` PDF |
| `afu split-completed` | List retained completed split sources in `_Imported` |
| `afu split-reconcile-completed [--apply]` | Dry-run-first reconciliation of already-completed sidecar pairs still left in `_Split`. Unresolved findings produce exit status 1. |
| `afu workbench` | Start the loopback-only browser workbench for previewing and explicitly confirming `_Split` operations |
| `afu approve --all` | Stage split candidates in `_Split`, report and skip documents requiring manual review or blocked from archival, and archive eligible documents in their configured categories |
| `afu reject <id>` | Move a document to `_Error` |
| `afu reject --all` | Move all documents currently in `_Review` to `_Error` |
| `afu archive-check [--show-paths]` | Inspect archived PDF/JSON pairs, report inconsistencies, and preview unambiguous category destinations |
| `afu reconcile-archive-categories [--apply [--yes]]` | Preview or move verified misfiled pairs into their configured category folders |
| `afu reconcile-archive-routing [--apply [--yes]]` | Preview archived multi-document scans and recover confirmed candidates into `_Split` |
| `afu status` | Show document counts per folder |
| `afu reprocess <id>` | Re-analyze a Review document with the LLM. The current command returns no structured success/error receipt; inspect `_Review`, `_Error`, and logs. With dry-run enabled and usable OCR it can create/access SQLite state, and after successful analysis it writes unsafe model-named JSON. |

---

### Choosing a category before approval

The analysis and its repair retry use the exact names from
`allowed_top_level_categories`. `Other` is available as a fallback when
configured. A missing or disallowed selection appears as `Unclassified` in
review and is stored as JSON `null`.

To approve an unclassified document into the archive, set `category` in the
matching review JSON sidecar to an exact name from the current configuration,
then run approval again. Approval checks the active configuration and derives
the top-level archive folder from that category. Configured categories must
map to distinct folder names after sanitization.

### Checking an existing archive

Run `afu archive-check --config /path/to/config.yaml` against a quiet archive.
It scans the configured archive directory and its subdirectories, validates
`document.pdf` and `document.json` pairs against the current sidecar model, and
compares the recorded location, approval status, and SHA-256 with the PDF on disk.
The PDF is read as bytes for hashing. The check uses neither inference nor SQLite.

The default report contains counts and finding codes. Use `--show-paths` to
show archive-relative paths on a private terminal. Entries with unreadable
files, missing companions, incompatible sidecars, links, or mismatched records
are findings. Sidecars above 1 MiB are reported separately. A copied or moved
archive can report path mismatches until its recorded paths are migrated.
For verified pairs, the check also reports missing or disallowed categories
and PDFs filed outside their category's folder. Where the destination is
unambiguous, `--show-paths` shows the proposed archive-relative path and keeps
the current filename. `category_preview_collision` identifies an occupied or
competing destination. `category_preview_unavailable` means the target could
not be checked safely. The preview only reports findings and proposed paths.

The command returns 0 for an archive with no findings, 1 for findings, and 2
when configuration or the archive root prevents the check from starting.

### Consolidating existing archive categories

```bash
afu reconcile-archive-categories --config /path/to/config.yaml
afu reconcile-archive-categories --config /path/to/config.yaml --apply
```

Inspect the preview against a quiet archive, then confirm the moves.
Each destination uses the approved sidecar's category, the current category
configuration, and the same folder rules as archive approval. It keeps the
PDF filename. Missing or disallowed categories, invalid pairs, collisions,
duplicate document IDs, and items awaiting manual review or split correction
are reported and skipped.

The command moves the original PDF bytes, the JSON sidecar, and any same-stem
Markdown together. The sidecar keeps its metadata and records the new
`current_path`. If configured, an existing SQLite index row is updated. The
command does not build an index or create missing rows. It does not parse PDFs
or invoke inference. The preview and a declined confirmation only read state
and report archive-relative paths.

Publication requires exclusive hard links from the staging area to the
destination on the same filesystem. Old category folders are left in place.
If interrupted, rerun the preview and apply to resume the same move. Keep
`Archive/.archive-category-transition` with the archive during backup and restore.
The inventory skips this private staging directory. A partially published pair
outside staging can still appear as an archive-check finding until recovery.
Exit code 1 indicates skipped findings or a failed move, even if other moves
succeeded. Exit code 2 indicates invalid arguments, configuration, or recovery
state that prevented planning.

### Recovering archived multi-document scans

Run `afu reconcile-archive-routing --config /path/to/config.yaml` against a
quiet workspace. The default preview uses the existing JSON sidecar and
verifies the PDF's recorded location, approval status and SHA-256. It leaves
document files, directories and SQLite as found. It neither parses the PDF
contents nor calls a model.

A positive multi-document flag or a recommendation to run split detection
makes a verified pair eligible for recovery. A manual-review recommendation
alone is ambiguous because the original approval could have been intentional.
These documents stay in the archive and appear separately in the preview.
Older documents without an integrity assessment remain in the archive.

Review the listed paths and use `--apply` to confirm moving the eligible
PDFs and their companions into direct-child paths in `_Split`. `--apply --yes`
confirms the plan for unattended invocation. A changed plan requires a fresh
preview. Collisions and unverifiable items are reported with exit status 1.
Exit status 2 means the check could not start.

After an interruption, repeat the preview and apply. The transition journal
under `_Split/.archive-routing-transition` records the confirmed file identities.
A replacement with identical contents still counts as a change. The command
reports journal entries from earlier development builds that lack these identities
for manual recovery.
Leave incomplete operation files in place so the command can verify and resume
them. The Split filesystem must support hard links for exclusive publication.
If publication is unavailable, the originals remain in the archive. An existing
derived index row is updated when the optional SQLite index is enabled.

## 6. Security

- Aktenfux is **local-first**, not unconditionally offline. The default Ollama endpoint is loopback.
- The current MVP does not enforce loopback-only inference. A configured LAN or internet endpoint receives OCR text and summaries and may use plaintext HTTP; remote inference is unsupported for the first release.
- Every scan contacts the configured Ollama endpoint before checking whether the inbox contains a PDF. Discovery failure now stops without offering a pull. If discovery succeeds and the model is absent, declining stops; an accepted pull can fail and leave partial external state. Its stream must report explicit success, after which the model is re-listed and must be verified. A verified pull persists the model even for an empty inbox or scan dry-run.
- Current scan and reprocess dry-run do not move the source PDF, but they can create/access SQLite state, create `_DryRun`, and write a model-named JSON result that can escape that directory and replace another file. Use only synthetic, disposable input until mutation-free dry-run is implemented.
- Current normal scans can silently overwrite existing same-stem inbox `.json` and optional `.md` siblings before move collision handling. Keep the inbox free of sibling artifacts and retain backups until fixed.
- Approval stages a probable multi-document PDF and sidecar directly in `_Split`, regardless of its preserved suggested archive folder, so the pair is immediately eligible for the split CLI and workbench.
- `afu split` requires `_Split` and `_Inbox` to be distinct, direct, non-link children of `base_dir`; validates that the selected PDF and sidecar are direct regular files in `_Split`; and rejects a PDF whose SHA-256 no longer matches its authoritative sidecar. It shows exact page ranges and destination filenames and requires explicit confirmation unless `--yes` is used.
- `afu split-suggest` is read-only: it validates the same `_Split` source snapshot, extracts bounded page-level evidence, asks the configured inference provider for advisory candidates, and returns bounded typed suggestions plus warnings. It never writes files, sidecars, or index state, and suggestions remain untrusted and unselected by default.
- Split execution writes per-part hashes to sidecar provenance first, stages outputs in `_Inbox/.split-staging/<operation-id>/`, then publishes to `_Inbox` with a durable batch journal and exclusive no-overwrite creation. Publication uses an atomic hard link when supported and a tested exclusive fallback otherwise. The inbox scanner skips every part named by an active journal until the complete batch is published; completed staging copies and journal data are removed.
- After completion is durable, the original PDF/sidecar leave active `_Split` eligibility and are retained as a recoverable pair in `_Imported` using deterministic no-overwrite naming (`<stem>--completed-<operation-id-prefix>.pdf/.json`).
- New split suggestions and alternate plans are rejected for completed sources; only exact operation retries are allowed and they never republish consumed outputs.
- Completed split operations are not allowed to republish missing `_Inbox` outputs; if outputs were already consumed, Aktenfux fails safely instead of creating duplicates.
- `afu workbench` binds only to `localhost`, `127.0.0.1`, or `::1`. Its mutating API requires a per-process page token, an exact same-origin browser request when an Origin header is present, the exact latest server-held preview with its one-time token, and literal `true` confirmation. Host validation, a 128 KiB streaming request limit, strict identifiers, and fail-closed in-flight cleanup protect the local adapter; this is a single-user local boundary, not remote authentication.
- Workbench suggestions are explicit and advisory: opening/selecting a document does not trigger inference; the user must click **Suggest boundaries**. Suggested candidates are displayed separately from manual boundaries and are not preselected. Applying selected suggestions only updates in-memory boundary state, clears stale preview/confirmation, and requires a fresh exact preview and explicit confirmation before execution.
- The workbench renders untrusted filenames and errors as text, serves no CDN assets, and applies a restrictive Content Security Policy. Each Aktenfux page selection requests an in-memory, one-page PDF preview under a distinct URL, so the native browser viewer cannot navigate to a different source page or drift away from the displayed split position. Native rendering details can still vary by browser; navigation, zoom, rotation, boundary semantics, confirmation reset, and hostile display values have behavior tests in the canonical harness.
- See the [architecture](docs/architecture.md) and [threat model](docs/threat-model.md) for current gaps and release gates.
- Target behavior permanently archives documents **only after you approve them**; current lifecycle-root aliasing and model-derived path escape gaps can bypass this guarantee.
- Target behavior keeps each PDF and sidecar together as a recoverable audit unit; current sequential writes and moves can leave partial or separated state.
- When the optional SQLite index is enabled, SHA-256 can flag a potential duplicate, but the current scan still proceeds and the check is not an import-prevention guarantee.
- Normal moves have broad `base_dir` checks, but current pre-read, sibling-write, exact-root, and model-derived-path gaps remain release blockers.
- Lifecycle roots are not yet checked for equality, nesting, case/Unicode aliases, or shared filesystem identity; an aliased `_Review`/`Archive` can bypass approval.
- A confined PDF does not make same-stem JSON/Markdown companions safe: companion symlinks and wrong extensions can escape or alias/replace the PDF. With Markdown enabled, reject and scan-error paths currently leave the `.md` behind when PDF/JSON move to `_Error`.
- **Backup your document folder** – Aktenfux is a tool, not a backup solution.

---

## 7. Architecture

- The target data model treats **sidecar JSON** as the source of truth per document and keeps it beside the PDF; current partial operations can separate the pair.
- **SQLite** is an optional derived index – the tool works without it, but automatic rebuild is not implemented yet.
- **Core logic is cross-platform** (Windows, macOS, Linux).
- All paths use `pathlib` – no hard-coded OS-specific separators.
- OS-specific setup scripts and installers are **intentionally out of scope** for v0.1.

### Module Overview

| Module | Purpose |
|--------|---------|
| `config.py` | Load and validate `config.yaml` |
| `schema.py` | Pydantic models for LLM output and sidecar JSON |
| `pdf_text.py` | Extract OCR text from PDFs |
| `llm.py` | Build prompts, call Ollama, validate response |
| `ollama_manager.py` | Check Ollama availability, list/pull/test models |
| `filenames.py` | Filename/path helper generation and sanitization; not yet the sole destination authority |
| `storage.py` | SHA-256, sidecar I/O, file moves with safety checks |
| `db.py` | Optional SQLite index |
| `review.py` | List and display `_Review` documents |
| `main.py` | Core processing pipeline |
| `split.py` | Typed split inspection, planning, execution, provenance, and recovery services shared by CLI and workbench |
| `workbench.py` | Loopback-only FastAPI adapter with bounded requests, Host/origin/CSRF controls, advisory suggestion endpoint, and exact-plan execution |
| `workbench.js` | Dependency-free browser controller for PDF navigation, boundary suggestion/apply workflow, preview, confirmation, and safe rendering |
| `cli.py` | Typer-based CLI (`afu`) |

---

## 8. Development

```bash
# Install with dev extras
pip install -e ".[dev]"

# Run tests
pytest

# Run tests with coverage
pytest --cov=aktenfux --cov-report=term-missing

# Run the complete pre-push verification harness
python scripts/verify.py

# Optional convenience wrapper on systems with make
make verify
```

The verification harness runs the complete Python test suite, compiles the
Python sources, checks the workbench JavaScript with Node.js 22, runs its
frontend behavior tests, checks working-tree and branch diffs for whitespace errors,
validates relative Markdown links and table structure, checks named Mermaid
sources using top-level backtick or tilde fences, and rejects
runtime artifacts found in nested lifecycle directories as well as at the
repository root. Documentation checks read the exact committed and staged Git
blobs independently from the unignored working files, so a worktree replacement
cannot hide invalid proposed Markdown. Actual Mermaid rendering remains a
separate CI gate because it requires the lockfile-selected headless browser. The
harness does not access Aktenfux document directories or network services
configured by the user. Python compilation and test execution may create
ignored `__pycache__` and `.pytest_cache` developer caches; tests also create
and mutate synthetic PDFs, sidecars, SQLite databases, and lifecycle directories
under pytest-managed temporary roots.

The security-sensitive local-server dependencies use reviewed minor-version
ranges (`fastapi>=0.143,<0.144` and `uvicorn>=0.54,<0.55`) rather than open lower
bounds. The test-only `httpx2` range matches Starlette's maintained TestClient
backend and is kept out of the runtime graph. The development-only `reportlab`
range generates the synthetic E2E-UAT input and is not imported by Aktenfux
runtime commands. The rest of the Python graph is not yet locked, so fully
reproducible offline installation remains a release gate documented in the
threat model.

---

## 9. Supported Models

| Model | Size | Notes |
|-------|------|-------|
| `qwen3:8b` | ~5 GB | Default, good JSON output |
| `llama3.1:8b` | ~5 GB | Alternative |

The model is configurable via `ollama_model` in `config.yaml`.
