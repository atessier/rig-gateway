# Installing rig-gateway as a service

Every command here is run **by hand, by you**, as root on the machine that
clients will talk to. The example has two machines: this one (`main`) and a `second` one at
192.0.2.20. This one is 192.0.2.10. Put your own names and addresses in their place.

What you end up with: one service listening on `127.0.0.1:8110`
that fronts every machine's models. Clients get one key per person; the gateway
holds the rig-switch tokens and the engine keys.

Layout:

| path | owner | mode | what |
|---|---|---|---|
| `/opt/rig-gateway/` | root | 0755 | the code (`rig-gateway`, `gateway.py`) |
| `/etc/rig-gateway/gateway.toml` | root:rig-gateway | 0640 | the config |
| `/etc/rig-gateway/users.json` | root:rig-gateway | 0640 | key hashes and permissions |
| `/etc/rig-gateway/secrets/` | root:rig-gateway | 0750 | the tokens and engine keys |
| `/var/lib/rig-gateway/` | rig-gateway | 0750 | the usage log (systemd's StateDirectory) |

## 1. The service user

```bash
sudo useradd --system --home /var/lib/rig-gateway --shell /usr/sbin/nologin rig-gateway
sudo install -d -o rig-gateway -g rig-gateway -m 0750 /var/lib/rig-gateway
id rig-gateway
```

No sudoers entry: the gateway only ever talks HTTP, it never runs systemctl.
That is what lets the unit set `NoNewPrivileges=yes`.

## 2. The code

From a checkout of this repository:

```bash
sudo install -d -m 0755 /opt/rig-gateway
sudo cp -a rig-gateway gateway.py README.md /opt/rig-gateway/
sudo cp -a deploy /opt/rig-gateway/deploy
sudo chown -R root:root /opt/rig-gateway
sudo chmod 0755 /opt/rig-gateway/rig-gateway
```

## 3. The config

```bash
sudo install -d -o root -g rig-gateway -m 0750 /etc/rig-gateway
sudo cp /opt/rig-gateway/deploy/gateway.toml.example /etc/rig-gateway/gateway.toml
sudo chown root:rig-gateway /etc/rig-gateway/gateway.toml
sudo chmod 0640 /etc/rig-gateway/gateway.toml
sudoedit /etc/rig-gateway/gateway.toml     # machines, ports, paths, rate limit
```

Keep `bind = "127.0.0.1"` unless you have a reason: step 7 is what keeps the
models reachable only through here.

## 4. The secrets — yours, by hand

The rig-switch tokens and the engine keys already exist on their machines. Copy
them into files only root and `rig-gateway` can read, under the names that the config uses:

```bash
sudo install -d -o root -g rig-gateway -m 0750 /etc/rig-gateway/secrets
secret() { sudo install -o root -g rig-gateway -m 0440 /dev/stdin "/etc/rig-gateway/secrets/$1"; }

# this machine: the token of its rig-switch, and the key of an engine that wants one
sudo cat /opt/rig-switch/token | secret main.token
cat ~/.config/qwen-api-key | secret qwen.key

# the second machine, over ssh
ssh you@192.0.2.20 'cat /opt/rig-switch/token' | secret second.token
ssh you@192.0.2.20 'cat ~/.config/engine-key' | secret second.key

sudo ls -l /etc/rig-gateway/secrets/     # every file -r--r----- root rig-gateway
```

A pipe keeps the value out of your shell history and out
of any file you did not mean to write. Never paste a token into a chat, a
ticket or a commit.

## 5. Keys for people

```bash
sudo /opt/rig-gateway/rig-gateway --config /etc/rig-gateway/gateway.toml adduser bob --switch
sudo /opt/rig-gateway/rig-gateway --config /etc/rig-gateway/gateway.toml adduser alice --uncensored --switch
sudo /opt/rig-gateway/rig-gateway --config /etc/rig-gateway/gateway.toml users
```

Each `adduser` prints a key **once** — hand it to that person straight away;
only its sha256 is stored. `revoke NAME` removes it at once.

## 6. The unit

From the checkout:

```bash
sudo install -o root -g root -m 0644 deploy/rig-gateway.service \
     /etc/systemd/system/rig-gateway.service
sudo systemctl daemon-reload
sudo systemctl enable --now rig-gateway.service
systemctl status rig-gateway.service --no-pager --lines=20
```

## 7. Checks

```bash
curl -s http://127.0.0.1:8110/health | head -c 300          # ok, every machine reachable
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8110/v1/models   # 401
K=<the key adduser printed>
curl -s -H "Authorization: Bearer $K" http://127.0.0.1:8110/v1/models | head -c 400
curl -s -H "Authorization: Bearer $K" -H 'Content-Type: application/json' \
     -d '{"model":"CA-1/strata","messages":[{"role":"user","content":"Say pong"}],"max_tokens":32}' \
     http://127.0.0.1:8110/v1/chat/completions | head -c 300
sudo tail -n 3 /var/lib/rig-gateway/usage.jsonl             # tokens and status, no content
```

A switch, if that user has `--switch`:

```bash
curl -s -H "Authorization: Bearer $K" -H 'Content-Type: application/json' \
     -d '{"model":"CA-1/qwen"}' http://127.0.0.1:8110/switch
unset K
```

## 8. Closing the side doors

The gateway is only the front if nothing else is a way in. The engines and the
rig-switches should answer this machine and nobody else.

On this machine, let them listen on 127.0.0.1. On the second one, let the firewall
allow the gateway only, for its rig-switch (8093) and its engine (8080):

```bash
sudo ufw default deny incoming            # keep a rule for your own ssh first
sudo ufw allow from 192.0.2.10 to any port 8093 proto tcp
sudo ufw allow from 192.0.2.10 to any port 8080 proto tcp
sudo ufw status numbered
```

A VPN with access rules, such as Tailscale's ACLs, is a good second lock: clients get
8110 on the gateway and nothing else. Afterwards look for what still listens to all:

```bash
ss -ltnp | grep -vE '127\.0\.0\.1|\[::1\]'
```

## 9. Optional: regions and tamper-evident logs (off until you turn them on)

Both features ship **off**.

**a) Regions.** Name each machine's and engine's region in
`/etc/rig-gateway/gateway.toml` (uncomment and edit the `--- regions ---`
block), put `region_policy = "enforce"` at the top level, give each key its
allow-list, then restart:

