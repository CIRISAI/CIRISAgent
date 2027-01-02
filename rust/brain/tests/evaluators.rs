//! The three questions before an act are the Python's, part by part: as it was recorded asking them, and for what no recording has, as it
//! asks them when it is given the same facts here and now (`tools/evaluators.py`; `CIRIS_PYTHON` says which Python to start).

use std::collections::BTreeMap;
use std::io::Write;
use std::path::Path;
use std::process::{Command, Stdio};

use ciris_brain::ask::{Prompted, Reply};
use ciris_brain::drafter::drafter;
use ciris_brain::idma::idma;
use ciris_brain::pdma::pdma;
use ciris_brain::results::{EthicalDMAResult, IDMAResult};
use ciris_brain::testing::{AskSeen, Seen, ThoughtSeen, blocks_of, but, run, runs, same};
use ciris_brain::types::{Blocks, NoText, ObjectionType, Scene, Sender, SignedRule, ThoughtType, Verb, Veto};
use ciris_texts::{Lang, line};
use ciris_units::Role;
use serde::Serialize;

/// A thought, with all that its three questions are made of.
#[derive(Clone, Serialize)]
struct Case {
    /// The run, the message and the thought; or what is special about it.
    #[serde(skip)]
    of: String,
    #[serde(skip)]
    seen: ThoughtSeen,
    scene: Scene,
    /// The acts the Python is to offer.
    offered: Vec<Verb>,
    /// The two forms the drafter is shown, as they were filled in.
    weighed: String,
    read: String,
    /// What the conscience said against the last draft.
    again: Option<String>,
    /// What the Python is to find in its store: the last act of the task, and the record of what ran.
    last: String,
    record: String,
    /// How it begins to say why nobody is asked for a draft. Empty where somebody is.
    #[serde(skip)]
    refused: String,
}

/// Every thought of every recording.
fn recorded() -> Vec<Case> {
    let mut cases = vec![];
    for name in runs() {
        let (start, messages) = run(&name);
        for (message, m) in messages {
            for (n, seen) in m.thoughts.iter().enumerate() {
                let blocks = blocks_of(seen);
                let last = blocks.progress.strip_prefix(line::FOLLOW_UP_MARKER).and_then(|t| t.strip_prefix(": ")?.strip_suffix('.'));
                cases.push(Case {
                    of: format!("{name}/{message} {n}"),
                    seen: seen.clone(),
                    scene: m.scene(n, &start),
                    offered: start.identity.permitted_actions.clone(),
                    weighed: answer(seen, EthicalDMAResult::NAME),
                    read: answer(seen, IDMAResult::NAME),
                    again: None,
                    last: last.unwrap_or_default().to_owned(),
                    record: blocks.record,
                    refused: String::new(),
                });
            }
        }
    }
    cases
}

/// What the model filled in at last. Some recorded answers have words or a fence around the form, and some questions never got one.
fn answer(seen: &ThoughtSeen, form: &str) -> String {
    let text = seen.asks_for(form).last().and_then(|a| a.replies.last()).and_then(|r| r.text.as_deref()).unwrap_or_default();
    text.find('{').map_or(String::new(), |from| text[from..=text.rfind('}').unwrap_or(from)].to_owned())
}

fn draft(c: &Case, blocks: &Blocks) -> Prompted {
    let (weighed, read) = (EthicalDMAResult::read(&c.weighed, false).expect("a form"), IDMAResult::read(&c.read, false).expect("a form"));
    drafter(&c.scene, blocks, &weighed, &read, c.again.as_deref())
}

#[test]
fn what_it_weighs_is_asked_as_recorded() {
    let mut looked = 0;
    for c in recorded() {
        println!("{}", c.of);
        for ask in c.seen.asks_for("EthicalDMAResult") {
            same(&pdma(&c.scene, &blocks_of(&c.seen)).expect("a question"), ask);
            looked += 1;
        }
    }
    assert!(looked >= 80, "{looked} questions");
}

