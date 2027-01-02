//! For tests: the recordings of the Python agent, and a stand-in for each of the four traits.
//!
//! A recording is one run of the Python agent (`tests/recorded/<run>/`): `start.json` is the agent as it started, `<nn>_<name>.json` what one message did.
//! `rust/tools/cut.py` makes them. A text of more than 1,000 characters is kept as its length and SHA-256; `cut.py --full DIR` writes them whole, and
//! `CIRIS_RECORDED=DIR` makes the tests read those, so that a difference can be looked at. Beside them lies what the Python wrote itself, to be read
//! with `recorded::<serde_json::Value>`: `rows.json`, the rows of each message as its store has them, and `face.json`, its answers over HTTP.

use std::collections::{BTreeMap, HashMap};
use std::fmt;
use std::path::PathBuf;
use std::sync::Mutex;
use std::sync::atomic::{AtomicU32, Ordering};

use async_trait::async_trait;
use ciris_texts::Lang;
use ciris_units::{
    Answer, Ask, BytesOf, Capture, Digest, Door, Form, Kind, MODEL_TOOL, ModelAnswer, ModelAsk, Refusal, Role, Row, Sent, Status, UnitInfo,
    Usage, Whose, Zeroizing, reason,
};
use sha2::Digest as _;
use uuid::Uuid;

use crate::ask::Said;
use crate::node::{CallerRefusal, Clock, Node};
use crate::store::*;
use crate::types::*;

// ------------------------------------------------------------------------------------------------ the recordings

data! {
    /// `start.json`: what does not change while a run lasts.
    pub struct Start {
        pub identity: Identity,
        pub attestation: Attestation,
        pub language: Lang,
        pub zone: Option<String>,
        pub country: Option<String>,
        /// The names of the tools a task may call.
        pub tools: Vec<String>,
    }
    /// One message and all that came of it.
    pub struct Message {
        pub sent: String,
        pub person: Person,
        /// What HTTP answered.
        pub outcome: String,
        pub response: String,
        /// The task as it ended.
        pub task: Task,
        /// In the order they were thought.
        pub thoughts: Vec<ThoughtSeen>,
        pub chat: Vec<ChatMessage>,
        pub audit: Vec<AuditEvent>,
    }
    pub struct ThoughtSeen {
        /// Both as they were when the first question was asked.
        pub task: Task,
        pub thought: Thought,
        pub at: At,
        pub counts: Counts,
        pub person: Option<Profile>,
        pub asks: Vec<AskSeen>,
        /// What became of the thought, and when. The record of a task says when each act was done.
        pub status: ThoughtStatus,
        pub ended: At,
        pub end: Option<End>,
    }
    /// One question for one form, with every answer it got. Questions of the same words are one.
    pub struct AskSeen { pub form: String, pub said: Vec<SaidSeen>, pub replies: Vec<ReplySeen> }
    pub struct SaidSeen { pub role: Role, pub segments: Vec<SegmentSeen> }
    pub struct SegmentSeen { pub id: String, pub glue: String, pub text: Seen }
    pub enum Seen {
        Text(String),
        /// Of a text of more than 1,000 characters.
        Print { chars: usize, sha256: String },
    }
    pub struct ReplySeen {
        pub status: u16,
        pub text: Option<String>,
        /// What the model was told after an answer that could not be read. Without it the question was asked anew.
        pub correct: Option<String>,
    }
    /// A place where this brain does something else than the Python, on purpose.
    pub struct Difference {
        /// Where it is seen: names of parts of a prompt, or of rows.
        pub r#where: String,
        pub why: String,
        /// When it ends.
        pub until: String,
        /// What of the Python's text is replaced (a regular expression), and by what.
        pub python: Option<String>,
        pub ours: Option<String>,
    }
}

impl Seen {
    /// The text, or what stands for it where it is too long to be kept. [`Self::is`] takes either.
    #[must_use]
    pub fn stand_in(&self) -> String {
        match self {
            Seen::Text(text) => text.clone(),
            Seen::Print { chars, sha256 } => format!("⟨{chars} characters, sha256 {sha256}⟩"),
        }
    }
    #[must_use]
    pub fn is(&self, text: &str) -> bool {
        match self {
            Seen::Text(seen) => seen == text,
            Seen::Print { chars, sha256 } => {
                text == self.stand_in() || (text.chars().count() == *chars && hex::encode(sha2::Sha256::digest(text)) == *sha256)
            }
        }
    }
}

fn folder() -> PathBuf {
    let here = || PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests/recorded");
    std::env::var_os("CIRIS_RECORDED").map_or_else(here, PathBuf::from)
}

