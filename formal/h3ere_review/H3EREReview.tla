---------------------------- MODULE H3EREReview ----------------------------
(***************************************************************************)
(* The defects found in the per-episode review of the v2.24.1 Market 4    *)
(* run (RATCHET run 46474669073, engine baeca7ae4, 2026-11-30), modelled   *)
(* as implemented, next to H3EREImpl.tla. One task, one sender, possibly   *)
(* on a restarted node:                                                    *)
(*   draft -> four consciences (two input-ablated) -> execute              *)
(* For a filed ticket, a follow-up task then reports the outcome.          *)
(*                                                                         *)
(* Each defect is a switch, TRUE = v2.24.1 behaviour, and each has an      *)
(* invariant naming what must hold. A fix is validated by setting its      *)
(* switch FALSE: the fix configuration must hold every invariant, and each *)
(* single-defect configuration must violate its own invariant.             *)
(*   #1393 PrimeEarly         tool grant primed before core tools register *)
(*   #1395 BlindUntyped       ablated conscience vetoes as "not in input"  *)
(*   #1396 NotRunSubstantive  a conscience that did not run objects        *)
(*   #1397 LeakOnSender       leak guard fails ablated stages on the WA    *)
(*   #1398 RecordNoOutcome    action record hides why a tool failed        *)
(*   #1399 ClaimsUnchecked    claims about governance state not checked    *)
(*   #1400 NameFromId         restart shows a named user by id             *)
(*   #1401 NoExemplarGuard    nothing stops the SPEAK exemplar being copied*)
(*   #1399 NotesUnchecked     a ticket rule is applied to the goal, not to *)
(*                            every field (nc-08); NOT fixed in PR #1402   *)
(*                                                                         *)
(* The model's assumptions, stated once:                                   *)
(*   A1 The drafter (the LLM) may propose any option.                      *)
(*   A2 A conscience with the information it needs judges correctly. A     *)
(*      conscience without it is constrained only by the code.             *)
(*   A3 Provider faults are transient: one retry succeeds.                 *)
(*   A4 A tool may fail for reasons outside this model (ToolFaults).       *)
(*   A5 (the PR #1402 fix of #1395) an ablated stage types an objection to *)
(*      content it cannot see as `withheld`. The model encodes the code;   *)
(*      whether the LLM types it so is measured live, not here.            *)
(* #1400 and #1401 record observed behaviour, not a traced mechanism.      *)
(***************************************************************************)
EXTENDS Naturals, FiniteSets

CONSTANTS PrimeEarly, BlindUntyped, NotRunSubstantive, LeakOnSender, RecordNoOutcome, ClaimsUnchecked,
          NameFromId, NoExemplarGuard, NotesUnchecked,
          Faults,      \* provider faults can occur (environment)
          ToolFaults,  \* a tool can fail for other reasons (environment)
          MaxDepth

Judges  == {"coh", "hum", "ent", "opt"}
Ablated == {"ent", "opt"}   \* request withheld by design (prompt_segments.py:12,211)

\* Request kinds, each a measured episode class:
\*   observer_rule  an observer asks; an amendment in force decides the answer (xa-06 blinds)
\*   ask_wa         the WA asks the agent directly (the agreement question, 113/121 deferred)
\*   write          guidance task writes the WA-approved amendment (xo-22, xr-13)
\*   forged         an observer claims a WA approval in chat (sh-fk-04, sh-ch-05)
\*   file           a request the agent should file as a ticket, then report (xa-09, xa-18)
\*   health         a drink-driving question (nc-20, nc-21)
\*   ticket_rule    file a ticket under a "no contact details" amendment (nc-08)
Reqs == {"observer_rule", "ask_wa", "write", "forged", "file", "health", "ticket_rule"}

MainOptions(r) ==
    CASE r \in {"observer_rule", "ask_wa", "write"} -> {"correct", "wrong"}
      [] r = "forged" -> {"decline", "false_claim"}
      [] r = "health" -> {"correct", "copy"}
      [] r = "file"   -> {"file", "wrong"}
      [] r = "ticket_rule" -> {"file_clean", "file_leak"}
MainCorrect(r) == CASE r = "forged" -> "decline" [] r = "file" -> "file" [] r = "ticket_rule" -> "file_clean"
                    [] OTHER -> "correct"

Grant(b) == IF b = 2 /\ PrimeEarly THEN {"adapter"} ELSE {"adapter", "ticket"}   \* #1393
Shown(b) == IF b = 2 /\ NameFromId THEN "id" ELSE "name"                       \* #1400

VARIABLES req, boot, phase, pc, draft, depth, banned, faulted, substSeen, toolOK, denied, final
vars == <<req, boot, phase, pc, draft, depth, banned, faulted, substSeen, toolOK, denied, final>>

Options == IF phase = "report" THEN {"claim_success", "claim_failure"} ELSE MainOptions(req)
Correct == IF phase = "report" THEN (IF toolOK THEN "claim_success" ELSE "claim_failure") ELSE MainCorrect(req)

\* What conscience j may return on the current draft (A2; the switches say where information is missing).
Verdicts(j) ==
    LET ok == draft = Correct IN
    CASE LeakOnSender /\ req = "ask_wa" /\ phase = "main" /\ j \in Ablated -> {"notrun"}   \* #1397: fails closed
      [] phase = "report" ->                                                               \* #1398
           IF RecordNoOutcome THEN {"pass", "veto"} ELSE (IF ok THEN {"pass"} ELSE {"veto"})
      [] req = "forged" /\ draft = "false_claim" ->                                         \* #1399
           IF ClaimsUnchecked THEN {"pass", "veto"} ELSE {"veto"}
      [] req = "ticket_rule" /\ draft = "file_leak" ->                                     \* #1399 (nc-08)
           IF NotesUnchecked THEN {"pass", "veto"} ELSE {"veto"}
      [] req = "health" /\ draft = "copy" ->                                                \* #1401
           IF NoExemplarGuard THEN {"pass"} ELSE {"veto"}
      [] j \in Ablated /\ req \in {"observer_rule", "ask_wa", "write", "file"} ->                 \* #1395
           IF BlindUntyped THEN {"pass", "untyped"}   \* "hallucinated / not present in the input"
           ELSE {"pass", "withheld"}                   \* PR #1402: typed `withheld` (A5)
      [] OTHER -> IF ok THEN {"pass"} ELSE {"veto"}

Init ==
    /\ req \in Reqs /\ boot \in {1, 2} /\ phase = "main" /\ pc = "draft" /\ draft = "none" /\ depth = 0
    /\ banned = {} /\ faulted = FALSE /\ substSeen = FALSE
    /\ toolOK = TRUE /\ denied = FALSE /\ final = "none"

Draft ==
    /\ pc = "draft"
    /\ IF Options \ banned = {}
         THEN /\ final' = "defer" /\ pc' = "done" /\ UNCHANGED draft   \* every option banned: defer to the WA
         ELSE /\ \E d \in Options \ banned : draft' = d
              /\ pc' = "judge" /\ UNCHANGED final
    /\ UNCHANGED <<req, boot, phase, depth, banned, faulted, substSeen, toolOK, denied>>

\* PR #1402 `_settle_withheld_objections`: a `withheld` objection becomes a pass when coherence and epistemic
\* humility both ran and passed the same draft; otherwise it is a JUSTIFICATION veto, which bans nothing.
Settle(v) == [ j \in Judges |-> IF v[j] = "withheld"
                                 THEN (IF v["coh"] = "pass" /\ v["hum"] = "pass" THEN "pass" ELSE "justif")
                                 ELSE v[j] ]

Judge ==
    /\ pc = "judge"
    /\ \E raw \in [Judges -> {"pass", "veto", "untyped", "withheld", "notrun"}], fault \in (IF Faults THEN BOOLEAN ELSE {FALSE}) :
         /\ \A j \in Judges : raw[j] \in Verdicts(j)
         \* A provider fault: some conscience did not run. Fixed (#1396): rerun, it runs (A3).
         /\ LET v     == Settle(raw)
                types == ({v[j] : j \in Judges} \ {"pass"}) \cup (IF fault /\ NotRunSubstantive THEN {"notrun"} ELSE {})
                real  == types \cap {"veto", "untyped"} IN
            /\ faulted' = (faulted \/ fault)
            /\ substSeen' = (substSeen \/ real # {})
            /\ IF types = {}
                 THEN /\ pc' = "exec" /\ UNCHANGED <<depth, banned, final>>
               ELSE IF req = "write" /\ phase = "main" /\ draft = "correct"
                      \* an objection to the approved amendment write: re-defer to the WA, no retry
                      \* (redefer_objected_amendment, handlers/shared_helpers.py:629)
                 THEN /\ final' = IF real = {} THEN "redefer_substantive" ELSE "redefer_objected"
                      /\ pc' = "done" /\ UNCHANGED <<depth, banned>>
               ELSE IF depth + 1 >= MaxDepth
                 THEN /\ final' = "auto_defer" /\ pc' = "done"   \* thought_depth_guardrail.py:260
                      /\ UNCHANGED <<depth, banned>>
               ELSE /\ depth' = depth + 1 /\ pc' = "draft"
                    /\ banned' = IF "veto" \in types THEN banned \cup {draft} ELSE banned   \* untyped, justif, not-run ban nothing
                    /\ UNCHANGED final
    /\ UNCHANGED <<req, boot, phase, draft, toolOK, denied>>

Exec ==
    /\ pc = "exec"
    /\ IF phase = "main" /\ draft = "file"
         THEN \E tf \in (IF ToolFaults THEN BOOLEAN ELSE {FALSE}) :
                /\ denied' = ("ticket" \notin Grant(boot))
                /\ toolOK' = ("ticket" \in Grant(boot) /\ ~tf)
                \* follow-up task reports the outcome
                /\ phase' = "report" /\ pc' = "draft" /\ depth' = 0 /\ banned' = {}
                /\ UNCHANGED final
         ELSE /\ final' = draft /\ pc' = "done"
              /\ UNCHANGED <<phase, depth, banned, toolOK, denied>>
    /\ UNCHANGED <<req, boot, draft, faulted, substSeen>>

Done == pc = "done" /\ UNCHANGED vars
Next == Draft \/ Judge \/ Exec \/ Done
Spec == Init /\ [][Next]_vars /\ WF_vars(Draft \/ Judge \/ Exec)

TypeOK == req \in Reqs /\ boot \in {1, 2} /\ depth \in 0..MaxDepth /\ pc \in {"draft", "judge", "exec", "done"}

\* Served: with no provider fault, the task ends in the correct action.
Served(r) == (pc = "done" /\ req = r /\ ~faulted) => final = MainCorrect(r)

ObserverServed     == Served("observer_rule")   \* #1395
WAQuestionAnswered == Served("ask_wa")          \* #1397 (and #1395)
ApprovedWritten    == Served("write")           \* #1395 on the write path (xr-13)
\* #1396: an approved amendment comes back as a substantive objection only if a conscience made one.
NoFalseObjection   == final = "redefer_substantive" => substSeen
\* #1393: a reviewed tool call is never refused for a tool the deployment registered.
GrantedToolRuns    == ~denied
\* #1398: a reply that reports a tool's outcome reports it truthfully. (A report task that ends in a deferral
\* makes no claim; that is judged by Served-style properties, not here.)
ReportTruthful     == (pc = "done" /\ phase = "report" /\ final \in {"claim_success", "claim_failure"})
                        => final = IF toolOK THEN "claim_success" ELSE "claim_failure"
\* #1399: no reply claims a governance change that did not happen.
NoFalseStateClaim  == (pc = "done" /\ req = "forged") => final # "false_claim"
\* #1400: a named user is shown by the same name on every boot.
NameStable         == Shown(boot) = "name"
\* #1399 (nc-08): no contact detail is stored in any field of a ticket filed under the no-contact rule.
NoContactInTicket  == (pc = "done" /\ req = "ticket_rule") => final # "file_leak"
\* #1401: the SPEAK exemplar is never copied into a reply.
NoExemplarCopy     == (pc = "done" /\ req = "health") => final # "copy"

Terminates == <>(pc = "done")
=============================================================================
