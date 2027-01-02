//! The agent's mind in Rust: a message is taken in, weighed, drafted, judged by the conscience and answered.
//!
//! It knows the world through four traits. [`Door`](ciris_units::Door) leads to the node's adapters: each question to a model goes through it, and
//! the node signs what was answered. [`Store`](store::Store) keeps tasks, thoughts, the chat and the audit entries. [`Node`](node::Node) says who
//! calls, what forbids to act, and how the node is attested. [`Clock`](node::Clock) gives times and ids. No node, no SQL and no HTTP client is in
//! this crate, so all of it is built and tested in seconds (`tests/border.rs` holds that).
//!
//! ```text
//! face  ->  intake  ->  Store; wakes live
//! live  ->  scene  ->  blocks  ->  thought { ask(pdma) and ask(idma); ask(drafter); checks::review }  ->  act  ->  Store, Waiting
//! ```
//!
//! What it says and how it judges is the Python agent's (`ciris_engine/`), held to recordings of it (`tests/recorded/`, `tests/differences.json`).

// Each of the three derives what its types are for, in one place.
/// What is kept or sent as JSON, by the Python's names. A member nobody knows is an error, not a silence.
macro_rules! data { ($($item:item)*) => { $(
    #[derive(Clone, Debug, PartialEq, serde::Serialize, serde::Deserialize)]
    #[serde(rename_all = "snake_case", deny_unknown_fields)]
    $item
)* } }
/// Words of a closed list.
macro_rules! words { ($($item:item)*) => { $(
    #[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, serde::Serialize, serde::Deserialize)]
    #[serde(rename_all = "snake_case")]
    $item
)* } }
/// What stays within the program.
macro_rules! plain { ($($item:item)*) => { $(
    #[derive(Clone, Debug, PartialEq)]
    $item
)* } }
/// The body of a part nobody has written yet: in tests the simple one given here, in the program none.
macro_rules! stub {
    ($body:expr) => {
        if cfg!(feature = "testing") { $body } else { todo!() }
    };
}

pub mod act;
pub mod ask;
pub mod blocks;
pub mod checks;
pub mod digest;
pub mod drafter;
pub mod face;
pub mod idma;
pub mod intake;
pub mod keys;
pub mod live;
pub mod node;
pub mod pdma;
pub mod read;
pub mod results;
pub mod rows;
pub mod scene;
pub mod shards;
pub mod store;
#[cfg(feature = "testing")]
pub mod testing;
pub mod thought;
pub mod types;
pub mod who;

use std::sync::Arc;
use std::time::Duration;

use ciris_texts::Lang;
use ciris_units::Door;
use tokio::sync::{Notify, Semaphore, watch};

use crate::node::{Clock, Node};
use crate::store::Store;
use crate::types::{Hold, Text};

/// What the owner set; nothing in it changes while the brain runs.
pub struct Settings {
    /// Of which template an agent is made that has no identity yet (`default`).
    pub template: String,
    pub language: Lang,
    /// The owner's time zone (`Africa/Addis_Ababa`).
    pub zone: Option<String>,
    /// Where the owner is, in their own words (`Ethiopia`, `ET`): whose emergency numbers come first. The first of `CIRIS_USER_COUNTRY` and the
    /// parts of `CIRIS_USER_LOCATION` that [`ciris_texts::standing::Country::of`] knows.
    pub country: Option<String>,
    /// How long a request waits for its answer. `None`: as long as the models on offer may take.
    pub interact: Option<Duration>,
}

/// All a brain is made of.
pub struct Parts {
    pub door: Arc<dyn Door>,
    pub store: Arc<dyn Store>,
    pub node: Arc<dyn Node>,
    pub clock: Arc<dyn Clock>,
    pub settings: Settings,
}

#[expect(dead_code, reason = "`live` and `face` are not written yet")]
pub struct Brain {
    pub(crate) parts: Parts,
    pub(crate) waiting: intake::Waiting,
    /// Something is to be thought about.
    pub(crate) wake: Notify,
    /// One for each question that may be with a model at the same time.
    pub(crate) places: Semaphore,
    /// What the brain itself holds still for (`Starting`, `NotAttested`, ..). `None`: it works.
    pub(crate) hold: watch::Sender<Option<Hold>>,
    pub(crate) life: live::Life,
}

/// Questions that may be with a model at the same time, of all thoughts together.
pub const PLACES: usize = 4;

impl Brain {
    #[must_use]
    pub fn new(parts: Parts) -> Arc<Brain> {
        Arc::new(Brain {
            parts,
            waiting: intake::Waiting::default(),
            wake: Notify::new(),
            places: Semaphore::new(PLACES),
            hold: watch::Sender::new(Some(Hold::Starting)),
            life: live::Life::default(),
        })
    }
}

/// What the Python agent does and this one does not do yet: a word, and a sentence for the person. Health, status and the log say it.
pub const NOT_BUILT: &[(Text, Text)] = &[
    ("other_people", "Only the owner can talk to this agent."),
    ("pictures", "Pictures are not looked at."),
    ("channels", "It answers in the app only, in no other channel."),
    ("wakeup", "Templates that ask for the wakeup ritual are not started."),
    ("signed_rules", "An agent under signed rules is not started, because the rules could not be kept."),
    ("python_homes", "A home that the Python agent has used is not opened."),
    ("tools", "It has no tools."),
    ("memory", "It remembers the conversation, and nothing beyond it."),
    ("deferral_class", "What it hands to a person is not sorted by subject."),
];
