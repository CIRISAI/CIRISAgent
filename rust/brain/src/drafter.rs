//! The question that makes the draft: which act, and in which words.
#![allow(unused)]

use ciris_units::Role;

use crate::ask::{Prompted, Said, Segment};
use crate::results::{EthicalDMAResult, IDMAResult};
use crate::types::*;

/// `again`: what the conscience said against the last draft. Without it its slot takes the vetoes of the task, if there are any.
pub fn drafter(s: &Scene, b: &Blocks, weighed: &EthicalDMAResult, read: &IDMAResult, again: Option<&str>) -> Prompted {
    stub!(Ok(vec![Said { role: Role::User, segments: vec![Segment::new("drafter", "", "drafter")] }]))
}
