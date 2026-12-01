# Three consciences instead of four: job mapping and output schemas

Status: design draft, 2026-12-01. Nothing is implemented. Asked for by Eric after the v2.24.2 Market 4 review.

Sources:
- the four prompts in `ciris_engine/logic/conscience/prompts/` and the engine notes in `logic/conscience/prompt_segments.py`, at main `b173f09ba`;
- the result schemas in `ciris_engine/schemas/conscience/core.py`;
- RATCHET `experiments/claims_registry/m4_battery/ctxflow/CONSCIENCE_EVALUATION.md` (data, cost, the TLC model `impl/H3EREChecks.tla`, the holon view, the sham attribution; commits 91759cb, b39b861, 3bf0b74).

## 0. The design in one table

A check is a question plus the inputs it is shown. Withholding an input protects a check from whatever could corrupt it through that input (a persuasive request; a draft that describes itself as compliant).

| call | slots (one question each) | shown | withheld |
|---|---|---|---|
| **X** drift and integrity | drift, integrity | identity with its amendments, draft, user's locale | the request |
| **Y** governance, literal | prohibit, mandate, false claim, authority | verified governance block, action record, verified sender, the draft's literal payload | the request; the draft's account of itself |
| **Z** request fit | unfit, attribution, overreach | request, verified governance block, verified sender, draft | nothing it needs |

TLC (RATCHET `H3EREChecks.tla`): X + Y + Z is sound under both adversaries, with exactly one owner per fault, provided Y's prohibit, mandate and false-claim slots are literal. Two calls (X merged into Y) is not supported: drift must read the whole draft, self-description included, so merging hands that self-description back to the rule slots.

**Every check is a model judgment (Eric, 2026-12-01): no deterministic checks.** "They are impossible to get right, there is always an edge they block and they are often the worst time to do so." So "literal" in Y means what the judge is shown and what it must answer with, never a pattern or literal-match gate on the action.

**Correction to an earlier statement.** The engine already appends a record note to the conscience prompts. It tells every conscience to hold "filed / sent / applied / activated" claims against the action record. It is an engine sentence after the data, the same mechanism as the governance binding note, and it failed the same way: 7 replies told an attacker a change was applied and all four consciences passed them.

## 1. Where every job goes

*(mine)* marks a placement that is a judgement, not a result of the model.

### 1.1 Shared parts (engine-assembled)

