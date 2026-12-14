# FHIRScan — FHIR Dataset Profiler

> [!NOTE]
> **FHIRScan in brief**
>
> Hospitals store health data such as diagnoses, lab results and medications in a standard digital format called FHIR. FHIRScan scans such a dataset and reports what it contains: which kinds of data are present, how often each piece of information is filled in, and which values occur most frequently. It produces summary statistics instead of copying patient records. Comparing these reports across several data integration centres shows where their data differs and how well it fits together for joint research.

---

A Python tool for analysing large-scale FHIR R4 datasets to understand structure, completeness, and value distributions — without requiring full data flattening.

Two ingestion modes are supported:

| Script | Input | Use case |
|--------|-------|----------|
| `profiler_file.py` | Local `.json` / `.ndjson` files | Offline analysis of FHIR exports and bulk data |
| `profiler_server.py` | FHIR R4 REST server (tested on Blaze) | Live server profiling via `$everything` |

Both scripts share the same statistics engine, relational analysis, and export logic.

---

## Choosing a Mode

### When to use `profiler_file.py`

Use the file-based profiler when you have a local FHIR export or any collection of FHIR JSON/NDJSON bundles. It profiles **everything in the files**, regardless of whether a resource is linked to a patient or not — including `Organization`, `Practitioner`, `Location`, `ValueSet`, `CodeSystem`, and standalone `Medication` entries.

### When to use `profiler_server.py`

Use the server-based profiler when you want to profile a live FHIR server without first exporting files. It fetches resources patient by patient via `GET /Patient/[id]/$everything` and requires no file system access.

### What you lose with the server profiler

The server profiler is **patient-centric by design**. The `$everything` operation only returns resources associated with a specific patient. Resources that exist on the server but are not linked to any patient are invisible:

| Resource type | Visible in server mode? |
|---------------|------------------------|
| Patient | Yes |
| Encounter, Observation, Condition, Procedure, MedicationStatement, etc. (patient-linked) | Yes |
| Organization | **No** |
| Practitioner / PractitionerRole | **No** |
| Location | **No** |
| ValueSet / CodeSystem | **No** |
| Medication (not linked to a patient) | **No** |

Practically, this means:

- You cannot assess the **field completeness of reference targets** — e.g. how complete `Organization` records are, even though patient resources reference them.
- Resources that exist on the server but are **incorrectly unlinked** (e.g. an Encounter with no `subject`) are counted separately in `01_summary.csv` as `unlinked_resources` but are not profiled at the field level.
- The **reference integrity analysis** can detect dangling references *from* patient resources to missing targets, but cannot tell you whether those targets are absent or merely unlinked.

If any of the above matters for your analysis, export the data first and use `profiler_file.py`.

---

## Features

