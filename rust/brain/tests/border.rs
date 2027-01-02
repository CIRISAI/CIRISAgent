//! What the crates may know of each other and of the world.

use std::fs;
use std::path::{Path, PathBuf};

fn rust() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).parent().expect("rust/").to_owned()
}

/// The name of each folder with a crate, and its manifest.
fn crates() -> Vec<(String, String)> {
    let folders = fs::read_dir(rust()).expect("rust/").map(|d| d.expect("a folder").path());
    let crates: Vec<_> = folders
        .filter(|d| d.join("Cargo.toml").is_file())
        .map(|d| {
            (d.file_name().expect("a name").to_string_lossy().into_owned(), fs::read_to_string(d.join("Cargo.toml")).expect("a manifest"))
        })
        .collect();
    assert!(crates.iter().any(|c| c.0 == "brain") && crates.iter().any(|c| c.0 == "texts"), "{crates:?}");
    crates
}

/// What a manifest names as a dependency, whatever for.
fn needs(manifest: &str) -> Vec<&str> {
    let mut inside = false;
    let mut needs = vec![];
    for line in manifest.lines() {
        if line.starts_with('[') {
            inside = line.contains("dependencies");
        } else if inside && let Some(name) = line.split(['=', '.', ' ']).next().filter(|n| !n.is_empty() && !n.starts_with('#')) {
            needs.push(name);
        }
    }
    needs
}

fn sources(folder: &Path, found: &mut Vec<PathBuf>) {
    for entry in fs::read_dir(folder).into_iter().flatten() {
        let path = entry.expect("an entry").path();
        if path.is_dir() {
            sources(&path, found);
        } else if path.extension().is_some_and(|e| e == "rs") {
            found.push(path);
        }
    }
}

/// The node and its store are known in one crate alone; everything else is built and tested without them.
#[test]
fn only_the_program_knows_the_node() {
    for (name, manifest) in crates() {
        let needs = needs(&manifest);
        assert!(!needs.is_empty(), "{name}: {manifest}");
        for forbidden in ["ciris-server", "ciris-persist", "ciris-edge", "ciris-verify-core"] {
            assert!(name == "agent" || !needs.contains(&forbidden), "{name} needs {forbidden}");
        }
    }
}

/// Everything outside is asked for through the node's door, which signs what came back.
#[test]
fn nobody_has_a_client_of_their_own() {
    let clients =
        ["reqwest", "hyper", "hyper-util", "ureq", "isahc", "curl", "attohttpc", "surf", "awc", "tokio-tungstenite", "async-openai"];
    for (name, manifest) in crates() {
        let needs = needs(&manifest);
        assert!(!clients.iter().any(|c| needs.contains(c)), "{name}: {needs:?}");
        let mut files = vec![];
        sources(&rust().join(&name).join("src"), &mut files);
        assert!(!files.is_empty(), "{name}");
        for file in files {
            let text = fs::read_to_string(&file).expect("a source");
            for way in ["TcpStream", "UdpSocket", "std::process::Command", "tokio::process"] {
                assert!(!text.contains(way), "{}: {way}", file.display());
            }
        }
    }
}

/// A store's backend is named in one file, so that one file changes when the store has no SQL any more.
#[test]
fn a_backend_is_named_in_one_place() {
    let mut files = vec![];
    for (name, _) in crates() {
        sources(&rust().join(name).join("src"), &mut files);
    }
    for file in files.iter().filter(|f| !f.ends_with("agent/src/persist_store.rs")) {
        let text = fs::read_to_string(file).expect("a source");
        for word in ["rusqlite", "Sqlite", "sqlite_backend", "postgres"] {
            assert!(!text.contains(word), "{}: {word}", file.display());
        }
    }
}

/// With its feature `testing` the brain has parts that let everything pass. The program never has it.
#[test]
fn what_is_for_tests_is_in_no_program() {
    for (name, manifest) in crates() {
        let mut inside = false;
        for line in manifest.lines() {
            if line.starts_with('[') {
                inside = line.contains("dependencies") && !line.contains("dev-dependencies");
            }
            assert!(!(inside && line.contains("testing")), "{name}: {line}");
        }
        let mut files = vec![];
        sources(&rust().join(&name).join("src"), &mut files);
        for file in files {
            let text = fs::read_to_string(&file).expect("a source");
            assert!(name == "brain" || !text.contains("ciris_brain::testing"), "{}", file.display());
        }
    }
}

/// serde_json keeps an object's members sorted. With its feature `preserve_order` it would not, in the whole program, and the node's signed bytes
/// would be other ones.
#[test]
fn members_are_sorted() {
    let value: serde_json::Value = serde_json::from_str(r#"{"b":1,"a":{"d":1,"c":2}}"#).expect("JSON");
    assert_eq!(value.to_string(), r#"{"a":{"c":2,"d":1},"b":1}"#);
}
