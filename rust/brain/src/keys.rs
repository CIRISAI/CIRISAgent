//! Keys and passwords a person has typed are not shown to a model.
#![allow(unused)]

use ciris_texts::Lang;

/// The text with each key in it replaced by what it is: `[API key, hidden]`.
#[must_use]
pub fn hide_keys(text: &str) -> String {
    stub!(text.to_owned())
}
