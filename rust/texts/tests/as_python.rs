//! What this crate makes of the agent's texts is what the Python brain makes of them. The Python is asked here and now (`tools/as_python.py`),
//! so it has to have what `requirements.txt` names; `CIRIS_PYTHON` says which one to ask.

use ciris_texts::py::{self, Dumps, Json};
use ciris_texts::standing::{self, Country};
use ciris_texts::{File, Lang, marks};
use serde::Deserialize;
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::process::Command;
use std::sync::LazyLock;

type Said = BTreeMap<String, String>;

#[derive(Deserialize)]
struct Python {
    languages: Vec<String>,
    prompts: Said,
    strings: Said,
    blocks: Said,
    characters: Said,
    floats: Said,
    cases: BTreeMap<String, Vec<Vec<serde_json::Value>>>,
}

static PYTHON: LazyLock<Python> = LazyLock::new(|| {
    let python = std::env::var("CIRIS_PYTHON").unwrap_or_else(|_| "python3".to_owned());
    let script = concat!(env!("CARGO_MANIFEST_DIR"), "/../tools/as_python.py");
    let run = Command::new(&python).arg(script).output().unwrap_or_else(|e| panic!("{python}: {e}"));
    assert!(run.status.success(), "{python} {script}: {}", String::from_utf8_lossy(&run.stderr));
    serde_json::from_slice(&run.stdout).expect("the script says JSON")
});

fn digest<K: AsRef<str>, V: AsRef<str>>(texts: impl IntoIterator<Item = (K, V)>) -> String {
    let mut texts: Vec<(K, V)> = texts.into_iter().collect();
    texts.sort_by(|a, b| a.0.as_ref().cmp(b.0.as_ref()));
    let mut whole = Sha256::new();
    for (name, text) in &texts {
        whole.update(format!("{}\0{}\0", name.as_ref(), text.as_ref()));
    }
    format!("{:x}", whole.finalize())
}

/// Every name has to be in both, and say the same.
fn same(here: Said, python: &Said) {
    let names: std::collections::BTreeSet<&String> = here.keys().chain(python.keys()).collect();
    let apart: Vec<&&String> = names.iter().filter(|n| here.get(**n) != python.get(**n)).collect();
    assert!(
        !here.is_empty() && apart.is_empty(),
        "{} of {} are not as in Python: {:?}",
        apart.len(),
        names.len(),
        &apart[..apart.len().min(20)]
    );
}

#[test]
fn every_prompt_in_every_language() {
    let mut here = Said::new();
    for (file, lang) in File::ALL.into_iter().flat_map(|file| Lang::all().map(move |lang| (file, lang))) {
        let conscience = matches!(file, File::Voice | File::Record | File::Rule | File::Fidelity);
        let member = |name: &'static str| (name, ciris_texts::prompt(file, lang, name).unwrap_or_default());
        let texts: Vec<(&str, &str)> = if conscience {
            let members = ["system_prompt", "system_prompt_tail", "user_prompt_template", "user_prompt_with_image_template"];
            members.map(member).into_iter().chain([("the position", ciris_texts::pipeline_position(file, lang))]).collect()
        } else {
            let header = match ciris_texts::prompt(file, lang, "accord_header") {
                Some("false") => "none",
                Some("true") | None => "full",
                Some(other) => other,
            };
            let for_nobody = ["component_name", "description", "version", "accord_header"];
            let members = ciris_texts::members(file, lang).filter(|(name, _)| !for_nobody.contains(name));
            members.chain([("accord_header", header), ("the position", ciris_texts::pipeline_position(file, lang))]).collect()
        };
        here.insert(format!("{}/{lang}", file.name()), format!("{} {}", ciris_texts::prompt_locale(file, lang), digest(texts)));
    }
    same(here, &PYTHON.prompts);
}

#[test]
fn every_string_in_every_language() {
    let mut here = Said::new();
    for group in ["agent", "conscience", "discord", "errors", "handlers", "prompts", "status"] {
        let mut keys: Vec<&str> = Lang::all().flat_map(|lang| ciris_texts::strings_below(lang, group).map(|(key, _)| key)).collect();
        keys.sort();
        keys.dedup();
        let keys: Vec<String> = keys.iter().map(|key| format!("{group}.{key}")).collect();
        for lang in Lang::all() {
            here.insert(format!("{group}/{lang}"), digest(keys.iter().map(|key| (key, ciris_texts::string(lang, key).unwrap_or("none")))));
        }
    }
    same(here, &PYTHON.strings);
}

#[test]
fn every_block_that_stands_in_a_prompt() {
    let (countries, aliases) = {
        #[derive(Deserialize)]
        struct Places {
            countries: BTreeMap<String, String>,
            aliases: BTreeMap<String, String>,
        }
        let places: Places = serde_json::from_str(include_str!("../from_python.json")).unwrap();
        (places.countries, places.aliases)
    };
    let places: Vec<String> = ["".to_owned(), "nowhere".to_owned()]
        .into_iter()
        .chain(countries.into_iter().flat_map(|(a, b)| [a, b]))
        .chain(aliases.into_keys())
        .collect();
    let mut here = Said::from([("ethics/short".to_owned(), digest([("", ciris_texts::ethics_short())]))]);
    for lang in Lang::all() {
        here.insert(format!("ethics/{lang}"), digest([("", ciris_texts::ethics(lang))]));
        here.insert(format!("ethics and guide/{lang}"), digest([("", standing::ethics_and_guide(lang, false))]));
        here.insert(format!("guidance/{lang}"), digest([("", standing::language_guidance(lang))]));
        here.insert(format!("prohibitions/{lang}"), digest([("", standing::prohibitions(lang))]));
        here.insert(format!("crisis/{lang}"), digest(places.iter().map(|place| (place, standing::crisis(lang, Country::of(place))))));
        let in_germany = standing::crisis(lang, Country::of("de"));
        here.insert(format!("numbers/{lang}"), digest(standing::crisis_numbers(&in_germany).map(|line| (line, ""))));
    }
    same(here, &PYTHON.blocks);
}

