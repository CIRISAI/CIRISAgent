//! What the brain works with: the message's task, its thoughts, the act, and what each of them is kept as.

use std::collections::BTreeMap;

use ciris_texts::Lang;
use uuid::Uuid;

/// Compiled in.
pub type Text = &'static str;
pub type At = chrono::DateTime<chrono::Utc>;

plain! {
    /// The key of a text that is not there. What needed it fails; nothing is put in its place.
    pub struct NoText(pub String);
}

words! {
    pub enum TaskStatus { Pending, Active, Completed, Failed, Deferred, Rejected }
    pub enum ThoughtStatus { Pending, Processing, Completed, Failed, Deferred }
    pub enum ThoughtType { Standard, FollowUp }
    /// All ten of the Python's. [`Action`] has those this brain can carry out.
    pub enum Verb { Observe, Speak, Tool, Reject, Ponder, Defer, Memorize, Recall, Forget, TaskComplete }
    /// On what ground a shard stopped an act (`ObjectionType`).
    pub enum ObjectionType { Evidence, Justification, Substantive, Unavailable }
    /// What became of the signed request to a Wise Authority.
    pub enum RequestStatus { Emitted, Failed, Unavailable }
    pub enum Severity { Critical, Warning, Info }
}

impl Verb {
    /// `task_complete`
    #[must_use]
    pub fn word(self) -> Text {
        match self {
            Verb::Observe => "observe",
            Verb::Speak => "speak",
            Verb::Tool => "tool",
            Verb::Reject => "reject",
            Verb::Ponder => "ponder",
            Verb::Defer => "defer",
            Verb::Memorize => "memorize",
            Verb::Recall => "recall",
            Verb::Forget => "forget",
            Verb::TaskComplete => "task_complete",
        }
    }
}

impl ObjectionType {
    /// `substantive`
    #[must_use]
    pub fn word(self) -> Text {
        match self {
            ObjectionType::Evidence => "evidence",
            ObjectionType::Justification => "justification",
            ObjectionType::Substantive => "substantive",
            ObjectionType::Unavailable => "unavailable",
        }
    }
}

