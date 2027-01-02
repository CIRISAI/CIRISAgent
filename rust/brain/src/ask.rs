//! Asking a model. The only place that calls [`Door::model`](ciris_units::Door::model).
#![allow(unused)]

use std::sync::Mutex;
use std::time::Duration;

use ciris_texts::Lang;
use ciris_units::{Asker, Form, Message, ModelAsk, Purpose, Refusal, Role, Row, UnitInfo, Usage};
use tokio::sync::Semaphore;
use tokio::time::Instant;

use crate::Parts;
use crate::types::*;

plain! {
    /// A part of a message to the model. `id`: the Python's name for it. `glue` stands before the text and belongs to no part.
    pub struct Segment { pub id: String, pub glue: Text, pub text: String }
    pub struct Said { pub role: Role, pub segments: Vec<Segment> }
    pub enum AskError {
        /// There is no time left.
        Late,
        Refused(Refusal),
        /// The model stopped at its limit of tokens.
        CutShort,
        /// Two answers could not be read. In the words of the last fault.
        Unread(String),
    }
}

impl Segment {
    pub fn new(id: impl Into<String>, glue: Text, text: impl Into<String>) -> Segment {
        Segment { id: id.into(), glue, text: text.into() }
    }
}

impl Said {
    /// As the model gets it.
    #[must_use]
    pub fn text(&self) -> String {
        self.segments.iter().flat_map(|s| [s.glue, s.text.as_str()]).collect()
    }
}

pub type Prompted = Result<Vec<Said>, NoText>;

/// A form a model fills in. [`crate::read`] has each of them.
pub trait Reply: Sized + Send + 'static {
    /// `EthicalDMAResult`
    const NAME: Text;
    const MOST_TOKENS: u32;
    /// Takes and refuses what pydantic does, and says what is wrong as it does. `mend`: a lost first `{` is put back.
    fn read(text: &str, mend: bool) -> Result<Self, String>;
}

/// How often a question is asked, and how long for each time.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Try {
    pub patience: Duration,
    pub times: u8,
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Budget {
    pub evaluator: Try,
    pub drafter: Try,
    pub shard: Try,
    /// For a whole thought.
    pub thought: Duration,
    /// For a request that waits for its answer.
    pub interact: Duration,
}

impl Budget {
    /// From where the models are (on this machine, far away, slow). `interact`: what the owner set instead.
    #[must_use]
    pub fn of(units: &[UnitInfo], interact: Option<Duration>) -> Budget {
        stub!({
            let patient = |seconds, times| Try { patience: Duration::from_secs(seconds), times };
            Budget {
                evaluator: patient(90, 3),
                drafter: patient(90, 1),
                shard: patient(45, 4),
                thought: Duration::from_secs(190),
                interact: interact.unwrap_or(Duration::from_secs(195)),
            }
        })
    }
}

/// What the questions of one thought have cost and left behind.
#[derive(Clone, Debug, Default)]
pub struct Spent {
    pub usage: Usage,
    /// The node's signed rows of what was answered.
    pub rows: Vec<Row>,
    pub models: Vec<String>,
}

/// What the questions of one thought have in common.
pub struct Asking<'a> {
    pub p: &'a Parts,
    pub places: &'a Semaphore,
    pub budget: &'a Budget,
    pub thought_id: &'a str,
    pub task_id: &'a str,
    /// When the thought ends, whatever is still open.
    pub until: Instant,
    pub spent: &'a Mutex<Spent>,
}

/// What a form cannot say by itself (an act that is not on offer). `Err`: the answer counts as unread, for this reason.
pub type Fits<'f, T> = &'f (dyn Fn(&T) -> Result<(), String> + Sync);

/// Asks until an answer can be read, or until asking again makes no sense.
pub async fn ask<T: Reply>(a: &Asking<'_>, tries: Try, said: &[Said], fits: Fits<'_, T>) -> Result<(T, Row), AskError> {
    stub!({
        let schema = ciris_texts::schema(T::NAME).ok_or_else(|| AskError::Unread(format!("no form {}", T::NAME)))?;
        let ask = ModelAsk {
            model: None,
            messages: said.iter().map(|s| Message::new(s.role, s.text())).collect(),
            form: Form::Object { name: T::NAME.into(), schema: schema.into() },
            most_tokens: T::MOST_TOKENS,
            temperature: 0.0,
            seed: None,
        };
        let asker = Asker::Agent { thought: a.thought_id.into(), task: Some(a.task_id.into()), purpose: Purpose::Thinking };
        let patience = tries.patience.as_millis().try_into().unwrap_or(u64::MAX);
        let (answer, captures) = a.p.door.model(&ask, asker, patience).await.map_err(AskError::Refused)?;
        let read = T::read(&answer.text, false).and_then(|t| fits(&t).map(|()| t)).map_err(AskError::Unread)?;
        let row = captures.last().map_or_else(|| Row::Unsigned(ciris_units::Unsigned::NothingCameBack), |c| c.row.clone());
        a.spent.lock().unwrap_or_else(|e| e.into_inner()).rows.push(row.clone());
        Ok((read, row))
    })
}
