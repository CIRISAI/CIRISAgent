# FSD: What the agent keeps is signed records, the same in every place it runs in

**Status:** built, not released (2026-12-26). The code is on the branches `feature/agent-occurrences` of this
repository, CIRISServer (0.7.10), CIRISEdge (47.9.0) and CIRISPersist (63.7.0). The rule text is on the branch of the
same name of CIRISConstitution. Tracks CIRISAgent#840.

The June 2026 design that stood here (CEG 0.15, one table of unsigned local rows, a map from node types to
dimensions) was never built. It is in this file's git history.

With an older ciris-server wheel the agent works as it did: nothing is recorded, and nothing here applies.

---

## 1. What it is for

One agent can run on several devices of its owner's, each with a SQLite store of its own and no database between them.
What it knows, how it is set, what people have agreed to and who it is are the same on all of them. They travel the
way a person's own content travels between that person's devices: as signed rows placed at `self`, which a node gives
only to nodes of the same person.

Two things follow from it:

- Postgres is no longer needed for an agent to run twice.
- The rules for all this are in Rust, in Persist and in CIRISServer. A Rust brain calls the same functions (section 11).

## 2. Words

| Word | Meaning |
|---|---|
| **place** | One running install of the agent: a home with its own store and its own key. The Constitution calls it an occurrence. |
| **the agent** | Its first key is its identity. Further keys are added to it. |
| **record** | A name with content, kept in every place. Each version of it is one signed row (`file:v1`), sealed to the agent's own keys. |
| **kept** | Said of a node or an edge of the graph that has a record. |

Processes that share one database (`AGENT_OCCURRENCE_ID`) are something else and go on working as before.

## 3. Whose the agent is, and its keys

- Every home's agent has a key of its own. Its owner states that the agent is theirs, and which keys its store can
  open sealed content with. The node writes both by itself wherever the owner's key opens on that home.
- Two homes of one owner run two agents until the owner says otherwise. They say so at the home that is to become a
  place of the other agent (`POST /v1/self/agents/{agent}/places`). From then on its key signs as that agent.
- The owner ends a place from any of their devices, and says whether what the agent wrote there stands. "Start over"
  and "Erase everything" end it too.
- Only the owner can add a key. The new key's own signature shows that it is held, and gives it no authority.

The routes, the kinds of owner request and the case of a home the owner's key never comes to are in CIRISServer,
`FSD/CIRISAGENT_ADOPTION.md`, section 7. The rules are CC 3.3.6 and CC 3.1.3.4.

## 4. What is kept, and what stays in its place

`logic/persistence/models/kept_nodes.py` decides, by the node's type and id:

| State | Where |
|---|---|
| Identity, consent, settings of the agent, memory about topics, people and channels, the edges between them | Kept in every place |
| Measurements, summaries, audit entries, identity snapshots | This place, by their type |
| Notes a service makes about its own running (start and stop, one node per thought, pattern and incident notes) | This place, by the whole form of the id its writer makes |
| Settings of the device: everything in `EssentialConfig`, adapters, MCP servers, model providers and their keys | This place, by the setting's key |
| Tasks, thoughts, correlations, tickets, secrets, the audit chain, Wise Authority certificates, token revocations | This place. They are no graph nodes |
| Traces, the consent to share them, capacity scores | One set for each place: they are read per key |

A node is kept unless the module knows it as a place's own, so nothing the agent memorizes is missing elsewhere without
a sign of it. `test_kept_nodes.py` reads the code and fails when a new writer of nodes has not been entered there.

## 5. A write

`add_graph_node`, `delete_graph_node` and `add_graph_edge` (`logic/persistence/models/graph.py`) are called as before.
For a kept node they call Persist's `agent_graph_put_node`, `agent_graph_forget_node` and `agent_graph_put_edge`, which
write the record and the graph's node in one step.

Where no record can be made, the node is written in this place only and the answer says why: the agent has no owner
yet (`agent_without_owner`), its key's record has ended (`key_record_ended`), rows are still to come (`waiting`), or it
is larger than one row carries (`too_large`, 16 KB). All but the last are made good by section 9.

A node that changed since it was read is refused (`Conflict`); the write reads it again and tries again, five times at
most.

## 6. In the other places

The node in the process brings every record that arrives into the graph of its store. So the brain reads its graph as
it always did. Two linked places have each other's writes after about two seconds.

Some services hold copies of what they once read. The memory service asks the node every five seconds which nodes
other places changed (`AgentGraphWatch`, `ciris_server.agent_graph_changes`) and tells its listeners:

| Listener | What it does |
|---|---|
| Config service | Reads the settings again and tells whoever listens for one that changed, the adaptive filter among them |
| Consent service | Reads consent again, takes up or drops a running decay |
| Runtime | Reads the identity again |

What is built once, at the start, follows at the next start: prompt overrides from the identity, the permitted
actions, the behaviour in the cognitive states. The log says so.

## 7. The same thing in two places at once

| What happened | What it comes to |
|---|---|
| Two places changed one node without knowing of each other | Of each attribute, the value set last stands. Attributes only one of them set are both there |
| One place changed a node, the other forgot it | It is forgotten, however long the first was away |
| It was written again after the forgetting had arrived | It is there |
| A new place had set itself up before its key was added | What the agent says stands. What only the new place had is added |
| An edge | Never changes once it is there |

Every place comes to the same result, in whatever order the rows arrive.

**Forgetting** removes the content in every place, and with it the keys to all versions of it. What stays is a signed
row that says that something was forgotten, without its name.