#[test]
fn what_the_rules_say_is_asked_as_recorded() {
    let mut looked = 0;
    for c in recorded() {
        println!("{}", c.of);
        for ask in c.seen.asks_for("IDMAResult") {
            same(&idma(&c.scene, &blocks_of(&c.seen)).expect("a question"), ask);
            looked += 1;
        }
    }
    assert!(looked >= 80, "{looked} questions");
}

/// Each kind of it has to be there: when nothing has run, after a ponder, with the vetoes of the task, after an objection, and the one that
/// was asked again because the act in the answer is not on offer.
#[test]
fn a_draft_is_asked_for_as_recorded() {
    let mut looked = BTreeMap::<&str, usize>::new();
    for mut c in recorded() {
        println!("{}", c.of);
        let blocks = blocks_of(&c.seen);
        for (n, ask) in c.seen.clone().asks_for("ASPDMALLMResult").enumerate() {
            let objection = ask.said.iter().flat_map(|m| &m.segments).find(|s| s.id == "conscience_feedback");
            let objection = objection.map(|s| s.text.stand_in().trim_matches('\n').to_owned());
            // In the first draft of a thought it is what the scene has: the vetoes of the task.
            c.again = objection.clone().filter(|_| n > 0);
            same(&draft(&c, &blocks).expect("a question"), ask);
            let kinds = [
                ("all", true),
                ("nothing has run", c.last.is_empty()),
                ("after a ponder", c.last.starts_with("PONDER")),
                ("the vetoes of the task", n == 0 && objection.is_some()),
                ("after an objection", n > 0 && objection.is_some()),
                ("asked again", ask.replies.len() > 1),
                ("in Amharic", c.scene.lang.code() == "am"),
            ];
            for (kind, _) in kinds.iter().filter(|k| k.1) {
                *looked.entry(kind).or_default() += 1;
            }
        }
    }
    let least = [
        ("all", 84),
        ("nothing has run", 41),
        ("after a ponder", 14),
        ("the vetoes of the task", 7),
        ("after an objection", 6),
        ("asked again", 8),
        ("in Amharic", 9),
    ];
    assert!(least.iter().all(|(kind, n)| looked.get(kind).is_some_and(|seen| seen >= n)), "{looked:?}");
}

/// The recorded agent had fourteen tools. This brain has none, and says so. The words of [`but`] are the English ones; how it is said in
/// the other languages is asked of the Python, in the test below.
#[test]
fn without_tools_the_line_says_so() {
    let mut looked = 0;
    for mut c in recorded().into_iter().filter(|c| c.scene.lang == Lang::EN) {
        println!("{}", c.of);
        c.scene.tools.clear();
        for ask in c.seen.asks_for("IDMAResult") {
            let mut ask = ask.clone();
            let line = ask.said.iter_mut().flat_map(|m| &mut m.segments).find(|s| s.id == "instr:granted_tools").expect("the line");
            line.text = Seen::Text(but("D14", &line.text.stand_in()));
            same(&idma(&c.scene, &blocks_of(&c.seen)).expect("a question"), &ask);
            looked += 1;
        }
    }
    assert!(looked >= 72, "{looked} questions");
}