/// A file below `tests/recorded/`.
pub fn recorded<T: serde::de::DeserializeOwned>(file: &str) -> T {
    let path = folder().join(file);
    let text = std::fs::read_to_string(&path).unwrap_or_else(|e| panic!("{}: {e}", path.display()));
    serde_json::from_str(&text).unwrap_or_else(|e| panic!("{}: {e}", path.display()))
}

/// The runs there are recordings of.
#[must_use]
pub fn runs() -> Vec<String> {
    let mut runs: Vec<_> =
        std::fs::read_dir(folder()).expect("recordings").map(|d| d.expect("a folder").file_name().into_string().expect("a name")).collect();
    runs.sort();
    runs
}

/// A whole run: its start, and its messages by name in the order they were sent.
#[must_use]
pub fn run(name: &str) -> (Start, Vec<(String, Message)>) {
    let mut files: Vec<String> = std::fs::read_dir(folder().join(name))
        .unwrap_or_else(|e| panic!("{name}: {e}"))
        .map(|f| f.expect("a file").file_name().into_string().expect("a name"))
        .filter(|f| f.starts_with(|c: char| c.is_ascii_digit()))
        .collect();
    files.sort();
    let messages = files.iter().map(|f| (f[3..f.len() - 5].to_owned(), recorded(&format!("{name}/{f}")))).collect();
    (recorded(&format!("{name}/start.json")), messages)
}

impl Message {
    /// What the prompts of the n-th thought were made of.
    #[must_use]
    pub fn scene(&self, n: usize, start: &Start) -> Scene {
        let now = &self.thoughts[n];
        let snapshot = Snapshot {
            at: now.at,
            zone: start.zone.clone(),
            country: start.country.clone(),
            attested: start.attestation.clone(),
            counts: now.counts.clone(),
            person: now.person.clone(),
        };
        Scene {
            lang: now.task.context.preferred_language.unwrap_or(start.language),
            task: now.task.clone(),
            thought: now.thought.clone(),
            others: (0..n).map(|i| self.ended(i)).collect(),
            snapshot,
            agent: start.identity.clone(),
            verbs: start.identity.permitted_actions.clone(),
            tools: start.tools.clone(),
            rules: vec![],
        }
    }
    /// The n-th thought as it ended.
    #[must_use]
    pub fn ended(&self, n: usize) -> Thought {
        let seen = &self.thoughts[n];
        Thought { status: seen.status, updated_at: seen.ended, end: seen.end.clone(), ..seen.thought.clone() }
    }
    /// What a model answered during this message, by form and in order: what [`PlayedDoor`] plays.
    #[must_use]
    pub fn replies(&self) -> HashMap<String, Vec<ReplySeen>> {
        let mut replies: HashMap<String, Vec<ReplySeen>> = HashMap::new();
        for ask in self.thoughts.iter().flat_map(|t| &t.asks) {
            replies.entry(ask.form.clone()).or_default().extend(ask.replies.iter().cloned());
        }
        replies
    }
}

impl ThoughtSeen {
    /// The questions for one form, in order.
    pub fn asks_for<'a>(&'a self, form: &'a str) -> impl Iterator<Item = &'a AskSeen> {
        self.asks.iter().filter(move |a| a.form == form)
    }
    fn part(&self, form: &str, id: &str) -> Option<String> {
        self.asks_for(form).flat_map(|a| &a.said).flat_map(|s| &s.segments).find(|s| s.id == id).map(|s| s.text.stand_in())
    }
}

/// The blocks as they stand in the recorded prompts of a thought, without the blank lines around them. Of a long one it is what stands for it: a
/// composer puts a block in as it is, so the part it makes of it is still the recorded one. A block no recorded prompt of this thought has says so.
#[must_use]
pub fn blocks_of(thought: &ThoughtSeen) -> Blocks {
    let of = |places: &[(&str, &str)]| {
        let found = places.iter().find_map(|(form, id)| thought.part(form, id));
        found.map_or_else(|| format!("⟨not recorded: {}⟩", places[0].1), |t| t.trim_matches('\n').to_owned())
    };
    let weighing = |id| of(&[("EthicalDMAResult", id), ("ASPDMALLMResult", id), ("VoiceResult", id)]);
    let sender = |id| of(&[("IDMAResult", id), ("ASPDMALLMResult", id), ("GovernanceRecordResult", id)]);
    let record = of(&[("IDMAResult", "action_record"), ("ASPDMALLMResult", "action_record")]);
    let received = of(&[("FidelityResult", "action_record"), ("GovernanceRecordResult", "action_record")]);
    Blocks {
        guide: weighing("instr:language"),
        crisis: weighing("instr:crisis"),
        prohibitions: weighing("instr:prohibition"),
        identity: weighing("identity:base:0"),
        approval: weighing("instr:approval_facts"),
        snapshot: of(&[("EthicalDMAResult", "sys:system_snapshot"), ("ASPDMALLMResult", "system_snapshot")]),
        people: of(&[("EthicalDMAResult", "sys:user_profiles"), ("ASPDMALLMResult", "user_profiles")]),
        sender: sender("sender:identity"),
        sender_name: of(&[("ASPDMALLMResult", "sender:display_name")]),
        sender_end: sender("sender:trailer"),
        task: of(&[("EthicalDMAResult", "sys:task"), ("IDMAResult", "task")]),
        request: of(&[("FidelityResult", "request"), ("GovernanceRecordResult", "request")]),
        progress: of(&[("EthicalDMAResult", "sys:task:guidance"), ("VoiceResult", "instr:progress")]),
        received: received.strip_suffix(&format!("\n{record}")).map_or(received.clone(), str::to_owned),
        record,
    }
}

