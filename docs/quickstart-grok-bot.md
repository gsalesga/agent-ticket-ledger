# Quickstart: run the multi-agent ticket system in Grok Bot

This guide reproduces the multi-agent setup around `agent-ticket-ledger`: four agents, each with one job and one database role, sharing one SQLite ledger. It works in Grok Bot or in any agent runtime where an agent can run shell commands.

> All names, prompts and data in this guide are **fictional examples**.

## What you get

| Agent | Instruction file | Database role | Job |
|---|---|---|---|
| Auditable-type catalogue | [`agents/auditable-catalog/AGENTS.md`](../agents/auditable-catalog/AGENTS.md) | `auditable-writer` | Validate and create auditable types, with the owner's approval |
| Template manager | [`agents/template-manager/AGENTS.md`](../agents/template-manager/AGENTS.md) | `template-writer` | Create and publish templates, keep the category tree |
| Ticket creator | [`agents/ticket-creator/AGENTS.md`](../agents/ticket-creator/AGENTS.md) | `ticket-writer` | Create tickets from published templates, close and reopen them, review the ledger |
| Ticket desk | [`agents/ticket-desk/AGENTS.md`](../agents/ticket-desk/AGENTS.md) | `gateway` | The owner's front door: queries, states, signatures, attachments, alarms |

Design notes for each agent are in [`docs/agents/`](agents/README.md).

To see the same steps without agents, run the simulation:

```bash
python3 examples/multi_agent_walkthrough.py
```

## 1. Install the repository on the agents' computer

The four agents must share one computer (or one filesystem), because they share one ledger file. Ask any agent with shell access:

> Clone https://github.com/gsalesga/agent-ticket-ledger.git into your working directory and check that `python3 --version` is 3.10 or newer.

Or do it yourself:

```bash
git clone https://github.com/gsalesga/agent-ticket-ledger.git
cd agent-ticket-ledger
python3 -m agent_ticket_ledger --version
```

Nothing else needs to be installed.

## 2. Create the ledger

```bash
python3 -m agent_ticket_ledger init
python3 -m agent_ticket_ledger seed
python3 -m agent_ticket_ledger verify
```

This creates `ledger-data/ledger.db`, loads the six generic auditable types (`comment`, `task`, `date`, `file`, `signature`, `selection`) and checks the empty ledger. `init` never overwrites an existing database.

## 3. Create the four agents

Create four agents. For each one, paste the contents of its instruction file as the agent's instructions:

1. **Auditable-type catalogue**: paste `agents/auditable-catalog/AGENTS.md`.
2. **Template manager**: paste `agents/template-manager/AGENTS.md`.
3. **Ticket creator**: paste `agents/ticket-creator/AGENTS.md`.
4. **Ticket desk**: paste `agents/ticket-desk/AGENTS.md`.

Then check each agent. Send it:

> From the agent-ticket-ledger repository, run `python3 -m agent_ticket_ledger operations` and tell me which database role you use and which operations you own.

Each agent should answer with its role from the table above.

If your agents do not share a computer, this setup does not work as is: the ledger is a local SQLite file.

## 4. First walkthrough

Send each prompt to the agent named in the heading. Each agent asks for approval before creating a type or publishing a template, so the prompts include the approval.

### Step 1 - Auditable-type catalogue: create a type

> I approve a new auditable type `measurement`: name "Measurement", a numeric `value` and an optional `unit`, states open, resolved and not_applicable. Check it and create it.

Expected: the agent checks for duplicates and creates `measurement` version 1.

### Step 2 - Template manager: publish a template

> Create the category `Engineering`. Then create a draft template `equipment-check` with: `inspect` (task, required), `reading` (measurement, required), `notes` (comment), `approval` (signature, required), default category `Engineering`. Show me the draft.

The agent shows the draft. Then:

> I approve it. Publish `equipment-check` version 1.

Expected: `equipment-check` version 1 is published and can no longer be changed.

### Step 3 - Ticket creator: create a ticket

> Create a ticket from template `equipment-check` titled "Monthly check of unit A".

Expected: a ticket code such as `TIX-000001`, with the four auditables from the template.

### Step 4 - Ticket desk: work, sign and close

> Show me ticket TIX-000001.

> Mark `inspect` as resolved in TIX-000001. Set `reading` to resolved too, and add the comment "Reading within range."

> I approve TIX-000001. Sign `approval` as "Example Owner", then close the ticket with the reason "Check finished".

Expected: the signature is recorded, the ticket is closed, and a premature close before the required auditables were done would have failed with `REQUIRED_PENDING`.

### Step 5 - Ticket creator: review

> Review the ledger with `verify` and run `daily-report`.

Expected: `RESULT: OK - no tampering detected`, and a report showing the closed ticket.

## 5. Keep it running

- Talk to the **ticket desk** for daily work. It handles tickets and auditables and tells you which manager to ask for templates or types.
- Ask the **ticket creator** to run `verify` regularly, for example once a day.
- Back up `ledger-data/` with SQLite's backup API or by copying the directory while no agent is writing.

## Limits to know

- The database enforces **which role** writes each table, but it cannot tell **which agent** runs a command. Role separation between agents relies on their instructions. The logs record every write and the requester, and `verify` detects later edits.
- Approvals are rules in the agents' instructions, not checks in the database.
- There is no visibility flag: every role that can read can read every ticket. Keep private tickets in a separate ledger directory if needed.
