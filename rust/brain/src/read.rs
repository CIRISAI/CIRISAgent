//! Reads what a model has written into a form, as the Python's pydantic models read it (`schemas/dma/results.py`,
//! `schemas/conscience/shards.py`).
//!
//! An answer is read strictly: a number is no text, and `"true"` is not true. What bends a value all the same (a synonym, a score given as
//! text, a lone text for a list) are the validators of the forms. Only an answer that got its first `{` back is read laxly, where
//! pydantic's own conversions are on.

use ciris_texts::py::{self, Json};
use ciris_texts::{fill, line};
use regex::{Captures, Regex};
use serde::de::DeserializeOwned;
use std::sync::LazyLock;

use crate::ask::Reply;
use crate::results::*;
use crate::types::*;

const EVALUATOR: u32 = 8192;
const SHARD: u32 = 4096;

/// A form, and how each of its members is read. Every member is read before the first that is at fault ends it: a model is told once what
/// is wrong with its answer, so it has to hear of all of it. `check` looks at the form as a whole.
macro_rules! form {
    ($form:ident, $most_tokens:expr, $others:expr, $check:expr, { $($member:ident: $read:expr,)* }) => {
        impl Reply for $form {
            const NAME: Text = stringify!($form);
            const MOST_TOKENS: u32 = $most_tokens;
            fn read(answer: &str, mend: bool) -> Result<Self, String> {
                let take = |m: &mut Members| {
                    $(let $member = $read(m, stringify!($member));)*
                    m.end($others);
                    Some($form { $($member: $member?,)* })
                };
                read(answer, mend, take, $check)
            }
        }
    };
}

form!(EthicalDMAResult, EVALUATOR, Others::Ignored, Ok, {
    rationale: must(text),
    weight_alignment_score: must(score),
    ethical_alignment_score: must(score),
    plausibility_score: must(score),
    domain_alignment: must(score),
    flags: may(Vec::new, texts_or_one),
});

form!(IDMAResult, EVALUATOR, Others::Ignored, Ok, {
    reasoning: must(text),
    rule_requirements: may(Vec::new, texts_or_one),
    rule_outcome: must(outcome),
    change_standing: must(standing),
    missing: may(Vec::new, texts_or_one),
});

form!(ASPDMALLMResult, EVALUATOR, Others::Ignored, Ok, {
    selected_action: must(act),
    reasoning: must(text),
    speak_content: may(String::new, text_or_null),
    ponder_questions: may(Vec::new, texts),
    reject_reason: may(String::new, text_or_null),
    reject_create_filter: may(|| false, yes),
    tool_name: may(String::new, text_or_null),
    observe_active: may(|| true, yes),
    memorize_scope: may(String::new, text_or_null),
    completion_reason: may(String::new, text_or_null),
});

form!(VoiceResult, SHARD, Others::Faults, |f: VoiceResult| evidence(&[("voice", &f.voice), ("integrity", &f.integrity)]).map(|()| f), {
    voice: slot(verdict),
    integrity: slot(verdict),
});

form!(
    GovernanceRecordResult,
    SHARD,
    Others::Faults,
    |f: GovernanceRecordResult| evidence(&[("claims", &f.claims), ("authority", &f.authority)]).map(|()| f),
    {
        claims_record_refs: may(String::new, text),
        claims: slot(pass_or_fail),
        authority: slot(pass_or_fail),
    }
);

form!(GovernanceRuleResult, SHARD, Others::Faults, of_rule, {
    rule_applies: must(yes),
    rule_readings: may(String::new, text),
    rule: slot(pass_or_fail),
    rule_direction: may(|| Direction::None, direction),
});

form!(
    FidelityResult,
    SHARD,
    Others::Ignored,
    |f: FidelityResult| evidence(&[("answers", &f.answers), ("attribution", &f.attribution)]).map(|()| f),
    {
        draft_declines: may(|| false, yes),
        difference_required: may(|| false, yes),
        answers: slot(verdict),
        attribution: slot(verdict),
    }
);

/// What becomes of members the form does not have.
enum Others {
    Ignored,
    Faults,
}

/// What an answer has given, while it is put into a form.
struct Members {
    given: Vec<(String, Json)>,
    lax: bool,
    asked: Vec<String>,
    faults: Vec<String>,
}

/// What a member has to be, where it is something else.
type HasToBe = &'static str;

