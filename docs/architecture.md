# Architecture and state model

This document explains how Symx works today: what gets processed, when state changes, where data lives, and which design choices shape the current system. Apple firmware and extraction terms used here are defined centrally in [domain-terminology.md](domain-terminology.md).

## 1. System model

### 1.1 The moving parts

Symx is built out of five main components:

1. **Apple-provided metadata and artifacts**
   - IPSW metadata comes from **AppleDB**.
   - OTA metadata comes from the `ipsw` CLI talking to Apple's OTA endpoints.
   - IPSW and OTA payloads are downloaded from Apple CDN URLs.

2. **GitHub Actions workflows**
   - schedule and run all production jobs,
   - authenticate to GCS via GitHub OIDC + Google Workload Identity,
   - bootstrap the runtime and invoke `symx` commands.

3. **Google Cloud Storage**
   - stores the current IPSW and OTA metadata JSON files,
   - stores mirrored IPSW/OTA payloads,
   - stores uploaded symbol files.

4. **Sentry**
   - receives traces, logs, and metrics from workflow runs,
   - is the main live observability surface for in-flight work.

5. **Local admin tooling**
   - dispatches GitHub Actions workflows to fetch remote metadata and apply curated rerun batches,
   - materializes a local SQLite snapshot,
   - powers both the native macOS app and the failure-focused TUI,
   - keeps artifact downloads for local reproduction in the TUI for now.

### 1.2 The three domains

| Domain    | Metadata source               | Processing unit                       | Main commands                                                     | Main outputs                                           |
|-----------|-------------------------------|---------------------------------------|-------------------------------------------------------------------|--------------------------------------------------------|
| IPSW      | AppleDB git repo              | `IpswSource` inside an `IpswArtifact` | `symx ipsw meta-sync`, `symx ipsw mirror`, `symx ipsw extract`    | `ipsw_meta.json`, `mirror/ipsw/...`, `symbols/...`     |
| OTA       | `ipsw download ota --json`    | `OtaArtifact`                         | `symx ota mirror`, `symx ota extract`                             | `ota_image_meta.json`, `mirror/ota/...`, `symbols/...` |
| Simulator | runner-local simulator caches | runtime / DSC files on the runner     | `symx sim extract`                                                | `symbols/...`                                          |

### 1.3 The most important modeling nuance

The word "artifact" does **not** mean the same thing everywhere:

- **IPSW** groups multiple source files under a single artifact key (`platform + version + build`).
  - Example: one IPSW artifact may contain multiple source URLs.
  - The workflow state lives on each **`IpswSource`**.
- **OTA** tracks state directly on each **`OtaArtifact`**.
- **Simulator** currently has no persisted meta-state machine in GCS.

That distinction matters when reading the state diagrams later: the IPSW diagram is really a **source-state** diagram, while the OTA diagram is an **artifact-state** diagram.

## 2. Who processes what when

## 2.1 IPSW lane

### Step 1: metadata sync

Workflow: [`symx-ipsw-meta-sync.yml`](../.github/workflows/symx-ipsw-meta-sync.yml)

1. GitHub Actions starts an Ubuntu job.
2. The job authenticates to GCP and runs `symx ipsw meta-sync -s $SYMX_STORE`.
3. `symx.ipsw.runners.import_meta_from_appledb()`:
   - downloads the current `ipsw_meta.json` from GCS,
   - clones or updates the AppleDB repo,
   - parses AppleDB JSON for supported platforms,
   - builds `IpswArtifact` / `IpswSource` objects,
   - inserts **new** artifacts into the stored meta DB.

Important current behavior:

- Existing IPSW artifacts are **not automatically rewritten** from AppleDB.
- Significant differences are detected and logged, but only brand-new artifacts are upserted.

That is a deliberate conservative choice: it avoids clobbering processing state or mirror pointers during sync, but it also means upstream metadata corrections are not automatically applied to already-known artifact keys.

