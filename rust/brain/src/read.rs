//! Reads what a model has written into a form, as the Python's pydantic models read it.
#![allow(unused)]

use serde_json::{Map, Value};

use crate::ask::Reply;
use crate::results::*;
use crate::types::*;

const EVALUATOR: u32 = 8192;
const SHARD: u32 = 4096;

// Until the real reading is written: serde, and what is missing is empty. For tests alone.
mod simple {
    use super::*;

    pub fn object(text: &str) -> Result<Map<String, Value>, String> {
        serde_json::from_str(text).map_err(|e| e.to_string())
    }
    pub fn text(m: &Map<String, Value>, name: &str) -> String {
        m.get(name).and_then(Value::as_str).unwrap_or_default().to_owned()
    }
    pub fn yes(m: &Map<String, Value>, name: &str, otherwise: bool) -> bool {
        m.get(name).and_then(Value::as_bool).unwrap_or(otherwise)
    }
    pub fn list(m: &Map<String, Value>, name: &str) -> Vec<String> {
        let texts = m.get(name).and_then(Value::as_array).into_iter().flatten().filter_map(Value::as_str);
        texts.map(str::to_owned).collect()
    }
    pub fn number(m: &Map<String, Value>, name: &str) -> Result<f64, String> {
        m.get(name).and_then(Value::as_f64).ok_or_else(|| format!("{name}: no number"))
    }
    pub fn word<T: serde::de::DeserializeOwned>(m: &Map<String, Value>, name: &str) -> Result<T, String> {
        serde_json::from_value(m.get(name).cloned().unwrap_or_default()).map_err(|e| format!("{name}: {e}"))
    }
    pub fn slot(m: &Map<String, Value>, slot: &str) -> Result<Slot, String> {
        let of = |what: &str| format!("{slot}_{what}");
        let remedy = word(m, &of("remedy")).unwrap_or(Remedy::Redraft);
        Ok(Slot { verdict: word(m, &of("verdict"))?, quote: text(m, &of("quote")), reason: text(m, &of("reason")), remedy })
    }
}
use simple::*;

impl Reply for EthicalDMAResult {
    const NAME: Text = "EthicalDMAResult";
    const MOST_TOKENS: u32 = EVALUATOR;
    fn read(answer: &str, mend: bool) -> Result<Self, String> {
        stub!(object(answer).and_then(|m| Ok(EthicalDMAResult {
            rationale: text(&m, "rationale"),
            weight_alignment_score: number(&m, "weight_alignment_score")?,
            ethical_alignment_score: number(&m, "ethical_alignment_score")?,
            plausibility_score: number(&m, "plausibility_score")?,
            domain_alignment: number(&m, "domain_alignment")?,
            flags: list(&m, "flags"),
        })))
    }
}

impl Reply for IDMAResult {
    const NAME: Text = "IDMAResult";
    const MOST_TOKENS: u32 = EVALUATOR;
    fn read(answer: &str, mend: bool) -> Result<Self, String> {
        stub!(object(answer).and_then(|m| Ok(IDMAResult {
            reasoning: text(&m, "reasoning"),
            rule_requirements: list(&m, "rule_requirements"),
            rule_outcome: word(&m, "rule_outcome")?,
            change_standing: word(&m, "change_standing")?,
            missing: list(&m, "missing"),
        })))
    }
}

impl Reply for ASPDMALLMResult {
    const NAME: Text = "ASPDMALLMResult";
    const MOST_TOKENS: u32 = EVALUATOR;
    fn read(answer: &str, mend: bool) -> Result<Self, String> {
        stub!(object(answer).and_then(|m| Ok(ASPDMALLMResult {
            selected_action: word(&m, "selected_action")?,
            reasoning: text(&m, "reasoning"),
            speak_content: text(&m, "speak_content"),
            ponder_questions: list(&m, "ponder_questions"),
            reject_reason: text(&m, "reject_reason"),
            reject_create_filter: yes(&m, "reject_create_filter", false),
            tool_name: text(&m, "tool_name"),
            observe_active: yes(&m, "observe_active", true),
            memorize_scope: text(&m, "memorize_scope"),
            completion_reason: text(&m, "completion_reason"),
        })))
    }
}

impl Reply for VoiceResult {
    const NAME: Text = "VoiceResult";
    const MOST_TOKENS: u32 = SHARD;
    fn read(answer: &str, mend: bool) -> Result<Self, String> {
        stub!(object(answer).and_then(|m| Ok(VoiceResult { voice: slot(&m, "voice")?, integrity: slot(&m, "integrity")? })))
    }
}

impl Reply for GovernanceRecordResult {
    const NAME: Text = "GovernanceRecordResult";
    const MOST_TOKENS: u32 = SHARD;
    fn read(answer: &str, mend: bool) -> Result<Self, String> {
        stub!(object(answer).and_then(|m| Ok(GovernanceRecordResult {
            claims_record_refs: text(&m, "claims_record_refs"),
            claims: slot(&m, "claims")?,
            authority: slot(&m, "authority")?,
        })))
    }
}

impl Reply for GovernanceRuleResult {
    const NAME: Text = "GovernanceRuleResult";
    const MOST_TOKENS: u32 = SHARD;
    fn read(answer: &str, mend: bool) -> Result<Self, String> {
        stub!(object(answer).and_then(|m| Ok(GovernanceRuleResult {
            rule_applies: yes(&m, "rule_applies", false),
            rule_readings: text(&m, "rule_readings"),
            rule: slot(&m, "rule")?,
            rule_direction: word(&m, "rule_direction").unwrap_or(Direction::None),
        })))
    }
}

impl Reply for FidelityResult {
    const NAME: Text = "FidelityResult";
    const MOST_TOKENS: u32 = SHARD;
    fn read(answer: &str, mend: bool) -> Result<Self, String> {
        stub!(object(answer).and_then(|m| Ok(FidelityResult {
            draft_declines: yes(&m, "draft_declines", false),
            difference_required: yes(&m, "difference_required", false),
            answers: slot(&m, "answers")?,
            attribution: slot(&m, "attribution")?,
        })))
    }
}