## 8. What is decided once

Wakeup and shutdown. Processes on one database go on using the shared task (`models/tasks.py`). Before that,
`logic/processors/support/decided_once.py` asks the node who decides (`ciris_server.agent_who_decides`):

- **here**: this place does. It tells the others what it came to (`agent_has_decided`).
- **elsewhere**: another place is at it. This one waits and asks again.
- **decided**: it is done. An agreement holds for an hour, as it does on one database. An objection to a shutdown
  answers the places that were waiting for it, with the agent's reason, and each puts it on its own audit trail.

Each place writes that it is deciding, waits four seconds for what others wrote before it, and the earliest decides.
A node that was started just now first gives the others up to fifteen seconds to be linked to it. This is no lock.
Places that cannot reach each other each decide, and so does one that has waited five minutes. A wakeup or a shutdown
that fails in one place is left to another. An emergency shutdown asks nobody.

Where no other place is linked nobody waits. What was decided is written all the same, and a place that is started
later reads it. Where the agent runs in one place nothing is written at all.

## 9. Moving an existing agent

There is no switch, no second write path and no separate migration run. At every start, and whenever the node names
another agent than before, everything that is kept is put once more (`models/agent_graph.py`). What a record already
says is not written again.

So the same step

- moves the graph of an agent from before,
- records what was written while no record could be made,
- and makes a home that was an agent of its own a place of the agent it was added to.

The graph tables stay what the agent reads, so an earlier release starts on the same store. What it writes then is
recorded when a newer one starts again.

Two processes on one Postgres can be moved apart in this order: give the agent an owner in one of them, start the
other on a store of its own with a key of its own, and add that key.

## 10. What it costs, and where it ends

- One signed row for each write of a kept node, and one of about 5.5 KB for each further place. A day after a version
  was replaced, its bytes are dropped in every place; a withdrawal of about 4 KB stays.
- Adding a place gives it the keys to all records once.
- A node over 16 KB stays where it was written and can differ between places from then on. The adaptive filter keeps
  its profiles of people in a setting of their own for this reason; it reaches the limit at about twenty people.
- A secret named in a node stays in the secrets store of the place that has it.
- A consent withdrawn in one place while another, out of reach, extends it: of each attribute the later one stands.
- The agent's first key cannot be ended alone. If it is revoked, every place ends with it.
- An agent must renew its key's record within 365 days. The node does it.
- Wise Authority approval for changing identity is asked where the change is made. It is not checked again elsewhere.

## 11. What is in Rust now

A brain in Rust on CIRISServer's `Adapter` trait (CIRISAgent#1351) finds these there and has nothing to port for them:

| Function | Where |
|---|---|
| Who may sign as the agent, which rows count, sealing, merging, forgetting, clearing | Persist, `ask::{agent_keys, agent_records}`, `graph::records` |
| Put and forget a node, an edge or a record of any name | Persist, `Engine::{agent_graph_put_node, agent_graph_put_edge, agent_graph_forget_node, agent_record_put, agent_record_read, agent_record_forget}` |
| Bring the graph up to date, wake the mesh, say what changed | CIRISServer, `agent_state` |
| Places: add, list, end; what the owner has to sign | CIRISServer, `agent_places`, `agent_requests` |
| Who decides | CIRISServer, `agent_decisions` |

Left in Python, and to be written again in a Rust brain: which nodes are kept (section 4), putting everything once more
(section 9), and dropping copies held in memory (section 6).

## 12. What shows it

`tools/qa_runner/two_places.py` runs the whole thing: two agents, each with a home and a SQLite store of its own, in two
networks with one cable between them. It does over HTTP what the app does, pulls the cable, restarts and stops both,
and compares what is kept in the two stores. It needs a ciris-server with this in it, so CI can run it only once one is
released. Until then CI has these:

| #840, "Done when" | Shown by |
|---|---|
| A memory written on one is recalled on the other | CIRISServer `tests/agent_places_v62.rs`: two nodes, each with its own SQLite store, over a real mesh. CIRISEdge `live_agent.rs` |
| A config change on one is in force on the other | The same path. That the services take it up: `test_following_other_places.py`, with a scripted node |
| Consent granted or withdrawn on one is honoured on the other; an erasure removes the content on the other | As above; Persist `tests/agent_records.rs` (no byte of it is left in either store) |
| Wakeup and shutdown are each decided once | `tests/agent_places_v62.rs`; the brain's side: `test_decided_once.py` |
| One is offline, comes back, and both hold the same | Persist `tests/agent_records_time.rs`, with the clock moved by days |
| The same item edited on both at once ends in the documented outcome | Persist `tests/agent_records.rs` |
| A database from a running two-occurrence agent migrates and reads back the same | **Not shown.** `test_agent_graph_records.py` puts a store made by the tests again. It has not been run on a copy of a real one |

## 13. Open

1. **A run on a real database**, before a release: how many nodes are kept, how often they are written, how long the
   first start takes.
2. **Who reads the agent's records.** They are sealed to the agent's own keys. Its owner's nodes carry them and cannot
   open them. CC 4.4.3.19 had said that the person's app can. Giving the owner a key as well needs no new form.
3. **Tickets, secrets, the audit chain, certificates and token revocations** stay in their place for now.
4. **Consent rows on the wire** (CIRISAgent#1038). A person's own consent row is signed with their key. What is kept here
   is the agent's note of what someone without a key agreed to.
5. **Postgres** can leave Persist once the running two-occurrence agent has been moved.
6. **The multi-occurrence QA module** still starts its runtimes on one Postgres.
