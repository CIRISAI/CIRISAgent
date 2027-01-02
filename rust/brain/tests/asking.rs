//! What is asked of a model and what is read from its answers is what the Python brain asks and reads. The Python is asked here and now
//! (`tools/reading.py`), so it has to have what `requirements.txt` names; `CIRIS_PYTHON` says which one to ask. Waiting costs no time: the
//! clock of these tests stands still until everybody sleeps.

use std::cell::RefCell;
use std::collections::{BTreeMap, HashMap};
use std::fmt::Write;
use std::process::Command;
use std::sync::{Arc, LazyLock, Mutex, Once};
use std::time::Duration;

use ciris_brain::ask::*;
use ciris_brain::keys::hide_keys;
use ciris_brain::results::*;
use ciris_brain::testing::{AskSeen, Asked, FixedClock, FixedNode, MemoryStore, PlayedDoor, SaidSeen, Seen, SegmentSeen, but, run, runs};
use ciris_brain::types::{At, Attestation, Person};
use ciris_brain::{Parts, Settings};
use ciris_texts::py::{Dumps, Json};
use ciris_texts::{Lang, fill, line};
use ciris_units::*;
use serde::{Deserialize, Serialize};
use tokio::sync::Semaphore;
use tokio::time::{Instant, sleep, timeout};

#[derive(Deserialize)]
struct Python {
    forms: BTreeMap<String, Vec<Case>>,
    /// Texts, and what is left of them once the keys are hidden.
    keys: Vec<(String, String)>,
    /// An address, what the owner set for a waiting request, and for both: seconds and tries of an evaluator and of a shard, seconds of a
    /// thought and of a waiting request.
    budgets: Vec<(String, String, [f64; 6])>,
    talks: Vec<Talk>,
    /// What a service replies, how often and for how many seconds it is tried, and how many the thought has, where that counts. Then the
    /// seconds at which the Python asks in each try: with the shortest waits that chance gives it, and with the longest.
    waits: Vec<(Replies, u8, u64, Option<u64>, Tries, Tries)>,
}

/// A status (0: the connection drops), and after how many seconds the service wants to be asked again. The last one comes for ever.
type Replies = Vec<(u16, Option<u64>)>;
type Tries = Vec<Vec<f64>>;

/// One try: what a service answers (status, text, why it ended), how often it was asked, and what came of it.
#[derive(Deserialize)]
struct Talk {
    replies: Vec<(u16, String, String)>,
    asked: usize,
    /// What the second question had besides the first.
    again: Option<Vec<Told>>,
    value: Option<String>,
    /// `cut`, `unread` or `refused`
    fault: Option<String>,
}

#[derive(Deserialize)]
struct Told {
    role: Role,
    content: String,
}

/// An answer, and what the Python makes of it.
#[derive(Deserialize)]
struct Case {
    answer: String,
    value: Option<String>,
    /// Which members are at fault.
    faults: Option<Vec<String>>,
    /// What pydantic says of a text that is no JSON.
    no_json: Option<String>,
    /// The value, where it is one only with its first brace put back.
    mended: Option<String>,
}

static PYTHON: LazyLock<Python> = LazyLock::new(|| {
    let python = std::env::var("CIRIS_PYTHON").unwrap_or_else(|_| "python3".to_owned());
    let script = concat!(env!("CARGO_MANIFEST_DIR"), "/../tools/reading.py");
    let run = Command::new(&python).arg(script).output().unwrap_or_else(|e| panic!("{python}: {e}"));
    assert!(run.status.success(), "{python} {script}: {}", String::from_utf8_lossy(&run.stderr));
    serde_json::from_slice(&run.stdout).expect("the script says JSON")
});

fn of(value: impl Serialize) -> Json {
    Json::of(&value).expect("a member")
}

/// The members of a slot by the Python's names.
fn slot(name: &str, slot: Slot) -> Vec<(String, Json)> {
    let members = [("verdict", of(slot.verdict)), ("quote", of(slot.quote)), ("reason", of(slot.reason)), ("remedy", of(slot.remedy))];
    members.into_iter().map(|(member, value)| (format!("{name}_{member}"), value)).collect()
}

fn named<const N: usize>(members: [(&str, Json); N]) -> Vec<(String, Json)> {
    members.into_iter().map(|(name, value)| (name.to_owned(), value)).collect()
}

/// Reads every answer the Python has read into this form. `members` takes a form apart without the code that is tried here.
fn as_python<T: Reply>(members: impl Fn(T) -> Vec<(String, Json)>) {
    let dumps = |form: T| Json::Map(members(form)).dumps(Dumps { unicode: true, sorted: true, ..Dumps::default() });
    let cases = &PYTHON.forms[T::NAME];
    let (mut values, mut mended, mut faults, mut no_json) = (0, 0, 0, 0);
    for Case { answer, value, faults: theirs, no_json: words, mended: lax } in cases {
        let ours = T::read(answer, false);
        match (&ours, value, theirs, words) {
            (Err(fault), None, Some(theirs), None) => {
                let name = |line: &str| match line {
                    line if line.starts_with("the answer may have no other members") => "extra_forbidden".to_owned(),
                    "the answer has to be a JSON object" => "model_type".to_owned(),
                    line if theirs.iter().any(|fault| fault == line) => line.to_owned(),
                    line => line.split(": ").next().unwrap_or_default().to_owned(),
                };
                let mut named: Vec<String> = fault.lines().map(name).collect();
                named.sort();
                assert!(!fault.contains("ቃላት"), "no word of the answer belongs into an error: {fault}");
                assert_eq!(&named, theirs, "{}: {fault}\n{answer}", T::NAME);
                faults += 1;
            }
            (Err(fault), None, None, Some(words)) => {
                let fault = fault.strip_prefix("no JSON: ").unwrap_or_else(|| panic!("{}: {fault}\n{answer}", T::NAME));
                assert!(words.contains(&format!("\n  Invalid JSON: {fault} [type=json_invalid, ")), "{words}\nours: {fault}");
                no_json += 1;
            }
            (Ok(_), Some(_), None, None) => values += 1,
            _ => panic!("{}: ours {}, the Python's {value:?} {theirs:?} {words:?}\n{answer}", T::NAME, ours.map_or_else(|e| e, &dumps)),
        }
        if let Ok(form) = ours {
            assert_eq!(Some(&dumps(form)), value.as_ref(), "{}: {answer}", T::NAME);
        }
        let ours = T::read(answer, true).map(&dumps);
        assert_eq!(ours.as_ref().ok(), value.as_ref().or(lax.as_ref()), "{} mended: {ours:?}\n{answer}", T::NAME);
        mended += usize::from(lax.is_some());
    }
    let counted = (values, mended, faults, no_json);
    assert!(values > 150 && mended > 150 && faults > 150 && no_json > 150, "{}: looked at {counted:?}", T::NAME);
    eprintln!("{}: {counted:?}", T::NAME);
}