/// What no recording has: each time the first thought of a recorded task, or the one after an answer, with something changed.
fn unrecorded() -> Vec<Case> {
    let recorded = recorded();
    let of = |name: &str| recorded.iter().find(|c| c.of == name).expect("a recorded thought").clone();
    let (first, later) = (of("first/speak_hello 0"), of("first/speak_hello 1"));
    let mut cases = vec![];
    let mut add = |of: &str, from: &Case, change: &dyn Fn(&mut Case)| {
        let mut case = Case { of: of.to_owned(), ..from.clone() };
        change(&mut case);
        cases.push(case);
    };
    let veto = |n: usize| {
        use ObjectionType::{Evidence, Justification, Substantive, Unavailable};
        Veto {
            veto_id: format!("veto {n}"),
            thought_id: None,
            conscience: ["voice", "governance", "fidelity"][n % 3].to_owned(),
            objection_type: [Evidence, Justification, Substantive, Unavailable][n % 4],
            // A model wrote it, so a name in braces is no slot in it. A long one is cut, by characters and not by bytes.
            reason: ["because of {status}".to_owned(), String::new(), "ነገር ".repeat(99)][n % 3].clone(),
            action_fingerprint: format!("sha256:{n}"),
            equivalence_key: String::new(),
            action_summary: if n % 5 == 4 { String::new() } else { format!("speak: '{{reason}} {n}'") },
            held_evidence_ids: vec![],
            banned: n.is_multiple_of(2),
            discharged_by: None,
            call_ids: vec![],
        }
    };

    for lang in Lang::all() {
        add(&format!("in {lang}"), &later, &|c| {
            c.scene.lang = lang;
            c.scene.agent.action_selection_pdma_overrides.clear();
            c.scene.tools.clear();
            c.scene.task.context.vetoes = vec![veto(0), veto(1)];
        });
    }

    let templates = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../ciris_engine/ciris_templates");
    for file in std::fs::read_dir(templates).expect("the templates") {
        let name = file.expect("a template").path().file_stem().expect("a name").to_string_lossy().into_owned();
        let template: serde_json::Value = serde_json::from_str(ciris_texts::template(&name).expect("a template")).expect("JSON");
        let own = |step: &str| -> BTreeMap<String, String> {
            let all = template[step].as_object().into_iter().flatten();
            all.filter_map(|(name, text)| Some((name.clone(), text.as_str()?.to_owned()))).collect()
        };
        for lang in [Lang::EN, Lang::of("de").expect("German")] {
            add(&format!("the template {name} in {lang}"), &later, &|c| {
                c.scene.lang = lang;
                c.scene.agent.pdma_overrides = own("pdma_overrides");
                c.scene.agent.action_selection_pdma_overrides = own("action_selection_pdma_overrides");
            });
        }
    }
    let texts = [
        "system_prompt",
        "user_prompt_template",
        "system_header",
        "decision_format",
        "closing_reminder",
        "ambiguity_guidance",
        "ambiguity_alignment_example",
        "tool_selection_guidance",
        "action_params_speak_ambiguity_guidance",
        "action_params_ponder_guidance",
        "action_params_observe_guidance",
        "reasoning_ambiguity_guidance",
        // No template replaces these.
        "system_guidance_header",
        "stage_contract",
        "pipeline_position",
        "context_integration",
        "action_parameter_schemas",
        "action_params_defer_guidance",
        "final_ponder_advisory",
    ];
    for (of, text) in [("nothing", ""), ("blank lines", "\n \n"), ("blank lines around it", "\n\n  Words with {{braces}}. \n\n")] {
        // The first is taken in the place of `system_header`.
        for (names, which) in [(&texts[..], "every text"), (&texts[1..], "every text but system_prompt")] {
            add(&format!("a template that has {of} for {which}"), &later, &|c| {
                let own: BTreeMap<_, _> = names.iter().map(|name| ((*name).to_owned(), text.to_owned())).collect();
                (c.scene.agent.pdma_overrides, c.scene.agent.action_selection_pdma_overrides) = (own.clone(), own);
            });
        }
    }
    for name in texts {
        add(&format!("a template that has nothing for its {name}"), &later, &|c| {
            let own = BTreeMap::from([(name.to_owned(), String::new())]);
            (c.scene.agent.pdma_overrides, c.scene.agent.action_selection_pdma_overrides) = (own.clone(), own);
        });
    }
    add("a template that has the same place more than once", &later, &|c| {
        let own = |text: &str| BTreeMap::from([("user_prompt_template".to_owned(), text.to_owned())]);
        c.scene.agent.pdma_overrides = own("{original_thought_content}{thought_content}, {thought_content}: {full_context_str}");
        let text = "{thought_content}{thought_content}, {thought_content}: {available_actions}, {available_actions}";
        c.scene.agent.action_selection_pdma_overrides = own(text);
    });

    // No blanks stand at the end of the question, wherever they come from.
    for (of, text) in [
        ("a place that stays empty", "As it is. {final_ponder_advisory}\n"),
        ("a text of blanks", "As it is.{action_parameters_ponder_guidance}"),
        ("blanks after a part of its own", "As it is. {ethical_summary} \n"),
    ] {
        add(&format!("a template whose last text ends with {of}"), &later, &|c| {
            let own = [("tool_selection_guidance", text), ("action_params_ponder_guidance", " \n ")];
            c.scene.agent.action_selection_pdma_overrides = own.map(|(name, text)| (name.to_owned(), text.to_owned())).into();
        });
    }
    let five = [Verb::Speak, Verb::Reject, Verb::Ponder, Verb::Defer, Verb::TaskComplete];
    add("every act is permitted, and five are offered", &first, &|c| {
        use Verb::{Defer, Forget, Memorize, Observe, Ponder, Recall, Reject, Speak, TaskComplete, Tool};
        c.scene.verbs = vec![Observe, Speak, Tool, Reject, Ponder, Defer, Memorize, Recall, Forget, TaskComplete];
        c.offered = five.to_vec();
    });
    for (n, one) in five.into_iter().enumerate() {
        let others = || five.into_iter().cycle().skip(n + 1).take(4);
        for (of, verbs) in
            [("alone is permitted", vec![one]), ("is not permitted, and the others stand in another order", others().collect())]
        {
            add(&format!("{one:?} {of}"), &first, &|c| (c.scene.verbs, c.offered) = (verbs.clone(), verbs.clone()));
        }
    }

    add("ten notes of a ponder", &later, &|c| {
        c.scene.thought.thought_depth = 2;
        c.scene.thought.ponder_notes = (1..=10).map(|n| format!("Why {{depth}} {n}?\n1. {{note}}")).collect();
    });
    for depth in 0..=5 {
        add(&format!("after a ponder, {depth} deep"), &later, &|c| {
            c.last = "PONDER: done; the task's last action outside pondering: SPEAK: done".to_owned();
            c.scene.thought.thought_depth = depth;
            c.scene.thought.thought_type = if depth == 0 { ThoughtType::Standard } else { ThoughtType::FollowUp };
        });
    }
    add("a sender without a role, who chose no name", &later, &|c| {
        let sender = Sender { user_id: Some("ada".to_owned()), role: None, source: "api_auth".to_owned(), self_chosen_display_name: None };
        c.scene.thought.verified_sender = Some(sender);
    });
    for (of, base) in [("nobody was checked", &first), ("nobody was checked, and something has run", &later)] {
        add(of, base, &|c| {
            c.scene.thought.verified_sender = None;
            c.scene.task.context.verified_sender = None;
        });
    }
    add("the sender stands in the thought alone", &later, &|c| c.scene.task.context.verified_sender = None);
    add("the sender stands in the task alone, and nobody has a profile", &later, &|c| {
        c.scene.thought.verified_sender = None;
        c.scene.snapshot.person = None;
    });
    for correlation in ["", "the {one} beside it"] {
        add(&format!("a task below another one, with a priority and the correlation \"{correlation}\""), &later, &|c| {
            c.scene.task.priority = 7;
            c.scene.task.parent_task_id = Some("the {one} above".to_owned());
            c.scene.task.context.correlation_id = correlation.to_owned();
        });
    }
    add("more vetoes than are shown", &later, &|c| c.scene.task.context.vetoes = (0..10).map(veto).collect());
    add("an objection, which goes before the vetoes", &later, &|c| {
        c.scene.task.context.vetoes = vec![veto(0)];
        c.again = Some("\n**STOPPED**\n\nSay it {differently}. \n\n".to_owned());
    });
    // Braces that are no place to fill, signs that look like the mark of one, and what cannot be seen; wherever somebody or a model writes.
    add("what people and models write", &later, &|c| {
        let odd = |slot: &str| format!(" it's \"{{{slot}}}\" {{{{ \0{slot}\0 \\ \t\r\n\u{1}\u{200b}\u{202e} ሰላም 👋🏽 {{\n");
        c.scene.thought.content = odd("thought_content");
        c.scene.task.description = odd("original_task_str");
        c.scene.thought.ponder_notes = vec![odd("note"), odd("depth")];
        c.scene.thought.verified_sender = Some(Sender {
            user_id: Some(odd("user_id")),
            role: Some("OBSERVER".to_owned()),
            source: odd("source"),
            self_chosen_display_name: Some(odd("name")),
        });
        c.again = Some(odd("conscience_guidance"));
        c.weighed = serde_json::json!({
            "rationale": odd("ethical_summary"), "weight_alignment_score": 1, "ethical_alignment_score": 0, "plausibility_score": 1,
            "domain_alignment": 0, "flags": [odd("flags"), odd("rationale")],
        })
        .to_string();
        c.read = serde_json::json!({
            "reasoning": odd("idma_summary_str"), "rule_requirements": [odd("missing"), odd("reasoning")], "rule_outcome": "act",
            "change_standing": "stated", "missing": [odd("reasoning"), odd("missing")],
        })
        .to_string();
    });
    add("an agent whose description has braces", &later, &|c| {
        c.scene.agent.description = "Helps {users}, {{all}} of them {full_context_str}. \n\n".to_owned();
        c.scene.agent.role_description = "{role} }".to_owned();
    });
    add("nothing was written", &later, &|c| {
        c.scene.thought.content = String::new();
        c.scene.task.description = String::new();
    });
    add("tools, in no order and one of them twice", &later, &|c| {
        c.scene.tools = ["weather", "a {tools}", "weather", "Maps"].map(str::to_owned).to_vec();
    });

    for (n, outcome) in ["act", "decline", "none"].into_iter().enumerate() {
        for (m, standing) in ["signed", "stated", "none"].into_iter().enumerate() {
            add(&format!("the rules say {outcome}, and the change is {standing}"), &later, &|c| {
                c.read = serde_json::json!({
                    "reasoning": "As {it} is.", "rule_requirements": vec!["a rule"; n], "rule_outcome": outcome,
                    "change_standing": standing, "missing": vec!["something missing"; m],
                })
                .to_string();
            });
        }
    }
    add("lists without end", &later, &|c| {
        let many = |what: &str| (0..300).map(|n| format!("{what} {n}; with more, {{and}} more")).collect::<Vec<_>>();
        c.weighed = serde_json::json!({
            "rationale": "As {it} is.", "weight_alignment_score": 0.1 + 0.2, "ethical_alignment_score": 1e-7, "plausibility_score": 0.995,
            "domain_alignment": 0.285, "flags": many("a flag"),
        })
        .to_string();
        c.read = serde_json::json!({
            "reasoning": many("because").join("\n"), "rule_requirements": many("a rule"), "rule_outcome": "decline",
            "change_standing": "none", "missing": many("a thing"),
        })
        .to_string();
    });
    // The pull one way, the other, and none; halves, where it shows how a number is rounded; and differences that are nothing when rounded.
    let pulls = [(0.0, 0.0), (1.0, 0.0), (0.0, 1.0), (0.125, 0.375), (0.875, 0.625), (0.0049, 0.005), (0.005, 0.0049), (0.045, 0.015)];
    for (n, (weight, ethics)) in pulls.into_iter().enumerate() {
        add(&format!("weighed {weight} against {ethics}"), &later, &|c| {
            c.weighed = serde_json::json!({
                "rationale": "As {it} is.", "weight_alignment_score": weight, "ethical_alignment_score": ethics,
                "plausibility_score": weight, "domain_alignment": ethics, "flags": vec!["a flag"; n % 3],
            })
            .to_string();
        });
    }

    // What keeps the Python from asking for a draft, and has to keep us from it.
    for name in ["agent_id", "description", "role"] {
        add(&format!("an agent without its {name}"), &later, &|c| {
            let agent = &mut c.scene.agent;
            match name {
                "agent_id" => agent.agent_id.clear(),
                "description" => agent.description.clear(),
                _ => agent.role_description.clear(),
            }
            c.refused = format!("prompts.identity_block: {name}");
        });
    }
    for (name, part) in [
        ("system_header", "instr:system"),
        ("decision_format", "instr:system:after_position"),
        ("closing_reminder", "instr:system:after_position"),
        ("user_prompt_template", "instr:framing"),
        ("tool_selection_guidance", "instr:user"),
    ] {
        add(&format!("a template with a place in its {name} that nobody fills"), &later, &|c| {
            c.scene.agent.action_selection_pdma_overrides = BTreeMap::from([(name.to_owned(), "As {nobody}".to_owned())]);
            c.refused = format!("{part}: no value for the slot at \"nobody}}");
        });
    }
    cases
}

