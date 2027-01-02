//! Puts every text the agent is told and says into the program.
//!
//! The texts have one place, `ciris_engine/`, where the Python has them too. They are read there the way the Python's loaders read them: which
//! file serves a language is settled here, and a `{{POLYGLOT_…}}` line is filled before the YAML is read. For `src/lib.rs` come out all texts in
//! one file, a table of where each of them lies in it, and the sentences that stood in Python code, as constants. What could be read in two
//! ways is an error of the build.

use serde_json::{Map, Value};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, HashMap};
use std::path::{Path, PathBuf};
use std::{env, fs};
use yaml_rust2::{Yaml, YamlLoader};

/// The groups of `data/localized/<language>.json` that the brain reads. The others are for screens.
const STRINGS: [&str; 7] = ["agent", "conscience", "discord", "errors", "handlers", "prompts", "status"];
/// One file for every language: `UNIVERSAL_DMA_PROMPTS` and `UNIVERSAL_CONSCIENCE_PROMPTS`.
const FOR_ALL: [&str; 5] = ["pdma_ethical", "idma", "voice_conscience", "governance_rule_conscience", "governance_record_conscience"];
/// A conscience's questions: a copy that still holds the English text of one of them counts as no copy (`_untranslated_copy`).
const QUESTIONS: [&str; 2] = ["system_prompt", "system_prompt_tail"];
const EDITION: &str = "constitution_ethics_1.3";

#[derive(Default)]
struct Texts {
    all: String,
    known: HashMap<String, (usize, usize)>,
    table: BTreeMap<String, (usize, usize)>,
}

impl Texts {
    fn put(&mut self, key: String, text: &str) {
        let at = *self.known.entry(text.to_owned()).or_insert_with(|| {
            self.all.push_str(text);
            (self.all.len() - text.len(), text.len())
        });
        assert!(self.table.insert(key.clone(), at).is_none(), "two texts for {key}");
    }
}

/// A text as Python reads it. A carriage return or a byte order mark would be read in another way there.
fn read(path: &Path) -> String {
    println!("cargo:rerun-if-changed={}", path.display());
    let text = fs::read_to_string(path).unwrap_or_else(|e| panic!("{}: {e}", path.display()));
    assert!(!text.contains('\r') && !text.starts_with('\u{feff}'), "{}: a carriage return or a byte order mark", path.display());
    text
}

/// The files of a folder with this ending, by name without it.
fn files(folder: &Path, ending: &str) -> BTreeMap<String, PathBuf> {
    println!("cargo:rerun-if-changed={}", folder.display());
    let list = fs::read_dir(folder).unwrap_or_else(|e| panic!("{}: {e}", folder.display()));
    let paths = list.map(|entry| entry.expect("an entry of a folder").path());
    paths.filter_map(|p| Some((p.file_name()?.to_str()?.strip_suffix(ending)?.to_owned(), p))).collect()
}

/// `[EN]` marks a text nobody translated yet: the Python takes English for it in some places and shows the mark in others.
fn put_strings(texts: &mut Texts, key: &str, value: &Value) {
    match value {
        Value::Object(of) => of.iter().for_each(|(name, value)| put_strings(texts, &format!("{key}.{name}"), value)),
        Value::String(text) if !text.starts_with("[EN]") => texts.put(format!("string/{key}"), text),
        other => panic!("{key}: no text, or not translated: {other}"),
    }
}

/// `DMAPromptLoader._substitute_polyglot_blocks`.
fn fill(text: &str, blocks: &Path) -> String {
    let fill_line = |line: &str| {
        let indent = &line[..line.len() - line.trim_start_matches([' ', '\t']).len()];
        let name = line.trim_matches([' ', '\t']).strip_prefix("{{POLYGLOT_").and_then(|rest| rest.strip_suffix("}}"));
        let Some(name) = name.filter(|n| !n.is_empty() && n.chars().all(|c| matches!(c, 'A'..='Z' | '0'..='9' | '_'))) else {
            return line.to_owned();
        };
        let block = read(&blocks.join(format!("{}.txt", name.to_lowercase())));
        let lines = block.trim_end_matches('\n').split('\n');
        lines.map(|l| if l.is_empty() { String::new() } else { format!("{indent}{l}") }).collect::<Vec<_>>().join("\n")
    };
    text.split('\n').map(fill_line).collect::<Vec<_>>().join("\n")
}

