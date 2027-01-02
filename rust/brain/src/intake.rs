//! Takes a message in: the chat, the task, the first thought. Knows no HTTP.
#![allow(unused)]

use std::collections::HashMap;
use std::sync::Mutex;

use ciris_texts::Lang;
use tokio::sync::oneshot;
use uuid::Uuid;

use crate::Parts;
use crate::store::{Kept, Store};
use crate::types::*;

pub struct Heard {
    pub person: Person,
    /// How it is known who it is (`api_auth`).
    pub source: Text,
    pub channel_id: String,
    pub text: String,
    /// What the message itself says its language is.
    pub language: Option<Lang>,
}

plain! {
    /// How a message was answered.
    pub enum Told {
        Said(String),
        /// The task is done and nothing was said.
        Silent,
        Failed(String),
        Stopped,
    }
}

pub struct TakenIn {
    pub message_id: Uuid,
    pub task_id: String,
    pub answer: oneshot::Receiver<Told>,
}

/// Who waits for the answer to which task.
#[derive(Default)]
pub struct Waiting(Mutex<HashMap<String, Vec<oneshot::Sender<Told>>>>);

impl Waiting {
    pub fn wait(&self, task_id: &str) -> oneshot::Receiver<Told> {
        let (tell, told) = oneshot::channel();
        self.0.lock().unwrap_or_else(|e| e.into_inner()).entry(task_id.to_owned()).or_default().push(tell);
        told
    }
    /// Everybody who waits for this task is told, and waits no more. A later answer finds nobody.
    pub fn tell(&self, task_id: &str, what: Told) {
        let waiting = self.0.lock().unwrap_or_else(|e| e.into_inner()).remove(task_id);
        for one in waiting.into_iter().flatten() {
            // Whoever hung up is not told; the answer stands in the chat.
            let _ = one.send(what.clone());
        }
    }
}

pub async fn take_in(p: &Parts, w: &Waiting, h: Heard) -> Kept<TakenIn> {
    stub!({
        let (message_id, task_id, at) = (p.clock.id(), p.clock.id().to_string(), p.clock.now());
        let answer = w.wait(&task_id);
        let sender = Some(Sender {
            user_id: Some(h.person.user_id.clone()),
            role: Some(h.person.role.clone()),
            source: h.source.into(),
            self_chosen_display_name: Some(h.person.name.clone()),
        });
        let thought_id = format!("th_seed_{}_{}", &task_id[..8], &p.clock.id().to_string()[..12]);
        let by = Speaker::Person { person: h.person.clone(), message_id };
        p.store.say(&ChatMessage { id: p.clock.id(), channel_id: h.channel_id.clone(), at, by, text: h.text.clone() }).await?;
        let context = TaskContext {
            user_id: Some(h.person.user_id),
            correlation_id: message_id.to_string(),
            origin: Some("user".into()),
            preferred_language: h.language,
            verified_sender: sender.clone(),
            deferral: None,
            vetoes: vec![],
        };
        p.store
            .new_task(&Task {
                task_id: task_id.clone(),
                channel_id: h.channel_id.clone(),
                description: h.text.clone(),
                status: TaskStatus::Active,
                priority: 0,
                created_at: at,
                updated_at: at,
                parent_task_id: None,
                context,
                new_words: None,
            })
            .await?;
        p.store
            .new_thought(&Thought {
                thought_id,
                source_task_id: task_id.clone(),
                channel_id: h.channel_id,
                correlation_id: message_id.to_string(),
                thought_type: ThoughtType::Standard,
                status: ThoughtStatus::Pending,
                created_at: at,
                updated_at: at,
                round_number: 0,
                thought_depth: 0,
                content: h.text,
                ponder_notes: vec![],
                parent_thought_id: None,
                preferred_language: h.language,
                verified_sender: sender,
                end: None,
            })
            .await?;
        Ok(TakenIn { message_id, task_id, answer })
    })
}
