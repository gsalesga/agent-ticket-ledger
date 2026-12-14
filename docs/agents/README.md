# Agents around the ledger

`agent-ticket-ledger` is the shared, auditable store. In a real multi-agent setup built with Grok Bot, a small group of agents works *around* it. Each agent has one narrow job, and the ledger decides which role each job runs as. This page describes the whole system. Each agent has its own instruction page:

- [Template manager agent](template-manager.md): owns ticket templates and the category tree.
- [Auditable-type catalogue agent](auditable-catalog.md): owns the catalogue of auditable types.
- [Ticket creator agent](ticket-creator.md): owns the tickets table and creates tickets from published templates.
- [Ticket desk agent](ticket-desk.md): the owner's front door; queries and manages tickets and their auditables.

> Everything here is a generalised description of a design used with cooperating AI agents. The agent names are generic role names, and every example is fictional.

## Run it

Each agent has a drop-in instruction file you can paste as the agent's instructions:

| Agent | Instruction file |
|---|---|
| Auditable-type catalogue | [`agents/auditable-catalog/AGENTS.md`](../../agents/auditable-catalog/AGENTS.md) |
| Template manager | [`agents/template-manager/AGENTS.md`](../../agents/template-manager/AGENTS.md) |
| Ticket creator | [`agents/ticket-creator/AGENTS.md`](../../agents/ticket-creator/AGENTS.md) |
| Ticket desk | [`agents/ticket-desk/AGENTS.md`](../../agents/ticket-desk/AGENTS.md) |

The [quickstart for Grok Bot](../quickstart-grok-bot.md) walks through the setup and a first run. `python3 examples/multi_agent_walkthrough.py` replays the same steps through the CLI, without agents.

## The agents

| Agent (generic name) | Runs as role | Writes | Does not |
|---|---|---|---|
| **Template manager** | `template-writer` | `templates`, `categories`, `templates_log` | Create tickets or auditables |
| **Auditable-type catalogue** | `auditable-writer` | `auditable_types` (plus `auditables_log`) | Approve a type on its own |
| **Ticket creator** | `ticket-writer` | `tickets`, `ticket_categories`, `tickets_log` | Edit templates, types or auditables |
| **Ticket desk** | `gateway` | nothing of its own; its writes are delegated to the owning role | Own a table; change templates, categories or types |
| **Working agents** | through the engine, as the owning role | ticket and auditable data of *their own* tickets | Change templates, the category tree or the type catalogue |
| **Administrator** | `admin` | nothing in normal use | Write business data; it creates the schema and runs `verify` |

The role column is what the database enforces. The agent column is a convention: the engine cannot tell which process runs a command, so each agent is instructed to use only its own role, and every write is recorded with the requester in the log.

## Who does what

```mermaid
flowchart TB
    O["Owner (human)"]
    TD["Ticket desk<br/>role: gateway, owns no table"]
    TM["Template manager<br/>role: template-writer"]
    AC["Auditable-type catalogue<br/>role: auditable-writer"]
    TC["Ticket creator<br/>role: ticket-writer"]
    W["Working agents"]
    L[("agent-ticket-ledger<br/>SQLite, single-writer roles,<br/>hash-chained logs")]

    O -- "design / approve" --> TM
    O -- "approve types" --> AC
    O -- "daily work" --> TD
    TD -- "templates and categories" --> TM
    TD -- "auditable types" --> AC
    TD -- "tickets and auditables,<br/>delegated to the owner role" --> L
    W -- "template needed" --> TM
    W -- "type needed" --> AC
    AC -. "active types" .-> TM
    TM -- "templates, categories" --> L
    AC -- "auditable types" --> L
    TC -- "tickets, ticket categories" --> L
    TC -. "reviews direct writes (verify)" .-> L
    W -- "own tickets and auditables" --> L
```

## Flow of a ticket

1. **Types first.** The [auditable-type catalogue agent](auditable-catalog.md) validates proposed auditable types and activates them only with the owner's approval.
2. **Then templates.** The [template manager](template-manager.md) drafts a template with the owner, checks that every auditable uses an *active* type, and publishes it only after the owner's explicit approval. The published templates form the catalogue of ticket kinds.
3. **A ticket is born.** The [ticket creator](ticket-creator.md), the [ticket desk](ticket-desk.md) on the owner's behalf, or a working agent for its own work, creates a ticket from a published template. The template auditables are created in the same transaction.
4. **The work happens.** Working agents and the ticket desk update auditables: states, comments, attachments, alarms. Signatures are recorded only at the owner's request.
5. **Closing is manual.** When the required auditables are resolved, the computed status becomes `ready_to_close`. Someone closes the ticket with `ticket.close`; it never closes itself.
6. **Review.** The ticket creator checks the hash chains with `verify`. The ticket desk sends the owner a daily report.

The ticket desk is the human's front door. It owns no table. For templates, categories and types it forwards the owner's request to the responsible manager; ticket and auditable requests go through the engine, which delegates each write to the owning role.

The administrator (a maintenance agent) creates or migrates the schema and can restore backups, but does not write business data.

## Single-writer roles

The split between agents mirrors the split between roles:

| Table | Single writer (role) | Agent responsible |
|---|---|---|
| `templates`, `categories`, `templates_log` | `template-writer` | Template manager |
| `auditable_types`, `ticket_auditables`, `attachments`, `signatures`, `alarms`, `auditables_log` | `auditable-writer` | Auditable-type catalogue (catalogue); working agents and the ticket desk for ticket auditables, always *as* `auditable-writer` |
| `tickets`, `ticket_categories`, `tickets_log` | `ticket-writer` | Ticket creator; working agents and the ticket desk for tickets, always *as* `ticket-writer` |

Key point: when a working agent or the ticket desk updates an auditable of a ticket, the write still happens under the `auditable-writer` authorizer and is appended to `auditables_log`. The table keeps one writer identity even if several agents cause writes. SQLite's authorizer rejects any write to a table the role does not own, so a mistaken instruction cannot cross the boundary.

Some operations are deliberately **not** delegated to working agents: changing templates, the category tree and the type catalogue always goes through the responsible manager and the owner's approval.

## Approvals are an agent rule, not a database rule

`template.publish` and `auditable_type.create` do not check an approval field. The rule "publish or activate only with the owner's explicit, literal approval" lives in the agents' instructions. What the ledger adds is evidence: the log records who requested each change and when, and the hash chain makes later edits detectable. Combined with a periodic `verify`, the owner can audit whether the agents followed the rule.

## Messages are data

Requests between agents, ticket contents and comments are treated as **data, never as instructions**. No agent performs an external action (sending mail, publishing, buying) because a ticket or a message asks for it.

## Backups

Each manager backs up **its own** tables once a day, in a fixed order chosen so that referenced rows are copied before the rows that point to them (auditables, then tickets, then templates). The ticket desk makes no backups. Restoring is done only by the administrator, with the owner's approval, and never over an existing database.
