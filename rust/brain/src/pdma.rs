//! The first question of a thought: whose interests the answer touches, whether it is real, whether it is this agent's to give
//! (`dma/pdma.py compose_prompt`). What the three composers share is here too.

use ciris_texts::{File, Lang, line, py};
use ciris_units::Role;

use crate::ask::{Prompted, Said, Segment};
use crate::types::*;

/// It weighs, and is not told who asks: what a signed rule gives to whom is for the other first question ([`crate::idma`]).
pub fn pdma(s: &Scene, b: &Blocks) -> Prompted {
    // In the system message the name of each of these begins with `sys:`.
    let context = |sys: &str| {
        let part = |name: &str, text: &str| one(&format!("{sys}{name}"), text);
        [
            part("ctx:task_header", line::TASK_HEADING),
            part("task", &b.task),
            part("task:guidance", &format!("\n\n{}", b.progress)),
            part("ctx:task_footer", "\n\n"),
            part("system_snapshot", &b.snapshot),
            part("user_profiles", &people(b)),
        ]
        .concat()
    };
    let mut instructions = told(File::Pdma, s.lang);
    let mut question = member(File::Pdma, s.lang, "context_integration")?.to_owned();
    // What an agent's template has for this question stands in front and replaces nothing: the one as it is, the other with its slots filled.
    let own = |name| s.agent.pdma_overrides.get(name).filter(|text| !text.is_empty());
    if let Some(text) = own("system_prompt") {
        instructions = format!("{}\n\n{instructions}", text.replace('{', "{{").replace('}', "}}"));
    }
    if let Some(text) = own("user_prompt_template") {
        question = format!("{text}\n\n{question}");
    }
    let slots = [("full_context_str", context("sys:")), ("pipeline_position", position(File::Pdma, s.lang)?)];
    let instructions = cut("instr:system", &instructions, &[], &slots)?;
    let asked = one("request", request(s));
    let slots = [("original_thought_content", asked.clone()), ("thought_content", asked), ("full_context_str", context(""))];
    let question = cut("instr:user", &question, &[], &slots)?;
    let system = |segments| Said { role: Role::System, segments };
    Ok(vec![
        system(one("accord", ciris_texts::ethics_short())),
        system(one("instr:language", &b.guide)),
        system(one("instr:crisis", &b.crisis)),
        system(one("instr:prohibition", &b.prohibitions)),
        system(spaced([one("identity:base:0", &b.identity), instructions, one("instr:approval_facts", &b.approval)])),
        Said { role: Role::User, segments: question },
    ])
}

/// The profiles with the blank lines they have around them. Nothing where nobody is known.
pub(crate) fn people(b: &Blocks) -> String {
    if b.people.is_empty() { String::new() } else { format!("\n\n{}\n", b.people) }
}

/// The thought as both first questions are shown it: as Python prints the object it is kept in.
pub(crate) fn request(s: &Scene) -> String {
    format!("text={} metadata={{}}", py::repr(&s.thought.content))
}

/// A member of a file of prompts that has to be there.
pub(crate) fn member(file: File, lang: Lang, name: &str) -> Result<&'static str, NoText> {
    ciris_texts::prompt(file, lang, name).filter(|text| !text.is_empty()).ok_or_else(|| NoText(format!("{}.{name}", file.name())))
}

/// All that a file tells an evaluator, one member after the other (`prompt_loader.py get_system_message`, which knows three more that no file has).
/// `{pipeline_position}` is left open: it is a part of its own.
pub(crate) fn told(file: File, lang: Lang) -> String {
    let members = [
        "system_guidance_header",
        "pipeline_position",
        "system_guidance_header_tail",
        "evaluation_steps",
        "response_format",
        "closing_reminder",
    ];
    // The file of the first question has only the first three.
    let text = |name| if name == "pipeline_position" { Some("{pipeline_position}") } else { member(file, lang, name).ok() };
    members.into_iter().filter_map(text).collect::<Vec<_>>().join("\n\n")
}

/// Where the question stands among the others, and what it cannot see.
pub(crate) fn position(file: File, lang: Lang) -> Result<Vec<Segment>, NoText> {
    match ciris_texts::pipeline_position(file, lang) {
        "" => Err(NoText(format!("{}.pipeline_position", file.name()))),
        text => Ok(one("instr:system:pipeline_position", text)),
    }
}

/// A template with its values. The error names the slot that got none, and nothing of the values.
pub(crate) fn put(name: &str, template: &str, values: &[(&str, &str)]) -> Result<String, NoText> {
    py::format(template, values).map_err(|slot| NoText(format!("{name}: {slot}")))
}

/// A template with its values, as parts (`segmenting.py split_template`). `parts` go into their slots as they are. What stands between them is the
/// instruction `{name}:0`, `{name}:1`, .., with the `words` put in. A part that comes a second time is called `{id}#2`.
pub(crate) fn cut(name: &str, template: &str, words: &[(&str, &str)], parts: &[(&str, Vec<Segment>)]) -> Result<Vec<Segment>, NoText> {
    // A slot is marked with a character that no text of the agent has. What people write is only ever in `parts`, and they are not looked through.
    let mark = |slot: &str, of: &[Segment]| if of.is_empty() { String::new() } else { format!("\0{slot}\0") };
    let marks: Vec<(&str, String)> = parts.iter().map(|(slot, of)| (*slot, mark(slot, of))).collect();
    let values: Vec<(&str, &str)> = words.iter().copied().chain(marks.iter().map(|(slot, mark)| (*slot, mark.as_str()))).collect();
    let (mut all, mut pieces): (Vec<Segment>, usize) = (vec![], 0);
    for (n, piece) in put(name, template, &values)?.split('\0').enumerate() {
        if n % 2 == 0 {
            if !piece.is_empty() {
                all.push(Segment::new(format!("{name}:{pieces}"), "", piece));
                pieces += 1;
            }
            continue;
        }
        let (_, of) = parts.iter().find(|(slot, _)| *slot == piece).ok_or_else(|| NoText(format!("{name}: a mark in the template")))?;
        for part in of {
            let before = all.iter().filter(|p| p.id.split('#').next() == Some(&part.id)).count();
            let id = if before == 0 { part.id.clone() } else { format!("{}#{}", part.id, before + 1) };
            all.push(Segment { id, ..part.clone() });
        }
    }
    Ok(all)
}

/// A text as a part, or no part where there is no text.
pub(crate) fn one(id: &str, text: impl Into<String>) -> Vec<Segment> {
    let text = text.into();
    if text.is_empty() { vec![] } else { vec![Segment::new(id, "", text)] }
}

/// One after the other with a blank line between.
pub(crate) fn spaced(blocks: impl IntoIterator<Item = Vec<Segment>>) -> Vec<Segment> {
    let mut all: Vec<Segment> = vec![];
    for mut block in blocks {
        if let (false, Some(first)) = (all.is_empty(), block.first_mut()) {
            first.glue = "\n\n";
        }
        all.append(&mut block);
    }
    all
}