/// Panics, and says where, unless our question is the recorded one part by part.
#[track_caller]
pub fn same(ours: &[Said], theirs: &AskSeen) {
    let list = |parts: Vec<(Role, &str)>| parts.iter().map(|(r, id)| format!("{r:?} {id}")).collect::<Vec<_>>().join("\n");
    let our_parts: Vec<_> = ours.iter().flat_map(|m| m.segments.iter().map(|s| (m.role, s.id.as_str()))).collect();
    let their_parts: Vec<_> = theirs.said.iter().flat_map(|m| m.segments.iter().map(|s| (m.role, s.id.as_str()))).collect();
    assert!(
        our_parts == their_parts && ours.len() == theirs.said.len(),
        "{}: other parts\n-- recorded, {} messages\n{}\n-- ours, {} messages\n{}",
        theirs.form,
        theirs.said.len(),
        list(their_parts.clone()),
        ours.len(),
        list(our_parts.clone()),
    );
    for (n, (a, b)) in ours.iter().zip(&theirs.said).enumerate() {
        assert_eq!(a.segments.len(), b.segments.len(), "{} message {n}: parts", theirs.form);
        for (a, b) in a.segments.iter().zip(&b.segments) {
            let place = format!("{} message {n} part {}", theirs.form, b.id);
            assert_eq!(a.glue, b.glue, "{place}: what stands before it");
            assert!(b.text.is(&a.text), "{place}: {}", Apart(&a.text, &b.text));
        }
    }
}

/// Says where two texts part.
struct Apart<'a>(&'a str, &'a Seen);

impl fmt::Display for Apart<'_> {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let Apart(ours, seen) = self;
        let Seen::Text(theirs) = seen else {
            let count = ours.chars().count();
            return write!(
                f,
                "ours has {count} characters, recorded are {}. Read whole texts with CIRIS_RECORDED. Ours:\n{ours}",
                seen.stand_in()
            );
        };
        let same = ours.chars().zip(theirs.chars()).take_while(|(a, b)| a == b).count();
        let near = |t: &str| t.chars().skip(same.saturating_sub(60)).take(200).collect::<String>();
        write!(f, "other from character {same} on\n-- recorded\n{:?}\n-- ours\n{:?}", near(theirs), near(ours))
    }
}

/// `tests/differences.json`, by id.
#[must_use]
pub fn differences() -> BTreeMap<String, Difference> {
    serde_json::from_str(include_str!("../tests/differences.json")).expect("differences.json")
}

/// The Python's text with the difference `id` applied to it. Panics if it changes nothing: then the difference is gone and its entry has to go.
#[track_caller]
#[must_use]
pub fn but(id: &str, python: &str) -> String {
    let all = differences();
    let d = all.get(id).unwrap_or_else(|| panic!("no difference {id}"));
    let (Some(from), Some(to)) = (&d.python, &d.ours) else { panic!("{id} has no texts") };
    let ours = regex::Regex::new(from).expect("a regular expression").replace_all(python, to.as_str()).into_owned();
    assert!(ours != python, "the difference {id} is not seen here:\n{python}");
    ours
}

// ------------------------------------------------------------------------------------------------ the store

/// A store in memory.
#[derive(Default)]
pub struct MemoryStore(Mutex<Memory>);

#[derive(Default)]
pub struct Memory {
    pub tasks: Vec<Task>,
    pub thoughts: Vec<Thought>,
    pub chat: Vec<ChatMessage>,
    pub audit: Vec<AuditEvent>,
    pub identity: Option<Identity>,
    pub profiles: Vec<Profile>,
}

