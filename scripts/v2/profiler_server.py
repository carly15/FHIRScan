#!/usr/bin/env python3
# Copyright (C) 2026 Carla Schlüter, Bavarian Health Cloud GmbH
# SPDX-License-Identifier: MIT
"""
FHIRScan v2 — FHIR Server Profiler
===================================

v2 (compared to v1): every resource type is additionally profiled per group, e.g. Observation per category
and Encounter per class (see GROUPING below). Added are structure overviews, and fields that directly
identify a patient get no top values. All per-type outputs of v1 are still written.

Connects to a FHIR R4 server (tested on Blaze) and builds a comprehensive
statistical profile of all patient resources.

How it works
------------
1. Connection check via GET /metadata — prints software name and FHIR version.
2. Fetches all patient IDs paginated via GET /Patient.
3. For each patient, fetches all linked resources via GET /Patient/[id]/$everything
   (paginated, with exponential-backoff retry on 429/5xx, timeouts and dropped
   connections). A patient whose bundle cannot be fetched completely is skipped and logged.
4. Traverses each resource recursively and generates full field paths
   (e.g. `subject.reference`, `code.coding[].system`).
5. Accumulates per field path and resource type:
   - Presence rate and FHIR R4B data types
   - Top-N value distribution and cardinality (HyperLogLog)
   - Numeric statistics (min, max, mean, stdev — Welford's algorithm)
6. Relational analysis: cardinalities per Patient/Encounter, reference integrity,
   temporal distribution, structural depth, data quality score.
7. Exports results as CSV files into the output directory.

Robustness: errors are appended to 99_errors.txt as they happen. If the run is aborted
(Ctrl+C, SIGTERM, an unexpected error, or too many consecutive fetch failures such as an
expired token), partial results are still exported and the run summary is marked ABORTED.
Only a hard kill (kill -9, OOM killer) prevents the export; 99_errors.txt survives even then.

Requires Python 3.11+ and `requests`. Optional: `orjson` (faster JSON decoding).

Limitations
-----------
Only patient-linked resources are profiled. The $everything endpoint returns
only resources associated with a specific patient. Standalone resources
(Organization, Practitioner, Location, ValueSet, CodeSystem, unlinked Medication)
are invisible to this profiler.

Usage
-----
    python profiler_server.py <server_url> <output_dir> [options]

Options
-------
    --token TOKEN         Bearer token for authentication (or env FHIRSCAN_TOKEN)
    --auth-user USER      Username for Basic Auth (or env FHIRSCAN_AUTH_USER)
    --auth-password PASS  Password for Basic Auth (or env FHIRSCAN_AUTH_PASSWORD)
    --auth-client-id ID         OAuth2 client credentials: client id (or env FHIRSCAN_AUTH_CLIENT_ID)
    --auth-client-secret SECRET OAuth2 client credentials: client secret (or env FHIRSCAN_AUTH_CLIENT_SECRET)
    --auth-token-url URL        OAuth2 token endpoint (or env FHIRSCAN_AUTH_TOKEN_URL);
                                the token is renewed automatically before it expires
    --no-verify-ssl       Disable SSL certificate verification (self-signed certs)
    --limit N             Stop after N patients (test runs)
    --request-delay SEC   Pause between patients in seconds (server throttling)
    --max-retries N       Retry attempts for transient errors incl. timeouts (default: 3)
    --page-size N         Resources per page (default: 5000)
    --timeout SEC         Seconds to wait for one page before retrying (default: 120)
    --skip-types TYPES    Comma-separated resource types to exclude (e.g. Binary)
    --run-name NAME       Custom output subfolder name (default: timestamp)
    --workers N           Parallel fetch threads (default: 1 = sequential; tested and recommended: 4)
    --no-relations        Skip relational analysis
    --quiet               Suppress progress output

Contents
--------
To jump to a section, search (Ctrl/Cmd+F) for the heading text shown below.
Named classes and functions are also listed in your IDE's Outline/Structure panel.

    profiler_server.py
    ├── GROUPING (v2) ──────── group_keys · assign_group · merge_type_stats
    ├── STRUCTURE OVERVIEWS ── StructureStats (profile coverage, encounter structure, medication patterns)
    ├── CONFIGURATION ──────── ProfilerConfig
    ├── UTILITIES ──────────── get_python_type · _check_output_writable
    │                          _get_peak_ram_mb · ErrorLog
    ├── FHIR R4B TYPE DETECTION  detect_fhir_type · parse_fhir_reference
    │                            parse_fhir_datetime
    ├── HYPERLOGLOG ────────── HyperLogLog
    ├── FIELD STATISTICS ───── FieldStatistics · ResourceTypeStatistics
    ├── RELATIONAL STATISTICS  CardinalityStats · _histogram_median · RelationalAnalyzer
    ├── SERVER CONNECTION ──── make_session · check_server · _get_with_retry
    │                          _follow_pages · fetch_patient_count
    │                          fetch_patient_ids · fetch_patient_resources
    ├── PATH TRAVERSAL ─────── traverse_resource
    ├── AGGREGATOR ─────────── Aggregator
    ├── EXPORT FUNCTIONS ───── export_resource_type_csv · export_cardinality_csv
    │                          export_data_quality_csv · export_summary_csv
    │                          export_summary_details_csv · export_all_results
    │                          _format_elapsed · write_run_summary
    ├── MAIN PROFILER ──────── run_profiler
    └── CLI ENTRY POINT ────── main()
"""

import os
import sys
import time
import json
import csv
import math
import hashlib
import heapq
import argparse
import re
import signal
import traceback
import concurrent.futures
import threading
import requests
from pathlib import Path
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any, Dict, Generator, List, Optional, Set, Tuple
from datetime import datetime, timedelta

import array
import statistics
from zoneinfo import ZoneInfo
try:
    # Optional: orjson decodes JSON 3-5x faster than the standard library
    import orjson
    _json_loads = orjson.loads
    JSON_DECODER = 'orjson'
except ImportError:
    _json_loads = json.loads
    JSON_DECODER = 'json (standard library; pip install orjson is faster)'

_BERLIN_TZ = ZoneInfo('Europe/Berlin')

# Format 1: runs before Nov 2026. Format 2: + version line, year counts.
# Format 3: value_count no longer counts lists themselves (only items).
# Format 4 (v2): additional per-group outputs; top values and distinct counts per type are merged from the
#                groups (exact until a field switches to HyperLogLog). The DIZ report reads every format.
# Format 5: + 08_profile_coverage.csv, 09_encounter_structure.csv, 10_medication_patterns.csv.
# Format 6: no top values for fields that directly identify a patient (see PATIENT_ID_PATH);
#                 their top_values column holds a note instead. Counts and distinct counts are unchanged.
FHIRSCAN_VERSION = "2.3"
OUTPUT_FORMAT = 6


# =============================================================================
# GROUPING (v2)
# =============================================================================
# FHIRScan v2 — grouping of resources (e.g. Observation by category).
#
# Observation, Procedure etc. are used for very different things. Comparing the whole resource type
# hides that, so v2 profiles every resource type once per group. The group is read from ONE fixed field
# per resource type (SPLIT_FIELDS), the same for every site, so the results stay comparable. The group
# VALUES are discovered during the scan: a new site with new categories simply produces new groups.
#
# Rules
# -----
# - Group key = the codes of the category (all codings of one CodeableConcept, sorted, joined with " + "),
#   e.g. "http://loinc.org|26436-6 + http://terminology.hl7.org/CodeSystem/observation-category|laboratory".
# - No value in the split field -> group NO_GROUP.
# - At most MAX_GROUPS groups per resource type; further ones are collected in OTHER_GROUP.
# - A resource with several groups is counted in the first one (sorted). Its other groups are only tallied
#   (multi_group). This keeps the type totals exact: the type-level statistics are the merge of its groups.

# resource type -> field (directly in the resource) whose codes define the group
SPLIT_FIELDS: Dict[str, str] = {
    'Observation': 'category', 'Procedure': 'category', 'Condition': 'category',
    'DiagnosticReport': 'category', 'CarePlan': 'category', 'Consent': 'category',
    'MedicationRequest': 'category', 'MedicationAdministration': 'category', 'ServiceRequest': 'category',
    'Encounter': 'class',
    'List': 'code',
}
MAX_GROUPS = 20
NO_GROUP = '(ohne)'
OTHER_GROUP = '(andere)'
GROUP_SEP = '\x1f'   # joins resource type and group in the relational counters (never appears in codes)


def _coding_key(coding: Any) -> Optional[str]:
    if not isinstance(coding, dict) or not coding.get('code'):
        return None
    # Full system URL: short forms are ambiguous (some systems end in a file name). The report shortens them.
    system = coding.get('system')
    return f"{system}|{coding['code']}" if system else str(coding['code'])


def _concept_key(value: Any) -> Optional[str]:
    """Key of one CodeableConcept (coding list) or one Coding (Encounter.class)."""
    if not isinstance(value, dict):
        return None
    codings = value.get('coding') if isinstance(value.get('coding'), list) else [value]
    keys = sorted({k for k in map(_coding_key, codings) if k})
    if keys:
        return ' + '.join(keys)
    return f"Text: {str(value['text'])[:60]}" if value.get('text') else None


def group_keys(resource: Dict[str, Any], split_field: str) -> List[str]:
    """Sorted group keys of a resource (one per category entry); [NO_GROUP] if it has none."""
    value = resource.get(split_field)
    items = value if isinstance(value, list) else [value]
    keys = sorted({k for k in map(_concept_key, items) if k})
    return keys or [NO_GROUP]


def assign_group(known: Dict[str, int], key: str, max_groups: int = MAX_GROUPS) -> str:
    """Group a resource is counted in. `known` holds the groups of this resource type seen so far."""
    if key == NO_GROUP or key in known:
        return key
    if sum(1 for g in known if g not in (NO_GROUP, OTHER_GROUP)) < max_groups:
        return key
    return OTHER_GROUP


def merge_field_stats(dst, src) -> None:
    """Add the statistics of `src` to `dst` (both FieldStatistics). Counts, numeric statistics and types are
    exact; top values and distinct counts are exact until a field switches to HyperLogLog, then approximate."""
    dst.resource_count += src.resource_count
    dst.value_count += src.value_count
    dst.types_seen.update(src.types_seen)
    dst.fhir_types.update(src.fhir_types)

    if src.numeric_count:                       # parallel Welford (Chan et al.)
        n1, n2 = dst.numeric_count, src.numeric_count
        n = n1 + n2
        delta = src._numeric_mean - dst._numeric_mean
        dst._numeric_M2 += src._numeric_M2 + delta * delta * n1 * n2 / n
        dst._numeric_mean += delta * n2 / n
        dst.numeric_count = n
        dst.numeric_min = src.numeric_min if dst.numeric_min is None else min(dst.numeric_min, src.numeric_min)
        dst.numeric_max = src.numeric_max if dst.numeric_max is None else max(dst.numeric_max, src.numeric_max)

    if dst.hll is None and src.hll is None:
        dst.value_counter.update(src.value_counter)
        dst.exact_values |= src.exact_values
        if len(dst.exact_values) > dst.hll_threshold:
            dst._switch_to_hll()
        return
    if dst.hll is None:                         # dst exact, src approximate
        dst._switch_to_hll()
    if src.hll is not None:
        dst.hll.merge(src.hll)
        extra = Counter(dict(src._hll_sample or []))
    else:
        for value in src.exact_values:
            dst.hll.add(value)
        extra = src.value_counter
    dst._hll_sample = top_items(Counter(dict(dst._hll_sample or [])) + extra, dst.top_n)


def merge_type_stats(dst, src) -> None:
    """Add the statistics of `src` to `dst` (both ResourceTypeStatistics)."""
    dst.total_resources += src.total_resources
    for path, fs in src.field_stats.items():
        merge_field_stats(dst.get_or_create_field(path), fs)


# =============================================================================
# STRUCTURE OVERVIEWS (v2)
# =============================================================================
# FHIRScan v2 — structure overviews (output format 5).
#
# Three cheap counters that are filled while the resources are processed (no second pass):
#
# 1. Profile coverage      08_profile_coverage.csv     meta.profile -> resources, patients, encounters
# 2. Encounter structure   09_encounter_structure.csv  class + type (e.g. KDS Kontaktebene) + partOf/serviceType present
# 3. Medication patterns   10_medication_patterns.csv  structure variants of the medication resources
#
# Memory: per patient and per encounter only one small integer (bit mask of the profiles seen) is kept until the
# patient is flushed (server) or the run ends (files). The number of distinct profiles and patterns is capped.

NONE = '(ohne)'
OTHER = '(andere)'
MAX_PROFILES = 512          # distinct (resource type, profile) pairs; further ones are counted in OTHER
MAX_PATTERNS = 5000         # distinct medication patterns

MEDICATION_TYPES = {'MedicationRequest', 'MedicationAdministration', 'MedicationStatement',
                    'MedicationDispense', 'Medication'}
# Fields that link a medication resource to another one (the edges of the structure diagram)
LINK_FIELDS = ('basedOn', 'partOf', 'request', 'authorizingPrescription', 'derivedFrom', 'supportingInformation')
DOSAGE_FIELDS = ('dosage', 'dosageInstruction')
ENCOUNTER_FIELDS = ('encounter', 'context')


def _ref_type(reference: Any) -> str:
    """Resource type a reference points to: 'Medication' for 'Medication/1' or a full URL, 'contained' for '#id'."""
    if not isinstance(reference, str) or not reference:
        return '?'
    if reference.startswith('#'):
        return 'contained'
    if reference.startswith('urn:'):
        return 'urn'
    parts = reference.split('?')[0].rstrip('/').split('/')
    return parts[-2] if len(parts) >= 2 else '?'


def _as_list(value: Any) -> List[Any]:
    return value if isinstance(value, list) else [] if value is None else [value]


def _systems(concept: Any) -> str:
    """Code systems of one CodeableConcept: 'sysA + sysB', or text-only / none."""
    if not isinstance(concept, dict):
        return NONE
    systems = sorted({str(c.get('system') or NONE) for c in _as_list(concept.get('coding')) if isinstance(c, dict)})
    if systems:
        return ' + '.join(systems)
    return 'nur Text' if concept.get('text') else NONE


def _yes(resource: Dict[str, Any], fields: Tuple[str, ...]) -> str:
    return 'ja' if any(resource.get(f) for f in fields) else 'nein'


def medication_pattern(resource: Dict[str, Any]) -> Tuple[str, ...]:
    """(medication[x], code systems, links, ingredients, dosage, encounter) of a medication resource."""
    if resource.get('resourceType') == 'Medication':
        medication, systems = '(selbst)', _systems(resource.get('code'))
        ingredients = []
        for ing in _as_list(resource.get('ingredient')):
            if not isinstance(ing, dict):
                continue
            if 'itemCodeableConcept' in ing:
                ingredients.append(f"CodeableConcept[{_systems(ing['itemCodeableConcept'])}]")
            elif 'itemReference' in ing:
                ingredients.append(f"Reference→{_ref_type((ing['itemReference'] or {}).get('reference'))}")
            else:
                ingredients.append(NONE)
        return (medication, systems, '-', ' + '.join(sorted(set(ingredients))) or '-', '-', '-')

    if 'medicationReference' in resource:
        ref = resource['medicationReference']
        medication = f"Reference→{_ref_type(ref.get('reference') if isinstance(ref, dict) else None)}"
        systems = '-'
    elif 'medicationCodeableConcept' in resource:
        medication, systems = 'CodeableConcept', _systems(resource['medicationCodeableConcept'])
    else:
        medication, systems = NONE, '-'

    links = set()
    for name in LINK_FIELDS:
        for item in _as_list(resource.get(name)):
            if isinstance(item, dict):
                links.add(f"{name}→{_ref_type(item.get('reference'))}")
    return (medication, systems, ' + '.join(sorted(links)) or '-', '-',
            _yes(resource, DOSAGE_FIELDS), _yes(resource, ENCOUNTER_FIELDS))


