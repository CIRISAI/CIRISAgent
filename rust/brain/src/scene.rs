//! Reads together what a thought is made of.
#![allow(unused)]

use crate::Parts;
use crate::store::Store;
use crate::thought::Failed;
use crate::types::*;

/// Everything the prompts of `thought` are made of, as it stands now.
pub async fn scene(p: &Parts, task: Task, thought: Thought, agent: &Identity, attested: &Attestation) -> Result<Scene, Failed> {
    stub!({
        let mut others = p.store.thoughts_of(&task.task_id).await.map_err(Failed::Store)?;
        others.retain(|t| t.thought_id != thought.thought_id);
        let person = match &task.context.user_id {
            Some(id) => p.store.profile(id).await.map_err(Failed::Store)?,
            None => None,
        };
        let counts = p.store.counts().await.map_err(Failed::Store)?;
        let (at, zone, country) = (p.clock.now(), p.settings.zone.clone(), p.settings.country.clone());
        let snapshot = Snapshot { at, zone, country, attested: attested.clone(), counts, person };
        let lang = task.context.preferred_language.unwrap_or(p.settings.language);
        let verbs = agent.permitted_actions.clone();
        Ok(Scene { task, thought, others, snapshot, agent: agent.clone(), lang, verbs, tools: vec![], rules: vec![] })
    })
}