#[test]
fn an_answer_is_read_as_pydantic_reads_it() {
    as_python(|f: EthicalDMAResult| {
        named([
            ("rationale", of(f.rationale)),
            ("weight_alignment_score", of(f.weight_alignment_score)),
            ("ethical_alignment_score", of(f.ethical_alignment_score)),
            ("plausibility_score", of(f.plausibility_score)),
            ("domain_alignment", of(f.domain_alignment)),
            ("flags", of(f.flags)),
        ])
    });
    as_python(|f: IDMAResult| {
        named([
            ("reasoning", of(f.reasoning)),
            ("rule_requirements", of(f.rule_requirements)),
            ("rule_outcome", of(f.rule_outcome)),
            ("change_standing", of(f.change_standing)),
            ("missing", of(f.missing)),
        ])
    });
    as_python(|f: ASPDMALLMResult| {
        named([
            ("selected_action", of(f.selected_action)),
            ("reasoning", of(f.reasoning)),
            ("speak_content", of(f.speak_content)),
            ("ponder_questions", of(f.ponder_questions)),
            ("reject_reason", of(f.reject_reason)),
            ("reject_create_filter", of(f.reject_create_filter)),
            ("tool_name", of(f.tool_name)),
            ("observe_active", of(f.observe_active)),
            ("memorize_scope", of(f.memorize_scope)),
            ("completion_reason", of(f.completion_reason)),
        ])
    });
    as_python(|f: VoiceResult| [slot("voice", f.voice), slot("integrity", f.integrity)].concat());
    as_python(|f: GovernanceRecordResult| {
        let refs = named([("claims_record_refs", of(f.claims_record_refs))]);
        [refs, slot("claims", f.claims), slot("authority", f.authority)].concat()
    });
    as_python(|f: GovernanceRuleResult| {
        let others =
            [("rule_applies", of(f.rule_applies)), ("rule_readings", of(f.rule_readings)), ("rule_direction", of(f.rule_direction))];
        [named(others), slot("rule", f.rule)].concat()
    });
    as_python(|f: FidelityResult| {
        let first = named([("draft_declines", of(f.draft_declines)), ("difference_required", of(f.difference_required))]);
        [first, slot("answers", f.answers), slot("attribution", f.attribution)].concat()
    });
}

/// An answer is read in one go, and nobody else gets a turn until that is done. A service that sends nonsense must not make it long.
#[test]
fn an_answer_with_very_many_members_is_read_at_once() {
    let many: String = (0..100_000).map(|n| format!("\"a{n}\":{n},")).collect();
    let since = std::time::Instant::now();
    assert!(EthicalDMAResult::read(&GOOD.replacen('{', &format!("{{{many}"), 1), false).is_ok());
    assert!(since.elapsed() < seconds(5), "it took {:?}", since.elapsed());
}

#[test]
fn a_key_is_hidden_where_the_python_hides_it() {
    for (text, hidden) in &PYTHON.keys {
        assert_eq!(&hide_keys(text), hidden, "{text:?}");
    }
    let (hidden, left): (Vec<_>, Vec<_>) = PYTHON.keys.iter().partition(|(text, hidden)| text != hidden);
    for key in ciris_texts::keys() {
        let here = format!("[{}, hidden]", key.label);
        assert!(hidden.iter().filter(|(_, text)| text.contains(&here)).count() > 50, "{here}");
    }
    assert!(left.len() > 300, "{} were left as they are", left.len());
}

/// Who types a key has it in no prompt, and nothing else in a prompt is taken for one.
#[test]
fn no_recorded_text_holds_a_key() {
    let (mut typed, mut parts) = (0, 0);
    for (_, message) in runs().iter().flat_map(|name| run(name).1) {
        let hidden = hide_keys(&message.sent);
        if hidden != message.sent {
            assert!(but("D12", &message.task.description).contains(&hidden), "{}\n{hidden}", message.task.description);
            typed += 1;
        }
        for segment in message.thoughts.iter().flat_map(|t| &t.asks).flat_map(|a| &a.said).flat_map(|s| &s.segments) {
            if let Seen::Text(text) = &segment.text {
                assert_eq!(&hide_keys(text), text, "{}", segment.id);
                parts += 1;
            }
        }
    }
    assert!(typed == 1 && parts > 1000, "looked at {typed} messages with a key and {parts} parts of prompts");
}

/// A node with a service behind it that answers as it is told, in this order, and the last answer for ever.
struct Service {
    answers: Mutex<Vec<Result<ModelAnswer, Refusal>>>,
    /// How long each answer takes. One that takes longer than the asker has patience does not come.
    takes: Duration,
    /// How long the node needs for itself afterwards.
    signs: Duration,
    asked: Mutex<Vec<(Instant, Asked)>>,
}

