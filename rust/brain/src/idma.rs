//! The other first question: what the signed rules and the record say (`dma/idma.py compose_prompt`). It is shown nothing that is neither
//! signed nor recorded: no ethics text, no guide, no snapshot, and not the name somebody chose. A model that was shown these took them for
//! signed rules.

use ciris_texts::{File, Lang, fill, line, string};
use ciris_units::Role;

use crate::ask::{Prompted, Said, Segment};
use crate::pdma::{cut, member, one, position, request, spaced, told};
use crate::types::*;

pub fn idma(s: &Scene, b: &Blocks) -> Prompted {
    no_rule(s)?;
    let instructions = cut("instr:system", &told(File::Idma, s.lang), &[], &[("pipeline_position", position(File::Idma, s.lang)?)])?;
    let mut from = sender(s, b);
    from.retain(|part| part.id != "sender:display_name");
    let task = if from.is_empty() { b.task.clone() } else { format!("{}\n\n", b.task) };
    let below = if has_run(b) { line::RECORD_BELOW } else { "" };
    let context =
        [one("ctx:task_header", line::TASK_HEADING), one("task", task), from, one("task:guidance", format!("\n\n{}{below}", b.progress))];
    // The Python has them in a set and sorts it.
    let mut tools = s.tools.clone();
    tools.sort();
    tools.dedup();
    let tools = if tools.is_empty() {
        text(s.lang, "handlers.idma_granted_tools_none")?.to_owned()
    } else {
        fill(text(s.lang, "handlers.idma_granted_tools")?, &[("tools", &tools.join(", "))])
    };
    let system = spaced([
        instructions,
        context.concat(),
        one("instr:rules_in_force", line::NO_RULE_IN_FORCE_LINE),
        one("instr:approval_facts", &b.approval),
        one("instr:granted_tools", tools),
        one("action_record", &b.record),
    ]);
    let question = member(File::Idma, s.lang, "context_integration")?;
    let question = cut("instr:user", question, &[], &[("original_thought_content", one("request", request(s)))])?;
    Ok(vec![Said { role: Role::System, segments: system }, Said { role: Role::User, segments: question }])
}

/// A rule in force has to stand in the questions of those who read the rules, and how it is written there is not built. Without this they
/// would be told that there is none.
pub(crate) fn no_rule(s: &Scene) -> Result<(), NoText> {
    if s.rules.is_empty() { Ok(()) } else { Err(NoText("prompts.wa_governance".to_owned())) }
}

/// Who wrote the message, from the session that was checked (`segmenting.py sender_block_segments`). No part where nobody was.
pub(crate) fn sender(s: &Scene, b: &Blocks) -> Vec<Segment> {
    if s.thought.verified_sender.is_none() && s.task.context.verified_sender.is_none() {
        return vec![];
    }
    let parts = [
        Segment::new("sender:identity", "", &b.sender),
        Segment::new("sender:display_name", "\n", &b.sender_name),
        Segment::new("sender:trailer", "\n", &b.sender_end),
    ];
    parts.into_iter().filter(|part| !part.text.is_empty()).collect()
}

/// Whether an act has run in this task.
pub(crate) fn has_run(b: &Blocks) -> bool {
    b.progress != line::FIRST_THOUGHT_LINE
}

/// A string that has to be there.
pub(crate) fn text(lang: Lang, key: &str) -> Result<&'static str, NoText> {
    string(lang, key).ok_or_else(|| NoText(key.to_owned()))
}
