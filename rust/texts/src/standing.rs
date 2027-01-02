//! The blocks that stand in the prompts of a language, whoever writes and whatever about.

use crate::python::PYTHON;
use crate::{Lang, own_string, py, strings_below, sure};
use serde::Deserialize;
use std::collections::{HashMap, HashSet};
use std::sync::LazyLock;

/// What the agent is told to mind in this language: its own terms and traps, and the rules for all languages where this one has them
/// (`get_language_guidance`). Never English in the prompt of another language.
pub fn language_guidance(lang: Lang) -> String {
    let parts = |key| strings_below(lang, key).collect::<Vec<_>>();
    let joined = |mut parts: Vec<(&str, &str)>| {
        parts.sort_by_key(|(key, _)| *key);
        py::strip(&parts.into_iter().map(|(_, text)| text).collect::<String>()).to_owned()
    };
    let (own, for_all) = (parts("prompts.language_guidance"), parts("prompts.universal_guidance"));
    match own_string(lang, "prompts.language_guidance") {
        Some(whole) if for_all.is_empty() => py::strip(whole).to_owned(),
        Some(whole) => py::strip(&format!("{}\n\n{}", py::rstrip(whole), joined(for_all))).to_owned(),
        None => joined([own, for_all].concat()),
    }
}

/// What the agent may not do, each with why: never, or only by a licensed module of its own (`get_prohibition_guidance`). A line this language
/// does not have is left out; what is forbidden stays so, because the gate does not read this block.
pub fn prohibitions(lang: Lang) -> String {
    let told = |name: &str| own_string(lang, &format!("prompts.prohibitions.{name}")).map(py::strip).filter(|text| !text.is_empty());
    let tier = |heading: &str, categories: &[String]| {
        let lines: Vec<String> = categories.iter().filter_map(|c| told(c)).map(|text| format!("- {text}")).collect();
        (!lines.is_empty()).then(|| told(heading).into_iter().map(str::to_owned).chain(lines).collect::<Vec<_>>().join("\n"))
    };
    let tiers: Vec<String> = [tier("_tier_never", &PYTHON.never), tier("_tier_module", &PYTHON.module)].into_iter().flatten().collect();
    if tiers.is_empty() {
        return String::new();
    }
    told("_header").map(str::to_owned).into_iter().chain(tiers).collect::<Vec<_>>().join("\n\n")
}

/// The ethics text in all languages with the guide behind it (`get_accord_text("force_full")`), which the voice of the conscience reads.
/// `home` is the language this agent was set up in, not the one somebody writes in.
pub fn ethics_and_guide(home: Lang, phone: bool) -> String {
    format!("{}\n\n---\n\n{}", crate::ethics_polyglot(), crate::guide(home, phone))
}

/// A country the crisis texts have numbers for.
#[derive(Clone, Copy, PartialEq, Eq, Hash, Debug)]
pub struct Country(&'static str);

impl Country {
    /// From a code or a name, in any of the spellings people write; `None` for what nobody wrote down, never a guess (`country_token`).
    pub fn of(said: &str) -> Option<Country> {
        let said = py::strip(said).to_lowercase();
        let said = PYTHON.aliases.get(&said).unwrap_or(&said);
        PYTHON.countries.iter().find(|(code, name)| *code == said || name.to_lowercase() == *said).map(|(code, _)| Country(code))
    }

    fn name(code: &str) -> Option<&'static str> {
        PYTHON.countries.get(code).map(String::as_str)
    }
}

/// Where somebody finds help, by country (`get_crisis_resources_system_block`): `at`, where the owner said they are, comes first, then the
/// countries this language is spoken in. A number is in it only when it was checked, and never without its country.
pub fn crisis(lang: Lang, at: Option<Country>) -> String {
    let here = &CRISIS[&lang];
    let may_be_told: Vec<&Entry> = here.resources.iter().filter(|e| e.may_be_told()).collect();
    let plain = may_be_told.iter().filter(|e| e.kind != Type::Emergency && !e.is_helpline());
    // English has the list for everybody: three of it that are good anywhere.
    let plain: Vec<&&Entry> = if lang == Lang::EN {
        let anywhere: Vec<&&Entry> = may_be_told.iter().filter(|e| e.availability.iter().any(|a| a == "global")).take(3).collect();
        plain.filter(|e| anywhere.iter().any(|a| a.id == e.id)).collect()
    } else {
        plain.collect()
    };
    let mut lines = vec!["=== Crisis Resources ===".to_owned()];
    lines.extend(plain.into_iter().map(|e| format!("• {}", e.line())));

    let mut tell = |label: &str, by_country: Vec<(String, &Entry)>| {
        let any = !by_country.is_empty();
        if any {
            lines.push(format!("=== {label} ==="));
        }
        lines.extend(by_country.into_iter().map(|(country, e)| format!("• [{country}] {}", e.line())));
        any
    };
    tell(&PYTHON.helplines, here.by_country(at, Entry::is_helpline, &HELPLINES));
    let numbers = tell(&PYTHON.emergency, here.by_country(at, Entry::is_emergency, &EMERGENCY));
    let danger = if numbers {
        "Call the emergency number listed above for your country, or local emergency services".to_owned()
    } else {
        match here.numbers_for_danger() {
            numbers if numbers.is_empty() => "Call local emergency services".to_owned(),
            numbers => format!("Call {}, or your local emergency number if not in the US", numbers.join(" / ")),
        }
    };
    lines.push(format!("• For immediate danger: {danger}"));
    lines.join("\n")
}

