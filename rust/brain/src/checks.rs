//! The review of a draft by the four faculties. Only it makes what [`crate::act::act`] takes.
#![allow(unused)]

use crate::ask::Asking;
use crate::results::*;
use crate::thought::Failed;
use crate::types::*;

plain! {
    /// What the drafter has picked.
    pub struct Drafted { pub action: Action, pub reasoning: String }
    /// One answer of a shard.
    pub struct Finding {
        /// `IRIS-V`
        pub shard: Text,
        pub slot: Text,
        pub verdict: Verdict,
        pub quote: String,
        pub reason: String,
        pub remedy: Remedy,
        pub rule_id: Option<String>,
    }
    /// What came of looking at a draft.
    pub struct Looked {
        /// To be done: the draft, or what a check has put in its place.
        pub action: Action,
        pub reasoning: String,
        /// The draft was stopped: what the drafter is told (`conscience_guidance`), all of it.
        pub objection: Option<String>,
        /// The task's whole record after this look.
        pub vetoes: Vec<Veto>,
        pub findings: Vec<Finding>,
        /// Of `action` (CC 2.7.11).
        pub fingerprint: String,
    }
}

impl Drafted {
    /// `Err`: an act that is not built.
    pub fn of(answer: ASPDMALLMResult) -> Result<Drafted, String> {
        stub!({
            let a = answer;
            let action = match a.selected_action {
                Verb::Speak => Action::Speak { content: a.speak_content },
                Verb::Ponder => Action::Ponder { questions: a.ponder_questions },
                Verb::Reject => Action::Reject { reason: a.reject_reason, create_filter: a.reject_create_filter },
                Verb::Defer => Action::Defer { reason: a.reasoning.clone(), context: vec![] },
                Verb::TaskComplete => Action::TaskComplete { completion_reason: a.completion_reason },
                other => return Err(format!("{} is not built", other.word())),
            };
            Ok(Drafted { action, reasoning: a.reasoning })
        })
    }
}

/// An act without its review does not compile: nothing else makes one of these, and nothing else can be carried out.
#[derive(Debug)]
pub struct Reviewed(Looked);

impl std::ops::Deref for Reviewed {
    type Target = Looked;
    fn deref(&self) -> &Looked {
        &self.0
    }
}

/// `second`: the draft was made again after an objection.
pub async fn review(a: &Asking<'_>, s: &Scene, b: &Blocks, d: Drafted, read: &IDMAResult, second: bool) -> Result<Reviewed, Failed> {
    stub!(Ok(Reviewed(Looked {
        action: d.action,
        reasoning: d.reasoning,
        objection: None,
        vetoes: s.task.context.vetoes.clone(),
        findings: vec![],
        fingerprint: String::new(),
    })))
}
