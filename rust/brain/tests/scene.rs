//! What a prompt is made of: held to the recordings of the Python agent, and where no recording goes to that agent itself.

use std::collections::BTreeMap;
use std::fmt::{Debug, Write};
use std::process::Command;
use std::sync::{Arc, LazyLock, Mutex};

use async_trait::async_trait;
use chrono::TimeDelta;
use ciris_brain::blocks::{asked, blocks, record};
use ciris_brain::scene::scene;
use ciris_brain::store::*;
use ciris_brain::testing::*;
use ciris_brain::thought::Failed;
use ciris_brain::types::*;
use ciris_brain::who::identity_of;
use ciris_brain::{Parts, Settings};
use ciris_texts::Lang;
use serde::Deserialize;
use sha2::{Digest, Sha256};

/// What `tools/scene.py` says: what the Python makes of what no recording has.
#[derive(Deserialize)]
struct Python {
    scenes: Vec<Told>,
    met: Vec<Met>,
    agents: BTreeMap<String, Identity>,
    at: At,
}

/// A scene, what was asked in it, and its blocks in some languages.
#[derive(Deserialize)]
struct Told {
    what: String,
    task: Task,
    thought: Thought,
    others: Vec<Thought>,
    snapshot: Snapshot,
    agent: Agent,
    asked: Option<String>,
    blocks: BTreeMap<String, BTreeMap<String, String>>,
}

#[derive(Deserialize)]
struct Agent {
    agent_id: String,
    description: String,
    role_description: String,
}

/// Somebody the agent knows already or not: what it writes down of them, what it is shown, and the language it thinks in.
#[derive(Debug, Deserialize)]
struct Met {
    known: Option<Profile>,
    settings: Set,
    of_thought: Option<Lang>,
    of_task: Option<Lang>,
    channel: String,
    kept: Option<Profile>,
    shown: Profile,
    lang: Lang,
}

#[derive(Debug, Deserialize)]
struct Set {
    language: Lang,
    zone: Option<String>,
}

static PYTHON: LazyLock<Python> = LazyLock::new(|| {
    let python = std::env::var("CIRIS_PYTHON").unwrap_or_else(|_| "python3".to_owned());
    let script = concat!(env!("CARGO_MANIFEST_DIR"), "/../tools/scene.py");
    let run = Command::new(&python).arg(script).output().unwrap_or_else(|e| panic!("{python}: {e}"));
    assert!(run.status.success(), "{python} {script}: {}", String::from_utf8_lossy(&run.stderr));
    serde_json::from_slice(&run.stdout).expect("the script says JSON")
});

/// Each recorded thought, with where it is found.
fn thoughts() -> Vec<(String, Start, Message, usize)> {
    let of_run = |name: String| {
        let (start, messages) = run(&name);
        let of_message = move |(title, message): (String, Message)| {
            let (start, place) = (start.clone(), format!("{name}/{title}"));
            (0..message.thoughts.len()).map(move |n| (format!("{place}, thought {n}"), start.clone(), message.clone(), n))
        };
        messages.into_iter().flat_map(of_message)
    };
    runs().into_iter().flat_map(of_run).collect()
}

/// Blocks by their names.
fn named(blocks: &Blocks) -> BTreeMap<String, String> {
    serde_json::from_value(serde_json::to_value(blocks).expect("blocks")).expect("each is a text")
}

/// Ours, or what stands for it where the recording keeps no more of a long text.
fn as_recorded(ours: &str, theirs: &str) -> String {
    if !theirs.starts_with('⟨') {
        return ours.to_owned();
    }
    Seen::Print { chars: ours.chars().count(), sha256: hex::encode(Sha256::digest(ours)) }.stand_in()
}

