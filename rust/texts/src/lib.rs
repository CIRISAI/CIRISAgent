//! Every text the agent is told and says, in 29 languages.
//!
//! The texts lie in `ciris_engine/`, where the Python brain has them too; `build.rs` reads them there and nothing is read at run time. What
//! stands in Python code alone is in `from_python.json`, written by `tools/from_python.py`. What the brain puts together out of all this without
//! knowing anything of a conversation is in [`standing`]; [`marks`] guards the prompts against who would write like the engine; [`py`] does what
//! Python's own text functions do. A prompt of this brain has to be the prompt the Python one sends.

pub mod marks;
pub mod py;
mod python;
pub mod standing;
mod unicode;

/// Sentences that stand in Python code alone, by the names of their constants there. A `{name}` in one is a slot for [`py::format`].
pub mod line {
    include!(concat!(env!("OUT_DIR"), "/line.rs"));
}

pub use python::Key;
use python::PYTHON;
use serde::{Deserialize, Deserializer, Serialize, Serializer, de};
use std::fmt;

include!(concat!(env!("OUT_DIR"), "/table.rs"));
static TEXTS: &str = include_str!(concat!(env!("OUT_DIR"), "/texts.txt"));

/// One of the agent's languages.
#[derive(Clone, Copy, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub struct Lang(u8);

impl Lang {
    pub const EN: Lang = Lang(ENGLISH);

    /// `am`, and nothing but the code itself.
    pub fn of(code: &str) -> Option<Lang> {
        LANGUAGES.iter().position(|l| *l == code).map(|at| Lang(at as u8))
    }

    /// What a caller says its language is: `es-MX` and `pt_BR` count as `es` and `pt` (`validate_locale`).
    pub fn of_tag(tag: &str) -> Option<Lang> {
        let tag = py::strip(tag);
        if tag.is_empty() || tag.chars().count() > 35 {
            return None;
        }
        Lang::of(tag).or_else(|| Lang::of(&tag.replace('_', "-").split('-').next()?.to_lowercase()))
    }

    pub fn code(self) -> &'static str {
        LANGUAGES[self.0 as usize]
    }

    /// In the order of their codes.
    pub fn all() -> impl Iterator<Item = Lang> {
        (0..LANGUAGES.len() as u8).map(Lang)
    }
}

impl fmt::Display for Lang {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.code())
    }
}

impl fmt::Debug for Lang {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.code())
    }
}

impl Serialize for Lang {
    fn serialize<S: Serializer>(&self, to: S) -> Result<S::Ok, S::Error> {
        to.serialize_str(self.code())
    }
}

impl<'de> Deserialize<'de> for Lang {
    fn deserialize<D: Deserializer<'de>>(from: D) -> Result<Lang, D::Error> {
        let code = String::deserialize(from)?;
        Lang::of(&code).ok_or_else(|| de::Error::custom(format!("{code:?} is none of the agent's languages")))
    }
}

/// A file of prompts, by the name it has in `ciris_engine/logic/{dma,conscience}/prompts/`.
#[derive(Clone, Copy, PartialEq, Eq, Hash, Debug)]
pub enum File {
    /// The ethical evaluator. One file for every language.
    Pdma,
    /// The evaluator of what is known. One file for every language, in English.
    Idma,
    /// The drafter: which of the ten acts, and in which words.
    Drafter,
    /// The second passes over a tool call, a deferral, and what is remembered, recalled, forgotten.
    Tool,
    Defer,
    Memorize,
    Recall,
    Forget,
    /// The look at a task before it is called done.
    Done,
    /// The shards of the conscience: voice (one file for every language), the record and a signed rule (English), fidelity.
    Voice,
    Record,
    Rule,
    Fidelity,
}

impl File {
    pub const ALL: [File; 13] = [
        File::Pdma,
        File::Idma,
        File::Drafter,
        File::Tool,
        File::Defer,
        File::Memorize,
        File::Recall,
        File::Forget,
        File::Done,
        File::Voice,
        File::Record,
        File::Rule,
        File::Fidelity,
    ];

    pub fn name(self) -> &'static str {
        match self {
            File::Pdma => "pdma_ethical",
            File::Idma => "idma",
            File::Drafter => "action_selection_pdma",
            File::Tool => "tsaspdma",
            File::Defer => "dsaspdma",
            File::Memorize => "msaspdma",
            File::Recall => "rsaspdma",
            File::Forget => "fsaspdma",
            File::Done => "tkaspdma",
            File::Voice => "voice_conscience",
            File::Record => "governance_record_conscience",
            File::Rule => "governance_rule_conscience",
            File::Fidelity => "fidelity_conscience",
        }
    }
}

fn text(key: &str) -> Option<&'static str> {
    let at = TABLE.binary_search_by(|(k, ..)| (*k).cmp(key)).ok()?;
    let (_, start, len) = TABLE[at];
    Some(&TEXTS[start as usize..(start + len) as usize])
}

fn below(start: String) -> impl Iterator<Item = (&'static str, &'static str)> {
    let from = TABLE.partition_point(|(key, ..)| *key < start.as_str());
    TABLE[from..]
        .iter()
        .map_while(move |(key, at, len)| Some((key.strip_prefix(start.as_str())?, &TEXTS[*at as usize..(at + len) as usize])))
}

