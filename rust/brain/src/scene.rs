//! Reads together what a thought is made of.

use ciris_texts::Lang;
use tracing::warn;

use crate::Parts;
use crate::blocks::in_zone;
use crate::store::Recorded;
use crate::thought::Failed;
use crate::types::*;

/// Everything the prompts of `thought` are made of, as it stands now.
pub async fn scene(p: &Parts, task: Task, thought: Thought, agent: &Identity, attested: &Attestation) -> Result<Scene, Failed> {
    let at = p.clock.now();
    let zone = p.settings.zone.clone().filter(|zone| !zone.is_empty());
    if zone.as_ref().is_some_and(|zone| in_zone(at, zone).is_none()) {
        warn!("what is set as the owner's time zone is none this program knows, so the agent is not told what time it is where they live");
    }
    let person = match task.context.user_id.as_deref().filter(|id| !id.is_empty()) {
        Some(id) => Some(person(p, id, &task.channel_id, zone.as_deref(), at).await?),
        None => None,
    };
    let mut others = p.store.thoughts_of(&task.task_id).await.map_err(Failed::Store)?;
    others.retain(|other| other.thought_id != thought.thought_id);
    let counts = p.store.counts().await.map_err(Failed::Store)?;
    // The language of the message first, then the person's, then the one the agent was set up in (`localization.py:resolve_thought_language`).
    let of_person = person.as_ref().and_then(|person| Lang::of_tag(&person.preferred_language));
    let lang = thought.preferred_language.or(task.context.preferred_language).or(of_person).unwrap_or(p.settings.language);
    Ok(Scene {
        task,
        thought,
        others,
        snapshot: Snapshot { at, zone, country: p.settings.country.clone(), attested: attested.clone(), counts, person },
        agent: agent.clone(),
        lang,
        verbs: agent.permitted_actions.iter().copied().filter(|verb| can(*verb)).collect(),
        tools: vec![],
        rules: vec![],
    })
}

/// Whether this brain can carry the act out, that is whether [`Action`] has it. What it cannot do is not offered, whatever the template permits.
fn can(verb: Verb) -> bool {
    match verb {
        Verb::Speak | Verb::Ponder | Verb::Reject | Verb::Defer | Verb::TaskComplete => true,
        Verb::Observe | Verb::Tool | Verb::Memorize | Verb::Recall | Verb::Forget => false,
    }
}

/// What is known of the person (`system_snapshot_helpers.py:_enrich_single_user_profile`). Who is here for the first time is written down.
async fn person(p: &Parts, user_id: &str, channel_id: &str, zone: Option<&str>, at: At) -> Result<Profile, Failed> {
    let known = p.store.profile(user_id).await.map_err(Failed::Store)?;
    let mut person = match known {
        Some(person) => person,
        None => {
            // `_create_default_user_node`
            let new = Profile {
                user_id: user_id.to_owned(),
                display_name: format!("User_{user_id}"),
                user_preferred_name: None,
                preferred_language: "en".into(),
                timezone: "UTC".into(),
                communication_style: "formal".into(),
                notes: None,
                channels: [channel_id].into_iter().filter(|id| !id.is_empty()).map(str::to_owned).collect(),
                first_seen: at,
            };
            if let Recorded::NotYet(why) = p.store.keep_profile(&new).await.map_err(Failed::Store)? {
                warn!("the profile of a new person is on this device alone: {why}");
            }
            new
        }
    };
    // The person is the owner, and what the owner set for the agent they set for themselves. The Python keeps it with them a second time
    // (`preferences/{id}`) and lays it over the profile each time, where it is not what everybody begins with.
    if p.settings.language != Lang::EN {
        person.preferred_language = p.settings.language.code().to_owned();
    }
    if let Some(zone) = zone.filter(|zone| *zone != "UTC") {
        person.timezone = zone.to_owned();
    }
    Ok(person)
}
