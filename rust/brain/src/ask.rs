//! Asking a model. The only place that calls [`Door::model`](ciris_units::Door::model).
//!
//! A question has one or a few tries. A try is one question, a second one where the answer cannot be read, and both again after a wait
//! where the service only wants time. What each refusal means for that stands in [`Waited::next`] and [`may_do_better`]. In the Python
//! these are the loop over the tries (`logic/dma/dma_executor.py`), the bus (`logic/buses/llm_bus.py`) and the client
//! (`logic/services/runtime/llm_service/service.py`).

use std::fmt;
use std::net::IpAddr;
use std::sync::{Mutex, PoisonError};
use std::time::Duration;

use ciris_units::{
    Asker, Form, MODEL_TOOL, Message, ModelAnswer, ModelAsk, OwnersModel, Purpose, Refusal, Role, Row, UnitInfo, Unsigned, Usage, Whose,
    reason,
};
use tokio::sync::Semaphore;
use tokio::time::{Instant, sleep_until, timeout_at};
use uuid::Uuid;

use crate::Parts;
use crate::keys::hide_keys;
use crate::read::correction;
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
    /// As the model gets it: without a key somebody typed, and without the marks `⟦` `⟧` of a block that is withheld from a judge. Those
    /// stand in `glue` alone, so that no text can open or close such a block.
    #[must_use]
    pub fn text(&self) -> String {
        let written = |s: &Segment| format!("{}{}", s.glue, hide_keys(&s.text).replace('⟦', "[").replace('⟧', "]"));
        self.segments.iter().map(written).collect()
    }
}

impl fmt::Display for AskError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            AskError::Late => f.write_str("nobody answered in time"),
            AskError::Refused(no) => no.fmt(f),
            AskError::CutShort => f.write_str("the answer ended at its limit of tokens"),
            AskError::Unread(fault) => write!(f, "the answer could not be read: {}", fault.replace('\n', "; ")),
        }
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
    /// From where the model is that is asked first. `interact`: what the owner set instead.
    #[must_use]
    pub fn of(units: &[UnitInfo], interact: Option<Duration>) -> Budget {
        let patient = |seconds, times| Try { patience: Duration::from_secs(seconds), times };
        let (evaluator, shard, thought, request) = match first_address(units).map_or(Place::Far, |address| place(&address)) {
            Place::Far => (patient(90, 3), patient(45, 4), 190, 195),
            Place::Slow => (patient(120, 3), patient(90, 2), 290, 295),
            // A machine of one's own does one thing at a time: a second try would stand in line behind the first.
            Place::Near => (patient(300, 1), patient(240, 1), 890, 900),
        };
        let interact = interact.filter(|set| !set.is_zero()).unwrap_or(Duration::from_secs(request));
        let thought = Duration::from_secs(thought).min(interact);
        Budget { evaluator, drafter: Try { times: 1, ..evaluator }, shard, thought, interact }
    }
}

enum Place {
    Near,
    Far,
    Slow,
}

/// The address of the owner's model that the node asks first: the lowest rank, and of those the first name.
fn first_address(units: &[UnitInfo]) -> Option<String> {
    let settings = units.iter().filter(|unit| unit.tools.iter().any(|tool| tool.name == MODEL_TOOL)).flat_map(|unit| &unit.settings);
    let models = settings.filter_map(|setting| match serde_json::from_value::<OwnersModel>(setting.value.clone()) {
        Ok(model) => Some((model.rank, &setting.name, model.address)),
        Err(_) => {
            tracing::warn!(model = setting.name, "the setting of this model cannot be read");
            None
        }
    });
    models.min().map(|(_, _, address)| address)
}