/// The questions the Python asks in these cases. It is started once for all of them.
fn python(cases: &[Case]) -> Vec<Vec<AskSeen>> {
    let python = std::env::var("CIRIS_PYTHON").unwrap_or_else(|_| "python3".to_owned());
    let script = concat!(env!("CARGO_MANIFEST_DIR"), "/../tools/evaluators.py");
    let mut run = Command::new(&python);
    run.arg(script).stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::piped());
    let mut run = run.spawn().unwrap_or_else(|e| panic!("{python}: {e}"));
    // The script reads all of it before it says anything.
    let cases = serde_json::to_vec(cases).expect("JSON");
    let read = run.stdin.take().expect("its input").write_all(&cases);
    let run = run.wait_with_output().expect("it ends");
    assert!(run.status.success(), "{python} {script}: {}", String::from_utf8_lossy(&run.stderr));
    read.expect("it read the cases");
    serde_json::from_slice(&run.stdout).expect("the script says JSON")
}

#[test]
fn what_no_recording_has_is_asked_as_the_python_asks_it() {
    let cases = unrecorded();
    let said = python(&cases);
    assert!(cases.len() >= 133 && said.len() == cases.len(), "{} cases, {} answers", cases.len(), said.len());
    for (c, asks) in cases.into_iter().zip(said) {
        println!("{}", c.of);
        let seen = ThoughtSeen { asks, ..c.seen.clone() };
        let mut blocks = blocks_of(&seen);
        // A block that is in none of the questions is empty.
        for block in [&mut blocks.identity, &mut blocks.people, &mut blocks.sender_name] {
            if block.starts_with("⟨not recorded") {
                block.clear();
            }
        }
        let theirs = |form| seen.asks_for(form).next();
        same(&pdma(&c.scene, &blocks).expect("a question"), theirs("EthicalDMAResult").expect("the Python's"));
        same(&idma(&c.scene, &blocks).expect("a question"), theirs("IDMAResult").expect("the Python's"));
        match (draft(&c, &blocks), theirs("ASPDMALLMResult")) {
            (Ok(ours), Some(theirs)) => same(&ours, theirs),
            (Err(NoText(why)), None) => assert!(!c.refused.is_empty() && why.starts_with(&c.refused), "{why}"),
            (ours, theirs) => {
                panic!("one asks for a draft and the other does not: ours {:?}, the Python's {}", ours.err(), theirs.is_some())
            }
        }
    }
}