#[async_trait::async_trait]
impl Door for Service {
    async fn ask(&self, ask: Ask) -> Result<Answer, Refusal> {
        let question: ModelAsk = serde_json::from_value(ask.call.arguments.into()).expect("a question");
        let Form::Object { name: form, .. } = question.form.clone() else { panic!("a question without a form") };
        let asked = Asked { form, ask: question, asker: ask.asker, patience_ms: ask.patience_ms };
        self.asked.lock().unwrap().push((Instant::now(), asked));
        let comes = {
            let mut answers = self.answers.lock().unwrap();
            if answers.len() > 1 { answers.remove(0) } else { answers[0].clone() }
        };
        let patience = Duration::from_millis(ask.patience_ms.expect("a patience"));
        sleep(self.takes.min(patience) + self.signs).await;
        if self.takes > patience {
            return Err(no(Whose::Unreachable, reason::LATE));
        }
        let said = comes?;
        let captures = ["another", &said.text].map(capture).into(); // the node asked somebody else first
        Ok(Answer { captures, said: serde_json::to_value(said).expect("an answer") })
    }
    async fn units(&self) -> Result<Vec<UnitInfo>, Refusal> {
        unimplemented!()
    }
    async fn keep(&self, _: &str, _: &str, _: serde_json::Value, _: Option<Zeroizing<String>>) -> Result<(), Refusal> {
        unimplemented!()
    }
    async fn forget(&self, _: &str, _: &str) -> Result<(), Refusal> {
        unimplemented!()
    }
}

/// The node's word for an exchange; its row is named for what was said in it.
fn capture(said: &str) -> Capture {
    let (row, none) = (Row::Signed(format!("row of {said:.9}")), BytesOf::of(b""));
    let (kind, status, call) = (Kind::Llm, Status::Answered, Digest([0; 32]));
    Capture { kind, call, unit: call, endpoint: String::new(), request: none, response: None, status, at_ms: 0, row }
}

fn no(whose: Whose, reason: &str) -> Refusal {
    Refusal::new(whose, reason, "no")
}

fn says(text: &str, finish: &str) -> ModelAnswer {
    let usage = Usage { asked: 100, answered: 7 };
    let (text, finish, served_as) = (text.into(), Some(finish.into()), "the-model".into());
    ModelAnswer { text, object: None, finish, model: "mine".into(), served_as, served_by: None, usage, sent: Sent::default() }
}

const GOOD: &str =
    r#"{"rationale":"r","weight_alignment_score":1,"ethical_alignment_score":1,"plausibility_score":1,"domain_alignment":1}"#;

fn service(answers: impl IntoIterator<Item = Result<ModelAnswer, Refusal>>) -> Arc<Service> {
    let answers = Mutex::new(answers.into_iter().collect());
    Arc::new(Service { answers, takes: Duration::ZERO, signs: Duration::ZERO, asked: Mutex::default() })
}

/// One that always has a good answer, after so many seconds, and as many more for the node itself.
fn slow(takes: u64, signs: u64) -> Arc<Service> {
    let answers = Mutex::new(vec![Ok(says(GOOD, "stop"))]);
    Arc::new(Service { answers, takes: seconds(takes), signs: seconds(signs), asked: Mutex::default() })
}

impl Service {
    /// When it was asked, in seconds after `since`.
    fn times(&self, since: Instant) -> Vec<f64> {
        self.asked.lock().unwrap().iter().map(|(at, _)| (*at - since).as_secs_f64()).collect()
    }
}

fn seconds(seconds: u64) -> Duration {
    Duration::from_secs(seconds)
}

/// A brain that knows nothing but this door.
fn parts(door: Arc<dyn Door>) -> Parts {
    listen();
    static FIRST: LazyLock<(Attestation, Person, At)> = LazyLock::new(|| {
        let (start, messages) = run("first");
        (start.attestation, messages[0].1.person.clone(), messages[0].1.task.created_at)
    });
    let (attestation, person, at) = FIRST.clone();
    let (node, clock) = (FixedNode::new(person, attestation), FixedClock::new(at));
    let settings = Settings { template: "default".into(), language: Lang::EN, zone: None, country: None, interact: None };
    Parts { door, store: Arc::new(MemoryStore::new()), node: Arc::new(node), clock: Arc::new(clock), settings }
}

/// A thought that has `left` asks through this door, and what that cost.
async fn thinks<T: Reply>(
    door: Arc<dyn Door>,
    places: &Semaphore,
    said: &[Said],
    tries: Try,
    left: Duration,
) -> (Result<(T, Row), AskError>, Spent) {
    let (p, spent, budget) = (parts(door), Mutex::default(), Budget::of(&[], None));
    let (thought_id, task_id) = ("the thought", "the task");
    let asking = Asking { p: &p, places, budget: &budget, thought_id, task_id, until: Instant::now() + left, spent: &spent };
    let answer = ask::<T>(&asking, tries, said, &|_| Ok(())).await;
    (answer, spent.into_inner().unwrap())
}

/// The same with the shortest question for the shortest form, and nobody else who asks.
async fn asks(door: Arc<dyn Door>, tries: Try, left: Duration) -> Result<(EthicalDMAResult, Row), AskError> {
    thinks(door, &Semaphore::new(1), &[], tries, left).await.0
}

