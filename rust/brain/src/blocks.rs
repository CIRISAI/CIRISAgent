//! What stands in more than one prompt.
#![allow(unused)]

use ciris_texts::Lang;

use crate::types::*;

pub fn blocks(s: &Scene) -> Result<Blocks, NoText> {
    stub!(Ok(Blocks {
        guide: "guide".into(),
        crisis: "crisis".into(),
        prohibitions: "prohibitions".into(),
        identity: "identity".into(),
        approval: "approval".into(),
        snapshot: "snapshot".into(),
        people: "people".into(),
        sender: "sender".into(),
        sender_name: "sender_name".into(),
        sender_end: "sender_end".into(),
        task: "task".into(),
        request: "request".into(),
        progress: "progress".into(),
        record: "record".into(),
        received: "received".into(),
    }))
}

/// The acts that ran in a task, oldest first: as a prompt shows them (`factual`), or as the text of a thought that follows one ends with them.
pub fn record(ran: &[Thought], lang: Lang, factual: bool) -> Result<String, NoText> {
    stub!(Ok(format!("record of {}", ran.len())))
}

/// The last of them, or nothing.
pub fn last_action(ran: &[Thought]) -> Result<String, NoText> {
    stub!(Ok(String::new()))
}
