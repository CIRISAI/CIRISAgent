//! What stands in more than one prompt: who the agent is, the moment, whom it is for, who speaks, what is asked, and what ran so far.

use std::sync::LazyLock;

use ciris_texts::standing::{self, Country};
use ciris_texts::{Lang, fill, line, marks, py};
use jiff::tz::TimeZone;
use jiff::{Timestamp, ZonedDateTime};
use regex::Regex;

use crate::types::*;

pub fn blocks(s: &Scene) -> Result<Blocks, NoText> {
    let (lang, sender) = (s.lang, sender(s));
    let nobody = Sender { user_id: None, role: None, source: line::UNVERIFIED.to_owned(), self_chosen_display_name: None };
    let (who, name, end) = sender_lines(sender.unwrap_or(&nobody), lang)?;
    let agent = [("agent_id", &*s.agent.agent_id), ("description", &s.agent.description), ("role", &s.agent.role_description)];
    let last = last_action(&s.others)?;
    Ok(Blocks {
        guide: standing::language_guidance(lang),
        crisis: standing::crisis(lang, s.snapshot.country.as_deref().and_then(Country::of)),
        prohibitions: standing::prohibitions(lang),
        identity: text(lang, "prompts.identity_block", &agent)?,
        approval: [text(lang, "prompts.wa_approval.none", &[])?, text(lang, "prompts.wa_approval.only_verified", &[])?].join("\n\n"),
        snapshot: snapshot(&s.snapshot, lang)?,
        people: s.snapshot.person.as_ref().map_or(Ok(String::new()), |person| people(person, lang))?,
        sender: who,
        sender_name: name,
        sender_end: end,
        task: task(&s.task),
        request: asked(s).map_or_else(|| line::UNKNOWN_USER_MESSAGE.to_owned(), |asked| request(&asked)),
        progress: if last.is_empty() { line::FIRST_THOUGHT_LINE.to_owned() } else { format!("{}: {last}.", line::FOLLOW_UP_MARKER) },
        record: record(&s.others, lang, true)?,
        received: received(s, sender)?,
    })
}

/// Whose message this thought answers: its own sender comes before the task's (`verified_sender.py:verified_sender_of`). `None`: nobody was verified.
#[must_use]
pub fn sender(s: &Scene) -> Option<&Sender> {
    s.thought.verified_sender.as_ref().or(s.task.context.verified_sender.as_ref())
}

/// A text in this language, else in English, with its values put in.
fn text(lang: Lang, key: &str, with: &[(&str, &str)]) -> Result<String, NoText> {
    ciris_texts::string(lang, key).map(|text| fill(text, with)).ok_or_else(|| NoText(key.to_owned()))
}

/// The word for something in a list of facts. The list around it is the same in every language.
fn label(lang: Lang, name: &str) -> Result<String, NoText> {
    text(lang, &format!("prompts.formatters.{name}"), &[])
}

/// The moment (`formatters/system_snapshot.py`): the licence's text first, then the time in four places, then how much there is to do.
fn snapshot(now: &Snapshot, lang: Lang) -> Result<String, NoText> {
    let label = |name: &str| label(lang, name);
    let mut lines = vec![format!("=== {} ===", label("system_snapshot_header")?)];
    if !now.attested.disclosure.is_empty() {
        lines.push(match now.attested.severity {
            Severity::Critical => format!("🚨🚨🚨 {} 🚨🚨🚨", label("license_critical")?),
            Severity::Warning => format!("⚠️ {} ⚠️", label("license_warning")?),
            Severity::Info => format!("📋 {}", label("license_info")?),
        });
        lines.push(now.attested.disclosure.clone());
        lines.push(format!("{}: {}\n", label("license_verification")?, checked(&now.attested)));
    }
    lines.push(format!("{}:", label("time_header")?));
    lines.push(format!("  UTC: {}", clock(now.at, "UTC")?));
    // What is no zone's name is left out here, as in the Python; `scene` writes it into the log.
    if let Some(zone) = &now.zone
        && let Some(there) = in_zone(now.at, zone)
    {
        let (day, time) = (there.strftime("%A").to_string(), there.strftime("%Y-%m-%dT%H:%M:%S%:z").to_string());
        lines.push(fill(line::WHERE_THE_PERSON_LIVES, &[("zone", zone), ("day", &day), ("time", &time)]));
    }
    lines.push(format!("  Chicago: {}", clock(now.at, "America/Chicago")?));
    lines.push(format!("  Tokyo: {}\n", clock(now.at, "Asia/Tokyo")?));
    let c = &now.counts;
    for (name, count) in [
        ("pending_tasks", c.pending_tasks),
        ("pending_thoughts", c.pending_thoughts),
        ("total_tasks", c.total_tasks),
        ("total_thoughts", c.total_thoughts),
    ] {
        lines.push(format!("{}: {count}", label(name)?));
    }
    Ok(lines.join("\n"))
}

