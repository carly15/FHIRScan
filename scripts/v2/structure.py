# Copyright (C) 2026 Carla Schlüter, Bavarian Health Cloud GmbH
# SPDX-License-Identifier: MIT
"""
FHIRScan v2 — structure overviews (output format 5).

Three cheap counters that are filled while the resources are processed (no second pass):

1. Profile coverage      08_profile_coverage.csv     meta.profile -> resources, patients, encounters
2. Encounter structure   09_encounter_structure.csv  class + type (e.g. KDS Kontaktebene) + partOf/serviceType present
3. Medication patterns   10_medication_patterns.csv  structure variants of the medication resources

Memory: per patient and per encounter only one small integer (bit mask of the profiles seen) is kept until the
patient is flushed (server) or the run ends (files). The number of distinct profiles and patterns is capped.
"""
import csv
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from groups import _concept_key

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