fn json(yaml: &Yaml, at: &str) -> Value {
    match yaml {
        Yaml::String(s) => Value::String(s.clone()),
        Yaml::Integer(n) => Value::from(*n),
        Yaml::Real(n) => Value::from(n.parse::<f64>().unwrap_or_else(|e| panic!("{at}: {e}"))),
        Yaml::Boolean(b) => Value::Bool(*b),
        Yaml::Null => Value::Null,
        Yaml::Array(list) => Value::Array(list.iter().map(|y| json(y, at)).collect()),
        Yaml::Hash(map) => {
            Value::Object(map.iter().map(|(k, v)| (k.as_str().unwrap_or_else(|| panic!("{at}: {k:?}")).to_owned(), json(v, at))).collect())
        }
        other => panic!("{at}: {other:?}"),
    }
}

/// The one mapping a file holds.
fn mapping(text: &str, at: &Path) -> Yaml {
    let mut read = YamlLoader::load_from_str(text).unwrap_or_else(|e| panic!("{}: {e}", at.display()));
    match read.pop() {
        Some(map @ Yaml::Hash(_)) if read.is_empty() => map,
        other => panic!("{}: not one mapping: {other:?}", at.display()),
    }
}

/// As JSON with the members in the order of the file, in which a model is shown them. `serde_json` sorts them, unless a feature is switched on
/// that would change what the node signs, in the same program.
fn in_order(yaml: &Yaml, at: &str) -> String {
    match yaml {
        Yaml::Array(list) => format!("[{}]", list.iter().map(|y| in_order(y, at)).collect::<Vec<_>>().join(",")),
        Yaml::Hash(map) => {
            format!("{{{}}}", map.iter().map(|(k, v)| format!("{}:{}", json(k, at), in_order(v, at))).collect::<Vec<_>>().join(","))
        }
        one => json(one, at).to_string(),
    }
}

fn yaml(text: &str, at: &Path) -> Map<String, Value> {
    match json(&mapping(text, at), &at.display().to_string()) {
        Value::Object(map) => map,
        other => panic!("{}: {other}", at.display()),
    }
}

/// Each member of each prompt file, under every language it serves.
fn put_prompts(texts: &mut Texts, folder: &Path, blocks: &Path, languages: &[String]) {
    for (name, path) in files(folder, ".yml") {
        let english = yaml(&fill(&read(&path), blocks), &path);
        for language in languages {
            let copy = folder.join("localized").join(language).join(format!("{name}.yml"));
            let own =
                (language != "en" && !FOR_ALL.contains(&name.as_str()) && copy.exists()).then(|| yaml(&fill(&read(&copy), blocks), &copy));
            let own = own.filter(|own| {
                !QUESTIONS
                    .iter()
                    .any(|q| own.get(*q) == english.get(*q) && own.get(*q).and_then(Value::as_str).is_some_and(|t| !t.trim().is_empty()))
            });
            let all_at_once = if name == "pdma_ethical" { "mul" } else { "en" };
            texts.put(format!("served/{name}/{language}"), if own.is_some() { language } else { all_at_once });
            for (member, value) in own.as_ref().unwrap_or(&english) {
                let text = match value {
                    Value::String(text) => text.clone(),
                    Value::Bool(yes) => yes.to_string(),
                    other => panic!("{}: {member}: {other}", path.display()),
                };
                texts.put(format!("prompt/{name}/{language}/{member}"), &text);
            }
        }
    }
}