#[test]
fn every_recorded_scene_gives_the_recorded_blocks() {
    let mut compared: BTreeMap<String, usize> = BTreeMap::new();
    for (place, start, message, n) in thoughts() {
        let (mut scene, mut theirs) = (message.scene(n, &start), blocks_of(&message.thoughts[n]));
        theirs.snapshot = but("D3", &theirs.snapshot);
        for (id, seen, text) in [
            ("D10", "'User_99'", &mut theirs.people),
            ("D12", "{SECRET:", &mut scene.task.description),
            ("D12", "{SECRET:", &mut theirs.task),
            ("D12", "{SECRET:", &mut theirs.request),
        ] {
            if text.contains(seen) {
                *text = but(id, text);
                *compared.entry(id.to_owned()).or_default() += 1;
            }
        }
        let ours = named(&blocks(&scene).expect("every text is there"));
        for (name, theirs) in named(&theirs) {
            if !theirs.starts_with("⟨not recorded") {
                assert_eq!(as_recorded(&ours[&name], &theirs), theirs, "{place}: {name}");
                *compared.entry(name).or_default() += 1;
            }
        }
    }
    // Only a draft that came before the shards shows what was asked and what came in, and two thoughts never came to a draft.
    let fewer = [("D10", 5), ("D12", 5), ("received", 33), ("request", 33), ("sender_name", 78)];
    let each = named(&blocks_of(&thoughts()[0].2.thoughts[0])).into_keys().map(|name| (name, 80));
    let mut all: BTreeMap<String, usize> = each.collect();
    all.extend(fewer.map(|(name, count)| (name.to_owned(), count)));
    assert_eq!(compared, all);
}

#[test]
fn a_scene_no_recording_has_gives_the_blocks_of_the_python() {
    let (start, _) = run("first");
    let mut compared = 0;
    for (n, told) in PYTHON.scenes.iter().enumerate() {
        for (lang, theirs) in &told.blocks {
            let Agent { agent_id, description, role_description } = &told.agent;
            let scene = Scene {
                task: told.task.clone(),
                thought: told.thought.clone(),
                others: told.others.clone(),
                snapshot: told.snapshot.clone(),
                agent: Identity {
                    agent_id: agent_id.clone(),
                    description: description.clone(),
                    role_description: role_description.clone(),
                    ..start.identity.clone()
                },
                lang: Lang::of(lang).expect("a language"),
                verbs: vec![],
                tools: vec![],
                rules: vec![],
            };
            let mut ours = named(&blocks(&scene).expect("every text is there"));
            ours.insert("told".into(), record(&scene.others, scene.lang, false).expect("every text is there"));
            for (name, theirs) in theirs {
                assert_eq!(&as_recorded(&ours[name], theirs), theirs, "{}, in {lang}: {name}", told.what);
            }
            assert_eq!(ours.len(), theirs.len(), "{}: a block the Python did not say", told.what);
            assert_eq!(asked(&scene), told.asked, "{}: what was asked", told.what);
            // The first has everything there is, and is said in every language: a text that a language lacks would be empty in both.
            assert!(n > 0 || ours.values().all(|text| !text.is_empty()), "{}, in {lang}: an empty block", told.what);
            compared += 1;
        }
    }
    assert!(compared >= 165, "{compared} scenes");
}

/// What the brain is made of when it thinks the n-th thought of a message, with this store.
fn parts(store: Arc<dyn Store>, start: &Start, message: &Message, n: usize) -> Parts {
    Parts {
        door: Arc::new(PlayedDoor::default()),
        store,
        node: Arc::new(FixedNode::new(message.person.clone(), start.attestation.clone())),
        clock: Arc::new(FixedClock::new(message.thoughts[n].at)),
        settings: Settings {
            template: "default".into(),
            language: start.language,
            zone: start.zone.clone(),
            country: start.country.clone(),
            interact: None,
        },
    }
}

