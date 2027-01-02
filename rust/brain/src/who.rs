//! Who the agent is.
#![allow(unused)]

use std::collections::BTreeMap;

use crate::types::*;

/// An agent made of a template (`default`, `scout`), as `identity_manager.py` makes it.
pub fn identity_of(template: &str, at: At) -> Result<Identity, NoText> {
    stub!(Ok(Identity {
        agent_id: template.into(),
        identity_hash: String::new(),
        description: String::new(),
        role_description: String::new(),
        domain_specific_knowledge: BTreeMap::new(),
        areas_of_expertise: vec![],
        startup_instructions: None,
        pdma_overrides: BTreeMap::new(),
        action_selection_pdma_overrides: BTreeMap::new(),
        permitted_actions: vec![Verb::Speak, Verb::Defer, Verb::Reject, Verb::Ponder, Verb::TaskComplete],
        restricted_capabilities: vec![],
        trust_level: 0.5,
        authorization_scope: "standard".into(),
        auto_load_adapters: false,
        parent_agent_id: None,
        creator_agent_id: "system".into(),
        lineage_trace: vec!["system".into()],
        identity_created_at: at,
        identity_modified_at: at,
        modification_count: 0,
        approval_required: true,
        approved_by: None,
        approval_timestamp: None,
    }))
}