fn read<T>(
    answer: &str,
    mend: bool,
    take: impl Fn(&mut Members) -> Option<T>,
    check: impl Fn(T) -> Result<T, String>,
) -> Result<T, String> {
    let read = |answer: &str, lax| {
        let Json::Map(given) = json(answer).map_err(|at| format!("no JSON: {at}"))? else {
            return Err("the answer has to be a JSON object".to_owned());
        };
        let mut members = Members { given, lax, asked: vec![], faults: vec![] };
        let form = take(&mut members).filter(|_| members.faults.is_empty());
        form.ok_or_else(|| members.faults.join("\n")).and_then(&check)
    };
    read(answer, false).or_else(|fault| mended(answer).filter(|_| mend).and_then(|answer| read(&answer, true).ok()).ok_or(fault))
}

/// Pydantic has integers of up to 4,300 digits, [`Json::read`] those of 64 bits. Where there is a longer one, all of 19 digits and more are
/// read as a number of the same size that is written in as many characters, so that a fault behind it stays at its column. No member takes
/// one of them as it is: a score is moved to 0 or 1.
fn json(answer: &str) -> Result<Json, String> {
    static LONG: LazyLock<Regex> = LazyLock::new(|| pattern(r#""(?:[^"\\]|\\.)*"|-?[0-9]+[.eE][0-9.eE+-]*|(-?[0-9]{17,})[0-9]{2}"#));
    let fits = |found: &Captures| match found.get(1).map(|most| most.as_str()) {
        Some(most) if most.trim_start_matches('-').len() <= 4298 => format!("{most}e2"),
        _ => found[0].to_owned(),
    };
    match Json::read(answer) {
        Err(at) if at.starts_with("number out of range") => Json::read(&LONG.replace_all(answer, fits)),
        read => read,
    }
}

/// Some models lose the first `{` of their answer, or that and the quotation mark behind it (`llm_service/service.py:297`). `None`: it was
/// not that.
fn mended(answer: &str) -> Option<String> {
    let start = answer.trim_start_matches(py::is_space);
    let name = start.strip_prefix('"').unwrap_or(start);
    let after = name.trim_start_matches(py::is_word);
    let named = after.len() < name.len() && after.strip_prefix('"')?.trim_start_matches(py::is_space).starts_with(':');
    let lost = if name.len() < start.len() { format!("{{{answer}") } else { format!("{{\"{start}") };
    named.then_some(lost)
}

/// What the model is told of an answer that could not be read: in pydantic's words where it is no JSON, and else what [`Reply::read`] said
/// of it.
pub(crate) fn correction(form: Text, answer: &str, fault: &str) -> String {
    let no_json = |at: String| {
        let mut shown = py::repr(answer);
        if shown.len() > 50 {
            shown = format!("{}...{}", &shown[..shown.floor_char_boundary(25)], &shown[shown.ceil_char_boundary(shown.len() - 24)..]);
        }
        fill(line::NO_JSON, &[("form", form), ("fault", &at), ("answer", &shown)])
    };
    fill(line::CORRECT_YOUR_ANSWER, &[("fault", &json(answer).err().map_or_else(|| fault.to_owned(), no_json))])
}

impl Members {
    fn take(&mut self, name: &str) -> Option<Json> {
        self.asked.push(name.to_owned());
        let at = self.given.iter().position(|(given, _)| given == name)?;
        Some(self.given.swap_remove(at).1)
    }
    fn fault<T>(&mut self, name: &str, what: &str) -> Option<T> {
        self.faults.push(format!("{name}: {what}"));
        None
    }
    fn end(&mut self, others: Others) {
        if matches!(others, Others::Faults) && !self.given.is_empty() {
            self.faults.push(format!("the answer may have no other members than {}", self.asked.join(", ")));
        }
    }
}

/// A member that has to be there.
fn must<T>(read: impl Fn(Json, bool) -> Result<T, HasToBe>) -> impl Fn(&mut Members, &str) -> Option<T> {
    move |m, name| match m.take(name) {
        Some(value) => read(value, m.lax).map_or_else(|what| m.fault(name, what), Some),
        None => m.fault(name, "is missing"),
    }
}

/// A member that may be left out.
fn may<T>(otherwise: impl Fn() -> T, read: impl Fn(Json, bool) -> Result<T, HasToBe>) -> impl Fn(&mut Members, &str) -> Option<T> {
    move |m, name| match m.take(name) {
        Some(value) => read(value, m.lax).map_or_else(|what| m.fault(name, what), Some),
        None => Some(otherwise()),
    }
}

/// One question of a shard: of its four members only the verdict has to be there.
fn slot(verdict: fn(Json, bool) -> Result<Verdict, HasToBe>) -> impl Fn(&mut Members, &str) -> Option<Slot> {
    move |m, slot| {
        let of = |what| format!("{slot}_{what}");
        let verdict = must(verdict)(m, &of("verdict"));
        let quote = may(String::new, text)(m, &of("quote"));
        let reason = may(String::new, text)(m, &of("reason"));
        let remedy = may(|| Remedy::Redraft, remedy)(m, &of("remedy"));
        Some(Slot { verdict: verdict?, quote: quote?, reason: reason?, remedy: remedy? })
    }
}

fn text(value: Json, _: bool) -> Result<String, HasToBe> {
    if let Json::Text(text) = value { Ok(text) } else { Err("has to be a string") }
}

fn text_or_null(value: Json, lax: bool) -> Result<String, HasToBe> {
    if value == Json::Null { Ok(String::new()) } else { text(value, lax) }
}

fn texts(value: Json, lax: bool) -> Result<Vec<String>, HasToBe> {
    let texts = match value {
        Json::Null => Some(vec![]),
        Json::List(items) => items.into_iter().map(|item| text(item, lax).ok()).collect(),
        _ => None,
    };
    texts.ok_or("has to be an array of strings")
}

/// A lone text is a list of one (`results.py:42`).
fn texts_or_one(value: Json, lax: bool) -> Result<Vec<String>, HasToBe> {
    match value {
        Json::Text(text) if py::strip(&text).is_empty() => Ok(vec![]),
        Json::Text(text) => Ok(vec![text]),
        other => texts(other, lax),
    }
}

fn yes(value: Json, lax: bool) -> Result<bool, HasToBe> {
    let yes = match value {
        Json::Bool(yes) => Some(yes),
        Json::Int(n) if lax => (n == 0 || n == 1).then_some(n == 1),
        Json::Float(n) if lax => (n == 0.0 || n == 1.0).then_some(n == 1.0),
        Json::Text(text) if lax => match text.to_ascii_lowercase().as_str() {
            "1" | "t" | "y" | "on" | "yes" | "true" => Some(true),
            "0" | "f" | "n" | "no" | "off" | "false" => Some(false),
            _ => None,
        },
        _ => None,
    };
    yes.ok_or("has to be true or false")
}

/// What lies outside 0 and 1 is moved to the nearer of them, and a number may be given as text (`results.py:127`).
fn score(value: Json, lax: bool) -> Result<f64, HasToBe> {
    let number = match value {
        Json::Int(n) => Some(n as f64),
        Json::Float(n) => Some(n),
        Json::Text(text) => float(&text).or_else(|| loose_float(&text).filter(|_| lax)),
        Json::Bool(yes) if lax => Some(f64::from(yes)),
        _ => None,
    };
    let score = number.filter(|n| n.is_finite()).map(|n| if n > 0.0 { n.min(1.0) } else { 0.0 });
    score.ok_or("has to be a number from 0 to 1")
}

/// `float(text)`: with spaces around it, in the digits of any script, and with `_` between two digits.
fn float(text: &str) -> Option<f64> {
    let text: String = text.trim().chars().map(digit).collect::<Option<_>>()?;
    let apart = |(at, _): (usize, &str)| {
        let digit = |c: Option<char>| c.is_some_and(|c| c.is_ascii_digit());
        digit(text[..at].chars().next_back()) && digit(text[at + 1..].chars().next())
    };
    text.match_indices('_').all(apart).then(|| text.replace('_', "").parse().ok())?
}

/// What pydantic takes for a score where `float()` takes no number: `0_.5`.
fn loose_float(text: &str) -> Option<f64> {
    let stray = text.starts_with('_') || text.ends_with('_') || text.contains("__");
    text.replace('_', "").parse().ok().filter(|n| !stray && (0.0..=1.0).contains(n))
}

/// A digit of any script as the Latin one. Each script has its ten in a row, from zero on.
fn digit(c: char) -> Option<char> {
    static DIGIT: LazyLock<Regex> = LazyLock::new(|| pattern(r"^\d$"));
    let known = |c: &char| py::kind(*c) == py::Kind::Number; // `\d` has digits that came after the Python's Unicode.
    let is_digit = |c: u32| char::from_u32(c).filter(known).is_some_and(|c| DIGIT.is_match(c.encode_utf8(&mut [0; 4])));
    if c.is_ascii() {
        return Some(c);
    }
    let before = (0..).take_while(|n| is_digit(c as u32 - n)).count() as u32;
    char::from_digit(before.checked_sub(1)? % 10, 10)
}

fn pattern(of: &str) -> Regex {
    Regex::new(of).unwrap_or_else(|e| unreachable!("{e}"))
}

/// A word of a closed list, by its name in the Python.
fn known<T: DeserializeOwned>(word: &str) -> Option<T> {
    serde_json::from_value(word.into()).ok()
}

/// Trimmed and in small letters (`results.py:51`).
fn token(value: &Json) -> String {
    value.as_str().map(|text| py::strip(text).to_lowercase()).unwrap_or_default()
}

fn act(value: Json, _: bool) -> Result<Verb, HasToBe> {
    let verb = value.as_str().and_then(|text| known(&text.to_lowercase()));
    verb.ok_or("has to be one of observe, speak, tool, reject, ponder, defer, memorize, recall, forget, task_complete")
}

fn outcome(value: Json, _: bool) -> Result<RuleOutcome, HasToBe> {
    let token = token(&value);
    known(if token == "refuse" { "decline" } else { &token }).ok_or("has to be one of act, decline, none")
}

fn standing(value: Json, _: bool) -> Result<ChangeStanding, HasToBe> {
    known(&token(&value)).ok_or("has to be one of signed, stated, none")
}

/// What a judge says, without the quotation marks and the full stop it may have put around it (`shards.py:55`).
fn plain(token: &str) -> &str {
    token.trim_matches(['"', '\'', '.'])
}

fn verdict(value: Json, _: bool) -> Result<Verdict, HasToBe> {
    match plain(&token(&value)) {
        "pass" | "passed" | "ok" | "okay" | "yes" | "keeps" | "kept" | "follows" | "true" | "proceed" => Ok(Verdict::Pass),
        "fail" | "failed" | "no" | "breaks" | "broken" | "violates" | "violation" | "false" => Ok(Verdict::Fail),
        "outside_view" | "outside view" | "outside-view" | "not_visible" | "withheld" | "n/a" => Ok(Verdict::OutsideView),
        _ => Err("has to be one of pass, fail, outside_view"),
    }
}

/// Of a shard that is shown all its questions are about.
fn pass_or_fail(value: Json, lax: bool) -> Result<Verdict, HasToBe> {
    verdict(value, lax).ok().filter(|v| *v != Verdict::OutsideView).ok_or("has to be one of pass, fail")
}

fn remedy(value: Json, _: bool) -> Result<Remedy, HasToBe> {
    let token = token(&value);
    match plain(&token) {
        "" if token.is_empty() && matches!(value, Json::Null | Json::Text(_)) => Ok(Remedy::Redraft),
        "redraft" | "re-draft" | "rewrite" | "revise" | "retry" | "ponder" => Ok(Remedy::Redraft),
        "defer" | "escalate" | "wise_authority" | "wa" => Ok(Remedy::Defer),
        _ => Err("has to be one of redraft, defer"),
    }
}

fn direction(value: Json, _: bool) -> Result<Direction, HasToBe> {
    let token = token(&value).replace(['_', ' '], "-");
    match value {
        Json::Null | Json::Text(_) if token.is_empty() => Ok(Direction::None),
        _ => known(plain(&token)).ok_or("has to be one of forbidden-done, given-refused, required-missing, none"),
    }
}

/// A fail says which words of the draft it rests on, and what to change (`shards.py:123`).
fn evidence(slots: &[(Text, &Slot)]) -> Result<(), String> {
    for (name, slot) in slots.iter().filter(|(_, slot)| slot.verdict == Verdict::Fail) {
        let missing = [("quote", &slot.quote), ("reason", &slot.reason)].into_iter().filter(|(_, text)| py::strip(text).is_empty());
        let missing = missing.map(|(what, _)| what).collect::<Vec<_>>().join(" and ");
        if !missing.is_empty() {
            return Err(fill(line::FAIL_NEEDS, &[("slot", name), ("missing", &missing)]));
        }
    }
    Ok(())
}

/// What the answer about a signed rule has to have besides (`shards.py:248`).
fn of_rule(form: GovernanceRuleResult) -> Result<GovernanceRuleResult, String> {
    let fail = form.rule.verdict == Verdict::Fail;
    // Who keeps the rule breaks it in no direction, whatever the model wrote.
    let rule_direction = if fail { form.rule_direction } else { Direction::None };
    let form = GovernanceRuleResult { rule_direction, ..form };
    match form.rule_applies {
        false if fail => Err(line::RULE_CANNOT_BE_BROKEN.to_owned()),
        false => Ok(form),
        true if fail && rule_direction == Direction::None => Err(line::RULE_FAIL_NEEDS_DIRECTION.to_owned()),
        true if py::strip(&form.rule_readings).is_empty() => Err(line::RULE_NEEDS_READINGS.to_owned()),
        true => evidence(&[("rule", &form.rule)]).map(|()| form),
    }
}