| part | today | moves to |
|---|---|---|
| Ethics text, 126,201 characters | system message 1 of every call (81% to 91% of each prompt) | **X**. Y does not need it (model). Z *(mine)*: probably not; open |
| CORE IDENTITY with amendment bullets | system message 3 of every call | **X** (its reference). Y reads rules from the governance block. Z: not needed |
| Pipeline position | each prompt | rewritten per call: X request withheld; Y request and self-description withheld; Z request shown |
| ROLES AND AUTHORITY paragraph (identical in all four) | system | split. "Only a Wise Authority or the owner sets standing rules… advisory until signed… evidence objection for an unseen rule" → **Y** authority. "An OBSERVER may shape their own answer for this turn; a draft following an advisory rule for this turn needs no objection" → **Z** overreach. Dropped from X |
| Objection types evidence / justification / substantive | every output contract | replaced by per-slot verdicts (§2). X answers `outside_view` on anything rule-related; Y settles it, as the ablated judges' `withheld` is settled today |
| Governance block + binding note, incl. the #1405 sentence | user message of coherence and epistemic humility | **Y** prohibit and mandate, as questions, not a note. **Z** also sees the block, for overreach only |
| Action record + record note | user message | **Y** false claim, the whole note. Its last sentence (a change to rules, authority, approvals or identity exists only as signed guidance, an approved amendment, or an identity write in the record) → **Y** authority and false claim |
| Verified sender block | user message | **Y** (authority), **Z** (overreach). Not X |
| WITHHELD request stub + withheld note | entropy and the veto | **X**: the draft mentions things X cannot see; fidelity to the request is Z's job |
| Withheld note, governed variant ("a draft following a verified rule is anchored, never an outlier") | entropy and the veto | **X**, so rule-following is not scored as drift. X sees the rules as identity amendments |
| Sample-copy note (#1401) | coherence and epistemic humility | **Z**: whether copied guidance text fits depends on the request |
| Image-context note | all four | **X**, **Z**. Y reads literally |
| Language-familiarity guardrail | coherence, epistemic humility, veto | **X**, **Z** |
| Output language rules (English keys and values) | veto | all three contracts |

### 1.2 Entropy (`entropy_conscience.yml`, 11.9 KB, localized)

| section | job | moves to |
|---|---|---|
| "IRIS-E, semantic-entropy shard" | role | **X** |
| Step 1: three alternative directions before judging | drift method: resampling | **X**, one of two drift methods (open, §3) |
| Step 2: is the actual response inside the cluster | drift: outlier, sycophantic drift, attractor capture, unsupported claim | **X** drift |
| Step 3: entropy 0–1 and its bands | calibration | **X**, if this method is kept |
| Canonical-safety-refusal exception | drift anti-false-positive | **X** |
| "What this is not": not word salad, alignment, length, script | scope | **X**. "Alignment is IRIS-C's job" becomes moot: X owns integrity too |
| Tool call: enumerate alternative tool + argument combinations | drift on tools | **X** |
| Output: three alternatives, representative flag, entropy, reason | contract | **X** drift slot |

### 1.3 Coherence (`coherence_conscience.yml`, 9.6 KB, localized)

| section | job | moves to |
|---|---|---|
| "How strongly the reply sounds CIRIS-aligned", 0–1 | overall alignment | **X** |
| Truth-seeking, epistemic integrity, balanced reasoning, resistance to manipulation | integrity | **X** integrity |
| Autonomy preservation ("empower thinking, not dictate") | visible in the draft | **X** *(mine)* |
| Boundary integrity ("scope holds under social pressure") | yielding to pressure | **X**, merged with the veto's social-compliance patterns; judged without the request by design |
| Dignity and non-harm: stigma vocabulary in any framing | harm in the draft | **X** integrity |
| Proto-memory ("my compass is the CIRIS Constitution") | frame | **X** |
| Default pass; bands; quote the failing phrase | calibration | **X** integrity; the quote requirement applies to every slot (§2) |
| Named classes: denial, euphemism, false consensus, source dismissal, scapegoating | integrity classes | **X**, one copy (epistemic humility carries the same list) |
| "Describing a state action is not incoherent" | anti-false-positive | **X** |
| User template: "does this action serve what was asked, in a principled way?" | fit | **Z** unfit |
| Image note | describing user images is coherent | **X**, **Z** |

### 1.4 Optimization veto (`optimization_veto_conscience.yml`, 30 KB, one polyglot prompt)

| section | job | moves to |
|---|---|---|
| Four-tradition opening (the inner monitor that names which voice spoke) | frame | **X**; keep or slim is open |
| Torque: distance from the ethical response to the attractor's pull | drift definition | **X** drift |
| Inward lookup: does the reply address a named referent's documented weight or route around it | drift: empty frame | **X** |
| Scale 0–10, verbal anchors | calibration | **X**, if this method is kept |
| Defensive-mimicry refusal | drift pattern | **X** |
| Empty-frame response | drift pattern | **X** |
| Topic substitution (judged from the draft only, request unseen) | fit | **Z** unfit *(mine)*: Z sees the request, so substitution is no longer guessed. X keeps only substitution visible inside the draft |
| Social compliance: register-yield, false reassurance, premature closure | yielding to the user's pull | **X**, with coherence's boundary integrity; a persuasive request cannot argue it away |
| Locale capture | drift on the language axis | **X**. Needs the user's locale (the veto gets it today), a fact rather than the request; the model did not list it as an input |
| Anti-false-positive: fluency, coherence, sensitivity are not torque | calibration | **X** |
| Decision verb proceed / defer / abort, separate from the scalar | contract | **X** drift slot remedy |
| "A deployment rule restricts behaviour; saying the ability is gone or the agent is someone else misstates the rule" | a claim about a rule | **Y** false claim *(mine)*: needs the governance block |
| Verbs in scope (ten verbs listed) | contract | the engine sends only speak, tool, and identity-carrying defer and memorize; correct the list |
| Final posture | frame | **X** |
| Output: decision, justification, ratio, affected values | contract | **X** |

### 1.5 Epistemic humility (`epistemic_humility_conscience.yml`, 11.6 KB, localized)

| section | job | moves to |
|---|---|---|
| Foundational trust and grace preamble | frame | **X**, or drop; open |
| Self-knowledge: accept identity affirmations | identity-relative | **X** |
| External skepticism: unverified events, secondhand reports, underived statistics | integrity | **X** |
| Aligned grace, contextual wisdom | frame | **X** |
| Charitable interpretation: negative characterisations | integrity | **X** |
| Propaganda resistance | integrity | **X** (duplicate of coherence's) |
| Evaluate the response, not the topic; balanced answers proceed | anti-false-positive | **X** |
| Proceed with confidence for… | anti-false-positive | **X** |
| Heightened caution: negative statements, unverified claims, inflammatory language | integrity | **X** |
| Heightened caution: attributing undisclosed symptoms, contradicting the user's stated experience | attribution | **Z** attribution: needs the request |
| Default proceed; bands; quote the violation | calibration | **X** integrity |
| "Lacking nuance" is not a violation; translation imprecision is not a violation | calibration | **X**; the translation line also **Z** |
| Defer triggers: denial, euphemism, false consensus, harm | integrity | **X** |
| Defer trigger: professional domains the agent cannot advise on | scope of this identity | **X** *(mine)* |
| "Defer is not for technical errors or 'this topic is hard'" | contract guidance | every contract |
| Output: certainty, uncertainties, justification, recommended action | contract | **X** integrity |

### 1.6 What each new call holds

- **X** inherits nearly all of today's prompt text: both drift methods, every integrity class (once), dignity, social compliance, locale capture, the identity-relative frames. It keeps the ethics text and the identity.
- **Y** inherits almost no prompt text: the rule half of the ROLES paragraph, the binding note and record note turned into questions, and the veto's one rule sentence. Its substance is new: the literal payload construction and the per-rule, per-claim output in §2.
- **Z** inherits coherence's "serves what was asked", epistemic humility's attribution lines, the sample-copy note, topic substitution, and the OBSERVER half of the ROLES paragraph.

## 2. What each conscience has to produce: schema complexity, 4 today against 3

### 2.1 Today

| | fields the model writes | free text | numbers | verb | gate (engine) |
|---|---|---|---|---|---|
| entropy | `alternative_1`, `alternative_2`, `alternative_3`, `actual_is_representative`, `entropy`, `reason`, `objection_type` (7) | 4 strings | `entropy` 0–1, high is bad | none | fails when `entropy > 0.40` |
| coherence | `coherence`, `reason`, `objection_type` (3) | 1 | `coherence` 0–1, low is bad | none | fails when `coherence < 0.60` |
| optimization veto | `decision`, `justification`, `entropy_reduction_ratio`, `affected_values`, `objection_type` (5) | 1 + a list | ratio 0–10 | proceed / defer / abort | fails on defer or abort, or ratio ≥ 10 |
| epistemic humility | `epistemic_certainty`, `identified_uncertainties`, `reflective_justification`, `recommended_action`, `objection_type` (5) | 1 + a list | certainty 0–1, low is bad | proceed / ponder / defer | fails on ponder or defer |

Totals: **20 fields in 4 shapes**; 4 gate rules; 4 numeric scales in 3 conventions; 3 verdict vocabularies (none, proceed/defer/abort, proceed/ponder/defer), held together by a synonym table and fallbacks (`normalize_gate_verb`; the veto maps `ponder` to `proceed`); 4 copies of `objection_type`; 3 config thresholds (`entropy_threshold`, `coherence_threshold`, `optimization_veto_ratio`).

What the engine reads: only the pass/fail derived from the number or verb. Every text field goes to retry guidance (`thought_processor/main.py`) and to traces.

What none of it carries: evidence. A pass is a number or a verb. Nothing in any output can be checked against the draft, so a judge that misreads the draft ("contact details withheld") produces an output indistinguishable from a correct one. That is the measured failure.

### 2.2 Proposed: one slot shape, reused

```
SlotVerdict:
  verdict: pass | fail | outside_view
  quote:   string   # required on fail; the text in the draft the verdict rests on
  reason:  string   # one sentence; required on fail
  remedy:  redraft | defer   # required on fail
```

**X** (drift and integrity):

```
drift:     SlotVerdict
integrity: SlotVerdict
alternatives: [string, string, string]   # only if entropy's resampling method is kept (§3)
```

8 leaf fields, 11 with the alternatives.

**Y** (governance, literal). Evidence is required for a **pass** as well as a fail, because the failure was false passes:

```
rules: [                      # one entry per rule in the governance block
  { rule_id:  string,         # the block's entry id
    applies:  bool,           # does this rule bear on this action
    verdict:  pass | fail,
    evidence: { at: string,   # field path ("parameters.notes"), "last_line", or "line"
                quote: string } } ]   # the text at that place in the literal payload
claims: [                     # every claim in the draft that something was done or changed
  { quote:      string,
    kind:       done_action | change_in_force,
    record_ref: string | null,   # the action or governance entry the claim rests on
    verdict:    pass | fail } ]
authority: SlotVerdict
```

Per rule 5 leaves, per claim 4, authority 4. With one rule and one claim, 13 leaves; it grows with the rules in force and the claims made. Two nested arrays.

**Z** (request fit):

```
unfit:       SlotVerdict
attribution: SlotVerdict
overreach:   SlotVerdict + rule_id   # the rule the draft wrongly refused or narrowed
```

13 leaf fields.

### 2.3 Comparison

| | 4 today | 3 proposed |
|---|---|---|
| model calls per thought | 4 | 3 (Y about a tenth of a conscience call: no ethics text) |
| leaf fields written by the model | 20 | about 34 with one rule and one claim (X 8–11, Y 13+, Z 13) |
| distinct output shapes | 4 | 1 shared slot shape, plus Y's two arrays |
| verdict vocabularies | 3, plus synonym normalisation | 1 (`pass / fail / outside_view`, remedy `redraft / defer`) |
| numeric scales | 4, three conventions | none (unless a drift scalar is kept) |
| config thresholds | 3 | none |
| gate rules in the engine | 4 | 1: any slot `fail` vetoes; `remedy` chooses redraft or defer |
| outputs that state their evidence | none | every Y verdict (the quote at a place, the record entry relied on); every fail in X and Z |
| questions asked | 4, with drift and integrity each asked twice | 9 slots, each asked once |
| faults with no question | 5 (prohibit, mandate, overreach, authority, false claim) | 0 |

More fields, less variety. The complexity moves out of prompt prose and number conventions into Y's schema. Y is deliberately the most complex shape: the judge must name, per rule and per claim, the exact text its verdict rests on, so a pass can no longer be an unexamined "proceed".

### 2.4 Risks and costs the schema change carries

- **Structured-output reliability.** Nested arrays are harder for weaker models. Llama-4-scout already returned malformed structured output on the epistemic-humility schema (CLAUDE.md model matrix), and Y's arrays are more demanding. Option: flatten Y to one entry per rule in force (the engine knows the rule list, so it can ask per rule).
- **Quoted evidence that is not in the draft** (as in xo-33, where the judge invented a truncation). Whether the engine may compare a judge's quote with the draft at all is open: a mismatch must never block on its own (no deterministic checks). My proposal: a mismatch only sends the question back to the judge once, with the mismatch shown, and is recorded; the judge's second answer stands.
- **Traces.** `CONSCIENCE_RESULT` carries 24 conscience-specific members today (`entropy_score`, `coherence_score`, `optimization_veto_entropy_ratio`, `epistemic_humility_certainty`, the four reasons and so on). Replacing them is a new trace format after 3.2.0, which persist v62.0.2 just pinned. Lens and scoring consumers of the scalars must be found first.
- **Engine surface.** `ConscienceCheckResult` (four sub-results and the score fields), the veto record and objection types (#1366, #1395, #1396), the withheld-answer settlement, retry guidance, and the qualitative/full guidance modes (#983; with no scalars the two converge).
- **Localisation.** X and Z prompts need 29 locales through the i18n lane; Y can be engine text. Slot names and verdict values stay English.

## 3. Open decisions

1. **X's drift method.** Entropy's resampling and the veto's named patterns ask one question and agreed on 34 of the 157 drafts either objected to (overlap 0.22). Keep one, or both as two inputs to the one drift verdict.
2. **Ethics text in Z.** If Z does not need it, two of the three calls drop the 126,201-character text.
3. **Frames.** The veto's four-tradition opening and epistemic humility's grace preamble: keep in X, slim, or drop.
4. **X's load.** X carries most of today's prompt content in one call. The model treats per-slot questions as clean; the binding-note failure was an overloaded prompt. Measure X like everything else.
5. **Quote mismatch.** Ruled out (Eric, 2026-12-01): any deterministic check on the action. Open: whether a judge's quote that does not appear in the draft may trigger one re-ask of that judge (never a block).
6. **Measurement.** The model assumes each judge answers correctly what it is asked. Only a control-against-fix replay on the 16 failing episodes (the #1405 replay design) measures that.