### Step 2: mirroring

Workflow: [`symx-ipsw-mirror.yml`](../.github/workflows/symx-ipsw-mirror.yml)

1. GitHub Actions starts an Ubuntu job.
2. The job runs `symx ipsw mirror -t 315 -s $SYMX_STORE`.
3. `IpswGcsStorage.artifact_iter(mirror_filter)` continuously reloads the remote metadata and picks the next eligible artifact.
4. Eligibility is intentionally narrow:
   - release date must be in the current year or previous year,
   - at least one source must still be `indexed`.
5. For each eligible `IpswSource` still `indexed`:
   - download from Apple,
   - verify SHA-1 if present, otherwise size if present,
   - upload the file to `mirror/ipsw/<platform>/<version>/<build>/<file_name>`,
   - update the source state in `ipsw_meta.json`.

### Step 3: extraction

Workflow: [`symx-ipsw-extract.yml`](../.github/workflows/symx-ipsw-extract.yml)

1. GitHub Actions starts a disposable macOS job, removes unneeded simulator runtimes/devices/caches while retaining
   Xcode/SDKs, and enables the CI disk watchdog.
2. The job runs `symx ipsw extract -t 315 -s $SYMX_STORE`.
3. `IpswGcsStorage.artifact_iter(extract_filter)` continuously reloads the remote metadata and picks the next artifact with at least one `mirrored` source.
4. For each mirrored source:
   - download the mirrored IPSW back from GCS,
   - verify it against the metadata,
   - plan all distinct SystemOS members from the typed BuildManifest (falling back to non-recovery `OS` images
     on older IPSWs), validating ZIP members and unique product/board selectors before invoking tools,
   - process each image sequentially: preflight its AEA key, mount with its selector, symsort ordinary binaries,
     confirm detach, then extract its DSC candidates with the same selector into attempt-private directories,
   - macOS probes `arm64e`, `arm64e_x1`, `x86_64`, and `x86_64h`; for macOS 27 IPSWs, x86 attempts are grouped by
     distinct RosettaOS member instead of repeated per SystemOS image. Full and x86Support Rosetta caches remain
     separate split sources. Absence is local to an image/architecture; each required SystemOS image must yield a DSC,
   - compress image/architecture/cache-qualified splits, release the consumed IPSW only after all image consumers
     finish, then restore/symsort/remove one split batch at a time into the same source bundle,
   - upload symbol files into `symbols/...`,
   - mark the source as `symbols_extracted` on success.

If artifact extraction fails, the source is marked `symbol_extraction_failed`. A later-image failure prevents the source's
upload entirely; there are no per-image metadata writes. An unresolved mount cleanup attempts the failed-source
metadata update, retains the processing tree (including at the CLI directory-owner boundary), and aborts the worker
rather than advancing to another source. Killing a mount process is not evidence of detach: cleanup inspects disk
images by private backing-file/mount ownership and confirms absence before removing directories. A backing-file
removal failure after confirmed detach remains an ordinary source failure.

If the mirrored object cannot be downloaded or verified, it becomes `mirror_corrupt`.

## 2.2 OTA lane

### Step 1: metadata refresh + mirroring

Workflow: [`symx-ota-mirror.yml`](../.github/workflows/symx-ota-mirror.yml)

OTA differs from IPSW because metadata refresh is part of the mirror workflow.

1. GitHub Actions starts an Ubuntu job.
2. The job runs `symx ota mirror -s $SYMX_STORE`.
3. `OtaMirror.update_meta()`:
   - calls `ipsw download ota --platform <platform> --json [--beta]`,
   - validates the schema-1 envelope and the typed fields Symx consumes,
   - maps `supported_devices` to the existing device list and persists `supported_models` separately without inventing
     device/model pairings,
   - requires SHA-1 because OTA mirroring currently verifies SHA-1 end to end,
   - timestamps new artifacts with `last_modified`,
   - merges the metadata into `ota_image_meta.json` in GCS while preserving processing state, mirror paths, and the
     existing artifact's `last_modified` timestamp.