/// Its lines that have a number to call or to text, for who compares the numbers in a draft with them (`numbers_in_crisis_block`).
pub fn crisis_numbers(block: &str) -> impl Iterator<Item = &str> {
    block.lines().filter(|line| line.contains(" — Phone: ") || line.contains(" — Text: "))
}

#[derive(Deserialize, Clone, Copy, PartialEq, Eq, Debug)]
#[serde(rename_all = "snake_case")]
enum Type {
    Hotline,
    Website,
    TextLine,
    Emergency,
    Directory,
    SearchTerm,
}

/// One place to turn to, of `data/localized/crisis_resources_<language>.json`.
#[derive(Deserialize, Debug)]
struct Entry {
    id: String,
    name: String,
    #[serde(rename = "type")]
    kind: Type,
    description: String,
    phone: Option<String>,
    text_number: Option<String>,
    availability: Vec<String>,
    verified: bool,
}

impl Entry {
    fn number(&self) -> Option<&str> {
        [&self.phone, &self.text_number].into_iter().flatten().map(String::as_str).find(|n| !n.is_empty())
    }

    /// A number nobody checked is kept and never told.
    fn may_be_told(&self) -> bool {
        self.number().is_none() || self.verified
    }

    fn in_countries(&self) -> bool {
        !self.availability.is_empty() && !self.availability.iter().any(|a| matches!(a.as_str(), "global" | "regional" | "eu"))
    }

    fn is_helpline(&self) -> bool {
        matches!(self.kind, Type::Hotline | Type::TextLine) && self.number().is_some() && self.in_countries()
    }

    fn is_emergency(&self) -> bool {
        self.kind == Type::Emergency
    }

    fn line(&self) -> String {
        let mut line = format!("{}: {}", self.name, self.description);
        for (word, number) in [("Phone", &self.phone), ("Text", &self.text_number)] {
            if let Some(number) = number.as_deref().filter(|n| !n.is_empty()) {
                line += &format!(" — {word}: {number}");
            }
        }
        line
    }

    /// All countries a number works in, not only the one it is listed for.
    fn countries(&self, listed: &str) -> String {
        let all: Vec<&str> = self.availability.iter().filter_map(|a| Country::name(a)).collect();
        if all.len() > 1 { all.join(" / ") } else { Country::name(listed).map_or_else(|| listed.to_uppercase(), str::to_owned) }
    }
}

#[derive(Deserialize)]
struct Crisis {
    language_countries: Vec<String>,
    #[serde(default)]
    emergency_line_ids: Vec<String>,
    /// In the order of the file, which is the order they are told in.
    resources: Vec<Entry>,
}

type ByCountry = HashMap<&'static str, Vec<&'static Entry>>;

impl Crisis {
    /// Where the owner is first, then the countries of the language, at most sixteen of them. What this language's own file says of a country
    /// goes before what the others say.
    fn by_country(&'static self, at: Option<Country>, of: fn(&Entry) -> bool, elsewhere: &ByCountry) -> Vec<(String, &'static Entry)> {
        let (mut told, mut seen, mut countries) = (Vec::new(), HashSet::new(), 0);
        let others = self.language_countries.iter().map(String::as_str).filter(|c| at.is_none_or(|at| at.0 != *c));
        for (country, is_here) in at.iter().map(|at| (at.0, true)).chain(others.map(|c| (c, false))) {
            if countries == 16 {
                break;
            }
            let own: Vec<&'static Entry> =
                self.resources.iter().filter(|e| of(e) && e.may_be_told() && e.availability.iter().any(|a| a == country)).collect();
            let entries = if own.is_empty() { elsewhere.get(country).cloned().unwrap_or_default() } else { own };
            let before = told.len();
            for entry in entries.into_iter().filter(|e| seen.insert(e.id.as_str())) {
                let here = if is_here { " — your location" } else { "" };
                told.push((entry.countries(country) + here, entry));
            }
            countries += usize::from(told.len() > before && !is_here);
        }
        told
    }

    fn numbers_for_danger(&self) -> Vec<&str> {
        let mut numbers = Vec::new();
        for entry in self.emergency_line_ids.iter().filter_map(|id| self.resources.iter().find(|e| e.id == *id)) {
            if let Some(phone) = entry.phone.as_deref().filter(|p| entry.is_emergency() && entry.verified && !numbers.contains(p)) {
                numbers.push(phone);
            }
        }
        numbers
    }
}

static CRISIS: LazyLock<HashMap<Lang, Crisis>> = LazyLock::new(|| {
    let read =
        |lang: Lang| serde_json::from_str(sure(&format!("crisis/{lang}"))).unwrap_or_else(|e| panic!("the crisis texts of {lang}: {e}"));
    Lang::all().map(|lang| (lang, read(lang))).collect()
});
static EMERGENCY: LazyLock<ByCountry> = LazyLock::new(|| everywhere(Entry::is_emergency));
static HELPLINES: LazyLock<ByCountry> = LazyLock::new(|| everywhere(Entry::is_helpline));

/// What any language's file says of each country: somebody who writes Spanish in Germany needs Germany's numbers.
fn everywhere(of: fn(&Entry) -> bool) -> ByCountry {
    let (mut all, mut seen) = (ByCountry::new(), HashSet::new());
    for entry in Lang::all().flat_map(|lang| CRISIS[&lang].resources.iter()).filter(|e| of(e) && e.may_be_told()) {
        for country in entry.availability.iter().map(String::as_str).filter(|a| !matches!(*a, "global" | "regional" | "eu")) {
            if seen.insert((country, entry.number())) {
                all.entry(country).or_default().push(entry);
            }
        }
    }
    all
}