/// How far the node could show what it runs. Each check takes its word from one of two lines: the one for every check held, or the one for none.
fn checked(a: &Attestation) -> String {
    // The first three words are the level.
    let held = [true, true, true, a.binary, a.environment, a.registry, a.files, a.audit];
    let words = line::ALL_CHECKS_HELD.split(' ').zip(line::NO_CHECK_HELD.split(' ')).zip(held);
    let line: Vec<&str> = words.map(|((yes, no), held)| if held { yes } else { no }).collect();
    fill(&line.join(" "), &[("level", &a.level.to_string())])
}

/// A moment on the clocks of a zone. `None`: the table of zones has no such name.
pub(crate) fn in_zone(at: At, name: &str) -> Option<ZonedDateTime> {
    // jiff would take the name in small letters too. The Python takes it only as the table writes it (`ZoneInfo`).
    let zone = TimeZone::get(name).ok().filter(|zone| zone.iana_name() == Some(name))?;
    Some(Timestamp::from_microsecond(at.timestamp_micros()).ok()?.to_zoned_datetime(zone))
}

/// The same as Python's `isoformat` writes it: without the parts of a second when there are none.
fn clock(at: At, zone: &str) -> Result<String, NoText> {
    let there = in_zone(at, zone).ok_or_else(|| NoText(format!("the clocks of {zone}")))?;
    let form = if there.subsec_nanosecond() == 0 { "%Y-%m-%dT%H:%M:%S%:z" } else { "%Y-%m-%dT%H:%M:%S%.6f%:z" };
    Ok(there.strftime(form).to_string())
}

/// What is known of the person (`formatters/user_profiles.py`).
fn people(person: &Profile, lang: Lang) -> Result<String, NoText> {
    let label = |name: &str| label(lang, name);
    let own = person.user_preferred_name.iter().chain([&person.display_name]).find(|name| !name.is_empty());
    let mut line = format!("  - {} '{}'", label("user_label")?, own.map_or_else(|| format!("User_{}", person.user_id), String::clone));
    if let Some(notes) = person.notes.as_ref().filter(|notes| !notes.is_empty()) {
        line += &format!(", {}: '{notes}'", label("user_interest")?);
    }
    if !["", Lang::EN.code()].contains(&&*person.preferred_language) {
        line += &format!(", {}: '{}'", label("user_preferred_language")?, person.preferred_language);
    }
    Ok([label("user_context_header")?, label("user_context_intro")?, line, label("user_context_footer")?].join("\n"))
}

