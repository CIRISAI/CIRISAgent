//! Makes a store of strangers' public identity rows, for `tools/release/check_full_store.py`.
//!
//! CIRIS 3.0.1 to 3.0.8 copied everybody's public identity rows to every device. A phone that was in use then still
//! holds about 14,000 of them, and a new install holds a few dozen, so a check on a new install finds nothing.
//!
//! This is no crate of its own: `.github/workflows/full-store.yml` puts it into a checkout of CIRISPersist as
//! `examples/strangers_store.rs` and builds it there, with Persist's own lockfile, so the rows are made, signed and
//! admitted by the code a node uses. Every key is made here from fresh random bytes and then forgotten. No real
//! person's or device's record is in the result.
//!
//!     strangers_store <new.db> <people> <lone nodes> <node records issued again>
//!
//! One person is seven rows, as a claimed install has them: the records of the person, of their device, of their node
//! and of their agent; the device on the person's list; the node's own route; the person's ownership of the node. A
//! lone node is a record and nothing else.

use ciris_crypto::composite::CompositePublicKey;
use ciris_keyring::MlDsa65SoftwareSigner;
use ciris_persist::ask::produce::{
    further_voice, key_record, occurrence, owner_binding_for, BindingScope, KeyRecord, Occurrence, OccurrenceKind, Pen,
};
use ciris_persist::federation::edition2::emit::Draft;
use ciris_persist::federation::edition2::names::RowId;
use ciris_persist::federation::edition2::produce::{composite_public_key, signer_identity};
use ciris_persist::signing::LocalSigner;
use ciris_persist::Engine;
use ed25519_dalek::SigningKey;
use std::sync::Arc;
use std::time::Instant;

const DAY_MS: u64 = 24 * 60 * 60 * 1000;

struct Key {
    signer: Arc<LocalSigner>,
    pen: Pen,
    public: CompositePublicKey,
}

fn fresh() -> [u8; 32] {
    let mut b = [0u8; 32];
    b[..16].copy_from_slice(uuid::Uuid::new_v4().as_bytes());
    b[16..].copy_from_slice(uuid::Uuid::new_v4().as_bytes());
    b
}

async fn new_key(label: &str) -> Key {
    let pqc = MlDsa65SoftwareSigner::from_seed_bytes(&fresh(), label).expect("ML-DSA key");
    let signer = Arc::new(LocalSigner::from_parts(
        SigningKey::from_bytes(&fresh()),
        label.to_string(),
        Some(Arc::new(pqc)),
        Some(label.to_string()),
    ));
    let (kid, iss) = signer_identity(&signer).await.expect("identity");
    let public = composite_public_key(&signer).await.expect("public key");
    Key { signer, pen: Pen { kid, iss }, public }
}

async fn signed(by: &Key, draft: &Draft) -> Vec<u8> {
    draft.assemble(by.signer.sign_composite(&draft.sig_structure).await.expect("signature"))
}

fn row(statement: &[u8]) -> [u8; 32] {
    RowId::of_statement(statement).expect("row id").0
}

/// The store, and what went into it.
struct Store {
    engine: Engine,
    statements: usize,
}

impl Store {
    async fn put(&mut self, what: &str, statement: &[u8]) {
        self.engine.put_edition2_statement(statement, None).await.unwrap_or_else(|e| panic!("{what}: refused: {e:?}"));
        self.statements += 1;
    }

    /// `key`'s record. A machine's ends, a person's does not. `issuer` is the person whose device the key is.
    async fn record(&mut self, key: &Key, kind: &str, at: u64, issuer: Option<&str>) -> Vec<u8> {
        let draft = key_record(&KeyRecord {
            key: &key.public,
            identity_types: &[kind],
            asserted_at_ms: at,
            valid_until_ms: (kind != "user").then_some(at + 300 * DAY_MS),
            evidence: None,
            room: None,
            issuer,
        })
        .expect("record draft");
        let statement = signed(key, &draft).await;
        self.put(kind, &statement).await;
        statement
    }