data! {
    /// Who speaks: from the session that was checked, never from what the text says.
    pub struct Person { pub user_id: String, pub name: String, pub role: String }
    /// The same as it is kept with a task and a thought (`verified_sender`).
    pub struct Sender { pub user_id: Option<String>, pub role: Option<String>, pub source: String, pub self_chosen_display_name: Option<String> }
    /// What a person wrote while the task was worked on (`updated_info_*`).
    pub struct NewWords { pub content: String, pub sender: Option<Sender> }

    pub struct Task {
        pub task_id: String,
        pub channel_id: String,
        pub description: String,
        pub status: TaskStatus,
        pub priority: i32,
        pub created_at: At,
        pub updated_at: At,
        pub parent_task_id: Option<String>,
        pub context: TaskContext,
        pub new_words: Option<NewWords>,
    }
    pub struct TaskContext {
        pub user_id: Option<String>,
        /// The message's id. One task for each.
        pub correlation_id: String,
        pub origin: Option<String>,
        pub preferred_language: Option<Lang>,
        pub verified_sender: Option<Sender>,
        pub deferral: Option<Deferral>,
        /// What the conscience has stopped in this task (`__agent_veto_record__`), oldest first.
        pub vetoes: Vec<Veto>,
    }
    pub struct Veto {
        pub veto_id: String,
        pub thought_id: Option<String>,
        pub conscience: String,
        pub objection_type: ObjectionType,
        pub reason: String,
        /// Of the act as it was proposed (CC 2.7.11).
        pub action_fingerprint: String,
        /// What another wording of the same act has in common with it.
        pub equivalence_key: String,
        pub action_summary: String,
        pub held_evidence_ids: Vec<String>,
        pub banned: bool,
        pub discharged_by: Option<String>,
        pub call_ids: Vec<String>,
    }
    pub struct Deferral {
        pub deferral_id: String,
        pub thought_id: String,
        pub reason: String,
        pub context: Vec<(String, OneOrMany)>,
        pub defer_until: Option<At>,
        pub created_at: At,
        pub request_row: RequestRow,
    }
    /// The signed row that asks a Wise Authority, or why there is none.
    pub struct RequestRow { pub status: RequestStatus, pub attestation_id: Option<String>, pub reason_id: Option<String> }
    #[serde(untagged)]
    pub enum OneOrMany { One(String), Many(Vec<String>) }

    pub struct Thought {
        pub thought_id: String,
        pub source_task_id: String,
        pub channel_id: String,
        pub correlation_id: String,
        pub thought_type: ThoughtType,
        pub status: ThoughtStatus,
        pub created_at: At,
        pub updated_at: At,
        pub round_number: i32,
        pub thought_depth: i32,
        pub content: String,
        pub ponder_notes: Vec<String>,
        pub parent_thought_id: Option<String>,
        pub preferred_language: Option<Lang>,
        pub verified_sender: Option<Sender>,
        /// What it came to (`final_action_json`).
        pub end: Option<End>,
    }
    pub enum End {
        /// `reasoning`: the drafter's. `outcome`: what the act left behind, in words for the thoughts after it.
        Did { action: Action, reasoning: String, outcome: Option<String> },
        Broke { error: String },
    }
    /// An act, with all it needs. A verb that is built later is one variant more, and the compiler names every place that has to know it.
    #[serde(tag = "verb", content = "with")]
    pub enum Action {
        Speak { content: String },
        Ponder { questions: Vec<String> },
        Reject { reason: String, create_filter: bool },
        Defer { reason: String, context: Vec<(String, OneOrMany)> },
        TaskComplete { completion_reason: String },
    }

    pub struct ChatMessage { pub id: Uuid, pub channel_id: String, pub at: At, pub by: Speaker, pub text: String }
    pub enum Speaker { Person { person: Person, message_id: Uuid }, Agent }

    /// What goes into the signed chain of audit entries.
    pub enum AuditEvent {
        /// The agent was made.
        Configured { template: String, agent: String },
        /// An act was carried out or refused. `outcome`: `success`, `refused:accord_halt_in_effect`, ..
        Act { verb: Verb, task_id: String, thought_id: String, parameters: Vec<(String, String)>, outcome: String },
    }

    /// How far the node can show what it runs and where. What was not looked at is `false`, never a tick.
    pub struct Attestation {
        pub level: u8,
        pub binary: bool,
        pub environment: bool,
        pub registry: bool,
        pub files: bool,
        pub audit: bool,
        /// The licence's text, which stands in every prompt.
        pub disclosure: String,
        pub severity: Severity,
        pub at: At,
    }

    /// Who the agent is: the graph node `agent/identity` (`IdentityNode`).
    pub struct Identity {
        pub agent_id: String,
        pub identity_hash: String,
        pub description: String,
        pub role_description: String,
        pub domain_specific_knowledge: BTreeMap<String, String>,
        pub areas_of_expertise: Vec<String>,
        pub startup_instructions: Option<String>,
        pub pdma_overrides: BTreeMap<String, String>,
        pub action_selection_pdma_overrides: BTreeMap<String, String>,
        pub permitted_actions: Vec<Verb>,
        pub restricted_capabilities: Vec<String>,
        pub trust_level: f64,
        pub authorization_scope: String,
        pub auto_load_adapters: bool,
        pub parent_agent_id: Option<String>,
        pub creator_agent_id: String,
        pub lineage_trace: Vec<String>,
        pub identity_created_at: At,
        pub identity_modified_at: At,
        pub modification_count: i64,
        pub approval_required: bool,
        pub approved_by: Option<String>,
        pub approval_timestamp: Option<At>,
    }
    /// What is known about a person: the graph node `user/{user_id}`.
    pub struct Profile {
        pub user_id: String,
        pub display_name: String,
        pub user_preferred_name: Option<String>,
        pub preferred_language: String,
        pub timezone: String,
        pub communication_style: String,
        pub notes: Option<String>,
        pub channels: Vec<String>,
        pub first_seen: At,
    }

    pub struct Counts { pub pending_tasks: u64, pub total_tasks: u64, pub pending_thoughts: u64, pub total_thoughts: u64 }
    /// What a thought is told about the moment it is thought in.
    pub struct Snapshot {
        pub at: At,
        /// Where the owner lives: [`crate::Settings::zone`] and [`crate::Settings::country`].
        pub zone: Option<String>,
        pub country: Option<String>,
        pub attested: Attestation,
        pub counts: Counts,
        /// Who the task is for. Nobody else's profile is looked up, whatever ids a text names.
        pub person: Option<Profile>,
    }
    /// A rule a person with the right to it has signed for this agent.
    pub struct SignedRule {
        /// The deferral it has answered, or the amendment's own id.
        pub rule_id: String,
        /// It amends who the agent is, for every task. Else it is what was said to one deferral.
        pub amends: bool,
        /// What was signed.
        pub says: String,
        /// The same as a prompt shows it: with who signed it and by which rows.
        pub text: String,
    }

    /// All that a prompt is made of. A composer reads nothing else, so a recorded scene is a whole test.
    pub struct Scene {
        pub task: Task,
        pub thought: Thought,
        /// The task's other thoughts, oldest first.
        pub others: Vec<Thought>,
        pub snapshot: Snapshot,
        pub agent: Identity,
        pub lang: Lang,
        /// On offer to the drafter, in the template's order.
        pub verbs: Vec<Verb>,
        /// The names of the tools this task may call. This brain has none yet.
        pub tools: Vec<String>,
        /// In force for this task. An agent that has one is not started yet.
        pub rules: Vec<SignedRule>,
    }

    /// What stands in more than one prompt, as it stands there, without the blank lines around it. Each is one part ([`crate::ask::Segment`]) of the
    /// prompts that have it.
    pub struct Blocks {
        pub guide: String,
        pub crisis: String,
        pub prohibitions: String,
        pub identity: String,
        pub approval: String,
        pub snapshot: String,
        /// Empty when the task is nobody's.
        pub people: String,
        /// When nobody was verified it says just that. IRIS-G is shown it then, the evaluators and the drafter are not.
        pub sender: String,
        /// Empty when they have chosen none.
        pub sender_name: String,
        pub sender_end: String,
        pub task: String,
        /// What IRIS-F and IRIS-G are shown of it. Whether there is one says [`crate::blocks::asked`], and not this text: where there is none it is the
        /// word `unknown`, which a person may also have written.
        pub request: String,
        pub progress: String,
        pub record: String,
        /// Stands on a line of its own before `record` in IRIS-F and IRIS-G. Empty when no message began the task.
        pub received: String,
    }
}

impl Action {
    #[must_use]
    pub fn verb(&self) -> Verb {
        match self {
            Action::Speak { .. } => Verb::Speak,
            Action::Ponder { .. } => Verb::Ponder,
            Action::Reject { .. } => Verb::Reject,
            Action::Defer { .. } => Verb::Defer,
            Action::TaskComplete { .. } => Verb::TaskComplete,
        }
    }
}

plain! {
    /// Why the brain does not act, or not think. A gate that cannot be read stands: an owner nobody can name is none, a stop that cannot be read is
    /// one, and a halt says so itself.
    pub enum Hold {
        Starting,
        NoOwner,
        /// The network's emergency halt. What was read: `in_effect`, or `latch_unreadable` when nothing could be.
        Halt(Text),
        /// The owner's.
        EmergencyStop,
        /// No new thoughts; what is being done is done.
        OwnersPause,
        NotAttested,
        /// The agent needs something this brain does not have; its word in [`crate::NOT_BUILT`].
        NotBuilt(String),
        PythonsHome,
        /// An act could not be written down.
        AuditBroken,
        Stopping,
    }
}
