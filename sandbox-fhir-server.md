# Blaze FHIR sandbox: factsheet for data scientists

## Connection

| | |
|---|---|
| FHIR base URL | `http://bhcsbx-blaze.germanywestcentral.azurecontainer.io:8080/fhir` |
| Health check | `http://bhcsbx-blaze.germanywestcentral.azurecontainer.io:8080/health` (200 = OK) |
| Server | Blaze 1.14.0, FHIR R4 (4.0.1), 146 resource types |
| Authentication | HTTP Basic auth |
| Username | `blaze` |
| Password | Sent separately over a secure channel |
| Protocol / port | HTTP, 8080 (no TLS) |
| Hosting | Azure Container Instances `aci-bhcsbx-blaze`, resource group `rg-bhcsbx-blaze`, Germany West Central |

## Availability

- The server is stopped every day at 16:45 Berlin time.
- Starting it is manual: `tre-build/stages/ops-blaze.sh start` (takes 2 to 3 minutes).
- If requests time out, the server is probably stopped. Ask the platform owner to start it.
- Data is kept on an Azure Files share, so it survives stop and start.

## Data

- Synthetic data only, no real patients. Source: Synthea (`medblocks/synthea_highmed`), repo `bavarian-health-cloud/synthetic-data-bhc`.
- Licence: CC-BY-4.0. Attribution: Bavarian Health Cloud GmbH, generated with Synthea.
- Clinical content is simulated and must not be used for care.
- Load status: **incomplete**. Planned are 2,000 patients. Counts below are a snapshot and will change.

| Resource | Count | Resource | Count |
|---|---|---|---|
| Patient | 288 | Organization | 971 |
| Encounter | 7,772 | Practitioner | 971 |
| Condition | 4,638 | PractitionerRole | 1,123 |
| Observation | 16,727 | Location | 972 |
| Procedure | 6,986 | DiagnosticReport | 2,535 |
| MedicationStatement | 3,663 | ServiceRequest | 2,535 |

- Patient identifiers use the systems `https://www.example.org/fhir/sid/patienten` (MR) and `http://fhir.de/NamingSystem/gkv/kvid-10`.
- Encounters reference hospitals through conditional references, for example `Organization?identifier=https://github.com/synthetichealth/synthea|<uuid>`.

## Quick start

```bash
BASE=http://bhcsbx-blaze.germanywestcentral.azurecontainer.io:8080/fhir
curl -u blaze:<password> -H 'Accept: application/fhir+json' "$BASE/Patient?_count=5"
curl -u blaze:<password> "$BASE/Observation?_summary=count"
curl -u blaze:<password> "$BASE/Patient?_id=<id>&_revinclude=Observation:subject"
```

```python
import requests
BASE = "http://bhcsbx-blaze.germanywestcentral.azurecontainer.io:8080/fhir"
s = requests.Session(); s.auth = ("blaze", "<password>")
s.headers["Accept"] = "application/fhir+json"
r = s.get(f"{BASE}/Patient", params={"_count": 100}).json()
next_url = next((l["url"] for l in r["link"] if l["relation"] == "next"), None)
```

Results are paged. Follow `link[relation=next]` until it is absent.

## Cautions

- The shared credentials allow read and write, including deletes. Agree on read-only use.
- The connection is plain HTTP, so the password and data are not encrypted in transit. This is acceptable only because the data is synthetic.
- Do not set `build_blaze = false` in Terraform. It deletes the server and all data.