    /// One claimed install: a person with a device, a node and an agent.
    async fn person(&mut self, n: usize, at: u64) -> Key {
        let (person, device) = (new_key("person").await, new_key("device").await);
        let (node, agent) = (new_key("node").await, new_key("agent").await);
        let list_head = row(&self.record(&person, "user", at, None).await);
        let device_record = row(&self.record(&device, "user", at + 1, Some(&person.pen.iss)).await);
        let node_record = row(&self.record(&node, "node", at + 2, None).await);
        self.record(&agent, "agent", at + 3, None).await;

        let owned = owner_binding_for(
            &person.pen,
            &node.pen.iss,
            &["infra:serve".to_string()],
            &BindingScope::Federation,
            None,
            at + 4,
        )
        .expect("ownership draft");
        let by_person = signed(&person, &owned).await;
        self.put("ownership", &by_person).await;
        let by_node = signed(&node, &further_voice(&by_person, &node.pen).expect("the node's voice")).await;
        self.put("ownership, the node's voice", &by_node).await;

        let class = ["phone", "laptop", "server"][n % 3];
        let kind = OccurrenceKind::DeviceUnderPerson { bound_key_types: &["user"] };
        let cites = [device_record];
        let listed = place(kind, &person.pen.iss, &device.pen.iss, class, at + 5, &list_head, &cites);
        let by_person = signed(&person, &occurrence(&person.pen, &listed).expect("device draft")).await;
        self.put("device", &by_person).await;
        let by_device = signed(&device, &further_voice(&by_person, &device.pen).expect("the device's voice")).await;
        self.put("device, its own voice", &by_device).await;

        let own = place(OccurrenceKind::SelfRoute, &node.pen.iss, &node.pen.iss, class, at + 6, &node_record, &[]);
        let route = signed(&node, &occurrence(&node.pen, &own).expect("route draft")).await;
        self.put("route", &route).await;
        node
    }
}

fn place<'a>(
    kind: OccurrenceKind<'a>,
    identity: &'a str,
    key: &'a str,
    class: &'a str,
    at: u64,
    head: &'a [u8; 32],
    cites: &'a [[u8; 32]],
) -> Occurrence<'a> {
    Occurrence {
        kind,
        identity_key_id: identity,
        occurrence_key_id: key,
        device_class: class,
        asserted_at_ms: at,
        valid_until_ms: None,
        hardware_attestation: None,
        encryption_pubkeys: None,
        transport: None,
        dial_hints: &[],
        head,
        further_heads: &[],
        cites,
        room_binding_xwing_pubkey: None,
        for_key_id: None,
        at: BindingScope::Federation,
    }
}

#[tokio::main]
async fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let [path, people, lone, again] = args.as_slice() else {
        eprintln!("usage: strangers_store <new.db> <people> <lone nodes> <node records issued again>");
        std::process::exit(2);
    };
    let count = |s: &str| s.parse::<usize>().expect("a number");
    let (people, lone, again) = (count(people), count(lone), count(again));
    assert!(!std::path::Path::new(path).exists(), "{path} is there already; this only writes a new store");

    let host = new_key("host").await;
    let engine =
        Engine::with_signer_pre_genesis(host.signer.clone(), &format!("sqlite:///{path}")).await.expect("store");
    let mut store = Store { engine, statements: 0 };
    let from = u64::try_from(chrono::Utc::now().timestamp_millis()).expect("after 1970") - 14 * DAY_MS;
    let step = 6 * DAY_MS / (people + lone + again).max(1) as u64;
    let start = Instant::now();
    for n in 0..people {
        let at = from + step * n as u64;
        let node = store.person(n, at).await;
        if n < again {
            store.record(&node, "node", at + DAY_MS, None).await;
        }
        if (n + 1) % 200 == 0 {
            println!("{} people, {} statements, {:.0} s", n + 1, store.statements, start.elapsed().as_secs_f64());
        }
    }
    for n in 0..lone {
        let node = new_key("node").await;
        store.record(&node, "node", from + step * (people + n) as u64, None).await;
    }
    println!("done: {} statements in {:.0} s", store.statements, start.elapsed().as_secs_f64());
}