#[tokio::test]
async fn what_the_store_has_gives_the_recorded_scene() {
    let mut compared = 0;
    for name in runs() {
        let (start, messages) = run(&name);
        let store = Arc::new(MemoryStore::new());
        // When the person came, and what the Python counted last and when.
        let (mut came, mut counted) = (None, None);
        for (title, message) in &messages {
            for (n, now) in message.thoughts.iter().enumerate() {
                store.with(|m| {
                    m.tasks.retain(|task| task.task_id != now.task.task_id);
                    m.tasks.push(now.task.clone());
                    m.thoughts.push(now.thought.clone());
                });
                let parts = parts(store.clone(), &start, message, n);
                let scene =
                    scene(&parts, now.task.clone(), now.thought.clone(), &start.identity, &start.attestation).await.expect("a scene");
                // No tool is offered (D14).
                let mut theirs = Scene { tools: vec![], ..message.scene(n, &start) };
                // The Python wrote the new person down a moment before it looked at the clock.
                theirs.snapshot.person.as_mut().expect("a person").first_seen = *came.get_or_insert(now.at);
                // It uses what it counted for two seconds (D9).
                let (when, was) = counted.get_or_insert((now.at, scene.snapshot.counts.clone()));
                if now.at - *when >= TimeDelta::seconds(2) {
                    (*when, *was) = (now.at, scene.snapshot.counts.clone());
                }
                assert_eq!(theirs.snapshot.counts, *was, "{name}/{title}, thought {n}: the counts");
                theirs.snapshot.counts = scene.snapshot.counts.clone();
                assert_eq!(scene, theirs, "{name}/{title}, thought {n}");
                store.with(|m| *m.thoughts.last_mut().expect("this thought") = message.ended(n));
                compared += 1;
            }
            store.with(|m| *m.tasks.last_mut().expect("this task") = message.task.clone());
        }
        // Also in the run where somebody wrote another one's number into a message (D10).
        assert_eq!(store.with(|m| m.profiles.len()), 1, "{name}: people who are known");
    }
    assert_eq!(compared, 80);
}

#[tokio::test]
async fn a_person_is_met_and_a_language_chosen_as_in_the_python() {
    let (start, messages) = run("first");
    let message = &messages[0].1;
    for met in &PYTHON.met {
        let store = Arc::new(MemoryStore::new());
        store.with(|m| m.profiles.extend(met.known.clone()));
        let mut parts = parts(store.clone(), &start, message, 0);
        (parts.settings.language, parts.settings.zone) = (met.settings.language, met.settings.zone.clone());
        parts.clock = Arc::new(FixedClock::new(PYTHON.at));
        let (mut task, mut thought) = (message.thoughts[0].task.clone(), message.thoughts[0].thought.clone());
        (task.channel_id, task.context.user_id) = (met.channel.clone(), Some("ada".into()));
        (task.context.preferred_language, thought.preferred_language) = (met.of_task, met.of_thought);
        let scene = scene(&parts, task, thought, &start.identity, &start.attestation).await.expect("a scene");
        assert_eq!(scene.snapshot.person.as_ref(), Some(&met.shown), "what the prompt is shown of {met:?}");
        assert_eq!(scene.lang, met.lang, "the language of {met:?}");
        let kept = met.kept.clone().or(met.known.clone());
        assert_eq!(store.profile("ada").await, Ok(kept), "what is written down of {met:?}");
    }
    assert!(PYTHON.met.len() >= 25, "{} people", PYTHON.met.len());
}

#[test]
fn an_agent_is_what_the_python_makes_of_its_template() {
    for (template, theirs) in &PYTHON.agents {
        assert_eq!(&identity_of(template, PYTHON.at).expect("a template"), theirs, "{template}");
    }
    assert!(PYTHON.agents.len() >= 9 && PYTHON.agents.contains_key("scout"), "{:?}", PYTHON.agents.keys());
    // The recorded agents were started with the verbs of a test.
    for name in runs() {
        let recorded = run(&name).0.identity;
        let ours = identity_of("default", recorded.identity_created_at).expect("the template");
        let (permitted_actions, identity_modified_at) = (recorded.permitted_actions.clone(), recorded.identity_modified_at);
        assert_eq!(Identity { permitted_actions, identity_modified_at, ..ours }, recorded, "{name}");
    }
    assert_eq!(identity_of("nobody", PYTHON.at), Err(NoText("nobody.yaml: the file".into())));
}

