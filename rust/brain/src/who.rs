//! Who the agent is.

use std::collections::BTreeMap;

use ciris_texts::py::{self, Dumps, Json};
use sha2::{Digest, Sha256};

use crate::types::*;

/// An agent made of a template (`default`, `scout`), as `identity_manager.py:_create_identity_from_template` makes it.
pub fn identity_of(template: &str, at: At) -> Result<Identity, NoText> {
    let lacks = |what: &str| NoText(format!("{template}.yaml: {what}"));
    let file = ciris_texts::template(template).and_then(|file| Json::read(file).ok()).ok_or_else(|| lacks("the file"))?;
    let text = |name: &str| file.get(name).and_then(Json::as_str).map(str::to_owned).ok_or_else(|| lacks(name));
    // What stands below a name, each as the text `say` makes of it.
    let below = |name: &str, say: fn(&Json) -> Option<String>| match file.get(name) {
        None => Ok(BTreeMap::new()),
        Some(Json::Map(members)) => {
            members.iter().map(|(key, value)| Ok((key.clone(), say(value).ok_or_else(|| lacks(&format!("{name}.{key}")))?))).collect()
        }
        Some(_) => Err(lacks(name)),
    };
    let only_text = |value: &Json| value.as_str().map(str::to_owned);
    let (agent_id, description, role_description) = (text("name")?, text("description")?, text("role_description")?);
    let verbs = file.get("permitted_actions").map(|verbs| verbs.dumps(Dumps::default()));
    Ok(Identity {
        identity_hash: hex::encode(Sha256::digest(format!("{agent_id}:{description}:{role_description}"))),
        agent_id,
        description,
        role_description,
        domain_specific_knowledge: below("domain_specific_knowledge", knowledge)?,
        areas_of_expertise: vec![],
        startup_instructions: None,
        pdma_overrides: below("pdma_overrides", only_text)?,
        action_selection_pdma_overrides: below("action_selection_pdma_overrides", only_text)?,
        permitted_actions: verbs.and_then(|verbs| serde_json::from_str(&verbs).ok()).ok_or_else(|| lacks("permitted_actions"))?,
        restricted_capabilities: ["identity_change_without_approval", "profile_switching", "unauthorized_data_access"]
            .map(Into::into)
            .into(),
        trust_level: 0.5,
        authorization_scope: "standard".into(),
        auto_load_adapters: file.get("auto_load_adapters") == Some(&Json::Bool(true)),
        parent_agent_id: None,
        creator_agent_id: "system".into(),
        lineage_trace: vec!["system".into()],
        identity_created_at: at,
        identity_modified_at: at,
        modification_count: 0,
        approval_required: true,
        approved_by: None,
        approval_timestamp: None,
    })
}

/// A text is kept as it is, a list as Python prints one, and what has members as JSON (`_extract_domain_knowledge`).
fn knowledge(value: &Json) -> Option<String> {
    match value {
        Json::Text(text) => Some(text.clone()),
        Json::List(items) => {
            let items = items.iter().map(|item| item.as_str().map(py::repr)).collect::<Option<Vec<_>>>()?;
            Some(format!("[{}]", items.join(", ")))
        }
        Json::Map(_) => Some(value.dumps(Dumps::default())),
        _ => None,
    }
}
