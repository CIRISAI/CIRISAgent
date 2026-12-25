# Keys in a chat

What happens when somebody writes an API key or an access token into a chat with the assistant. This page describes what
is built (3.1.3). The design behind it is in [`FSD/SECRETS.md`](../FSD/SECRETS.md).

## In short

- The key is found before the assistant's model sees the message, and kept encrypted in the device's store.
- The model reads a reference in its place: `{SECRET:<uuid>:API key}`.
- When the assistant passes that reference to a tool that asks another service (`ToolInfo.takes_keys`), the value is filled
  in as the tool runs. In every other tool, a ticket or a message for instance, the key is only named.
- It is filled in only for the person who wrote the key, and only while the assistant answers them. For anybody else the
  reference stays what it is.
- Nothing goes to a language model before it has been looked through once more. A key that came another way, or that the
  store couldn't lock, is hidden there without a reference; then no tool can use it.
- The assistant can't say a key, and no log file holds one.
- A key is forgotten when CIRIS stops. While the message is still in the chat's recent history, it is found again. On a
  machine without a key store CIRIS can reach (a container, a rented server) the stored ones are deleted at the next start,
  because nothing could open them any more.

From 2.9.7 to 3.1.2 none of this worked: the store's list of patterns was empty, so no key was ever found.

## What counts as a key

`_default_secret_patterns()` in `ciris_engine/schemas/secrets/core.py`: keys of the usual AI providers, tokens of the usual
services and bots, sign-in tokens, private keys, addresses with a password in them, and a value that somebody calls an API
key or an access token. **A password is not among them.** People ask the assistant to remember one, and it couldn't.

A pattern has to work in two engines, the store's (Rust: no look-around, no back-references) and Python's, and to stay
quick on a long message made up to be slow.
`tests/ciris_engine/logic/secrets/test_secrets_in_chat.py` tries every kind in both, and ordinary sentences too.

At every start the service puts these patterns into the store's list, under `built_in:`. Whatever else is in the list was
added by a person and stays.

## Where each part is

| What | Where |
|---|---|
| Finding a key in a message | `SecretsService.process_incoming_text`, called by `BaseObserver._process_message_secrets` |
| Earlier messages | `BaseObserver._without_keys`: the writer's own key gets its reference, anybody else's is only named |
| A quoted message, a document | hidden without a reference: it can be somebody else's |
| Filling in the value | `SecretsService.fill_in`, called by the tool handler with the person the thought answers |
| Which tools get it | `takes_keys` in the tool's `ToolInfo`: the web requests, tools of MCP servers, imported skills |
| The last look before a model | `in_chat.for_the_model`, in `LLMBus.call_llm_structured` |
| What the tool answers | `ToolHandler._execute_tool`: a value that comes back is replaced by its reference |
| Whether a key is still there | the tool `recall_secret`; it never returns the key |
| What the assistant says | `in_chat.for_people`: a reference is shown as "[API key, hidden]" |
| What it memorizes | `LocalGraphMemoryService._process_secrets_for_memorize`; settings are left alone |
| Log files | `KeysHiddenFormatter` in `ciris_engine/logic/utils/logging_config.py` |

## What it does not do

- **The chat itself keeps what you typed.** Your own message stays readable to you, on your device.
- **It can't take a key back.** If a key was in a chat before 3.1.3, the AI provider has seen it. Make a new one.
- **The device's owner can always get at the store**, because the assistant has to be able to use a key.
- **A tool can send a key to the wrong place.** The assistant's conscience sees the call with its reference and its address,
  and judges it; nothing else holds it back.