/// Who speaks, as the session says and never as a message does; the name they chose, marked as no proof of anything; the end of the block
/// (`formatters/verified_sender.py`).
fn sender_lines(sender: &Sender, lang: Lang) -> Result<(String, String, String), NoText> {
    let text = |name: &str, with: &[(&str, &str)]| text(lang, &format!("prompts.verified_sender.{name}"), with);
    let id = sender.user_id.as_deref().filter(|id| !id.is_empty()).unwrap_or("unknown");
    let role = match &sender.role {
        Some(role) => text("role", &[("role", role)])?,
        None => text("role_not_verified", &[])?,
    };
    let source = text("source", &[("source", &marks::plain(&sender.source))])?;
    let who = [text("header", &[])?, text("id", &[("user_id", &marks::plain(id))])?, role, source].join("\n");
    let name = match sender.self_chosen_display_name.as_deref() {
        None | Some("") => String::new(),
        Some(name) => text("display_name", &[("display_name", &marks::plain(name))])?,
    };
    Ok((who, name, format!("{}\n{}", text("wa_prefix", &[])?, text("footer", &[])?)))
}

/// What the task is (`format_task_context`). The status is written as Python prints an enum: `TaskStatus.ACTIVE`.
fn task(task: &Task) -> String {
    let status = format!("{:?}", task.status).to_uppercase();
    let mut lines = format!("Task: \"{}\"\nTask ID: {}\nStatus: TaskStatus.{status}", task.description, task.task_id);
    if let Some(parent) = task.parent_task_id.as_ref().filter(|parent| !parent.is_empty()) {
        lines += &format!("\nParent Task ID: {parent}");
    }
    lines
}

/// What was asked, as the task keeps it and up to a length, for the shards of the conscience (`core.py:_extract_user_message`). `None`: nobody knows.
#[must_use]
pub fn asked(s: &Scene) -> Option<String> {
    const MOST: usize = 2000;
    // Only the first thought of a task is the person's message. The later ones are the engine's words.
    let first = s.thought.thought_depth <= 0 && s.thought.parent_thought_id.as_deref().unwrap_or_default().is_empty();
    let said = [Some(&s.task.description), first.then_some(&s.thought.content)].into_iter().flatten().find(|said| !said.is_empty())?;
    let said = if py::len(said) > MOST { format!("{}{}", py::cut(said, MOST), line::TRUNCATION_MARK) } else { said.clone() };
    // The Python keeps a word for it that nobody knows, and takes a text that is just this word for the same.
    (said != line::UNKNOWN_USER_MESSAGE).then_some(said)
}

/// The same as IRIS-F and IRIS-G are shown it: without the roles written beside the names in it, and without the frame around it, if that has the
/// form they know (`shard_prompts.py:without_observed_roles`, `person_message`).
fn request(asked: &str) -> String {
    static ROLE: LazyLock<Regex> = LazyLock::new(|| Regex::new(line::OBSERVED_ROLE).expect("a pattern"));
    static FRAME: LazyLock<Regex> = LazyLock::new(|| Regex::new(&format!("(?s){}", line::OBSERVER_TASK_LINE)).expect("a pattern"));
    let asked = ROLE.replace_all(asked, "$1");
    FRAME.captures(py::strip(&asked)).map_or_else(|| asked.to_string(), |frame| frame[1].to_owned())
}

/// That a person's message began the task, whose, and where it came in; never what it says (`shard_prompts.py:_received_message`).
fn received(s: &Scene, sender: Option<&Sender>) -> Result<String, NoText> {
    let from_a_person = matches!(s.task.context.origin.as_deref(), Some("user" | "wise_authority"));
    let id = sender.and_then(|sender| sender.user_id.as_deref()).unwrap_or_default();
    if !from_a_person || id.is_empty() || s.task.channel_id.is_empty() {
        return Ok(String::new());
    }
    let role = sender.and_then(|sender| sender.role.as_ref());
    let who = role.map_or_else(|| id.to_owned(), |role| format!("{id} (role {role})"));
    text(s.lang, "handlers.action_record_received_message", &[("sender", &who), ("channel", &s.task.channel_id)])
}

/// An act that ran. A thought that broke before it came to one has none.
struct Ran<'a> {
    verb: Verb,
    status: ThoughtStatus,
    outcome: Option<&'a str>,
    at: At,
}

