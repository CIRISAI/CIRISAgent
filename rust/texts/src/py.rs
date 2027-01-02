//! What Python's text functions do, for texts that have to come out the same. Measured against Python 3.12 over every code point there is
//! (`tests/as_python.rs`).

use crate::unicode::{FOLDED, KINDS};
use chrono::{DateTime, Timelike, Utc};
use serde::Serialize;
use std::collections::HashMap;
use std::fmt::{self, Write};
use unicode_normalization::UnicodeNormalization;

/// A `{slot}` no value was given for, or a brace that is none; with the text that follows it.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BadSlot(pub String);

impl fmt::Display for BadSlot {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "no value for the slot at {:?}", self.0)
    }
}

impl std::error::Error for BadSlot {}

/// `str.format(**with)`, for the slots the agent's texts have: `{name}`, and `{{` and `}}` for the braces themselves. A value is put in as it
/// is: braces in it are text.
pub fn format(text: &str, with: &[(&str, &str)]) -> Result<String, BadSlot> {
    let (mut out, mut rest) = (String::with_capacity(text.len()), text);
    while let Some(at) = rest.find(['{', '}']) {
        out.push_str(&rest[..at]);
        let (brace, after) = rest[at..].split_at(1);
        if let Some(after) = after.strip_prefix(brace) {
            out.push_str(brace);
            rest = after;
            continue;
        }
        let slot = (brace == "{").then(|| after.split_once('}')).flatten();
        let value = slot.and_then(|(name, after)| Some((with.iter().find(|(n, _)| *n == name)?.1, after)));
        let Some((value, after)) = value else { return Err(BadSlot(cut(after, 40).to_owned())) };
        out.push_str(value);
        rest = after;
    }
    out.push_str(rest);
    Ok(out)
}

/// `repr(str)`.
pub fn repr(text: &str) -> String {
    let quote = if text.contains('\'') && !text.contains('"') { '"' } else { '\'' };
    let mut out = String::with_capacity(text.len() + 2);
    out.push(quote);
    for c in text.chars() {
        let done = match c {
            '\t' => out.write_str("\\t"),
            '\n' => out.write_str("\\n"),
            '\r' => out.write_str("\\r"),
            '\\' => out.write_str("\\\\"),
            c if c == quote => write!(out, "\\{c}"),
            c if is_printable(c) => out.write_char(c),
            c => match c as u32 {
                n @ ..=0xff => write!(out, "\\x{n:02x}"),
                n @ ..=0xffff => write!(out, "\\u{n:04x}"),
                n => write!(out, "\\U{n:08x}"),
            },
        };
        done.expect("a string takes what is written to it");
    }
    out.push(quote);
    out
}

/// `repr(float)`, which `str` and `json.dumps` use too.
pub fn float(n: f64) -> String {
    if !n.is_finite() {
        return if n.is_nan() {
            "nan"
        } else if n > 0.0 {
            "inf"
        } else {
            "-inf"
        }
        .to_owned();
    }
    // The fewest digits that say this number. Of two that are equally near Python takes the even one, Rust the greater.
    let short = format!("{n:e}");
    let places = short.split_once('e').map_or(0, |(digits, _)| digits.trim_start_matches('-').len().saturating_sub(2));
    let even = format!("{n:.places$e}");
    let short = if even.parse() == Ok(n) { even } else { short };
    let (digits, power) = short.split_once('e').expect("this form has a power");
    let power: i32 = power.parse().expect("the power is a number");
    if !(-4..16).contains(&power) {
        return format!("{digits}e{}{:02}", if power < 0 { '-' } else { '+' }, power.abs());
    }
    match usize::try_from(places as i32 - power) {
        Ok(places) if places > 0 => format!("{n:.places$}"),
        _ => format!("{n:.1}"),
    }
}

/// `datetime.isoformat()` of a moment in UTC. Python knows no part of a second below a millionth.
pub fn iso(at: DateTime<Utc>) -> String {
    iso_zone(at, "+00:00")
}

/// The same moment as Pydantic writes it into JSON.
pub fn iso_z(at: DateTime<Utc>) -> String {
    iso_zone(at, "Z")
}

fn iso_zone(at: DateTime<Utc>, zone: &str) -> String {
    let day = at.format("%Y-%m-%dT%H:%M:%S");
    match at.nanosecond() % 1_000_000_000 / 1000 {
        0 => format!("{day}{zone}"),
        micros => format!("{day}.{micros:06}{zone}"),
    }
}