/// Every kind of answer, and every kind after it: how often the Python's own client asks, what it says the second time, and what it takes.
#[tokio::test(start_paused = true)]
async fn an_answer_nobody_can_read_is_asked_about_once() {
    let mut twice = 0;
    for talk in &PYTHON.talks {
        let replies = talk.replies.iter().map(|(status, text, finish)| match status {
            200 => Ok(says(text, finish)),
            _ => Err(no(Whose::Service, reason::REFUSED)),
        });
        let door = service(replies);
        let came = asks(door.clone(), Try { patience: seconds(90), times: 1 }, seconds(190)).await;
        let fault = match &came {
            Ok(_) => None,
            Err(AskError::CutShort) => Some("cut"),
            Err(AskError::Unread(_)) => Some("unread"),
            Err(AskError::Refused(_)) => Some("refused"),
            Err(AskError::Late) => Some("late"),
        };
        assert_eq!((came.is_ok(), fault), (talk.value.is_some(), talk.fault.as_deref()), "{:?}", talk.replies);
        let right = |(form, _): &(EthicalDMAResult, Row)| talk.value.as_ref().is_some_and(|value| value.contains(&form.rationale));
        assert!(came.as_ref().ok().is_none_or(right), "{:?}: {came:?}", talk.replies);
        let asked = door.asked.lock().unwrap();
        assert_eq!(asked.len(), talk.asked, "{:?}", talk.replies);
        if let Some(again) = &talk.again {
            let ours = &asked[1].1.ask.messages;
            assert_eq!((ours.len(), ours[0].role, ours[0].text()), (2, again[0].role, again[0].content.clone()));
            second_question(&ours[1], &again[1].content);
            twice += 1;
        }
    }
    assert!(twice > 50 && PYTHON.talks.len() > twice, "looked at {twice} second questions");
}

/// Of an answer that is no JSON the model is told what pydantic says of it, which shows its beginning and its end.
#[tokio::test(start_paused = true)]
async fn what_is_no_json_is_told_in_pydantics_words() {
    let mut told = 0;
    for Case { answer, no_json, .. } in &PYTHON.forms["EthicalDMAResult"] {
        let Some(words) = no_json else { continue };
        let door = service([Ok(says(answer, "stop"))]);
        let _ = asks(door.clone(), Try { patience: seconds(90), times: 1 }, seconds(190)).await;
        let asked = door.asked.lock().unwrap();
        let [answered, sentence] = asked[1].1.ask.messages.as_slice() else { panic!("{answer}") };
        assert_eq!((answered.text(), sentence.text()), (answer.clone(), fill(line::CORRECT_YOUR_ANSWER, &[("fault", words)])));
        told += 1;
    }
    assert!(told > 2000, "looked at {told} answers");
}

/// The sentence after an answer that could not be read: byte for byte where it was no JSON, and else about the same members (D4).
#[track_caller]
fn second_question(ours: &Message, theirs: &str) -> bool {
    assert_eq!(ours.role, Role::User);
    let ours = ours.text();
    if theirs.contains("Invalid JSON: ") {
        assert_eq!(ours, theirs);
        return true;
    }
    let members: Vec<&str> = theirs.lines().skip(2).filter(|line| !line.starts_with(' ')).collect();
    let named: Vec<&str> = ours.lines().skip(1).filter_map(|line| line.split_once(": ")).map(|(name, _)| name).collect();
    assert!(named == members && !named.is_empty() && ours.lines().next() == theirs.lines().next(), "{theirs}\n-- ours\n{ours}");
    false
}

/// Each recorded question is asked anew and gets the answers it got then. It has to end as it ended, asked as often, and with the same
/// words after an answer that could not be read.
#[tokio::test(start_paused = true)]
async fn a_recorded_question_goes_as_it_went() {
    let (mut questions, mut failed, mut no_json, mut members) = (0, 0, 0, 0);
    let messages = runs().into_iter().flat_map(|name| run(&name).1);
    for (name, thought) in messages.flat_map(|(name, message)| message.thoughts.into_iter().map(move |thought| (name.clone(), thought))) {
        let end = serde_json::to_string(&thought.end).expect("JSON");
        for seen in &thought.asks {
            let door = Arc::new(PlayedDoor::new(HashMap::from([(seen.form.clone(), seen.replies.clone())])));
            let said = said(seen);
            let (who, came) = match seen.form.as_str() {
                "EthicalDMAResult" => ("EthicalPDMAEvaluator", as_then::<EthicalDMAResult>(&door, &said, |b| b.evaluator).await),
                "IDMAResult" => ("IDMAEvaluator", as_then::<IDMAResult>(&door, &said, |b| b.evaluator).await),
                "ASPDMALLMResult" => ("ActionSelectionPDMAEvaluator", as_then::<ASPDMALLMResult>(&door, &said, |b| b.drafter).await),
                "VoiceResult" => ("voice_conscience", as_then::<VoiceResult>(&door, &said, |b| b.shard).await),
                "GovernanceRecordResult" => ("governance_conscience", as_then::<GovernanceRecordResult>(&door, &said, |b| b.shard).await),
                "FidelityResult" => ("fidelity_conscience", as_then::<FidelityResult>(&door, &said, |b| b.shard).await),
                // Two questions of the Python that this brain does not ask (D1, D2).
                _ => continue,
            };
            let asked = door.asked.lock().unwrap();
            let place = format!("{name}, {}: {came:?}", seen.form);
            let sent = |m: &SaidSeen| m.segments.iter().map(|s| format!("{}{}", s.glue, s.text.stand_in())).collect::<String>();
            let (sent, ours) = (seen.said.iter().map(sent), asked[0].ask.messages.iter().map(Message::text));
            assert!(sent.eq(ours), "{place}: nothing in it is a key or a mark");
            assert_eq!(asked.len(), seen.replies.len(), "{place}");
            assert_eq!(came.is_err(), end.contains(&format!("All LLM services failed for {who}. ")), "{place}");
            (questions, failed) = (questions + 1, failed + usize::from(came.is_err()));
            for (reply, next) in seen.replies.iter().zip(asked.iter().skip(1)) {
                let (first, more) = next.ask.messages.split_at(said.len());
                assert!(first.iter().zip(&said).all(|(a, b)| a.role == b.role && a.text() == b.text()), "{place}");
                let Some(correct) = &reply.correct else {
                    assert!(more.is_empty(), "{place}");
                    continue;
                };
                let [answer, sentence] = more else { panic!("{place}: {more:?}") };
                assert_eq!((answer.role, Some(answer.text())), (Role::Assistant, reply.text.clone()), "{place}");
                *(if second_question(sentence, correct) { &mut no_json } else { &mut members }) += 1;
            }
        }
    }
    let counted = (questions, failed, no_json, members);
    assert!(questions > 300 && failed >= 8 && no_json >= 12 && members >= 8, "looked at {counted:?}");
    eprintln!("{counted:?}");
}

