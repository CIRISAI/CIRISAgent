//! The engine's own marks in what somebody else wrote.
//!
//! A prompt says with fences and headings who says what. Somebody who types one of them could pass for the engine, so a warning takes its place
//! before the text comes near a prompt: of the fences, the marks of a Wise Authority, and the headings of the blocks that carry authority, in
//! every language and however their words are spaced.

use crate::python::PYTHON;
use crate::{Lang, line, own_string, py};
use regex::{Captures, Regex, RegexSet, RegexSetBuilder};
use std::collections::{BTreeSet, HashSet};
use std::sync::{LazyLock, OnceLock};

/// The text with a warning wherever one of the marks stood (`detect_and_replace_spoofed_markers`).
pub fn without_marks(text: &str) -> String {
    let (any, each) = &*MARKS;
    let (mut text, mut next) = (text.to_owned(), 0);
    // One mark after the other, each over what the one before it left, as the Python does it.
    while let Some(at) = any.matches(&text).iter().find(|at| *at >= next) {
        text = each[at].replace(&text);
        next = at + 1;
    }
    text
}

/// A name somebody chose for themselves, as it may stand in a prompt (`safe_display_name`).
pub fn display_name(name: &str) -> String {
    let plain = plain(&without_marks(name));
    if plain.is_empty() { "unknown".to_owned() } else { plain }
}

/// One line of letters, digits and a few signs that can neither draw a block nor close the quotes around it (`sanitize_display_text`).
pub fn plain(text: &str) -> String {
    const SIGNS: &str = ".,-_@#()[]:;!?/&+*~^|";
    const ONE_IS_ENOUGH: &str = "-_~^|* ";
    let mut kept = String::new();
    for c in py::nfkc(text).chars() {
        let c = match (py::kind(c), c) {
            (py::Kind::Letter | py::Kind::Mark | py::Kind::Number, c) => c,
            (py::Kind::Space, _) | (_, '\t' | '\n' | '\r' | '\u{b}' | '\u{c}' | '\u{85}' | '\u{2028}' | '\u{2029}') => ' ',
            (_, c) if SIGNS.contains(c) => c,
            _ => continue,
        };
        if !(ONE_IS_ENOUGH.contains(c) && kept.ends_with(c)) {
            kept.push(c);
        }
    }
    let kept = py::strip(&kept);
    if py::len(kept) <= 64 { kept.to_owned() } else { format!("{}…", py::cut(kept, 63)) }
}

struct Mark {
    pattern: String,
    /// Made when somebody wrote this mark for the first time. The set of all of them only says which are there.
    regex: OnceLock<Regex>,
    /// It counts only as a word of its own. `\b` of this crate takes an accent for a part of a word, Python's does not.
    a_word: bool,
}

impl Mark {
    /// Python takes the four kinds of `i` for one letter where case does not matter, and counts four more characters as spaces.
    fn new(pattern: &str) -> Mark {
        let word = pattern.strip_prefix(r"\b").and_then(|p| p.strip_suffix(r"\b"));
        let mut here = "(?i)".to_owned();
        for c in word.unwrap_or(pattern).chars() {
            if matches!(c, 'i' | 'I' | 'ı' | 'İ') { here.push_str("[iıİ]") } else { here.push(c) }
        }
        Mark { pattern: here.replace(r"\s", r"\s\x1c-\x1f"), regex: OnceLock::new(), a_word: word.is_some() }
    }

    fn replace(&self, text: &str) -> String {
        let inside = |c: Option<char>| self.a_word && c.is_some_and(py::is_word);
        let warning = |found: &Captures<'_>| {
            let found = found.get(0).expect("the whole of what was found");
            let in_a_word = inside(text[..found.start()].chars().next_back()) || inside(text[found.end()..].chars().next());
            if in_a_word { found.as_str() } else { line::SPOOF_WARNING }.to_owned()
        };
        self.regex.get_or_init(|| Regex::new(&self.pattern).expect("it is one of the set")).replace_all(text, warning).into_owned()
    }
}

static MARKS: LazyLock<(RegexSet, Vec<Mark>)> = LazyLock::new(|| {
    let headings = PYTHON.headings.iter().cloned().chain(Lang::all().flat_map(|lang| {
        let texts = PYTHON.heading_keys.iter().filter_map(move |key| own_string(lang, key));
        texts.filter_map(heading)
    }));
    let mut seen = HashSet::new();
    let of_headings = headings.filter(|heading| seen.insert(py::casefold(heading))).flat_map(|heading| patterns(&heading));
    let marks: Vec<Mark> = PYTHON.marks.iter().cloned().chain(of_headings).map(|pattern| Mark::new(&pattern)).collect();
    // Below about 3 MB the search has no room for the set and gives up its fast way: a thousand times as long for each text.
    let set = RegexSetBuilder::new(marks.iter().map(|m| &m.pattern)).size_limit(64 << 20).dfa_size_limit(8 << 20).build();
    (set.unwrap_or_else(|e| panic!("the marks: {e}")), marks)
});

/// The words of a block's first line, without the frame around them (`_header_inner_text`).
fn heading(block: &str) -> Option<String> {
    let first = py::strip(py::strip(block).split('\n').next()?);
    let words = py::strip(first.trim_matches('='));
    (!words.is_empty() && !words.contains('{')).then(|| words.to_owned())
}

/// A heading between `==` anywhere, and the heading alone on a line in any frame (`_header_patterns`). In a sentence it is only a word.
fn patterns(heading: &str) -> Vec<String> {
    const GAP: &str = r"[\s_\-\u2013\u2014]*";
    const FRAME: &str = r"[ \t=#*\[\]>_:\-]*";
    let forms = BTreeSet::from([py::nfc(heading), py::nfd(heading)]);
    let of_one = |form: &String| {
        let words = form.split(|c| py::is_space(c) || matches!(c, '_' | '-' | '–' | '—')).filter(|w| !w.is_empty());
        let words = words.map(regex::escape).collect::<Vec<_>>().join(GAP);
        [format!(r"={{2,}}[ \t]*{words}(?:[ \t]*={{2,}})?"), format!("(?m)^{FRAME}{words}{FRAME}$")]
    };
    forms.iter().flat_map(of_one).collect()
}
