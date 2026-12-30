# FSD: What the agent keeps is signed records, the same in every place it runs in

**Status:** part of 3.1.5 (2026-12-28), with CIRISServer 0.7.11, CIRISEdge 47.11.0 and CIRISPersist 63.9.0. The rule
text is on the branch `feature/agent-occurrences` of CIRISConstitution. Tracks CIRISAgent#840.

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
| **record** | A name with content, kept in every place. Each version of it is one signed row (`file:v1`), sealed to the agent's own keys. The agent gives its owner's devices the key too, so its owner can read it and take it back. |
| **kept** | Said of a node or an edge of the graph that has a record. |

Processes that share one database (`AGENT_OCCURRENCE_ID`) go on working as before. Each has a home and so a key of its
own, which makes them two agents on one graph as far as the records go. Section 9 says how they become two places of
one agent.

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
| Config service | Reads the settings again and tells whoever listens for one that changed, the adaptive filter among them. One that is gone is told as a value that holds nothing |
| Consent service | Reads consent again, takes up or drops a running decay, forgets here whom another place has forgotten, and follows who owns the agent |
| Runtime | Reads the identity again |

**What is gone is not written again from memory.** The agent can forget something in another place, and its owner can take
a record back. Whoever holds a copy lets go of it then. The adaptive filter begins anew, and a stop does not write an
identity that the graph has no more.

What is built once, at the start, follows at the next start: prompt overrides from the identity, the permitted
actions, the behaviour in the cognitive states. The log says so.

## 7. The same thing in two places at once

| What happened | What it comes to |
|---|---|
| Two places changed one node without knowing of each other | Of each attribute, the value set last stands. Attributes only one of them set are both there |
| One place changed a node, the other forgot it | It is forgotten, however long the first was away |
| It was written again after the forgetting had arrived | It is there |
| A new place had set itself up before its key was added | What the agent says stands. What only the new place had is added |
| A place was started over and its owner added it again, as a device and as a place | The same: what the agent says stands, what the place set up anew does not |
| A place was ended, went on as an agent of its own, and was added again | The same |
| An edge | Never changes once it is there |
| Somebody withdrew their consent in one place, and another renewed it before it had heard of that | The withdrawal stands. An agreement says when its person last agreed, and a renewal changes only its end |
| Somebody wrote in one place only, and their 14 days ran out by the records of the other | Nothing. Only the place where they wrote last lets their time run out (`governance/consent/forgetting.py`) |

Every place comes to the same result, in whatever order the rows arrive.