```bash
sudoedit /etc/rig-gateway/gateway.toml
sudo /opt/rig-gateway/rig-gateway --config /etc/rig-gateway/gateway.toml \
     adduser bob --switch --region CA            # or, for an existing key:
sudo /opt/rig-gateway/rig-gateway --config /etc/rig-gateway/gateway.toml \
     set-regions bob CA US
sudo systemctl restart rig-gateway
sudo /opt/rig-gateway/rig-gateway --config /etc/rig-gateway/gateway.toml users
```

A key with no regions reaches nothing; an engine with no region is never used;
a refusal is a 403 `region_not_allowed`. While `region_policy` is `"off"`
(the default) the region is only recorded in the usage log.

**b) Usage-log checkpoints.** Make a key file, point the config at it, and
check the chain once it has lines:

```bash
sudo install -o root -g rig-gateway -m 0440 /dev/null /etc/rig-gateway/secrets/usage-log.key
openssl rand -hex 32 | sudo tee /etc/rig-gateway/secrets/usage-log.key >/dev/null
sudo chown root:rig-gateway /etc/rig-gateway/secrets/usage-log.key
sudo chmod 0440 /etc/rig-gateway/secrets/usage-log.key
sudoedit /etc/rig-gateway/gateway.toml     # uncomment checkpoint_every / log_key_file
sudo systemctl restart rig-gateway
sudo /opt/rig-gateway/rig-gateway verify-log /var/lib/rig-gateway/usage.jsonl \
     --key-file /etc/rig-gateway/secrets/usage-log.key
```

Without `log_key_file` the log still chains every line (seq + prev) but gets
no checkpoints, and the service warns once at startup. Keep the key file out
of any backup you would hand to a third party: whoever holds it can re-sign a
rewritten log (see the README's note on the limit of this scheme).

## 10. Optional: the admin API for customer keys (off until you turn it on)

The gateway ships with no second listener: without an `admin_port` there is
nothing to reach but 8110. Turning it on gives you `POST /admin/keys` and
friends, so a customer key can be made without a shell on this machine.

**a) The token — yours, by hand.** Same rules as the other secrets: only root
and `rig-gateway` read it, and it never lands in a chat, a ticket or a commit.

