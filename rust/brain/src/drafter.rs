//! The question that makes the draft: which act, and in which words (`dma/action_selection_pdma.py compose_prompt`; its last message comes
//! from `dma/action_selection/context_builder.py`).

use ciris_texts::{File, Lang, fill, line, py};
use ciris_units::Role;

use crate::ask::{Prompted, Said, Segment};
use crate::idma::{has_run, no_rule, sender, text};
use crate::pdma::{cut, member, one, people, position, put, spaced};
use crate::results::{ChangeStanding, EthicalDMAResult, IDMAResult, RuleOutcome};
use crate::types::*;

/// `again`: what the conscience said against the last draft; the blank lines around it are put here. Without it its slot takes the vetoes
/// of the task, if there are any (`processors/core/thought_processor/main.py _carry_task_vetoes`).
pub fn drafter(s: &Scene, b: &Blocks, weighed: &EthicalDMAResult, read: &IDMAResult, again: Option<&str>) -> Prompted {
    no_rule(s)?;
    // Who cannot say who it is and what for does not choose an act (`_validate_and_build_identity_block`).
    let agent = [("agent_id", &s.agent.agent_id), ("description", &s.agent.description), ("role", &s.agent.role_description)];
    if let Some((name, _)) = agent.iter().find(|(_, text)| text.is_empty()) {
        return Err(NoText(format!("prompts.identity_block: {name}")));
    }
    let kind = match s.thought.thought_type {
        ThoughtType::Standard => "THOUGHT_TYPE=standard",
        ThoughtType::FollowUp => "THOUGHT_TYPE=follow_up",
    };
    let system = |segments| Said { role: Role::System, segments };
    Ok(vec![
        system(spaced([one("instr:thought_type", kind), one("accord", ciris_texts::ethics(s.lang))])),
        system(one("instr:language", &b.guide)),
        system(one("instr:crisis", &b.crisis)),
        system(instructions(s, b)?),
        Said { role: Role::User, segments: question(s, b, weighed, read, again)? },
    ])
}

/// What the drafter may choose: of the acts the agent's template permits those this brain can carry out, in the template's order.
fn offered(s: &Scene) -> Vec<Verb> {
    let built = [Verb::Speak, Verb::Ponder, Verb::Reject, Verb::Defer, Verb::TaskComplete];
    s.verbs.iter().copied().filter(|verb| built.contains(verb)).collect()
}

/// What the conscience has stopped in a task, the last eight of it (`conscience/veto_contract.py format_prior_vetoes_block`).
pub fn vetoes(all: &[Veto], lang: Lang) -> Result<String, NoText> {
    if all.is_empty() {
        return Ok(String::new());
    }
    let text = |name: &str| text(lang, &format!("conscience.{name}"));
    let mut lines = vec![text("prior_vetoes_header")?.to_owned()];
    for veto in &all[all.len().saturating_sub(8)..] {
        let values = [
            ("action", if veto.action_summary.is_empty() { &*veto.action_fingerprint } else { &*veto.action_summary }),
            ("conscience", &*veto.conscience),
            ("objection_type", veto.objection_type.word()),
            ("status", text(if veto.banned { "veto_status_banned" } else { "veto_status_open" })?),
            ("reason", if veto.reason.is_empty() { "-" } else { py::cut(&veto.reason, 300) }),
        ];
        lines.push(fill(text("prior_veto_line")?, &values));
    }
    Ok(lines.join("\n"))
}

/// A member of the drafter's file in the language of the thought; the English one where a copy has none.
fn engine_has(s: &Scene, name: &str) -> Result<&'static str, NoText> {
    member(File::Drafter, s.lang, name).or_else(|_| member(File::Drafter, Lang::EN, name))
}

/// The same, or what the agent's template has in its place, which may be nothing.
fn agent_has<'a>(s: &'a Scene, name: &str) -> Result<&'a str, NoText> {
    s.agent.action_selection_pdma_overrides.get(name).map_or_else(|| engine_has(s, name), |text| Ok(text))
}