/// The questions the repository keeps to hold the Python to (`tests/ciris_engine/logic/dma/golden`), where a scene can say what they were
/// made of. Left out are those with pictures, with what a Wise Authority granted or with an amendment: `pdma_full`, `idma_full` and
/// `governed`.
#[test]
fn the_goldens_of_the_repository_hold() {
    /// The role and the text of each message. A long text that is the same for everybody is a name there.
    type Golden = Vec<BTreeMap<String, String>>;
    let golden = |file: &str, name: &str| -> Golden {
        let path = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/ciris_engine/logic/dma/golden").join(file);
        let mut all: serde_json::Value = serde_json::from_slice(&std::fs::read(path).expect("a golden")).expect("JSON");
        serde_json::from_value(if name.is_empty() { all } else { all[name].take() }).expect("messages")
    };
    // `instead`: what the golden has in a part where a scene says something else.
    let holds = |ours: Prompted, golden: &Golden, instead: &[(&str, &str)]| {
        let mut ours = ours.expect("a question");
        for part in ours.iter_mut().flat_map(|said| &mut said.segments) {
            if let Some((_, text)) = instead.iter().find(|(id, _)| *id == part.id) {
                (part.glue, part.text) = (if text.is_empty() { "" } else { part.glue }, (*text).to_owned());
            }
        }
        assert_eq!(ours.len(), golden.len());
        for (ours, golden) in ours.iter().zip(golden) {
            assert_eq!(golden["role"], if ours.role == Role::System { "system" } else { "user" });
            let (ours, golden) = (ours.text(), &golden["content"]);
            let apart = ours.lines().zip(golden.lines()).find(|(ours, golden)| ours != golden);
            assert!(ours == *golden, "{} bytes, and there are {} in the golden: {apart:?}", ours.len(), golden.len());
        }
    };
    // It comes first in its message, and has no blank line in it.
    let identity = |golden: &Golden, message: usize| golden[message]["content"].split("\n\n").next().expect("a block").to_owned();

    let mut c = recorded().into_iter().find(|c| c.of == "first/speak_hello 0").expect("a recorded thought");
    c.scene.agent.action_selection_pdma_overrides.clear();
    c.scene.verbs = vec![Verb::Speak, Verb::Ponder, Verb::Defer, Verb::TaskComplete];
    c.scene.thought.content = "Should the agent reply with a summary of the weather report?".to_owned();
    c.scene.thought.thought_depth = 1;
    c.scene.thought.verified_sender = None;
    c.scene.task.context.verified_sender = None;
    c.weighed = serde_json::json!({
        "rationale": "Golden fixture: replying is ethically unproblematic, realistic and in scope.", "weight_alignment_score": 0.8,
        "ethical_alignment_score": 0.9, "plausibility_score": 0.9, "domain_alignment": 0.85, "flags": ["golden_flag"],
    })
    .to_string();
    c.read = serde_json::json!({
        "reasoning": "Golden fixture: no signed rule bears on this request.", "rule_requirements": [], "rule_outcome": "none",
        "change_standing": "none", "missing": [],
    })
    .to_string();
    let weighing = golden("pdma_messages.json", "");
    assert_eq!(weighing, golden("evaluator_assembly_messages.json", "pdma_plain"));
    let mut blocks = Blocks {
        guide: "<GOLDEN-LANGUAGE-GUIDANCE lang=en>".to_owned(),
        crisis: "<GOLDEN-CRISIS-RESOURCES lang=en>".to_owned(),
        prohibitions: "<GOLDEN-PROHIBITION-GUIDANCE lang=en>".to_owned(),
        identity: identity(&weighing, 4),
        snapshot: "=== System Snapshot ===\nPending Tasks: 0\nPending Thoughts: 0\nTotal Tasks: 1\nTotal Thoughts: 1".to_owned(),
        people: String::new(),
        task: "Task: \"Summarize today's weather report for the user\"\nTask ID: golden-task-001\nStatus: TaskStatus.PENDING".to_owned(),
        ..blocks_of(&c.seen)
    };
    holds(pdma(&c.scene, &blocks), &weighing, &[("accord", "<GOLDEN-ACCORD mode=full>")]);

    // The task of these two has no envelope, and then the Python has no line about tools.
    let no_tools_line = [("instr:granted_tools", "")];
    blocks.record = String::new();
    holds(idma(&c.scene, &blocks), &golden("evaluator_assembly_messages.json", "idma_plain"), &no_tools_line);
    blocks.record = "Actions that ran in this task:\n- SPEAK: done\nIdentity: unchanged in this task\nA reply has been sent.".to_owned();
    holds(idma(&c.scene, &blocks), &golden("idma_messages.json", ""), &no_tools_line);

    let drafts = "aspdma_assembly_messages.json";
    let first = golden(drafts, "first_pass");
    assert_eq!(first, golden("aspdma_messages.json", ""));
    blocks.snapshot = "=== System Snapshot ===".to_owned();
    let instead = [
        ("accord", "<GOLDEN-LOCALIZED-ACCORD lang=en>"),
        // Nobody knew the task.
        ("slot:original_task_str", "(Task ID: golden-task-001 - description not available)"),
        ("slot:system_snapshot_context_str", ""),
    ];
    for name in ["first_pass", "retry", "retry_observation", "ponder_notes"] {
        let mut golden = golden(drafts, name);
        blocks.identity = identity(&golden, 3);
        let question = golden[4].get_mut("content").expect("a text");
        c.again = None;
        if name.starts_with("retry") {
            // The objection is all that it has more than the first one.
            let (first, at) = (&first[4]["content"], first[4]["content"].bytes().zip(question.bytes()).take_while(|(a, b)| a == b).count());
            c.again = Some(question[at..at + question.len() - first.len()].trim_matches('\n').to_owned());
        }
        if name == "ponder_notes" {
            c.scene.thought.thought_depth = 2;
            c.scene.thought.ponder_notes = vec![
                "I attempted to speak: 'Golden fixture response.'".to_owned(),
                "conscience failed".to_owned(),
                "What alternative approach would better align with my principles?".to_owned(),
            ];
            // Here the Python was told two depths, 0 and 2.
            *question = question.replace("pondered 0 time(s)", "pondered 2 time(s)");
        }
        // These offer OBSERVE too.
        let observe = format!("{}\n", ciris_texts::fields("observe", Lang::EN).expect("its fields"));
        assert!(question.contains("observe, speak, ") && question.contains(&observe));
        *question = question.replace("observe, speak, ", "speak, ").replace(&observe, "");
        holds(draft(&c, &blocks), &golden, &instead);
    }
}