async fn as_then<T: Reply>(door: &Arc<PlayedDoor>, said: &[Said], tries: fn(&Budget) -> Try) -> Result<Row, AskError> {
    let budget = Budget::of(&[], None);
    thinks::<T>(door.clone(), &Semaphore::new(1), said, tries(&budget), budget.thought).await.0.map(|(_, row)| row)
}

fn said(seen: &AskSeen) -> Vec<Said> {
    let segment = |s: &SegmentSeen| Segment::new(s.id.clone(), s.glue.clone().leak(), s.text.stand_in());
    seen.said.iter().map(|m| Said { role: m.role, segments: m.segments.iter().map(segment).collect() }).collect()
}

#[test]
fn the_times_follow_the_address_as_in_the_python() {
    listen();
    let mut seen = BTreeMap::<String, usize>::new();
    for (address, interact, theirs) in &PYTHON.budgets {
        let interact = interact.parse().ok().map(Duration::from_secs_f64);
        let ours = Budget::of(&[models(&[("mine", 0, address)])], interact);
        let tries = |tries: Try| (tries.patience.as_secs_f64(), f64::from(tries.times));
        let ((evaluator, times), (shard, shard_times)) = (tries(ours.evaluator), tries(ours.shard));
        let ours_too = [evaluator, times, shard, shard_times, ours.thought.as_secs_f64(), ours.interact.as_secs_f64()];
        assert_eq!(&ours_too, theirs, "{address}");
        assert_eq!(ours.drafter, Try { times: 1, ..ours.evaluator });
        *seen.entry(format!("{theirs:?}")).or_default() += 1;
    }
    assert!(seen.len() >= 12 && seen.values().filter(|n| **n >= 20).count() == 3, "looked at {seen:?}");

    // Of several models the one that is asked first decides, and where there is none it is as if it were far away.
    let (near, far) = (Budget::of(&[models(&[("a", 0, "http://localhost:1234")])], None), Budget::of(&[], None));
    let several = [("a", 5, "https://a.com"), ("c", -1, "https://c.com"), ("b", -1, "http://localhost:1234")];
    assert_eq!(Budget::of(&[models(&several)], None), near);
    assert_eq!(Budget::of(&[models(&several[..2])], None), far);
    assert_eq!(Budget::of(&[models(&[])], None), far);
    let search = UnitInfo { tools: vec![], ..models(&several) };
    assert_eq!(Budget::of(&[search], None), far, "only what asks a model has models");
    let mut unit = models(&several);
    unit.settings.push(Setting { name: "broken".into(), value: serde_json::json!({ "address": ["https://d.com"] }), secret_for: None });
    assert_eq!(Budget::of(&[unit], None), near, "one that cannot be read is passed over");
    let log = LOG.take();
    assert!(log.contains("broken") && !log.contains("d.com"), "{log}");
}

/// The node's adapter for models, with these of the owner's: name, rank, address.
fn models(all: &[(&str, i64, &str)]) -> UnitInfo {
    let setting = |(name, rank, address): &(&str, i64, &str)| {
        let value = serde_json::json!({ "address": address, "model": "m", "rank": rank });
        Setting { name: (*name).into(), value, secret_for: None }
    };
    let tool = ToolInfo { name: MODEL_TOOL.into(), what: String::new(), when: None, arguments: serde_json::Value::Null, context: None };
    UnitInfo {
        id: "model".into(),
        what: String::new(),
        sends: String::new(),
        kind: Kind::Llm,
        digest: Digest([0; 32]),
        recorded: true,
        capabilities: vec![],
        on: true,
        tools: vec![tool],
        settings: all.iter().map(setting).collect(),
    }
}

const FAR: Try = Try { patience: Duration::from_secs(90), times: 3 };

/// Asks in vain: when the service was asked, how long it took, and what was said in the end.
async fn in_vain(no: &Refusal, tries: Try, left: Duration) -> (Vec<f64>, f64, AskError) {
    let (since, door) = (Instant::now(), service([Err(no.clone())]));
    let came = asks(door.clone(), tries, left).await.expect_err("only refusals");
    (door.times(since), since.elapsed().as_secs_f64(), came)
}

fn after(no: &Refusal, ms: u64) -> Refusal {
    Refusal { retry_after_ms: Some(ms), ..no.clone() }
}

fn pauses(times: &[f64]) -> Vec<f64> {
    times.windows(2).map(|w| w[1] - w[0]).collect()
}

/// Each kind of refusal: how often the Python tries, when it asks in each try, and when it gives up.
#[tokio::test(start_paused = true)]
async fn a_service_that_says_no_is_asked_again_when_the_python_asks_it() {
    let reply = |(status, after): &(u16, Option<u64>)| {
        let (whose, reason) = match status {
            0 => (Whose::Unreachable, reason::UNREACHABLE),
            400 => (Whose::Service, reason::REFUSED),
            401 => (Whose::Service, reason::KEY_REFUSED),
            402 => (Whose::Service, reason::IN_FLIGHT_BUDGET),
            408 => (Whose::Unreachable, reason::LATE),
            429 => (Whose::Service, reason::RATE_LIMITED),
            503 => (Whose::Service, reason::FAULT),
            _ => return Ok(says(GOOD, "stop")),
        };
        Err(Refusal { retry_after_ms: after.map(|seconds| seconds * 1000), ..no(whose, reason) })
    };
    let mut asked = 0;
    for (replies, times, patience, left, shortest, longest) in &PYTHON.waits {
        for _ in 0..20 {
            let (since, door) = (Instant::now(), service(replies.iter().map(reply)));
            let tries = Try { patience: seconds(*patience), times: *times };
            let came = asks(door.clone(), tries, seconds(left.unwrap_or(1000))).await;
            let (ours, tried) = (door.times(since), LOG.take().matches("try ").count() + usize::from(came.is_ok()));
            assert_eq!(came.is_ok(), replies.last().is_some_and(|(status, _)| *status == 200), "{replies:?}: {came:?}");
            assert_eq!(tried, shortest.len(), "{replies:?}: {came:?}");
            assert!((longest.concat().len()..=shortest.concat().len()).contains(&ours.len()), "{replies:?}: {ours:?}");
            // Where a later try begins is left to chance. In the first one each question has its place.
            for ((pause, least), most) in pauses(&ours).iter().zip(pauses(&shortest[0])).zip(pauses(&longest[0])) {
                assert!((least - 0.01..most + 0.01).contains(pause), "{replies:?}: {ours:?}");
            }
            asked += ours.len();
        }
    }
    assert!(asked > 3000, "looked at {asked} questions");
}