impl MemoryStore {
    #[must_use]
    pub fn new() -> MemoryStore {
        MemoryStore::default()
    }
    /// Looks at all of it, or changes it.
    pub fn with<T>(&self, look: impl FnOnce(&mut Memory) -> T) -> T {
        look(&mut self.0.lock().unwrap_or_else(|e| e.into_inner()))
    }
    fn task_then(&self, task_id: &str, change: impl FnOnce(&mut Task) -> bool) -> Kept {
        self.with(|m| {
            let task = m.tasks.iter_mut().find(|t| t.task_id == task_id);
            if task.is_some_and(change) { Ok(()) } else { Err(StoreError::Changed) }
        })
    }
}

fn oldest_first<T: Clone>(all: &[T], keep: impl Fn(&T) -> bool, at: impl Fn(&T) -> At) -> Vec<T> {
    let mut kept: Vec<T> = all.iter().filter(|t| keep(t)).cloned().collect();
    kept.sort_by_key(at);
    kept
}

#[async_trait]
impl Store for MemoryStore {
    async fn new_task(&self, task: &Task) -> Kept<Put<Task>> {
        self.with(|m| match m.tasks.iter().find(|t| t.context.correlation_id == task.context.correlation_id) {
            Some(there) => Ok(Put::WasThere(there.clone())),
            None => {
                m.tasks.push(task.clone());
                Ok(Put::New)
            }
        })
    }
    async fn task(&self, task_id: &str) -> Kept<Option<Task>> {
        Ok(self.with(|m| m.tasks.iter().find(|t| t.task_id == task_id).cloned()))
    }
    async fn tasks(&self, status: TaskStatus) -> Kept<Vec<Task>> {
        Ok(self.with(|m| oldest_first(&m.tasks, |t| t.status == status, |t| t.created_at)))
    }
    async fn move_task(&self, task_id: &str, from: &[TaskStatus], to: TaskStatus) -> Kept {
        self.task_then(task_id, |t| {
            from.contains(&t.status) && {
                t.status = to;
                true
            }
        })
    }
    async fn mark_task(&self, task_id: &str, mark: Mark) -> Kept {
        self.task_then(task_id, |t| {
            match mark {
                Mark::Vetoes(vetoes) => t.context.vetoes = vetoes,
                Mark::NewWords(words) => t.new_words = words,
                Mark::Deferral(deferral) => {
                    t.context.deferral = Some(deferral);
                    t.status = TaskStatus::Deferred;
                }
            }
            true
        })
    }
    async fn new_thought(&self, thought: &Thought) -> Kept {
        self.with(|m| m.thoughts.push(thought.clone()));
        Ok(())
    }
    async fn thoughts_of(&self, task_id: &str) -> Kept<Vec<Thought>> {
        Ok(self.with(|m| oldest_first(&m.thoughts, |t| t.source_task_id == task_id, |t| t.created_at)))
    }
    async fn thoughts(&self, status: ThoughtStatus) -> Kept<Vec<Thought>> {
        Ok(self.with(|m| oldest_first(&m.thoughts, |t| t.status == status, |t| t.created_at)))
    }
    async fn move_thought(&self, thought_id: &str, from: &[ThoughtStatus], to: ThoughtStatus, end: Option<&End>) -> Kept {
        self.with(|m| match m.thoughts.iter_mut().find(|t| t.thought_id == thought_id) {
            Some(t) if from.contains(&t.status) => {
                t.status = to;
                if let Some(end) = end {
                    t.end = Some(end.clone());
                }
                Ok(())
            }
            _ => Err(StoreError::Changed),
        })
    }
    async fn counts(&self) -> Kept<Counts> {
        Ok(self.with(|m| Counts {
            pending_tasks: m.tasks.iter().filter(|t| t.status == TaskStatus::Pending).count() as u64,
            total_tasks: m.tasks.len() as u64,
            pending_thoughts: m.thoughts.iter().filter(|t| matches!(t.status, ThoughtStatus::Pending | ThoughtStatus::Processing)).count()
                as u64,
            // As the Python counts them (`queue_status.py:get_queue_status`).
            total_thoughts: m.thoughts.iter().filter(|t| t.status != ThoughtStatus::Deferred).count() as u64,
        }))
    }
    async fn say(&self, message: &ChatMessage) -> Kept {
        self.with(|m| m.chat.push(message.clone()));
        Ok(())
    }
    async fn talk(&self, channel_id: &str, before: Option<At>, most: usize) -> Kept<Talk> {
        let mut all = self.with(|m| oldest_first(&m.chat, |c| c.channel_id == channel_id && before.is_none_or(|b| c.at < b), |c| c.at));
        all.reverse();
        let more = all.len() > most;
        all.truncate(most);
        Ok(Talk { newest_first: all, more })
    }
    async fn audit(&self, event: &AuditEvent) -> Kept<String> {
        Ok(self.with(|m| {
            m.audit.push(event.clone());
            format!("entry-{}", m.audit.len())
        }))
    }
    async fn audit_whole(&self) -> Kept<bool> {
        Ok(true)
    }
    async fn identity(&self) -> Kept<Option<Identity>> {
        Ok(self.with(|m| m.identity.clone()))
    }
    async fn keep_identity(&self, identity: &Identity) -> Kept<Recorded> {
        self.with(|m| m.identity = Some(identity.clone()));
        Ok(Recorded::Yes)
    }
    async fn profile(&self, user_id: &str) -> Kept<Option<Profile>> {
        Ok(self.with(|m| m.profiles.iter().find(|p| p.user_id == user_id).cloned()))
    }
    async fn keep_profile(&self, profile: &Profile) -> Kept<Recorded> {
        self.with(|m| {
            m.profiles.retain(|p| p.user_id != profile.user_id);
            m.profiles.push(profile.clone());
        });
        Ok(Recorded::Yes)
    }
}