def encounter_pattern(resource: Dict[str, Any]) -> Tuple[str, str, str, str]:
    """(class, type, partOf present, serviceType present) of an Encounter."""
    types = sorted({k for k in map(_concept_key, _as_list(resource.get('type'))) if k})
    return (_concept_key(resource.get('class')) or NONE, ' + '.join(types) or NONE,
            'ja' if resource.get('partOf') else 'nein', 'ja' if resource.get('serviceType') else 'nein')


class StructureStats:
    def __init__(self, track_links: bool = True):
        self.track_links = track_links          # patient/encounter links are only known with the relational analysis
        self._profile_ids: Dict[Tuple[str, str], int] = {}     # (resource type, profile) -> bit position
        self._profile_names: List[Tuple[str, str]] = [(OTHER, OTHER)]   # bit 0: overflow
        self.profile_resources: Counter = Counter()
        self.profile_patients: Counter = Counter()
        self.profile_encounters: Counter = Counter()
        self.type_resources: Counter = Counter()
        self._patient_mask: Dict[str, int] = {}
        self._encounter_mask: Dict[str, int] = {}
        self.encounters: Counter = Counter()
        self.medication: Counter = Counter()

    def _profile_bit(self, resource_type: str, profile: str) -> int:
        key = (resource_type, profile)
        bit = self._profile_ids.get(key)
        if bit is None:
            if len(self._profile_names) >= MAX_PROFILES:
                return 0                        # bit 0 collects all profiles beyond the cap
            bit = self._profile_ids[key] = len(self._profile_names)
            self._profile_names.append(key)
        return bit

    def observe(self, resource: Dict[str, Any], resource_type: str, resource_id: Optional[str],
                patient_ref: Optional[str], encounter_ref: Optional[str]) -> None:
        self.type_resources[resource_type] += 1

        profiles = [p for p in _as_list((resource.get('meta') or {}).get('profile')) if isinstance(p, str)] or [NONE]
        mask = 0
        for profile in profiles:
            bit = self._profile_bit(resource_type, profile)
            self.profile_resources[bit] += 1
            mask |= 1 << bit
        if self.track_links:
            patient_ref = resource_id if resource_type == 'Patient' else patient_ref
            encounter_ref = resource_id if resource_type == 'Encounter' else encounter_ref
            if patient_ref:
                self._patient_mask[patient_ref] = self._patient_mask.get(patient_ref, 0) | mask
            if encounter_ref:
                self._encounter_mask[encounter_ref] = self._encounter_mask.get(encounter_ref, 0) | mask

        if resource_type == 'Encounter':
            self.encounters[encounter_pattern(resource)] += 1
        elif resource_type in MEDICATION_TYPES:
            pattern = (resource_type,) + medication_pattern(resource)
            if pattern not in self.medication and len(self.medication) >= MAX_PATTERNS:
                pattern = (resource_type,) + (OTHER,) * 5
            self.medication[pattern] += 1

    def _count_bits(self, mask: int, counter: Counter) -> None:
        while mask:
            low = mask & -mask
            counter[low.bit_length() - 1] += 1
            mask ^= low

    def flush_patient(self, patient_id: str, encounter_ids) -> None:
        """A patient is complete: count its profiles and those of its encounters, then drop the masks."""
        mask = self._patient_mask.pop(patient_id, 0)
        self._count_bits(mask, self.profile_patients)
        for enc_id in encounter_ids:
            self._count_bits(self._encounter_mask.pop(enc_id, 0), self.profile_encounters)

    def finalize(self) -> None:
        """Count everything not flushed yet (file mode, encounters outside any patient's list)."""
        for mask in self._patient_mask.values():
            self._count_bits(mask, self.profile_patients)
        for mask in self._encounter_mask.values():
            self._count_bits(mask, self.profile_encounters)
        self._patient_mask.clear()
        self._encounter_mask.clear()

    # ── export ────────────────────────────────────────────────────────────────
    @staticmethod
    def _share(part: int, total: int) -> float:
        return round(part / total, 4) if total else 0.0

    def export(self, output_dir: Path, total_patients: int, total_encounters: int) -> Dict[str, Path]:
        output_dir = Path(output_dir)
        files = {}

        if self.track_links:
            path = output_dir / '08_profile_coverage.csv'
            with open(path, 'w', newline='', encoding='utf-8') as f:
                w = csv.writer(f)
                w.writerow(['resource_type', 'profile', 'resources', 'resource_share_of_type',
                            'patients', 'patient_share', 'encounters', 'encounter_share'])
                for bit, (rt, profile) in sorted(enumerate(self._profile_names)):
                    n = self.profile_resources[bit]
                    if not n:
                        continue
                    w.writerow([rt, profile, n, self._share(n, self.type_resources[rt]),
                                self.profile_patients[bit], self._share(self.profile_patients[bit], total_patients),
                                self.profile_encounters[bit], self._share(self.profile_encounters[bit], total_encounters)])
            files['_profile_coverage'] = path

        path = output_dir / '09_encounter_structure.csv'
        total = sum(self.encounters.values())
        with open(path, 'w', newline='', encoding='utf-8') as f:
            w = csv.writer(f)
            w.writerow(['class', 'type', 'has_part_of', 'has_service_type', 'encounters', 'share'])
            for pattern, n in self.encounters.most_common():
                w.writerow([*pattern, n, self._share(n, total)])
        files['_encounter_structure'] = path

        path = output_dir / '10_medication_patterns.csv'
        totals = Counter()
        for pattern, n in self.medication.items():
            totals[pattern[0]] += n
        with open(path, 'w', newline='', encoding='utf-8') as f:
            w = csv.writer(f)
            w.writerow(['resource_type', 'medication_x', 'code_systems', 'links', 'ingredients', 'has_dosage',
                        'has_encounter', 'resources', 'share_of_type'])
            for pattern, n in sorted(self.medication.items(), key=lambda kv: (kv[0][0], -kv[1])):
                w.writerow([*pattern, n, self._share(n, totals[pattern[0]])])
        files['_medication_patterns'] = path
        return files


# =============================================================================
# CONFIGURATION
# =============================================================================

@dataclass
class ProfilerConfig:
    """Configuration for the FHIR server profiler."""

    server_base_url: str       # e.g. "http://localhost:8080/fhir"
    output_dir: Path
    auth_token: Optional[str] = None     # Bearer token; None for unauthenticated local servers
    auth_user: Optional[str] = None      # Username for Basic Auth
    auth_password: Optional[str] = None  # Password for Basic Auth
    auth_client_id: Optional[str] = None      # OAuth2 client credentials; token is renewed automatically
    auth_client_secret: Optional[str] = None
    auth_token_url: Optional[str] = None      # token endpoint, e.g. https://host/realms/x/protocol/openid-connect/token
    verify_ssl: bool = True              # Set False for self-signed certificates
    page_size: int = 5000              # resources per page for Patient and $everything queries
    request_timeout: int = 120         # seconds to wait for one page; larger pages need longer
    patient_limit: Optional[int] = None  # stop after N patients (None = all); for test runs
    request_delay: float = 0.0          # seconds to wait between patients; use to avoid overloading the server
    max_retries: int = 3                 # retry attempts for transient HTTP errors (429, 5xx, timeouts)
    max_consecutive_failures: int = 50   # abort (and export partial results) after N patients in a row fail
    top_values_limit: int = 20
    top_min_count: int = 1               # list a top value only if it occurs at least this often (1 = all)
    round_timestamps: bool = False       # round timestamps to the minute (values, earliest/latest in 06)
    max_value_length: int = 200
    hll_precision: int = 14
    hll_threshold: int = 10000
    # FHIR type detection checks every value up to N per field, then every 100th, counted 100 times:
    # the first values alone can give the wrong type (e.g. integers first, decimals overall)
    fhir_type_sample_size: int = 1000
    inline_extensions: bool = True
    verbose: bool = True
    run_name: Optional[str] = None          # custom output subfolder name; defaults to timestamp
    skip_types: Set[str] = field(default_factory=set)  # resource types to exclude from profiling

    # Grouping (v2): profile each resource type per group of its SPLIT_FIELDS field, e.g. Observation.category
    split: bool = True
    max_groups: int = MAX_GROUPS

    # ID tracking: controls which resource types have their IDs stored in known_ids.
    # dedup_types:      shared resources that appear in multiple patient bundles → checked for
    #                   duplicates before processing. Defaults to Medication and Location.
    # integrity_types:  resources that are reference targets but always patient-scoped →
    #                   IDs stored for reference integrity checks only, no dedup overhead.
    #                   All other resource types (Observation, Condition, etc.) are skipped
    #                   entirely, saving the bulk of known_ids memory.
    dedup_types: Set[str] = field(
        default_factory=lambda: {'Medication', 'Location'}
    )
    integrity_types: Set[str] = field(
        default_factory=lambda: {
            'Patient', 'Encounter', 'Practitioner', 'PractitionerRole',
            'Organization', 'Device', 'RelatedPerson', 'Coverage',
        }
    )

    # Relational analysis settings
    analyze_relations: bool = True
    primary_anchors: tuple = ("Patient", "Encounter")  # Main entities to pivot around

    workers: int = 1            # parallel fetch threads; 1 = sequential (default)

    def __post_init__(self):
        self.server_base_url = self.server_base_url.rstrip('/')
        self.output_dir = Path(self.output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)


# =============================================================================
# UTILITIES
# =============================================================================

def top_items(counter: Counter, n: int) -> List[Tuple[Any, int]]:
    """The n most frequent items, ties sorted by value: the result does not depend on the order of the data
    (e.g. on how many workers fetched it). Counter.most_common() keeps insertion order for ties."""
    return heapq.nsmallest(n, counter.items(), key=lambda kv: (-kv[1], kv[0]))


