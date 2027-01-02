# Changelog

## v1.1.1 (unreleased)

- "Restricted" is the name of the models that only some keys may use, everywhere: `restricted` in `[key_defaults]`, in the users file,
  in rig-switch's catalogue and in `/catalog`, `/v1/models` and the admin API, `adduser --restricted`, and the error `restricted_forbidden`.
  Who may use which model is as before.
- To upgrade: install it together with the rig-switch whose catalogue has `restricted`, and rename the setting in the config and in the
  users file while the gateway is stopped. With the older name in either, it does not start and says which setting it is.
- While a machine's catalogue cannot be read, all of its models count as restricted. Until now any key could use whatever ran there,
  also a restricted model. A key without the permission gets a 503 `catalogue_unavailable`, "catalogue of <machine> unavailable".
- A model whose catalogue entry has no `restricted` counts as restricted: the gateway cannot know what an older rig-switch flags.

## v1.1.0 (2026-12-29)

- `POST /v1/tokenize`: how many tokens the model's engine makes of a text, without starting a model or spending tokens.
- `account_daily_tokens`: one daily token limit per person for all their chats, whatever keys they have.
- A streamed chat that the engine refuses gets the engine's status and message, not a 200 with an empty stream.
- An engine that refuses the gateway's own key is a 502 `upstream_auth` for the client, not a 401 or 403.
- Keys are blanked in messages and in the usage log also when no word such as "Bearer" is before them.

## v1.0.1

- The examples in the README and in `deploy/` use neutral model names.

## v1.0.0

First public release.

- One OpenAI-compatible API for the models of several machines, streaming and images included.
- With rig-switch on a machine, a chat starts the model it needs, for the keys that may.
- Keys with permissions, rates and daily token budgets; an optional admin API that makes keys.
- Optional: regions that a key may reach, and a usage log that shows when it was tampered with.