#[tokio::test]
async fn a_task_of_nobody_is_thought_about_in_the_language_of_the_agent() {
    let (start, messages) = run("amharic");
    let (message, store) = (&messages[0].1, Arc::new(MemoryStore::new()));
    for nobody in [None, Some(String::new())] {
        let (mut task, mut thought) = (message.thoughts[0].task.clone(), message.thoughts[0].thought.clone());
        (task.context.user_id, task.context.preferred_language, thought.preferred_language) = (nobody, None, None);
        let parts = parts(store.clone(), &start, message, 0);
        let scene = scene(&parts, task, thought, &start.identity, &start.attestation).await.expect("a scene");
        assert_eq!((scene.snapshot.person, scene.lang.code()), (None, "am"));
    }
    assert!(store.with(|m| m.profiles.is_empty()));
}

/// The template of each agent permits acts this brain has not learned. What is offered and cannot be read back is a question for nothing.
#[tokio::test]
async fn what_is_offered_is_what_an_act_can_be() {
    let (start, messages) = run("first");
    let verbs = &PYTHON.agents["default"].permitted_actions;
    assert_eq!(verbs.len(), 10);
    let agent = Identity { permitted_actions: verbs.clone(), ..start.identity.clone() };
    let now = &messages[0].1.thoughts[0];
    let parts = parts(Arc::new(MemoryStore::new()), &start, &messages[0].1, 0);
    let scene = scene(&parts, now.task.clone(), now.thought.clone(), &agent, &start.attestation).await.expect("a scene");
    let is_known = |verb: &Verb| {
        let read = serde_json::from_value::<Action>(serde_json::json!({ "verb": verb.word(), "with": {} }));
        !read.expect_err("no act is without a parameter").to_string().starts_with("unknown variant")
    };
    assert_eq!(scene.verbs, verbs.iter().copied().filter(is_known).collect::<Vec<_>>());
    assert_eq!(scene.verbs.len(), 5);
}

/// A store in memory of which one answer is that it cannot answer, and which never signs.
struct Broken {
    store: MemoryStore,
    at: &'static str,
}

impl Broken {
    fn unless(&self, at: &str) -> Kept {
        if self.at == at { Err(StoreError::Backend(at.to_owned())) } else { Ok(()) }
    }
}

#[async_trait]
impl Store for Broken {
    async fn profile(&self, user_id: &str) -> Kept<Option<Profile>> {
        self.unless("profile")?;
        self.store.profile(user_id).await
    }
    async fn keep_profile(&self, _: &Profile) -> Kept<Recorded> {
        self.unless("keep_profile")?;
        Ok(Recorded::NotYet("nobody signs here".to_owned()))
    }
    async fn thoughts_of(&self, task_id: &str) -> Kept<Vec<Thought>> {
        self.unless("thoughts_of")?;
        self.store.thoughts_of(task_id).await
    }
    async fn counts(&self) -> Kept<Counts> {
        self.unless("counts")?;
        self.store.counts().await
    }

    // A scene asks for nothing else.
    async fn new_task(&self, _: &Task) -> Kept<Put<Task>> {
        unreachable!()
    }
    async fn task(&self, _: &str) -> Kept<Option<Task>> {
        unreachable!()
    }
    async fn tasks(&self, _: TaskStatus) -> Kept<Vec<Task>> {
        unreachable!()
    }
    async fn move_task(&self, _: &str, _: &[TaskStatus], _: TaskStatus) -> Kept {
        unreachable!()
    }
    async fn mark_task(&self, _: &str, _: Mark) -> Kept {
        unreachable!()
    }
    async fn new_thought(&self, _: &Thought) -> Kept {
        unreachable!()
    }
    async fn thoughts(&self, _: ThoughtStatus) -> Kept<Vec<Thought>> {
        unreachable!()
    }
    async fn move_thought(&self, _: &str, _: &[ThoughtStatus], _: ThoughtStatus, _: Option<&End>) -> Kept {
        unreachable!()
    }
    async fn say(&self, _: &ChatMessage) -> Kept {
        unreachable!()
    }
    async fn talk(&self, _: &str, _: Option<At>, _: usize) -> Kept<Talk> {
        unreachable!()
    }
    async fn audit(&self, _: &AuditEvent) -> Kept<String> {
        unreachable!()
    }
    async fn audit_whole(&self) -> Kept<bool> {
        unreachable!()
    }
    async fn identity(&self) -> Kept<Option<Identity>> {
        unreachable!()
    }
    async fn keep_identity(&self, _: &Identity) -> Kept<Recorded> {
        unreachable!()
    }
}

