# rig-gateway

One OpenAI-compatible endpoint for every model on every rig.

Your machines at home or at work each run some local models; rig-gateway puts one API in front
of them all. Python's standard library only.

A client gets one API key and asks for `CA-2/llama-8b`. The gateway
asks that machine's [rig-switch](https://github.com/atessier/rig-switch) what is offered and what runs, starts what has
to be started (only if the key may), and forwards the chat to the engine that
answers it — streaming and non-streaming, images included. The client never
learns a port, a unit name or a key; the rig never sees anything but the chat.

```
GET    /health                 no key: is the gateway up, do the machines answer
GET    /v1/models              the models this key may use, with their state
GET    /catalog                the same, grouped per machine (rig-switch view)
POST   /v1/chat/completions    OpenAI chat; "model" is machine/model or machine/family
POST   /v1/tokenize            {"model", "content"}: how many tokens that text is, {"model", "count"}
POST   /switch                 start a model now (needs the switch permission)
```

[aiui](https://github.com/atessier/aiui) is a chat app that can use it, like anything else that
speaks the OpenAI API.

## Quick start

Needs Python 3.11 or newer, and one OpenAI-compatible server: llama.cpp's `llama-server` on
port 8080, say. A machine needs no rig-switch; without one, its models are listed and used, and
nothing is started or stopped.

```bash
git clone https://github.com/atessier/rig-gateway.git
cd rig-gateway
cat > my.local.toml <<'END'
port = 8110
users_file = "users.local.json"
usage_log = "usage.local.jsonl"

[[machine]]
name = "home"
  [[machine.upstream]]
  model = "*"
  url = "http://127.0.0.1:8080/v1"
END
python3 rig-gateway --config my.local.toml adduser alice     # prints her key, once
python3 rig-gateway --config my.local.toml serve
```

In another terminal, with that key:

```bash
curl -H "Authorization: Bearer $KEY" http://127.0.0.1:8110/v1/models
curl -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
     -d '{"model": "home/<an id of that list>", "messages": [{"role": "user", "content": "Hello"}]}' \
     http://127.0.0.1:8110/v1/chat/completions
```

A full config with two machines is `deploy/gateway.toml.example`; to install it as a service, see
[deploy/INSTALL.md](deploy/INSTALL.md). It speaks plain HTTP and listens on 127.0.0.1: put a TLS
proxy or a VPN in front before others use it.

## Model ids

| id | meaning |
|---|---|
| `CA-1/qwen-32b` | a model in that machine's rig-switch catalogue |
| `CA-2/qwen-chat` | a *family*: the member that runs, else the first |
| `home/qwen2.5-7b-instruct-q4_k_m` | a machine with no rig-switch: the engine's own id |
| `any/qwen-chat` | a family whose members live on two or more machines |

`<machine>` is the machine's **display name** — a machine with no
`display_name` is named by its own. No response a key holder gets (`/v1/models`,
`/catalog`, a reply, a 409 or a 403, `X-Rig-Machine` included) ever carries an
internal machine name; the usage log keeps them, and `/health` (no key, for the
operator) lists them. A request under an internal name still resolves, for
compatibility — the reply names the machine under its display name either way.

The request's `model` is rewritten to whatever the engine reports for itself
before it is forwarded, and the reply carries the gateway id back.

A family offered as `any/<family>` is answered by a member that runs — a
member whose unit is up but whose engine is still loading is *waited for*, as
for a single model, and preferred over switching — else by one on a machine the
key may switch (`switch` permission and `auto_switch`), else 409 — waiting for
a starting engine exactly as for a single model. A key
whose permissions or regions exclude every member is told so with 409
`no_member_allowed`; a family that exists nowhere is a 404. Whichever machine
answers, the chat reply carries it in the `X-Rig-Machine` response header and
in the usage line. `/v1/models` and `/catalog` list `any/<family>` with its
members and their machines; the per-machine family ids stay listed as they are.

A family whose name is also a model id on the same machine (`mistral`) is not
offered there: `CA-1/mistral` is the model, listed once. Other machines and
`any/<family>` are not affected.

## Family labels

A family is named by its id (`qwen-chat`) unless the config's optional
`[family_labels]` table gives it a friendly one:

```toml
[family_labels]
"qwen-chat" = "Qwen chat"
```

Both listings then carry the label, and a family the table does not name falls
back to its id:

* `/v1/models`: the family entry `<machine>/<family>` and every `any/<family>`
  have `"label"` — the configured label, else the family id. A family ref never
  shows one member's label: whichever member answers may change. A model that
  belongs to a family keeps its own label from the catalogue.
* `/catalog`: every machine has `"family_labels": {family: label}`, and every
  `any/<family>` entry in `"families"` has `"label"`.

A label is display text only (60 characters, no control characters — a bad one
is refused at load): it changes nothing about what a key may use, and the ids
stay as they are. Like `[key_defaults]`, the table must sit above the
`[[machine]]` blocks.

## Capabilities

Whatever a machine's rig-switch catalogue says about a model is passed through,
never invented. `vision = true` in a `[[models]]` entry shows up as:

```json
{"id": "CA-1/qwen-32b", "state": "active", "vision": true}
```

in `/v1/models` and in `/catalog`'s `models`, and per family in `/catalog`:
`"family_vision": {"qwen-vl": true}` is true only when *every* chat member of
that family has vision — the family is answered by whichever member runs, so a
client may not offer an upload it cannot fill. A model whose catalogue entry
carries no `vision` key gets no `vision` field at all (an older rig-switch):
the client falls back on its own knowledge instead of being told "no".

## Every model the machine lists, and the context it runs with

A machine's rig-switch catalogue is what it *has*; `[[machine.upstream]]` is
only where the gateway can reach an engine. Both listings show every chat model
the catalogue names, as `<machine>/<id>` — including one the config has no
engine for. Such a model still answers a chat with the engine's own 404
(`no engine configured for CA-2/llama-70b`), never with a route that does not
exist; only `is_chat = false` entries stay out, and a key still sees only what
its `restricted` permission allows.

A listed model also carries the tokens its engine started with, when the
engine says:

```json
{"id": "CA-2/llama-8b", "state": "active", "context": 131072}
```

`context` is read from that engine's `GET /props` — at its root, beside `/v1`, and with the
upstream's key when it has one — (`default_generation_settings.
n_ctx`, which llama.cpp answers, and engines that follow it), cached with the catalogue and
asked only while the catalogue says that model is the one running — two models can share
one port, so an idle model's `/props` would report another model's context. An engine that does not answer, is still
loading (503), or names no usable number leaves the field out: the gateway
never guesses a context, and a client falls back on its own.

## Regions

Every `[[machine]]` and `[[machine.upstream]]` may carry a `region` (ISO 3166,
optional subdivision — `"CA"`, `"CA-QC"`; an upstream's own region overrides
the machine's). With `region_policy = "off"` (the default) the serving region
is only recorded in the usage log and nothing is enforced. With `"enforce"`,
each key's `regions` allow-list decides what it may reach: `"CA"` allows
engines in `CA` and `CA-QC`; a key with no regions gets nothing; an engine
with no region is never used. A refused chat is answered 403
`region_not_allowed`, decided from the config before any switch or engine
contact. Manage the lists with `adduser NAME --region CA` (repeatable) and
`set-regions NAME CA US`.

## How a machine presents itself

A `[[machine]]` may carry `display_name = "CA-1"`, a `location_label` and a
`lat`/`lon` pair (both or neither). The display name is what clients know the
machine by: the id prefix, `/catalog` and `X-Rig-Machine` (two machines cannot
share one — the config refuses it). `/catalog` returns it per machine; a
machine with none of them shows its own name and no location. The location is
province level only — the centre of a region a map can pin, never an address:
whoever reads the config or the catalogue learns where a rig is, and nothing
more.

## What happens when the model is not running

1. The catalogue says it is not active.
2. The key has `switch` **and** the machine has `auto_switch = true` →
   `POST /api/switch {keep_default: true}` on that machine's rig-switch.
   - `200 already_running` → carry on at once
   - `200 starting` / `202 job` → wait for the job, then for the engine
   - `409 hold` / `409 confirm` (a chat in progress) → **409** to the client,
     with what runs now and until when the machine is held
3. Otherwise → **409** `model_not_running`, listing what runs and `hold_until`.

An engine that answers 503 while its unit is active is *starting*: the gateway
waits up to `ready_timeout_s` and never switches it.

### Asking why: `explain`

`rig-gateway explain <public model id>` says what a chat for that id would meet,
and only reads: no switch, no chat, nothing written.

```
$ ./rig-gateway --config gateway.toml explain CA-1/qwen-32b
model: CA-1/qwen-32b
answered by: CA-1/qwen-32b
engine: http://127.0.0.1:8080/v1
authorization header: no
catalogue state: active
context: 131072, from GET http://127.0.0.1:8080/props
ready budget: 120s, the config's ready_timeout_s
decision: use now
```

The decision is `use now`, `switch` or `refuse` with the status and the reason,
for a key that may do everything: a key with fewer permissions may be refused
where this says otherwise. The key itself is never shown, only whether one would
be sent. Run it as a user who can read the config's key files (the service's own,
`rig-gateway`): it says so when it cannot read one, and then sees what the engine
answers without a key. It ends with 0, or 1 for `refuse`.

## When the engine refuses a chat

A streamed chat that the engine refuses, such as a prompt longer than its context, is answered
with the engine's own status and error (`message`, `type`, `param`, `code`), not with a stream.
An error without a message is `upstream_error`, "upstream HTTP <status>". An engine's 401 or 403,
streamed or not, is about the gateway's key for that engine: the client gets a 502 `upstream_auth`.

## Keys and permissions

`rig-gateway adduser NAME [--restricted] [--switch]` prints a key once; only
its sha256 is stored in `users_file`.

- no `restricted` → restricted models are hidden from `/v1/models` and
  refused with 403 on use
- no `switch` → nothing is ever started, `/switch` is 403

While the catalogue of a machine cannot be read (its rig-switch is down, hangs, answers with an error or with no model),
every model on that machine counts as restricted: a key without the permission gets a 503 `catalogue_unavailable`,
"catalogue of <machine> unavailable", and the usage log has it. With the catalogue, the normal rules are back.
A machine that has no rig-switch has no restricted models.

A model is restricted unless its catalogue entry has `restricted` as false. A setting that is not known, in
`[key_defaults]` or in a record of `users_file`, stops the start with its name: it is never ignored.

`rate_limit_per_min` is a sliding one-minute window per key (429 over it).

## Customer keys, budgets and the admin API

The keys above are yours. A *customer* key is made over the admin API, on its own
listener (`admin_bind`/`admin_port`, off until a port is set) with a bearer token
read from `admin_token_file` and compared by hash:

```bash
curl -s -H "Authorization: Bearer $ADMIN_TOKEN" -H 'Content-Type: application/json' \
     -d '{"subject":"someone@example.com","label":"laptop"}' \
     http://127.0.0.1:8111/admin/keys          # 201: the key once, its key_id, its record
curl -s -H "Authorization: Bearer $ADMIN_TOKEN" \
     'http://127.0.0.1:8111/admin/keys?subject=someone@example.com'
curl -s -H "Authorization: Bearer $ADMIN_TOKEN" 'http://127.0.0.1:8111/admin/usage?days=7'
curl -s -X DELETE -H "Authorization: Bearer $ADMIN_TOKEN" \
     'http://127.0.0.1:8111/admin/keys/brg_ABC123?subject=someone@example.com'   # 403 unless it matches
```

A field other than `subject` and `label` is a 400 naming it: the admin API cannot
set or raise a permission, a region or a limit. A key is born with `[key_defaults]`
(`restricted = false`, `switch = false`, `regions = ["CA"]`,
`rate_limit_per_min = 60`, `daily_token_budget = 200000`, `max_keys_per_subject = 2`
— 409 past that), and only the CLI moves anything afterwards:

```bash
./rig-gateway --config gateway.toml keys [--subject someone@example.com]
./rig-gateway --config gateway.toml set-limits brg_ABC123 --rate 30 --daily-tokens 50000
```

Only the sha256 is stored, beside a public `key_id` (`brg_` plus its first six
characters), the subject, the label, `created`, `last_used` (moved at most once a
minute) and the status. A usage line names the key by its `key_id`, never by the
customer's email.

A chat over a limit is refused before any switch or engine contact. Every such
429 says in `code` which limit said no, its size in `limit`, its `window`
(`minute` or `day`), and when it is back: `retry_after_s`, whole seconds and the
same as the `Retry-After` header, and `resets_at`, that moment in UTC (the next
midnight for a day). `reset_time` is kept for older clients of a daily limit:

```json
{"error": {"code": "person_daily_tokens",
           "message": "person daily token limit reached (200000 tokens), resets at 2026-12-25T00:00:00+0000",
           "limit": 200000, "window": "day", "retry_after_s": 20400,
           "resets_at": "2026-12-25T00:00:00Z", "reset_time": "2026-12-25T00:00:00+0000",
           "type": "rate_limit_error"}}
```

The spend is counted *after* the call, so a request that crosses the line is
served whole — streaming included — and the next one is the refused one. The
counters are read back from the usage log, so a restart hands out no fresh
budget. `rate_limit_per_min` on a key overrides the global one; `0` means
unlimited either way.

### Who is counted, and under which code

Only `POST /v1/chat/completions` spends tokens. `POST /v1/tokenize` takes a slot of
the same rate window and is refused when a chat would be, but spends no tokens; it
never starts a model, and its text is at most 8 MiB (413 `too_large`). `/v1/models`, `/catalog` and
`/switch` leave one usage line each and spend nothing, so a key that is out of
budget can still see what is on offer.

A chat is measured against up to two counters:

| caller | counters | codes over it |
|---|---|---|
| a key listed in `app_keys` sending `X-Rig-End-User` | the app's own, then the person's | `app_rate_limited`, `app_daily_tokens`; `person_rate_limited`, `person_daily_tokens` |
| any other customer key | the person's (`subject`) | `person_rate_limited`, `person_daily_tokens` |
| one of your own keys (no subject) | the key's | `rate_limit_exceeded`, `quota_exceeded` |

The person's counter is one window and one daily total for everything that
person does, whichever app carries them and whichever of their keys they hold —
so an app cannot spend a second person's budget through the first, and a person
with three keys has 200k tokens between them, not 600k. A person's terms are
`[key_defaults]` unless one of their keys has been given different ones, and
then the tightest of them: 200k is not had by reaching for another key. A key
left unlimited (`0`) means the person is unlimited on that count. With
`account_daily_tokens` in the config, every person has that daily total and the
budgets of their keys count for nothing; the rate still comes from the keys. The app's
counter is the app key's own `rate_limit_per_min` / `daily_token_budget`, or the
global rate when it has none: the ceiling on everything that app carries.

`/admin/usage` reports the same window per person, in its `subjects`: for each
one, every day's requests and tokens, split into `own_keys` (their own keys,
nothing carried) and `apps` (lines carrying an `X-Rig-End-User` — counted once,
there, even when the key is theirs), with `remaining_today` against the terms
above.

## Usage log

One JSON line per chat that reached an engine, to `usage_log` and to stdout:

```json
{"duration_ms": 813.9, "machine": "home", "model": "home/qwen2.5-7b-instruct-q4_k_m",
 "prev": "9b2f…", "region": "CA", "seq": 41,
 "status": 200, "time": "2026-12-20T18:03:18-0500", "tokens_in": 29,
 "tokens_out": 16, "user": "probe"}
```

Never a prompt, a completion, a key or a token — the same scrubbing that guards
error messages guards this file.

### Tamper-evident

Every line chains from the one before it: `seq` counts from 1 and `prev` is the
sha256 of the previous line's exact bytes (the first line's chains from a
fixed genesis). One lock guards the append, so concurrent requests keep the
chain valid, and a restart continues from the last line of the file. With
`checkpoint_every` (usage lines, default 100) and `log_key_file` (an
HMAC-SHA256 key), each Nth line is followed by a checkpoint line anchoring the
chain — and a clean shutdown anchors the last line if it is not anchored yet:

```json
{"checkpoint": 40, "hash": "3ad1…", "hmac": "e07c…", "time": "…"}
```

Check it with:

```bash
./rig-gateway verify-log /var/lib/rig-gateway/usage.jsonl \
    --key-file /etc/rig-gateway/secrets/usage-log.key
```

Editing, deleting or reordering a line is found at the line after it; a forged
or edited checkpoint, or a wrong key, is found at the checkpoint.

**The limit, stated plainly:** this is tamper-*evident*, not tamper-*proof*,
and the proof is only as strong as the key. Whoever holds `log_key_file` can
rewrite the log *and* re-sign it into a chain that verifies — so it proves to
an outsider that the log came from someone with the key and was not touched
afterwards, nothing more. Third-party proof would need asymmetric signatures
(a key the gateway cannot sign with) or an external anchor (publishing each
checkpoint hash somewhere the gateway cannot rewrite). Neither is implemented.

## Secrets

Every credential is a *path* in the config (`token_file`, `key_file`), read at
use time and cached for a few seconds. Nothing prints them: error messages and
the usage log pass through `Secrets.clean()`, which replaces any value this
process has read and anything that looks like `Bearer …`/`api_key=…`.

## Run it

```bash
./rig-gateway --config gateway.toml serve
./rig-gateway --config gateway.toml adduser alice --switch --region CA
./rig-gateway --config gateway.toml set-regions alice CA US
./rig-gateway --config gateway.toml users
./rig-gateway --config gateway.toml explain CA-1/qwen-32b
./rig-gateway --config gateway.toml keys
./rig-gateway --config gateway.toml set-limits brg_ABC123 --daily-tokens 50000
./rig-gateway verify-log /var/lib/rig-gateway/usage.jsonl --key-file …/usage-log.key
```

## Tests

```bash
python3 -m unittest discover -s tests       # about two minutes
```

Mocks on 127.0.0.1, ports 8603-8610; nothing real. The tests over HTTP start a mock rig-switch,
from a checkout beside this one (`../rig-switch`, or `RIG_SWITCH_DIR`); without it, or with one whose catalogue has no
`restricted` yet, they are skipped.

## Licence

[MIT](LICENSE).