4. The workflow iterates OTA artifacts still in `indexed`.
5. For each indexed OTA:
   - download the zip from Apple,
   - verify the SHA-1 recorded in metadata,
   - upload the zip to `mirror/ota/<platform>/<version>/<build>/<filename>`,
   - mark the artifact `mirrored`.

If all retries for the OTA HTTP transfer fail, the artifact becomes `mirroring_failed`. A later hash/validation or
other mirror-stage failure currently marks it `indexed_invalid`.

### Step 2: extraction

Workflow: [`symx-ota-extract.yml`](../.github/workflows/symx-ota-extract.yml)

1. GitHub Actions starts a disposable macOS job, removes unneeded simulator runtimes/devices/caches while retaining
   Xcode/SDKs, and enables the CI disk watchdog.
2. The job runs `symx ota extract -t 330 -s $SYMX_STORE`.
3. `iter_mirror()` continuously reloads OTA metadata from GCS and always yields the newest mirrored OTA first.
4. For each mirrored OTA:
   - download the mirrored OTA from GCS,
   - for macOS, request `arm64e`, `arm64e_x1`, `x86_64`, and `x86_64h` from `ipsw` one at a time; other platforms keep
     just the one unfiltered materialization operation,
   - parse every `schema-1` report into strict typed models and independently validate every reported path as a
     regular file beneath that attempt's output root, including files from excluded families,
   - accept a globally incomplete report only when every error is `dsc-validation` with a structured primary `path`
     and `source` matching a reported `DriverKit` or `x86Support` family; log those excluded failures and still require
     supported System primaries,
   - normalize each valid report into a typed materialization outcome: supported primary DSCs, requested architecture
     absent, or unavailable input with an explicit `incomplete`/`no_supported_primary` reason,
   - treat an empty report containing only unattributed `dsc-discovery` errors as that requested architecture being
     absent; other non-excluded failures produce an `incomplete` outcome,
   - when unavailable input has only `dsc-validation` errors, classify instead from trusted artifact metadata: confirmed
     delta and recovery artifacts become their expected skip outcomes, while full or unknown artifacts remain failures,
   - split each macOS architecture while its materialized cache and subcaches are present, compress the split
     directory, and remove that attempt's materialization before starting the next architecture,
   - after all macOS attempts, restore every successful split archive and symsort them together,
   - upload symbol files once,
   - update the OTA state once.

The structured extraction report was introduced in `ipsw` 3.1.707, sequential macOS extraction first worked with
3.1.711's cryptex architecture search, and the `schema-1` OTA metadata envelope was introduced in 3.1.713. Symx now
requires `ipsw` 3.1.721 or newer for per-family `dsc-validation` and its report-relative error `path`, plus hardened 
cache-family opening. This also includes the current OTA resolver and `arm64e_x1` DSC/cryptex handling.

Path-less errors are still unavailable/classification outcomes and there is no literal, payload-pattern, or
other materialization fallback after a JSON operation. 

At least one requested macOS architecture must be present, and one successful architecture never hides another 
architecture's materialization or split failure. Human stderr is retained only as bounded diagnostic data and does not 
affect control flow.

Protocol and invocation violations are exceptions, whereas expected materialization availability is represented by typed
errors instead of exceptions. `ipsw` owns the OTA cryptex mount lifecycle.

A negative materializer subprocess return code raises `OtaDscProcessTerminatedError` before parsing any stdout,
including valid-looking JSON. The error retains the signal number/name and bounded stderr; signal termination
alone does not identify its cause. The OTA runner captures the error, emits `ota.extract.process_terminated`,
and aborts without uploading or changing the artifact's metadata (including state, `last_run`, and `last_modified`).
The row stays `mirrored` for a fresh worker. There is no same-run retry or continuation to another artifact:
resource pressure and interrupted tool cleanup can make either unsafe. Symx-owned temporary scopes unwind;
this does not guarantee cleanup of `ipsw`-owned mounts or temporary files after a signal.