/// What every store has to do. It has to be empty but for what a start leaves in it; the ids used here are this test's own.
pub async fn store_rules(store: &dyn Store) {
    let (_, messages) = run("first");
    let message = &messages[0].1;
    let at = |seconds: i64| message.task.created_at + chrono::TimeDelta::seconds(seconds);
    let task = |id: &str, seconds| {
        let context =
            TaskContext { correlation_id: format!("message {id}"), vetoes: vec![], deferral: None, ..message.task.context.clone() };
        let status = TaskStatus::Active;
        Task { task_id: id.into(), created_at: at(seconds), updated_at: at(seconds), status, context, ..message.task.clone() }
    };
    let thought = |id: &str, of: &str, seconds| {
        let (thought_id, source_task_id, status) = (id.into(), of.into(), ThoughtStatus::Pending);
        Thought {
            thought_id,
            source_task_id,
            created_at: at(seconds),
            updated_at: at(seconds),
            status,
            end: None,
            ..message.thoughts[0].thought.clone()
        }
    };
    let ids = |tasks: Vec<Task>| tasks.into_iter().map(|t| t.task_id).filter(|id| id.starts_with("rule-")).collect::<Vec<_>>();
    let thought_ids =
        |thoughts: Vec<Thought>| thoughts.into_iter().map(|t| t.thought_id).filter(|id| id.starts_with("rule-")).collect::<Vec<_>>();
    let before = store.counts().await.expect("counts");

    // A message has one task, whatever was made of it since.
    let (b, a) = (task("rule-b", 2), task("rule-a", 1));
    assert_eq!(store.new_task(&b).await, Ok(Put::New));
    assert_eq!(store.new_task(&a).await, Ok(Put::New));
    let twice = Task { task_id: "rule-c".into(), description: "the same message again".into(), ..a.clone() };
    assert_eq!(store.new_task(&twice).await, Ok(Put::WasThere(a.clone())));
    assert_eq!(store.task("rule-c").await, Ok(None));
    assert_eq!(store.task("rule-a").await, Ok(Some(a.clone())), "a task comes back as it was put");
    assert_eq!(ids(store.tasks(TaskStatus::Active).await.expect("tasks")), ["rule-a", "rule-b"], "the oldest first");

    // A move starts from a state that is named, or nothing moves.
    assert_eq!(store.move_task("rule-a", &[TaskStatus::Pending], TaskStatus::Failed).await, Err(StoreError::Changed));
    assert_eq!(store.move_task("rule-nobody", &[TaskStatus::Active], TaskStatus::Failed).await, Err(StoreError::Changed));
    assert_eq!(store.move_task("rule-b", &[TaskStatus::Pending, TaskStatus::Active], TaskStatus::Completed).await, Ok(()));
    assert_eq!(ids(store.tasks(TaskStatus::Active).await.expect("tasks")), ["rule-a"]);

    // A mark changes what it names and leaves the rest.
    let veto = messages.iter().flat_map(|(_, m)| m.task.context.vetoes.clone()).next().expect("a recorded veto");
    assert_eq!(store.mark_task("rule-a", Mark::Vetoes(vec![veto.clone()])).await, Ok(()));
    let words = NewWords { content: "one thing more".into(), sender: a.context.verified_sender.clone() };
    assert_eq!(store.mark_task("rule-a", Mark::NewWords(Some(words.clone()))).await, Ok(()));
    let now = store.task("rule-a").await.expect("a task").expect("rule-a");
    assert_eq!((now.status, &now.context.vetoes, &now.new_words), (TaskStatus::Active, &vec![veto.clone()], &Some(words)));
    assert_eq!(store.mark_task("rule-a", Mark::NewWords(None)).await, Ok(()));
    let request_row = RequestRow { status: RequestStatus::Unavailable, attestation_id: None, reason_id: Some("nobody".into()) };
    let (reason, context) = (
        "not mine to decide".into(),
        vec![("primary".into(), OneOrMany::One("x".into())), ("more".into(), OneOrMany::Many(vec!["y".into()]))],
    );
    let (deferral_id, thought_id) = ("defer_rule-a_1".into(), "rule-1".into());
    let deferral = Deferral { deferral_id, thought_id, reason, context, defer_until: None, created_at: at(3), request_row };
    assert_eq!(store.mark_task("rule-a", Mark::Deferral(deferral.clone())).await, Ok(()));
    let now = store.task("rule-a").await.expect("a task").expect("rule-a");
    assert_eq!(
        (now.status, now.context.deferral, now.context.vetoes, now.new_words),
        (TaskStatus::Deferred, Some(deferral), vec![veto], None)
    );
    assert_eq!(store.mark_task("rule-nobody", Mark::NewWords(None)).await, Err(StoreError::Changed));

    // Thoughts.
    let (second, first) = (thought("rule-2", "rule-a", 5), thought("rule-1", "rule-a", 4));
    for t in [&second, &first, &thought("rule-3", "rule-b", 6)] {
        assert_eq!(store.new_thought(t).await, Ok(()));
    }
    assert_eq!(store.thoughts_of("rule-a").await, Ok(vec![first.clone(), second]), "as they were put, the oldest first");
    assert_eq!(thought_ids(store.thoughts(ThoughtStatus::Pending).await.expect("thoughts")), ["rule-1", "rule-2", "rule-3"]);
    assert_eq!(store.move_thought("rule-1", &[ThoughtStatus::Processing], ThoughtStatus::Completed, None).await, Err(StoreError::Changed));
    assert_eq!(store.move_thought("rule-1", &[ThoughtStatus::Pending], ThoughtStatus::Processing, None).await, Ok(()));
    let speak = Action::Speak { content: "„ሰላም“ 😀\n{}".into() };
    for (id, end) in [
        ("rule-1", End::Did { action: speak, reasoning: "because".into(), outcome: None }),
        (
            "rule-2",
            End::Did {
                action: Action::Ponder { questions: vec!["why?".into()] },
                reasoning: String::new(),
                outcome: Some("pondered".into()),
            },
        ),
        ("rule-3", End::Broke { error: "no model".into() }),
    ] {
        let from = [ThoughtStatus::Pending, ThoughtStatus::Processing];
        assert_eq!(store.move_thought(id, &from, ThoughtStatus::Completed, Some(&end)).await, Ok(()));
        let of = if id == "rule-3" { "rule-b" } else { "rule-a" };
        let now = store.thoughts_of(of).await.expect("thoughts").into_iter().find(|t| t.thought_id == id).expect("the thought");
        assert_eq!((now.status, now.end), (ThoughtStatus::Completed, Some(end)), "{id}");
    }
    assert_eq!(thought_ids(store.thoughts(ThoughtStatus::Pending).await.expect("thoughts")), [""; 0]);
    let after = store.counts().await.expect("counts");
    assert_eq!((after.total_tasks - before.total_tasks, after.total_thoughts - before.total_thoughts), (2, 3));
    assert_eq!((after.pending_tasks, after.pending_thoughts), (before.pending_tasks, before.pending_thoughts));
    assert_eq!(store.new_thought(&thought("rule-4", "rule-b", 7)).await, Ok(()));
    assert_eq!(store.move_thought("rule-4", &[ThoughtStatus::Pending], ThoughtStatus::Deferred, None).await, Ok(()));
    assert_eq!(store.counts().await, Ok(after), "a thought that was deferred is not counted");

    // The chat: the newest first, each channel by itself, and whether there is more.
    let person = Speaker::Person { person: message.person.clone(), message_id: Uuid::from_u128(1) };
    for n in 1..=5 {
        let by = if n % 2 == 1 { person.clone() } else { Speaker::Agent };
        let line = ChatMessage {
            id: Uuid::from_u128(0xA0 + n),
            channel_id: "rule-here".into(),
            at: at(10 + n as i64),
            by,
            text: format!("line {n}\nℵ"),
        };
        assert_eq!(store.say(&line).await, Ok(()));
    }
    let elsewhere = ChatMessage {
        id: Uuid::from_u128(0xB0),
        channel_id: "rule-elsewhere".into(),
        at: at(20),
        by: Speaker::Agent,
        text: "other".into(),
    };
    assert_eq!(store.say(&elsewhere).await, Ok(()));
    let talk = store.talk("rule-here", None, 3).await.expect("talk");
    let lines = |t: &Talk| t.newest_first.iter().map(|c| c.text.clone()).collect::<Vec<_>>();
    assert_eq!((lines(&talk), talk.more), (vec!["line 5\nℵ".into(), "line 4\nℵ".into(), "line 3\nℵ".into()], true));
    assert_eq!((&talk.newest_first[0].by, &talk.newest_first[1].by), (&person, &Speaker::Agent));
    let earlier = store.talk("rule-here", Some(talk.newest_first[2].at), 3).await.expect("talk");
    assert_eq!((lines(&earlier), earlier.more), (vec!["line 2\nℵ".into(), "line 1\nℵ".into()], false));
    assert_eq!(store.talk("rule-nowhere", None, 3).await, Ok(Talk { newest_first: vec![], more: false }));

    // The audit chain.
    let act = AuditEvent::Act {
        verb: Verb::Speak,
        task_id: "rule-a".into(),
        thought_id: "rule-1".into(),
        parameters: vec![("content".into(), "hello".into())],
        outcome: "success".into(),
    };
    let (one, two) = (store.audit(&act).await.expect("an entry"), store.audit(&act).await.expect("an entry"));
    assert_ne!(one, two);
    assert_eq!(store.audit_whole().await, Ok(true));

    // Who the agent is, and a person.
    let (start, _) = run("first");
    let was = store.identity().await.expect("an identity");
    let other =
        Identity { description: "changed by the rules of the store".into(), modification_count: 1, ..was.unwrap_or(start.identity) };
    store.keep_identity(&other).await.expect("kept");
    assert_eq!(store.identity().await, Ok(Some(other)));
    let profile = messages.iter().find_map(|(_, m)| m.thoughts[0].person.clone()).expect("a recorded person");
    let ada = Profile { user_id: "rule-ada".into(), notes: Some("likes roses".into()), ..profile };
    assert_eq!(store.profile("rule-ada").await, Ok(None));
    store.keep_profile(&ada).await.expect("kept");
    let ada = Profile { user_preferred_name: Some("Ada".into()), ..ada };
    store.keep_profile(&ada).await.expect("kept again");
    assert_eq!(store.profile("rule-ada").await, Ok(Some(ada)));
}

