//! One thought: weighed, read, drafted, judged.
#![allow(unused)]

use crate::ask::{AskError, Asking};
use crate::checks::Reviewed;
use crate::store::StoreError;
use crate::types::*;

plain! {
    pub enum Failed {
        Late,
        /// The brain is being stopped; the thought is taken up again at the next start.
        Stopped,
        /// Which form could not be had.
        Ask(Text, AskError),
        NoText(NoText),
        Store(StoreError),
    }
}

pub async fn think(a: &Asking<'_>, s: &Scene, b: &Blocks) -> Result<Reviewed, Failed> {
    stub!(Err(Failed::NoText(NoText("nobody thinks yet".into()))))
}
