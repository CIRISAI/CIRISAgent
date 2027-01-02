//! The other first question: what the signed rules and the record say. It is shown nothing that is not signed or recorded.
#![allow(unused)]

use ciris_units::Role;

use crate::ask::{Prompted, Said, Segment};
use crate::types::*;

pub fn idma(s: &Scene, b: &Blocks) -> Prompted {
    stub!(Ok(vec![Said { role: Role::User, segments: vec![Segment::new("idma", "", "idma")] }]))
}