Nonnegative exits still require a valid report; a positive exit with missing/malformed JSON remains a protocol
error. Ordinary `OtaExtractError` failures retain the failed-row/continue policy.

For both OTA and IPSW CI extraction, a separate supervisor checks workspace/temp free space before launch and
every second. Below a 1 GiB emergency floor, it stops the worker and owned tool processes, reports
`DiskSpaceExhaustedError` with the original disk samples, and exits. The supervisor never mutates artifact metadata
or retries in the same run; the intervention bypasses artifact-failure handlers, so a mirrored item can be selected
by a fresh runner without migration. It covers the entire worker, not only DSC materialization. Previously completed
writes are not rolled back. This fail-stop lifecycle relies on disposal of the CI VM for any remaining OS-managed
mounts and does not run in local commands or simulator collection. See [operations](operations.md#emergency-extraction-disk-watchdog).

### Classifying an OTA that has no usable DSC

Symx classifies an OTA after `ipsw` either cannot provide a supported primary DSC or reports only cache-family
`dsc-validation` failures that cannot all be excluded by Symx's family-selection policy. It does not reclassify mixed
validation/extraction failures. The classifier uses these sources, in order:

1. **Request metadata:** an OTA requested for the `recovery` platform, or carrying either the
   `com.apple.MobileAsset.RecoveryOSUpdate` provenance asset type or `Darwin Recovery` release type from metadata sync,
   is a recovery OTA. Synced `delivery=delta` or prerequisite build/version fields identify a delta. Metadata refresh
   hydrates these fields on existing rows without changing processing state or `download_path`.
2. **ZIP metadata:** When persisted schema-1 classification facts are unavailable (including local `extract-file`
   requests), Symx reads the root `Info.plist` and validates the fields it needs. The canonical
   `com.apple.MobileAsset.RecoveryOSUpdate` bundle identifier or `Darwin Recovery` release type identifies a recovery
   OTA, while a non-empty `MobileAssetProperties.PrerequisiteBuild` identifies a delta OTA.
3. **AEA metadata:** When persisted schema-1 classification facts are unavailable, Symx asks `ipsw` to extract
   `Info.plist` candidates
   into a temporary directory while preserving
   their paths. It accepts only small, regular files that contain the expected typed metadata, and all accepted
   candidates must agree on the recovery and prerequisite facts.

Historical rows may lack the schema-1 delivery and prerequisite fields, and local `extract-file` requests have no
synced metadata. If `ipsw` cannot reconstruct the plist from an AEA in those cases, an AEA-only compatibility fallback
reads the single `PrereqBuild = ...` field from a successful `ipsw ota info` command. Logs record whether
classification used synced request metadata, an extracted plist, or this fallback.

The classifier follows two safety rules:

- Paths such as `image_patches/` are not evidence that an OTA is a delta. Full cryptex OTAs can contain them.
- CDN URL paths are not used to classify recovery artifacts; the classifier uses the typed artifact plist instead.
- Missing, malformed, conflicting, or unavailable metadata produces `unknown`; Symx does not guess from file names or
  archive listings.

`delta` and `recovery` are expected skip outcomes that the storage runner persists as terminal states. An `unknown`
result becomes an unavailable-materialization failure. A full artifact with invalid family also is a failure (except it 
is excluded like `DriverKit`). For macOS, an unavailable attempt is classified immediately; clean architecture absences 
are classified once after all requested architectures are absent.

A GCS extraction request owns its downloaded temporary OTA and removes it after the final macOS materialization
attempt, before restoring split archives for symsort. `ota extract-file` does not own its input and always preserves
the caller's OTA.

Special OTA-only exits:

- `delta_ota` – the payload is a delta/patch OTA and does not contain a full DSC.
- `recovery_ota` – the payload is a recovery OTA and does not contain a usable DSC.

Existing metadata may also contain `unsupported_ota_payload`. The structured adapter does not assign that state
from `payload-extract` phase failures alone because the phase can include transient failures; ambiguous failures
remain `symbol_extraction_failed` until a trusted classifier can distinguish them.

If the mirrored OTA is missing when extraction starts, Symx resets it back to `indexed` and clears `download_path` so a later mirror run can fetch it again.

## 2.3 Simulator lane

Workflow: [`symx-simulator-extract.yml`](../.github/workflows/symx-simulator-extract.yml)

1. GitHub Actions starts a macOS matrix job (`macos-15`, `macos-26`, `xcode-27`).
2. The job inspects simulator dyld caches already present on the runner image.
3. Symx splits and symsorts those caches and uploads symbol files.

Important caveats:

- This lane does **not** currently persist meta-state in GCS the way IPSW/OTA do.
- The current implementation returns after the first runtime it successfully uploads on a given runner image, so coverage comes from the runner matrix rather than exhausting every runtime on one machine.

## 2.4 Production schedule

All cron times are UTC.

| Workflow                     | Schedule       | Runner type         | Why that runner                                       |
|------------------------------|----------------|---------------------|-------------------------------------------------------|
| `symx-ipsw-meta-sync.yml`    | `45 * * * *`   | Ubuntu              | metadata sync only; no macOS-specific extraction work |
| `symx-ipsw-mirror.yml`       | `15 */6 * * *` | Ubuntu              | download + verify + upload only                       |
| `symx-ipsw-extract.yml`      | `55 */6 * * *` | macOS               | uses `ipsw mount`, `dyld split`, and `symsorter`      |
| `symx-ota-mirror.yml`        | `30 */6 * * *` | Ubuntu              | metadata fetch + mirroring only                       |
| `symx-ota-extract.yml`       | `30 */6 * * *` | macOS               | uses `ipsw --dyld` plus split/symsort                 |
| `symx-simulator-extract.yml` | `0 4 * * *`    | GitHub macOS matrix | depends on runner-local simulator caches              |

Note that OTA mirror and OTA extract are both scheduled at the same minute. This works because the extractor reloads metadata on every loop iteration instead of taking a single stale snapshot at startup.

## 3. Where data lives

## 3.1 Remote data in GCS

Current important objects and prefixes:

- `ipsw_meta.json`
- `ota_image_meta.json`
- `mirror/ipsw/<platform>/<version>/<build>/<file_name>`
- `mirror/ota/<platform>/<version>/<build>/<file_name>`
- `symbols/...`

### Meta-data shape

- IPSW uses an `IpswArtifactDb` JSON object with a top-level `artifacts` map.
- OTA uses a JSON object mapping OTA keys directly to `OtaArtifact` payloads.

### Symbol uploads

`upload_symbol_binaries()` uploads the files produced by `symsorter` into `symbols/...`.

Important behaviors:

- file uploads use `if_generation_match=0`, so a symbol file upload is create-only and idempotent at the object level,
- duplicates are skipped rather than overwritten,
- rerunning an existing bundle is intentionally additive: existing symbol files stay untouched, missing files can still be uploaded, and Symx never overwrites symbols already present in the store.

The IPSW and OTA `upload_symbols()` storage adapters only upload files. They do not change processing state,
update timestamps, or save metadata. The extraction runners own those decisions: success is persisted once per
IPSW source or OTA artifact, after all symbol directories have uploaded. The metadata update still uses the
existing generation-match and retry logic; one logical update can require multiple attempts on conflict.

Uploads are not a multi-object transaction. A failure can leave some create-only symbol objects behind for an
additive retry. Existing error handling is unchanged: the IPSW runner records upload failures as
`symbol_extraction_failed`; non-`OtaExtractError` failures in the OTA upload path propagate and leave the artifact
`mirrored`, without an earlier directory upload publishing premature success.

## 3.2 Local admin cache

The admin surface builds a local cache under:

- `~/.cache/symx/admin/manifest.json`
- `~/.cache/symx/admin/snapshots/<snapshot_id>/snapshot.db`
- `~/.cache/symx/admin/snapshots/<snapshot_id>/ipsw_meta.json`
- `~/.cache/symx/admin/snapshots/<snapshot_id>/ota_image_meta.json`
- `~/.cache/symx/admin/downloads/`

The SQLite snapshot contains:

- `snapshot_info`
- `ipsw_artifacts`
- `ipsw_sources`
- `ota_artifacts`

This snapshot is for local inspection only. It is not an authoritative store.

## 4. Core decisions and trade-offs

## 4.1 GitHub Actions + GCS instead of a persistent service

**Chosen:** scheduled and dispatchable workflows writing into GCS.

**Not chosen:** a dedicated long-running ingestion service and database.

**Benefits**

- minimal moving parts,
- no extra service to deploy or operate,
- native fit for occasional batch-style work,
- easy to gate production access through workflow permissions.
- access to macOS runners

**Shortcomings**

- no continuous always-on control plane,
- state changes are batchy and eventually consistent,
- debugging often starts from workflow history rather than a live app.

## 4.2 Split workflows by stage

**Chosen:** separate meta-sync, mirror, and extract stages.

**Benefits**

- each stage can run on the cheapest/most suitable runner,
- failures isolate cleanly by stage,
- work can resume from persisted state instead of starting over.

**Shortcomings**

- more state transitions to reason about,
- more opportunities for "stuck between stages" failures,
- operators need to understand the shared meta-state to know what happens next.

## 4.3 Different runner classes for different stages

**Chosen:** Ubuntu for metadata sync and mirroring; macOS for extraction.

**Benefits**

- avoids paying macOS cost for tasks that do not need it,
- Ubuntu runners have higher availability and faster startup time,
- keeps extraction in the environment that has the right tooling and filesystem behavior.

**Shortcomings**

- production behavior is spread across two runtime environments

## 4.4 Reload remote metadata before each work item

Both IPSW and OTA use iterators that reload remote metadata on every loop iteration.

**Benefits**

- long-running jobs work against fresh state,
- concurrent workflows are less likely to keep acting on stale data,
- the system can pick up work that appeared after the workflow started.

**Shortcomings**

- repeated full meta JSON reads and parsing,
- no transactional multi-row view of the world,
- state reasoning is more dynamic than a single in-memory batch run.

## 4.5 Conservative IPSW sync vs state-preserving OTA merge

These could be aligned if we choose to use AppleDB as the metadata source for OTAs too.

### IPSW

**Chosen:** only insert new artifacts; log significant changes for existing ones.

**Benefit:** avoids accidentally regressing workflow state or mirror metadata.

**Shortcoming:** upstream corrections to hashes, sources, release dates, or other significant fields are not automatically applied to already-known artifact keys.

### OTA

**Chosen:** merge metadata while preserving local processing progress (`processing_state`, `download_path`).

**Benefit:** fresh OTA metadata can be ingested without losing progress.

**Shortcoming:** the merge logic becomes the authoritative definition of artifact identity and duplicate handling.
Apple can reassociate the same URL and hash with corrected build or version metadata; Symx preserves such aliases under
stable duplicate keys and matches their full identity on later refreshes so repeated syncs do not create more rows.

## 4.6 Shared state enum across domains

**Chosen:** one `ArtifactProcessingState` enum reused by IPSW and OTA.

**Benefits**

- one vocabulary for operator tooling,
- simpler admin filtering and display code.

**Shortcomings**

- not every state makes sense for every domain,
- some states are reserved or manual-only,
- IPSW and OTA use the shared enum slightly differently.

## 4.7 Duplicate suppression over duplicate processing

**Chosen:** avoid processing the same OTA payload twice when Apple exposes equivalent artifacts under multiple identities.

**Benefits**

- saves bandwidth and storage,
- avoids duplicate symbol uploads,
- keeps the operational surface focused on unique work,
- allows safe additive reruns of already-seen bundles when previous runs were partial or when new symbol locations are discovered.

**Shortcomings**

- duplicate detection rules become business logic that must stay correct.

<a id="artifact-state-model"></a>

## 5. Artifact state model

The shared enum lives in [`symx/model.py`](../symx/model.py).

Not all states are emitted by current automation. The table below reflects current code behavior.

| State                      | Meaning                                                                                                | Current automated emitters                   | Notes                                                               |
|----------------------------|--------------------------------------------------------------------------------------------------------|----------------------------------------------|---------------------------------------------------------------------|
| `indexed`                  | Known to Symx and eligible for processing                                                              | IPSW sync, OTA merge, OTA extract reset path | Starting point for new work                                         |
| `indexed_duplicate`        | Equivalent payload already represented elsewhere; skip duplicate processing                            | OTA merge                                    | Current OTA-only duplicate suppression path                         |
| `indexed_invalid`          | OTA metadata exists, but the downloaded artifact failed validation or another non-transfer mirror step | OTA mirror                                   | Transport failures use `mirroring_failed`                           |
| `mirrored`                 | Artifact payload is present in GCS mirror storage                                                      | IPSW mirror, OTA mirror                      | Input state for extraction                                          |
| `mirroring_failed`         | Apple download retries were exhausted during mirroring                                                 | IPSW mirror, OTA mirror                      | A failed OTA transfer no longer implies artifact invalidity         |
| `mirror_corrupt`           | Metadata points at a mirror object that cannot be downloaded or verified                               | IPSW extract                                 | Current IPSW-only emitted state                                     |
| `delta_ota`                | OTA is a delta/patch update and has no full DSC                                                        | OTA extract                                  | Expected terminal-ish skip state, not an error                      |
| `recovery_ota`             | OTA is a recovery image and has no usable DSC                                                          | OTA extract                                  | Expected terminal-ish skip state, not an error                      |
| `unsupported_ota_payload`  | OTA references a DSC in payload/BOM metadata, but current tooling cannot materialize the payload       | none in the default extractor                | Retained for existing rows and a future trusted classifier          |
| `symbols_extracted`        | Symbols were uploaded successfully                                                                     | IPSW extract, OTA extract                    | Desired success state                                               |
| `symbol_extraction_failed` | Extraction, splitting, symsort, or symbol upload failed                                                | IPSW extract, OTA extract                    | Current main recovery state                                         |
| `ignored`                  | Manually excluded from processing                                                                      | none                                         | Manual/operator-only concept; current automation does not assign it |

## 5.1 IPSW source state diagram

```mermaid
stateDiagram-v2
    [*] --> indexed

    indexed --> mirrored: mirror succeeded
    indexed --> mirroring_failed: Apple download/verify failed

    mirrored --> symbols_extracted: extract + upload succeeded
    mirrored --> symbol_extraction_failed: extract/symsort/upload failed
    mirrored --> mirror_corrupt: mirrored file missing or unverifiable

    symbol_extraction_failed --> mirrored: manual retry / migrate workflow
    mirroring_failed --> indexed: manual reset
    mirror_corrupt --> indexed: manual reset
```

### IPSW state notes

- The persisted state lives on each **`IpswSource`**, not on the parent artifact.
- `mirror_filter()` only considers recent artifacts (current year or previous year).
- A source already in any non-`indexed` state is skipped by the mirror runner.
- A source must be `mirrored` to be eligible for extraction.
- The current `ipsw migrate` path is a narrow manual recovery mechanism: it resets a hard-coded list of failed sources from `symbol_extraction_failed` back to `mirrored`.

## 5.2 OTA artifact state diagram

```mermaid
stateDiagram-v2
    [*] --> indexed

    indexed --> indexed_duplicate: duplicate identity detected during meta merge
    indexed --> mirrored: mirror succeeded
    indexed --> mirroring_failed: Apple download retries exhausted
    indexed --> indexed_invalid: hash/validation or other mirror step failed

    mirrored --> symbols_extracted: extract + upload succeeded
    mirrored --> symbol_extraction_failed: extract/symsort/upload failed
    mirrored --> delta_ota: payload is a delta OTA
    mirrored --> recovery_ota: payload is a recovery OTA
    mirrored --> indexed: mirrored zip missing

    symbol_extraction_failed --> mirrored: migrate-storage / manual retry
    delta_ota --> mirrored: curated retry after classifier/tooling correction
    unsupported_ota_payload --> mirrored: manual retry after tooling change
```

### OTA state notes

- The persisted state lives directly on each **`OtaArtifact`**.
- OTA metadata merge preserves `processing_state`, `download_path`, and `last_modified` for already-known artifacts.
- New artifacts receive a `last_modified` timestamp during metadata retrieval. State transitions update it alongside
  `last_run`; legacy rows leave it empty until their next transition rather than inventing historical timestamps.
- `iter_mirror()` always reloads metadata and prefers the newest mirrored OTA first.
- Existing `unsupported_ota_payload` rows remain terminal and may be reset to `mirrored` through an admin curated rerun. The default extractor no longer creates new rows from a `payload-extract` phase plus payload/BOM inventory alone; that evidence does not distinguish unsupported data from transient failures.
- A `delta_ota` row may be reset to `mirrored` only through an explicitly filtered curated extract rerun, for example after correcting a false delta classification. `recovery_ota` remains excluded.
- A signal-terminated OTA DSC materializer aborts the worker with no metadata update; the row remains `mirrored`.
- The current `ota migrate-storage` path resets **all** OTAs in `symbol_extraction_failed` back to `mirrored`.

## 5.3 Manual-only and domain-specific nuances

The shared enum is reused across IPSW and OTA, but the two pipelines do not emit the exact same subset.

Important current nuances:

- `ignored` is retained as a manual/operator-only state and is not assigned by current automation.
- `indexed_duplicate`, `delta_ota`, `recovery_ota`, and `unsupported_ota_payload` are OTA-specific states.
- `mirroring_failed` and `mirror_corrupt` are currently emitted only by the IPSW lane.

## 6. How concurrency is handled

There is no dedicated lock service.

Instead, Symx relies on a combination of:

- **workflow-level concurrency groups** in GitHub Actions,
- **state-based filtering** (`indexed`, `mirrored`, etc.),
- **live meta reloads** on each iteration,
- **GCS generation-match writes** for metadata updates.

Metadata persistence is backed by `VersionedJsonStore` (`symx/versioned_store.py`), which guards JSON blob writes with `if_generation_match`. `IpswGcsStorage.update_source()` and `OtaGcsStorage.update_meta_item()` retry on generation conflicts by reloading remote metadata and reapplying only their scoped workflow-state changes, while `symx.admin.remote` performs a strict single-shot compare-and-swap against the operator's snapshot generation.

This keeps the architecture simple, but it also means:

- updates operate against full JSON blobs,
- conflict handling is optimistic rather than lock-based,
- understanding the current state machine is essential for operators.

## 7. Current admin surface

The shared backend in `symx/admin/` is intentionally narrower than a general-purpose
state editor. It powers both the native app in `apps/SymxAdmin/` and the existing TUI.

Current capabilities across those clients include:

- sync remote metadata into a local SQLite snapshot,
- inspect and filter complete IPSW/OTA result sets in the native app,
- inspect failure-focused IPSW/OTA tables and download selected artifacts in the TUI,
- inspect relevant active and recently finished GitHub workflow runs in the native app,
- build and apply curated rerun batches that queue eligible rows back to `indexed` or `mirrored`.