/// By the address alone, as `config/llm_budget.py:70` tells them apart.
fn place(address: &str) -> Place {
    const SERVICES: [&str; 10] = [
        "ciris.ai",
        "ciris-services",
        "openrouter.ai",
        "together.xyz",
        "openai.com",
        "anthropic.com",
        "googleapis.com",
        "groq.com",
        "mistral.ai",
        "fireworks.ai",
    ];
    // One that was pasted may still have its line end, which the Python's `urlparse` leaves out.
    let address = address.to_lowercase().replace(['\t', '\r', '\n'], "");
    if address.contains("deepinfra.com") {
        return Place::Slow;
    }
    let authority = address.split_once("://").map_or(address.as_str(), |(_, rest)| rest).split(['/', '?', '#']).next().unwrap_or_default();
    let host_and_port = authority.rsplit('@').next().unwrap_or_default();
    let (host, port) = match host_and_port.strip_prefix('[').and_then(|v6| v6.split_once(']')) {
        Some((host, rest)) => (host, rest.strip_prefix(':')),
        None => host_and_port.split_once(':').map_or((host_and_port, None), |(host, port)| (host, Some(port))),
    };
    let own = |ip: IpAddr| match ip.to_canonical() {
        IpAddr::V4(ip) => {
            let shared = ip.octets()[0] == 100 && ip.octets()[1] & 0xC0 == 64; // 100.64.0.0/10: Tailscale and its like
            shared || ip.is_private() || ip.is_loopback() || ip.is_link_local() || ip.is_unspecified()
        }
        IpAddr::V6(ip) => ip.is_loopback() || ip.is_unique_local() || ip.is_unicast_link_local() || ip.is_unspecified(),
    };
    let near = host == "localhost" || host.ends_with(".localhost") || host.ends_with(".local") || host.parse().is_ok_and(own);
    // The ports at which Ollama, LM Studio, vLLM and llama.cpp answer, at a name only this network knows.
    let near = near || !host.contains('.') && matches!(port.map(str::parse::<u16>), Some(Ok(11434 | 1234 | 8000 | 8080)));
    if near && !SERVICES.iter().any(|service| address.contains(service)) { Place::Near } else { Place::Far }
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

/// A try with less time than this is over before a model has answered (`config/llm_budget.py:222`).
const LEAST: Duration = Duration::from_secs(10);

/// The node says by itself when a question's time is over, but first it signs what it was answered until then, for up to 20 seconds
/// (`SIGN_WITHIN` in its `units/door.rs`). One that has not come back after this long will not.
const SIGNING: Duration = Duration::from_secs(25);

/// Asks until an answer can be read, or until asking again makes no sense.
pub async fn ask<T: Reply>(a: &Asking<'_>, tries: Try, said: &[Said], fits: Fits<'_, T>) -> Result<(T, Row), AskError> {
    let schema = ciris_texts::schema(T::NAME).unwrap_or_else(|| panic!("the texts have no form {}", T::NAME));
    let question = ModelAsk {
        model: None,
        messages: said.iter().map(|said| Message::new(said.role, said.text())).collect(),
        form: Form::Object { name: T::NAME.into(), schema: schema.into() },
        most_tokens: T::MOST_TOKENS,
        temperature: 0.0,
        seed: None,
    };
    let (mut last, mut full) = (AskError::Late, Waited::default());
    for n in 1..=tries.times {
        let now = Instant::now();
        if a.until.saturating_duration_since(now) < tries.patience.min(LEAST) {
            break;
        }
        match a.once(&question, a.until.min(now + tries.patience), fits, &mut full).await {
            Ok(answer) => return Ok(answer),
            Err(no) => {
                tracing::warn!(form = T::NAME, thought = a.thought_id, "try {n} of {}: {no}", tries.times);
                last = no;
            }
        }
        if !may_do_better(&last) {
            break;
        }
    }
    Err(last)
}

/// Whether another try can end otherwise (`conscience/transport.py:166`). One that waited for its service in vain cannot, unless it was for
/// requests under way, which end by themselves. Neither can one the node itself refused.
fn may_do_better(no: &AskError) -> bool {
    use reason::*;
    let AskError::Refused(no) = no else { return true };
    let in_vain = [RATE_LIMITED, FAULT, UNREACHABLE, SPENDING_LIMIT, KEY_REFUSED, NO_SUCH_MODEL, TOO_LONG, FILTERED];
    no.whose != Whose::Node && !in_vain.contains(&no.reason.as_str())
}

impl Asking<'_> {
    /// One try: asks, and asks again as long as the service only wants time. It gives its place to others while it waits. `full`: the
    /// waits for requests under way, which a try goes on with where the one before it stopped.
    async fn once<T: Reply>(
        &self,
        question: &ModelAsk,
        until: Instant,
        fits: Fits<'_, T>,
        full: &mut Waited,
    ) -> Result<(T, Row), AskError> {
        let mut busy = Waited::default();
        loop {
            let Ok(Ok(place)) = timeout_at(until, self.places.acquire()).await else { return Err(AskError::Late) };
            let no = match self.twice(question, until, fits).await {
                Err(AskError::Refused(no)) => no,
                done => return done,
            };
            drop(place);
            let waited = if no.reason == reason::IN_FLIGHT_BUDGET { &mut *full } else { &mut busy };
            let Some(wait) = waited.next(&no, until) else { return Err(AskError::Refused(no)) };
            tracing::warn!(form = T::NAME, thought = self.thought_id, "asks again in {:.1} s: {no}", wait.as_secs_f64());
            let then = Instant::now() + wait;
            sleep_until(then.min(until)).await;
            if then >= until {
                return Err(AskError::Late);
            }
        }
    }

    /// The question, and where its answer cannot be read a second one that says why. What is still unread then, and has only lost its first
    /// `{`, gets that back. The last answer that came is the one that counts, also where the second question got none (`service.py:297`,
    /// `:2318`).
    async fn twice<T: Reply>(&self, question: &ModelAsk, until: Instant, fits: Fits<'_, T>) -> Result<(T, Row), AskError> {
        let read = |answer: &ModelAnswer, mend| match answer.finish.as_deref() {
            Some("length" | "max_tokens") => Err(AskError::CutShort),
            _ => T::read(&answer.text, mend).and_then(|form| fits(&form).map(|()| form)).map_err(AskError::Unread),
        };
        let (first, row) = self.answer(question, until).await?;
        let fault = match read(&first, false) {
            Err(AskError::Unread(fault)) => fault,
            done => return done.map(|form| (form, row)),
        };
        tracing::warn!(form = T::NAME, thought = self.thought_id, "asks a second time: {}", fault.replace('\n', "; "));
        let mut again = question.clone();
        again.messages.push(Message::new(Role::Assistant, first.text.as_str()));
        again.messages.push(Message::new(Role::User, correction(T::NAME, &first.text, &fault)));
        match self.answer(&again, until).await {
            Ok((second, row)) => read(&second, true).map(|form| (form, row)),
            Err(no) => read(&first, true).map(|form| (form, row)).map_err(|_| no),
        }
    }

    /// One question through the door. What it cost is written down, whatever came of it. A node that hangs costs this try alone.
    async fn answer(&self, question: &ModelAsk, until: Instant) -> Result<(ModelAnswer, Row), AskError> {
        let asker = Asker::Agent { thought: self.thought_id.into(), task: Some(self.task_id.into()), purpose: Purpose::Thinking };
        let patience = until.saturating_duration_since(Instant::now()).as_millis().try_into().unwrap_or(u64::MAX);
        let Ok(came) = timeout_at((until + SIGNING).min(self.until), self.p.door.model(question, asker, patience)).await else {
            tracing::warn!(thought = self.thought_id, "the node has not come back from a question");
            return Err(AskError::Late);
        };
        let captures = came.as_ref().map_or_else(|no| &no.captures, |(_, captures)| captures);
        let row = captures.last().map_or(Row::Unsigned(Unsigned::NothingCameBack), |capture| capture.row.clone());
        let mut spent = self.spent.lock().unwrap_or_else(PoisonError::into_inner);
        spent.rows.extend(captures.iter().map(|capture| capture.row.clone()));
        match came {
            Ok((answer, _)) => {
                spent.usage.asked = spent.usage.asked.saturating_add(answer.usage.asked);
                spent.usage.answered = spent.usage.answered.saturating_add(answer.usage.answered);
                if !spent.models.contains(&answer.served_as) {
                    spent.models.push(answer.served_as.clone());
                }
                Ok((answer, row))
            }
            Err(no) if no.reason == reason::LATE => Err(AskError::Late),
            Err(no) => Err(AskError::Refused(no)),
        }
    }
}