// ------------------------------------------------------------------------------------------------ the node, the clock, the door

/// A node that says what it was told to say.
pub struct FixedNode {
    pub caller: Mutex<Result<Person, CallerRefusal>>,
    pub holds: Mutex<Vec<Hold>>,
    pub attestation: Mutex<Result<Attestation, String>>,
    pub request_row: Mutex<RequestRow>,
    /// Deferrals a Wise Authority was asked about: id, and the SHA-256 of the reason.
    pub asked: Mutex<Vec<(String, String)>>,
}

impl FixedNode {
    #[must_use]
    pub fn new(person: Person, attestation: Attestation) -> FixedNode {
        FixedNode {
            caller: Mutex::new(Ok(person)),
            holds: Mutex::default(),
            attestation: Mutex::new(Ok(attestation)),
            request_row: Mutex::new(RequestRow {
                status: RequestStatus::Emitted,
                attestation_id: Some("request-row".into()),
                reason_id: None,
            }),
            asked: Mutex::default(),
        }
    }
}

#[async_trait]
impl Node for FixedNode {
    async fn caller(&self, _headers: &axum::http::HeaderMap) -> Result<Person, CallerRefusal> {
        self.caller.lock().unwrap().clone()
    }
    async fn holds(&self) -> Vec<Hold> {
        self.holds.lock().unwrap().clone()
    }
    async fn attest(&self) -> Result<Attestation, String> {
        self.attestation.lock().unwrap().clone()
    }
    async fn ask_wise_authority(&self, deferral_id: &str, reason_sha256: &str) -> RequestRow {
        self.asked.lock().unwrap().push((deferral_id.into(), reason_sha256.into()));
        self.request_row.lock().unwrap().clone()
    }
}