/// What Unicode 15.0 calls a character, as far as the brain asks.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Kind {
    Letter,
    Mark,
    Number,
    /// Of any language's spaces (`Zs`), the plain one too.
    Space,
    /// Punctuation and symbols.
    Sign,
    /// Controls, marks of direction and everything that cannot be seen, and what is no character yet.
    Hidden,
}

/// `unicodedata.category`, by its first letter.
pub fn kind(c: char) -> Kind {
    let at = KINDS.partition_point(|(from, _)| *from <= c as u32) - 1;
    match KINDS[at].1 {
        b'L' => Kind::Letter,
        b'M' => Kind::Mark,
        b'N' => Kind::Number,
        b'Z' => Kind::Space,
        b'S' => Kind::Sign,
        _ => Kind::Hidden,
    }
}

/// `str.isprintable`.
pub fn is_printable(c: char) -> bool {
    c == ' ' || !matches!(kind(c), Kind::Hidden | Kind::Space)
}

/// `\w` of Python's `re`.
pub fn is_word(c: char) -> bool {
    c == '_' || matches!(kind(c), Kind::Letter | Kind::Number)
}

/// `str.isspace`, and `\s` of Python's `re`. Rust does not count the four separators of ASCII.
pub fn is_space(c: char) -> bool {
    c.is_whitespace() || matches!(c, '\u{1c}'..='\u{1f}')
}

/// `str.strip()`.
pub fn strip(text: &str) -> &str {
    text.trim_matches(is_space)
}

/// `str.rstrip()`.
pub fn rstrip(text: &str) -> &str {
    text.trim_end_matches(is_space)
}

/// `str.split()`.
pub fn words(text: &str) -> impl Iterator<Item = &str> {
    text.split(is_space).filter(|w| !w.is_empty())
}

/// `text[:n]`: Python counts characters.
pub fn cut(text: &str, n: usize) -> &str {
    text.char_indices().nth(n).map_or(text, |(at, _)| &text[..at])
}

/// `len(text)`.
pub fn len(text: &str) -> usize {
    text.chars().count()
}

/// `str.casefold()`.
pub fn casefold(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    for c in text.chars() {
        match FOLDED.binary_search_by_key(&c, |(from, _)| *from) {
            Ok(at) => out.push_str(FOLDED[at].1),
            Err(_) if kind(c) == Kind::Hidden => out.push(c),
            Err(_) => out.extend(c.to_lowercase()),
        }
    }
    out
}

/// `unicodedata.normalize("NFKC", text)`.
pub fn nfkc(text: &str) -> String {
    normal(text, |part, out| out.extend(part.nfkc()))
}

/// `unicodedata.normalize("NFC", text)`.
pub fn nfc(text: &str) -> String {
    normal(text, |part, out| out.extend(part.nfc()))
}

/// `unicodedata.normalize("NFD", text)`.
pub fn nfd(text: &str) -> String {
    normal(text, |part, out| out.extend(part.nfd()))
}

/// What was no character in Unicode 15.0 stays as it is, though it may be one by now. Nothing nobody sees joins with its neighbours, so a text
/// may be taken apart there.
fn normal(text: &str, one: impl Fn(&str, &mut String)) -> String {
    let (mut out, mut rest) = (String::with_capacity(text.len()), text);
    while let Some((at, hidden)) = rest.char_indices().find(|(_, c)| kind(*c) == Kind::Hidden) {
        one(&rest[..at], &mut out);
        out.push(hidden);
        rest = &rest[at + hidden.len_utf8()..];
    }
    one(rest, &mut out);
    out
}

/// A JSON value whose members keep the order they were written in, as a Python `dict` does.
#[derive(Clone, Debug, PartialEq)]
pub enum Json {
    Null,
    Bool(bool),
    Int(i64),
    Float(f64),
    Text(String),
    List(Vec<Json>),
    Map(Vec<(String, Json)>),
}

/// How `json.dumps` is asked to write. The default is its own.
#[derive(Clone, Copy, Debug, Default)]
pub struct Dumps {
    pub indent: Option<usize>,
    /// `ensure_ascii=False`.
    pub unicode: bool,
    /// `sort_keys=True`.
    pub sorted: bool,
    /// `separators=(",", ":")`.
    pub tight: bool,
}

