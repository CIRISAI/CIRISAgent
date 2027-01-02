//! What stands in Python code and in no file of texts: `from_python.json`, written by `tools/from_python.py`. Its sentences (`lines`) are
//! constants of [`crate::line`].

use serde::Deserialize;
use std::collections::{BTreeMap, HashMap};
use std::sync::LazyLock;

#[derive(Deserialize)]
pub struct Python {
    /// The forms a model fills in, by name.
    pub schemas: BTreeMap<String, String>,
    /// What the drafter writes into which field, by act.
    pub fields: BTreeMap<String, String>,
    /// What a thought is told that follows a ponder, by its depth.
    pub ponder: BTreeMap<String, String>,
    /// Patterns of the marks only the engine may set, as Python's `re` reads them.
    pub marks: Vec<String>,
    /// Headings of blocks that carry authority: in English, and where each language has them.
    pub headings: Vec<String>,
    pub heading_keys: Vec<String>,
    /// `PROHIBITED_CAPABILITIES`: those nobody may have, and those a licensed module may.
    pub never: Vec<String>,
    pub module: Vec<String>,
    pub countries: BTreeMap<String, String>,
    pub aliases: HashMap<String, String>,
    pub helplines: String,
    pub emergency: String,
}

pub static PYTHON: LazyLock<Python> =
    LazyLock::new(|| serde_json::from_str(include_str!("../from_python.json")).unwrap_or_else(|e| panic!("from_python.json: {e}")));