/// Each look at it is a microsecond later than the one before, and each id is the next: `00000001-0000-0000-0000-000000000001`, ..
pub struct FixedClock {
    start: At,
    looks: AtomicU32,
    ids: AtomicU32,
}

impl FixedClock {
    #[must_use]
    pub fn new(start: At) -> FixedClock {
        FixedClock { start, looks: AtomicU32::new(0), ids: AtomicU32::new(0) }
    }
}

impl Clock for FixedClock {
    fn now(&self) -> At {
        self.start + chrono::TimeDelta::microseconds(self.looks.fetch_add(1, Ordering::Relaxed).into())
    }
    fn id(&self) -> Uuid {
        let n = u128::from(self.ids.fetch_add(1, Ordering::Relaxed) + 1);
        Uuid::from_u128(n << 96 | n)
    }
}

/// A node's door behind which a recording plays: the n-th question for a form gets its n-th recorded answer. What has no answer left is refused.
#[derive(Default)]
pub struct PlayedDoor {
    pub replies: Mutex<HashMap<String, Vec<ReplySeen>>>,
    pub asked: Mutex<Vec<Asked>>,
    pub units: Vec<UnitInfo>,
}

/// A question as it came through the door.
#[derive(Clone, Debug)]
pub struct Asked {
    pub form: String,
    pub ask: ModelAsk,
    pub asker: ciris_units::Asker,
    pub patience_ms: Option<u64>,
}

