# Output Metrics Reference

This document explains every metric produced by the profiler scripts (`scripts/v1/` and `scripts/v2/`, each with `profiler_server.py` and `profiler_file.py`; the sections at the end describe what v2 adds). Use it as a companion when reading the CSV output files or the DIZ comparison notebook.

---

## `01_summary.csv` — one row per resource type

High-level counts and field-coverage totals for each FHIR resource type found in the dataset.

| Column | What it means |
|---|---|
| `total_resources` | Raw count of all resources of this type fetched from the server / file |
| `deduplicated_resources` | Resources removed as exact duplicates (same ID seen more than once) |
| `patient_linked_resources` | Resources that contain a direct `subject` / `patient` reference to a Patient resource |
| `unlinked_resources` | Resources with **no** patient reference — potential orphans in the dataset |
| `patient_linkage_rate` | `patient_linked / total` — fraction traceable to a patient (0–1) |
| `avg_resources_per_patient` | Total linked resources ÷ number of unique patients |
| `total_fields` | Number of distinct field paths observed across all resources of this type |
| `fields_always_present` | Fields present in **every** resource of this type (`presence_rate = 1.0`) |
| `fields_sometimes_present` | Fields present in **some but not all** resources (`0 < presence_rate < 1.0`) |
| `fields_with_type_inconsistency` | Fields where different resources stored different data types (e.g. string vs. object) |

---

## `02_summary_details.csv` — one row per field per resource type

Breaks down the summary field counts into individual field paths with presence categories.

| Column | What it means |
|---|---|
| `field_path` | Dot-notation path to the field, e.g. `code.coding.code` |
| `presence_category` | `always_present` / `sometimes_present` / `never_present` |
| `presence_rate` | Fraction of resources that contain this field (see note below) |
| `resources_with_field` | Absolute count of resources containing this field |
| `total_resources` | Total resources of this type (denominator for `presence_rate`) |
| `has_type_inconsistency` | `True` if the same field path held different Python types across resources |
| `detected_python_types` | Comma-separated list of observed Python types (e.g. `str, dict`) |

---

## `{ResourceType}_fields.csv` — one file per resource type, one row per field

The most detailed output. Contains value statistics for every observed field path.

| Column | What it means |
|---|---|
| `field_path` | Dot-notation path to the field |
| `resources_with_field` | Number of resources that contained this field |
| `total_resources` | Total resources of this type |
| `presence_rate` | `resources_with_field / total_resources` (see note below) |
| `missing_rate` | `1 - presence_rate` |
| `value_count` | **Total values seen including duplicates.** For repeated elements (e.g. `coding` arrays) this can exceed `resources_with_field`. Lists themselves are not counted, only their items (output format 3; runs of format 1 and 2 additionally counted every list once, so `value_count` was inflated for list fields) |
| `unique_count` | Number of **distinct** values observed |
| `unique_count_approximate` | `True` if the distinct count is a HyperLogLog estimate rather than an exact count (triggered above 10,000 distinct values, `--hll-threshold`; the top values are then frozen at that moment) |
| `detected_python_types` | Observed Python types for this field |
| `detected_fhir_type` | Inferred FHIR type (e.g. `CodeableConcept`, `Reference`, `Quantity`, `dateTime`) |
| `has_type_inconsistency` | `True` if multiple different types were observed for this field |
| `numeric_count` | Number of values that could be parsed as a number |
| `numeric_min` | Minimum numeric value |
| `numeric_max` | Maximum numeric value |
| `numeric_mean` | Mean of all numeric values |
| `numeric_stdev` | Standard deviation of numeric values |
| `top_values` | Up to 20 most frequent values with occurrence counts, as JSON. Equal counts are sorted by value (v2.3) |

---

## `03_cardinality.csv` — distribution of resources per patient / encounter

Answers: "How many resources of type X does each patient (or encounter) typically have?"

| Column | What it means |
|---|---|
| `resource_type` | The FHIR resource type |
| `anchor_type` | `per_patient` or `per_encounter` |
| `anchors_with_resource` | Number of patients (or encounters) that have **at least one** resource of this type |
| `total_anchors_in_dataset` | Total patients (or encounters) in the dataset |
| `coverage_rate` | `anchors_with_resource / total_anchors` — e.g. `0.72` means 72 % of patients have at least one Condition |
| `total_resources` | Total resource count (same as `01_summary.csv`) |
| `min` | Minimum count seen for any single anchor |
| `max` | Maximum count seen for any single anchor |
| `mean` | Mean count across all anchors that have at least one resource |
| `median` | Median count |
| `std_dev` | Standard deviation |
| `p25, p75, p90, p99` | Percentiles of the count distribution — useful for spotting outliers |

---

## `04_data_quality.csv` — reference linkage health

Checks whether resources are properly linked to patients and encounters.

| Column | What it means |
|---|---|
| `total_resources` | Total resources of this type |
| `with_patient_reference` | Resources that carry a patient reference |
| `without_patient_reference` | Resources with no patient reference |
| `patient_linkage_rate` | `with_patient_reference / total` |
| `with_encounter_reference` | Resources that also reference an Encounter |
| `encounter_linkage_rate` | `with_encounter_reference / total` |

---

## v2: outputs per group (`scripts/v2/`, output format 4)