#[tokio::test]
async fn what_the_store_cannot_tell_fails_the_thought() {
    let (start, messages) = run("first");
    let now = &messages[0].1.thoughts[0];
    for at in ["profile", "keep_profile", "thoughts_of", "counts"] {
        let parts = parts(Arc::new(Broken { store: MemoryStore::new(), at }), &start, &messages[0].1, 0);
        let scene = scene(&parts, now.task.clone(), now.thought.clone(), &start.identity, &start.attestation).await;
        assert_eq!(scene, Err(Failed::Store(StoreError::Backend(at.to_owned()))), "{at}");
    }
}

/// What is written into the log while it is set, each with how loud it is.
#[derive(Clone, Default)]
struct Log(Arc<Mutex<String>>);

impl tracing::field::Visit for Log {
    fn record_debug(&mut self, field: &tracing::field::Field, value: &dyn Debug) {
        writeln!(self.0.lock().unwrap(), "{field}: {value:?}").unwrap();
    }
}

impl tracing::Subscriber for Log {
    fn event(&self, event: &tracing::Event<'_>) {
        write!(self.0.lock().unwrap(), "{} ", event.metadata().level()).unwrap();
        event.record(&mut self.clone());
    }
    fn enabled(&self, _: &tracing::Metadata<'_>) -> bool {
        true
    }
    fn new_span(&self, _: &tracing::span::Attributes<'_>) -> tracing::span::Id {
        tracing::span::Id::from_u64(1)
    }
    fn record(&self, _: &tracing::span::Id, _: &tracing::span::Record<'_>) {}
    fn record_follows_from(&self, _: &tracing::span::Id, _: &tracing::span::Id) {}
    fn enter(&self, _: &tracing::span::Id) {}
    fn exit(&self, _: &tracing::span::Id) {}
}

/// Neither stops a thought, and neither may go unseen. What was set and who it is about is not in the log.
#[tokio::test]
async fn a_zone_nobody_knows_and_a_profile_nobody_signed_are_in_the_log() {
    let (start, messages) = run("first");
    let message = &messages[0].1;
    let now = &message.thoughts[0];
    let log = Log::default();
    let _on = tracing::subscriber::set_default(log.clone());
    let mut lines = vec![];
    for (zone, signs) in [(None, true), (Some("Europe/Berlin"), true), (Some("Mars/Olympus"), true), (None, false)] {
        let store: Arc<dyn Store> =
            if signs { Arc::new(MemoryStore::new()) } else { Arc::new(Broken { store: MemoryStore::new(), at: "" }) };
        let mut parts = parts(store, &start, message, 0);
        parts.settings.zone = zone.map(str::to_owned);
        scene(&parts, now.task.clone(), now.thought.clone(), &start.identity, &start.attestation).await.expect("a scene");
        lines.push(std::mem::take(&mut *log.0.lock().unwrap()));
    }
    assert_eq!((&*lines[0], &*lines[1]), ("", ""));
    for (line, says, hides) in [(&lines[2], "time zone", "Mars"), (&lines[3], "nobody signs here", &*message.person.user_id)] {
        assert!(line.starts_with("WARN ") && line.contains(says) && !line.contains(hides), "{line}");
    }
}