impl Json {
    /// Reads strictly. The error is what Pydantic would say, without its `Invalid JSON: `.
    pub fn read(text: &str) -> Result<Json, String> {
        let value = jiter::JsonValue::parse(text.as_bytes(), true).map_err(|e| e.description(text.as_bytes()))?;
        Json::of_jiter(value)
    }

    fn of_jiter(value: jiter::JsonValue<'_>) -> Result<Json, String> {
        Ok(match value {
            jiter::JsonValue::Null => Json::Null,
            jiter::JsonValue::Bool(b) => Json::Bool(b),
            jiter::JsonValue::Int(n) => Json::Int(n),
            jiter::JsonValue::Float(n) => Json::Float(n),
            jiter::JsonValue::Str(s) => Json::Text(s.into_owned()),
            jiter::JsonValue::Array(list) => Json::List(list.iter().cloned().map(Json::of_jiter).collect::<Result<_, _>>()?),
            jiter::JsonValue::Object(map) => {
                let (mut members, mut places) = (Vec::with_capacity(map.len()), HashMap::new());
                for (key, value) in map.iter() {
                    let value = Json::of_jiter(value.clone())?;
                    let place = *places.entry(key.as_ref()).or_insert(members.len());
                    match members.get_mut(place) {
                        Some((_, earlier)) => *earlier = value,
                        None => members.push((key.to_string(), value)),
                    }
                }
                Json::Map(members)
            }
        })
    }

    /// The members of a value in the order it has them.
    pub fn of<T: Serialize + ?Sized>(value: &T) -> Result<Json, String> {
        Json::read(&serde_json::to_string(value).map_err(|e| e.to_string())?)
    }

    pub fn get(&self, key: &str) -> Option<&Json> {
        match self {
            Json::Map(members) => members.iter().find(|(k, _)| k == key).map(|(_, v)| v),
            _ => None,
        }
    }

    pub fn as_str(&self) -> Option<&str> {
        match self {
            Json::Text(text) => Some(text),
            _ => None,
        }
    }

    /// `json.dumps`.
    pub fn dumps(&self, how: Dumps) -> String {
        let mut out = String::new();
        self.write(&mut out, how, 0);
        out
    }

    fn write(&self, out: &mut String, how: Dumps, depth: usize) {
        match self {
            Json::Null => out.push_str("null"),
            Json::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
            Json::Int(n) => out.push_str(&n.to_string()),
            Json::Float(n) if n.is_nan() => out.push_str("NaN"),
            Json::Float(n) if n.is_infinite() => out.push_str(if *n > 0.0 { "Infinity" } else { "-Infinity" }),
            Json::Float(n) => out.push_str(&float(*n)),
            Json::Text(text) => quote(out, text, how.unicode),
            Json::List(list) => between(out, how, depth, ['[', ']'], list, |out, item| item.write(out, how, depth + 1)),
            Json::Map(members) => {
                let mut members: Vec<&(String, Json)> = members.iter().collect();
                if how.sorted {
                    members.sort_by(|a, b| a.0.cmp(&b.0));
                }
                between(out, how, depth, ['{', '}'], &members, |out, (key, value)| {
                    quote(out, key, how.unicode);
                    out.push_str(if how.tight { ":" } else { ": " });
                    value.write(out, how, depth + 1);
                });
            }
        }
    }
}

fn between<T>(out: &mut String, how: Dumps, depth: usize, braces: [char; 2], items: &[T], mut one: impl FnMut(&mut String, &T)) {
    let line = |out: &mut String, depth: usize| {
        if let Some(indent) = how.indent {
            out.push('\n');
            out.extend(std::iter::repeat_n(' ', indent * depth));
        }
    };
    out.push(braces[0]);
    for (n, item) in items.iter().enumerate() {
        if n > 0 {
            out.push_str(if how.tight || how.indent.is_some() { "," } else { ", " });
        }
        line(out, depth + 1);
        one(out, item);
    }
    if !items.is_empty() {
        line(out, depth);
    }
    out.push(braces[1]);
}

fn quote(out: &mut String, text: &str, unicode: bool) {
    out.push('"');
    for c in text.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{8}' => out.push_str("\\b"),
            '\u{c}' => out.push_str("\\f"),
            ' '..='~' => out.push(c),
            c if unicode && c >= ' ' => out.push(c),
            c => c.encode_utf16(&mut [0; 2]).iter().for_each(|half| out.push_str(&format!("\\u{half:04x}"))),
        }
    }
    out.push('"');
}
