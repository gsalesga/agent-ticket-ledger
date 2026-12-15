# agent-ticket-ledger

[![CI](https://github.com/gsalesga/agent-ticket-ledger/actions/workflows/ci.yml/badge.svg)](https://github.com/gsalesga/agent-ticket-ledger/actions/workflows/ci.yml)

**An auditable, single-writer ticket ledger for multi-agent systems.**
Pure Python 3.10+ standard library and SQLite (with the JSON1 functions, built in since SQLite 3.38). Zero dependencies.

When several AI agents share one source of truth, the hard part is not storing tickets. The hard part is knowing, later, **who changed what, under which authority, and that nobody quietly rewrote history.** `agent-ticket-ledger` gives every table exactly one writer, enforced by SQLite itself. It also keeps tamper-evident, hash-chained logs and checks every request against a JSON contract before it touches the database.

> Status: **v0.1.0**, an early but fully tested reference implementation (77 unit tests).

## Run it as a multi-agent system

The repository includes everything needed to run four cooperating agents around one ledger, in Grok Bot or any agent runtime with a shell:

| Agent | Drop-in instructions | Database role |
|---|---|---|
| Auditable-type catalogue | [`agents/auditable-catalog/AGENTS.md`](agents/auditable-catalog/AGENTS.md) | `auditable-writer` |
| Template manager | [`agents/template-manager/AGENTS.md`](agents/template-manager/AGENTS.md) | `template-writer` |
| Ticket creator | [`agents/ticket-creator/AGENTS.md`](agents/ticket-creator/AGENTS.md) | `ticket-writer` |
| Ticket desk | [`agents/ticket-desk/AGENTS.md`](agents/ticket-desk/AGENTS.md) | `gateway` |

1. Follow the [quickstart for Grok Bot](docs/quickstart-grok-bot.md): install the repo, create the ledger, create the four agents with those files, and run a first walkthrough with the exact prompts.
2. Or replay the same steps without agents: `python3 examples/multi_agent_walkthrough.py` (fresh temporary ledger, ends with `verify` OK).

## Why

- **Single-writer isolation, enforced by the database.** Each connection is bound to a role through `sqlite3.Connection.set_authorizer`. If a role writes a table it does not own, SQLite refuses while it is still preparing the statement. That holds even when the engine itself has a bug.
- **Tamper-evident history.** Each writer appends to its own log. Every row is chained with SHA-256 to the previous one. `verify` recomputes the chains and points at the exact row that was edited, inserted or deleted.
- **Append-only by construction.** Triggers block `UPDATE`/`DELETE` on logs and signatures, on published templates and on other immutable records. They work even for someone who opens the file without the engine.
- **Computed, not stored.** A ticket's status (`in_progress`, `paused`, `ready_to_close`, `closed`, `cancelled`) and its last activity come from the `v_tickets` view at read time. No role ever has to write into another role's table to keep them in sync.
- **Contract-first.** Envelopes, responses and the payload of every operation are JSON Schema files. A small stdlib validator checks them before anything runs.
- **Atomic and rehearsable.** A `batch` is all-or-nothing in one transaction. `--dry-run` runs every check and then rolls everything back.

## Architecture

```mermaid
flowchart LR
    subgraph Agents["Agents (fictional)"]
        A["AgentA"]
        B["AgentB"]
        R["ReviewerBot"]
        H["Human via gateway"]
    end

    A -- "envelope (JSON)" --> E
    B -- "envelope (JSON)" --> E
    R -- "envelope (JSON)" --> E
    H -- "envelope (JSON)" --> G["gateway role<br/>(owns no table, delegates)"] --> E

    E["Engine<br/>1. validate contract<br/>2. resolve owning role<br/>3. one transaction<br/>4. commit / rollback"]

    E -- "authorizer: ticket-writer" --> TW
    E -- "authorizer: auditable-writer" --> AW
    E -- "authorizer: template-writer" --> PW

    subgraph DB["SQLite (WAL, foreign keys ON)"]
        TW["tickets<br/>ticket_categories<br/>tickets_log 🔗"]
        AW["auditable_types<br/>ticket_auditables<br/>attachments · signatures · alarms<br/>auditables_log 🔗"]
        PW["templates<br/>categories<br/>templates_log 🔗"]
        V["v_tickets view<br/>(computed status)"]
    end

    TW --> V
    AW --> V
```

| Role | Writes (and only these) |
|---|---|
| `ticket-writer` | `tickets`, `ticket_categories`, `tickets_log` |
| `auditable-writer` | `auditable_types`, `ticket_auditables`, `attachments`, `signatures`, `alarms`, `auditables_log` |
| `template-writer` | `templates`, `categories`, `templates_log` |
| `gateway` | nothing. It may read everything and *delegates* each write to the owning role, recorded as `_meta.via` |
| `admin` | nothing. It only creates the schema (`init`) and runs `verify` |

Some operations need more than one owner. `ticket.create`, for example, inserts the ticket and then its template auditables. The engine switches the connection's authorizer to the next owner **inside the same transaction**, and each owner logs to its own chain.

**Vocabulary.** A *ticket* is the case (`TIX-000001`, title, requester). An *auditable* is a tracked item inside a ticket: a task, comment, date, file or signature, each with its own state, alarms and attachments. A *template* decides which auditables a ticket gets when it is created.

## Quickstart

```bash
git clone https://github.com/gsalesga/agent-ticket-ledger.git
cd agent-ticket-ledger

# Run the fictional end-to-end demo (temporary directory, cleaned up afterwards)
python3 examples/fictional_workflow.py

# Or drive it yourself
export ATL_DIR=./ledger-data
python3 -m agent_ticket_ledger init
python3 -m agent_ticket_ledger seed
python3 -m agent_ticket_ledger exec --actor template-writer --file contracts/examples/template.create.json
python3 -m agent_ticket_ledger exec --actor template-writer --json '{"contract_version":"1.0","id":"publish-0001","operation":"template.publish","requester":{"kind":"agent","id":"ReviewerBot"},"payload":{"name":"bug-triage","version":1}}'
python3 -m agent_ticket_ledger exec --actor ticket-writer --dry-run --json '{"contract_version":"1.0","id":"create-0001","operation":"ticket.create","requester":{"kind":"agent","id":"AgentA"},"payload":{"template":{"name":"bug-triage"},"title":"Fictional bug"}}'
python3 -m agent_ticket_ledger verify
python3 -m agent_ticket_ledger daily-report

# Tests
python3 -m unittest discover -s tests -v
```

`python3 ticket_ledger.py <command>` is an equivalent entry point. After `pip install .`, an `agent-ticket-ledger` command is available too.

## CLI reference

| Command | What it does |
|---|---|
| `init [--schema FILE]` | Creates a new database from `schema.sql` (WAL, foreign keys on). Never overwrites an existing file. |
| `seed [--file FILE]` | Loads the 6 generic auditable types (`comment`, `task`, `date`, `file`, `signature`, `selection`). Safe to run more than once. |
| `exec --actor ROLE (--file F \| --json S) [--dry-run]` | Executes one envelope and prints the JSON response. If `--file` is `-` or missing, the envelope is read from stdin. |
| `batch --actor ROLE --file F [--dry-run]` | Executes a `batch` envelope atomically: if any step fails, nothing is written. |
| `verify [--json]` | Recomputes the hash chains and runs SQLite `integrity_check` and `foreign_key_check`. Also checks signature fingerprints and attachment SHA-256s. |
| `validate-contracts [--file F ...] [--json]` | Checks every schema and the operation catalogue (envelope ⇄ files ⇄ engine), and validates the examples. |
| `daily-report [--today YYYY-MM-DD] [--json]` | Read-only report: totals by computed status, open tickets, due or overdue alarms, and chain health. A template can hide its tickets from the report (`daily_report`: `always` by default, `with_alarm` or `never`). |
| `operations` | Lists every operation and its owning role. |

**Common options:** `--db FILE`, `--dir DIR` (`DIR/ledger.db` plus `DIR/attachments/`) and `--contracts DIR`.
**Environment variables:** `ATL_DB`, `ATL_DIR`, `ATL_ACTOR`, `ATL_CONTRACTS`, `ATL_SCHEMA`, `ATL_SEED`.
**Exit codes:** `0` ok, `1` operation error, `2` invalid input, `3` tampering or corruption detected by `verify`.

### Operations

| Owner | Operations |
|---|---|
| `template-writer` | `category.create`, `template.create`, `template.publish` (publishing retires the previous published version automatically; there is no manual retire) |
| `ticket-writer` | `ticket.create`, `ticket.update`, `ticket.close`, `ticket.reopen`, `ticket.cancel`, `ticket.categorize` |
| `auditable-writer` | `auditable_type.create`, `auditable.add`, `auditable.set_state`, `auditable.select`, `auditable.comment`, `auditable.sign`, `auditable.revoke_signature`, `auditable.schedule_alarm`, `auditable.attach`, `auditable.delete` |
| any role (read) | `ticket.view`, `ticket.list`, `ticket.export` (bulk read from one consistent snapshot) |
| per step | `batch` |

Every request uses the same envelope:

```json
{
  "contract_version": "1.0",
  "id": "req-7f3c2a9e1b",
  "operation": "auditable.set_state",
  "requester": { "kind": "agent", "id": "AgentB" },
  "payload": { "ticket": "TIX-000001", "key": "reproduce", "state": "resolved", "expected_state": "open" }
}
```

The `id` is an idempotency key: the same request is never executed twice (`DUPLICATE_REQUEST`). `expected_state` gives optimistic concurrency: if someone else changed the item first, the request fails with `CONFLICT`.

## Integrity guarantees

| Guarantee | Mechanism | Tested in |
|---|---|---|
| One table, one writer | `set_authorizer` per connection and role; DDL, `ATTACH` and dangerous PRAGMAs denied | `tests/test_authorizer.py` |
| Logs are append-only | `BEFORE UPDATE/DELETE` triggers on the three logs | `tests/test_append_only.py` |
| History is tamper-evident | SHA-256 chain per log (`hash = sha256(hash_prev + "\|" + canonical_json(row))`) | `tests/test_hash_chain.py` |
| Signatures cannot be forged or silently removed | Immutable rows, one-time revocation, SHA-256 fingerprint | `tests/test_append_only.py` |
| Attachments are content-addressed | SHA-256 recorded on upload and rechecked by `verify` | `tests/test_hash_chain.py` |
| Published templates never change | Trigger; publish a new version instead | `tests/test_append_only.py` |
| Requests are all-or-nothing | One `BEGIN IMMEDIATE` transaction per request or batch | `tests/test_batch.py` |
| Dry runs leave no trace | Full execution followed by `ROLLBACK` and removal of copied files | `tests/test_dry_run.py` |
| Status cannot drift | Computed by `v_tickets`, never stored | `tests/test_view_status.py` |
| Contracts are enforced | Stdlib JSON Schema validator; catalogue cross-check | `tests/test_contracts.py` |

**Threat model, honestly stated.** The authorizer protects against agents and code that use the engine. The triggers protect against careless direct access. Someone with raw write access to the file *can* drop a trigger and edit rows. The hash chain then makes that edit **detectable**, not impossible. Deleting the *newest* rows of a log leaves a shorter chain that is still valid. To catch that too, store the head hashes that `verify --json` prints somewhere outside the database (a commit, a notarisation service, or a message to a separate channel).

## Repository layout

```
agent_ticket_ledger/   engine (operations), db (roles + authorizer), chain (SHA-256),
                       schema_validator (stdlib JSON Schema), contracts, report, cli
schema.sql             tables, v_tickets view, append-only triggers
seed/                  auditable_types.json (6 generic types)
contracts/             envelope, response, operations/*.schema.json, examples/
examples/              fictional_workflow.py + fictional_workflow.json,
                       multi_agent_walkthrough.py (four agents' steps through the CLI)
agents/                drop-in instruction files, one AGENTS.md per agent
tests/                 unittest suite (64 tests)
docs/agents/           design notes for the agents around the ledger (Markdown)
docs/quickstart-grok-bot.md  step-by-step multi-agent setup and first walkthrough
ticket_ledger.py       convenience entry point
```

## Agents around the ledger

How the ledger is used in a real multi-agent setup built with Grok Bot, with generic, anonymised agent instructions:

- [Agents around the ledger](docs/agents/README.md): the full system, from auditable types and templates to tickets and daily review, and how agents map to the single-writer roles.
- [Template manager agent](docs/agents/template-manager.md)
- [Auditable-type catalogue agent](docs/agents/auditable-catalog.md)
- [Ticket creator agent](docs/agents/ticket-creator.md)
- [Ticket desk agent](docs/agents/ticket-desk.md)

## Fictional data notice

Everything in `examples/`, `contracts/examples/` and `tests/` is **fictional**. The agents (`AgentA`, `AgentB`, `ReviewerBot`), the cases (`bug-triage`, `onboarding`) and the people and teams in them are made up. They do not describe any real person, company or system.

## Origin

This project is a generalised, open-source rewrite of the design behind a ticket system I run with a team of cooperating AI agents built with Grok Bot. Private data, organisation-specific rules and integrations were removed. The architecture is kept: single writers, hash-chained logs, computed status and contract-first envelopes.

## License

MIT. See [LICENSE](LICENSE).

## Suggested topics

`ai-agents` · `multi-agent` · `sqlite` · `audit-log` · `python` · `grok-bot` · `json-schema`
