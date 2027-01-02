//! What only the node can say, and the clock.

use async_trait::async_trait;
use uuid::Uuid;

use crate::types::*;

plain! {
    pub enum CallerRefusal { NoSession, NotTheOwner, NoOwner, CannotTell(String) }
}

#[async_trait]
pub trait Node: Send + Sync {
    /// Whose session this request has.
    async fn caller(&self, headers: &axum::http::HeaderMap) -> Result<Person, CallerRefusal>;
    /// All that forbids to act at this moment: a halt first, then the owner's stop, then that there is no owner, then the rest. What cannot be read
    /// stands. Read again before every act, never remembered.
    async fn holds(&self) -> Vec<Hold>;
    /// `audit` is false in it: whoever asks puts [`crate::store::Store::audit_whole`] there.
    async fn attest(&self) -> Result<Attestation, String>;
    /// Sends the signed request to a Wise Authority. What fails is a row that says so.
    async fn ask_wise_authority(&self, deferral_id: &str, reason_sha256: &str) -> RequestRow;
}

pub trait Clock: Send + Sync {
    fn now(&self) -> At;
    fn id(&self) -> Uuid;
}

/// The machine's own.
pub struct Now;

impl Clock for Now {
    fn now(&self) -> At {
        chrono::Utc::now()
    }
    fn id(&self) -> Uuid {
        Uuid::new_v4()
    }
}