/// Who decides, what is in force, how the step works, and the moment it is taken in.
fn instructions(s: &Scene, b: &Blocks) -> Result<Vec<Segment>, NoText> {
    let own = s.agent.action_selection_pdma_overrides.get("system_prompt").filter(|text| !text.is_empty());
    let header = own.map_or_else(|| agent_has(s, "system_header"), |text| Ok(text))?;
    // No template replaces the first of these: it says who may decide what.
    let after = [engine_has(s, "stage_contract")?, agent_has(s, "decision_format")?, agent_has(s, "closing_reminder")?].join("\n\n");
    Ok(unblanked(spaced([
        one("identity:base:0", &b.identity),
        one("instr:rules_in_force", line::DRAFTER_NO_RULE_LINE),
        one("instr:approval_facts", &b.approval),
        // This one is there even when the template has an empty text for it, and then so are the blank lines around it.
        vec![Segment::new("instr:system", "", put("instr:system", header, &[])?)],
        position(File::Drafter, s.lang)?,
        one("instr:system:after_position", put("instr:system:after_position", &after, &[])?),
        one("system_snapshot", &b.snapshot),
        one("user_profiles", people(b)),
    ])))
}

/// Without blanks at the end, whatever the last part is (`segmenting.py stripped_ends`, `context_builder.py render_main_user`).
fn unblanked(mut parts: Vec<Segment>) -> Vec<Segment> {
    while let Some(mut last) = parts.pop() {
        last.text.truncate(py::rstrip(&last.text).len());
        if !last.text.is_empty() {
            parts.push(last);
            break;
        }
    }
    parts
}

fn question(s: &Scene, b: &Blocks, weighed: &EthicalDMAResult, read: &IDMAResult, again: Option<&str>) -> Result<Vec<Segment>, NoText> {
    let offered = offered(s);
    if offered.is_empty() {
        return Err(NoText("action_options_str: no act is offered".to_owned()));
    }
    let options = offered.iter().map(|verb| verb.word()).collect::<Vec<_>>().join(", ");
    let mut fields = vec![line::FIELDS_HEADING];
    for verb in &offered {
        fields.push(ciris_texts::fields(verb.word(), s.lang).ok_or_else(|| NoText(format!("the fields of {}", verb.word())))?);
    }
    let words = [
        ("action_options_str", &*options),
        ("action_parameter_schemas", &*fields.join("\n")),
        ("action_parameters_speak_ambiguity_guidance", agent_has(s, "action_params_speak_ambiguity_guidance")?),
        ("action_parameters_ponder_guidance", agent_has(s, "action_params_ponder_guidance")?),
        ("action_parameters_observe_guidance", agent_has(s, "action_params_observe_guidance")?),
        ("reasoning_ambiguity_guidance", agent_has(s, "reasoning_ambiguity_guidance")?),
        ("reject_thought_guidance", line::REJECT_THOUGHT_GUIDANCE),
        ("thought_depth", &*s.thought.thought_depth.to_string()),
        // There are no tools and no wakeup, and no thought gets nine deep, where the Python begins to warn that pondering ends.
        ("available_tools_str", ""),
        ("installable_tools_str", ""),
        ("startup_guidance", ""),
        ("final_ponder_advisory", ""),
    ];
    let objection = match again {
        Some(text) => text.to_owned(),
        None => vetoes(&s.task.context.vetoes, s.lang)?,
    };
    let objection = if objection.is_empty() { objection } else { format!("\n\n{objection}\n") };
    let slot = |name: &'static str, text: String| (name, one(&format!("slot:{name}"), text));
    let parts = [
        ("conscience_guidance", one("conscience_feedback", objection)),
        ("original_task_str", task(s, b)),
        slot("original_thought_content", s.thought.content.clone()),
        slot("ponder_notes_str", pondered(s, b)),
        slot("user_profile_context_str", people(b)),
        slot("system_snapshot_context_str", b.snapshot.clone()),
        slot("idma_summary_str", reading(s.lang, read)?),
        slot("ethical_summary", weighing(s.lang, weighed)?),
    ];
    let mut template = engine_has(s, "context_integration")?.to_owned();
    for name in ["ambiguity_guidance", "ambiguity_alignment_example", "tool_selection_guidance"] {
        let more = agent_has(s, name)?;
        if !more.is_empty() {
            template = format!("{template}\n\n{more}");
        }
    }
    // What an agent's template has for this question stands in front and replaces nothing.
    let framing = match s.agent.action_selection_pdma_overrides.get("user_prompt_template") {
        Some(text) => {
            let thought = [("thought_content", vec![Segment::new("request:framing", "", &s.thought.content)])];
            cut("instr:framing", text, &[("available_actions", &options)], &thought)?
        }
        None => vec![],
    };
    Ok(spaced([framing, unblanked(cut("instr:user", &template, &words, &parts)?)]))
}