**Start over on a device that was added, not on the one that holds the person's key.** That one cannot be added again,
because no other device can sign for the person. Claimed with its own key it is theirs, but with ciris-server 0.7.11, as
with those before it, their devices do not find each other then, with an agent or without one (CIRISServer#1161).

**Forgetting** removes the content in every place, and with it the keys to all versions of it. What stays is a signed
row that says that something was forgotten, without its name.

## 8. What is decided once

Wakeup and shutdown. Processes on one database go on using the shared task (`models/tasks.py`). Before that,
`logic/processors/support/decided_once.py` asks the node who decides (`ciris_server.agent_who_decides`):

- **here**: this place does. It tells the others what it came to (`agent_has_decided`).
- **elsewhere**: another place is at it. This one waits and asks again.
- **decided**: it is done. An agreement holds for an hour, as it does on one database. An objection to a shutdown
  answers the places that were waiting for it, with the agent's reason, and each puts it on its own audit trail.

Each place writes that it is deciding, tells the owner's linked nodes so, and hears in their answers what the other
places said. The earliest decides. What it came to is told in the same way, so a place that stops right after it has
decided leaves nobody waiting. The rows say the same and last; telling is there because rows take seconds to cross, up
to ten when several places start at once on a slow device. A linked node that gives no answer in eight seconds is not
waited for any longer. A node that was started just now first gives the others up to fifteen seconds to be linked to it.

This is no lock. Places that cannot reach each other each decide, and so does one that has waited five minutes, or one
whose clock is more than five minutes from the others'. A wakeup or a shutdown that fails in one place is left to
another. An emergency shutdown asks nobody.

Where no other place is linked nobody waits. What was decided is written all the same, and a place that is started
later reads it. Where the agent runs in one place nothing is written at all.

## 9. Moving an existing agent

There is no switch, no second write path and no separate migration run. Everything that is kept is put once more
(`models/agent_graph.py`) when the node names an agent that it was not put as here, after an update of the agent, and
after something has stayed out of the records. What a record already says is not written again. When it is through, that
is written down, and the next start does not begin anew.

It takes place beside everything else: first who the agent is and what people have agreed to, then its settings and whom
it knows, then the rest. After each node it rests for as long as that took.

So the same step

- moves the graph of an agent from before,
- records what was written while no record could be made,
- and makes a home that was an agent of its own a place of the agent it was added to.

**There is no way back on the same store.** The first start brings the store to the form of Persist 63.9.0, and an
earlier ciris-server refuses to open it. Whoever wants to be able to go back keeps a copy of the data folder, or of the
database, from before the update.

### Two processes on one PostgreSQL

`tools/qa_runner/two_places_from_one_database.py` makes such a pair with the released agent and does what follows.

1. **Both processes need an owner, the same one.** An agent does not run on a node that nobody owns. The first is
   claimed as in the wizard. The first claim of a store is then taken, so the second is added as a device of the same
   person's, by code. That works on the shared database, with CIRISServer 0.7.9 too.
2. **Update both**, still on the database.
3. **Stop the second for good, then start the first once more.** Until now each process kept records under its own key.
   At this start the first puts into its records what the second wrote last.
4. **Set the second up anew**: a new home with a SQLite store, added as a device of the person's, and made a place of
   the first's agent. Wait until it has everything.
5. **Start the first over** (`POST /v1/system/data/reset-account`, "Start over" in the app). Its data folder has to go,
   for it holds stores that are sealed with a key from the database. Its own keys stay. Then take `CIRIS_DB_URL` out of
   its environment, start it, and claim it as the same person. It gets everything back from the second.

**Step 5 does not work with ciris-server 0.7.11** (section 7: the first home holds the person's key, and does not find
the second again: CIRISServer#1161). It did with the branches of 2026-12-27. Stay on the database until it is mended.

After that nothing uses the database. What it held besides the kept nodes stays behind in it: tasks, thoughts,
correlations, tickets, secrets, the audit chain, certificates of Wise Authorities, token revocations, and the accounts
of others who sign in. **There is no copy of these yet.** Whoever needs one of them has to bring it over before the
database goes.

Do steps 3 to 5 soon after step 2. On PostgreSQL a write of a kept node asks the database some 150 questions one after
the other, 290 with a second place, and every row that arrives about two thousand. With the database on the same
machine that is not felt. On another machine every question costs a round trip.

### Another owner

Another owner is handed none of what the agent kept (CC 6.1.5.3). The node takes it out of the graph, in every place.
What this place has beside the graph goes with it (`governance/consent/former_owner.py`): tasks, thoughts, chat rows, the
archive, keys from messages, the services' notes. The place writes down who owns the agent, so that this is made good
when the process ends in between. A name that reads otherwise deletes nothing.

The changes to the agent's identity that a Wise Authority approved would go along to the new owner, each as a record of
its own with the bytes that were approved. Those records are not written yet, so today the agent begins from its template
there. No app offers to hand an agent on.

## 10. What it costs, and where it ends

- One signed row for each write of a kept node, and one of about 5.5 KB for each further place. A day after a version
  was replaced, its bytes are dropped in every place; a withdrawal of about 4 KB stays.
- Adding a place gives it the keys to all records once.
- A node over 16 KB stays where it was written and can differ between places from then on. The adaptive filter keeps
  its profiles of people in a setting of their own for this reason; it reaches the limit at about twenty people.
- A secret named in a node stays in the secrets store of the place that has it.
- The agent's first key cannot be ended alone. If it is revoked, every place ends with it.
- A home restored from an older copy of its store is not given what it wrote after that copy was made, and its next
  write of such a node replaces it in every place. A home that is copied and then run twice is one place to the
  others, and the two copies overwrite each other. Add a new home instead.
- Two processes on one database that also share a home share its key. Of two changes that they make to one node within a
  few milliseconds of each other, one can be lost.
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
networks with one cable between them. It does over HTTP what the app does, pulls the cable, starts one place over,
restarts and stops both, and compares what is kept in the two stores. `two_places_from_one_database.py` makes a pair on
one PostgreSQL with the released agent and moves it as section 9 says. Both need a ciris-server with this in it, so CI
can run them only once one is released.

With ciris-server 0.7.11 as it is built for 3.1.5 (2026-12-28), two new homes: 28 of 28, "started over" on the added
device. Moving 2,250 nodes took a home 72 seconds at half a processor core and 21 MB; 116 nodes took four seconds.

Both were run before with the branches of 2026-12-26 and 27 (Linux, all on one machine):

| Run | Outcome |
|---|---|
| Two new homes | 28 of 28 checks. A change was on the other within 1 to 6 seconds |
| The first home made by the released agent (3.1.3, ciris-server 0.7.9), then updated | 28 of 28 |
| The cable out for an hour | 22 of 22, before the chapter "started over" was added. What was written meanwhile was on the other 12 seconds after the cable was in again |
| The way off one PostgreSQL (section 9) | 19 of 19, before CIRISPersist's last change, which halved what a write costs there. The new home held what the database held after 4.6 minutes |

Until a ciris-server with this in it is released, CI has these:

| #840, "Done when" | Shown by |
|---|---|
| A memory written on one is recalled on the other | CIRISServer `tests/agent_places_v62.rs`: two nodes, each with its own SQLite store, over a real mesh. CIRISEdge `live_agent.rs` |
| A config change on one is in force on the other | The same path. That the services take it up: `test_following_other_places.py`, with a scripted node |
| Consent granted or withdrawn on one is honoured on the other; an erasure removes the content on the other | As above; Persist `tests/agent_records.rs` (no byte of it is left in either store) |
| Wakeup and shutdown are each decided once | `tests/agent_places_v62.rs`; the brain's side: `test_decided_once.py` |
| One is offline, comes back, and both hold the same | Persist `tests/agent_records_time.rs`, with the clock moved by days |
| The same item edited on both at once ends in the documented outcome | Persist `tests/agent_records.rs` |
| A database from a running two-occurrence agent migrates and reads back the same | `two_places_from_one_database.py` only, and only with a pair that it made itself. **It has not been run on a copy of a real one** |

## 13. Open

1. **A run on a real database**, before a release: how many nodes are kept, how often they are written, how long the
   first start takes.
2. **A page for the owner.** Their devices can read what the agent keeps and take it back (Persist, `owner_agent_records`
   and `owner_agent_record_withdraw`). No route of the node and no page of the app does it yet.
3. **Tickets, secrets, the audit chain, certificates and token revocations** stay in their place for now.
4. **Consent rows on the wire** (CIRISAgent#1038). A person's own consent row is signed with their key. What is kept here
   is the agent's note of what someone without a key agreed to.
5. **Postgres** can leave Persist once the running two-occurrence agent has been moved, and what else of it is wanted
   has been brought over (section 9).
6. **The multi-occurrence QA module** still starts its runtimes on one Postgres.
