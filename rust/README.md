# The brain in Rust

An agent is two things in one process. The **node** ([CIRISServer](https://github.com/CIRISAI/CIRISServer), Rust) holds
the keys, the store, the accounts and the way to services outside. The **brain** (`../ciris_engine`, Python) reads a
message, weighs it, drafts an answer, has the draft reviewed and acts. This folder is the brain a second time, in Rust,
so that one program can be both.

It is not finished and nothing ships it. The Python brain is the one that runs, and where the two differ, the Python is
right.

| Folder | What is in it |
|---|---|
| `texts/` | Every text the agent is told and says: prompts, ethics texts, guides, strings, in 29 languages. They are compiled in from `../ciris_engine`, so there is one copy of each. Also what Python's own text functions do with them, and the guard against a message that is written like one of the engine's own blocks. |
| `tools/` | Python programs that read the Python brain. `from_python.py` writes `texts/from_python.json`: what the agent is told that stands in Python code alone. `unicode_table.py` writes `texts/src/unicode.rs`. Both have `--check`. `as_python.py` is asked by the tests. |

## How it is held to the Python

`texts/tests/as_python.rs` starts `tools/as_python.py`, which loads every text with the real loaders of `ciris_engine`
and sends back what came out. Each has to be the same, in every language and byte for byte: about 2,700 prompts and
strings, the blocks made of them, every character there is under eleven functions, and 1,300 attempts to pass for the
engine.

## Running the checks

They need Rust 1.97.0 (`rust-toolchain.toml`) and a Python 3.12 with `../requirements.txt` installed. Another Python has
other Unicode tables, and the comparison fails.

```bash
cd rust
export CIRIS_PYTHON=/path/to/that/python
$CIRIS_PYTHON tools/from_python.py --check
$CIRIS_PYTHON tools/unicode_table.py --check
cargo fmt --check
cargo clippy --all-targets -- -D warnings
cargo test
```

`from_python.py --check` fails when somebody changed a sentence in the Python code. Run it without `--check`, read the
difference, and commit it with the change.