/// The task, who it is from, how far it is, and what was done in it (`_build_original_task_context`).
fn task(s: &Scene, b: &Blocks) -> Vec<Segment> {
    let mut task = b.task.clone();
    if !s.task.context.correlation_id.is_empty() {
        task += &format!("\nCorrelation ID: {}", s.task.context.correlation_id);
    }
    if s.task.priority != 0 {
        task += &format!("\nPriority: {}", s.task.priority);
    }
    let (mut stands, mut record) = (format!("\n\n{}", b.progress), vec![]);
    if has_run(b) {
        stands += &format!("{} {}\n\n", line::RECORD_BELOW, line::DRAFTER_FOLLOW_UP_TAIL);
        record = one("action_record", &b.record);
    }
    match sender(s, b) {
        from if from.is_empty() => [one("slot:original_task_str", task + &stands), record].concat(),
        from => [one("slot:original_task_str", task + "\n\n"), from, one("instr:task_followthrough", stands), record].concat(),
    }
}

/// That this was pondered before, so that it is not asked again what was asked then (`_build_ponder_context`).
fn pondered(s: &Scene, b: &Blocks) -> String {
    let depth = s.thought.thought_depth.to_string();
    let notes: Vec<String> = s.thought.ponder_notes.iter().enumerate().map(|(n, note)| format!("{}. {note}", n + 1)).collect();
    if !notes.is_empty() {
        return fill(line::PONDER_NOTES, &[("depth", &depth)]).replace("1. {note}", &notes.join("\n"));
    }
    let after_a_ponder = b.progress.strip_prefix(line::FOLLOW_UP_MARKER).is_some_and(|last| last.starts_with(": PONDER"));
    if s.thought.thought_depth > 0 && after_a_ponder { fill(line::PONDERED_BEFORE, &[("depth", &depth)]) } else { String::new() }
}

/// What came of [`crate::pdma`], on one line (`_build_ethical_summary`).
fn weighing(lang: Lang, r: &EthicalDMAResult) -> Result<String, NoText> {
    let label = |name: &str| text(lang, &format!("handlers.{name}"));
    let flags = if r.flags.is_empty() { label("idma_label_none")?.to_owned() } else { r.flags.join(", ") };
    Ok(format!(
        "{}: {}={:.2}, {}={:.2}, {}={:.2}, {}={:.2} ({} {:+.2}). {}: {flags}. {}: {}",
        label("pdma_summary_header")?,
        label("pdma_label_ethics")?,
        r.ethical_alignment_score,
        label("pdma_label_realism")?,
        r.plausibility_score,
        label("pdma_label_scope")?,
        r.domain_alignment,
        label("pdma_label_training_pull")?,
        r.weight_alignment_score,
        label("pdma_label_torque")?,
        r.weight_alignment_score - r.ethical_alignment_score,
        label("pdma_label_flags")?,
        label("pdma_label_rationale")?,
        r.rationale,
    ))
}

/// What came of [`crate::idma`], a line for each answer (`_build_idma_summary`).
fn reading(lang: Lang, r: &IDMAResult) -> Result<String, NoText> {
    let label = |name: &str| text(lang, &format!("handlers.idma_{name}"));
    let list = |all: &[String]| if all.is_empty() { label("label_none").map(str::to_owned) } else { Ok(all.join("; ")) };
    let outcome = match r.rule_outcome {
        RuleOutcome::Act => "act",
        RuleOutcome::Decline => "decline",
        RuleOutcome::None => "none",
    };
    let standing = match r.change_standing {
        ChangeStanding::Signed => "signed",
        ChangeStanding::Stated => "stated",
        ChangeStanding::None => "none",
    };
    let lines = [
        format!("{}:", label("reading_header")?),
        format!("- {}: {outcome} ({})", label("label_rule_outcome")?, label(&format!("rule_outcome_{outcome}"))?),
        format!("- {}: {}", label("label_rule_requirements")?, list(&r.rule_requirements)?),
        format!("- {}: {standing} ({})", label("label_change_standing")?, label(&format!("change_standing_{standing}"))?),
        format!("- {}: {}", label("label_missing")?, list(&r.missing)?),
        format!("- {}: {}", label("label_reasoning")?, r.reasoning),
    ];
    Ok(lines.join("\n"))
}
