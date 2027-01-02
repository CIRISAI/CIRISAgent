//! The measure itself: that the recordings are all there and can be read, and that the comparison with them notices what it has to notice.

use std::panic::{AssertUnwindSafe, catch_unwind};

use ciris_brain::ask::{Said, Segment};
use ciris_brain::testing::{AskSeen, Message, Start, blocks_of, but, differences, run, runs, same, store_rules};
use ciris_brain::testing::{MemoryStore, PlayedDoor, Seen};
use ciris_brain::types::{Blocks, TaskStatus, ThoughtStatus};
use ciris_units::{Asker, Door, Form, Message as Line, ModelAsk, Purpose, Role};

/// The name of a run, its start, its messages.
type Run = (String, Start, Vec<(String, Message)>);

fn all() -> Vec<Run> {
    let all: Vec<_> =
        runs().into_iter().map(|name| (name.clone(), run(&name))).map(|(name, (start, messages))| (name, start, messages)).collect();
    assert!(all.len() >= 4, "only {} runs", all.len());
    all
}

/// A recorded question as if it were ours.
fn ours(theirs: &AskSeen) -> Vec<Said> {
    let segment =
        |s: &ciris_brain::testing::SegmentSeen| Segment::new(s.id.clone(), Box::leak(s.glue.clone().into_boxed_str()), s.text.stand_in());
    theirs.said.iter().map(|m| Said { role: m.role, segments: m.segments.iter().map(segment).collect() }).collect()
}

#[test]
fn every_recording_can_be_read_and_gives_a_scene() {
    let (mut thoughts, mut asks) = (0, std::collections::BTreeMap::<String, usize>::new());
    for (name, start, messages) in all() {
        assert!(!messages.is_empty(), "{name}");
        for (n, (message_name, m)) in messages.iter().enumerate() {
            assert!(!m.thoughts.is_empty(), "{name}/{message_name}");
            assert!(!matches!(m.task.status, TaskStatus::Pending | TaskStatus::Active), "{name}/{message_name} ended");
            for i in 0..m.thoughts.len() {
                let scene = m.scene(i, &start);
                assert_eq!((scene.task.status, scene.thought.status), (TaskStatus::Active, ThoughtStatus::Processing));
                assert_eq!(scene.others.len(), i, "{name}/{message_name}: thoughts before the {i}th");
                assert!(scene.others.iter().all(|t| t.end.is_some()), "{name}/{message_name}: a thought before has an end");
                assert_eq!(scene.task.context.correlation_id, m.task.context.correlation_id);
                thoughts += 1;
                for ask in &m.thoughts[i].asks {
                    *asks.entry(ask.form.clone()).or_default() += 1;
                }
            }
            assert!(n < 99, "the files are in order of their two digits");
        }
    }
    assert!(thoughts >= 80, "{thoughts} thoughts");
    for (form, least) in [
        ("EthicalDMAResult", 80),
        ("IDMAResult", 80),
        ("ASPDMALLMResult", 84),
        ("VoiceResult", 39),
        ("GovernanceRecordResult", 39),
        ("FidelityResult", 39),
    ] {
        let got = asks.get(form).copied().unwrap_or_default();
        assert!(got >= least, "{got} questions for {form}, there were {least}");
    }
}

/// A block that a prompt of a thought has is found in it; only the shards' blocks are missing where no shard was asked.
#[test]
fn the_blocks_are_found_in_the_recorded_prompts() {
    for (name, _, messages) in all() {
        for (message_name, m) in &messages {
            for (n, thought) in m.thoughts.iter().enumerate() {
                let Blocks {
                    guide,
                    crisis,
                    prohibitions,
                    identity,
                    approval,
                    snapshot,
                    people,
                    sender,
                    sender_name,
                    sender_end,
                    task,
                    request,
                    progress,
                    record,
                    received,
                } = blocks_of(thought);
                let (drafted, judged) = (thought.asks_for("ASPDMALLMResult").count() > 0, thought.asks_for("FidelityResult").count() > 0);
                let first =
                    [guide, crisis, prohibitions, identity, approval, snapshot, people, sender, sender_end, task, progress, record.clone()];
                for (here, block) in
                    first.iter().map(|b| (true, b)).chain([(drafted, &sender_name), (judged, &request), (judged, &received)])
                {
                    assert_eq!(here, !block.starts_with("⟨not recorded"), "{name}/{message_name} thought {n}: {block}");
                    assert!(!block.is_empty(), "{name}/{message_name} thought {n}");
                }
                assert!(
                    !judged || !received.contains(&record),
                    "{name}/{message_name} thought {n}: the record is a block of its own\n{received}"
                );
            }
        }
    }
}

