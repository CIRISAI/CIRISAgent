//! The first question of a thought: whose interests the answer touches, whether it is real, whether it is this agent's to give.
#![allow(unused)]

use ciris_units::Role;

use crate::ask::{Prompted, Said, Segment};
use crate::types::*;

pub fn pdma(s: &Scene, b: &Blocks) -> Prompted {
    stub!(Ok(vec![Said { role: Role::User, segments: vec![Segment::new("pdma", "", "pdma")] }]))
}
