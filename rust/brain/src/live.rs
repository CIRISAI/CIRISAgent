//! The brain's life: the start, then one thought after another until it is stopped.
#![allow(unused)]

use std::sync::Arc;

use crate::Brain;
use crate::types::*;

/// What [`Brain::run`] keeps, and how [`Brain::stop`] learns that it has ended.
#[derive(Default)]
pub struct Life {}

impl Brain {
    /// Returns after [`Self::stop`].
    pub async fn run(self: Arc<Self>) {
        stub!(())
    }
    /// Returns when no act is under way any more.
    pub async fn stop(&self) {
        stub!(())
    }
}