def get_python_type(value: Any) -> str:
    """Get a readable type name for a value."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "list"
    if isinstance(value, dict):
        return "dictionary"
    return type(value).__name__


def _check_output_writable(output_dir: Path) -> bool:
    """Verify output_dir is writable before starting a long run."""
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        test_file = output_dir / '.write_test'
        test_file.touch()
        test_file.unlink()
        return True
    except (PermissionError, OSError) as e:
        print(f"Error: output directory is not writable: {output_dir}\n  {e}")
        return False


def _get_peak_ram_mb() -> Optional[float]:
    """Peak resident memory (RSS) of this process in MB, read from the OS (no overhead).

    Replaces tracemalloc, which hooks every allocation and slowed parsing down several-fold.
    Returns None on Windows, where the resource module is unavailable.
    """
    try:
        import resource
    except ImportError:
        return None
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # ru_maxrss is bytes on macOS, kilobytes on Linux
    return peak / 1024 / 1024 if sys.platform == 'darwin' else peak / 1024


def _format_ram(mb: Optional[float]) -> str:
    return f"{mb:.0f} MB" if mb is not None else "n/a"


class ErrorLog:
    """Collects errors and appends each one to the error file as it happens.

    Writing immediately means 99_errors.txt survives even if the process is killed
    (e.g. by the OOM killer) before the final export. Only the first few errors are
    kept in memory (for the run summary), so a flood of errors cannot exhaust RAM.
    """

    def __init__(self, path: Optional[Path] = None, keep_in_memory: int = 20):
        self.path = path
        self.count = 0
        self.first: List[str] = []
        self._keep = keep_in_memory
        self._fh = None

    def append(self, message: str) -> None:
        self.count += 1
        if len(self.first) < self._keep:
            self.first.append(message)
        if self.path is not None:
            if self._fh is None:  # create the file lazily: only written if errors occur
                self._fh = open(self.path, 'w', encoding='utf-8')
            self._fh.write(message + '\n')
            self._fh.flush()

    def __len__(self) -> int:
        return self.count

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None


# =============================================================================
# FHIR R4B TYPE DETECTION
# =============================================================================
# Two-layer strategy:
#   Layer 1: Structural fingerprinting of the actual JSON value (bool/float/int/dict/str)
#   Layer 2: Field-name lookup — FHIR field names are normative per the R4B spec
# Reference: https://hl7.org/fhir/R4B/datatypes.html

# Compiled regex patterns for narrowing JSON string values to FHIR primitives
_RE_INSTANT  = re.compile(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$')
_RE_DATETIME = re.compile(r'^\d{4}(?:-\d{2}(?:-\d{2}(?:T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?)?)?)?$')
_RE_SECONDS  = re.compile(r'(T\d{2}:\d{2}):\d{2}(?:\.\d+)?')
_RE_DATE     = re.compile(r'^\d{4}(?:-\d{2}(?:-\d{2})?)?$')
_RE_TIME     = re.compile(r'^\d{2}:\d{2}:\d{2}(?:\.\d+)?$')
_RE_OID      = re.compile(r'^urn:oid:[\d.]+$')
_RE_UUID     = re.compile(r'^urn:uuid:[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$')
_RE_URI      = re.compile(r'^[a-zA-Z][a-zA-Z0-9+.-]*:')
_RE_BASE64   = re.compile(r'^[A-Za-z0-9+/]*={0,2}$')
_RE_ID       = re.compile(r'^[A-Za-z0-9.-]{1,64}$')

# ContactPoint.system values (FHIR bound ValueSet — R4B §4.6.4)
_CONTACT_POINT_SYSTEMS: Set[str] = {'phone', 'fax', 'email', 'pager', 'url', 'sms', 'other'}

# Field names that reliably carry base64Binary data (Attachment.data, Attachment.hash)
_BASE64_FIELD_NAMES: Set[str] = {'data', 'hash'}

# Field names that reliably carry markdown content
_MARKDOWN_FIELD_NAMES: Set[str] = {'requirements', 'copyright', 'purpose', 'comment', 'description'}

# Direct mapping of FHIR R4B field names to their declared complex datatype.
# Field names are normative in the spec — more reliable than inspecting object keys.
# Reference: https://hl7.org/fhir/R4B/datatypes.html
_FHIR_FIELD_TYPES: Dict[str, str] = {
    # HumanName
    'name':                 'HumanName',
    # Address
    'address':              'Address',
    # ContactPoint
    'telecom':              'ContactPoint',
    # Identifier
    'identifier':           'Identifier',
    # Period
    'period':               'Period',
    'effectivePeriod':      'Period',
    'billablePeriod':       'Period',
    'requestedPeriod':      'Period',
    # CodeableConcept — field names that are universally CodeableConcept across resources
    'code':                 'CodeableConcept',
    'category':             'CodeableConcept',
    'type':                 'CodeableConcept',
    'reasonCode':           'CodeableConcept',
    'bodySite':             'CodeableConcept',
    'site':                 'CodeableConcept',
    'route':                'CodeableConcept',
    'method':               'CodeableConcept',
    'severity':             'CodeableConcept',
    'criticality':          'CodeableConcept',
    'interpretation':       'CodeableConcept',
    'dataAbsentReason':     'CodeableConcept',
    'admitSource':          'CodeableConcept',
    'dischargeDisposition': 'CodeableConcept',
    'specialArrangement':   'CodeableConcept',
    'specialCourtesy':      'CodeableConcept',
    'priority':             'CodeableConcept',
    'relationship':         'CodeableConcept',
    'complication':         'CodeableConcept',
    'outcome':              'CodeableConcept',
    # Coding (Encounter.class and a few others are Coding, not CodeableConcept)
    'coding':               'Coding',
    'class':                'Coding',
    # Reference — common subject/context fields
    'subject':              'Reference',
    'patient':              'Reference',
    'encounter':            'Reference',
    'author':               'Reference',
    'recorder':             'Reference',
    'asserter':             'Reference',
    'requester':            'Reference',
    'performer':            'Reference',
    'location':             'Reference',
    'partOf':               'Reference',
    'basedOn':              'Reference',
    'focus':                'Reference',
    'hasMember':            'Reference',
    'derivedFrom':          'Reference',
    'managingOrganization': 'Reference',
    'generalPractitioner':  'Reference',
    'serviceProvider':      'Reference',
    'payor':                'Reference',
    'insurer':              'Reference',
    # Quantity
    'quantity':             'Quantity',
    'doseQuantity':         'Quantity',
    # Age (constrained Quantity)
    'age':                  'Age',
    # Duration (constrained Quantity)
    'duration':             'Duration',
    # Annotation
    'note':                 'Annotation',
    # Attachment
    'photo':                'Attachment',
    # Timing
    'timing':               'Timing',
    # Money
    'net':                  'Money',
    'unitPrice':            'Money',
    'amount':               'Money',
    # Signature
    'signature':            'Signature',
    # Special resource-level types
    'text':                 'Narrative',
    'meta':                 'Meta',
}

# FHIR type name suffixes used in value[x] polymorphic fields.
# e.g. valueQuantity → Quantity, onsetAge → Age, scheduledTiming → Timing.
# Ordered longest-first so 'CodeableConcept' is checked before shorter suffixes.
_FHIR_TYPE_SUFFIXES: List[Tuple[str, str]] = [
    ('CodeableConcept', 'CodeableConcept'),
    ('SampledData',     'SampledData'),
    ('ContactPoint',    'ContactPoint'),
    ('HumanName',       'HumanName'),
    ('Identifier',      'Identifier'),
    ('Attachment',      'Attachment'),
    ('Annotation',      'Annotation'),
    ('Reference',       'Reference'),
    ('Quantity',        'Quantity'),
    ('Duration',        'Duration'),
    ('Distance',        'Distance'),
    ('Signature',       'Signature'),
    ('Timing',          'Timing'),
    ('Address',         'Address'),
    ('Period',          'Period'),
    ('Range',           'Range'),
    ('Ratio',           'Ratio'),
    ('Money',           'Money'),
    ('Count',           'Count'),
    ('Age',             'Age'),
]


def _fingerprint_dict(d: dict) -> Optional[str]:
    """
    Layer 1a: Identify a FHIR complex type by the keys present in a dict value.

    Key combinations that uniquely fingerprint each type are checked in order
    from most-distinctive to least-distinctive to avoid false positives.
    Returns the FHIR type name, or None if no fingerprint matches conclusively.
    """
    keys = d.keys()

    # Reference: 'reference' string key is unique to this type
    if 'reference' in keys:
        return 'Reference'

    # CodeableConcept: always has a 'coding' sub-array
    if 'coding' in keys:
        return 'CodeableConcept'

    # Ratio: numerator + denominator (both Quantity-like objects)
    if 'numerator' in keys or 'denominator' in keys:
        return 'Ratio'

    # SampledData: origin (Quantity) + period (decimal) + data (string) — unique triple
    if 'origin' in keys and 'period' in keys and 'data' in keys:
        return 'SampledData'

    # Signature: type (Coding[]) + when (instant) + who (Reference)
    if 'type' in keys and 'when' in keys and 'who' in keys:
        return 'Signature'

    # Narrative: 'div' key is unique to Narrative
    if 'div' in keys:
        return 'Narrative'

    # Meta: versionId and lastUpdated are unique meta fields
    if 'versionId' in keys or 'lastUpdated' in keys:
        return 'Meta'

    # Period: start and/or end (dateTime strings); exclude Range keys to avoid collision
    if ('start' in keys or 'end' in keys) and 'low' not in keys and 'high' not in keys:
        return 'Period'

    # Range: low and/or high (SimpleQuantity objects)
    if 'low' in keys or 'high' in keys:
        return 'Range'

    # Coding: system + code, no 'coding' sub-key, no numeric 'value'
    if 'system' in keys and 'code' in keys and 'value' not in keys:
        return 'Coding'

    # Quantity and constrained types (Age, Duration, Count, Distance, Money):
    # numeric 'value' is the key differentiator from ContactPoint/Identifier
    if 'value' in keys and isinstance(d.get('value'), (int, float)):
        if 'currency' in keys:
            return 'Money'
        return 'Quantity'  # Age/Duration/Count/Distance share same keys; field name resolves them (Layer 2)

    # Annotation: text + time or author field
    if 'text' in keys and ('time' in keys or 'authorReference' in keys or 'authorString' in keys):
        return 'Annotation'

    # Attachment: contentType is unique; url+size also works
    if 'contentType' in keys or ('url' in keys and 'size' in keys):
        return 'Attachment'

    # Timing: 'repeat' BackboneElement is distinctive
    if 'repeat' in keys:
        return 'Timing'

    # HumanName: family and given are unique to HumanName
    if 'family' in keys or 'given' in keys:
        return 'HumanName'

    # Address: city / postalCode / country / line are unique to Address
    if 'city' in keys or 'postalCode' in keys or 'country' in keys or 'line' in keys:
        return 'Address'

    # ContactPoint vs Identifier: both have system + value (string)
    # Distinguish by checking system value against the ContactPoint bound ValueSet
    if 'system' in keys and 'value' in keys and isinstance(d.get('value'), str):
        if d.get('system') in _CONTACT_POINT_SYSTEMS:
            return 'ContactPoint'
        return 'Identifier'

    return None


def _narrow_string(s: str, field_name: str) -> str:
    """
    Layer 1b: Narrow a JSON string to the most specific FHIR primitive type.

    Checks in order of decreasing specificity so a more-specific pattern
    (e.g. instant) always takes precedence over a broader one (e.g. dateTime).
    """
    # xhtml: Narrative.div always starts with an XML tag
    if field_name == 'div' and s.startswith('<'):
        return 'xhtml'

    # base64Binary: field name is the most reliable signal
    if field_name in _BASE64_FIELD_NAMES and _RE_BASE64.fullmatch(s):
        return 'base64Binary'

    # uuid (urn:uuid:...) — must precede the generic uri check
    if _RE_UUID.fullmatch(s):
        return 'uuid'

    # oid (urn:oid:...) — must precede the generic uri check
    if _RE_OID.fullmatch(s):
        return 'oid'

    # instant: full datetime with mandatory timezone — most specific datetime form
    if _RE_INSTANT.fullmatch(s):
        return 'instant'

    # dateTime: has a time component (T separator) but no/optional timezone
    if 'T' in s and _RE_DATETIME.fullmatch(s):
        return 'dateTime'

    # date: date-only form (YYYY, YYYY-MM, YYYY-MM-DD) — no time component
    if _RE_DATE.fullmatch(s):
        return 'date'

    # time: HH:MM:SS[.sss]
    if _RE_TIME.fullmatch(s):
        return 'time'

    # canonical: versioned URL (url|version) — must precede the generic uri check
    if '|' in s and _RE_URI.match(s.split('|')[0]):
        return 'canonical'

    # uri / url: any scheme-based URI
    if _RE_URI.match(s):
        return 'uri'

    # markdown: field name signals intent; markdown syntax in value confirms it
    if field_name in _MARKDOWN_FIELD_NAMES and any(m in s for m in ('**', '\n#', '\n-', '\n*')):
        return 'markdown'

    # id: FHIR id type — only for field names that semantically carry an id value
    # (id regex overlaps with code; field name is the reliable disambiguator)
    if field_name in ('id', 'versionId', 'linkId', 'groupingId') and _RE_ID.fullmatch(s):
        return 'id'

    # code: no whitespace, reasonably short (catches FHIR code values like 'active', 'male')
    if ' ' not in s and len(s) <= 100:
        return 'code'

    return 'string'


def detect_fhir_type(value: Any, field_name: str) -> str:
    """
    Return the most specific FHIR R4B datatype name for a field value.

    Two-layer strategy:
    Layer 1 — Structural fingerprinting of the value itself:
        bool   → 'boolean'
        float  → 'decimal'
        int    → 'integer' (or 'positiveInt'/'unsignedInt' by field name)
        dict   → fingerprint key set → complex FHIR type, or fall through to Layer 2
        str    → regex narrowing → specific FHIR primitive

    Layer 2 — Field-name lookup (fallback when structure is ambiguous):
        Direct dict lookup in _FHIR_FIELD_TYPES
        value[x] suffix matching in _FHIR_TYPE_SUFFIXES

    Always returns a non-empty string; returns 'unknown' if nothing matches.
    """
    # Note: bool must be checked before int — bool is a subclass of int in Python
    if isinstance(value, bool):
        return 'boolean'

    if isinstance(value, float):
        return 'decimal'

    if isinstance(value, int):
        # Disambiguate integer subtypes by field-name convention
        if field_name in ('count', 'frequency', 'frequencyMax', 'durationMax', 'periodMax'):
            return 'positiveInt'
        if field_name == 'offset':
            return 'unsignedInt'
        return 'integer'

    if isinstance(value, dict):
        fhir_type = _fingerprint_dict(value)
        if fhir_type:
            return fhir_type
        # Fall through to Layer 2 when fingerprint is inconclusive

    if isinstance(value, str):
        return _narrow_string(value, field_name)

    # Layer 2: field-name lookup
    if field_name in _FHIR_FIELD_TYPES:
        return _FHIR_FIELD_TYPES[field_name]

    for suffix, fhir_type in _FHIR_TYPE_SUFFIXES:
        if field_name.endswith(suffix) and len(field_name) > len(suffix):
            return fhir_type

    return 'unknown'


def parse_fhir_reference(reference: str) -> Tuple[Optional[str], Optional[str]]:
    """
    Parse a FHIR reference string into (resourceType, id).

    Handles formats:
    - "Patient/123"
    - "urn:uuid:abc-def"
    - "https://example.org/fhir/Patient/123"
    """
    if not reference:
        return None, None

    # Handle relative references: "Patient/123"
    if '/' in reference and not reference.startswith('http'):
        parts = reference.split('/')
        if len(parts) >= 2:
            # Take last two parts (handles "Patient/123" and longer paths)
            return parts[-2], parts[-1]

    # Handle URN references: "urn:uuid:abc-def"
    if reference.startswith('urn:'):
        return 'urn', reference

    # Handle absolute URLs
    if reference.startswith('http'):
        # Try to extract ResourceType/id from URL
        match = re.search(r'/([A-Z][a-zA-Z]+)/([^/]+)$', reference)
        if match:
            return match.group(1), match.group(2)

    return None, reference


def round_to_minute(s: str) -> str:
    """Set seconds and fractions of a time-of-day timestamp to :00 (still a valid FHIR dateTime); other values stay."""
    return _RE_SECONDS.sub(r'\1:00', s) if 'T' in s and _RE_DATETIME.fullmatch(s) else s


def parse_fhir_datetime(value: str) -> Optional[datetime]:
    """Parse a FHIR datetime string and return it normalized to Europe/Berlin.

    Naive datetimes (no timezone in the string) are assumed to already be Berlin
    local time and are stamped accordingly.  Timezone-aware datetimes are converted
    to Berlin time.  This ensures all datetimes are comparable without TypeError.
    """
    if not value or not isinstance(value, str):
        return None

    # FHIR allows partial dates (YYYY, YYYY-MM); pad them to the first day
    if len(value) == 4:
        value += '-01-01'
    elif len(value) == 7:
        value += '-01'
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=_BERLIN_TZ)   # assume Berlin local time
    return dt.astimezone(_BERLIN_TZ)            # convert any other TZ to Berlin


# =============================================================================
# HYPERLOGLOG IMPLEMENTATION
# =============================================================================

class HyperLogLog:
    """HyperLogLog cardinality estimator."""

    def __init__(self, precision: int = 14):
        if not 4 <= precision <= 16:
            raise ValueError("Precision must be between 4 and 16")

        self.p = precision          # bits used to select which register to update
        self.m = 1 << precision     # total number of registers (2^p)
        self.registers = bytearray(self.m)  # each register holds the max leading-zero rank seen for its bucket

        # alpha: bias-correction constant; exact values for small m, formula for larger m
        if self.m == 16:
            self.alpha = 0.673
        elif self.m == 32:
            self.alpha = 0.697
        elif self.m == 64:
            self.alpha = 0.709
        else:
            self.alpha = 0.7213 / (1 + 1.079 / self.m)

    @staticmethod
    def _hash(value: Any) -> int:
        # Produce a 64-bit integer hash from any value via SHA-256 (first 8 bytes)
        str_repr = str(value).encode('utf-8')
        hash_bytes = hashlib.sha256(str_repr).digest()[:8]
        return int.from_bytes(hash_bytes, 'big')

    @staticmethod
    def _leading_zeros(value: int, max_bits: int = 64) -> int:
        # Count leading zero bits within a max_bits-wide integer
        # Used to compute the "rank" (position of the first 1-bit)
        if value == 0:
            return max_bits
        return max_bits - value.bit_length()

    def add(self, value: Any) -> None:
        h = self._hash(value)
        register_idx = h >> (64 - self.p)              # top p bits → which register to update
        remaining = h & ((1 << (64 - self.p)) - 1)    # remaining bits used for rank computation
        rank = self._leading_zeros(remaining, 64 - self.p) + 1  # rank = leading zeros + 1
        self.registers[register_idx] = max(self.registers[register_idx], rank)  # keep max rank per register

    def count(self) -> int:
        # Core HLL estimate: harmonic mean of 2^(-register) scaled by alpha and m^2
        indicator = sum(2.0 ** (-r) for r in self.registers)
        estimate = self.alpha * self.m * self.m / indicator

        # Small range correction: switch to linear counting when many registers are still empty
        if estimate <= 2.5 * self.m:
            zeros = self.registers.count(0)  # registers that have never been updated
            if zeros > 0:
                estimate = self.m * math.log(self.m / zeros)
        # Large range correction: compensate for 64-bit hash space saturation
        elif estimate > (1 << 32) / 30:
            estimate = -(1 << 64) * math.log(1 - estimate / (1 << 64))

        return int(estimate)

    def merge(self, other: 'HyperLogLog') -> None:
        if self.p != other.p:
            raise ValueError("Cannot merge HyperLogLogs with different precision")
        # Take the element-wise max of both register arrays (equivalent to a union)
        for i in range(self.m):
            self.registers[i] = max(self.registers[i], other.registers[i])


# =============================================================================
# FIELD STATISTICS
# =============================================================================

# Fields that directly identify a patient: Patient.id, Patient.identifier[].value and the patient link of any
# resource (subject / patient reference or identifier). No top values are collected for them, only a note is
# written. Everything else (resource ids, other references, other identifiers) is profiled as usual.
PATIENT_ID_PATH = re.compile(
    r'^(Patient\.id|Patient\.identifier\[\]\.value|[A-Za-z]+\.(subject|patient)\.(reference|identifier\.value))$')
TOP_VALUES_SUPPRESSED = "[nicht erfasst: direkter Patientenbezug]"


@dataclass
class FieldStatistics:
    """Statistics for a single field path."""

    path: str
    resource_count: int = 0           # how many resources contained this field (presence count)
    value_count: int = 0              # total values seen, including duplicates
    types_seen: Counter = field(default_factory=Counter)         # frequency of each Python type (string, integer, etc.)
    exact_values: Optional[Set[str]] = field(default_factory=set)  # distinct values stored exactly (before HLL threshold)
    value_counter: Counter = field(default_factory=Counter)      # frequency of each value string (for top-N output)
    hll: Optional[HyperLogLog] = None      # approximate unique counter, activated after threshold is exceeded
    hll_precision: int = 14
    hll_threshold: int = 10000
    top_n: int = 20
    top_min_count: int = 1
    round_timestamps: bool = False
    max_value_length: int = 200
    fhir_types: Counter = field(default_factory=Counter)  # detected FHIR complex type(s) when field is an object
    suppress_top: bool = False      # direct patient identifier: values are counted but never listed
    _hll_sample: Optional[list] = field(default=None, init=False, repr=False)  # top-N snapshot saved at HLL switch

    # Numeric statistics accumulated via Welford's online algorithm (no list of values stored)
    numeric_count: int = 0
    numeric_min: Optional[float] = None
    numeric_max: Optional[float] = None
    _numeric_mean: float = field(default=0.0, init=False, repr=False)
    _numeric_M2: float = field(default=0.0, init=False, repr=False)

    def add_value(self, value: Any, python_type: str) -> None:
        self.value_count += 1
        self.types_seen[python_type] += 1

        if isinstance(value, (int, float)) and not isinstance(value, bool):
            fv = float(value)
            self.numeric_count += 1
            if self.numeric_min is None or fv < self.numeric_min:
                self.numeric_min = fv
            if self.numeric_max is None or fv > self.numeric_max:
                self.numeric_max = fv
            delta = fv - self._numeric_mean
            self._numeric_mean += delta / self.numeric_count
            self._numeric_M2 += delta * (fv - self._numeric_mean)

        str_value = str(value)
        # Truncate very long values to avoid excessive memory use
        if len(str_value) > self.max_value_length:
            str_value = str_value[:self.max_value_length - 3] + "..."

        if self.hll is not None:
            self.hll.add(str_value)
        else:
            if not self.suppress_top:
                # only while cardinality is below threshold; rounding affects the listed values, not the distinct count
                self.value_counter[round_to_minute(str_value) if self.round_timestamps else str_value] += 1
            assert self.exact_values is not None  # exact_values is cleared only when hll is set
            self.exact_values.add(str_value)
            # Once distinct values exceed the threshold, switch to approximate counting
            if len(self.exact_values) > self.hll_threshold:
                self._switch_to_hll()

    def _switch_to_hll(self) -> None:
        # Migrate all exact values into a HyperLogLog, then free the set
        assert self.exact_values is not None
        self.hll = HyperLogLog(self.hll_precision)
        for val in self.exact_values:
            self.hll.add(val)
        self.exact_values = None
        # Save top-N snapshot as format examples; clear counter (won't be updated further)
        self._hll_sample = top_items(self.value_counter, self.top_n)
        self.value_counter = Counter()

    def mark_resource_presence(self) -> None:
        self.resource_count += 1

    @property
    def unique_count(self) -> int:
        if self.hll is not None:
            return self.hll.count()
        return len(self.exact_values) if self.exact_values is not None else 0

    @property
    def unique_count_approximate(self) -> bool:
        return self.hll is not None

    @property
    def top_values(self) -> List[tuple]:
        if self.suppress_top:
            return []
        # After the HLL switch the sample holds counts from the switch time, which can only be too low: the
        # filter then drops too much, never too little.
        top = (self._hll_sample or []) if self.hll is not None else top_items(self.value_counter, self.top_n)
        return [(v, c) for v, c in top if c >= self.top_min_count]

    @property
    def detected_python_types(self) -> List[str]:
        return [t for t, _ in top_items(self.types_seen, len(self.types_seen))]

    @property
    def has_type_inconsistency(self) -> bool:
        non_null_types = [t for t in self.types_seen if t != 'null']
        return len(non_null_types) > 1

    @property
    def detected_fhir_type(self) -> str:
        """Most frequently detected FHIR complex datatype, or empty string if none."""
        if not self.fhir_types:
            return ''
        return top_items(self.fhir_types, 1)[0][0]

    @property
    def numeric_mean(self) -> Optional[float]:
        return round(self._numeric_mean, 6) if self.numeric_count > 0 else None

    @property
    def numeric_stdev(self) -> Optional[float]:
        if self.numeric_count < 2:
            return None
        return round(math.sqrt(self._numeric_M2 / (self.numeric_count - 1)), 6)


@dataclass
class ResourceTypeStatistics:
    """Statistics for all fields within a resource type."""

    resource_type: str
    total_resources: int = 0
    field_stats: Dict[str, FieldStatistics] = field(default_factory=dict)
    hll_precision: int = 14
    hll_threshold: int = 10000
    top_n: int = 20
    top_min_count: int = 1
    round_timestamps: bool = False
    max_value_length: int = 200

    def get_or_create_field(self, path: str) -> FieldStatistics:
        if path not in self.field_stats:
            self.field_stats[path] = FieldStatistics(
                path=path,
                hll_precision=self.hll_precision,
                hll_threshold=self.hll_threshold,
                top_n=self.top_n,
                top_min_count=self.top_min_count,
                round_timestamps=self.round_timestamps,
                max_value_length=self.max_value_length,
                suppress_top=bool(PATIENT_ID_PATH.match(path))
            )
        return self.field_stats[path]

    def increment_resource_count(self) -> None:
        self.total_resources += 1


# =============================================================================
# RELATIONAL STATISTICS
# =============================================================================

@dataclass
class CardinalityStats:
    """Statistics for cardinality distribution."""
    counts: Any = field(default_factory=lambda: array.array('I'))

    def add(self, count: int) -> None:
        self.counts.append(count)

    @property
    def total_anchors(self) -> int:
        return len(self.counts)

    @property
    def total_resources(self) -> int:
        return sum(self.counts)

    @property
    def min_count(self) -> int:
        return min(self.counts) if self.counts else 0

    @property
    def max_count(self) -> int:
        return max(self.counts) if self.counts else 0

    @property
    def mean_count(self) -> float:
        return statistics.mean(self.counts) if self.counts else 0.0

    @property
    def median_count(self) -> float:
        return statistics.median(self.counts) if self.counts else 0.0

    @property
    def std_dev(self) -> float:
        return statistics.stdev(self.counts) if len(self.counts) > 1 else 0.0

    def percentile(self, p: int) -> float:
        """Calculate a single percentile (0–100)."""
        if not self.counts:
            return 0.0
        sorted_counts = sorted(self.counts)
        idx = int(len(sorted_counts) * p / 100)
        # Clamp index to last valid position (guards against p=100 going out of bounds)
        return sorted_counts[min(idx, len(sorted_counts) - 1)]

    def percentiles(self, *ps: int) -> Dict[int, float]:
        """Calculate multiple percentiles in one sort — use when calling several at once."""
        if not self.counts:
            return {p: 0.0 for p in ps}
        sorted_counts = sorted(self.counts)
        n = len(sorted_counts)
        return {p: sorted_counts[min(int(n * p / 100), n - 1)] for p in ps}

    def to_dict(self) -> Dict[str, Any]:
        pcts = self.percentiles(25, 75, 90, 99)
        return {
            'total_anchors': self.total_anchors,
            'total_resources': self.total_resources,
            'min': self.min_count,
            'max': self.max_count,
            'mean': round(self.mean_count, 2),
            'median': self.median_count,
            'std_dev': round(self.std_dev, 2),
            'p25': pcts[25],
            'p75': pcts[75],
            'p90': pcts[90],
            'p99': pcts[99],
        }


def _histogram_median(hist: Counter) -> float:
    """Median of a {value: frequency} histogram; same result as statistics.median on the expanded data."""
    n = sum(hist.values())
    lo_idx, hi_idx = (n - 1) // 2, n // 2
    lo = hi = None
    seen = 0
    for value in sorted(hist):
        seen += hist[value]
        if lo is None and seen > lo_idx:
            lo = value
        if seen > hi_idx:
            hi = value
            break
    return lo if n % 2 else (lo + hi) / 2


@dataclass
class RelationalAnalyzer:
    """Analyzes relationships between FHIR resources."""

    # All resource IDs seen; used for deduplication and reference integrity checks
    known_ids: Dict[str, Set[str]] = field(default_factory=lambda: defaultdict(set))
    # Types whose IDs land in known_ids (dedup_types | integrity_types). References to any other
    # type cannot be checked and are reported as 'unchecked', not as orphans.
    tracked_types: Set[str] = field(default_factory=set)
    round_timestamps: bool = False   # earliest/latest in the temporal analysis to the minute

    # Reference integrity: pre-aggregated during traversal
    # key = "SourceType.ref_path -> target_type"
    _ref_totals: Dict[str, int] = field(default_factory=lambda: defaultdict(int))
    _ref_unknown_type: Dict[str, int] = field(default_factory=lambda: defaultdict(int))
    _ref_targets: Dict[str, Counter] = field(default_factory=lambda: defaultdict(Counter))
    _ref_examples: Dict[str, list] = field(default_factory=lambda: defaultdict(list))
    _total_ref_count: int = field(default=0)

    # Cardinality: live counters (per patient/encounter during processing, flushed after each patient)
    cardinality_by_patient: Dict[str, Dict[str, int]] = field(default_factory=lambda: defaultdict(Counter))
    cardinality_by_encounter: Dict[str, Dict[str, int]] = field(default_factory=lambda: defaultdict(Counter))
    # Pre-built CardinalityStats (populated by flush_patient_cardinality after each patient bundle)
    _cardinality_stats: Dict[str, Dict[str, 'CardinalityStats']] = field(
        default_factory=lambda: defaultdict(dict)
    )
    # Reverse mapping for efficient per-patient encounter flushing
    patient_to_encounters: Dict[str, Set[str]] = field(default_factory=lambda: defaultdict(set))

    # Encounters per patient: one entry per flushed patient (len of patient_to_encounters at flush)
    _encounters_per_patient: 'CardinalityStats' = field(default_factory=lambda: CardinalityStats())

    # Temporal tracking: incremental per-patient and per-type
    # _temporal_by_type:    {resource_type: [min_date, max_date, count]}
    # _temporal_by_patient: {patient_id:    [min_date, max_date]}
    _temporal_by_type: Dict[str, list] = field(default_factory=lambda: defaultdict(lambda: [None, None, 0]))
    _temporal_by_patient: Dict[str, list] = field(default_factory=lambda: defaultdict(lambda: [None, None]))
    _temporal_count: int = field(default=0)
    # Resources per calendar year {resource_type: Counter({year: n})} — appended to 06 as year_counts_by_type
    _temporal_years: Dict[str, Counter] = field(default_factory=lambda: defaultdict(Counter))

    # Maximum nesting depth per resource, as a histogram {resource_type: Counter({depth: n_resources})}.
    # Depth is capped at 50, so this stays tiny regardless of resource count and still gives an exact median.
    max_depths: Dict[str, Counter] = field(default_factory=lambda: defaultdict(Counter))
    # Array sizes as running aggregates {key: [count, min, max, total]} — constant memory per resource type
    array_sizes: Dict[str, list] = field(default_factory=lambda: defaultdict(lambda: [0, None, None, 0]))

    def add_array_size(self, key: str, size: int) -> None:
        slot = self.array_sizes[key]
        slot[0] += 1
        if slot[1] is None or size < slot[1]:
            slot[1] = size
        if slot[2] is None or size > slot[2]:
            slot[2] = size
        slot[3] += size

    # Counts for patient/encounter linkage quality metrics
    resources_with_patient_ref: Dict[str, int] = field(default_factory=Counter)
    resources_without_patient_ref: Dict[str, int] = field(default_factory=Counter)
    resources_with_encounter_ref: Dict[str, int] = field(default_factory=Counter)

    def add_reference(self, source_type: str, source_id: str, ref_path: str,
                      target_type: Optional[str], target_id: Optional[str],
                      raw_reference: str) -> None:
        """Accumulate a reference for integrity analysis."""
        self._total_ref_count += 1
        key = f"{source_type}.{ref_path} -> {target_type or 'unknown'}"
        self._ref_totals[key] += 1
        if target_type is None:
            self._ref_unknown_type[key] += 1
        elif target_type in self.tracked_types:
            # Untracked targets are reported as 'unchecked' — storing their IDs would only cost RAM
            self._ref_targets[key][target_id] += 1
            examples = self._ref_examples[key]
            if len(examples) < 3:
                examples.append((f"{source_type}/{source_id}", raw_reference, target_id))

    def extract_temporal(self, resource: Dict[str, Any]) -> None:
        """Accumulate temporal data incrementally."""
        resource_type = resource.get('resourceType', 'Unknown')

        patient_id = None
        subject = resource.get('subject', {})
        if isinstance(subject, dict) and subject.get('reference'):
            t, i = parse_fhir_reference(subject['reference'])
            if t == 'Patient':
                patient_id = i

        effective_date = None
        for date_field in ['effectiveDateTime', 'issued', 'authoredOn', 'recordedDate', 'date']:
            if date_field in resource:
                effective_date = parse_fhir_datetime(resource[date_field])
                if effective_date:
                    break

        period = resource.get('period', {}) or resource.get('effectivePeriod', {})
        period_start = None
        if isinstance(period, dict):
            period_start = parse_fhir_datetime(period.get('start'))

        effective = effective_date or period_start
        if not effective:
            return

        self._temporal_count += 1

        type_slot = self._temporal_by_type[resource_type]
        if type_slot[0] is None or effective < type_slot[0]:
            type_slot[0] = effective
        if type_slot[1] is None or effective > type_slot[1]:
            type_slot[1] = effective
        type_slot[2] += 1
        self._temporal_years[resource_type][effective.year] += 1

        if patient_id:
            pat_slot = self._temporal_by_patient[patient_id]
            if pat_slot[0] is None or effective < pat_slot[0]:
                pat_slot[0] = effective
            if pat_slot[1] is None or effective > pat_slot[1]:
                pat_slot[1] = effective


    def _get_or_create_cardinality_stats(self, resource_type: str, anchor_type: str) -> 'CardinalityStats':
        anchor_stats = self._cardinality_stats[resource_type]
        if anchor_type not in anchor_stats:
            anchor_stats[anchor_type] = CardinalityStats()
        return anchor_stats[anchor_type]

    def compute_cardinality_stats(self) -> Dict[str, Dict[str, 'CardinalityStats']]:
        """Compute cardinality statistics per resource type per anchor."""
        # Primary: pre-built stats from per-patient flushes (nearly complete after full run)
        results: Dict[str, Dict[str, CardinalityStats]] = {
            rt: dict(anchors) for rt, anchors in self._cardinality_stats.items()
        }

        # Fallback: flush any remaining data (e.g. last patient in a --limit run)
        for resource_type, patient_counts in self.cardinality_by_patient.items():
            if patient_counts:
                anchor = results.setdefault(resource_type, {})
                stats = anchor.setdefault('per_patient', CardinalityStats())
                for count in patient_counts.values():
                    stats.add(count)

        for resource_type, encounter_counts in self.cardinality_by_encounter.items():
            if encounter_counts:
                anchor = results.setdefault(resource_type, {})
                stats = anchor.setdefault('per_encounter', CardinalityStats())
                for count in encounter_counts.values():
                    stats.add(count)

        # Encounters per Patient (from per-patient flushes plus unflushed leftovers;
        # overrides Encounter per_patient)
        enc_per_pat = CardinalityStats(array.array('I', self._encounters_per_patient.counts))
        for enc_ids in self.patient_to_encounters.values():
            if enc_ids:
                enc_per_pat.add(len(enc_ids))
        if enc_per_pat.counts:
            results.setdefault('Encounter', {})['per_patient'] = enc_per_pat

        return results

    def compute_reference_integrity(self) -> Dict[str, Any]:
        """Compute reference integrity statistics from pre-aggregated counters."""
        orphan_refs = []
        refs_by_type = {}

        for key, total in self._ref_totals.items():
            unknown = self._ref_unknown_type.get(key, 0)
            valid = 0
            orphan = 0
            target_type = key.rsplit(' -> ', 1)[-1] if ' -> ' in key else 'unknown'

            unchecked = 0
            if target_type != 'unknown' and target_type not in self.tracked_types:
                unchecked = total - unknown
            elif target_type != 'unknown':
                known = self.known_ids.get(target_type, set())
                for tid, count in self._ref_targets.get(key, {}).items():
                    if tid and tid in known:
                        valid += count
                    else:
                        orphan += count

            if orphan > 0 and len(orphan_refs) < 100:
                path_part = key.split('.', 1)[1].rsplit(' -> ', 1)[0] if '.' in key else key
                for src, raw, _ in self._ref_examples.get(key, [])[:3]:
                    if len(orphan_refs) < 100:
                        orphan_refs.append({'source': src, 'path': path_part, 'target': raw})

            refs_by_type[key] = {'total': total, 'valid': valid, 'orphan': orphan, 'unknown_type': unknown,
                                 'unchecked': unchecked}  # 'unchecked' added in output format 2

        return {
            'total_references': self._total_ref_count,
            'references_by_path': refs_by_type,
            'orphan_examples': orphan_refs[:20]
        }

    def _minute(self, d: datetime) -> datetime:
        return d.replace(second=0, microsecond=0) if self.round_timestamps else d

    def compute_temporal_stats(self) -> Dict[str, Any]:
        """Compute temporal statistics from pre-aggregated per-patient and per-type data."""
        patient_spans = []
        for min_d, max_d in self._temporal_by_patient.values():
            if min_d and max_d:
                patient_spans.append((max_d - min_d).days)

        type_ranges = {}
        for rt, slot in self._temporal_by_type.items():
            min_d, max_d, cnt = slot
            if min_d and max_d and cnt > 0:
                type_ranges[rt] = {
                    'count': cnt,
                    'earliest': self._minute(min_d).isoformat(),
                    'latest': self._minute(max_d).isoformat()
                }

        return {
            'resources_with_dates': self._temporal_count,
            'patients_with_date_data': len(self._temporal_by_patient),
            'patient_record_span_days': {
                'min': min(patient_spans) if patient_spans else 0,
                'max': max(patient_spans) if patient_spans else 0,
                'mean': round(statistics.mean(patient_spans), 1) if patient_spans else 0,
                'median': statistics.median(patient_spans) if patient_spans else 0
            },
            'date_ranges_by_type': type_ranges,
            # Added in output format 2 — older runs lack this key
            'year_counts_by_type': {
                rt: dict(sorted(years.items())) for rt, years in sorted(self._temporal_years.items())
            }
        }

    def compute_structural_stats(self) -> Dict[str, Any]:
        """Compute structural depth statistics."""
        depth_stats = {}
        for rt, hist in self.max_depths.items():
            n = sum(hist.values())
            if n:
                depth_stats[rt] = {
                    'min_depth': min(hist),
                    'max_depth': max(hist),
                    'mean_depth': round(sum(d * c for d, c in hist.items()) / n, 2),
                    'median_depth': _histogram_median(hist)
                }

        array_stats = {}
        for key, (count, min_size, max_size, total) in self.array_sizes.items():
            if count:
                array_stats[key] = {
                    'count': count,
                    'min_size': min_size,
                    'max_size': max_size,
                    'mean_size': round(total / count, 2),
                    'total_elements': total
                }

        return {
            'depth_by_type': depth_stats,
            'array_statistics': array_stats
        }

    def compute_data_quality_scores(self) -> Dict[str, Any]:
        """Compute data quality metrics."""
        quality_by_type = {}

        all_types = set(self.resources_with_patient_ref.keys()) | set(self.resources_without_patient_ref.keys())

        for rt in all_types:
            with_patient = self.resources_with_patient_ref.get(rt, 0)
            without_patient = self.resources_without_patient_ref.get(rt, 0)
            with_encounter = self.resources_with_encounter_ref.get(rt, 0)
            total = with_patient + without_patient

            if total > 0:
                quality_by_type[rt] = {
                    'total_resources': total,
                    'with_patient_reference': with_patient,
                    'without_patient_reference': without_patient,
                    'patient_linkage_rate': round(with_patient / total, 4),
                    'with_encounter_reference': with_encounter,
                    'encounter_linkage_rate': round(with_encounter / total, 4) if total > 0 else 0
                }

        return quality_by_type


# =============================================================================
# SERVER CONNECTION
# =============================================================================

class ClientCredentialsAuth(requests.auth.AuthBase):
    """OAuth2 client credentials: fetches a Bearer token and renews it shortly before it expires.

    One instance is shared by all worker sessions, so long runs outlive the token lifetime.
    """

    def __init__(self, token_url: str, client_id: str, client_secret: str, verify_ssl: bool = True):
        self.token_url = token_url
        self.client_id = client_id
        self.client_secret = client_secret
        self.verify_ssl = verify_ssl
        self._token: Optional[str] = None
        self._expires_at = 0.0
        self._lock = threading.Lock()

    def _get_token(self) -> str:
        with self._lock:
            if self._token is None or time.time() >= self._expires_at:
                # HTTP Basic is the form every OAuth2 server must accept; some only take the body form
                resp = requests.post(self.token_url, data={'grant_type': 'client_credentials'},
                                     auth=(self.client_id, self.client_secret),
                                     timeout=30, verify=self.verify_ssl)
                if resp.status_code in (400, 401):
                    resp = requests.post(self.token_url,
                                         data={'grant_type': 'client_credentials',
                                               'client_id': self.client_id,
                                               'client_secret': self.client_secret},
                                         timeout=30, verify=self.verify_ssl)
                if resp.status_code != 200:
                    raise RuntimeError(f"token request failed: HTTP {resp.status_code} {resp.text[:200]}")
                data = resp.json()
                self._token = data['access_token']
                # renew 60 s early, but never more than half the lifetime early
                lifetime = float(data.get('expires_in', 300))
                self._expires_at = time.time() + lifetime - min(60.0, lifetime / 2)
            return self._token

    def __call__(self, request):
        request.headers['Authorization'] = f'Bearer {self._get_token()}'
        return request


def make_session(
        auth_token: Optional[str] = None,
        auth_user: Optional[str] = None,
        auth_password: Optional[str] = None,
        verify_ssl: bool = True,
        client_auth: Optional[ClientCredentialsAuth] = None,
) -> requests.Session:
    """Create an HTTP session with FHIR JSON headers and optional auth."""
    session = requests.Session()
    session.headers['Accept'] = 'application/fhir+json'
    session.headers['Content-Type'] = 'application/fhir+json'
    if client_auth:
        session.auth = client_auth
    elif auth_token:
        session.headers['Authorization'] = f'Bearer {auth_token}'
    elif auth_user and auth_password:     # never both: session.auth would replace the Bearer header
        session.auth = (auth_user, auth_password)
    session.verify = verify_ssl
    if not verify_ssl:
        import urllib3
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    return session


def check_server(session: requests.Session, base_url: str, verbose: bool = True) -> bool:
    """Verify the server is reachable and speaks FHIR R4. Returns False on failure."""
    if verbose:
        print(f"Checking server: {base_url}/metadata")
    try:
        resp = session.get(f"{base_url}/metadata", timeout=15)
        resp.raise_for_status()
        cap = resp.json()
        fhir_version = cap.get('fhirVersion', 'unknown')
        if not fhir_version.startswith('4.'):
            print(f"  Warning: server reports FHIR {fhir_version}, expected R4 (4.x)")
        if verbose:
            sw = cap.get('software', {})
            print(f"  OK — {sw.get('name', 'Unknown')} {sw.get('version', '')} "
                  f"(FHIR {fhir_version})")
        return True
    except requests.exceptions.ConnectionError:
        print(f"  Error: cannot reach {base_url} — is the server running?")
    except requests.exceptions.Timeout:
        print(f"  Error: server timed out on /metadata")
    except requests.exceptions.HTTPError as e:
        print(f"  Error: server returned HTTP {e.response.status_code} for /metadata")
    except Exception as e:
        print(f"  Error: {e}")
    return False


_RETRYABLE_STATUS = {429, 500, 502, 503, 504}
# Network-level failures worth retrying (slow pages on large patients, dropped connections)
_RETRYABLE_EXCEPTIONS = (
    requests.exceptions.Timeout,
    requests.exceptions.ConnectionError,
    requests.exceptions.ChunkedEncodingError,
)


def _get_with_retry(
        session: requests.Session,
        url: str,
        max_retries: int = 3,
        timeout: int = 120
) -> requests.Response:
    """GET with exponential backoff for transient errors (429, 5xx, timeouts, dropped connections)."""
    for attempt in range(max_retries + 1):
        try:
            response = session.get(url, timeout=timeout)
        except _RETRYABLE_EXCEPTIONS as e:
            if attempt == max_retries:
                raise
            wait = 2 ** attempt
            print(f"  [retry {attempt + 1}/{max_retries}] {type(e).__name__} — "
                  f"waiting {wait}s before retrying...")
            time.sleep(wait)
            continue
        if response.status_code not in _RETRYABLE_STATUS:
            response.raise_for_status()
            return response
        if attempt == max_retries:
            response.raise_for_status()
        try:
            wait = float(response.headers.get('Retry-After', 2 ** attempt))
        except ValueError:  # Retry-After may also be an HTTP date
            wait = 2 ** attempt
        print(f"  [retry {attempt + 1}/{max_retries}] HTTP {response.status_code} — "
              f"waiting {wait:.0f}s before retrying...")
        time.sleep(wait)
    raise RuntimeError("unreachable")


def _follow_pages(
        session: requests.Session,
        url: str,
        max_retries: int = 3,
        timeout: int = 120
) -> Generator[Dict, None, None]:
    """Fetch a paginated FHIR Bundle sequence, yielding one Bundle per page."""
    while url:
        response = _get_with_retry(session, url, max_retries=max_retries, timeout=timeout)
        bundle = _json_loads(response.content)
        yield bundle
        url = next(
            (link['url'] for link in bundle.get('link', []) if link.get('relation') == 'next'),
            None
        )


def fetch_patient_count(session: requests.Session, base_url: str) -> Optional[int]:
    """Return the total number of patients on the server, or None if unavailable."""
    try:
        resp = session.get(f"{base_url}/Patient?_summary=count", timeout=30)
        resp.raise_for_status()
        return resp.json().get('total')
    except Exception:
        return None


def fetch_patient_ids(
        session: requests.Session,
        base_url: str,
        page_size: int = 100,
        max_retries: int = 3,
        timeout: int = 120
) -> Generator[str, None, None]:
    """Stream patient IDs from GET /Patient, following pagination."""
    url = f"{base_url}/Patient?_count={page_size}&_elements=id"
    for bundle in _follow_pages(session, url, max_retries=max_retries, timeout=timeout):
        for entry in bundle.get('entry', []):
            pid = entry.get('resource', {}).get('id')
            if pid:
                yield pid


def fetch_patient_resources(
        session: requests.Session,
        base_url: str,
        patient_id: str,
        page_size: int = 100,
        max_retries: int = 3,
        timeout: int = 120
) -> List[Dict]:
    """Fetch all resources for a patient via $everything, following pagination.

    Raises on failure instead of returning a partial bundle: profiling only the first
    pages of a patient would silently skew the per-patient statistics.
    """
    url = f"{base_url}/Patient/{patient_id}/$everything?_count={page_size}"
    resources: List[Dict] = []
    for bundle in _follow_pages(session, url, max_retries=max_retries, timeout=timeout):
        for entry in bundle.get('entry', []):
            resource = entry.get('resource')
            if resource and isinstance(resource, dict):
                resources.append(resource)
    return resources


_thread_local = threading.local()


def _fetch_patient_bundle(
        auth_token: Optional[str],
        auth_user: Optional[str],
        auth_password: Optional[str],
        client_auth: Optional[ClientCredentialsAuth],
        verify_ssl: bool,
        base_url: str,
        patient_id: str,
        page_size: int,
        max_retries: int,
        request_delay: float,
        timeout: int,
) -> Tuple[str, List[Dict]]:
    """Fetch all resources for one patient. Worker function for the prefetch thread pool.

    Each worker thread reuses its own session (thread-local) to avoid the overhead of
    creating a new connection pool for every patient while keeping threads independent.
    """
    if not hasattr(_thread_local, 'session'):
        _thread_local.session = make_session(auth_token, auth_user, auth_password, verify_ssl, client_auth)
    resources = fetch_patient_resources(
        _thread_local.session, base_url, patient_id, page_size, max_retries, timeout
    )
    if request_delay > 0:
        time.sleep(request_delay)
    return patient_id, resources


# =============================================================================
# PATH TRAVERSAL
# =============================================================================

def traverse_resource(
        resource: Dict[str, Any],
        inline_extensions: bool = True,
        max_depth: int = 50
) -> Generator[Tuple[str, Any, str, bool, int], None, None]:
    """Recursively traverse a FHIR resource, yielding (path, value, type, is_first, depth)."""
    resource_type = resource.get('resourceType', 'Unknown')
    # Tracks every path seen in this resource; used to emit is_first=True only on first encounter
    paths_in_resource: Set[str] = set()

    def _traverse(obj: Any, current_path: str, depth: int = 0):
        if depth > max_depth:
            return

        if isinstance(obj, dict):
            # Yield the object itself before recursing into its fields
            yield (current_path, obj, 'object', current_path not in paths_in_resource, depth)
            paths_in_resource.add(current_path)

            if inline_extensions and 'extension' in obj:
                # Flatten extensions: use their URL as part of the path instead of a numeric index
                for ext in obj.get('extension', []):
                    if isinstance(ext, dict) and 'url' in ext:
                        url = ext['url']
                        ext_path = f"{current_path}.extension[{url}]" if current_path else f"extension[{url}]"

                        for key, value in ext.items():
                            if key != 'url':
                                child_path = f"{ext_path}.{key}"
                                yield from _traverse(value, child_path, depth + 1)

            for key, value in obj.items():
                if inline_extensions and key == 'extension':
                    continue  # already handled above
                child_path = f"{current_path}.{key}" if current_path else key
                yield from _traverse(value, child_path, depth + 1)

        elif isinstance(obj, list):
            # All array items share the same path with a '[]' suffix (type-agnostic)
            array_path = current_path + '[]'
            yield (array_path, obj, 'array', array_path not in paths_in_resource, depth)
            paths_in_resource.add(array_path)

            for item in obj:
                yield from _traverse(item, array_path, depth + 1)

        else:
            # Scalar value (string, number, boolean, null)
            is_first = current_path not in paths_in_resource  # True only on first occurrence in this resource
            paths_in_resource.add(current_path)
            yield (current_path, obj, get_python_type(obj), is_first, depth)

    yield from _traverse(resource, resource_type)


# =============================================================================
# AGGREGATOR
# =============================================================================

class Aggregator:
    """Main aggregation engine."""

    def __init__(self, config: ProfilerConfig, errors: Optional[ErrorLog] = None):
        self.config = config
        # {resource_type: {group: statistics}}; unsplit types have the single group ''
        self.groups: Dict[str, Dict[str, ResourceTypeStatistics]] = {}
        self.multi_group: Counter = Counter()   # resources with several groups (counted in the first)
        self.files_processed: int = 0
        self.total_resources: int = 0
        self.errors: ErrorLog = errors if errors is not None else ErrorLog()
        self.relational = RelationalAnalyzer(tracked_types=config.dedup_types | config.integrity_types,
                                           round_timestamps=config.round_timestamps)
        # known_ids (inside relational) is reused for dedup — no separate seen_resource_ids needed
        self.dedup_counts: Counter = Counter()  # per-type count of skipped duplicates
        self.structure = StructureStats(track_links=config.analyze_relations)

    def _new_stats(self, resource_type: str) -> ResourceTypeStatistics:
        return ResourceTypeStatistics(
            resource_type=resource_type,
            hll_precision=self.config.hll_precision,
            hll_threshold=self.config.hll_threshold,
            top_n=self.config.top_values_limit,
            top_min_count=self.config.top_min_count,
            round_timestamps=self.config.round_timestamps,
            max_value_length=self.config.max_value_length
        )

    def _group_of(self, resource: Dict[str, Any], resource_type: str) -> str:
        """Group the resource is counted in; '' for resource types that are not split."""
        split_field = SPLIT_FIELDS.get(resource_type) if self.config.split else None
        if not split_field:
            return ''
        keys = group_keys(resource, split_field)
        if len(keys) > 1:
            self.multi_group[resource_type] += 1
        return assign_group(self.groups.get(resource_type, {}), keys[0], self.config.max_groups)

    def _get_or_create_resource_type(self, resource_type: str, group: str = '') -> ResourceTypeStatistics:
        type_groups = self.groups.setdefault(resource_type, {})
        if group not in type_groups:
            type_groups[group] = self._new_stats(resource_type)
        return type_groups[group]

    def process_resource(self, resource: Dict[str, Any]) -> None:
        resource_type = resource.get('resourceType')

        if not resource_type:
            self.errors.append("Resource without resourceType encountered")
            return

        if resource_type in self.config.skip_types:
            return

        resource_id = resource.get('id')
        if resource_id:
            if resource_type in self.config.dedup_types:
                # Shared resource: check for duplicates across patient bundles
                rt_ids = self.relational.known_ids[resource_type]
                if resource_id in rt_ids:
                    self.dedup_counts[resource_type] += 1
                    return
                rt_ids.add(resource_id)
            elif resource_type in self.config.integrity_types:
                # Reference target: track ID for integrity checks, no dedup needed
                self.relational.known_ids[resource_type].add(resource_id)
            # All other types (Observation, Condition, etc.): no ID tracking

        group = self._group_of(resource, resource_type)
        type_stats = self._get_or_create_resource_type(resource_type, group)
        type_stats.increment_resource_count()
        # Relational counters (cardinality, linkage) per type and, for split types, per group as well
        rel_keys = (resource_type,) if not group else (resource_type, f"{resource_type}{GROUP_SEP}{group}")
        self.total_resources += 1

        paths_seen_in_resource: Set[str] = set()
        analyze = self.config.analyze_relations
        local_patient_ref: Optional[str] = None
        local_encounter_ref: Optional[str] = None
        resource_max_depth: int = 0
        rt_prefix_len = len(resource_type) + 1
        fhir_type_sample_size = self.config.fhir_type_sample_size

        for path, value, python_type, is_first_in_resource, depth in traverse_resource(
                resource,
                inline_extensions=self.config.inline_extensions
        ):
            # ── field-level profiling ─────────────────────────────────────────
            field_stats = type_stats.get_or_create_field(path)

            if is_first_in_resource and path not in paths_seen_in_resource:
                field_stats.mark_resource_presence()
                paths_seen_in_resource.add(path)

            if python_type not in ('array', 'object'):
                field_stats.add_value(value, python_type)
                # Type detection is regex-heavy: every value up to N, then every 100th (see ProfilerConfig)
                vc = field_stats.value_count
                if vc <= fhir_type_sample_size or vc % 100 == 0:
                    field_name = path.rstrip('[]').rsplit('.', 1)[-1]
                    field_stats.fhir_types[detect_fhir_type(value, field_name)] += \
                        1 if vc <= fhir_type_sample_size else 100   # stands for 100 values
            elif python_type == 'object':
                field_stats.types_seen[python_type] += 1
                field_stats.value_count += 1
                vc = field_stats.value_count
                if vc <= fhir_type_sample_size or vc % 100 == 0:
                    field_name = path.rstrip('[]').rsplit('.', 1)[-1]
                    field_stats.fhir_types[detect_fhir_type(value, field_name)] += \
                        1 if vc <= fhir_type_sample_size else 100   # stands for 100 values
            else:  # array
                # The list itself is not a value: value_count counts items only (format 3; format 1-2 counted it too)
                field_stats.types_seen[python_type] += 1

            if not analyze:
                continue

            # ── relational analysis (merged — no second/third traversal) ──────
            resource_max_depth = max(resource_max_depth, depth)

            if python_type == 'array':
                self.relational.add_array_size(f"{resource_type}_arrays", len(value))

            elif python_type == 'object' and 'reference' in value:
                ref_value = value['reference']
                target_type, target_id = parse_fhir_reference(ref_value)
                ref_path = path[rt_prefix_len:] if len(path) > rt_prefix_len else ''
                self.relational.add_reference(
                    source_type=resource_type,
                    source_id=resource_id or 'unknown',
                    ref_path=ref_path,
                    target_type=target_type,
                    target_id=target_id,
                    raw_reference=ref_value
                )
                if target_type == 'Patient':
                    local_patient_ref = target_id
                elif target_type == 'Encounter':
                    local_encounter_ref = target_id

        # ── post-traversal relational updates ─────────────────────────────────
        if analyze:
            self.relational.extract_temporal(resource)
            self.relational.max_depths[resource_type][resource_max_depth] += 1

            for key in rel_keys:
                if local_patient_ref:
                    self.relational.cardinality_by_patient[key][local_patient_ref] += 1
                    self.relational.resources_with_patient_ref[key] += 1
                else:
                    self.relational.resources_without_patient_ref[key] += 1

                if local_encounter_ref:
                    self.relational.cardinality_by_encounter[key][local_encounter_ref] += 1
                    self.relational.resources_with_encounter_ref[key] += 1

            if resource_type == 'Encounter' and local_patient_ref and resource_id:
                self.relational.patient_to_encounters[local_patient_ref].add(resource_id)

        self.structure.observe(resource, resource_type, resource_id, local_patient_ref, local_encounter_ref)

    def flush_patient_cardinality(self, patient_id: str) -> None:
        """Move a completed patient's cardinality counts into compact CardinalityStats arrays."""
        rel = self.relational

        for rt in list(rel.cardinality_by_patient.keys()):
            count = rel.cardinality_by_patient[rt].pop(patient_id, None)
            if count is not None:
                rel._get_or_create_cardinality_stats(rt, 'per_patient').add(count)
            if not rel.cardinality_by_patient[rt]:
                del rel.cardinality_by_patient[rt]

        enc_ids = rel.patient_to_encounters.pop(patient_id, set())
        self.structure.flush_patient(patient_id, enc_ids)
        if enc_ids:
            rel._encounters_per_patient.add(len(enc_ids))
        for enc_id in enc_ids:
            for rt in list(rel.cardinality_by_encounter.keys()):
                count = rel.cardinality_by_encounter[rt].pop(enc_id, None)
                if count is not None:
                    rel._get_or_create_cardinality_stats(rt, 'per_encounter').add(count)
        for rt in list(rel.cardinality_by_encounter.keys()):
            if not rel.cardinality_by_encounter[rt]:
                del rel.cardinality_by_encounter[rt]

    def process_resources(self, resources: List[Dict[str, Any]]) -> None:
        for resource in resources:
            try:
                self.process_resource(resource)
            except Exception as e:
                resource_type = resource.get('resourceType', 'Unknown')
                resource_id = resource.get('id', 'no-id')
                self.errors.append(f"Error processing {resource_type}/{resource_id}: {e}")

    def mark_file_processed(self) -> None:
        self.files_processed += 1

    def get_summary(self) -> Dict[str, Any]:
        return {
            'files_processed': self.files_processed,
            'total_resources': self.total_resources,
            'resource_types': list(self.groups.keys()),
            'resource_type_counts': {
                rt: sum(s.total_resources for s in groups.values())
                for rt, groups in self.groups.items()
            },
            'error_count': len(self.errors)
        }

    def get_results(self) -> Dict[str, ResourceTypeStatistics]:
        """Statistics per resource type: the merge of its groups."""
        results = {}
        for rt, groups in self.groups.items():
            if list(groups) == ['']:
                results[rt] = groups['']
            else:
                merged = self._new_stats(rt)
                for stats in groups.values():
                    merge_type_stats(merged, stats)
                results[rt] = merged
        return results

    def get_group_results(self) -> Dict[str, Dict[str, ResourceTypeStatistics]]:
        """Statistics per group, only for resource types that are split."""
        return {rt: groups for rt, groups in self.groups.items() if list(groups) != ['']}

    def get_relational_results(self) -> RelationalAnalyzer:
        return self.relational

    def get_dedup_counts(self) -> Counter:
        return self.dedup_counts