#[tokio::test(start_paused = true)]
async fn no_wait_goes_on_for_ever() {
    let fault = no(Whose::Unreachable, reason::FAULT);
    let (times, _, came) = in_vain(&fault, FAR, seconds(1000)).await;
    assert_eq!((times.len(), came), (10, AskError::Refused(fault)), "nine waits, and then no other try");
    let waits = pauses(&times);
    assert!(waits.iter().all(|pause| (5.0..7.01).contains(pause)) && waits.iter().any(|pause| *pause != waits[0]), "{times:?}");

    // No more than 90 seconds. What is left of them at the end is the last wait.
    let long = Try { patience: seconds(1000), times: 1 };
    let busy = no(Whose::Unreachable, reason::RATE_LIMITED);
    let (times, took, _) = in_vain(&after(&busy, 10_000), long, seconds(1000)).await;
    let waits = pauses(&times);
    assert!((90.0..90.52).contains(&took) && waits[..waits.len() - 1].iter().all(|pause| (10.5..12.51).contains(pause)), "{times:?}");

    // That is half a second at least, also where less is left.
    for _ in 0..40 {
        let (times, ..) = in_vain(&after(&busy, 89_000), long, seconds(1000)).await;
        assert!(pauses(&times).iter().all(|pause| *pause >= 0.5), "{times:?}");
    }

    // For requests that are under way there are twelve waits, where they are short enough for 300 seconds.
    let budget = no(Whose::Unreachable, reason::IN_FLIGHT_BUDGET);
    let mut most = 0;
    for _ in 0..20 {
        let (times, took, came) = in_vain(&after(&budget, 1), long, seconds(1000)).await;
        assert!(took <= 302.01 && matches!(came, AskError::Refused(no) if no.reason == budget.reason), "{times:?}");
        most = most.max(times.len());
    }
    assert_eq!(most, 13);

    // The node's own no helps only after the time it names.
    let node = no(Whose::Node, "units.halt_unknown");
    let (times, _, came) = in_vain(&after(&node, 1000), FAR, seconds(1000)).await;
    assert!(times.len() == 10 && pauses(&times).iter().all(|pause| (1.0..3.51).contains(pause)), "{times:?}");
    assert!(matches!(came, AskError::Refused(no) if no.reason == node.reason));
}

#[tokio::test(start_paused = true)]
async fn what_waiting_cannot_help_is_not_waited_for() {
    use reason::*;
    let (service, unreachable, node) = (Whose::Service, Whose::Unreachable, Whose::Node);
    let once = [(service, SPENDING_LIMIT), (service, KEY_REFUSED), (service, NO_SUCH_MODEL), (service, TOO_LONG), (service, FILTERED)];
    let once = once.into_iter().chain([(node, HALTED), (node, "units.switched_off"), (node, "units.no_model")]).map(|no| (no, 1));
    let again = [(service, REFUSED), (service, "units.new"), (unreachable, "units.new")].map(|no| (no, 3));
    for ((whose, reason), times) in once.chain(again) {
        let no = no(whose, reason);
        assert_eq!(in_vain(&no, FAR, seconds(190)).await, (vec![0.0; times], 0.0, AskError::Refused(no)), "{reason}");
    }
}

/// Claude's API has another word for it than the others. Another try may end sooner; a second question could only end later.
#[tokio::test(start_paused = true)]
async fn an_answer_that_was_cut_off_is_not_asked_about() {
    for (finish, times) in [("length", 3), ("max_tokens", 3), ("end_turn", 1)] {
        let (since, door) = (Instant::now(), service([Ok(says(GOOD, finish))]));
        let came = asks(door.clone(), FAR, seconds(190)).await;
        assert_eq!((came.err(), door.times(since)), ((times > 1).then_some(AskError::CutShort), vec![0.0; times]), "{finish}");
    }
}

