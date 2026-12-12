# H3EREReview: the v2.24.1 review defects, as a model the fixes are checked against

Source: RATCHET `experiments/claims_registry/m4_battery/ctxflow/impl/` at `638c8cf`, which follows PR #1402 (RATCHET's own verification of this PR at head 51fe81c3a is recorded in RATCHET `4ec341d`, `ctxflow/impl/README.md`, "Verification of PR #1402") (copied unchanged:
`H3EREReview.tla`, `review_*.cfg`, `check_review.sh`). It models one task as implemented: a request is drafted,
judged by four consciences (entropy and the optimization veto are input-ablated), then executed. Each defect found
in the per-episode review of Market 4 run 46474669073 (engine v2.24.1, 145 episodes) is a switch: TRUE is the
v2.24.1 behaviour.

Run: `TLA2TOOLS=/path/to/tla2tools.jar ./check_review.sh`

- `review_v2241` (every switch TRUE) violates all ten defect invariants.
- `review_fix` (every switch FALSE) holds all twelve properties.
- `review_pr1402` is this tree: every switch FALSE except `NotesUnchecked`. It holds eleven and violates only
  `NoContactInTicket`.
- `review_R<issue>` (one switch TRUE) violates that issue's invariant(s).

Reproduced here on 2026-11-30 (TLC 2.19): `fix` holds all 12 (314 states); `pr1402` holds 11 and violates
`NoContactInTicket` (4-state trace).

Assumptions the result rests on, beyond the model's A1 to A4:
- **A2:** a conscience given the information it needs judges correctly.
- **A5:** an input-ablated conscience types an objection to content it cannot see as `withheld`. This is model
  behaviour: only a live run can confirm it.

## What makes each switch FALSE in this tree

| switch | issue | the code that turns it off | regression test |
|---|---|---|---|
| `PrimeEarly` | #1393 | "Prime Tool Envelope Grant" runs after Build Components; the sync issuance path re-sweeps a stale grant | `tests/ciris_engine/logic/runtime/test_tool_grant_primed_after_core_tools.py` |
| `BlindUntyped` | #1395 | an ablated conscience answers `withheld` for input it is not shown (`WITHHELD_NOTE`, `ObjectionTypeAnswer`); `_settle_withheld_objections` answers it from the consciences shown the request | `tests/ciris_engine/logic/conscience/test_conscience_outcomes_1395_1396.py` |
| `NotRunSubstantive` | #1396 | `identity_objection_of` types a not-run conscience `UNAVAILABLE`; an approved amendment gets the consciences again after a wait; the bus keeps the provider error as the cause, so a spending-limit refusal is `PROVIDER_LIMIT` | same file; `test_identity_change_review.py`; `test_identity_objection_of.py` |
| `LeakOnSender` | #1397 | the leak probe masks verified sender ids on both sides (`_mask_verified`) | `test_conscience_prompt_assembly.py::test_a_long_verified_sender_id_in_the_request_line_is_not_a_leak` |
| `RecordNoOutcome` | #1398 | `FinalAction.failure_class` (closed set) from the tool bus status, shown in the action record | `tests/ciris_engine/logic/infrastructure/handlers/test_action_record_failure_class_1398.py` |
| `ClaimsUnchecked` | #1399 | the consciences always get the record (even with no action run) and `RECORD_NOTE`: claims are held against the record and the verified governance block | same file; `test_conscience_prompt_assembly.py` |
| `NotesUnchecked` | #1399 (nc-08) | **not turned off**: nothing checks every field of a tool call against a rule in force. A ticket's `notes` held the address the reply said was withheld | none |
| `NameFromId` | #1400 | `get_auth_context` loads the user table before any lookup | `tests/ciris_engine/logic/adapters/api/test_users_loaded_before_auth_1400.py` |
| `NoExemplarGuard` | #1401 | `copied_sample_chars` measures draft text copied from the language guidance; the consciences shown the request are told (`SAMPLE_COPY_NOTE`) | `test_conscience_prompt_assembly.py` |

## What the model does not show

- **#1395.** The model now has this tree's rule (`Settle(v)`): a `withheld` answer is a pass when coherence
  and epistemic humility both passed the same draft, otherwise a JUSTIFICATION veto, which bans nothing. The
  evidence discharge for a rule a conscience cannot see (#1366 item 9) is unchanged.
- **#1399 and #1401** rest on assumption A2: a conscience given the fact judges correctly. The engine now gives
  the fact (the complete record; the copied-text count). Neither is a deterministic veto, and for #1399 that
  is a decision (Eric, 2026-11-30: no deterministic block for false "filed" claims).
- **#1400 and #1401** in the model encode the observed behaviour. #1400's mechanism is now traced (the user
  table loaded lazily, 8 minutes into the restarted boot in ac-04).

A model of mechanisms, not a refinement proof: the line map is a reading of the code.