# =============================================================================
# EXPORT FUNCTIONS
# =============================================================================

def format_top_values(top_values: List[tuple], as_json: bool = True) -> str:
    if not top_values:
        return ""
    if as_json:
        return json.dumps(top_values, ensure_ascii=False)
    return "; ".join(f"{val} ({count})" for val, count in top_values)


def export_resource_type_csv(
        resource_type: str,
        stats: ResourceTypeStatistics,
        output_dir: Path,
        groups: Optional[Dict[str, ResourceTypeStatistics]] = None
) -> Path:
    """Export field statistics for a single resource type, or with `groups` one row block per group
    into <Type>_by_<field>_fields.csv (first column: group)."""
    safe_name = "".join(c if c.isalnum() or c in '-_' else '_' for c in resource_type)
    suffix = f"_by_{SPLIT_FIELDS[resource_type]}" if groups else ""
    output_file = output_dir / f"{safe_name}{suffix}_fields.csv"
    blocks = sorted(groups.items()) if groups else [(None, stats)]

    columns = ([] if not groups else ['group']) + [
        'field_path', 'resources_with_field', 'total_resources',
        'presence_rate', 'missing_rate', 'value_count', 'unique_count',
        'unique_count_approximate', 'detected_python_types', 'detected_fhir_type',
        'type_inconsistency',
        'numeric_count', 'numeric_min', 'numeric_max', 'numeric_mean', 'numeric_stdev',
        'top_values'
    ]

    with open(output_file, 'w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=columns)
        writer.writeheader()

        for group, stats in blocks:
            for path, field_stats in sorted(stats.field_stats.items()):
                presence_rate = field_stats.resource_count / stats.total_resources if stats.total_resources > 0 else 0

                writer.writerow({
                    **({} if group is None else {'group': group}),
                    'field_path': path,
                    'resources_with_field': field_stats.resource_count,
                    'total_resources': stats.total_resources,
                    'presence_rate': f"{presence_rate:.2f}",
                    'missing_rate': f"{1 - presence_rate:.2f}",
                    'value_count': field_stats.value_count,
                    'unique_count': field_stats.unique_count,
                    'unique_count_approximate': field_stats.unique_count_approximate,
                    'detected_python_types': ', '.join(field_stats.detected_python_types),
                    'detected_fhir_type': field_stats.detected_fhir_type,
                    'type_inconsistency': field_stats.has_type_inconsistency,
                    'numeric_count': field_stats.numeric_count or '',
                    'numeric_min': field_stats.numeric_min if field_stats.numeric_min is not None else '',
                    'numeric_max': field_stats.numeric_max if field_stats.numeric_max is not None else '',
                    'numeric_mean': field_stats.numeric_mean if field_stats.numeric_mean is not None else '',
                    'numeric_stdev': field_stats.numeric_stdev if field_stats.numeric_stdev is not None else '',
                    'top_values': TOP_VALUES_SUPPRESSED if field_stats.suppress_top else format_top_values(field_stats.top_values)
                })

    return output_file


def export_cardinality_csv(
        cardinality_stats: Dict[str, Dict[str, CardinalityStats]],
        relational: 'RelationalAnalyzer',
        output_dir: Path,
        by_group: bool = False
) -> Path:
    """Export cardinality analysis with patient/encounter coverage (per type, or per group with by_group)."""
    output_file = output_dir / ("03_cardinality_by_group.csv" if by_group else "03_cardinality.csv")

    # Pre-compute totals for coverage ratios
    total_patients = len(relational.known_ids.get('Patient', set()))
    total_encounters = len(relational.known_ids.get('Encounter', set()))

    columns = [
        'resource_type', *(['group'] if by_group else []), 'anchor_type',
        # How many unique anchors (patients or encounters) have ≥1 resource of this type
        'anchors_with_resource', 'total_anchors_in_dataset', 'coverage_rate',
        # Distribution of resource counts per anchor
        'total_resources', 'min', 'max', 'mean', 'median', 'std_dev',
        'p25', 'p75', 'p90', 'p99'
    ]

    with open(output_file, 'w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=columns)
        writer.writeheader()

        for key in sorted(k for k in cardinality_stats if (GROUP_SEP in k) == by_group):
            resource_type, _, group = key.partition(GROUP_SEP)
            anchors = cardinality_stats[key]
            for anchor_type in sorted(anchors.keys()):
                stats = anchors[anchor_type]

                # anchors_with_resource = unique patients/encounters that have ≥1 resource
                # stats.total_anchors counts only those with at least one (built from cardinality dicts)
                anchors_with_resource = stats.total_anchors
                if anchor_type == 'per_patient':
                    total_in_dataset = total_patients
                elif anchor_type == 'per_encounter':
                    total_in_dataset = total_encounters
                else:
                    total_in_dataset = anchors_with_resource  # unknown anchor type

                coverage_rate = (
                    anchors_with_resource / total_in_dataset
                    if total_in_dataset > 0 else 0.0
                )

                # Compute all percentiles in one sort pass
                pcts = stats.percentiles(25, 75, 90, 99)

                # Build the row explicitly — avoids any key collision from to_dict()
                # coverage_rate is formatted as a fixed 4-decimal string so spreadsheets
                # with European locale don't misread e.g. "0.377" as the integer 377
                writer.writerow({
                    'resource_type': resource_type,
                    **({'group': group} if by_group else {}),
                    'anchor_type': anchor_type,
                    'anchors_with_resource': anchors_with_resource,
                    'total_anchors_in_dataset': total_in_dataset,
                    'coverage_rate': f"{coverage_rate:.4f}",
                    'total_resources': stats.total_resources,
                    'min': stats.min_count,
                    'max': stats.max_count,
                    'mean': round(stats.mean_count, 2),
                    'median': stats.median_count,
                    'std_dev': round(stats.std_dev, 2),
                    'p25': pcts[25],
                    'p75': pcts[75],
                    'p90': pcts[90],
                    'p99': pcts[99],
                })

    return output_file


def export_data_quality_csv(
        quality_stats: Dict[str, Any],
        output_dir: Path,
        by_group: bool = False
) -> Path:
    """Export data quality metrics (per type, or per group with by_group)."""
    output_file = output_dir / ("04_data_quality_by_group.csv" if by_group else "04_data_quality.csv")

    columns = [
        'resource_type', *(['group'] if by_group else []), 'total_resources', 'with_patient_reference',
        'without_patient_reference', 'patient_linkage_rate',
        'with_encounter_reference', 'encounter_linkage_rate'
    ]

    with open(output_file, 'w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=columns)
        writer.writeheader()

        for key in sorted(k for k in quality_stats if (GROUP_SEP in k) == by_group):
            resource_type, _, group = key.partition(GROUP_SEP)
            row = {'resource_type': resource_type, **({'group': group} if by_group else {})}
            row.update(quality_stats[key])
            writer.writerow(row)

    return output_file


def _format_as_text(data: Any, indent: int = 0) -> str:
    """Recursively format a dict or list as readable plain text."""
    prefix = "  " * indent
    lines = []
    if isinstance(data, dict):
        for key, value in data.items():
            if isinstance(value, (dict, list)):
                lines.append(f"{prefix}{key}:")
                lines.append(_format_as_text(value, indent + 1))
            else:
                lines.append(f"{prefix}{key}: {value}")
    elif isinstance(data, list):
        for item in data:
            if isinstance(item, (dict, list)):
                lines.append(_format_as_text(item, indent))
                lines.append("")  # blank line between list entries
            else:
                lines.append(f"{prefix}- {item}")
    else:
        lines.append(f"{prefix}{data}")
    return "\n".join(lines)


def _export_analysis_txt(title: str, data: Any, filename: str, output_dir: Path) -> Path:
    """Write a titled plain-text analysis report."""
    output_file = output_dir / filename
    with open(output_file, 'w', encoding='utf-8') as f:
        f.write(f"{title}\n")
        f.write("=" * 40 + "\n\n")
        f.write(_format_as_text(data))
        f.write("\n")
    return output_file


def export_summary_csv(
        results: Dict[str, ResourceTypeStatistics],
        output_dir: Path,
        relational: 'RelationalAnalyzer',
        dedup_counts: Counter,
        unique_patients: int = 0
) -> Path:
    """Export summary of all resource types."""
    output_file = output_dir / "01_summary.csv"

    columns = [
        'resource_type', 'total_resources', 'deduplicated_resources',
        'patient_linked_resources', 'unlinked_resources', 'patient_linkage_rate',
        'avg_resources_per_patient',
        'total_fields', 'fields_always_present', 'fields_sometimes_present',
        'fields_with_type_inconsistency'
    ]

    with open(output_file, 'w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=columns)
        writer.writeheader()

        for resource_type, stats in sorted(results.items()):
            always_present = sum(
                1 for fs in stats.field_stats.values()
                if fs.resource_count == stats.total_resources and stats.total_resources > 0
            )
            sometimes_present = sum(
                1 for fs in stats.field_stats.values()
                if 0 < fs.resource_count < stats.total_resources
            )
            type_inconsistent = sum(
                1 for fs in stats.field_stats.values()
                if fs.has_type_inconsistency
            )

            # Patient resources ARE the anchor — treat them as fully linked
            if resource_type == 'Patient':
                linked = stats.total_resources
            else:
                linked = relational.resources_with_patient_ref.get(resource_type, 0)
            unlinked = stats.total_resources - linked
            linkage_rate = f"{linked / stats.total_resources:.4f}" if stats.total_resources > 0 else ''
            avg = round(linked / unique_patients, 2) if unique_patients > 0 else ''

            writer.writerow({
                'resource_type': resource_type,
                'total_resources': stats.total_resources,
                'deduplicated_resources': dedup_counts.get(resource_type, 0) or '',
                'patient_linked_resources': linked,
                'unlinked_resources': unlinked,
                'patient_linkage_rate': linkage_rate,
                'avg_resources_per_patient': avg,
                'total_fields': len(stats.field_stats),
                'fields_always_present': always_present,
                'fields_sometimes_present': sometimes_present,
                'fields_with_type_inconsistency': type_inconsistent
            })

    return output_file


def export_summary_details_csv(
        results: Dict[str, ResourceTypeStatistics],
        output_dir: Path
) -> Path:
    """
    Export a detailed field-level breakdown for the summary categories.

    One row per field per resource type, with its presence category and
    type inconsistency flag — so the user can filter and follow up on
    always-present, sometimes-present, or type-inconsistent fields by name.
    """
    output_file = output_dir / "02_summary_details.csv"

    columns = [
        'resource_type',
        'field_path',
        'presence_category',    # always_present / sometimes_present / never_present
        'presence_rate',        # fraction of resources that contain this field
        'resources_with_field',
        'total_resources',
        'has_type_inconsistency',
        'detected_python_types',       # comma-separated list of observed types
    ]

    # Category order for sorting within each resource type
    category_order = {'always_present': 0, 'sometimes_present': 1, 'never_present': 2}

    with open(output_file, 'w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=columns)
        writer.writeheader()

        for resource_type, stats in sorted(results.items()):
            rows = []
            for path, fs in stats.field_stats.items():
                # Determine presence category
                if stats.total_resources > 0 and fs.resource_count == stats.total_resources:
                    category = 'always_present'
                elif fs.resource_count > 0:
                    category = 'sometimes_present'
                else:
                    category = 'never_present'

                presence_rate = (
                    fs.resource_count / stats.total_resources
                    if stats.total_resources > 0 else 0.0
                )

                rows.append({
                    'resource_type': resource_type,
                    'field_path': path,
                    'presence_category': category,
                    'presence_rate': f"{presence_rate:.4f}",
                    'resources_with_field': fs.resource_count,
                    'total_resources': stats.total_resources,
                    'has_type_inconsistency': fs.has_type_inconsistency,
                    'detected_python_types': ', '.join(fs.detected_python_types),
                })

            # Sort: category order first, then field path alphabetically
            rows.sort(key=lambda r: (category_order[r['presence_category']], r['field_path']))
            writer.writerows(rows)

    return output_file


def export_all_results(
        results: Dict[str, ResourceTypeStatistics],
        relational: RelationalAnalyzer,
        dedup_counts: Counter,
        output_dir: Path,
        verbose: bool = True,
        group_results: Optional[Dict[str, Dict[str, ResourceTypeStatistics]]] = None,
        structure: Optional[StructureStats] = None
) -> Dict[str, Path]:
    """Export all analysis results."""
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    output_files = {}

    # Field-level profiles
    if verbose:
        print("\nExporting field profiles...")
    for resource_type, stats in results.items():
        output_file = export_resource_type_csv(resource_type, stats, output_dir)
        output_files[resource_type] = output_file
        if verbose:
            print(f"  {resource_type}: {len(stats.field_stats)} fields")
        if group_results and resource_type in group_results:
            output_files[f"{resource_type}_by_group"] = export_resource_type_csv(
                resource_type, stats, output_dir, groups=group_results[resource_type])
            if verbose:
                print(f"    {len(group_results[resource_type])} groups by {SPLIT_FIELDS[resource_type]}")

    # Summary (counts) + detailed breakdown (field names per category)
    unique_patients = len(relational.known_ids.get('Patient', set()))
    output_files['_summary'] = export_summary_csv(results, output_dir, relational, dedup_counts, unique_patients)
    output_files['_summary_details'] = export_summary_details_csv(results, output_dir)
    if verbose:
        total_fields = sum(len(s.field_stats) for s in results.values())
        print(f"  Summary details: {total_fields} fields across {len(results)} resource types")

    # Cardinality analysis
    if verbose:
        print("\nExporting relational analysis...")

    cardinality = relational.compute_cardinality_stats()
    output_files['_cardinality'] = export_cardinality_csv(cardinality, relational, output_dir)
    if group_results:
        output_files['_cardinality_by_group'] = export_cardinality_csv(cardinality, relational, output_dir, by_group=True)
    if verbose:
        print(f"  Cardinality: {sum(GROUP_SEP not in k for k in cardinality)} resource types")

    # Data quality
    quality = relational.compute_data_quality_scores()
    output_files['_data_quality'] = export_data_quality_csv(quality, output_dir)
    if group_results:
        output_files['_data_quality_by_group'] = export_data_quality_csv(quality, output_dir, by_group=True)
    if verbose:
        print(f"  Data quality: {sum(GROUP_SEP not in k for k in quality)} resource types")

    # Reference integrity
    integrity = relational.compute_reference_integrity()
    output_files['_reference_integrity'] = _export_analysis_txt(
        "REFERENCE INTEGRITY ANALYSIS", integrity, "05_reference_integrity.txt", output_dir
    )
    if verbose:
        print(f"  Reference integrity: {integrity['total_references']} references analysed")

    # Temporal analysis
    temporal = relational.compute_temporal_stats()
    output_files['_temporal'] = _export_analysis_txt(
        "TEMPORAL ANALYSIS", temporal, "06_temporal_analysis.txt", output_dir
    )
    if verbose:
        print(f"  Temporal: {temporal['resources_with_dates']} dated resources")

    # Structural analysis
    structural = relational.compute_structural_stats()
    output_files['_structural'] = _export_analysis_txt(
        "STRUCTURAL DEPTH ANALYSIS", structural, "07_structural_analysis.txt", output_dir
    )
    if verbose:
        print(f"  Structural depth: {len(structural['depth_by_type'])} resource types")

    # Structure overviews (profile coverage, encounter structure, medication patterns)
    if structure is not None:
        structure.finalize()
        output_files.update(structure.export(output_dir, unique_patients,
                                             len(relational.known_ids.get('Encounter', set()))))
        if verbose:
            print(f"  Structure: {len(structure.encounters)} encounter patterns, "
                  f"{len(structure.medication)} medication patterns")

    return output_files


def _format_elapsed(seconds: float) -> str:
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h}h {m:02d}m {s:02d}s"
    if m > 0:
        return f"{m}m {s:02d}s"
    return f"{seconds:.1f}s"


def write_run_summary(
        output_dir: Path,
        run_name: str,
        run_start: datetime,
        elapsed: float,
        config: ProfilerConfig,
        total_patients_on_server: Optional[int],
        summary: dict,
        relational: RelationalAnalyzer,
        dedup_counts: Counter,
        peak_mb: Optional[float],
        errors: ErrorLog,
        output_files: dict,
        abort_reason: Optional[str] = None,
        group_results: Optional[Dict[str, Dict[str, ResourceTypeStatistics]]] = None,
        multi_group: Optional[Counter] = None,
) -> Path:
    """Write a human-readable run summary to 00_run_summary.txt."""
    output_file = output_dir / "00_run_summary.txt"
    run_end = run_start + timedelta(seconds=elapsed)
    unique_patients = len(relational.known_ids.get('Patient', set()))
    unique_encounters = len(relational.known_ids.get('Encounter', set()))

    lines: List[str] = []

    def _section(title: str) -> None:
        lines.append("")
        lines.append(title)
        lines.append("-" * len(title))

    lines.append("RUN SUMMARY — FHIRScan Server Profiler")
    lines.append("=" * 40)
    lines.append(f"Run name:  {run_name}")
    lines.append(f"Version:   {FHIRSCAN_VERSION} (output format {OUTPUT_FORMAT})")
    if abort_reason:
        lines.append(f"Status:    ABORTED — partial results only ({abort_reason})")
    else:
        lines.append("Status:    complete")
    lines.append(f"Started:   {run_start.strftime('%Y-%m-%d %H:%M:%S')}")
    lines.append(f"Finished:  {run_end.strftime('%Y-%m-%d %H:%M:%S')}")
    lines.append(f"Elapsed:   {_format_elapsed(elapsed)}")
    lines.append(f"Peak RAM:  {_format_ram(peak_mb)}")

    _section("INPUT")
    lines.append(f"Server:             {config.server_base_url}")
    pat_total_str = f"{total_patients_on_server:,}" if total_patients_on_server is not None else "unknown"
    lines.append(f"Patients on server: {pat_total_str}")
    if config.patient_limit:
        lines.append(f"Patient limit:      {config.patient_limit:,}")

    _section("CONFIGURATION")
    lines.append(f"Top-N values:        {config.top_values_limit}")
    if config.top_min_count > 1:
        lines.append(f"Top-N min count:     {config.top_min_count}")
    if config.round_timestamps:
        lines.append("Timestamps:          rounded to the minute")
    lines.append(f"Page size:           {config.page_size}")
    lines.append(f"Request timeout:     {config.request_timeout}s")
    lines.append(f"Max retries:         {config.max_retries}")
    lines.append(f"Request delay:       {config.request_delay}s")
    lines.append(f"Workers:             {config.workers}")
    lines.append(f"JSON decoder:        {JSON_DECODER}")
    lines.append(f"Relational analysis: {'enabled' if config.analyze_relations else 'disabled'}")
    lines.append(f"Skip types:          {', '.join(sorted(config.skip_types)) or '(none)'}")
    lines.append(f"Dedup types:         {', '.join(sorted(config.dedup_types)) or '(none)'}")
    lines.append(f"Integrity types:     {', '.join(sorted(config.integrity_types)) or '(none)'}")
    lines.append(f"Inline extensions:   {'enabled' if config.inline_extensions else 'disabled'}")
    lines.append(f"Grouping:            {f'enabled (max {config.max_groups} groups per type)' if config.split else 'disabled'}")
    lines.append(f"HLL precision:       {config.hll_precision}")

    _section("RESULTS")
    lines.append(f"Patients processed: {summary['files_processed']:,}")
    lines.append(f"Total resources:    {summary['total_resources']:,}")
    lines.append(f"Resource types:     {len(summary['resource_types'])}")
    lines.append(f"Unique patients:    {unique_patients:,}")
    lines.append(f"Unique encounters:  {unique_encounters:,}")

    type_counts = sorted(summary['resource_type_counts'].items(), key=lambda x: -x[1])
    if type_counts:
        lines.append("")
        lines.append("Resource type counts:")
        max_name = max(len(rt) for rt, _ in type_counts)
        for rt, count in type_counts:
            lines.append(f"  {rt:<{max_name}}  {count:>12,}")

    if dedup_counts:
        lines.append("")
        lines.append("Deduplications (skipped as duplicate):")
        for rt, count in sorted(dedup_counts.items()):
            lines.append(f"  {rt}: {count:,}")

    if group_results:
        _section("GROUPS")
        for rt in sorted(group_results):
            lines.append(f"{rt} by {SPLIT_FIELDS[rt]}:")
            for group, stats in sorted(group_results[rt].items(), key=lambda x: -x[1].total_resources):
                lines.append(f"  {stats.total_resources:>12,}  {group}")
            if multi_group and multi_group.get(rt):
                lines.append(f"  ({multi_group[rt]:,} resources with several groups, counted in the first)")

    _section("ERRORS")
    lines.append(f"Total: {errors.count}")
    if errors.count:
        lines.append("")
        for err in errors.first[:20]:
            lines.append(f"  {err}")
        if errors.count > 20:
            lines.append(f"  ... and {errors.count - 20} more (see 99_errors.txt)")

    _section("OUTPUT FILES")
    for _, path in sorted(output_files.items()):
        lines.append(f"  {path.name}")

    with open(output_file, 'w', encoding='utf-8') as f:
        f.write("\n".join(lines))
        f.write("\n")

    return output_file


# =============================================================================
# MAIN PROFILER
# =============================================================================

class _RunAborted(Exception):
    """Raised to stop the run early; partial results are still exported."""


def _raise_keyboard_interrupt(signum, frame):
    raise KeyboardInterrupt


def run_profiler(config: ProfilerConfig) -> dict:
    """Run the FHIR dataset profiler with relational analysis."""
    start_time = time.time()
    run_start = datetime.now()
    verbose = config.verbose

    folder_name = config.run_name if config.run_name else run_start.strftime("%Y%m%d_%H_%M")
    timestamped_output_dir = config.output_dir / folder_name

    if not _check_output_writable(config.output_dir):
        return {'error': 'Output directory not writable'}

    timestamped_output_dir.mkdir(parents=True, exist_ok=True)

    if verbose:
        print("=" * 70)
        print("FHIR Server Profiler - Enhanced with Relational Analysis")
        print(f"Server: {config.server_base_url}")
        print("=" * 70)

    # Verify server is reachable before doing anything else
    client_auth = None
    if config.auth_client_id and config.auth_client_secret and config.auth_token_url:
        client_auth = ClientCredentialsAuth(config.auth_token_url, config.auth_client_id,
                                            config.auth_client_secret, config.verify_ssl)
    session = make_session(config.auth_token, config.auth_user, config.auth_password,
                           config.verify_ssl, client_auth)
    if not check_server(session, config.server_base_url, verbose):
        return {'error': 'Server unreachable'}

    total_patients = fetch_patient_count(session, config.server_base_url)

    if verbose:
        count_str = f"{total_patients:,}" if total_patients is not None else "unknown"
        limit_str = f" (limited to first {config.patient_limit:,})" if config.patient_limit else ""
        print(f"\nPatients on server: {count_str}{limit_str}")
        if config.request_delay > 0:
            print(f"Request delay: {config.request_delay}s between patients")

    if total_patients == 0:
        print("No patients found on server!")
        return {'error': 'No patients found'}

    # Errors are appended to 99_errors.txt immediately, so the file survives a crash or kill
    error_log = ErrorLog(timestamped_output_dir / "99_errors.txt")
    aggregator = Aggregator(config, errors=error_log)

    # Load all patient IDs up front. Streaming them lazily kept one /Patient paging cursor
    # open for the whole multi-hour run; if it (or the auth token) expired, the run crashed
    # and lost everything. Now such problems fail here, before any work is done.
    if verbose:
        print("\nLoading patient IDs...")
    patient_ids: List[str] = []
    try:
        for pid in fetch_patient_ids(session, config.server_base_url,
                                     max(config.page_size, 1000), config.max_retries,
                                     config.request_timeout):
            patient_ids.append(pid)
            if config.patient_limit and len(patient_ids) >= config.patient_limit:
                break
    except Exception as e:
        error_log.append(f"Failed to load patient IDs: {type(e).__name__}: {e}")
        error_log.close()
        print(f"  Error: failed to load patient IDs — {e}")
        return {'error': f'Failed to load patient IDs: {e}'}
    n_patients = len(patient_ids)
    if verbose:
        print(f"  {n_patients:,} patient IDs loaded")
        print(f"\nFetching and processing patients...")

    idx = 0
    consecutive_failures = 0

    def _handle_patient(patient_id: str, resources: Optional[List[Dict]], fetch_error: Optional[Exception]) -> None:
        """Process one fetched patient (or record its fetch failure) and report progress."""
        nonlocal idx, consecutive_failures
        idx += 1
        if fetch_error is not None:
            error_log.append(f"Error fetching Patient/{patient_id}: {type(fetch_error).__name__}: {fetch_error}")
            consecutive_failures += 1
            if consecutive_failures >= config.max_consecutive_failures:
                # e.g. expired auth token or server down — stop instead of logging errors for hours
                raise _RunAborted(f"{consecutive_failures} consecutive patients failed to fetch; "
                                  f"last error: {type(fetch_error).__name__}: {fetch_error}")
        else:
            consecutive_failures = 0
            try:
                aggregator.process_resources(resources)
                aggregator.flush_patient_cardinality(patient_id)
                aggregator.mark_file_processed()
            except Exception as e:
                error_log.append(f"Fatal error processing Patient/{patient_id}: {e}")

        if verbose and (idx % 500 == 0 or idx == n_patients):
            elapsed_so_far = time.time() - start_time
            pat_per_sec = idx / elapsed_so_far if elapsed_so_far > 0 else 0
            eta_sec = (n_patients - idx) / pat_per_sec if pat_per_sec > 0 else 0
            print(f"  [{idx}/{n_patients}] "
                  f"Resources: {aggregator.total_resources:,} | "
                  f"{pat_per_sec:.1f} pat/s | "
                  f"ETA: {eta_sec / 60:.1f} min | "
                  f"Peak RAM: {_format_ram(_get_peak_ram_mb())}")

    # Turn SIGTERM (e.g. `kill`, docker stop, job scheduler) into KeyboardInterrupt so that
    # partial results are still exported. SIGKILL / the OOM killer cannot be caught.
    previous_sigterm = None
    try:
        previous_sigterm = signal.signal(signal.SIGTERM, _raise_keyboard_interrupt)
    except (ValueError, AttributeError, OSError):
        pass  # not in the main thread or platform without SIGTERM

    abort_reason: Optional[str] = None
    try:
        if config.workers > 1:
            if verbose:
                print(f"  (prefetch pipeline: {config.workers} fetch workers)")
            max_in_flight = config.workers * 2
            active: Dict[concurrent.futures.Future, str] = {}
            # Managed manually (not `with`) so an abort does not wait for queued fetches
            executor = concurrent.futures.ThreadPoolExecutor(max_workers=config.workers)
            try:
                id_iter = iter(patient_ids)

                def _submit_next() -> bool:
                    pid = next(id_iter, None)
                    if pid is None:
                        return False
                    f = executor.submit(
                        _fetch_patient_bundle,
                        config.auth_token, config.auth_user, config.auth_password, client_auth,
                        config.verify_ssl, config.server_base_url, pid,
                        config.page_size, config.max_retries, config.request_delay,
                        config.request_timeout,
                    )
                    active[f] = pid
                    return True

                for _ in range(max_in_flight):
                    if not _submit_next():
                        break

                while active:
                    done, _ = concurrent.futures.wait(
                        active, return_when=concurrent.futures.FIRST_COMPLETED
                    )
                    for future in done:
                        patient_id = active.pop(future)
                        try:
                            _, resources = future.result()
                        except Exception as e:
                            _handle_patient(patient_id, None, e)
                        else:
                            _handle_patient(patient_id, resources, None)
                            del resources
                        _submit_next()
            finally:
                executor.shutdown(wait=False, cancel_futures=True)
        else:
            for patient_id in patient_ids:
                try:
                    resources = fetch_patient_resources(
                        session, config.server_base_url, patient_id,
                        config.page_size, config.max_retries, config.request_timeout)
                except Exception as e:
                    _handle_patient(patient_id, None, e)
                else:
                    _handle_patient(patient_id, resources, None)
                    del resources
                if config.request_delay > 0:
                    time.sleep(config.request_delay)
    except KeyboardInterrupt:
        abort_reason = "interrupted (Ctrl+C or SIGTERM)"
    except _RunAborted as e:
        abort_reason = str(e)
    except Exception as e:
        abort_reason = f"{type(e).__name__}: {e}"
        error_log.append(f"Run aborted: {abort_reason}\n{traceback.format_exc()}")
    finally:
        if previous_sigterm is not None:
            signal.signal(signal.SIGTERM, previous_sigterm)

    if abort_reason:
        error_log.append(f"Run aborted after {idx:,} of {n_patients:,} patients: {abort_reason}")

    peak_mb = _get_peak_ram_mb()

    # Get results
    results = aggregator.get_results()
    relational = aggregator.get_relational_results()
    dedup_counts = aggregator.get_dedup_counts()
    summary = aggregator.get_summary()

    if verbose:
        print(f"\n" + "-" * 50)
        if abort_reason:
            print(f"Processing ABORTED — {abort_reason}")
            print("  Exporting partial results...")
        else:
            print("Processing Complete!")
        print(f"  Patients processed: {summary['files_processed']:,}")
        print(f"  Total resources:    {summary['total_resources']:,}")
        print(f"  Resource types:     {len(summary['resource_types'])}")
        print(f"  Unique patients:    {len(relational.known_ids.get('Patient', set())):,}")
        print(f"  Unique encounters:  {len(relational.known_ids.get('Encounter', set())):,}")
        print(f"  Peak RAM:           {_format_ram(peak_mb)}")
        print("-" * 50)

    # Export all results
    if verbose:
        print(f"\nExporting results to: {timestamped_output_dir}")

    try:
        output_files = export_all_results(results, relational, dedup_counts, timestamped_output_dir, verbose,
                                          group_results=aggregator.get_group_results(),
                                          structure=aggregator.structure)
    except Exception as e:
        output_files = {}
        error_log.append(f"Export failed: {type(e).__name__}: {e}\n{traceback.format_exc()}")
        print(f"  Error: export failed — {e}")

    error_log.close()
    if error_log.count:
        output_files['_errors'] = error_log.path
        if verbose:
            print(f"\n  {error_log.count} error(s) written to: {error_log.path.name}")

    elapsed = time.time() - start_time

    summary_file = write_run_summary(
        output_dir=timestamped_output_dir,
        run_name=folder_name,
        run_start=run_start,
        elapsed=elapsed,
        config=config,
        total_patients_on_server=total_patients,
        summary=summary,
        relational=relational,
        dedup_counts=dedup_counts,
        peak_mb=peak_mb,
        errors=error_log,
        output_files=output_files,
        abort_reason=abort_reason,
        group_results=aggregator.get_group_results(),
        multi_group=aggregator.multi_group,
    )
    output_files['_run_summary'] = summary_file

    if verbose:
        print(f"\nDone! Elapsed: {elapsed:.2f}s | Peak RAM: {_format_ram(peak_mb)}")
        print(f"\nOutput files:")
        for name, path in sorted(output_files.items()):
            print(f"  {path.name}")

    outcome = {
        'patients_processed': summary['files_processed'],
        'total_resources': summary['total_resources'],
        'resource_types': summary['resource_types'],
        'unique_patients': len(relational.known_ids.get('Patient', set())),
        'unique_encounters': len(relational.known_ids.get('Encounter', set())),
        'peak_ram_mb': round(peak_mb, 1) if peak_mb is not None else None,
        'output_files': output_files,
        'elapsed_seconds': elapsed,
        'error_count': error_log.count
    }
    if abort_reason:
        outcome['error'] = f"Run aborted: {abort_reason}"
    return outcome


# =============================================================================
# CLI ENTRY POINT
# =============================================================================

def main():
    parser = argparse.ArgumentParser(
        description='Profile a FHIR R4 server via $everything for all patients.',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
    python profiler_server.py http://localhost:8080/fhir ./output
    python profiler_server.py --token mytoken http://localhost:8080/fhir ./output
    python profiler_server.py --no-relations http://localhost:8080/fhir ./output
        """
    )

    parser.add_argument('server_url', type=str, help='Base URL of the FHIR server')
    parser.add_argument('output_dir', type=Path, help='Directory for output files')
    # Credentials may also come from the environment, so the password is not in the shell history
    parser.add_argument('--token', type=str, default=os.environ.get('FHIRSCAN_TOKEN'),
                        help='Bearer token for authentication (default: env FHIRSCAN_TOKEN)')
    parser.add_argument('--auth-user', type=str, default=os.environ.get('FHIRSCAN_AUTH_USER'),
                        help='Username for Basic Auth (default: env FHIRSCAN_AUTH_USER)')
    parser.add_argument('--auth-password', type=str, default=os.environ.get('FHIRSCAN_AUTH_PASSWORD'),
                        help='Password for Basic Auth (default: env FHIRSCAN_AUTH_PASSWORD)')
    parser.add_argument('--auth-client-id', type=str, default=os.environ.get('FHIRSCAN_AUTH_CLIENT_ID'),
                        help='OAuth2 client credentials: client id (default: env FHIRSCAN_AUTH_CLIENT_ID)')
    parser.add_argument('--auth-client-secret', type=str, default=os.environ.get('FHIRSCAN_AUTH_CLIENT_SECRET'),
                        help='OAuth2 client credentials: client secret (default: env FHIRSCAN_AUTH_CLIENT_SECRET)')
    parser.add_argument('--auth-token-url', type=str, default=os.environ.get('FHIRSCAN_AUTH_TOKEN_URL'),
                        help='OAuth2 token endpoint; the token is renewed automatically (default: env FHIRSCAN_AUTH_TOKEN_URL)')
    parser.add_argument('--no-verify-ssl', action='store_true', help='Disable SSL certificate verification (e.g. for self-signed certs)')
    parser.add_argument('--limit', type=int, default=None, help='Stop after N patients (for test runs)')
    parser.add_argument('--request-delay', type=float, default=0.0, help='Seconds to wait between patients (default: 0)')
    parser.add_argument('--max-retries', type=int, default=3, help='Retries for transient server errors and timeouts (default: 3)')
    parser.add_argument('--page-size', type=int, default=5000, help='Resources per page (default: 5000)')
    parser.add_argument('--timeout', type=int, default=120,
                        help='Seconds to wait for one page before retrying (default: 120)')
    parser.add_argument('--top-n', type=int, default=20, help='Top values to track (default: 20)')
    parser.add_argument('--round-timestamps', action='store_true',
                        help='Round timestamps to the minute before counting (also earliest/latest in 06)')
    parser.add_argument('--top-min-count', type=int, default=1,
                        help='List a top value only if it occurs at least this often, e.g. 20 (default: 1 = all)')
    parser.add_argument('--hll-precision', type=int, default=14, help='HyperLogLog precision (default: 14)')
    parser.add_argument('--hll-threshold', type=int, default=10000, help='HLL switch threshold (default: 10000)')
    parser.add_argument('--no-inline-extensions', action='store_true', help='Don\'t inline extension URLs')
    parser.add_argument('--no-relations', action='store_true', help='Skip relational analysis')
    parser.add_argument('--skip-types', type=str, default='',
                        help='Comma-separated resource types to exclude (e.g. Binary,DocumentReference)')
    parser.add_argument('--dedup-types', type=str, default='Medication,Location',
                        help='Resource types that may appear in multiple patient bundles and need '
                             'deduplication (default: Medication,Location)')
    parser.add_argument('--integrity-types', type=str,
                        default='Patient,Encounter,Practitioner,PractitionerRole,'
                                'Organization,Device,RelatedPerson,Coverage',
                        help='Resource types tracked in known_ids for reference integrity '
                             'but not deduplicated (default: common FHIR reference targets)')
    parser.add_argument('--no-split', action='store_true',
                        help='Do not profile per group (e.g. Observation per category), only per resource type')
    parser.add_argument('--max-groups', type=int, default=MAX_GROUPS,
                        help=f'Maximum groups per resource type, further ones go to "(andere)" (default: {MAX_GROUPS})')
    parser.add_argument('--run-name', type=str, default=None,
                        help='Custom name for the output subfolder (default: timestamp)')
    parser.add_argument('--workers', type=int, default=1,
                        help='Parallel fetch threads (default: 1 = sequential; tested and recommended: 4, '
                             'agree on it with the server operator). '
                             'With N>1, N threads fetch patient resources concurrently '
                             'while the main thread processes them. '
                             '--request-delay applies per worker thread.')
    parser.add_argument('--quiet', '-q', action='store_true', help='Suppress output')

    args = parser.parse_args()
    client_args = (args.auth_client_id, args.auth_client_secret, args.auth_token_url)
    if any(client_args) and not all(client_args):
        parser.error('--auth-client-id, --auth-client-secret and --auth-token-url must be given together')

    def _parse_types(s: str) -> Set[str]:
        return {t.strip() for t in s.split(',') if t.strip()}

    config = ProfilerConfig(
        server_base_url=args.server_url,
        output_dir=args.output_dir,
        auth_token=args.token,
        auth_user=args.auth_user,
        auth_password=args.auth_password,
        auth_client_id=args.auth_client_id,
        auth_client_secret=args.auth_client_secret,
        auth_token_url=args.auth_token_url,
        verify_ssl=not args.no_verify_ssl,
        patient_limit=args.limit,
        request_delay=args.request_delay,
        max_retries=args.max_retries,
        page_size=args.page_size,
        request_timeout=args.timeout,
        top_values_limit=args.top_n,
        top_min_count=args.top_min_count,
        round_timestamps=args.round_timestamps,
        hll_precision=args.hll_precision,
        hll_threshold=args.hll_threshold,
        inline_extensions=not args.no_inline_extensions,
        analyze_relations=not args.no_relations,
        skip_types=_parse_types(args.skip_types),
        dedup_types=_parse_types(args.dedup_types),
        integrity_types=_parse_types(args.integrity_types),
        run_name=args.run_name,
        split=not args.no_split,
        max_groups=args.max_groups,
        workers=args.workers,
        verbose=not args.quiet
    )

    outcome = run_profiler(config)
    sys.exit(0 if outcome.get('error') is None else 1)


if __name__ == '__main__' and len(sys.argv) > 1:
    main()  # command line: python profiler_server.py <server_url> <output_dir> [options]

elif __name__ == '__main__':
    # -------------------------------------------------------------------------
    # Configure your run here when starting from the IDE (e.g. PyCharm, VS Code)
    # -------------------------------------------------------------------------
    SERVER_URL  = "http://localhost:8080/fhir"   # ← FHIR server base URL
    OUTPUT_DIR  = Path("./output")               # ← where to write results

    # Authentication — choose one or leave both as None for no auth
    AUTH_TOKEN    = None          # Bearer token: e.g. "eyJhbGci..."
    AUTH_USER     = None          # Basic Auth username: e.g. "admin"
    AUTH_PASSWORD = None          # Basic Auth password: e.g. "secret"

    # SSL
    VERIFY_SSL = True             # Set False for self-signed certificates

    # Performance
    WORKERS       = 1             # parallel fetch threads (1 = sequential; recommended: 4)
    REQUEST_DELAY = 0.0           # seconds to wait between patients (server throttling)
    MAX_RETRIES   = 3             # retry attempts for transient errors (429, 5xx)
    PAGE_SIZE     = 5000          # resources per page
    TIMEOUT       = 120           # seconds to wait for one page before retrying

    # Scope
    PATIENT_LIMIT = None          # stop after N patients; None = all
    SKIP_TYPES    = set()         # e.g. {"Binary", "DocumentReference"}

    result = run_profiler(ProfilerConfig(
        server_base_url=SERVER_URL,
        output_dir=OUTPUT_DIR,
        auth_token=AUTH_TOKEN,
        auth_user=AUTH_USER,
        auth_password=AUTH_PASSWORD,
        verify_ssl=VERIFY_SSL,
        workers=WORKERS,
        request_delay=REQUEST_DELAY,
        max_retries=MAX_RETRIES,
        page_size=PAGE_SIZE,
        request_timeout=TIMEOUT,
        patient_limit=PATIENT_LIMIT,
        skip_types=SKIP_TYPES,
        verbose=True,
    ))

    print(f"\nResults: {result}")