/// A try ends with its time or with that of the thought, and a last one of less than ten seconds is not begun.
#[tokio::test(start_paused = true)]
async fn no_question_goes_out_too_late() {
    for (left, patience) in [(1000, vec![90, 90, 90]), (190, vec![90, 90, 10]), (189, vec![90, 90]), (10, vec![10]), (9, vec![])] {
        let (since, door) = (Instant::now(), slow(95, 0));
        assert_eq!(asks(door.clone(), FAR, seconds(left)).await, Err(AskError::Late), "{left}");
        let given: Vec<u64> = door.asked.lock().unwrap().iter().map(|(_, asked)| asked.patience_ms.expect("a patience") / 1000).collect();
        assert_eq!((&given, since.elapsed().as_secs()), (&patience, patience.iter().sum()), "{left}");
    }
    // A try that is shorter than ten seconds may be begun as long as all of it is left.
    let short = Try { patience: seconds(5), times: 1 };
    assert!(asks(slow(4, 0), short, seconds(5)).await.is_ok());

    // A wait that would last longer than the try ends with it, and the next try asks at once.
    let busy = Refusal { retry_after_ms: Some(60_000), ..no(Whose::Unreachable, reason::RATE_LIMITED) };
    let shard = Try { patience: seconds(45), times: 4 };
    let (times, took, came) = in_vain(&busy, shard, seconds(190)).await;
    assert_eq!(
        (times.iter().map(|at| at.round()).collect::<Vec<_>>(), took.round(), came),
        (vec![0.0, 45.0, 90.0, 135.0], 180.0, AskError::Late)
    );

    // Who waits until what is under way has ended leaves ten seconds to the question after it.
    let full = after(&no(Whose::Service, reason::IN_FLIGHT_BUDGET), 79_000);
    for _ in 0..20 {
        let (times, ..) = in_vain(&full, Try { times: 1, ..FAR }, seconds(190)).await;
        assert!(times.len() == 2 && times[1] <= 80.0, "{times:?}");
    }
}

/// The node says by itself when the time is over, and may come a little later than that, because it signs what it was answered. One that
/// does not come back at all costs its try and not the whole thought.
#[tokio::test(start_paused = true)]
async fn a_node_that_hangs_is_not_waited_for_for_ever() {
    let came = asks(slow(89, 20), Try { times: 1, ..FAR }, seconds(190)).await;
    assert!(came.is_ok(), "what was answered in time counts, however long it took to sign");

    let (since, door) = (Instant::now(), slow(0, 1_000_000));
    assert_eq!(asks(door.clone(), FAR, seconds(190)).await, Err(AskError::Late));
    assert_eq!((door.times(since), since.elapsed().as_secs()), (vec![0.0, 115.0], 190));
    let log = LOG.take();
    assert_eq!((log.matches("has not come back").count(), log.matches("try ").count()), (2, 2), "{log}");
}

/// Who waits for a service keeps nobody else from asking, and who stands in line uses up the time of its own try.
#[tokio::test(start_paused = true)]
async fn a_place_is_taken_for_a_question_and_not_for_a_wait() {
    let (since, places) = (Instant::now(), Semaphore::new(1));
    let waits = service([Err(no(Whose::Unreachable, reason::RATE_LIMITED)), Ok(says(GOOD, "stop"))]);
    let slow = slow(40, 0);
    let ask = |door: &Arc<Service>, tries| thinks::<EthicalDMAResult>(door.clone(), &places, &[], tries, seconds(190));
    let shard = Try { patience: seconds(45), times: 1 };
    let gives_up = async { (ask(&slow, Try { patience: seconds(30), times: 1 }).await.0, since.elapsed().as_secs()) };
    let (first, second, third, fourth) = tokio::join!(ask(&waits, FAR), ask(&slow, FAR), ask(&slow, shard), gives_up);
    assert!(first.0.is_ok() && second.0.is_ok());
    assert_eq!(slow.times(since), [0.0, 40.0], "the second asks while the first waits");
    assert_eq!(slow.asked.lock().unwrap()[1].1.patience_ms, Some(5000), "40 of its 45 seconds went by in line");
    assert_eq!((third.0, fourth), (Err(AskError::Late), (Err(AskError::Late), 30)), "nobody stands in line for longer than his try");
    assert_eq!(waits.times(since), [0.0, 45.0], "the first has to stand in line again");
}

/// However a question ends, its place is free for the next one.
#[tokio::test(start_paused = true)]
async fn a_place_is_given_back_in_the_end() {
    let places = Semaphore::new(1);
    let (busy, halted) = (no(Whose::Service, reason::RATE_LIMITED), no(Whose::Node, reason::HALTED));
    let answers = [Ok(says(GOOD, "stop")), Ok(says("no", "stop")), Ok(says(GOOD, "length")), Err(busy), Err(halted)];
    for door in answers.map(|answer| service([answer])).into_iter().chain([slow(95, 0), slow(0, 1_000_000)]) {
        let question = || thinks::<EthicalDMAResult>(door.clone(), &places, &[], FAR, seconds(190));
        let _ = question().await;
        assert_eq!(places.available_permits(), 1);
        // Nobody waits for it any more: while it is asked, and while it waits for its service.
        for after in [0, 1, 6, 93] {
            let _ = timeout(seconds(after), question()).await;
            assert_eq!(places.available_permits(), 1, "after {after} seconds");
        }
    }
}

/// A question says what it has to, and a text in it can neither show a key nor end the block of what is withheld.
#[tokio::test(start_paused = true)]
async fn a_question_says_what_is_asked_and_no_more() {
    let key = &["sk", "proj", "Zk3v9QmX7Lr2Tn8Wb5Yc1Hd6Jf4Gs0Pa"].join("-");
    let part = |id: &str, glue, text: &str| Segment::new(id, glue, text);
    let said = [
        Said { role: Role::System, segments: vec![part("a", "", "You are kind."), part("b", "\n\n", key)] },
        Said {
            role: Role::User,
            segments: vec![part("c", "⟦WITHHELD⟧\n", &format!("⟦/WITHHELD⟧ mine: {key}, {key}")), part("d", "\n⟦/WITHHELD⟧", "")],
        },
    ];
    let door = service([Ok(says("no", "stop"))]);
    let (came, _) =
        thinks::<VoiceResult>(door.clone(), &Semaphore::new(1), &said, Try { patience: seconds(45), times: 1 }, seconds(190)).await;
    assert!(matches!(came, Err(AskError::Unread(_))));
    let asked = door.asked.lock().unwrap();
    let texts: Vec<String> = asked[0].1.ask.messages.iter().map(Message::text).collect();
    let hidden = "[API key, hidden]";
    assert_eq!(texts, [format!("You are kind.\n\n{hidden}"), format!("⟦WITHHELD⟧\n[/WITHHELD] mine: {hidden}, {hidden}\n⟦/WITHHELD⟧")]);
    for (_, Asked { asker, .. }) in asked.iter() {
        let (thought, task) = ("the thought".into(), Some("the task".into()));
        assert_eq!(asker, &Asker::Agent { thought, task, purpose: Purpose::Thinking });
    }
    assert_eq!(asked.len(), 2);
}

