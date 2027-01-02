//! What the brain asks of whatever keeps its things: no SQL here, and no type of the node's store.

use async_trait::async_trait;

use crate::types::*;

plain! {
    pub enum StoreError {
        /// It is in none of the states the move starts from: somebody else moved it.
        Changed,
        /// This store keeps no such thing. Never an empty list instead.
        NotKept(Text),
        /// It cannot answer yet, and the brain waits.
        NotYet(Text),
        /// In the store's own words.
        Refused(String),
        Backend(String),
    }
    pub enum Put<T> { New, WasThere(T) }
    pub enum Mark {
        /// The task's whole record.
        Vetoes(Vec<Veto>),
        NewWords(Option<NewWords>),
        /// Also makes the task `deferred`.
        Deferral(Deferral),
    }
    pub struct Talk { pub newest_first: Vec<ChatMessage>, pub more: bool }
    /// It is kept in the graph. Whether it is signed for the agent's other devices too, and why not.
    pub enum Recorded { Yes, NotYet(String) }
}

pub type Kept<T = ()> = Result<T, StoreError>;

/// [`crate::testing::store_rules`] is what each implementation has to do. Lists are oldest first.
#[async_trait]
pub trait Store: Send + Sync {
    /// `WasThere`: this message has its task already (the same [`TaskContext::correlation_id`]).
    async fn new_task(&self, task: &Task) -> Kept<Put<Task>>;
    async fn task(&self, task_id: &str) -> Kept<Option<Task>>;
    async fn tasks(&self, status: TaskStatus) -> Kept<Vec<Task>>;
    async fn move_task(&self, task_id: &str, from: &[TaskStatus], to: TaskStatus) -> Kept;
    async fn mark_task(&self, task_id: &str, mark: Mark) -> Kept;

    async fn new_thought(&self, thought: &Thought) -> Kept;
    async fn thoughts_of(&self, task_id: &str) -> Kept<Vec<Thought>>;
    async fn thoughts(&self, status: ThoughtStatus) -> Kept<Vec<Thought>>;
    async fn move_thought(&self, thought_id: &str, from: &[ThoughtStatus], to: ThoughtStatus, end: Option<&End>) -> Kept;
    async fn counts(&self) -> Kept<Counts>;

    async fn say(&self, message: &ChatMessage) -> Kept;
    /// The newest `most` of a channel, or those before a moment.
    async fn talk(&self, channel_id: &str, before: Option<At>, most: usize) -> Kept<Talk>;

    /// Signs the entry and joins it to the one before. Returns its id.
    async fn audit(&self, event: &AuditEvent) -> Kept<String>;
    async fn audit_whole(&self) -> Kept<bool>;

    async fn identity(&self) -> Kept<Option<Identity>>;
    async fn keep_identity(&self, identity: &Identity) -> Kept<Recorded>;
    async fn profile(&self, user_id: &str) -> Kept<Option<Profile>>;
    async fn keep_profile(&self, profile: &Profile) -> Kept<Recorded>;
}
