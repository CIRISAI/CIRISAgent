//! Keys and passwords a person has typed are not shown to a model.

use std::sync::LazyLock;

use regex::{NoExpand, Regex};

/// What is looked for, in this order, and what stands in its place. In Python's `re` with its `ASCII` on, which these are written for,
/// `\b`, `\s` and `(?i)` know Latin letters alone.
static KEYS: LazyLock<Vec<(Regex, String)>> = LazyLock::new(|| {
    let ours = |pattern: &str| pattern.replace("(?i)", "(?i-u)").replace(r"\b", r"(?-u:\b)").replace(r"\s", r"[\t-\r ]");
    let made = |key: &ciris_texts::Key| {
        (Regex::new(&ours(&key.pattern)).unwrap_or_else(|e| panic!("{}: {e}", key.label)), format!("[{}, hidden]", key.label))
    };
    ciris_texts::keys().iter().map(made).collect()
});

/// The text with each key in it replaced by what it is: `[API key, hidden]` (`secrets/in_chat.py:45`).
#[must_use]
pub fn hide_keys(text: &str) -> String {
    KEYS.iter().fold(text.to_owned(), |text, (key, label)| key.replace_all(&text, NoExpand(label)).into_owned())
}