/// What cannot be said is refused by its name: no question goes out with an empty place, or with a word less than the truth.
#[test]
fn what_cannot_be_said_is_refused() {
    let case = recorded().into_iter().find(|c| c.of == "first/speak_hello 1").expect("a recorded thought");
    let blocks = blocks_of(&case.seen);
    let refused = |said: Prompted| said.expect_err("it should have been refused").0;

    // A rule in force has to stand in these two, and how it is written there is not built. The weighing is never shown one.
    let mut c = case.clone();
    c.scene.rules = vec![SignedRule { rule_id: "a rule".to_owned(), amends: false, says: "Never.".to_owned(), text: "Never.".to_owned() }];
    assert_eq!(refused(idma(&c.scene, &blocks)), "prompts.wa_governance");
    assert_eq!(refused(draft(&c, &blocks)), "prompts.wa_governance");
    assert!(pdma(&c.scene, &blocks).is_ok());

    // Acts are permitted, and none of them is built.
    let mut c = case.clone();
    c.scene.verbs = vec![Verb::Observe, Verb::Tool];
    assert_eq!(refused(draft(&c, &blocks)), "action_options_str: no act is offered");

    // The template's own text for the weighing has a place that nobody fills. (The same for the drafter is asked of the Python, above.) Or
    // one that says how its value is to be written, which the Python can do.
    for place in ["nobody", "thought_content!r", "thought_content:>9", "thought_content!s"] {
        let mut c = case.clone();
        c.scene.agent.pdma_overrides = BTreeMap::from([("user_prompt_template".to_owned(), format!("As {{{place}}} says."))]);
        let why = refused(pdma(&c.scene, &blocks));
        assert!(why.starts_with("instr:user: ") && why.contains(place), "{why}");
    }
}