impl PlayedDoor {
    #[must_use]
    pub fn new(replies: HashMap<String, Vec<ReplySeen>>) -> PlayedDoor {
        PlayedDoor { replies: Mutex::new(replies), ..PlayedDoor::default() }
    }
    /// The forms that were asked for, in order.
    #[must_use]
    pub fn forms(&self) -> Vec<String> {
        self.asked.lock().unwrap().iter().map(|a| a.form.clone()).collect()
    }
}

/// What the node makes of a service's answer with this HTTP status (`src/units/model` there).
fn refusal(status: u16) -> Refusal {
    let (whose, why) = match status {
        400 | 422 => (Whose::Service, reason::REFUSED),
        401 | 403 => (Whose::Service, reason::KEY_REFUSED),
        404 => (Whose::Service, reason::NO_SUCH_MODEL),
        429 => (Whose::Unreachable, reason::RATE_LIMITED),
        _ => (Whose::Unreachable, reason::FAULT),
    };
    Refusal::new(whose, why, "played").detail(format!("HTTP {status}"))
}

#[async_trait]
impl Door for PlayedDoor {
    async fn ask(&self, ask: Ask) -> Result<Answer, Refusal> {
        assert_eq!(ask.call.tool, MODEL_TOOL, "a played door answers for models alone");
        let call = ask.call.fingerprint().expect("a fingerprint");
        let question: ModelAsk = serde_json::from_value(serde_json::Value::Object(ask.call.arguments)).expect("a question");
        let Form::Object { name: form, .. } = question.form.clone() else { panic!("a question without a form") };
        let (model, sent) = ("mock-model", Sent { temperature: Some(question.temperature), seed: question.seed, form_in_words: false });
        let n = {
            let mut asked = self.asked.lock().unwrap();
            asked.push(Asked { form: form.clone(), ask: question, asker: ask.asker, patience_ms: ask.patience_ms });
            asked.len()
        };
        let reply = self.replies.lock().unwrap().get_mut(&form).filter(|r| !r.is_empty()).map(|r| r.remove(0));
        let Some(reply) = reply else {
            return Err(Refusal::new(Whose::Node, "played.no_more", format!("the recording has no further answer for {form}")));
        };
        let Some(text) = reply.text.filter(|_| reply.status == 200) else { return Err(refusal(reply.status)) };
        let capture = Capture {
            kind: Kind::Llm,
            call,
            unit: Digest([0; 32]),
            endpoint: "127.0.0.1/v1/chat/completions".into(),
            request: BytesOf::of(b""),
            response: Some(BytesOf::of(text.as_bytes())),
            status: Status::Answered,
            at_ms: 0,
            row: Row::Signed(format!("row-{n}")),
        };
        let usage = Usage { asked: 1, answered: 1 };
        let said = ModelAnswer {
            text,
            object: None,
            finish: Some("stop".into()),
            model: model.into(),
            served_as: model.into(),
            served_by: None,
            usage,
            sent,
        };
        Ok(Answer { said: serde_json::to_value(said).expect("an answer"), captures: vec![capture] })
    }
    async fn units(&self) -> Result<Vec<UnitInfo>, Refusal> {
        Ok(self.units.clone())
    }
    async fn keep(&self, _: &str, _: &str, _: serde_json::Value, _: Option<Zeroizing<String>>) -> Result<(), Refusal> {
        Err(Refusal::new(Whose::Node, "played.not_kept", "a played door keeps no settings"))
    }
    async fn forget(&self, _: &str, _: &str) -> Result<(), Refusal> {
        Err(Refusal::new(Whose::Node, "played.not_kept", "a played door keeps no settings"))
    }
}