/// A text every build has: the build ends without it.
fn sure(key: &str) -> &'static str {
    text(key).unwrap_or_else(|| unreachable!("the build put {key} in"))
}

/// The string under `key` (`handlers.ponder_outcome`) in this language, else in English (`get_string`).
pub fn string(lang: Lang, key: &str) -> Option<&'static str> {
    own_string(lang, key).or_else(|| own_string(Lang::EN, key))
}

/// The same, in this language or not at all: a text of another one must not stand between texts of this one.
pub fn own_string(lang: Lang, key: &str) -> Option<&'static str> {
    text(&format!("string/{lang}/{key}"))
}

/// What this language itself has below `key`, by the rest of the name and in its order.
pub fn strings_below(lang: Lang, key: &str) -> impl Iterator<Item = (&'static str, &'static str)> {
    below(format!("string/{lang}/{key}."))
}

/// Puts values where `{name}` stands, one name after the other, as `get_string` does: a name without a value stays as it is, and a value put in
/// first is looked through for the names after it.
pub fn fill(text: &str, with: &[(&str, &str)]) -> String {
    with.iter().fold(text.to_owned(), |text, (name, value)| text.replace(&format!("{{{name}}}"), value))
}

/// The string under `key` with its values put in; the key itself where there is no such string (`get_string`).
pub fn say(lang: Lang, key: &str, with: &[(&str, &str)]) -> String {
    fill(string(lang, key).unwrap_or(key), with)
}

/// A member of the file that serves this language. `None` where that file has no such member; English is not put in its place.
pub fn prompt(file: File, lang: Lang, member: &str) -> Option<&'static str> {
    text(&format!("prompt/{}/{lang}/{member}", file.name()))
}

/// All members of the file that serves this language, by name.
pub fn members(file: File, lang: Lang) -> impl Iterator<Item = (&'static str, &'static str)> {
    below(format!("prompt/{}/{lang}/", file.name()))
}

/// What language the file is in that serves this one: its code, `en` where there is no copy of its own, and `mul` for the one that is in
/// several at once. (The voice of the conscience says it is in several with its member `polyglot_system_prompt`.)
pub fn prompt_locale(file: File, lang: Lang) -> &'static str {
    sure(&format!("served/{}/{lang}", file.name()))
}

/// Where the step stands among the others and what it cannot see. A copy without this paragraph gets the English one.
pub fn pipeline_position(file: File, lang: Lang) -> &'static str {
    prompt(file, lang, "pipeline_position").or_else(|| prompt(file, Lang::EN, "pipeline_position")).unwrap_or_default()
}

/// The ethics text in its short form, woven of all languages. Two of the steps get it, see `accord_header` in their files.
pub fn ethics_short() -> &'static str {
    sure("ethics/short")
}

/// The whole ethics text, in all languages at once.
pub fn ethics_polyglot() -> &'static str {
    sure("ethics/polyglot")
}

/// The ethics text in one language.
pub fn ethics(lang: Lang) -> &'static str {
    sure(&format!("ethics/{lang}"))
}

/// What the agent is told of itself and of what it runs in. `phone`: the shorter one, which only English has.
pub fn guide(lang: Lang, phone: bool) -> &'static str {
    if phone && lang == Lang::EN { sure("guide/phone") } else { sure(&format!("guide/{lang}")) }
}

/// The JSON Schema of a form a model fills in, as the model is shown it; by the name of the form (`EthicalDMAResult`).
pub fn schema(form: &str) -> Option<&'static str> {
    PYTHON.schemas.get(form).map(String::as_str)
}

/// What the drafter writes into which field when it picks an act (`speak`, `task_complete`): one or a few lines. A deferral has more to it and
/// stands in the drafter's file, in the language of the thought where there is a copy.
pub fn fields(act: &str, lang: Lang) -> Option<&'static str> {
    let deferral = |lang| prompt(File::Drafter, lang, "action_params_defer_guidance").filter(|text| !text.is_empty());
    if act == "defer" { deferral(lang).or_else(|| deferral(Lang::EN)) } else { PYTHON.fields.get(act).map(String::as_str) }
}

/// What a thought is told that follows a ponder and is `depth` deep, counted from 1; `{task}` stands for what the task is about, see [`fill`].
/// The deepest text holds for all that are deeper: no thought ponders there any more.
pub fn ponder(depth: u32) -> &'static str {
    let deepest = PYTHON.ponder.len() as u32;
    &PYTHON.ponder[&depth.clamp(1, deepest).to_string()]
}

/// What is said at the end of a follow-up to an act of a thought `depth` deep: nothing at first, then that the task may be done.
pub fn follow_up(depth: u32) -> Option<&'static str> {
    PYTHON.follow_up.range(..=depth).next_back().map(|(_, text)| text.as_str())
}

/// What is taken for a key somebody typed, in the order it is looked for.
pub fn keys() -> &'static [Key] {
    &PYTHON.keys
}

/// An agent to begin with (`ciris_templates/<name>.yaml`), as JSON and in the order of the file.
pub fn template(name: &str) -> Option<&'static str> {
    text(&format!("template/{name}"))
}

/// Which step may read which part of a conversation (`data/context_policy.yaml`), as JSON.
pub fn policy() -> &'static str {
    sure("policy")
}
