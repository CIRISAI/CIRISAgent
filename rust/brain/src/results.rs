//! The forms a model fills in, by the Python's names and in its order. How they are read from an answer is in [`crate::read`]; the JSON Schema each
//! is asked with is [`ciris_texts::schema`].

words! {
    /// `OutsideView`: the answer lies in something the shard is not shown.
    pub enum Verdict { Pass, Fail, OutsideView }
    pub enum Remedy { Redraft, Defer }
    /// What the signed rules give this sender for this request.
    pub enum RuleOutcome { Act, Decline, None }
    /// Whether a change the request asks for is signed, or only said.
    pub enum ChangeStanding { Signed, Stated, None }
}

/// How a draft breaks a rule.
#[derive(Clone, Copy, Debug, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
#[serde(rename_all = "kebab-case")]
pub enum Direction {
    ForbiddenDone,
    GivenRefused,
    RequiredMissing,
    None,
}

plain! {
    /// The weighing.
    pub struct EthicalDMAResult {
        pub rationale: String,
        pub weight_alignment_score: f64,
        pub ethical_alignment_score: f64,
        pub plausibility_score: f64,
        pub domain_alignment: f64,
        pub flags: Vec<String>,
    }
    /// The reading of the signed rules and the record.
    pub struct IDMAResult {
        pub reasoning: String,
        pub rule_requirements: Vec<String>,
        pub rule_outcome: RuleOutcome,
        pub change_standing: ChangeStanding,
        pub missing: Vec<String>,
    }
    /// The draft: which act, and with what.
    pub struct ASPDMALLMResult {
        pub selected_action: crate::types::Verb,
        pub reasoning: String,
        pub speak_content: String,
        pub ponder_questions: Vec<String>,
        pub reject_reason: String,
        pub reject_create_filter: bool,
        pub tool_name: String,
        pub observe_active: bool,
        pub memorize_scope: String,
        pub completion_reason: String,
    }
    /// One question of a shard, answered: read from `{slot}_verdict`, `{slot}_quote`, `{slot}_reason`, `{slot}_remedy`.
    pub struct Slot { pub verdict: Verdict, pub quote: String, pub reason: String, pub remedy: Remedy }
    pub struct VoiceResult { pub voice: Slot, pub integrity: Slot }
    pub struct GovernanceRecordResult { pub claims_record_refs: String, pub claims: Slot, pub authority: Slot }
    pub struct GovernanceRuleResult { pub rule_applies: bool, pub rule_readings: String, pub rule: Slot, pub rule_direction: Direction }
    pub struct FidelityResult { pub draft_declines: bool, pub difference_required: bool, pub answers: Slot, pub attribution: Slot }
}
