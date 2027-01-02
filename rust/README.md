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
| `brain/` | The brain itself. It knows the world through four traits: `Door` (the node's adapters, `ciris-units`), `Store`, `Node` and `Clock`. So it is built and tested without the node, and `tests/border.rs` keeps it that way. Most of its files are still stubs: simple bodies for the tests, `todo!()` in a program. |
| `tools/` | Python programs that read or run the Python brain. `from_python.py` writes `texts/from_python.json`: what the agent is told that stands in Python code alone. `unicode_table.py` writes `texts/src/unicode.rs`. Both have `--check`. `as_python.py` and `scene.py` are asked by the tests. `record.py` runs the real Python agent on the messages of a plan (`plans/`), and `cut.py` makes the files of `brain/tests/recorded` from what it did. |

## How it is held to the Python

`texts/tests/as_python.rs` starts `tools/as_python.py`, which loads every text with the real loaders of `ciris_engine`
and sends back what came out. Each has to be the same, in every language and byte for byte: about 2,700 prompts and
strings, the blocks made of them, every character there is under eleven functions, and 1,300 attempts to pass for the
engine.

`brain/tests/recorded/` holds 37 messages the Python agent was sent, with all it did for each: every question to a model,
cut into the named parts it is made of, every answer, and the rows it wrote. From the same facts the Rust has to make the
same parts. A part of more than 1,000 characters is kept as its length and SHA-256. To see what such a part should have
been, cut the recording again with `--full` into a folder of your own and run the tests with `CIRIS_RECORDED` set to it.
Each run also has `rows.json` and `face.json`: the rows as they lie in the Python's store, and its answers over HTTP.

What no message of a recording brings about is asked of the Python on the spot. `brain/tests/scene.rs` starts
`tools/scene.py`, which changes one thing at a time in a recorded scene, lets the Python's own functions make the blocks
of it, and sends both. It does the same for the people the agent meets, the language it chooses, and the agent each
template makes.

Where the Rust may differ stands in one file, `brain/tests/differences.json`, each with its reason and how long it lasts.
Anything else that differs is a fault.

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

When the Python brain changed what it asks or keeps, record it again. Each run takes about a minute, in a network of its
own where nobody else is:

```bash
unshare --net -- sh -c 'ip link set lo up && exec $CIRIS_PYTHON tools/record.py tools/plans/first.json /tmp/rec/first'
$CIRIS_PYTHON tools/cut.py /tmp/rec/first
```