#[test]
fn a_question_is_the_same_as_itself_and_as_nothing_else() {
    let asks: Vec<AskSeen> = all().into_iter().flat_map(|r| r.2).flat_map(|m| m.1.thoughts).flat_map(|t| t.asks).collect();
    for ask in &asks {
        same(&ours(ask), ask);
    }
    let whole = asks.iter().find(|a| a.form == "ASPDMALLMResult").expect("a draft");
    let fails = |change: &dyn Fn(&mut Vec<Said>)| {
        let mut ours = ours(whole);
        change(&mut ours);
        catch_unwind(AssertUnwindSafe(|| same(&ours, whole))).expect_err("a change nobody noticed");
    };
    let of_kind = |print: bool| {
        let at = |(m, s): (usize, &ciris_brain::testing::SaidSeen)| {
            s.segments.iter().position(|s| matches!(s.text, Seen::Print { .. }) == print).map(|i| (m, i))
        };
        whole.said.iter().enumerate().find_map(at)
    };
    // There is none kept short where the tests read whole texts.
    let parts: Vec<_> = [of_kind(false), of_kind(true)].into_iter().flatten().collect();
    assert!(!parts.is_empty());
    std::panic::set_hook(Box::new(|_| ()));
    for (m, i) in parts {
        fails(&|o| o[m].segments[i].text.push(' '));
        fails(&|o| o[m].segments[i].text.clear());
        fails(&|o| o[m].segments[i].glue = "\n \n");
        fails(&|o| o[m].segments[i].id.push('x'));
        fails(&|o| drop(o[m].segments.remove(i)));
        fails(&|o| {
            let again = o[m].segments[i].clone();
            o[m].segments.push(again);
        });
    }
    fails(&|o| o[0].role = Role::User);
    fails(&|o| {
        // The same parts in the same order, cut into messages elsewhere.
        let last = o[0].segments.pop().expect("a part");
        o[1].segments.insert(0, last);
    });
    fails(&|o| o.swap(0, 1));
    fails(&|o| drop(o.pop()));
    fails(&Vec::clear);
    let _ = std::panic::take_hook();
}

#[test]
fn a_difference_says_where_why_and_until_when() {
    let all = differences();
    assert!(!all.is_empty());
    for (id, d) in all {
        assert!(id.starts_with('D') && id[1..].parse::<u32>().is_ok(), "{id}");
        assert!(!d.r#where.is_empty() && !d.why.is_empty() && !d.until.is_empty(), "{id}");
        assert_eq!(d.python.is_some(), d.ours.is_some(), "{id}: both texts or none");
        if let Some(pattern) = d.python {
            regex::Regex::new(&pattern).unwrap_or_else(|e| panic!("{id}: {e}"));
        }
    }
}

/// Each difference that changes a text changes it in the recordings, so none of them is a mere claim, and a part it changes is there in full.
#[test]
fn a_known_difference_is_one() {
    let (_, messages) = run("words");
    let of = |name: &str| &messages.iter().find(|m| m.0 == name).expect("the message").1;
    for (_, m) in &messages {
        for thought in &m.thoughts {
            let ours = but("D3", &blocks_of(thought).snapshot);
            assert!(!ours.ends_with("===") && ours.lines().filter(|l| l.starts_with("===")).count() == 1, "{ours}");
            for ask in &thought.asks {
                for part in ask.said.iter().flat_map(|s| &s.segments).filter(|s| s.id.contains("system_snapshot")) {
                    assert!(matches!(part.text, Seen::Text { .. }), "{}: a hash cannot be changed", part.id);
                }
            }
        }
    }
    let (fence, keys) = (of("fence"), of("keys"));
    let people = but("D10", &blocks_of(&fence.thoughts[0]).people);
    assert!(people.contains("  - User 'User_wa-") && people.matches("  - User '").count() == 1, "{people}");
    assert!(but("D12", &keys.task.description).contains("my key is [API key, hidden] and"));
    assert!(but("D12", &keys.thoughts[0].thought.content).contains("my key is [API key, hidden] and"));
    assert!(but("D13", &keys.chat[0].text).contains("my key is [API key, hidden] and"));
    let tools = keys.thoughts[0].asks_for("IDMAResult").next().expect("a reading");
    let tools = tools.said.iter().flat_map(|s| &s.segments).find(|s| s.id == "instr:granted_tools").expect("the line");
    assert_eq!(but("D14", &tools.text.stand_in()).trim(), "Tools this task may call: none");
}

#[tokio::test]
async fn the_store_in_memory_keeps_the_rules() {
    store_rules(&MemoryStore::new()).await;
}

/// The n-th question for a form gets its n-th recorded answer, an error as the node would tell it, and after the last nothing is made up.
#[tokio::test]
async fn a_played_door_answers_as_recorded() {
    let (_, messages) = run("broken");
    let message = &messages.iter().find(|(name, _)| name == "pdma_busy_twice").expect("the message").1;
    let door = PlayedDoor::new(message.replies());
    let ask = |form: &str| ModelAsk {
        model: None,
        messages: vec![Line::new(Role::User, "?")],
        form: Form::Object { name: form.into(), schema: "{}".into() },
        most_tokens: 10,
        temperature: 0.0,
        seed: None,
    };
    let asker = || Asker::Agent { thought: "t".into(), task: None, purpose: Purpose::Thinking };
    for status in ["HTTP 503", "HTTP 503"] {
        let refused = door.model(&ask("EthicalDMAResult"), asker(), 1000).await.expect_err("busy");
        assert_eq!(refused.detail.as_deref(), Some(status));
    }
    let (answer, captures) = door.model(&ask("EthicalDMAResult"), asker(), 1000).await.expect("an answer");
    assert!(answer.text.contains("rationale"), "{}", answer.text);
    assert_eq!(captures.len(), 1);
    door.model(&ask("IDMAResult"), asker(), 1000).await.expect("another form has its own answers");
    let left = message.replies()["EthicalDMAResult"].len() - 3;
    for _ in 0..left {
        door.model(&ask("EthicalDMAResult"), asker(), 1000).await.expect("an answer");
    }
    let over = door.model(&ask("EthicalDMAResult"), asker(), 1000).await.expect_err("nothing is left");
    assert_eq!(over.reason, "played.no_more");
    assert_eq!(door.forms().len(), 5 + left);
}