Observation, Procedure and others are used for very different things, so v2 profiles each resource type
additionally per group. The group comes from one fixed field per resource type (`GROUPING` section of the profilers): `category`
for Observation, Procedure, Condition, DiagnosticReport, CarePlan, Consent, MedicationRequest,
MedicationAdministration and ServiceRequest, `class` for Encounter, `code` for List. All other types are
not split. The group values are found during the scan, nothing has to be configured per site.

| File | Content |
|---|---|
| `{ResourceType}_by_{field}_fields.csv` | Same columns as `{ResourceType}_fields.csv`, plus `group` as first column |
| `03_cardinality_by_group.csv` | Same as `03_cardinality.csv`, plus `group` |
| `04_data_quality_by_group.csv` | Same as `04_data_quality.csv`, plus `group` |

- `group` is the sorted list of codes of the category (`system|code`, joined with ` + `), `(ohne)` if the
  field is empty, `(andere)` beyond the 20th group of a resource type (`--max-groups`).
- A resource with several categories is counted in the first group only; the run summary lists how many.
- All v1 files are still written. The per-type values are the sum of the groups: counts and numeric
  statistics are exact; `top_values` and `unique_count` are merged from the groups and exact until a field
  exceeds 10,000 distinct values (then approximate, as in v1).
- `--no-split` turns grouping off.

---

## v2.1: structure overviews (`STRUCTURE OVERVIEWS` section of the profilers, output format 5)

Three small tables that are filled during the normal scan (no extra pass over the data).

| File | One row per | Content |
|---|---|---|
| `08_profile_coverage.csv` | resource type and `meta.profile` | `resources`, `resource_share_of_type`, `patients` / `patient_share` (patients with at least one such resource), `encounters` / `encounter_share`. Resources without profile appear as `(ohne)`. Needs the relational analysis (not written with `--no-relations`). |
| `09_encounter_structure.csv` | combination of `class`, `type`, `partOf` present, `serviceType` present | `encounters`, `share`. In the KDS the contact level (Einrichtungs-, Abteilungs-, Versorgungsstellenkontakt) is a code in `Encounter.type`. |
| `10_medication_patterns.csv` | structure variant of a medication resource | `medication_x` (Reference to which type, or CodeableConcept), `code_systems`, `links` (`basedOn`, `partOf`, `request`, ... with target type, e.g. `request→MedicationRequest`), `ingredients`, `has_dosage`, `has_encounter`, `resources`, `share_of_type`. |

- `patient_share` and `encounter_share` use the unique patients and encounters of the run as denominator.
- Profile URLs are kept with their version (`url|1.0.0`). Beyond 512 distinct profiles, further ones are collected in `(andere)`.
- Medication patterns: the `links` column gives the edges of a structure diagram, the rows the node variants. Beyond 5,000 patterns the rest is collected in `(andere)`.
- In server mode, only patient-linked resources are seen: `Medication` resources that are not referenced from a patient's data do not appear.

---

## v2.2: no top values for direct patient identifiers (output format 6)

For fields that directly identify a patient, no top values are collected. The `top_values` column holds the note
`[nicht erfasst: direkter Patientenbezug]` instead. Counts, `unique_count` and all other columns are unchanged.

Affected field paths (the same in `{ResourceType}_fields.csv` and the per-group files):
`Patient.id`, `Patient.identifier[].value`, and for every resource type
`<ResourceType>.subject.reference`, `<ResourceType>.subject.identifier.value`,
`<ResourceType>.patient.reference`, `<ResourceType>.patient.identifier.value`.

Not affected: resource ids of other types, other references (e.g. to Encounter or Medication), other identifiers
(e.g. `Observation.identifier[].value`) and all other fields. Their top values are listed as before.

---

## v2.3: order-independent top values (output format 6 unchanged)

Values with equal counts are sorted by value in `top_values`, `detected_python_types` and `detected_fhir_type`.
Before, ties kept the order in which the values first appeared, so runs with several workers (`--workers`) could list
different values at the top-20 cutoff. Counts, rates and all other columns are unchanged. Still order-dependent: the
top values of fields that switch to HyperLogLog, because they are frozen at the switch.

---

## Key distinctions

**`presence_rate` vs. `coverage_rate`**

- `presence_rate` (field-level) answers: "Does this JSON key exist in the resource?" — it measures **structural completeness** of individual fields within a resource.
- `coverage_rate` (cardinality file) answers: "Does this patient have any resource of this type at all?" — it measures **population coverage** across the dataset.

**`value_count` vs. `unique_count`**

- `value_count` counts every occurrence of a value including repeats. For an array field with 3 items in each resource, it will be 3× the resource count.
- `unique_count` is the cardinality of distinct values — relevant for coded fields like `code.coding.code` to see how many different codes are actually used.

**`presence_rate = 1.0` does not mean the value is meaningful**

A field can be present in every resource but still contain a placeholder or default value. Use `top_values` and `unique_count` to assess whether the content is substantively populated.

## License

Copyright (C) 2026 Carla Schlüter, Bavarian Health Cloud GmbH

This project is licensed under the MIT License — see the [LICENSE](../LICENSE) file for details.

For questions about usage or collaboration: carla.schlueter@bavarian-health-cloud.de