/// How often a service has been waited for, and since when.
#[derive(Default)]
struct Waited {
    times: i32,
    since: Option<Instant>,
}

impl Waited {
    /// How long to wait before asking again. `None`: it does not help, or has been tried long enough. Each wait has some chance in it, so
    /// that questions which were refused together do not come back together.
    fn next(&mut self, no: &Refusal, until: Instant) -> Option<Duration> {
        let seconds = Duration::from_secs_f64;
        let chance = f64::from(Uuid::new_v4().as_fields().0) / f64::from(u32::MAX);
        let told = no.retry_after_ms.map(Duration::from_millis);
        let now = Instant::now();
        let waited = now - *self.since.get_or_insert(now);
        self.times += 1;
        match no.reason.as_str() {
            // What is under way has to end first. That takes longer each time: 2, 4, 8 … 60 seconds or up to half less, or what the service
            // names. Ten seconds are left for the question after it (`provider_limits.py:260`, `llm_bus.py:1122`, `:1184`).
            reason::IN_FLIGHT_BUDGET => {
                let most = 2f64.powi(self.times).min(60.0);
                let wait = told.map_or(seconds((most / 2.0 * (1.0 + chance)).max(2.0)), |told| told.max(seconds(most * chance)));
                let left = (until - now).saturating_sub(LEAST);
                let may = self.times <= 12 && wait <= left && waited + wait <= seconds(300.0);
                may.then(|| left.min(wait + wait.min(seconds(2.0)).mul_f64(chance)))
            }
            // 5 to 7 seconds, or what the service names and a little more. The last wait takes what is left of the 90 (`llm_bus.py:852`).
            // What the node itself refuses is asked again only where it names a time.
            r if [reason::RATE_LIMITED, reason::FAULT, reason::UNREACHABLE].contains(&r) || no.whose == Whose::Node && told.is_some() => {
                let left = seconds(90.0).saturating_sub(waited);
                let wait = told.map_or(seconds(5.0), |told| told.saturating_add(seconds(0.5))).saturating_add(seconds(2.0 * chance));
                (self.times <= 9 && !left.is_zero()).then_some(wait.min(left.max(seconds(0.5))))
            }
            _ => None,
        }
    }
}
