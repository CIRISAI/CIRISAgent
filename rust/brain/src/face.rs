//! The agent's routes, with the Python's paths and bodies.
#![allow(unused)]

use std::sync::Arc;

use crate::Brain;
use crate::types::*;

/// What the node's health route says of the brain.
#[derive(Clone, Debug, serde::Serialize)]
pub struct Health {
    /// `WORK`, `SHUTDOWN`
    pub cognitive_state: Text,
    pub agent_id: Option<String>,
    pub degraded_mode: bool,
    pub warnings: Vec<Warning>,
}

/// In the node's form. It drops one without a code, and says nothing.
#[derive(Clone, Debug, serde::Serialize)]
pub struct Warning {
    pub code: Text,
    pub message: String,
    pub severity: Severity,
}

impl Brain {
    pub fn router(self: &Arc<Self>) -> axum::Router {
        stub!(axum::Router::new())
    }
    pub async fn health(&self) -> Health {
        stub!(Health { cognitive_state: "SHUTDOWN", agent_id: None, degraded_mode: true, warnings: vec![] })
    }
}