```bash
openssl rand -hex 32 | sudo tee /etc/rig-gateway/secrets/admin.token >/dev/null
sudo chown root:rig-gateway /etc/rig-gateway/secrets/admin.token
sudo chmod 0440 /etc/rig-gateway/secrets/admin.token
sudo ls -l /etc/rig-gateway/secrets/admin.token    # -r--r----- root rig-gateway
```

**b) The config.** In `/etc/rig-gateway/gateway.toml`, uncomment the admin
block and check `[key_defaults]` — what every customer key is born with:

```bash
sudoedit /etc/rig-gateway/gateway.toml
```

```toml
[key_defaults]                 # a request cannot raise any of this
uncensored = false
switch = false
regions = ["CA"]
rate_limit_per_min = 60
daily_token_budget = 200000
max_keys_per_subject = 2

admin_bind = "127.0.0.1"       # loopback: not in the firewall rules of step 8
admin_port = 8111
admin_token_file = "/etc/rig-gateway/secrets/admin.token"
```

**c) Restart and check.** With no `admin_token_file`, or a port out of range,
the service says so once and keeps serving 8110 alone:

```bash
sudo systemctl restart rig-gateway
journalctl -u rig-gateway -n 5 --no-pager          # "admin API on http://127.0.0.1:8111/"
ss -ltnp | grep -E ':(8110|8111)\b'                # both on 127.0.0.1, nothing on 0.0.0.0
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8111/admin/keys    # 401 without a token
```

**d) Make, list and revoke a key.** The token grants the *creation* of keys for
any subject — it is not an account, and nothing here checks that the subject
exists or owns anything. Anyone who can reach 8111 with it can hand out keys
within `[key_defaults]`, so keep it to the machine and treat it like a
rig-switch token.

```bash
A=<the token from step a>
curl -s -H "Authorization: Bearer $A" -H 'Content-Type: application/json' \
     -d '{"subject":"someone@example.com","label":"laptop"}' \
     http://127.0.0.1:8111/admin/keys
# {"key":"brg_…","key_id":"brg_…","label":"laptop","status":"active", …}
#    ^ the key itself comes back exactly once: pass it on, it is not stored

curl -s -H "Authorization: Bearer $A" \
     'http://127.0.0.1:8111/admin/keys?subject=someone@example.com'   # the record, no key
curl -s -H "Authorization: Bearer $A" 'http://127.0.0.1:8111/admin/usage?days=7'
# "keys" per key and "subjects" per person: each day's requests and tokens,
# split into own_keys and apps (the lines carrying an X-Rig-End-User), with
# remaining_today against the terms that person is held to
curl -s -X DELETE -H "Authorization: Bearer $A" \
     'http://127.0.0.1:8111/admin/keys/brg_ABC123?subject=someone@example.com'
# 403 subject_mismatch when the subject is not the key's own; 400 without one
unset A
```

**e) Limits, on the CLI.** The admin API never moves a rate or a budget — a key
keeps what `[key_defaults]` gave it until you say otherwise:

```bash
sudo /opt/rig-gateway/rig-gateway --config /etc/rig-gateway/gateway.toml keys
sudo /opt/rig-gateway/rig-gateway --config /etc/rig-gateway/gateway.toml \
     set-limits brg_ABC123 --rate 30 --daily-tokens 50000
```

A chat over its limit is refused with 429 before any engine is touched, and the
`code` names the counter that said no: `person_daily_tokens` /
`person_rate_limited` for a customer key or an `X-Rig-End-User` chat (the
person's one window and one daily total, whichever app carries them), `app_*`
for the app's own ceiling, and `rate_limit_exceeded` / `quota_exceeded` for one
of your own keys. `resets_at` is the next UTC midnight; the count is read back
from the usage log, so a restart hands out no fresh budget. Only
`POST /v1/chat/completions` is counted — the listings and `/switch` leave a line
and spend nothing. To turn the whole thing off again, comment
the three `admin_*` lines and restart: 8111 disappears and the keys already made
keep working.

## 11. Uninstall

```bash
sudo systemctl disable --now rig-gateway.service
sudo rm /etc/systemd/system/rig-gateway.service
sudo rm -r /etc/rig-gateway            # config, key hashes, secrets
sudo rm -r /var/lib/rig-gateway
sudo rm -r /opt/rig-gateway
sudo userdel rig-gateway
sudo systemctl daemon-reload
```

The keys you handed out stop working with the service; revoke them anywhere
else they were used.