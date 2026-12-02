# Arthreach platform foundation

Part A demonstrates Care Companion and Command View using Option A. It runs with Python 3.9+ and SQLite from Python’s standard library. Use fictional data and the bundled demo credentials on your local machine.

## Run

From the project directory, start the API in one terminal.

```sh
python3 -B main.py
```

In another terminal, check the initial Arnova count, create a case, and check the count again.

```sh
curl -s http://127.0.0.1:8000/case-counts \
  -H 'Authorization: Bearer demo-arnova-lead'

curl -s http://127.0.0.1:8000/cases \
  -H 'Authorization: Bearer demo-arnova-lead' \
  -H 'Content-Type: application/json' \
  -d '{"country":"Arnova"}'

curl -s http://127.0.0.1:8000/case-counts \
  -H 'Authorization: Bearer demo-arnova-lead'
```

Copy the returned case ID into the close request. On a fresh database, the Arnova count goes from 0 to 1 to 0. Sending the close request twice returns the same closed record and creates one close audit entry.

```sh
curl -s -X POST 'http://127.0.0.1:8000/cases/CASE_ID/close' \
  -H 'Authorization: Bearer demo-arnova-lead'

curl -s http://127.0.0.1:8000/case-counts \
  -H 'Authorization: Bearer demo-arnova-lead'
```

The service creates `arthreach.sqlite3` in the working directory. Set `ARTHREACH_DB` to a fresh file path for an empty demo. If the SQLite CLI is available, inspect the audit trail with:

```sh
sqlite3 -header -column arthreach.sqlite3 \
  'SELECT actor, action, entity_type, record_id, timestamp FROM audit ORDER BY id;'
```

## Access

| Demo bearer token | Read scope | Case writes |
| --- | --- | --- |
| `demo-admin` | All countries | All countries |
| `demo-arnova-lead` | Arnova | Arnova |
| `demo-arnova-auditor` | Arnova | — |
| `demo-belmara-field` | Belmara | Belmara |
| `demo-calduria-lead` | Calduria | Calduria |

## Design

- **Shared records.** `Case` and `CaseCount` inherit from `Record`. SQLite stores both entity types in one table and uses `owning_app` as a discriminator. The table has one copy of the identity, country, audit metadata, and soft-delete columns. A database constraint checks each entity’s fields. Reads and case updates exclude soft-deleted rows.
- **Query-layer authorization.** `scope()` checks the role and supplies parameterized application, country, and soft-delete predicates to the SQL. The close query includes the case ID in the same predicate. Missing and out-of-scope IDs both produce 404 for users with case write permission. Only the projection code writes Command View records.
- **Audit.** Both apps use the same `audit()` function and table. Case creation, case closure, and dashboard refresh each record actor, action, entity type, record ID, and UTC time. This demo audits mutations.
- **Integration.** Care Companion passes a typed `CaseChanged` event to Command View on create and close. The handler recomputes the country’s open-case count from active case records. A single SQLite write transaction commits the case, aggregate, and audit rows together. SQLite serializes these writes, so concurrent closes create one state transition.
- **Contract.** `openapi.json` defines the four operations, common record fields, bearer authentication, and error responses. The running service also serves it at `/openapi.json`.

The demo uses fixed bearer identities, a loopback HTTP server, a single local database, and synthetic case records. Deployment identity, residency, tamper-evident retention, and offline sync belong to the production design. The soft-delete field and query behavior are present. The demo exposes creation and closure as its case mutations.

## Verify

```sh
python3 -B -m unittest -v
```

Tests send HTTP messages through the real request handler using in-memory transport and a temporary SQLite database. They exercise authorization, a concurrent close, aggregate isolation, audit behavior, soft-delete visibility, and rollback on projection failure.