#[test]
fn every_character() {
    let yes = |yes: bool| if yes { "True" } else { "False" }.to_owned();
    let dumps = |c: &str, unicode| Json::Text(c.to_owned()).dumps(Dumps { unicode, ..Dumps::default() });
    type Named<'a> = (&'a str, &'a dyn Fn(char, &str) -> String);
    let of: [Named; 11] = [
        ("repr", &|_, c| py::repr(c)),
        ("casefold", &|_, c| py::casefold(c)),
        ("space", &|c, _| yes(py::is_space(c))),
        ("word", &|c, _| yes(py::is_word(c))),
        ("printable", &|c, _| yes(py::is_printable(c))),
        ("nfkc", &|_, c| py::nfkc(c)),
        ("nfc", &|_, c| py::nfc(c)),
        ("nfd", &|_, c| py::nfd(c)),
        ("dumps", &|_, c| dumps(c, false)),
        ("dumps unicode", &|_, c| dumps(c, true)),
        ("plain", &|_, c| marks::plain(&format!("a{c}{c}b"))),
    ];
    let mut here = Said::new();
    for start in (0..0x110000u32).step_by(4096) {
        let every: Vec<char> = (start..start + 4096).filter_map(char::from_u32).collect();
        for (name, function) in of.iter().filter(|_| !every.is_empty()) {
            let texts = every.iter().map(|c| (format!("{:06x}", *c as u32), function(*c, c.encode_utf8(&mut [0; 4]))));
            here.insert(format!("{name}/{start:06x}"), digest(texts));
        }
    }
    same(here, &PYTHON.characters);
}

#[test]
fn numbers() {
    let wild = |n: u64| py::float(f64::from_bits(n.wrapping_mul(0x9E37_79B9_7F4A_7C15).wrapping_add(0x0123_4567_89AB_CDEF)));
    let named = |upto: u64, of: &dyn Fn(u64) -> String| digest((0..upto).map(|n| (format!("{n:06}"), of(n))));
    same(
        Said::from([
            ("wild".to_owned(), named(50_000, &wild)),
            ("thousandths".to_owned(), named(50_000, &|n| py::float(n as f64 / 1000.0))),
            ("powers".to_owned(), named(600, &|n| py::float(format!("1.5e{}", n as i32 - 300).parse().unwrap()))),
        ]),
        &PYTHON.floats,
    );
}

#[test]
fn the_rest_by_example() {
    let text = |v: &serde_json::Value| v.as_str().expect("a text").to_owned();
    for (name, cases) in &PYTHON.cases {
        assert!(!cases.is_empty(), "{name}");
        for case in cases {
            let given = text(&case[0]);
            let said: Vec<String> = match name.as_str() {
                "repr" => vec![py::repr(&given)],
                "casefold" => vec![py::casefold(&given)],
                "strip" => {
                    vec![py::strip(&given).to_owned(), py::rstrip(&given).to_owned(), py::words(&given).collect::<Vec<_>>().join(" ")]
                }
                "format" | "no format" => {
                    let with: Vec<(String, String)> =
                        case.get(1).and_then(|w| w.as_object()).into_iter().flatten().map(|(k, v)| (k.clone(), text(v))).collect();
                    let with: Vec<(&str, &str)> = with.iter().map(|(k, v)| (k.as_str(), v.as_str())).collect();
                    let said = py::format(&given, &with);
                    assert_eq!(said.is_ok(), name == "format", "{given:?}: {said:?}");
                    said.into_iter().collect()
                }
                "dumps" => {
                    let how = Dumps {
                        indent: case[1].as_u64().map(|n| n as usize),
                        unicode: case[2] == true,
                        sorted: case[3] == true,
                        tight: case[4] == true && case[1].is_null(),
                    };
                    vec![Json::read(&given).expect("the cases are JSON").dumps(how)]
                }
                "marks" => vec![marks::without_marks(&given), marks::display_name(&given)],
                "fault" => vec![Json::read(&given).expect_err("the cases are faults")],
                "iso" => {
                    let at = given.parse().expect("the cases are moments");
                    vec![py::iso(at), py::iso_z(at)]
                }
                other => panic!("no such function: {other}"),
            };
            let python: Vec<String> = case[case.len() - said.len()..].iter().map(text).collect();
            assert_eq!(said, python, "{name} of {given:?}, how {:?}", &case[1..case.len() - said.len()]);
        }
    }
}

#[test]
fn a_language_is_known_by_its_tag() {
    assert_eq!(PYTHON.languages.iter().map(|l| Lang::of(l).unwrap().code()).collect::<Vec<_>>(), PYTHON.languages);
    assert_eq!(Lang::all().count(), PYTHON.languages.len());
    for (tag, code) in
        [("am", Some("am")), ("es-MX", Some("es")), ("pt_BR", Some("pt")), ("ZH", Some("zh")), ("xx", None), ("", None), ("e", None)]
    {
        assert_eq!(Lang::of_tag(tag).map(Lang::code), code, "{tag:?}");
    }
    assert_eq!(Lang::of_tag(&format!("en-{}", "x".repeat(33))), None);
    assert_eq!(serde_json::to_string(&Lang::EN).unwrap(), "\"en\"");
    assert_eq!(serde_json::from_str::<Lang>("\"am\"").unwrap().code(), "am");
    assert!(serde_json::from_str::<Lang>("\"es-MX\"").is_err(), "a file says a language by its code");
}
