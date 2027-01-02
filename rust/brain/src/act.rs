//! Carries out what the review has let through, writes it down, and makes the thought that follows.
#![allow(unused)]

use crate::Parts;
use crate::checks::Reviewed;
use crate::intake::Waiting;
use crate::types::*;

plain! {
    pub enum Acted {
        Done,
        /// Something forbids it. The thought waits.
        Refused(Hold),
        Broke(String),
    }
}

/// Once begun it is never cut off.
pub async fn act(p: &Parts, w: &Waiting, s: &Scene, r: Reviewed) -> Acted {
    stub!(Acted::Done)
}