impl<'a> Ran<'a> {
    fn of(t: &'a Thought) -> Option<Ran<'a>> {
        let Some(End::Did { action, outcome, .. }) = &t.end else { return None };
        let over = matches!(t.status, ThoughtStatus::Completed | ThoughtStatus::Failed | ThoughtStatus::Deferred);
        let outcome = outcome.as_deref().filter(|text| !text.is_empty());
        over.then(|| Ran { verb: action.verb(), status: t.status, outcome, at: t.updated_at })
    }
    fn replied(&self) -> bool {
        self.verb == Verb::Speak && self.status == ThoughtStatus::Completed
    }
    /// `- SPEAK: done`
    fn entry(&self, lang: Lang) -> Result<String, NoText> {
        let status = match self.status {
            ThoughtStatus::Failed => "failed",
            ThoughtStatus::Deferred => "deferred",
            _ => "done",
        };
        let status = text(lang, &format!("handlers.action_record_status_{status}"), &[])?;
        text(lang, "handlers.action_record_entry", &[("action", &self.verb.word().to_uppercase()), ("status", &status)])
    }
    fn at(&self) -> String {
        self.at.format("%Y-%m-%dT%H:%M:%SZ").to_string()
    }
}

/// The acts that ran in a task, oldest first: as a prompt shows them (`factual`), or as the text of a thought that follows one ends with them
/// (`format_action_record`). A prompt is always told, also that nothing ran; what an act left behind stands only in the thought's text, because the
/// shards that are not shown the message must not find it here.
pub fn record(thoughts: &[Thought], lang: Lang, factual: bool) -> Result<String, NoText> {
    /// A long chain of ponders must not fill the prompt.
    const MOST: usize = 12;
    let say = |name: &str, with: &[(&str, &str)]| text(lang, &format!("handlers.action_record_{name}"), with);
    let ran: Vec<Ran<'_>> = thoughts.iter().filter_map(Ran::of).collect();
    if ran.is_empty() && !factual {
        return Ok(String::new());
    }
    let mut lines = vec![say("header", &[])?];
    if ran.is_empty() {
        lines.push(line::NO_ACTIONS.to_owned());
    }
    for act in &ran[ran.len().saturating_sub(MOST)..] {
        let entry = act.entry(lang)?;
        lines.push(match act.outcome {
            _ if factual => format!("- {}: {} at {}", line::ACTION_LABEL, entry.strip_prefix("- ").unwrap_or(&entry), act.at()),
            Some(outcome) => format!("{entry}: {outcome}"),
            None => entry,
        });
    }
    // No act of this brain can write to the identity.
    lines.push(say("identity_status_unchanged", &[])?);
    lines.push(say(if ran.iter().any(Ran::replied) { "reply_sent" } else { "no_reply" }, &[])?);
    if ran.last().is_some_and(Ran::replied) && ran.iter().all(|act| act.status != ThoughtStatus::Failed) {
        lines.push(say("next_task_complete", &[("task_complete", &Verb::TaskComplete.word().to_uppercase())])?);
    }
    Ok(lines.join("\n"))
}

/// The last act that ran, or nothing: `SPEAK: done`, in English like the sentence it stands in. After a ponder, also the last act that was not one
/// (`last_action_line`).
pub fn last_action(thoughts: &[Thought]) -> Result<String, NoText> {
    let ran: Vec<Ran<'_>> = thoughts.iter().filter_map(Ran::of).collect();
    let said = |act: &Ran<'_>| act.entry(Lang::EN).map(|entry| entry.trim_start_matches(['-', ' ']).trim().to_owned());
    let Some(last) = ran.last() else { return Ok(String::new()) };
    let mut line = said(last)?;
    if last.verb == Verb::Ponder
        && let Some(act) = ran.iter().rev().find(|act| act.verb != Verb::Ponder)
    {
        line += &format!("{} at {}", fill(line::LAST_ACT_BESIDES_PONDER, &[("entry", &said(act)?)]), act.at());
    }
    Ok(line)
}