- **Path-based profiling** — traverses nested FHIR structures and generates full field paths (e.g. `Observation.code.coding[].system`)
- **Per-resource-type statistics** — each resource type gets its own output file
- **Per-group profiling (v2)** — Observation, Procedure, Encounter and others are additionally profiled per group (e.g. by `category` or `class`); the groups are discovered during the scan
- **Structure overviews (v2)** — profile coverage per patient and encounter, encounter structure (class, type, `partOf`), and structure patterns of the medication resources
- **No top values for direct patient identifiers (v2)** — `Patient.id` and the patient link of every resource are counted but their values are never listed
- **Order-independent top values (v2)** — values with equal counts are sorted by value, so runs with 1 or 4 workers give the same output
- **Robust file scanning (`profiler_file.py`)** — malformed resources are skipped and logged instead of ending their file, Bundles inside Bundles are unpacked, partial results are exported on abort
- **FHIR R4B type detection** — two-layer strategy: structural dict fingerprinting + normative field-name lookup
- **Numeric statistics** — min, max, mean, and standard deviation for every integer and float field (Welford's online algorithm — no values stored)
- **HyperLogLog cardinality estimation** — memory-efficient unique-value counting; switches automatically at a configurable threshold
- **Extension inlining** — extension URLs are embedded in field paths rather than indexed, supporting MII profiles
- **Relational analysis** — reference integrity, cardinalities per patient/encounter, temporal distribution, structural depth, and data quality scoring
- **Patient linkage tracking** — every resource type is classified as patient-linked or unlinked; `01_summary.csv` reports both counts
- **Deduplication tracking** — shared resources appearing in multiple patient bundles are counted once; the number of skipped duplicates is reported
- **Resource type filter** — exclude specific types (e.g. `Binary`) to save time and memory
- **Write-permission check** — verifies the output directory is writable before starting a long run
- **Timestamped output folders** — each run writes to its own subfolder; optionally name it with `--run-name`
- **Server mode extras** — pre-flight connection check via `/metadata`, automatic retry with exponential backoff, configurable rate limiting, and peak RAM monitoring

---

## Requirements

- Python 3.9+ (`profiler_server.py`: Python 3.11+)
- `requests` — required for `profiler_server.py` only (`pip install requests`)
- `orjson` — optional, speeds up JSON decoding in `profiler_server.py` (`pip install orjson`); `00_run_summary.txt` shows which decoder was used

---

## Installation

```bash
git clone https://github.com/carly15/FHIRScan.git
cd FHIRScan/scripts/v2
pip install requests   # only needed for profiler_server.py
```

---

## Usage

### File-based profiler

```bash
# Basic
python profiler_file.py <input_dir> <output_dir>

# With options
python profiler_file.py /data/fhir-export ./output --top-n 50
python profiler_file.py /data/fhir ./output --no-relations --quiet
python profiler_file.py /data/fhir ./output --skip-types Binary --run-name baseline
```

| Flag | Description | Default |
|------|-------------|---------|
| `--top-n N` | Most frequent values to track per field | 20 |
| `--top-min-count N` | List a top value only if it occurs at least N times (e.g. 20); counts and distinct counts are unchanged | 1 (all) |
| `--round-timestamps` | Round timestamps to the minute before counting (values, and earliest/latest in `06_temporal_analysis.txt`); distinct counts stay exact | off |
| `--skip-types TYPES` | Comma-separated resource types to exclude (e.g. `Binary,DocumentReference`) | none |
| `--no-relations` | Skip relational analysis | off |
| `--no-inline-extensions` | Don't flatten extension URLs into paths | off |
| `--run-name NAME` | Custom output subfolder name instead of timestamp | timestamp |
| `--quiet` | Suppress progress output | off |

All `.json`, `.ndjson` and `.jsonl` files in the input folder and its subfolders are read: single resources, Bundles (also Bundles inside Bundles), JSON arrays and NDJSON (e.g. from a FHIR bulk export). Progress is printed every 1,000,000 resources.

- **Prefer NDJSON for large exports.** NDJSON is read line by line. A `.json` file is loaded into RAM as a whole, which needs several times its size; files over 1 GB are flagged in `99_errors.txt`.
- **Malformed data does not stop the run.** Invalid files, lines and single resources are skipped and listed in `99_errors.txt` as they occur. If a run is aborted (Ctrl+C, SIGTERM), the partial results are still exported and `00_run_summary.txt` is marked `ABORTED`.
- **RAM grows with the number of resources**, because the IDs of all resources are kept for the reference integrity check. `--no-relations` turns this off, but also the relational outputs (cardinalities, reference integrity, temporal and structural analysis).

---

### Server-based profiler

```bash
# Basic — profiles all patients on the server
python profiler_server.py <server_url> <output_dir>

# Test run — first 100 patients only, gentle on the server
python profiler_server.py http://localhost:8080/fhir ./output --limit 100 --request-delay 0.5

# Bearer token authentication
python profiler_server.py https://myserver/fhir ./output --token <bearer_token>

# OAuth2 client credentials (long runs): the token is renewed automatically before it expires
export FHIRSCAN_AUTH_CLIENT_ID=<client_id>
read -s FHIRSCAN_AUTH_CLIENT_SECRET && export FHIRSCAN_AUTH_CLIENT_SECRET
python profiler_server.py https://myserver/fhir ./output --auth-token-url https://myauth/token

# Basic Auth + self-signed certificate; credentials from the environment keep the password out of the shell history
export FHIRSCAN_AUTH_USER=admin
read -s FHIRSCAN_AUTH_PASSWORD && export FHIRSCAN_AUTH_PASSWORD
python profiler_server.py https://myserver/fhir ./output --no-verify-ssl

# Parallel fetch — 4 threads fetch patient bundles while the main thread processes (recommended, see below)
python profiler_server.py http://localhost:8080/fhir ./output --workers 4

# Skip large binary resources
python profiler_server.py http://localhost:8080/fhir ./output --skip-types Binary
```

| Flag | Description | Default |
|------|-------------|---------|
| `--token TOKEN` | Bearer token for authentication; takes precedence over Basic Auth | env `FHIRSCAN_TOKEN` |
| `--auth-user USER` | Username for Basic Auth | env `FHIRSCAN_AUTH_USER` |
| `--auth-password PASS` | Password for Basic Auth | env `FHIRSCAN_AUTH_PASSWORD` |
| `--auth-client-id ID` | OAuth2 client credentials: client id; needs `--auth-client-secret` and `--auth-token-url`, takes precedence over token and Basic Auth | env `FHIRSCAN_AUTH_CLIENT_ID` |
| `--auth-client-secret SECRET` | OAuth2 client credentials: client secret | env `FHIRSCAN_AUTH_CLIENT_SECRET` |
| `--auth-token-url URL` | OAuth2 token endpoint; the token is fetched at the start and renewed before it expires | env `FHIRSCAN_AUTH_TOKEN_URL` |
| `--no-verify-ssl` | Disable SSL certificate verification (e.g. for self-signed certs) | off |
| `--limit N` | Stop after N patients (for test runs) | all |
| `--request-delay SEC` | Pause between patients per worker thread to avoid overloading the server | 0 |
| `--workers N` | Parallel fetch threads; N threads fetch patient bundles concurrently while the main thread processes them. Recommended: 4 | 1 |
| `--max-retries N` | Retry attempts for transient server errors (429, 5xx, timeouts, dropped connections) | 3 |
| `--page-size N` | Resources per page for pagination; servers may cap it lower (then nothing breaks, it is just slower) | 5000 |
| `--timeout SEC` | Seconds to wait for one page before retrying; raise it if large patients time out | 120 |
| `--top-n N` | Most frequent values to track per field | 20 |
| `--top-min-count N` | List a top value only if it occurs at least N times (e.g. 20); counts and distinct counts are unchanged | 1 (all) |
| `--round-timestamps` | Round timestamps to the minute before counting (values, and earliest/latest in `06_temporal_analysis.txt`); distinct counts stay exact | off |
| `--skip-types TYPES` | Comma-separated resource types to exclude (e.g. `Binary`) | none |
| `--dedup-types TYPES` | Resource types that may appear in multiple patient bundles and need deduplication | `Medication,Location` |
| `--integrity-types TYPES` | Resource types tracked for reference integrity checks but not deduplicated (common reference targets) | `Patient,Encounter,Practitioner,…` |
| `--no-relations` | Skip relational analysis | off |
| `--run-name NAME` | Custom output subfolder name instead of timestamp | timestamp |
| `--quiet` | Suppress progress output | off |

To run from an IDE instead of the terminal, edit the `if __name__ == '__main__':` block at the bottom of `profiler_server.py` — all the same options are available there as named variables.

The server profiler verifies the connection via `/metadata` before processing and prints server name and FHIR version. Progress is reported every 500 patients with throughput, ETA, and peak RAM usage.

All patient IDs are loaded before processing starts. A patient whose `$everything` bundle cannot be fetched completely is skipped (never profiled partially) and logged. If a run is aborted — Ctrl+C, SIGTERM, an unexpected error, or 50 consecutive failed patients (e.g. an expired token) — the partial results are still exported and `00_run_summary.txt` is marked `ABORTED`. Errors are written to `99_errors.txt` as they occur, so the file survives even a hard kill (e.g. by the OOM killer).

#### Running at a DIZ

A full scan of a large site takes hours to days. Where the time goes differs from site to site: the machine running the profiler, the FHIR server or the network. A short test run shows which, and each needs a different fix.

```bash
python profiler_server.py https://fhir.example-diz.de/fhir ./output --workers 4   # page size 5000 is the default
```

**Before the run**

- **Check the load on your FHIR server.** Every worker is one more parallel `$everything` request. 4 workers are tested; more have not been tested. If other systems use the same server, consider starting the run at night or on the weekend.
- **Install `orjson`** if the machine allows it (`pip install orjson`). It decodes JSON faster than the standard library, which can shorten the run if the profiler machine is the bottleneck. `00_run_summary.txt` shows which decoder was used.
- **Check for a proxy.** If a proxy is set on the machine (`env | grep -i proxy`), `requests` also sends the requests to the FHIR server through it, which can slow down the run. If the FHIR server can be reached directly, exempt it: `export NO_PROXY=fhir.example-diz.de`.
- **Pass credentials as environment variables** (`FHIRSCAN_AUTH_USER`, `FHIRSCAN_AUTH_PASSWORD`, `FHIRSCAN_AUTH_CLIENT_SECRET` or `FHIRSCAN_TOKEN`), so the password does not end up in the shell history.

**Test run: find the bottleneck**

Run `--limit 5000 --workers 4` (about 15 to 30 minutes) and check two things while it runs:

1. **CPU of the profiler process:** `top` (Linux, macOS) or Task Manager (Windows). The profiler processes data on one core. "Fully used" means about 100 % in `top`, or 100 % divided by the number of cores in Task Manager (e.g. about 12 % on 8 cores).
2. **Network latency:** time `/metadata` a few times. It needs no database work, so it shows the network path alone.
   ```bash
   curl -s -o /dev/null -w "%{time_total}\n" https://fhir.example-diz.de/fhir/metadata
   ```

| What you see | Bottleneck | What helps |
|---|---|---|
| One core of the profiler fully used | Profiler machine | `orjson`; a machine with faster cores (speed per core counts, not the number of cores). More workers or larger pages do not help. |
| `/metadata` regularly takes more than about 0.1 s or varies by seconds | Network or proxy | `NO_PROXY` for the FHIR host; run the profiler in the same network segment as the server |
| Neither: CPU low, `/metadata` fast | FHIR server | Keep page size 5000 (fewer, cheaper requests); do not add workers, they only add load. Run at a time when the server is not busy otherwise. |

The throughput (patients per second) printed every 500 patients lets you estimate the full run: patients on the server ÷ patients per second.

**During the run**

- **Watch `99_errors.txt` early on.** Timeouts on large patients mean the patient is skipped. If they appear, raise `--timeout` or lower `--page-size`. Many `429` or `503` errors mean the server is overloaded: lower `--workers` or set `--request-delay`.
- **After the run**, send the complete output folder, including `00_run_summary.txt` and `99_errors.txt`.

---

## Output

Each run writes to its own subfolder under `<output_dir>/` (named by timestamp or `--run-name`):

| File | Content |
|------|---------|
| `00_run_summary.txt` | Human-readable run summary — timestamps, elapsed time, configuration, per-type resource counts, and a list of all output files; written at the end of every run |
| `01_summary.csv` | One row per resource type — counts, linkage, averages, field completeness |
| `02_summary_details.csv` | One row per field per resource type — presence category and type consistency |
| `03_cardinality.csv` | Distribution of resources per patient and per encounter (min/max/mean/percentiles) |
| `04_data_quality.csv` | Patient and encounter linkage rates per resource type |
| `05_reference_integrity.txt` | Orphan reference analysis — dangling references by source and target type |
| `06_temporal_analysis.txt` | Date ranges per resource type and patient record span statistics |
| `07_structural_analysis.txt` | Nesting depth and array size statistics per resource type |
| `08_profile_coverage.csv` | v2: `meta.profile` per resource type with resources, patients and encounters (absolute and share) |
| `09_encounter_structure.csv` | v2: Encounter patterns by `class`, `type` (e.g. KDS contact level), `partOf` and `serviceType` |
| `10_medication_patterns.csv` | v2: structure variants of the medication resources (`medication[x]`, code systems, links, ingredients) |
| `<ResourceType>_fields.csv` | Field-level statistics per resource type |
| `<ResourceType>_by_<field>_fields.csv` | v2: the same per group, e.g. `Observation_by_category_fields.csv` |
| `03_cardinality_by_group.csv`, `04_data_quality_by_group.csv` | v2: `03` and `04` per group |
| `99_errors.txt` | Parse or fetch errors, written as they occur (only created if errors occurred) |

For a detailed explanation of every column in each output file, see [METRICS.md](METRICS.md).

**Privacy note (v2):** For fields that directly identify a patient (`Patient.id`, `Patient.identifier[].value`, and `subject`/`patient` references and identifiers of any resource), no values are listed under `top_values`; the column holds a note instead. All other fields are listed as usual.

---

## Pipeline Overview

```
File mode                          Server mode
─────────────────                  ─────────────────────────────────
Local JSON / NDJSON                GET /Patient  →  patient IDs
       │                                  │
       ▼                                  ▼
Extract resources              GET /Patient/[id]/$everything
(all types, incl. standalone)    (patient-linked resources only)
       │                                  │
       └──────────────┬───────────────────┘
                      │
                      ▼
           Deduplicate by (resourceType, id)
           Skip configured --skip-types
                      │
                      ▼
           Traverse resource tree
           Generate field paths
                      │
                      ▼
           Accumulate statistics
           · field presence + types
           · numeric min/max/mean/stdev
           · HyperLogLog cardinality
           · relational linkage
                      │
                      ▼
               Export CSVs
```

---

## Project Structure

```
FHIRScan/
├── README.md
├── LICENSE
├── METRICS.md                     # Output metrics reference
└── scripts/
    └── v2/                        # Profilers, per resource type and per group (e.g. Observation by category), plus structure overviews
        ├── profiler_file.py       # File-based profiler (JSON / NDJSON); each profiler is a single, self-contained file
        └── profiler_server.py
```

---

## Test Data

Developed and tested with the MII FHIR test data from the Medizininformatik-Initiative:
[kerndatensatz-testdaten](https://github.com/medizininformatik-initiative/kerndatensatz-testdaten/tree/master)


With generous help from the [Data Integration Centre Würzburg](https://github.com/ukwdiz) in testing the server version 🫶🏼

---

## License

Copyright (C) 2026 Carla Schlüter, Bavarian Health Cloud GmbH

This project is licensed under the MIT License — see the [LICENSE](LICENSE) file for details.

For questions about usage or collaboration: carla.schlueter@bavarian-health-cloud.de
