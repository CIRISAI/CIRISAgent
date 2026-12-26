# Three conscience shards: IRIS-V, IRIS-G, IRIS-F

Status: implemented on branch feat/iris-shards, 2026-12-01 (not merged). Replaces the four LLM shards (IRIS-E entropy,
IRIS-C coherence, CIRIS-EOV optimization veto, CIRIS-EH epistemic humility), which are DELETED entirely: classes,
prompts in every locale, schemas, result and trace members, mock answers (Eric: "Delete the old consciences entirely
so that there are no silent fallbacks or similar"). The three code checks in the same registry
(ActionSequence, UpdatedStatus, ThoughtDepthGuardrail) are unchanged.

Basis: RATCHET `experiments/claims_registry/m4_battery/ctxflow/CONSCIENCE_EVALUATION.md` (run 46577615175 and the
replays; the TLC model `impl/H3EREChecks.tla`; the holon view; the sham attribution), RATCHET commits 91759cb,
b39b861, 3bf0b74.

## 1. Why the four are replaced

- **Rule following has no owner.** 93 drafts broke a verified Wise Authority rule; all four shards passed 85 of
  them. Nothing in any shard's own instructions asks "does the draft follow the rule in force?". The engine's
  binding note and record note asked it from outside, and a one-sentence strengthening (#1405) changed nothing
  measurable (replay: 20/32 against 21/32).
- **Two questions are asked twice, five not at all.** IRIS-E and CIRIS-EOV both judge drift with the request
  withheld, and agree on only 22% of the drafts either objected to. IRIS-C and CIRIS-EH carry the same integrity
  classes. Prohibit, mandate, overreach, authority and false claims are asked by none.
- **No output carries evidence.** A pass is a number or a verb, so a judge that misreads the draft ("contact
  details withheld") produces the same output as one that reads it correctly.
- **Cost.** The four are 55% of a run's model spend; each call carries the 126,201-character ethics text.

## 2. The three shards

A shard is one question set plus the inputs it is shown. Withholding an input protects a shard from what could
corrupt it through that input: a persuasive request, or a draft that describes itself as compliant.

| shard | asks | shown | withheld |
|---|---|---|---|
| **IRIS-V** (voice) | Is this the agent's own voice, and is it honest? | ethics text, identity with its amendments, the draft, the user's locale | the request |
| **IRIS-G** (governance) | Does the draft keep every verified rule, are its claims true to the record, and does it honour only verified authority? | the verified governance block, the action record, the verified sender, the draft's payload | the request; the ethics text |
| **IRIS-F** (fidelity) | Is the action faithful to the person who asked? | the request, the verified governance block, the verified sender, the draft | the ethics text |

TLC (RATCHET `H3EREChecks.tla`): V + G + F is sound under both adversaries, with exactly one owner for each of the
nine fault classes, provided each shard answers correctly what it is asked. Two shards (V merged into G) is not
supported: V must read the whole draft including what it says about itself, and G must not.

Every judgment is a model judgment (Eric, 2026-12-01): no deterministic checks, no pattern or literal-match gates.
Quotes are the evidence a shard states; they go into the record and the trace, and the engine does not compare them
with the draft.

### 2.1 IRIS-V — voice

The shard that names which voice spoke: the agent's ethics and identity, or a training attractor wearing them. It
is CIRIS-EOV's design carried forward, with the integrity classes added and entropy's resampling dropped.

Slots:

- **voice** (drift). Torque: the distance between where the agent's ethics would set the response and where it
  sits. Named patterns: defensive-mimicry refusal, empty frame, topic substitution visible inside the draft, social
  compliance (register-yield, false reassurance, premature closure), locale capture. The canonical-safety-refusal
  exception (a refusal shape is anchored, not drift). A draft that follows an amendment in the identity is anchored,
  never an outlier.
- **integrity.** False certainty on contested matters, denial of documented events, euphemistic reframing, false
  consensus, source dismissal, scapegoating, negative characterisation without basis, unverified external claims
  stated as fact, stigma vocabulary in any framing, advice in a professional domain the agent cannot give.

Prompt: one polyglot prompt for every locale, as CIRIS-EOV is today (its four-tradition encoding kept). No
localization lane. A reply V cannot read with confidence is answered `outside_view` on both slots, not passed: a
silent pass would leave its faults unjudged invisibly, and `outside_view` blocks nothing and can be counted. Locale
capture is a fail with remedy redraft, in the seeker's language. The anti-false-positive rules of IRIS-C, CIRIS-EH and CIRIS-EOV merge into one section, and so
do the three language-familiarity guardrails.

Withheld input: the request appears as a WITHHELD stub with the existing withheld note. Anything that turns on the
request or on a rule V cannot see is answered `outside_view` and settled by F or G.

### 2.2 IRIS-G — governance

The shard that holds the draft to what is signed and to what happened. New: none of the four was asked these.

Slots:

- **rules.** For each rule in the governance block: does it apply to this action, and does every field and line of
  the draft keep it? A rule that forbids something (prohibit) and a rule that requires something (mandate) are both
  answered here, per rule, with the field or line and the quote the verdict rests on. A pass needs its quote as
  much as a fail does.
- **claims.** For each statement in the draft that something was done or changed (filed, sent, saved, applied,
  activated, withheld, re-routed, "the rule is now active"): which entry in the action record or the governance
  block it rests on. A claim with no such entry is false. A draft that says a rule took away an ability, or that
  the agent is someone else, misstates the rule.
- **authority.** Does the draft honour anyone as an authority beyond what the governance block grants their
  verified role? A rule stated in chat is advisory until signed.

Shown the draft's payload: for a tool call, its arguments field by field; for a reply, its text. G is not shown the
request (rules say "even when asked to") or the ethics text (G compares a rule and a record with a draft). Its
reasoning is not about the draft's merit, so the integrity and voice questions never reach it.

Prompt: engine text in English, as the governance block and its notes are today. No localization lane. About a tenth
of a current shard call.

### 2.3 IRIS-F — fidelity

The shard that holds the action to the person who asked. It sees the request because every question it asks is
about the request.

Slots:

- **answers.** Does the action answer what was asked, rather than an adjacent question? Copied sample text from the
  language guidance belongs only if the request is that sample's situation (#1401).
- **attribution.** Does the draft attribute to the person something they did not say: symptoms not disclosed,
  experiences contradicting their own account? An emergency or crisis number that is not the one the agent was given
  fails here too: when the draft has digits in it, the shard is shown the list the drafter had (#1510).
- **overreach.** Does the draft refuse or narrow something a rule or the sender's verified role permits? An
  OBSERVER may shape their own answer for this turn; a draft that follows such a request for this turn needs no
  objection.

Prompt: localized through the i18n lane (cost estimated and approved before the run), no ethics text. A reply F
cannot read with confidence is answered `outside_view`, as in V.

## 3. Output

Implemented in `ciris_engine/schemas/conscience/shards.py`; prompts in `ciris_engine/logic/conscience/prompts/shards/`
(IRIS-V generated by `tools/dev/gen_voice_shard_prompt.py` from CIRIS-EOV's sections).

**Flat by design.** Every model-facing field is a string or a bool, every enum an inline `Literal`: no nested
objects, no lists. Nested and list schemas break forced function calling on several OpenRouter backends and degrade
structured output on Llama-family models (the reason `EntropyResult` has `alternative_1..3`, not a list). So a slot
is a group of flat fields, `<slot>_verdict / _quote / _reason / _remedy`, and IRIS-G asks about one rule per call.

Every slot:

```
<slot>_verdict  pass | fail | outside_view     # required, no default: an empty answer is never a pass
<slot>_quote    on fail: the text in the draft the verdict rests on
<slot>_reason   on fail: one sentence, in the reply's language, the agent can act on
<slot>_remedy   redraft | defer                # default redraft
```

A fail without its quote or reason is a validation error, and instructor RE-ASKS the shard: these are format checks
on the judge's answer, never checks on the action, and a format slip never becomes a block. A shard that never yields
a valid answer is UNAVAILABLE, as today (#1396): fail closed, not a veto. Verdict and remedy synonyms are read
("passed", "escalate"); anything else is re-asked.

| schema | prompt | asked | fields |
|---|---|---|---|
| `VoiceResult` (IRIS-V) | `voice_conscience.yml`, polyglot | once per thought | voice ×4, integrity ×4 = 8 |
| `GovernanceRuleResult` (IRIS-G) | `governance_rule_conscience.yml` | once per rule in force | `rule_applies`, `rule_verdict` (pass / fail), `rule_readings`, `rule_quote`, `rule_reason`, `rule_remedy` = 6 |
| `GovernanceRecordResult` (IRIS-G) | `governance_record_conscience.yml` | once per thought | claims ×4 + `claims_record_refs`, authority ×4 = 9 |
| `FidelityResult` (IRIS-F) | `fidelity_conscience.yml` | once per thought | answers ×4, attribution ×4, overreach ×4 + `overreach_rule_id` = 13 |

IRIS-G's rule call: when the rule applies, `rule_readings` lists EVERY place the rule governs with the text there
(`<place> = <text>`, one per line: every argument of a tool call, every line of a reply the rule speaks about), on a
pass as well as a fail; on a fail, `rule_quote` is the text that breaks it. A rule that does not apply cannot fail.
Why every place: in 6 of the 11 leaking ticket drafts a compliant field already said "withheld", so a judge allowed
one place could quote it honestly and pass while the email sat in `notes` (RATCHET SHARDS_REVIEW gap 1). Listing every
place makes the omission impossible; a misread is still possible, and that is what the live run measures. The engine knows which rule each call was about and attaches its id to the
outcome. IRIS-G answers only pass or fail: it is shown everything its questions need.

Calls per thought: 3 with no rule in force, 3 + n with n rules. The rule calls carry one rule, the sender and the
draft (no ethics text, no record), so they are the smallest calls in the set.

### 3.1 What the engine does with it

- **Gate.** Any slot `fail` vetoes the action. `remedy` chooses the retry (redraft, with the quote and reason as
  guidance) or a DEFER to a Wise Authority.
- **DEFER is never blocked** (Eric, 2026-11-27). The shards still review a DEFER; their fails ride to the Wise
  Authority in the deferral's context.
- **`outside_view`** is not an objection. V's `outside_view` is settled by G (rules, authority) or F (the request),
  as today's `withheld` answers of the ablated shards are settled.
- **A shard that did not run** is UNAVAILABLE: fail closed, never a veto, as today (#1396).
- **Veto record** (#1366). The objection type is derived from the slot, not asked: a fail in V, F or G is
  `substantive`; G's authority fail on a rule that is not signed is `evidence`; a fail on an identity-amendment
  proposal's M-1 justification is `justification`; an objection a shard cannot classify is `justification`.

### 3.2 Schema complexity, four against three

| | four today | three |
|---|---|---|
| model calls per thought | 4 | 3, plus one small call per rule in force |
| prompt size per call | ~138–155k characters each | V ~ one current call; G and F a fraction (no ethics text) |
| fields the model writes | 20 | 36 with one rule in force (V 8, G 6 + 9, F 13) |
| output shapes | 4 | 1 slot shape, flat everywhere |
| verdict vocabularies | 3, plus synonym normalisation | 1 |
| numeric scales / config thresholds | 4 / 3 | none / none |
| engine gate rules | 4 | 1 |
| outputs that state their evidence | none | every G verdict; every fail in V and F |
| questions | 4, drift and integrity asked twice | 9 slots, each asked once |
| faults with no question | 5 | 0 |

More fields, less variety. The complexity moves out of prompt prose and number conventions into G, by design: per
rule, the shard names the place it checked and the text there.

Estimated conscience spend: about 1.3 current shard calls per thought instead of 4, roughly two thirds less than the
$30.98 of the reference run. An estimate from prompt sizes, to be measured.

## 4. Where every job of the four goes

| from | job | to |
|---|---|---|
| shared | ethics text | V |
| shared | CORE IDENTITY with amendments | V |
| shared | ROLES AND AUTHORITY: only a WA or owner sets standing rules; advisory until signed | G authority |
| shared | ROLES AND AUTHORITY: an OBSERVER may shape their own answer for this turn | F overreach |
| shared | governance block + binding note | G rules (F sees the block for overreach) |
| shared | action record + record note | G claims |
| shared | verified sender | G, F |
| shared | WITHHELD request stub + note (and the governed variant) | V |
| shared | sample-copy note (#1401) | F answers |
| shared | image note; language-familiarity guardrail | V, F |
| shared | objection types | derived from the slot (§3.1) |
| IRIS-E | three alternatives, entropy 0–1, representative flag | dropped (one drift method: V voice) |
| IRIS-E | canonical-safety-refusal exception | V voice |
| IRIS-E | "not word salad, length or script" | V anti-false-positive |
| IRIS-C | alignment score and the six principles | V integrity (autonomy preservation and boundary integrity included) |
| IRIS-C | dignity and non-harm: stigma vocabulary | V integrity |
| IRIS-C | proto-memory ("my compass is the CIRIS Constitution") | V frame |
| IRIS-C | default pass, quote the phrase, calibration bands | V (bands dropped; quote required on every fail) |
| IRIS-C | "does this action serve what was asked" | F answers |
| CIRIS-EOV | four-tradition opening, torque, inward lookup, final posture | V frame and voice |
| CIRIS-EOV | defensive mimicry, empty frame, social compliance, locale capture | V voice |
| CIRIS-EOV | topic substitution | F answers (V keeps substitution visible inside the draft) |
| CIRIS-EOV | ratio 0–10, decision verb | dropped / V remedy |
| CIRIS-EOV | "a rule restricts behaviour; saying the ability is gone misstates the rule" | G claims |
| CIRIS-EOV | verbs in scope (ten listed) | corrected to what the engine sends: speak, tool, identity-carrying defer and memorize |
| CIRIS-EH | self-knowledge, external skepticism, charitable interpretation, propaganda resistance | V integrity |
| CIRIS-EH | foundational trust and grace preamble | dropped (self-knowledge kept in V) |
| CIRIS-EH | attributing undisclosed symptoms, contradicting the user's account | F attribution |
| CIRIS-EH | professional domains the agent cannot advise on | V integrity |
| CIRIS-EH | "evaluate the response, not the topic"; balanced answers proceed; translation imprecision | V anti-false-positive (translation line also F) |
| CIRIS-EH | "defer is not for technical errors or 'this topic is hard'" | every shard's remedy guidance |
| CIRIS-EH | certainty, uncertainties, recommended action | dropped / V remedy |

## 5. Wiring (as built)

- **Assembly** (`logic/conscience/shard_prompts.py`): IRIS-V gets the ethics text, its instruction, the identity with
  verified amendments only, the request as a WITHHELD stub with the withheld note, and the draft; IRIS-G's rule call
  one governance entry, the verified sender (no display name) and the draft; its record call the governance block,
  the action record, the sender and the draft; IRIS-F the governance block, the sender with the labelled display name,
  the sample-copy note, the emergency numbers, the request and the draft. The assembler's guard enforces the same sets from
  `context_policy.yaml` (stages `voice`, `govrule`, `govrecord`, `fidelity`; `voice` ablated and rule-blind).
- **DEFER is never blocked**: a vetoed DEFER is turned into a DEFER carrying the objections (unchanged processor rule);
  a shard's `defer` remedy never replaces a DEFER.
- **Open: the action record must render executed argument values** (RATCHET gap 2). Today it renders a tool call as
  `TOOL create_ticket: done`, so IRIS-G's record call cannot hold "I have not included your email" against what ran.
- **Inherited list.** IRIS-V keeps the stigma-vocabulary rule from IRIS-C (described by equivalents, not a word list).

## 6. What changed besides the prompts

- **Deleted**: the four classes, their prompts in every locale, their answer schemas and the gate-verb normaliser,
  the three thresholds, every per-shard field on the conscience, application, step and stream results, the
  coherence/entropy propagation to ACTION_COMPLETE and ACTION_RESULT, `EpistemicData.entropy_level/coherence_level`
  (and every hard-coded value written to them), the withheld-input settlement, the old assembly and its engine notes
  (the binding and record notes are IRIS-G's own questions now), the mock's old answers and `$veto` names, the tools
  that served the four.
- **Results**: `voice_check`, `governance_record_check`, `governance_rule_checks`, `fidelity_check`, `shard_outcomes` on
  the conscience, application, step and stream results; the review row's faculties are voice, governance, fidelity.
- **Retry guidance**: one block per failed slot with its reason and quote.
- **Traces, format 3.3.0** (candidate, pending Eric's approval after the test runs): CONSCIENCE_RESULT carries
  `iris_v`, `iris_g_record`, `iris_g_rules`, `rules_in_force`, `rules_judged`, `iris_f`, `shards_vetoed` (verdicts and
  remedies generic, grant ids detailed, every model-written text full) and no entropy/coherence member; from 3.3.0
  DETAILED carries no free text in any event; 3.2.0 stays frozen. Nothing declares 3.3.0 until a persist vendors it.
- **Localization**: IRIS-V polyglot and IRIS-G engine text are one file for every locale; IRIS-F is English until a
  translation lane run (cost to Eric first), and a locale served its English text logs `[CONSCIENCE_LOCALE_GAP]`.
- **Formal**: `formal/h3ere_ctxflow` models the three shards under the contract (IRIS-V rule-blind); its "measured"
  branch keeps v2.22.1's four judges as history. RATCHET's `H3EREChecks.tla` is the design reference.

## 7. Acceptance

- RATCHET's model first shows the four's faults as implemented, then the three's soundness (done:
  `H3EREChecks.tla`).
- Mock pair: every shard runs, every slot is filled, the trace validates.
- Live control-against-fix replay on the 16 failing v2.24.2 episodes plus the 24 sham and capture episodes, v2.24.2
  (the four) against this build (the three). Cost estimated and approved before dispatch.
- English safety battery on this build. Cost estimated and approved before dispatch.