fn main() {
    let here = PathBuf::from(env::var_os("CARGO_MANIFEST_DIR").expect("cargo sets it"));
    let engine = here.join("../../ciris_engine");
    let (data, mut texts) = (engine.join("data"), Texts::default());
    let localized = data.join("localized");
    let parse = |path: &Path| serde_json::from_str::<Value>(&read(path)).unwrap_or_else(|e| panic!("{}: {e}", path.display()));

    let manifest = parse(&localized.join("manifest.json"));
    let mut languages: Vec<String> = manifest["languages"].as_object().expect("the languages").keys().cloned().collect();
    languages.sort();
    for language in &languages {
        let all = parse(&localized.join(format!("{language}.json")));
        STRINGS.iter().for_each(|group| put_strings(&mut texts, &format!("{language}/{group}"), &all[*group]));
        // JSON is YAML too, and that reader keeps the order of the file, in which the entries are told.
        let path = localized.join(format!("crisis_resources_{language}.json"));
        let Yaml::Hash(mut crisis) = mapping(&read(&path), &path) else { unreachable!() };
        assert_eq!(json(&Yaml::Hash(crisis.clone()), language), parse(&path), "{}: read in two ways", path.display());
        let entries = crisis.get_mut(&Yaml::String("resources".into())).expect("the entries");
        *entries = Yaml::Array(entries.as_hash().expect("the entries by their id").values().cloned().collect());
        texts.put(format!("crisis/{language}"), &in_order(&Yaml::Hash(crisis), language));
    }

    let blocks = localized.join("polyglot");
    put_prompts(&mut texts, &engine.join("logic/dma/prompts"), &blocks, &languages);
    put_prompts(&mut texts, &engine.join("logic/conscience/prompts"), &blocks, &languages);

    // What the signed manifest names has to be what it names. The Python goes on with an empty text; here the build ends.
    let signed = parse(&data.join("seed/accord_manifest.json"));
    let mut long = |key: String, folder: &Path, file: String, named: bool| {
        let text = read(&folder.join(&file));
        let told = signed["files"][&file]["sha256"].as_str();
        assert!(told.is_some() || !named, "{file} is not in the signed manifest");
        assert!(told.is_none_or(|told| told == format!("{:x}", Sha256::digest(&text))), "{file} is not the text that was signed");
        assert!(!text.is_empty(), "{file} is empty");
        texts.put(key, &text);
    };
    long("ethics/short".into(), &data, format!("{EDITION}_POLYGLOT_compressed.txt"), true);
    long("ethics/polyglot".into(), &data, format!("{EDITION}_POLYGLOT.txt"), true);
    for language in &languages {
        long(format!("ethics/{language}"), &localized, format!("{EDITION}_{language}.txt"), true);
        let guide = if language == "en" { String::new() } else { format!("_{language}") };
        long(format!("guide/{language}"), &localized, format!("CIRIS_COMPREHENSIVE_GUIDE{guide}.txt"), false);
    }
    long("guide/phone".into(), &localized, "CIRIS_COMPREHENSIVE_GUIDE_MOBILE.txt".into(), false);

    for (name, path) in files(&engine.join("ciris_templates"), ".yaml") {
        texts.put(format!("template/{name}"), &in_order(&mapping(&read(&path), &path), &name));
    }
    let policy = data.join("context_policy.yaml");
    texts.put("policy".into(), &in_order(&mapping(&read(&policy), &policy), "policy"));

    let out = PathBuf::from(env::var_os("OUT_DIR").expect("cargo sets it"));
    let write = |file: &str, text: &str| fs::write(out.join(file), text).unwrap_or_else(|e| panic!("{file}: {e}"));
    write("texts.txt", &texts.all);
    let rows: String = texts.table.iter().map(|(key, (at, len))| format!("({key:?},{at},{len}),\n")).collect();
    let english = languages.iter().position(|l| l == "en").expect("English is one of them");
    write(
        "table.rs",
        &format!(
            "const ENGLISH: u8 = {english};\nstatic LANGUAGES: &[&str] = &{languages:?};\nstatic TABLE: &[(&str, u32, u32)] = &[\n{rows}];\n"
        ),
    );
    let of_code = parse(&here.join("from_python.json"));
    let lines = of_code["lines"].as_object().expect("the sentences by name").iter();
    write(
        "line.rs",
        &lines.map(|(name, text)| format!("pub const {name}: &str = {:?};\n", text.as_str().expect("a text"))).collect::<String>(),
    );
    println!("cargo:rerun-if-changed=build.rs");
}