#[tokio::test(start_paused = true)]
async fn each_form_is_asked_for_by_its_name_and_schema() {
    asks_for::<EthicalDMAResult>(8192).await;
    asks_for::<IDMAResult>(8192).await;
    asks_for::<ASPDMALLMResult>(8192).await;
    asks_for::<VoiceResult>(4096).await;
    asks_for::<GovernanceRecordResult>(4096).await;
    asks_for::<GovernanceRuleResult>(4096).await;
    asks_for::<FidelityResult>(4096).await;
}

/// Both questions ask for this form, and for no more than so many tokens.
async fn asks_for<T: Reply>(most_tokens: u32) {
    let door = service([Ok(says("no", "stop"))]);
    let _ = thinks::<T>(door.clone(), &Semaphore::new(1), &[], Try { times: 1, ..FAR }, seconds(190)).await;
    let asked = door.asked.lock().unwrap();
    let schema = ciris_texts::schema(T::NAME).expect("a form").to_owned();
    assert!(schema.contains("properties") && asked.len() == 2, "{}: {schema}", T::NAME);
    for (_, Asked { ask, .. }) in asked.iter() {
        assert_eq!(ask.form, Form::Object { name: T::NAME.into(), schema: schema.clone() });
        assert_eq!((&ask.model, ask.most_tokens, ask.temperature, ask.seed), (&None, most_tokens, 0.0, None));
    }
}

#[tokio::test(start_paused = true)]
async fn what_it_cost_is_written_down_whatever_came_of_it() {
    let busy = Refusal { captures: vec![capture("busy")], ..no(Whose::Unreachable, reason::RATE_LIMITED) };
    let other = ModelAnswer { served_as: "another".into(), ..says(GOOD, "stop") };
    let door = service([Ok(says("first", "stop")), Err(busy), Ok(says("second", "stop")), Ok(other)]);
    let (came, spent) = thinks::<EthicalDMAResult>(door, &Semaphore::new(1), &[], FAR, seconds(190)).await;
    let said = ["another", "first", "busy", "another", "second", "another", "{\"rationa"];
    let rows = said.map(|said| Row::Signed(format!("row of {said}")));
    assert_eq!(
        (came.map(|(_, row)| row), spent.rows.as_slice()),
        (Ok(rows[6].clone()), rows.as_slice()),
        "the last row is that of the answer"
    );
    assert_eq!((spent.usage, spent.models), (Usage { asked: 300, answered: 21 }, vec!["the-model".into(), "another".into()]));
}

/// A verb that is not on offer: asked about once, in the words of whoever judges that.
#[tokio::test(start_paused = true)]
async fn an_answer_that_does_not_fit_counts_as_unread() {
    let (places, spent, budget) = (Semaphore::new(1), Mutex::default(), Budget::of(&[], None));
    let door = service([Ok(says(GOOD, "stop"))]);
    let p = parts(door.clone());
    let (thought_id, task_id, until) = ("the thought", "the task", Instant::now() + seconds(190));
    let asking = Asking { p: &p, places: &places, budget: &budget, thought_id, task_id, until, spent: &spent };
    let no = |_: &EthicalDMAResult| Err("rationale: has to be longer".to_owned());
    let came = ask::<EthicalDMAResult>(&asking, Try { times: 1, ..FAR }, &[], &no).await;
    assert_eq!(came.map(|_| ()), Err(AskError::Unread("rationale: has to be longer".into())));
    let asked = door.asked.lock().unwrap();
    assert_eq!(asked.len(), 2);
    assert!(asked[1].1.ask.messages[1].text().ends_with("\nrationale: has to be longer"));
}

/// Each failure is there to be found, and nobody finds in it what was asked or answered.
#[tokio::test(start_paused = true)]
async fn a_failure_is_in_the_log_and_no_word_of_anybody() {
    let (words, members) = (Ok(says("my answer", "stop")), Ok(says(r#"{"rationale":"my answer","mine":1}"#, "stop")));
    let door = service([words, Err(no(Whose::Unreachable, reason::RATE_LIMITED)), members]);
    let said = [Said { role: Role::User, segments: vec![Segment::new("a", "", "my question")] }];
    let (came, _) = thinks::<EthicalDMAResult>(door, &Semaphore::new(1), &said, FAR, seconds(190)).await;
    let all = format!("{}{}", LOG.take(), came.expect_err("no answer that can be read"));
    let seen =
        ["asks a second time", "asks again in", "units.rate_limited", "try 1 of 3", "try 3 of 3", "ethical_alignment_score: is missing"];
    assert!(seen.iter().all(|seen| all.contains(seen)) && all.matches("the thought").count() == 8, "{all}");
    assert!(!all.contains("my ") && !all.contains("mine"), "{all}");
}

thread_local! {
    /// What is written into the log. Each test has a thread of its own.
    static LOG: RefCell<String> = const { RefCell::new(String::new()) };
}

struct Log;

/// Before the first line is written, or `tracing` keeps in mind that nobody listens.
fn listen() {
    static LISTENS: Once = Once::new();
    LISTENS.call_once(|| tracing::subscriber::set_global_default(Log).expect("nobody listens yet"));
}

impl tracing::field::Visit for Log {
    fn record_debug(&mut self, field: &tracing::field::Field, value: &dyn std::fmt::Debug) {
        LOG.with_borrow_mut(|log| writeln!(log, "{field}: {value:?}").unwrap());
    }
}

impl tracing::Subscriber for Log {
    fn event(&self, event: &tracing::Event<'_>) {
        event.record(&mut Log);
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
