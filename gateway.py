#!/usr/bin/python3.12
"""rig-gateway: one OpenAI-compatible front for every model on every rig.

A client talks to this with one API key and a model id like
"second/llama-restricted". The gateway asks each machine's rig-switch what is
offered and what runs, starts what has to be started (when the caller may), and
forwards the chat to the engine that answers it — streaming and non-streaming,
images included. No machine's internals reach the client, and nothing reaches a
machine except the chat itself.

    rig-gateway serve  [--config PATH] [--bind HOST] [--port N]
    rig-gateway adduser NAME [--restricted] [--switch] [--region R …]  # key once
    rig-gateway set-regions NAME REGION …
    rig-gateway revoke NAME
    rig-gateway users                                    # names and flags only
    rig-gateway keys [--subject EMAIL]                   # customer keys: ids and records
    rig-gateway set-limits NAME_OR_KEY_ID [--rate N] [--daily-tokens N]

Config (TOML) — see deploy/gateway.toml.example:

    bind, port          where to listen (default 127.0.0.1; serve() refuses to
                        start without a port)
    admin_bind          where the admin API listens (default 127.0.0.1)
    admin_port          the admin API's port. There is no default: without one
                        there is no admin listener at all
    admin_token_file    the admin bearer token, by path; read at use time, never
                        logged, never in an error
    key_defaults        what a customer key is born with: restricted, switch,
                        regions, rate_limit_per_min, daily_token_budget and
                        max_keys_per_subject. A request over the admin API
                        cannot set or raise any of them
    account_daily_tokens  the tokens a person (an email address) may use per UTC
                        day, in all their chats together, whatever app or key
                        carries them; 0 is unlimited. The budgets of their own
                        keys then count for nothing. Absent: those budgets
                        decide, or key_defaults' for a person without a key
    users_file          JSON file of hashed keys and permissions
    family_labels       optional [family_labels] table: a family id mapped to
                        a friendly label ("qwen4-unc-v6" = "Qwen4 restricted").
                        /catalog and /v1/models then carry "label" for every
                        family and for any/<family>; a family with no label
                        there falls back to its id
    read_timeout_s      how long one completion may take, first byte included
                        (default 900). Connecting to an engine is separate and
                        quick (5 s); catalog and /v1/models keep 15 s.
    usage_log           JSON Lines file; also echoed to stdout. Every line
                        chains from the one before it (seq + prev), and every
                        `checkpoint_every` usage lines an HMAC-SHA256
                        checkpoint line anchors the chain — `rig-gateway
                        verify-log` checks both
    checkpoint_every    append a checkpoint line every N usage lines (default
                        100; 0: none). A clean shutdown (Ctrl-C, SIGTERM)
                        anchors the last line if it is not anchored yet
    log_key_file        the checkpoint key; no readable file means no
                        checkpoints and one warning at startup
    rate_limit_per_min  per user key (0 = off)
    app_keys            keys allowed to set X-Rig-End-User: the usage log then
                        carries the end user's email (end_user). Empty (the
                        default): nobody may
    catalog_ttl_s       how long a machine's catalogue is trusted
    switch_timeout_s    how long a switch may take
    ready_timeout_s     how long an engine may take to answer once started

    region_policy         "off" (default: regions are recorded but never
                          enforced) or "enforce" (below)
    [[machine]]
    name = "main"              the machine's internal name: config and usage
                               log only, never a response (ids carry the
                               display name — see below)
    catalog = "http://…:8093"  that machine's rig-switch (omit when the machine
                               is only an engine: then its /v1/models is listed)
    token_file = "…"           the rig-switch bearer token, by path
    auto_switch = true         may a chat start this machine's model?
    region = "CA"              where this machine is (ISO 3166 code, optional
                               subdivision: "CA", "CA-QC")
    display_name = "CA-1"      the name clients see for this machine: the id
                               prefix, /catalog and X-Rig-Machine; absent: the
                               internal name. Must be unique across machines.
    location_label             where it is, province level only ("Ontario,
                               Canada") — never a street address
    lat, lon                   the spot on the map, both or neither: a
                               province-level centre, never a home address
    [[machine.upstream]]
    model = "strata"           a catalogue id, a family, or "*" for the rest
    url = "http://…:8096/v1"   where that model's engine answers
    key_file = "…"             the engine's API key, by path (optional)
    region = "US-VA"           overrides the machine's region for this engine

Customer keys: a key of a customer — "brg_" + 32 random bytes — is made over the
admin API (POST /admin/keys, its subject and label, nothing else) and is born
with what [key_defaults] says: restricted, switch, regions, rate_limit_per_min,
daily_token_budget and the subject's max_keys_per_subject. Only its sha256 is
stored, next to a public key_id ("brg_" plus its first six characters), the
subject, the label, created, last_used (moved at most once a minute) and the
status; a usage line names the key by its id, never by the customer's email.
Neither the admin API nor a request can raise any of it: `keys` and
`set-limits` on the CLI are the only way to move a limit.

Budgets: a key with a daily_token_budget is refused with 429
"quota_exceeded" and the next UTC midnight in "resets_at" once it has spent the
day's tokens, before any switch or engine contact. The spend is counted after
the call, so a request that crosses the line is served — the next one is the
refused one — and the counters are read back from the usage log, so a restart
hands out no fresh budget. A key with a rate_limit_per_min of its own is limited
by that instead of the global one; 0 means unlimited either way.

What counts: only POST /v1/chat/completions spends tokens, and it takes a
rate-window slot. POST /v1/tokenize (how many tokens a text is, for the model's
engine) takes a slot of the same window and no tokens; a spent daily budget
refuses it too, and it never starts a model. /v1/models, /catalog and /switch are still
logged, one usage line each, and never counted: a listing or a switch by a key
over its limit still works, so nothing can be read or stopped by a spent budget.

Ids the client sees: "<machine>/<id>", "<machine>/<family>" for every family in
a catalogue, and for a machine without one "<machine>/<live id>" — where
<machine> is the machine's display name, never its internal name (an internal
name still resolves in a request, for compatibility). A family whose members
live on two or more machines is also offered as "any/<family>": a request for
it is answered by a running member, else by a starting one (waited for, as for
a single model), else by one on a machine the key may switch (else 409), and
the reply says which machine answered in the X-Rig-Machine header — the
display name again. No response a key holder sees carries an internal machine
name; the usage log keeps them. Permissions:
a user without "restricted" never sees and cannot use a model the catalogue
flags restricted; a user without "switch" never starts anything. A catalogue
model flagged is_chat = false (an image or embedding server) is no chat model:
it is never listed in /v1/models or /catalog, and /v1/chat/completions refuses
it with 400 "not a chat model". /switch still starts one, for an operator who
names it on purpose — the gateway does not hide a machine's own units.

Regions: every machine and every upstream may carry a region. With
region_policy = "enforce" a key with a "regions" allow-list only sees and only
gets chat completions from models whose serving region it allows — "CA" allows
"CA" and its sub-regions "CA-QC". A key with no regions then gets nothing, an
engine with no region is never used, and a refusal is answered with 403
"region_not_allowed" before any switch, catalogue call or engine contact. With
the default "off" the region is recorded in the usage log and nothing else
changes.

Capabilities: what a rig-switch catalogue says about a model is passed through
as it is. "vision" (that model reads images) is reported per model in
/v1/models and /catalog, and per family — a family has vision only when every
one of its chat members does, so a client never offers an upload to a model
that cannot fill it. A machine without a catalogue has no vision field at all:
the client falls back on its own knowledge, not on a guess from the gateway.

Family labels: the optional [family_labels] table names a family the way an
operator wants clients to show it. Every family entry — "<machine>/<family>"
in /v1/models, "family_labels" per machine and "label" on any/<family> in
/catalog — carries "label"; a family the table does not name falls back to its
id. A label is display text only: it changes nothing about what a key may use,
and the ids stay as they are.

Standard library only. Secrets are read from the paths above at use time and
never appear in a response, a log line or an error message.
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import hmac
import http.client
import http.server
import json
import math
import os
import re
import secrets as pysecrets
import signal
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from pathlib import Path

HOME = Path(os.path.expanduser("~"))
DEFAULT_CONFIG = HOME / ".config" / "rig-gateway" / "gateway.toml"
USER_AGENT = "rig-gateway/1.0"
MAX_BODY = 32 * 1024 * 1024
TOKENIZE_TIMEOUT_S = 30     # a count takes an engine well under a second
TOKENIZE_MAX_BYTES = 8 * 1024 * 1024    # of text to count, in UTF-8
CONNECT_TIMEOUT_S = 5.0        # reaching an engine: quick or it is not there
DEFAULT_READ_TIMEOUT_S = 900.0  # waiting for a completion: a cold model is slow
SMALL_CALL_TIMEOUT_S = 15.0    # catalog, /v1/models, /api/job: nothing patient


ENGINE_ERROR_MAX = 64 * 1024    # of an engine's error, how much is read
# An engine's 401 or 403 is about the gateway's key, not the client's: said without detail
UPSTREAM_AUTH = {"message": "the gateway's credentials for this engine were refused",
                 "type": "upstream_error", "code": "upstream_auth"}

# A word that announces a credential, and what follows it. Not "a 1048576-token context":
# that is a size, and engines say it in their errors.
_SCRUB = re.compile(r"(?i)\b(?!(?<=\d-)token [a-z]{1,12}\b)"
                    r"(bearer|api[-_ ]?key|x-api-key|token|password|secret)(\W{1,3})(\S+)")
# What is a key by its looks, whatever is before it: this gateway's own two kinds ("brg_"
# and six characters is a key_id, and stays), sk-..., and 32 or more letters and digits.
_KEYS = re.compile(r"\b(?:rgw_|brg_)[A-Za-z0-9_-]{20,}|\bsk-[A-Za-z0-9_-]{16,}"
                   r"|(?<![A-Za-z0-9])(?=[A-Za-z]*[0-9])(?=[0-9]*[A-Za-z])[A-Za-z0-9]{32,}")


def scrub(text: str) -> str:
    """Strip anything that looks like a credential out of a message."""
    if not text:
        return text
    return _KEYS.sub("***", _SCRUB.sub(lambda m: m.group(1) + m.group(2) + "***", text))


class Secrets:
    """Every secret this process has read, so none can leak through a message."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._vals: set[str] = set()
        self._cache: dict[str, tuple[float, str | None]] = {}

    def get(self, path: str | os.PathLike | None) -> str | None:
        """Read a key/token file, cached for 5 s. A missing file is not an error."""
        if not path:
            return None
        try:
            st = os.stat(path)
            ck = f"{path}:{st.st_mtime_ns}:{st.st_size}"
        except OSError:
            ck = str(path)
        now = time.monotonic()
        with self._lock:
            hit = self._cache.get(ck)
            if hit and now - hit[0] < 5.0:
                return hit[1]
        try:
            value = Path(path).read_text().strip() or None
        except OSError:
            value = None
        if value and len(value) >= 8:
            with self._lock:
                self._vals.add(value)
        with self._lock:
            self._cache[ck] = (now, value)
        return value

    def clean(self, text: str) -> str:
        """Known secret values first — a pattern scrubber would only eat part of
        one — then anything that looks like a credential."""
        out = text or ""
        with self._lock:
            vals = list(self._vals)
        for v in vals:
            if v and v in out:
                out = out.replace(v, "***")
        return scrub(out)


# --------------------------------------------------------------------------- regions

REGION_RE = re.compile(r"^[A-Z]{2}(?:-[A-Za-z0-9]{1,3})?$")   # "CA", "CA-QC", "DE-BY"


def check_region(value) -> str | None:
    """A region string, validated; None when not set. Raises ValueError on
    anything that is not an ISO 3166 code with an optional subdivision."""
    if value in (None, ""):
        return None
    text = str(value).strip()
    if not REGION_RE.match(text):
        raise ValueError(f"region must be an ISO 3166 code like \"CA\" or \"CA-QC\", got {value!r}")
    return text


def check_label_text(value, what: str, limit: int) -> str | None:
    """A short display string, validated; None when not set."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{what} must be a string, got {value!r}")
    if value.strip() == "":
        return None
    text = str(value).strip()
    if len(text) > limit:
        raise ValueError(f"{what} must be {limit} characters or fewer")
    if any(ord(c) < 32 for c in text):
        raise ValueError(f"{what} must not hold control characters")
    return text


def parse_family_labels(raw) -> dict[str, str]:
    """The [family_labels] table: family id -> friendly label.

    Values are display text, validated like a machine's display_name: a string
    of 60 characters or fewer, no control characters. A blank value is dropped
    (the family then falls back to its id); anything else malformed is refused
    at load, not at serve time.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"family_labels must be a table of \"family\" = \"label\", got {raw!r}")
    out: dict[str, str] = {}
    for fam, label in raw.items():
        key = str(fam).strip()
        if not key or "/" in key:
            raise ValueError(f"family_labels keys name one family, got {fam!r}")
        text = check_label_text(label, f"family_labels[{key!r}]", 60)
        if text:
            out[key] = text
    return out


def check_coord(value, lo: float, hi: float, what: str) -> float | None:
    """A latitude or longitude, validated; None when not set."""
    if value is None or value == "":
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{what} must be a number, got {value!r}")
    if not lo <= f <= hi:
        raise ValueError(f"{what} must be between {lo:g} and {hi:g}, got {f:g}")
    return f


def region_match(allowed: str, served: str) -> bool:
    """Whether an allow-listed region covers a serving region: a region allows
    itself and every sub-region under it — "CA" allows "CA" and "CA-QC", but
    "CA-QC" does not allow "CA"."""
    return bool(allowed) and bool(served) and (served == allowed or served.startswith(allowed + "-"))


def region_allowed(regions, served: str | None) -> bool:
    """Whether any allow-listed region covers the serving region."""
    if not served:
        return False   # an engine with no region is never used under enforce
    return any(region_match(str(a), served) for a in (regions or []))


# --------------------------------------------------------------------------- config

def entry_http_port(entry: dict | None) -> int | None:
    """The port a catalogue entry says its model actually answers on:
    "local_port" when the entry sets one (the real HTTP port beside a control
    port, as Strata's is), else "port". None when the entry sets neither or
    sets something unusable — the configured URL then stands."""
    if not isinstance(entry, dict):
        return None
    for key in ("local_port", "port"):
        v = entry.get(key)
        if isinstance(v, int) and not isinstance(v, bool) and 0 < v < 65536:
            return v
    return None


def entry_start_timeout(entry: dict | None) -> int | None:
    """The seconds a catalogue entry says its engine may take to load, when
    it declares one; None otherwise (the caller then waits its own timeout)."""
    if not isinstance(entry, dict):
        return None
    v = entry.get("start_timeout")
    if isinstance(v, int) and not isinstance(v, bool) and v > 0:
        return v
    return None


def props_context(props: dict | None) -> int | None:
    """The tokens this engine started with, read from a GET /props answer, or
    None when it did not say.

    Both engines put it in the same place — `default_generation_settings.n_ctx`
    (llama.cpp's server, get_res_props, and Strata's serve/server.py, _props) —
    and a top-level `n_ctx` is taken too, for an answer that flattens it.
    Nothing is guessed: an engine that does not answer /props, one still
    loading (503), or one whose number is not a positive integer leaves the
    field out rather than reporting a context that is not there."""
    if not isinstance(props, dict):
        return None
    for src in (props.get("default_generation_settings"), props):
        if not isinstance(src, dict):
            continue
        v = src.get("n_ctx")
        if isinstance(v, int) and not isinstance(v, bool) and v > 0:
            return v
    return None


class Upstream:
    """Where one model's engine answers, the key it wants, and where it is."""

    def __init__(self, model: str, url: str, key_file: str | None, region: str | None = None):
        self.model = model          # a catalogue id, a family, or "*"
        self.url = url.rstrip("/")
        self.key_file = key_file
        self.region = region        # overrides the machine's region when set

    def with_port(self, port: int) -> "Upstream":
        """A copy that answers on `port`: the URL's port is replaced, its
        scheme, host and path stay, and the key and region come along. A
        catalogue entry's port wins over the engine-type default URL."""
        parts = urllib.parse.urlsplit(self.url)
        if not parts.hostname:
            return self
        try:
            if parts.port == port:
                return self
        except ValueError:
            pass
        host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
        return Upstream(self.model,
                        urllib.parse.urlunsplit((parts.scheme, f"{host}:{port}",
                                                 parts.path, parts.query, parts.fragment)),
                        self.key_file, self.region)

    @property
    def root(self) -> str:
        """The engine itself, without the OpenAI API's "/v1": where llama.cpp
        and Strata both serve /props. They have no /v1/props — it is a 404."""
        return self.url.removesuffix("/v1")

    def headers(self, secrets: Secrets) -> dict:
        h = {"Accept": "application/json", "User-Agent": USER_AGENT}
        key = secrets.get(self.key_file)
        if key:
            h["Authorization"] = f"Bearer {key}"
        return h


class Machine:
    def __init__(self, raw: dict, secrets: Secrets):
        self.name = str(raw.get("name") or "").strip()
        if not self.name or "/" in self.name or not re.match(r"^[A-Za-z0-9_.-]+$", self.name):
            raise ValueError(f"machine name must be a plain id: {raw.get('name')!r}")
        if self.name == "any":
            raise ValueError("the machine name \"any\" is reserved for any/<family> ids")
        self.secrets = secrets
        self.catalog_url = (str(raw["catalog"]).rstrip("/") if raw.get("catalog") else None)
        self.token_file = raw.get("token_file")
        self.auto_switch = bool(raw.get("auto_switch", False))
        self.switch_timeout_s = float(raw.get("switch_timeout_s") or 0)
        self.region = check_region(raw.get("region"))
        # How this machine presents itself in /catalog. All optional: without a
        # display_name clients see the machine name, and without a location
        # there is nothing to show on a map.
        self.display_name = check_label_text(raw.get("display_name"), "display_name", 60)
        self.location_label = check_label_text(raw.get("location_label"), "location_label", 120)
        self.lat = check_coord(raw.get("lat"), -90.0, 90.0, "lat")
        self.lon = check_coord(raw.get("lon"), -180.0, 180.0, "lon")
        if (self.lat is None) != (self.lon is None):
            raise ValueError(f"machine {self.name}: lat and lon go together "
                             f"(got lat={raw.get('lat')!r}, lon={raw.get('lon')!r})")
        ups = [Upstream(str(u.get("model", "*")), str(u["url"]), u.get("key_file"),
                        check_region(u.get("region")))
               for u in (raw.get("upstream") or []) if isinstance(u, dict) and u.get("url")]
        if not ups:
            raise ValueError(f"machine {self.name} has no [[machine.upstream]] entries")
        self.upstreams = ups
        self._lock = threading.Lock()
        self._catalog_cache: tuple[float, dict | None, float] | None = None     # when, what, how long it took
        self._live_cache: dict[str, tuple[float, list[str] | None]] = {}
        self._props_cache: dict[str, tuple[float, dict | None]] = {}

    def upstream_for(self, model: str, entry: dict | None = None) -> Upstream | None:
        """Exact catalogue id first, then a family, then "*" (the catch-all).
        When a catalogue entry is given and declares its port (local_port,
        else port), that port replaces the URL's: the entry is where this
        model answers, the configured URL is only the engine type's default."""
        up = (next((u for u in self.upstreams if u.model == model), None)
              or next((u for u in self.upstreams if u.model == "*"), None))
        if up is None:
            return None
        port = entry_http_port(entry)
        return up.with_port(port) if port else up

    def engine_upstream(self, model: str, entry: dict | None = None) -> Upstream | None:
        """The upstream the engine for this model actually answers on, in
        order of trust:

        1. the entry's `local_port` (a usable integer 1–65535) applied to the
           matched upstream — the real HTTP port beside a control door;
        2. else an upstream configured for this exact id (or family id — the
           same `u.model == model` match as upstream_for, gateway.py:414,
           never the "*" catch-all): kept as it is. The entry's raw `port` is
           never applied to it — that may be a keyed door (a proxy, 401
           without a key), and probing it once made the gateway answer 503
           "is starting" while the engine answered 200 on its own port;
        3. else the entry's `port` (usable) applied to the matched
           catch-all: with no configured engine for the id, the entry is the
           only word on where the model answers;
        4. else the matched upstream (the catch-all) as it is.

        None when nothing matches."""
        entry = entry if isinstance(entry, dict) else {}
        # the same match upstream_for uses (gateway.py:414-415): exact id or
        # family id first, then "*" — here the two are kept apart
        exact = next((u for u in self.upstreams
                      if u.model == model and u.model != "*"), None)
        star = next((u for u in self.upstreams if u.model == "*"), None)
        lp = entry.get("local_port")
        if isinstance(lp, int) and not isinstance(lp, bool) and 0 < lp < 65536:
            base = exact or star
            return base.with_port(lp) if base else None
        if exact is not None:
            return exact
        p = entry.get("port")
        if isinstance(p, int) and not isinstance(p, bool) and 0 < p < 65536:
            return star.with_port(p) if star else None
        return star

    @property
    def display(self) -> str:
        """The name this machine answers under everywhere a key holder can
        see: its display_name, or its own name when none is configured. The
        internal name (self.name) never goes out in a response — it stays in
        the config and the usage log."""
        return self.display_name or self.name

    def info(self) -> dict:
        """How this machine presents itself in /catalog: a display name (the
        machine name when none is configured) and, when configured, its
        province-level location. Never anything more precise than the config
        says — there is no address anywhere in here."""
        out: dict = {"display_name": self.display}
        if self.location_label:
            out["location_label"] = self.location_label
        if self.lat is not None:
            out["lat"], out["lon"] = self.lat, self.lon
        return out

    def serving_region(self, model: str) -> str | None:
        """The region a model's engine answers from: the upstream that would
        serve it (exact id first, else the catch-all), its own region if it
        sets one, else the machine's. None when no engine serves the model."""
        up = self.upstream_for(model)
        if up is None:
            return None
        return up.region or self.region

    def auth_headers(self) -> dict:
        h = {"Accept": "application/json", "User-Agent": USER_AGENT}
        token = self.secrets.get(self.token_file)
        if token:
            h["Authorization"] = f"Bearer {token}"
        return h

    def catalog(self, ttl: float) -> dict | None:
        """This machine's /api/catalog; None when it has no rig-switch, or when its
        catalogue cannot be read: no answer, an error, not JSON, or no model in it
        (a rig-switch whose config is broken lists none)."""
        if not self.catalog_url:
            return None
        with self._lock:
            if self._catalog_cache and time.monotonic() - self._catalog_cache[0] < ttl:
                return self._catalog_cache[1]
        t0 = time.monotonic()
        status, body, _ = http_json(self.catalog_url + "/api/catalog", headers=self.auth_headers(),
                                    timeout=SMALL_CALL_TIMEOUT_S)
        data = body if status == 200 and isinstance(body, dict) and isinstance(body.get("models"), list) \
            and any(isinstance(e, dict) and e.get("id") for e in body["models"]) else None
        with self._lock:  # the failure too, or one request would ask several times (see ask_again)
            self._catalog_cache = (time.monotonic(), data, time.monotonic() - t0)
        return data

    def ask_again(self, patient: bool = False) -> None:
        """Forget that the catalogue could not be read, so that this request asks
        for it and the normal rules are back with it. One that hung is only asked
        again when it is `patient`, or after the ttl: it would slow every listing."""
        with self._lock:
            hit = self._catalog_cache
            if hit and hit[1] is None and (patient or hit[2] < 1.0):
                self._catalog_cache = None

    def live_models(self, up: Upstream, ttl: float) -> list[str] | None:
        """The ids an engine reports for itself; None when it did not answer."""
        with self._lock:
            hit = self._live_cache.get(up.url)
            if hit and time.monotonic() - hit[0] < ttl:
                return hit[1]
        status, body, _ = http_json(up.url + "/models", headers=up.headers(self.secrets))
        ids: list[str] | None = None
        if status == 200 and isinstance(body, dict):
            ids = [str(m["id"]) for m in (body.get("data") or [])
                   if isinstance(m, dict) and m.get("id")]
        with self._lock:
            self._live_cache[up.url] = (time.monotonic(), ids)
        return ids

    def props(self, up: Upstream, ttl: float) -> dict | None:
        """This engine's GET /props, or None when it did not answer. The same
        door and the same key as every other call to it, and a failure is
        cached like one: a listing must not pay for a dead engine twice."""
        with self._lock:
            hit = self._props_cache.get(up.url)
            if hit and time.monotonic() - hit[0] < ttl:
                return hit[1]
        status, body, _ = http_json(up.root + "/props", headers=up.headers(self.secrets))
        data = body if status == 200 and isinstance(body, dict) else None
        with self._lock:
            self._props_cache[up.url] = (time.monotonic(), data)
        return data


class Config:
    def __init__(self, data: dict, path: Path, secrets: Secrets | None = None):
        self.path = Path(path)
        self.secrets = secrets or Secrets()
        self.bind = str(data.get("bind") or "127.0.0.1")
        self.port = int(data.get("port") or 0)
        self.users_file = data.get("users_file")
        self.usage_log = data.get("usage_log")
        # Where the out-of-service marks live: a small JSON file next to the
        # usage log by default, so a restart finds the machines still out.
        self.maintenance_file = data.get("maintenance_file")
        # checkpoint lines anchor the usage-log chain with an HMAC-SHA256 key
        # read from log_key_file; without that file there are none (and one
        # warning at startup). Default every 100 usage lines; 0 disables.
        raw_cp = data.get("checkpoint_every")
        self.checkpoint_every = max(int(raw_cp), 0) if raw_cp is not None else 100
        self.log_key_file = data.get("log_key_file")
        self.rate_limit_per_min = float(data.get("rate_limit_per_min") or 0)
        # Keys allowed to set X-Rig-End-User: the usage log then carries the
        # end user's email. Empty (the default): nobody may.
        self.app_keys = [str(x) for x in (data.get("app_keys") or [])]
        self.catalog_ttl_s = float(data.get("catalog_ttl_s") or 5)
        policy = str(data.get("region_policy") or "off").strip().lower()
        if policy not in ("off", "enforce"):
            raise ValueError(f"region_policy must be \"off\" or \"enforce\", got {policy!r}")
        self.region_policy = policy
        self.switch_timeout_s = float(data.get("switch_timeout_s") or 600)
        self.ready_timeout_s = float(data.get("ready_timeout_s") or 90)
        # A completion can take minutes on a cold model or a long prompt: the
        # connect is quick, the read is not.
        self.read_timeout_s = float(data.get("read_timeout_s") or DEFAULT_READ_TIMEOUT_S)
        # The admin API: a second listener, off unless admin_port says otherwise.
        # Its token is read from admin_token_file at use time, never in a
        # response, a log line or an error.
        self.admin_bind = str(data.get("admin_bind") or "127.0.0.1")
        self.admin_port = int(data.get("admin_port") or 0)
        self.admin_token_file = data.get("admin_token_file")
        self.key_defaults = KeyDefaults(data.get("key_defaults"))
        # A person's tokens a day, whatever keys they have; None: from the keys.
        self.account_daily_tokens: int | None = None
        if data.get("account_daily_tokens") is not None:
            value = data["account_daily_tokens"]
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError("account_daily_tokens must be a whole number, 0 or more")
            self.account_daily_tokens = value
        # [family_labels]: family id -> friendly label, for /catalog and
        # /v1/models. Empty without the table; families then show their id.
        self.family_labels = parse_family_labels(data.get("family_labels"))
        self.machines: list[Machine] = []
        seen = set()
        for raw in data.get("machine") or []:
            m = Machine(raw, self.secrets)  # one Secrets for the whole process
            if m.name in seen:
                raise ValueError(f"duplicate machine name: {m.name}")
            seen.add(m.name)
            self.machines.append(m)
        if not self.machines:
            raise ValueError("the config has no [[machine]] entries")
        seen_display = set()
        for m in self.machines:
            if m.display in seen_display:
                raise ValueError(f"duplicate machine display name: {m.display!r} "
                                 f"(model ids carry it — two machines cannot answer under one)")
            seen_display.add(m.display)

    def family_label(self, fam: str) -> str | None:
        """The configured label for a family, or None when the table does not
        name it — the caller then falls back to the family id."""
        return self.family_labels.get(str(fam).strip())

    def machine(self, name: str) -> Machine | None:
        return next((m for m in self.machines if m.name == name), None)

    def machine_by_display(self, display: str) -> Machine | None:
        """The machine a client-facing id names: ids carry the display name
        (internal names are still accepted, for anything that kept them)."""
        return next((m for m in self.machines if m.display == display), None)

    def resolve_machine(self, prefix: str) -> Machine | None:
        return self.machine(prefix) or self.machine_by_display(prefix)

    @property
    def machine_names(self) -> list[str]:
        return [m.name for m in self.machines]

    @property
    def maintenance_path(self) -> Path | None:
        """The JSON file the out-of-service marks live in: maintenance_file
        when the config names one, else next to the usage log (usage.jsonl ->
        usage-maintenance.json). None when there is neither: the marks then
        live in memory only and a restart brings every machine back in service."""
        if self.maintenance_file:
            return Path(self.maintenance_file)
        if self.usage_log:
            p = Path(self.usage_log)
            return p.with_name(p.stem + "-maintenance.json")
        return None


def load_config(path: Path, secrets: Secrets | None = None) -> Config:
    with open(path, "rb") as f:
        return Config(tomllib.load(f), path, secrets)


# --------------------------------------------------------------------------- http

def engine_open(url: str, payload: dict, headers: dict, read_timeout: float):
    """Open a completion request against an engine.

    Two timeouts, because they mean different things: connecting takes seconds
    or the engine is not there, while a completion may take minutes on a cold
    model or a long prompt. So the socket is opened with CONNECT_TIMEOUT_S and
    then re-armed with read_timeout for the request, the headers and every
    byte after them (an SSE stream is read line by line).

    Returns (conn, response); the caller must close both. Raises OSError or
    http.client.HTTPException when the engine could not be reached in time.
    """
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise ValueError(f"not an http url: {parts.scheme!r}")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    conn = http.client.HTTPConnection(parts.hostname, port, timeout=CONNECT_TIMEOUT_S)
    try:
        conn.connect()
        if conn.sock is not None:
            conn.sock.settimeout(read_timeout)
        conn.request("POST", parts.path or "/", body=json.dumps(payload).encode(),
                     headers={"Content-Type": "application/json", "User-Agent": USER_AGENT, **headers})
        return conn, conn.getresponse()
    except BaseException:
        conn.close()
        raise


def close_engine(conn, resp) -> None:
    for thing in (resp, conn):
        try:
            if thing is not None:
                thing.close()
        except Exception:
            pass


def http_json(url: str, method: str = "GET", body: dict | None = None, headers: dict | None = None,
              timeout: float = SMALL_CALL_TIMEOUT_S) -> tuple[int | None, object, str]:
    """One JSON call: (status, parsed body or None, error text)."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read(8 * 1024 * 1024)
            try:
                return r.status, json.loads(raw or b"null"), ""
            except ValueError:
                return r.status, None, "the reply was not JSON"
    except urllib.error.HTTPError as e:
        try:
            raw = e.read(1024 * 1024)
        except OSError:
            raw = b""
        try:
            return e.code, json.loads(raw or b"null"), ""
        except ValueError:
            return e.code, None, f"HTTP {e.code}"
    except (urllib.error.URLError, OSError, TimeoutError) as e:
        return None, None, str(getattr(e, "reason", e))[:200]


class RateLimiter:
    """A 60 s sliding window per counter. The window is the global
    rate_limit_per_min unless the counter carries one of its own, which it does
    when the CLI set it — a limit of one's own never raises the global one for
    anyone else.

    A chat is checked against several counters at once (the app it came through
    and the person behind it — see Gateway.count_targets), so the window is
    split in two: `peek` asks whether it would be allowed and takes nothing,
    `take` spends the slot once every counter has said yes. `check` is the old
    one-step act, for a single counter."""

    def __init__(self, per_min: float):
        self.per_min = float(per_min or 0)
        self._lock = threading.Lock()
        self._hits: dict[str, deque] = {}

    def effective(self, per_min: float | None) -> float:
        """The limit a counter is held to: its own when it carries one, the
        global rate_limit_per_min when it does not."""
        return self.per_min if per_min is None else float(per_min or 0)

    def peek(self, who: str, per_min: float | None = None) -> tuple[bool, float]:
        """Would this be allowed? Takes no slot."""
        limit = self.effective(per_min)
        if limit <= 0:
            return True, 0.0
        now = time.monotonic()
        with self._lock:
            q = self._hits.get(who)
            while q and now - q[0] >= 60.0:
                q.popleft()
            if q and len(q) >= limit:
                return False, round(60.0 - (now - q[0]), 1)
            return True, 0.0

    def take(self, who: str) -> None:
        """Spend one slot. Never refuses: peek first."""
        with self._lock:
            self._hits.setdefault(who, deque()).append(time.monotonic())

    def check(self, who: str, per_min: float | None = None) -> tuple[bool, float]:
        """(allowed, seconds until the window has room again), and the slot is
        spent when it is allowed."""
        ok, wait = self.peek(who, per_min)
        if ok and self.effective(per_min) > 0:
            self.take(who)
        return ok, wait


PERSON = "person:"        # the counter id: everything one person does, keyed
                          # by the subject (an X-Rig-End-User or a key's own)


def quota_id(user: dict) -> str | None:
    """What the usage log and the budget count a caller by: a customer key's
    id, or the name of one of the operator's own."""
    return user.get("key_id") or user.get("name")


class Quota:
    """Tokens per counter per UTC day — in and out together.

    The count is rebuilt from the usage log, so a restart hands out no fresh
    budget: what a key used today is what it has used, and a day that began
    while the process was down is counted the same as one that did not. The
    check happens before a request and the spend after it, so a request that
    crosses the budget is served — the next one is the one refused. A counter
    with no budget of its own, or a budget of 0, is unlimited.

    A counter is any string, and `attrib` says which ones a line of the usage
    log belongs to — the key, the person behind it and the app it came through
    (Gateway.count_ids). By default it is the one the log names: key_id or
    user, as before."""

    def __init__(self, usage_log: str | os.PathLike | None = None, now=time.time,
                 attrib=None):
        self.usage_log = usage_log
        self._now = now
        self._lock = threading.RLock()
        self._day = 0
        self._used: dict[str, int] = {}
        self.attrib = attrib or self._by_key
        self.rebuild()

    @staticmethod
    def _by_key(obj: dict) -> list[str]:
        ident = obj.get("key_id") or obj.get("user")
        return [str(ident)] if ident else []

    def rebuild(self) -> None:
        """Today's total per counter, read from the log."""
        day = utc_day(self._now())
        used: dict[str, int] = {}
        for obj in read_usage_lines(self.usage_log):
            epoch = parse_log_time(obj.get("time"))
            if epoch is None or utc_day(epoch) != day:
                continue
            tin, tout = _tokens(obj)
            for ident in self.attrib(obj):
                used[str(ident)] = used.get(str(ident), 0) + tin + tout
        with self._lock:
            self._day, self._used = day, used

    def _roll(self) -> None:
        """A new UTC day is a new budget, counted from the log like any other."""
        if utc_day(self._now()) != self._day:
            self.rebuild()

    def now(self) -> float:
        return self._now()

    def resets_at(self) -> int:
        """When the refused key gets its budget back: the next UTC midnight."""
        with self._lock:
            self._roll()
            return self._day + 86400

    def allowed(self, ident: str | None, budget) -> bool:
        if not ident or not budget:
            return True
        with self._lock:
            self._roll()
            return self._used.get(str(ident), 0) < int(budget)

    def used(self, ident: str | None) -> int:
        with self._lock:
            self._roll()
            return self._used.get(str(ident), 0)

    def spend(self, ident: str | None, tokens) -> None:
        if not ident:
            return
        with self._lock:
            self._roll()
            self._used[str(ident)] = self._used.get(str(ident), 0) + max(int(tokens or 0), 0)


GENESIS = b"rig-gateway log genesis"
"""The first line of a usage log chains from the sha256 of these bytes, so a
log that starts anywhere else is missing its beginning."""


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class UsageLog:
    """One JSON line per chat: who, what, how many tokens, how long, how it
    ended — and the chain that makes tampering visible. Never a prompt, a
    completion or a key.

    Every usage line carries "seq" (counting from 1) and "prev" (the sha256 of
    the previous line's exact bytes; the first line's is the sha256 of
    GENESIS). One lock guards the append, so concurrent requests keep the
    chain valid, and a restart continues from the last line of the file.

    Every `checkpoint_every` usage lines, and when a key is readable from
    `log_key_file`, a checkpoint line {"checkpoint": seq, "hash": sha256 of
    that line's bytes, "hmac": HMAC-SHA256 of the hash with that key} is
    appended: an anchor an outsider can verify with the key alone. Without
    the file there are no checkpoints and one warning at startup.
    close() anchors the last line on a clean shutdown, so the log never ends
    on an unanchored usage line.
    """

    def __init__(self, path: str | os.PathLike | None, secrets: Secrets, echo: bool = True,
                 checkpoint_every: int = 0, log_key_file: str | None = None):
        self.path = Path(path) if path else None
        self.secrets = secrets
        self.echo = echo
        self.checkpoint_every = max(int(checkpoint_every or 0), 0)
        self.log_key_file = log_key_file
        self._lock = threading.Lock()
        self._seq = 0                                # seq of the last usage line
        self._prev = _sha256(GENESIS)                # chain: hash of the last line
        self._offset = 0                             # bytes in the file we know of
        self._anchored = 0                           # seq of the last anchored line
        if self.path:
            self._recover()
            if self.checkpoint_every > 0 and not secrets.get(log_key_file):
                print("rig-gateway: no usable log_key_file: the usage log gets no "
                      "checkpoint lines (set log_key_file to enable them)",
                      file=sys.stderr, flush=True)

    def _recover(self) -> None:
        """Continue from the last line of the file. An unreadable, empty or
        corrupt tail starts a fresh chain — verify-log will see the break."""
        self._seq, self._prev, self._offset = 0, _sha256(GENESIS), 0
        try:
            data = self.path.read_bytes()
        except OSError:
            return
        self._offset = len(data)
        lines = [ln for ln in data.split(b"\n") if ln.strip()]
        if not lines:
            return
        last = lines[-1]
        try:
            obj = json.loads(last)
        except ValueError:
            obj = {}
        s = obj.get("seq") or obj.get("checkpoint")
        if isinstance(s, int) and s > 0:
            self._seq = s
        if isinstance(obj.get("checkpoint"), int):
            self._anchored = obj["checkpoint"]   # the file ends on an anchor already
        self._prev = _sha256(last)

    def _resync(self) -> None:
        """If the file changed behind us (truncated, rotated, replaced), pick
        the chain up from what is there now."""
        try:
            size = self.path.stat().st_size
        except OSError:
            size = 0
        if size != self._offset:
            self._recover()

    def _append(self, blob: bytes) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "ab") as f:
            f.write(blob + b"\n")
        self._prev = _sha256(blob)
        self._offset += len(blob) + 1

    def write(self, **fields) -> None:
        obj = {"time": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **fields}
        if not self.path:
            if self.echo:
                print(json.dumps(obj, sort_keys=True), flush=True)
            return
        with self._lock:
            try:
                self._resync()
                obj["seq"] = self._seq + 1
                obj["prev"] = self._prev
                line = json.dumps(obj, sort_keys=True).encode()
                self._append(line)
                self._seq = obj["seq"]
                if self.checkpoint_every and self._seq % self.checkpoint_every == 0:
                    self._checkpoint(line, self._seq)
            except OSError as e:
                print(f"rig-gateway: usage log not writable: {e.__class__.__name__}",
                      file=sys.stderr, flush=True)
                return
        if self.echo:
            print(line.decode(), flush=True)

    def _checkpoint(self, line: bytes, seq: int) -> None:
        """Anchor this usage line: its hash, signed with the key file's key."""
        key = self.secrets.get(self.log_key_file)
        if not key:
            return
        h = _sha256(line)
        cp = {"checkpoint": seq, "hash": h, "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
              "hmac": hmac.new(key.encode(), h.encode(), hashlib.sha256).hexdigest()}
        self._append(json.dumps(cp, sort_keys=True).encode())
        self._anchored = seq

    def close(self) -> None:
        """On a clean shutdown, anchor the chain once more: if the last usage
        line is not anchored yet, append its checkpoint, so the log never ends
        on an unanchored line."""
        if not self.path or self.checkpoint_every <= 0 or self._seq <= 0:
            return
        if self._anchored == self._seq:
            return
        with self._lock:
            if self._anchored == self._seq:
                return
            try:
                data = self.path.read_bytes()
            except OSError:
                return
            for raw in reversed([ln for ln in data.split(b"\n") if ln.strip()]):
                try:
                    obj = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(obj, dict) and "checkpoint" not in obj and obj.get("seq") == self._seq:
                    self._checkpoint(raw, self._seq)
                    break


def verify_chain(path: str | os.PathLike, key: str | None = None):
    """Check a usage log: (ok, first_problem). A problem is
    (line_number, seq_or_None, why) — the first line whose chain, seq,
    checkpoint hash or hmac does not hold. Without `key` the checkpoint hashes
    are checked but their hmacs cannot be."""
    try:
        data = Path(path).read_bytes()
    except OSError as e:
        return False, (0, None, f"the log cannot be read: {e.__class__.__name__}")
    lines = [ln for ln in data.split(b"\n") if ln.strip()]
    prev = _sha256(GENESIS)
    expected_seq = 1
    usage: dict[int, bytes] = {}
    for n, raw in enumerate(lines, 1):
        try:
            obj = json.loads(raw)
        except ValueError:
            return False, (n, None, "the line is not valid JSON")
        if not isinstance(obj, dict):
            return False, (n, None, "the line is not a JSON object")
        if "checkpoint" in obj:
            seq = obj.get("checkpoint")
            if seq not in usage:
                return False, (n, seq if isinstance(seq, int) else None,
                               "the checkpoint anchors a line that is not in the log "
                               "(it was deleted)")
            h = _sha256(usage[seq])
            if obj.get("hash") != h:
                return False, (n, seq, "the checkpoint hash does not match the usage "
                                       "line it anchors (that line was edited)")
            if key is not None:
                want = hmac.new(key.encode(), h.encode(), hashlib.sha256).hexdigest()
                if not hmac.compare_digest(str(obj.get("hmac") or ""), want):
                    return False, (n, seq, "bad hmac on the checkpoint (the log or the "
                                           "key was touched, or it was forged)")
        else:
            seq = obj.get("seq")
            if seq != expected_seq:
                return False, (n, seq if isinstance(seq, int) else None,
                               f"seq {seq!r} where {expected_seq} was expected: a line "
                               "was deleted, inserted or reordered")
            if obj.get("prev") != prev:
                return False, (n, seq if isinstance(seq, int) else None,
                               "prev does not match the previous line: that line was "
                               "edited, deleted or reordered")
            usage[seq] = raw
            expected_seq = seq + 1
        prev = _sha256(raw)
    return True, None


# --------------------------------------------------------------------------- users

KEY_PREFIX = "brg_"        # a customer key: "brg_" + secrets.token_urlsafe(32)
KEY_ID_LEN = 6             # the visible part of its id: "brg_" + 6 chars
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]{2,}$")
STATUS_ACTIVE = "active"
STATUS_REVOKED = "revoked"
LAST_USED_MIN_S = 60.0     # last_used moves at most once a minute, not per request


def check_subject(value) -> str:
    """An email address, validated. Raises ValueError on anything else."""
    text = str(value or "").strip()
    if not EMAIL_RE.match(text) or len(text) > 200:
        raise ValueError(f"subject must be an email address, got {value!r}")
    return text


def check_label(value) -> str:
    text = str(value or "").strip()
    if len(text) > 120:
        raise ValueError("label must be 120 characters or fewer")
    if any(ord(c) < 32 for c in text):
        raise ValueError("label must not hold control characters")
    return text


def hash_key(key: str) -> str:
    return hashlib.sha256(str(key).encode()).hexdigest()


def make_key_id(token: str) -> str:
    """The visible id of a key: the prefix and its first six characters. An id
    is not a credential — it can never open a door — so it may be logged."""
    return KEY_PREFIX + token[:KEY_ID_LEN]


def new_customer_key() -> tuple[str, str]:
    """(key, key_id). The key exists only in the hands of whoever is told;
    nothing but its sha256 is ever stored."""
    token = pysecrets.token_urlsafe(32)
    return KEY_PREFIX + token, make_key_id(token)


class KeyDefaults:
    """What a customer key is born with. Fixed here — never in a request: no
    admin endpoint may set or raise a permission or a limit, only the CLI can
    move a limit afterwards and only a human can edit this file."""

    FIELDS = ("restricted", "switch", "regions", "rate_limit_per_min",
              "daily_token_budget", "max_keys_per_subject")

    def __init__(self, raw: dict | None = None, **overrides):
        raw = dict(raw) if isinstance(raw, dict) else {}
        raw.update(overrides)      # keyword overrides: for the CLI and the tests
        unknown = sorted(set(raw) - set(self.FIELDS))
        if unknown:
            raise ValueError(f"unknown key_defaults settings: {', '.join(unknown)} "
                             f"(known: {', '.join(self.FIELDS)})")
        self.restricted = bool(raw.get("restricted", False))
        self.switch = bool(raw.get("switch", False))
        regions = raw.get("regions")
        self.regions: list[str] = [check_region(r) for r in (["CA"] if regions is None else regions)]
        self.rate_limit_per_min = max(float(raw.get("rate_limit_per_min", 60) or 0), 0.0)
        self.daily_token_budget = max(int(raw.get("daily_token_budget", 200000) or 0), 0)
        self.max_keys_per_subject = max(int(raw.get("max_keys_per_subject", 2) or 0), 0)

    def as_dict(self) -> dict:
        return {"restricted": self.restricted, "switch": self.switch, "regions": list(self.regions),
                "rate_limit_per_min": self.rate_limit_per_min,
                "daily_token_budget": self.daily_token_budget,
                "max_keys_per_subject": self.max_keys_per_subject}


class Users:
    """Two kinds of key live in this one file, and only their hashes:

      {"users": {name:            {key_sha256, restricted, switch, regions, created}}}
      {"keys":  {key_id: {key_sha256, subject, label, created, last_used, status,
                          restricted, switch, regions, rate_limit_per_min,
                          daily_token_budget}}}

    "users" are the operator's own names, made with `adduser`; a file written
    before customer keys existed has no "keys" and still works. A customer key
    belongs to a subject (an email address), carries what [key_defaults] says,
    and has a visible key_id — "brg_" plus six characters — so the usage log
    and the admin API can name a key without holding it.
    """

    def __init__(self, path: str | os.PathLike):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._data: dict = {"users": {}, "keys": {}}
        self._mtime_ns: int | None = None
        self.reload()

    # What a record may hold. Both kinds: an operator's has no subject or status.
    FIELDS = frozenset(("key_sha256", "subject", "label", "created", "last_used", "status", "revoked",
                        "restricted", "switch", "regions", "rate_limit_per_min", "daily_token_budget"))

    def check(self) -> None:
        """Raises ValueError when a record has a setting that is not known, such
        as a permission by its older name: ignored, it would change what the key
        may do. Nothing starts, and the CLI changes nothing, until it is renamed."""
        with self._lock:
            self.reload()
            records = [r for part in self._data.values() for r in part.values() if isinstance(r, dict)]
        unknown = sorted({str(f) for r in records for f in r} - self.FIELDS)
        if unknown:
            raise ValueError(f"unknown settings in {self.path}: {', '.join(unknown)} "
                             f"(known: {', '.join(sorted(self.FIELDS))})")

    def reload(self) -> None:
        try:
            st = self.path.stat()
        except OSError:
            with self._lock:
                self._data, self._mtime_ns = {"users": {}, "keys": {}}, None
            return
        with self._lock:
            if self._mtime_ns == st.st_mtime_ns:
                return
            try:
                data = json.loads(self.path.read_text())
            except (OSError, ValueError):
                data = {}
            users = data.get("users") if isinstance(data, dict) else None
            keys = data.get("keys") if isinstance(data, dict) else None
            self._data = {"users": users if isinstance(users, dict) else {},
                          "keys": keys if isinstance(keys, dict) else {}}
            self._mtime_ns = st.st_mtime_ns

    def _write(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(self._data, indent=2, sort_keys=True) + "\n")
        os.replace(tmp, self.path)
        try:
            self._mtime_ns = self.path.stat().st_mtime_ns
        except OSError:
            self._mtime_ns = None

    def add(self, name: str, restricted: bool = False, switch: bool = False,
            regions: list[str] | None = None) -> str:
        """Create or replace a user. Returns the new key — the only time it exists."""
        if not re.match(r"^[A-Za-z0-9_.@-]{1,64}$", name or ""):
            raise ValueError(f"bad user name: {name!r}")
        key = "rgw_" + pysecrets.token_hex(24)
        with self._lock:
            self.reload()
            self._data["users"][name] = {"key_sha256": hashlib.sha256(key.encode()).hexdigest(),
                                         "restricted": bool(restricted), "switch": bool(switch),
                                         "regions": [check_region(r) for r in (regions or [])],
                                         "created": int(time.time())}
            self._write()
        return key

    def set_regions(self, name: str, regions: list[str]) -> bool:
        """Replace a user's region allow-list (empty clears it). False when
        there is no such user."""
        checked = [check_region(r) for r in regions]
        with self._lock:
            self.reload()
            user = self._data["users"].get(name)
            if not isinstance(user, dict):
                return False
            user["regions"] = checked
            self._write()
            return True

    def revoke(self, name: str) -> bool:
        with self._lock:
            self.reload()
            if name not in self._data["users"]:
                return False
            del self._data["users"][name]
            self._write()
            return True

    def describe(self) -> list[dict]:
        self.reload()
        with self._lock:
            return [{"name": n, "restricted": bool(u.get("restricted")), "switch": bool(u.get("switch")),
                     "regions": [str(r) for r in (u.get("regions") or [])]}
                    for n, u in sorted(self._data["users"].items())]

    # -- customer keys -------------------------------------------------------
    # Every record that leaves this class goes through key_view(): it never
    # carries the hash, and never the key.

    @staticmethod
    def key_view(key_id: str, rec: dict) -> dict:
        """A key record as the admin API and the CLI may see it: no hash."""
        return {"key_id": key_id, "subject": str(rec.get("subject") or ""),
                "label": str(rec.get("label") or ""), "created": int(rec.get("created") or 0),
                "last_used": int(rec.get("last_used") or 0), "status": str(rec.get("status") or ""),
                "restricted": bool(rec.get("restricted")), "switch": bool(rec.get("switch")),
                "regions": [str(r) for r in (rec.get("regions") or [])],
                "rate_limit_per_min": rec.get("rate_limit_per_min"),
                "daily_token_budget": rec.get("daily_token_budget")}

    def active_keys(self, subject: str) -> list[dict]:
        with self._lock:
            self.reload()
            return [(kid, r) for kid, r in self._data["keys"].items()
                    if isinstance(r, dict) and str(r.get("subject")) == subject
                    and r.get("status") == STATUS_ACTIVE]

    def create_key(self, subject, label: str, defaults: KeyDefaults) -> tuple[str, dict]:
        """(key, view). The key exists only here, once. Raises ValueError for a
        bad subject or label, and LookupError when the subject already holds
        max_keys_per_subject active keys."""
        subj, lab = check_subject(subject), check_label(label)
        if defaults.max_keys_per_subject <= 0:
            raise LookupError("a subject may hold no keys (max_keys_per_subject is 0)")
        with self._lock:
            self.reload()
            if len(self.active_keys(subj)) >= defaults.max_keys_per_subject:
                raise LookupError(f"{subj} already holds {defaults.max_keys_per_subject} keys")
            key, key_id = new_customer_key()
            while key_id in self._data["keys"]:
                key, key_id = new_customer_key()
            rec = {"key_sha256": hash_key(key), "subject": subj, "label": lab,
                   "created": int(time.time()), "last_used": 0, "status": STATUS_ACTIVE,
                   "restricted": defaults.restricted, "switch": defaults.switch,
                   "regions": list(defaults.regions),
                   "rate_limit_per_min": defaults.rate_limit_per_min,
                   "daily_token_budget": defaults.daily_token_budget}
            self._data["keys"][key_id] = rec
            self._write()
        return key, self.key_view(key_id, rec)

    def list_keys(self, subject: str | None = None) -> list[dict]:
        with self._lock:
            self.reload()
            rows = [(kid, r) for kid, r in self._data["keys"].items() if isinstance(r, dict)]
        if subject:
            rows = [(kid, r) for kid, r in rows if str(r.get("subject")) == subject]
        return [self.key_view(kid, r) for kid, r in sorted(rows, key=lambda x: (x[1].get("created") or 0, x[0]))]

    def get_key(self, key_id: str) -> dict | None:
        with self._lock:
            self.reload()
            rec = self._data["keys"].get(key_id)
            return rec if isinstance(rec, dict) else None

    def revoke_key(self, key_id: str, subject: str | None = None) -> str:
        """"ok", "no_such_key" or "subject_mismatch" — a subject may only revoke
        its own key."""
        with self._lock:
            self.reload()
            rec = self._data["keys"].get(key_id)
            if not isinstance(rec, dict):
                return "no_such_key"
            if subject is not None and str(rec.get("subject")) != subject:
                return "subject_mismatch"
            rec["status"] = STATUS_REVOKED
            rec["revoked"] = int(time.time())
            self._write()
        return "ok"

    def touch(self, key_id: str, now: callable = time.time) -> None:
        """Record that a key was used — at most once a minute, so a busy key
        rewrites the file no more often than that."""
        with self._lock:
            self.reload()
            rec = self._data["keys"].get(key_id)
            if not isinstance(rec, dict):
                return
            stamp = int(now())
            if stamp - int(rec.get("last_used") or 0) < LAST_USED_MIN_S:
                return
            rec["last_used"] = stamp
            self._write()

    def set_limits(self, ident: str, rate=None, daily_tokens=None) -> str:
        """A per-key rate limit and daily token budget, by key_id or by the
        name of an operator's key: "key", "user" or "no_such". Only the CLI
        gets here, never the admin API."""
        with self._lock:
            self.reload()
            if ident in self._data["keys"]:
                rec, kind = self._data["keys"][ident], "key"
            elif ident in self._data["users"]:
                rec, kind = self._data["users"][ident], "user"
            else:
                return "no_such"
            if rate is not None:
                rec["rate_limit_per_min"] = max(float(rate), 0.0)
            if daily_tokens is not None:
                rec["daily_token_budget"] = max(int(daily_tokens), 0)
            self._write()
        return kind

    def authenticate(self, header: str | None) -> dict | None:
        """What a valid key is allowed to do: {"name"|"key_id", "restricted",
        "switch", "regions", "key_sha256"} for an operator's key, and for a
        customer key the record's subject, label, id and limits too."""
        if not header or not header.startswith("Bearer "):
            return None
        want = hashlib.sha256(header[7:].strip().encode()).hexdigest()
        self.reload()
        with self._lock:
            users = dict(self._data["users"])
            keys = {k: v for k, v in self._data["keys"].items()
                    if isinstance(v, dict) and v.get("status") == STATUS_ACTIVE}
        # compare_digest over the stored hash: a key check must not leak its
        # length or prefix through how long it takes
        for name, u in users.items():
            got = str((u or {}).get("key_sha256") or "")
            if got and hmac.compare_digest(got, want):
                return {"name": name, "restricted": bool(u.get("restricted")),
                        "switch": bool(u.get("switch")), "key_sha256": want,
                        "regions": [str(r) for r in (u.get("regions") or [])],
                        "kind": "operator", "key_id": None, "subject": None, "label": None,
                        "rate_limit_per_min": u.get("rate_limit_per_min"),
                        "daily_token_budget": u.get("daily_token_budget")}
        for key_id, rec in keys.items():
            got = str(rec.get("key_sha256") or "")
            if got and hmac.compare_digest(got, want):
                self.touch(key_id)
                return {"name": None, "restricted": bool(rec.get("restricted")),
                        "switch": bool(rec.get("switch")), "key_sha256": want,
                        "regions": [str(r) for r in (rec.get("regions") or [])],
                        "kind": "customer", "key_id": key_id,
                        "subject": str(rec.get("subject") or ""), "label": str(rec.get("label") or ""),
                        "rate_limit_per_min": rec.get("rate_limit_per_min"),
                        "daily_token_budget": rec.get("daily_token_budget")}
        return None


# --------------------------------------------------------------------------- models

def _is_chat(entry: dict | None) -> bool:
    """A catalogue entry is a chat model unless it says is_chat = false. The
    field defaults to true in rig-switch, so an older catalogue — or a machine
    with none — keeps offering everything it lists."""
    return bool((entry or {}).get("is_chat", True))


# --------------------------------------------------------------------------- usage by key

def utc_day(epoch: float) -> int:
    """The first second of the UTC day an epoch falls in. A UTC day is always
    86400 s, so this needs no timezone of its own."""
    return int(epoch) // 86400 * 86400


def parse_log_time(value) -> int | None:
    """The epoch a usage line's "time" field means, or None when it is not the
    format the log writes. Older lines are counted, not thrown away."""
    if not value:
        return None
    try:
        return int(datetime.datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%S%z").timestamp())
    except ValueError:
        return None


def read_usage_lines(path: str | os.PathLike | None):
    """Every line of a usage log that is JSON, one at a time. A line that cannot
    be read is skipped: a log the gateway is still writing may end mid-line."""
    if not path:
        return
    try:
        handle = open(path, "r", encoding="utf-8", errors="replace")
    except OSError:
        return
    with handle:
        for raw in handle:
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except ValueError:
                continue
            if isinstance(obj, dict) and "checkpoint" not in obj:
                yield obj


def _num(obj: dict, key: str) -> int:
    v = obj.get(key)
    return int(v) if isinstance(v, (int, float)) and v else 0


def _tokens(line: dict) -> tuple[int, int]:
    """(in, out) as a usage log line counts them."""
    return _num(line, "tokens_in"), _num(line, "tokens_out")


def usage_tokens(usage: dict | None) -> tuple[int, int]:
    """(in, out) as an engine's usage block counts them — the names differ from
    the log's, and both are read."""
    usage = usage or {}
    return _num(usage, "prompt_tokens"), _num(usage, "completion_tokens")


def _family_vision(entries: list[dict]) -> dict[str, bool]:
    """family name -> whether every chat member of it reads images.

    One member without the flag makes the whole family text-only: a client
    offers an upload to a family, and a request lands on whichever member the
    gateway picks, so the family is only as good as its weakest member.
    """
    out: dict[str, bool] = {}
    for e in entries:
        fam = e.get("family")
        if not fam:
            continue
        name, sees = str(fam), bool(e.get("vision"))
        out[name] = sees if name not in out else (out[name] and sees)
    return out


class AnyFamily:
    """any/<family>: one model whose members live on more than one machine.

    Listed like a model (with its members and their machines) so a client can
    see what answering it would cost; resolved by Gateway.resolve_any(), which
    picks the member and remembers which machine answered. Not a ModelRef:
    there is no single machine behind the id until a request picks one.
    """

    def __init__(self, fam: str, members: list[tuple[Machine, dict]], label: str | None = None):
        self.family = fam
        self.id = f"any/{fam}"
        self.members = members          # (machine, catalogue entry), config order
        # The [family_labels] entry, when the config names this family; the
        # listing falls back to the family id without it.
        self.label = label

    @property
    def machines(self) -> list[str]:
        """The display names of the member machines, sorted — what a client
        sees; the internal names never leave the gateway."""
        return sorted({m.display for m, _ in self.members})

    @property
    def vision(self) -> bool:
        """True only when every member this key may use reads images — the
        family is only as good as its weakest member, as everywhere else."""
        return all(bool(e.get("vision")) for _, e in self.members)

    @property
    def state(self) -> str:
        return "active" if any(str(e.get("state")) == "active" for _, e in self.members) else "inactive"

    def describe(self) -> dict:
        return {"id": self.id, "object": "model", "created": int(time.time()),
                "owned_by": "rig-gateway", "machine": "any", "family": self.family,
                "label": self.label or self.family,
                "state": self.state, "vision": self.vision,
                "members": [{"id": f"{m.display}/{e['id']}", "machine": m.display,
                             "display_name": m.display,
                             "state": e.get("state"), "label": e.get("label")}
                            for m, e in self.members],
                "machines": self.machines}


class ModelRef:
    """One model a client may ask for: a machine, the id it used, and the entry."""

    def __init__(self, machine: Machine, used_id: str, entry: dict | None, live_id: str | None,
                 family: str | None = None, model: str | None = None,
                 family_vision: bool | None = None, family_label: str | None = None):
        self.machine = machine
        self.id = used_id                 # what the client asked for: machine/<id or family>
        self.model = model or used_id.split("/", 1)[1]   # what to switch and match upstreams by
        self.entry = entry                # the catalogue entry, or None for a live-only machine
        self.live_id = live_id            # the id the engine knows it by
        self.family = family
        self.family_label = family_label  # the [family_labels] entry for a family ref
        # A family's vision is every member's, worked out where the family is
        # offered; None means "not a family" and the entry answers instead.
        self._family_vision = family_vision
        # The tokens the engine this model runs on started with, when the
        # gateway could ask for it (Gateway.context_of); None leaves it out.
        self.context: int | None = None
        # Maintenance state, stamped by Gateway._stamp: a model of a machine
        # the admin took out of service is listed as such, with the note.
        self.out_of_service = False
        self.oos_note: str | None = None

    @property
    def restricted(self) -> bool:
        """What the catalogue entry says: restricted, unless `restricted` is
        false. An entry without it is from a rig-switch that still uses the
        field's older name, so what it flags cannot be known: restricted. The
        same without an entry, when the machine has a rig-switch: its catalogue
        cannot be read. On a machine that has none, nobody flags anything."""
        if not self.entry:
            return bool(self.machine.catalog_url)
        return self.entry.get("restricted") is not False

    @property
    def vision(self) -> bool:
        """Whether this model reads images, as the catalogue says it does."""
        if self._family_vision is not None:
            return self._family_vision
        return bool((self.entry or {}).get("vision"))

    @property
    def is_chat(self) -> bool:
        return _is_chat(self.entry)   # a live-only ref (entry None) is a chat model

    @property
    def state(self) -> str:
        return str((self.entry or {}).get("state") or "unknown")

    def upstream(self, fallback: bool = False) -> Upstream | None:
        """Where this ref's model answers: the machine's upstream for the id
        (exact, family, catch-all), with the catalogue entry's own port when
        it declares one. `fallback` may take the machine's first upstream
        when no id matches at all — the entry's port still applies to it."""
        up = self.machine.upstream_for(self.model, self.entry)
        if up is None and fallback and self.machine.upstreams:
            first = self.machine.upstreams[0]
            port = entry_http_port(self.entry)
            up = first.with_port(port) if port else first
        return up

    def describe(self) -> dict:
        d = {"id": self.id, "object": "model", "created": int(time.time()),
             "owned_by": "rig-gateway", "machine": self.machine.display,
             "state": "out_of_service" if self.out_of_service else self.state}
        if self.out_of_service and self.oos_note:
            d["note"] = self.oos_note
        if self.entry:
            if self.family and self.model != str(self.entry.get("id")):
                # A family's own entry (its id is the family's, not the
                # member's) shows the family: its configured label, else
                # the family id — never one member's label, because whichever
                # member answers may change between requests. A model that
                # merely belongs to a family keeps the catalogue's label.
                d["label"] = self.family_label or self.family
            else:
                d["label"] = self.entry.get("label") or self.model
            d["engine"] = self.entry.get("engine")
            d["restricted"] = self.restricted
            if self._family_vision is not None or "vision" in self.entry:
                # Passed through as the catalogue states it. An entry without
                # the key (an older rig-switch) gets no field: a client falls
                # back on its own, rather than being told "no vision" by guess.
                d["vision"] = self.vision
            if self.family:
                d["family"] = self.family
        if self.context is not None:
            # Read from the engine's /props, never from a default: no engine
            # that did not answer gets a context field at all.
            d["context"] = self.context
        if self.live_id and self.live_id != self.model:
            d["live_id"] = self.live_id
        return d


MAINTENANCE_NOTE_LIMIT = 200


class Maintenance:
    """Which machines are out of service, and why — a small JSON file next to
    the usage log, so a restart finds the marks where it left them.

    A machine the file does not name (or a file that is missing, unreadable or
    corrupt) is in service: the default is always "up", and only the admin API
    takes a machine down. Every record carries when the last change happened
    (`since`), so a listing can say how long a machine has been out.

    Writes go to a temporary file and are renamed over the real one: a reader
    never sees half a mark, and a crash mid-write costs nothing."""

    def __init__(self, path: str | os.PathLike | None):
        self.path = Path(path) if path else None
        self._lock = threading.Lock()
        self._states: dict[str, dict] = {}
        self._load()

    # -- reading

    def _load(self) -> None:
        if not self.path:
            return
        try:
            data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return                      # missing or unreadable: every machine in service
        states = data.get("machines") if isinstance(data, dict) else None
        if not isinstance(states, dict):
            return
        self._states = {str(name): {"in_service": bool(rec.get("in_service", True)),
                                    "note": rec.get("note") if isinstance(rec.get("note"), str) else None,
                                    "since": rec.get("since") if isinstance(rec.get("since"), str) else None}
                        for name, rec in states.items() if isinstance(rec, dict)}

    def state(self, display: str) -> dict:
        """The record for one machine, keyed by its display name: never out of
        service unless the file says so, and always the three fields."""
        rec = self._states.get(display)
        if rec is None:
            return {"in_service": True, "note": None, "since": None}
        return dict(rec)

    def is_out(self, display: str) -> bool:
        return not self.state(display)["in_service"]

    # -- writing (the admin API only)

    def set(self, display: str, in_service: bool, note: str | None = None) -> dict:
        """Mark a machine in or out of service and keep the file in step.
        ValueErrors are the caller's (bad note); an OSError means the file is
        not writable and the mark did not stick — the caller says so."""
        if not isinstance(in_service, bool):
            raise ValueError("in_service must be true or false")
        note = note.strip() if isinstance(note, str) else None
        if not in_service and not note:
            raise ValueError("a machine taken out of service needs a note")
        if note and len(note) > MAINTENANCE_NOTE_LIMIT:
            raise ValueError(f"the note is at most {MAINTENANCE_NOTE_LIMIT} characters")
        if in_service:
            note = None                 # coming back up carries no note
        rec = {"in_service": in_service, "note": note,
               "since": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
        with self._lock:
            states = dict(self._states)
            states[display] = rec
            self._write(states)         # an OSError here leaves memory untouched
            self._states = states
        return rec

    def _write(self, states: dict) -> None:
        if not self.path:
            return
        blob = json.dumps({"machines": states}, indent=1, sort_keys=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(blob + "\n")
        tmp.replace(self.path)


class Gateway:
    def __init__(self, cfg: Config, users: Users, usage: UsageLog | None = None,
                 quota: Quota | None = None):
        self.cfg = cfg
        self.users = users
        self.usage = usage if usage is not None else UsageLog(None, cfg.secrets)
        self.limiter = RateLimiter(cfg.rate_limit_per_min)
        self.quota = quota if quota is not None else Quota(cfg.usage_log, attrib=self.count_from_line)
        self.maintenance = Maintenance(cfg.maintenance_path)

    @property
    def secrets(self) -> Secrets:
        return self.cfg.secrets

    # -- out of service ---------------------------------------------------

    def oos_refusal(self, m: Machine) -> dict | None:
        """The 503 body for a chat or a switch aimed at a machine the admin
        has taken out of service, or None while it is in service. The note
        names the machine's state to whoever asked: "CA-1 is out of
        service: <note>"."""
        rec = self.maintenance.state(m.display)
        if rec["in_service"]:
            return None
        note = rec["note"]
        return _err(f"{m.display} is out of service: {note}" if note else f"{m.display} is out of service",
                    "machine_out_of_service", "server_error")

    # -- what a chat is counted against ------------------------------------
    # Only POST /v1/chat/completions is counted (Handler.chat), and it is
    # counted against more than one thing at once: an app that serves its own
    # users through X-Rig-End-User must not be able to spend one user's whole
    # budget, and one user's traffic must add up wherever it comes from.

    def count_ids(self, user: dict) -> list[str]:
        """Every counter a chat by this caller belongs to.

        The key or name it came from (what the usage log names it by) and the
        person behind it: a brg_ key's subject, and the X-Rig-End-User an app
        carries. These are the counters spent to, and they are a superset of
        the ones a limit is read from (count_targets), so a rebuild from the
        log lands on the same numbers the running counters hold."""
        ids: list[str] = []
        legacy = str(quota_id(user) or "")
        if legacy:
            ids.append(legacy)
        for person in (user.get("subject"), user.get("end_user")):
            if person:
                ids.append(f"{PERSON}{person}")
        return list(dict.fromkeys(ids))

    def count_from_line(self, obj: dict) -> list[str]:
        """The same counters, read back from one line of the usage log."""
        key_id = obj.get("key_id")
        subject = None
        if key_id:
            rec = self.users.get_key(key_id) or {}
            subject = rec.get("subject")
        return self.count_ids({"key_id": key_id, "name": obj.get("user"),
                               "subject": subject, "end_user": obj.get("end_user")})

    def person_limits(self, subject: str) -> tuple[float, int]:
        """The rate and budget a person is held to, whichever key or app their
        chat comes from — one person, one set of terms.

        [key_defaults], the terms a key is born with, unless one of their keys
        has been given different ones, and then the tightest of them: a person
        with a key limited to 50000 does not get 200000 by reaching for another
        of theirs. A key left unlimited (0) means the person is unlimited on
        that count — an operator's decision is not quietly capped by another
        of their keys.

        With account_daily_tokens in the config, that is everybody's budget and
        no key's is looked at; the rate still comes from the keys."""
        rows = self.users.list_keys(subject)
        d = self.cfg.key_defaults

        def terms(values, default):
            vals = [v for v in values if v is not None]
            if any(not v for v in vals):
                return 0
            return min(vals) if vals else default

        budget = self.cfg.account_daily_tokens
        if budget is None:
            budget = terms([r["daily_token_budget"] for r in rows], d.daily_token_budget)
        return terms([r["rate_limit_per_min"] for r in rows], d.rate_limit_per_min), budget

    def count_targets(self, user: dict) -> list[dict]:
        """The counters a chat is read against, in the order they are checked.

        A caller carrying a valid X-Rig-End-User is an app serving that person:
        two counters, the app itself (its own rate and budget, or the global
        rate when it has none) and the person — one window and one daily total
        for everything that person does, through this app or through their own
        brg_ keys, and the codes that say so (app_*, person_*).

        A customer key is that person's key: one counter, the person's, with
        the same codes. Only the rig's own key — an operator's name, with no
        subject behind it — keeps the plain rate_limit_exceeded /
        quota_exceeded."""
        legacy = str(quota_id(user) or "")
        end_user = user.get("end_user")
        if end_user:
            return [{"id": legacy, "who": "app",
                     "rate": user.get("rate_limit_per_min"),
                     "budget": user.get("daily_token_budget"),
                     "rate_code": "app_rate_limited", "day_code": "app_daily_tokens"},
                    self._person_target(end_user, "person_rate_limited", "person_daily_tokens")]
        if user.get("key_id") and user.get("subject"):
            # a customer key belongs to a person: the same codes as an app chat
            # carries, so one budget has one name however it was spent
            return [self._person_target(user["subject"], "person_rate_limited",
                                        "person_daily_tokens")]
        return [{"id": legacy, "who": "key",       # the rig's own key: nobody's
                 "rate": user.get("rate_limit_per_min"),
                 "budget": user.get("daily_token_budget"),
                 "rate_code": "rate_limit_exceeded", "day_code": "quota_exceeded"}]

    def _person_target(self, subject: str, rate_code: str, day_code: str) -> dict:
        rate, budget = self.person_limits(subject)
        return {"id": f"{PERSON}{subject}", "who": "person", "rate": rate, "budget": budget,
                "rate_code": rate_code, "day_code": day_code}

    # -- what a user may see -------------------------------------------------
    def entries(self, m: Machine) -> list[dict]:
        cat = m.catalog(self.cfg.catalog_ttl_s)
        if cat is None:
            return []
        return [e for e in (cat.get("models") or []) if isinstance(e, dict) and e.get("id")]

    def unavailable(self, m: Machine, user: dict) -> dict | None:
        """The 503 body while this machine's catalogue cannot be read and this key
        may not use restricted models: which ones are cannot be known, so all
        count as restricted. None when it can be read, or there is no rig-switch."""
        if not m.catalog_url or user.get("restricted") or self.entries(m):
            return None
        return self._unavailable(m)

    @staticmethod
    def _unavailable(m: Machine) -> dict:
        return _err(f"catalogue of {m.display} unavailable", "catalogue_unavailable", "server_error")

    def asked_ref(self, model_id) -> ModelRef | None:
        """A ref for the usage line of a request that was refused before its model
        was looked up: the machine and the id that were asked for, no engine."""
        name, _, mid = model_id.partition("/") if isinstance(model_id, str) else ("", "", "")
        m = self.cfg.resolve_machine(name) if mid and name != "any" else None
        return ModelRef(m, model_id, None, None, model=mid) if m else None

    def visible(self, ref: ModelRef, user: dict) -> bool:
        return bool(user.get("restricted")) or not ref.restricted

    # -- regions ---------------------------------------------------------------

    def _regions(self, user: dict) -> list[str] | None:
        """The allow-list to enforce for this user, or None when the policy is
        off (then regions are recorded and never enforced). Under "enforce" a
        key without regions gets nothing."""
        if self.cfg.region_policy != "enforce":
            return None
        return list(user.get("regions") or [])

    def _region_ok(self, regions: list[str] | None, served: str | None) -> bool:
        return regions is None or region_allowed(regions, served)

    def region_refusal(self, model_id, user: dict) -> dict | None:
        """The 403 body for a model id this key may certainly not reach,
        decided from the config alone — no catalogue call, no switch, no
        engine contact. None when the id is not a region matter, or when only
        the catalogue can tell (a family's members may have engines of their
        own): resolve() then refuses before any engine contact."""
        regions = self._regions(user)
        if regions is None:
            return None
        if not regions:
            return _err("this key has no regions: nothing is reachable",
                        "region_not_allowed", "permission_error")
        if not isinstance(model_id, str) or "/" not in model_id:
            return None                      # resolve(): 400, without contact
        m = self.cfg.resolve_machine(model_id.split("/", 1)[0])
        if m is None:
            return None                      # resolve(): 404, without contact
        mid = model_id.split("/", 1)[1]
        exact = next((u for u in m.upstreams if u.model == mid), None)
        if exact is not None:
            # upstream_for never falls through to the catch-all when an exact
            # engine exists: this id can only be served from there
            if not self._region_ok(regions, exact.region or m.region):
                return _err(f"{model_id} is not in a region this key may use",
                            "region_not_allowed", "permission_error")
            return None
        catch = next((u for u in m.upstreams if u.model == "*"), None)
        if catch is not None and self._region_ok(regions, catch.region or m.region):
            return None   # the catch-all serves it; families are settled in resolve()
        if any(u.model != "*" and self._region_ok(regions, u.region or m.region)
               for u in m.upstreams):
            return None   # maybe a family member has an allowed engine of its own
        # certain: no engine on this machine is in an allowed region, so
        # neither this id nor any family it might name can be served
        return _err(f"{model_id} is not in a region this key may use",
                    "region_not_allowed", "permission_error")

    def _stamp(self, ref, m: Machine):
        """A ref of a machine the admin has taken out of service is listed as
        such: the state says "out_of_service" and the note tells why, in place
        of whatever the engine's catalogue entry claims. In-service machines
        are untouched — the listings still show every model of every machine."""
        if self.maintenance.is_out(m.display):
            ref.out_of_service = True
            ref.oos_note = self.maintenance.state(m.display)["note"]
        return ref

    def models(self, user: dict) -> list[ModelRef]:
        out: list[ModelRef] = []
        regions = self._regions(user)
        if regions is not None and not regions:
            return []   # a key with no regions gets nothing, without asking anyone
        for m in self.cfg.machines:
            m.ask_again()
            entries = self.entries(m)
            if not entries:
                if self.unavailable(m, user):
                    continue
                # no rig-switch (or an unreachable one): the engines speak for themselves
                for up in m.upstreams:
                    if not self._region_ok(regions, up.region or m.region):
                        continue   # not this key's region: no contact with that engine
                    for live in (m.live_models(up, self.cfg.catalog_ttl_s) or []):
                        ref = self._stamp(ModelRef(m, f"{m.display}/{live}", None, live, model=live), m)
                        if self.visible(ref, user):
                            out.append(ref)
                continue
            chat_entries = [e for e in entries if _is_chat(e)]
            if regions is not None:
                # families follow: a family is answered only by members whose
                # region this key may use, and listed only when one remains
                chat_entries = [e for e in chat_entries
                                if self._region_ok(regions, m.serving_region(str(e["id"])))]
            for e in chat_entries:
                mid = str(e["id"])
                # Every chat entry the machine's rig-switch names is listed,
                # whether or not an engine is configured for it: the catalogue
                # is what the machine has, the config is only where it answers.
                # An id with no engine still resolves and still gets its 404
                # from ensure_running ("no engine configured"), so routing is
                # unchanged — it is the listing that used to hide it.
                ref = self._stamp(ModelRef(m, f"{m.display}/{mid}", e,
                                           self._live_id(m, m.upstream_for(mid, e), mid),
                                           family=e.get("family")), m)
                if self.visible(ref, user):
                    ref.context = self.context_of(ref)
                    out.append(ref)
            sees = _family_vision(chat_entries)
            taken = self._model_ids(entries)
            for fam, member in self._families(chat_entries).items():
                if fam in taken:
                    continue    # that id is a model's here, and resolves to it
                mid = str(member["id"])
                ref = self._stamp(ModelRef(m, f"{m.display}/{fam}", member,
                                           self._live_id(m, m.upstream_for(mid, member), mid),
                                           family=fam, model=fam, family_vision=sees.get(fam, False),
                                           family_label=self.cfg.family_label(fam)), m)
                if self.visible(ref, user):
                    ref.context = self.context_of(ref)
                    out.append(ref)
        out.extend(self.cross_families(user))   # any/<family>: members on 2+ machines
        return out

    def family_members(self, fam: str, user: dict) -> list[tuple[Machine, dict]]:
        """The chat members of one family this key may use, across every
        machine, in config order: filtered by permission (restricted), by the
        region allow-list when regions are enforced, and by the presence of an
        engine. An empty list is "none allowed", which resolve_any() answers
        with 409 — never with a route to a member this key may not reach."""
        regions = self._regions(user)
        if regions is not None and not regions:
            return []
        out: list[tuple[Machine, dict]] = []
        for m in self.cfg.machines:
            if self.maintenance.is_out(m.display):
                continue   # an out-of-service machine's members are skipped
            for e in self.entries(m):
                if not _is_chat(e) or str(e.get("family") or "") != fam:
                    continue
                if m.upstream_for(str(e["id"])) is None:
                    continue    # no engine: not reachable, not a member
                if regions is not None and not self._region_ok(regions, m.serving_region(str(e["id"]))):
                    continue
                if self.visible(ModelRef(m, f"{m.display}/{e['id']}", e, None), user):
                    out.append((m, e))
        return out

    def cross_families(self, user: dict) -> list[AnyFamily]:
        """any/<family> for every family whose allowed members live on two or
        more machines. The per-machine family ids stay listed as they are."""
        regions = self._regions(user)
        if regions is not None and not regions:
            return []           # a key with no regions gets nothing, and asks no one
        fams = sorted({str(e["family"]) for m in self.cfg.machines for e in self.entries(m)
                       if _is_chat(e) and e.get("family")})
        out = []
        for fam in fams:
            members = self.family_members(fam, user)
            if len({m.name for m, _ in members}) >= 2:
                out.append(AnyFamily(fam, members, label=self.cfg.family_label(fam)))
        return out

    def resolve_any(self, model_id: str, fam: str, user: dict):
        """any/<family> -> the ModelRef of the member that answers, or
        (status, error). The order the task sets: a running member first; else
        one on a machine this key may switch (the switch waits as for a single
        model); else 409. A family that exists nowhere is a 404, one whose
        members are all excluded from this key a 409."""
        members = self.family_members(fam, user)
        if not members:
            exists = any(str(e.get("family") or "") == fam
                         for m in self.cfg.machines for e in self.entries(m) if _is_chat(e))
            if not exists:
                # not known only because a machine could not be asked
                for m in self.cfg.machines:
                    if m.catalog_url and not self.entries(m):
                        return 503, self._unavailable(m)
                return 404, _err(f"unknown model {model_id!r}", "model_not_found")
            return 409, _err(f"{model_id} has no member this key may use",
                             "no_member_allowed", "permission_error")
        pool = [(m, e) for m, e in members if str(e.get("state")) == "active"]
        if not pool:
            # nothing runs: only a machine this key may switch is a candidate,
            # and the switch itself (hold, busy, starting) is ensure_running's
            pool = [(m, e) for m, e in members if m.auto_switch and user.get("switch")]
            if not pool:
                return 409, self._any_not_running(model_id, members)
        m, e = pool[0]
        mid = str(e["id"])
        return ModelRef(m, f"{m.display}/{mid}", e, self._live_id(m, m.upstream_for(mid, e), mid),
                        family=fam, family_label=self.cfg.family_label(fam),
                        family_vision=AnyFamily(fam, members).vision)

    def _any_not_running(self, model_id: str, members: list[tuple[Machine, dict]]) -> dict:
        """The 409 for an any/<family> with nothing running to switch: what the
        family's members are, and until when the first machine is held."""
        out = {"error": {"message": f"{model_id} has no running member and this key may not switch one",
                         "type": "invalid_request_error", "code": "model_not_running",
                         "running": [f"{m.display}/{e['id']}" for m, e in members]}}
        for m, _ in members:
            cat = m.catalog(self.cfg.catalog_ttl_s) or {}
            if cat.get("hold_until"):
                out["error"]["hold_until"] = cat["hold_until"]
                break
        return out

    @staticmethod
    def _model_ids(entries: list[dict]) -> set[str]:
        """The ids of one machine's models, also of those a key may not see:
        resolve() takes <machine>/<id> for the model before any family, so a
        family of the same name is not offered on that machine."""
        return {str(e["id"]) for e in entries}

    @staticmethod
    def _families(entries: list[dict]) -> dict[str, dict]:
        """family -> the member to answer a family request with: one that runs,
        else the first."""
        out: dict[str, dict] = {}
        for e in entries:
            fam = e.get("family")
            if not fam:
                continue
            cur = out.get(str(fam))
            if cur is None or (str(e.get("state")) == "active" and str(cur.get("state")) != "active"):
                out[str(fam)] = e
        return out

    def context_of(self, ref) -> int | None:
        """The tokens the engine running this model started with, or None.

        Asked of the model's own door (Machine.props → GET /props), and only
        while the catalogue says this model is the one running: a door is
        shared — one engine, one model at a time (CA-1's qwen and qwen-unc are
        both 8090) — so the /props of an idle model would be the number of
        whichever model happens to be loaded, and a client would size its
        request against a context that is not its own. Both engines answer the
        same way (llama.cpp and Strata, see props_context), so there is no
        per-engine-kind branch here, and no default to fall back on."""
        if ref.entry is None or str(ref.entry.get("state")) != "active":
            return None
        # the member's own door, also for a family's entry: the family's name may
        # match no upstream but "*", which leads to another engine
        up = ref.machine.engine_upstream(str(ref.entry["id"]), ref.entry)
        if up is None:
            return None
        return props_context(ref.machine.props(up, self.cfg.catalog_ttl_s))

    def _live_id(self, m: Machine, up: Upstream | None, model: str) -> str | None:
        if up is None:
            return None
        live = m.live_models(up, self.cfg.catalog_ttl_s)
        if not live or model in live:
            return model
        return live[0] if len(live) == 1 else model

    def resolve(self, model_id, user: dict) -> "ModelRef | tuple[int, dict]":
        """A model id -> ModelRef, or (status, error body). Under "enforce" a
        region refusal is answered here too — before any engine contact."""
        if not isinstance(model_id, str) or "/" not in model_id:
            return 400, _err(f"model must be <machine>/<model>, got {model_id!r}", "bad_model")
        if model_id.split("/", 1)[0] == "any":
            # a family whose members live on more than one machine
            for m in self.cfg.machines:
                m.ask_again()
            return self.resolve_any(model_id, model_id.split("/", 1)[1], user)
        mname, mid = model_id.split("/", 1)
        m = self.cfg.resolve_machine(mname)   # display name first-class; the internal one still works
        if m is None:
            return 404, _err(f"unknown model {model_id!r}", "model_not_found")
        refusal = self.oos_refusal(m)
        if refusal is not None:
            # a machine out of service refuses every one of its models:
            # /switch comes through here, so no switch request ever reaches
            # its rig-switch while it is out
            return 503, refusal
        regions = self._regions(user)
        m.ask_again(patient=not user.get("restricted"))     # it decides whether this key gets in
        entries = self.entries(m)
        if entries:
            entry = next((e for e in entries if str(e["id"]) == mid), None)
            family = None
            family_vision = None   # only a family carries one of its own
            if entry is None:  # maybe a family: the chat member that runs, else the first.
                # A family of nothing but non-chat models does not resolve here —
                # there is no chat model to answer a family request with.
                chat = [e for e in entries if _is_chat(e)]
                if regions is not None and mid in self._families(chat):
                    # a family this key asked for: only members in an allowed
                    # region may answer it, and none left is a 403, not a 404
                    allowed = [e for e in chat if self._region_ok(regions, m.serving_region(str(e["id"])))]
                    if mid not in self._families(allowed):
                        return 403, _err(f"{model_id} has no member in a region this key may use",
                                         "region_not_allowed", "permission_error")
                    chat = allowed
                fam = self._families(chat).get(mid)
                if fam is not None:
                    entry, family, mid = fam, mid, str(fam["id"])
                    # A family answers with one member, but it is reported with
                    # the family's own vision: every member's, not the member's.
                    family_vision = _family_vision(chat).get(mid, False)
            if entry is not None:
                up = m.upstream_for(mid, entry)
                # a model with no engine at all is a 404 further down, not a
                # region matter; one with an engine outside the allow-list is not
                if regions is not None and up is not None \
                        and not self._region_ok(regions, up.region or m.region):
                    return 403, _err(f"{model_id} is not in a region this key may use",
                                     "region_not_allowed", "permission_error")
                ref = ModelRef(m, f"{m.display}/{mid}", entry,
                               self._live_id(m, up, mid),
                               family=family, family_vision=family_vision)
                if not self.visible(ref, user):
                    return 403, _err(f"{model_id} is not available to this key",
                                     "restricted_forbidden", "permission_error")
                return ref
            return 404, _err(f"unknown model {model_id!r}", "model_not_found")
        # a machine without a catalogue, or whose catalogue cannot be read: whatever its engine reports
        up = m.upstream_for(mid)
        if up is None:
            return 404, _err(f"unknown model {model_id!r}", "model_not_found")
        if not self._region_ok(regions, up.region or m.region):
            return 403, _err(f"{model_id} is not in a region this key may use",
                             "region_not_allowed", "permission_error")
        refusal = self.unavailable(m, user)
        if refusal is not None:
            return 503, refusal             # before any engine contact
        live = m.live_models(up, self.cfg.catalog_ttl_s)
        if live is not None and mid not in live:
            return 404, _err(f"unknown model {model_id!r}", "model_not_found")
        return ModelRef(m, model_id, None, mid, model=mid)

    # -- rig-switch ----------------------------------------------------------
    def do_switch(self, m: Machine, model: str, force: bool = False) -> tuple[int | None, object, str]:
        if not m.catalog_url:
            return None, None, f"{m.display} has no rig-switch to switch"
        return http_json(m.catalog_url + "/api/switch", method="POST",
                         body={"to": model, "force": force, "keep_default": True},
                         headers=m.auth_headers(), timeout=60)

    def _job_done(self, m: Machine, timeout: float) -> tuple[bool, str]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status, body, _ = http_json(m.catalog_url + "/api/job", headers=m.auth_headers(), timeout=30)
            job = body.get("job") if isinstance(body, dict) else None
            if status == 200 and isinstance(job, dict) and job.get("state") in ("ok", "failed"):
                return job["state"] == "ok", str(job["state"])
            time.sleep(0.5)
        return False, "timed out"

    def _probe(self, up: Upstream) -> bool:
        status, _, _ = http_json(up.url + "/models", headers=up.headers(self.secrets), timeout=10)
        return status == 200

    def _ready_budget(self, ref: ModelRef) -> float:
        """How long to wait for a model's engine to answer once its switch job
        has said ok: the catalogue entry's own start_timeout when it declares
        one, else the configured ready_timeout_s."""
        t = entry_start_timeout(ref.entry)
        return float(t) if t else self.cfg.ready_timeout_s

    def _wait_engine(self, up: Upstream, timeout: float) -> bool:
        deadline = time.monotonic() + max(timeout, 0.05)
        while True:
            if self._probe(up):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(1.0)

    def engine_up(self, ref) -> Upstream | None:
        """Where the model's engine answers: the machine's engine door for it
        (Machine.engine_upstream). Probes and forwarded chats go here, with
        the gateway upstream's key (up.headers), never the catalogue's."""
        return ref.machine.engine_upstream(ref.model, ref.entry)

    def ensure_running(self, ref: ModelRef, user: dict) -> tuple[bool, dict | None]:
        """(ok, error). The error is the body the client gets, as it is."""
        m, entry = ref.machine, ref.entry
        up = self.engine_up(ref)
        if up is None:
            return False, _err(f"no engine configured for {ref.id}", "model_not_found")
        # No probe before the switch decision: the engine door is shared (qwen
        # and qwen-unc both answer on 8090), so an engine that answers says
        # nothing about whether THIS model runs — the catalogue's state does.
        state = ref.state
        if entry is not None and state != "active":
            # the unit is down: switch (when allowed), then wait for the engine
            if not (user.get("switch") and m.auto_switch):
                return False, self._not_running(ref)
            timeout = m.switch_timeout_s or self.cfg.switch_timeout_s
            status, body, err = self.do_switch(m, ref.model)
            if status == 200 and isinstance(body, dict):
                said = body.get("state")
                if said == "already_running":
                    return (True, None) if self._wait_engine(up, 10) else (False, self._not_running(ref))
                if said == "starting":
                    # rig-switch says the unit is up and loading: wait the
                    # model's own ready budget (entry start_timeout, else
                    # ready_timeout_s) — not the switch timeout, which is for
                    # the job, and name the door that was probed
                    budget = self._ready_budget(ref)
                    if self._wait_engine(up, budget):
                        return True, None
                    return False, _err(f"{ref.id} is starting and has not answered within "
                                       f"{budget:g}s (probed {up.url}/models)",
                                       "starting_timeout", "server_error")
                return False, _err(f"rig-switch refused the switch ({said})", "switch_refused",
                                   "invalid_request_error")
            if status == 409 and isinstance(body, dict):
                return False, self._refusal(ref, body)
            if status == 202 and isinstance(body, dict) and isinstance(body.get("job"), dict):
                ok, why = self._job_done(m, timeout)
                if not ok:
                    # the job itself said failed (or ran out of time): the
                    # switch did not happen — not "did not finish"
                    return False, _err(f"switching to {ref.id} failed (job said {why})",
                                       "switch_failed", "server_error")
                # the job said ok: the model is running, the engine may still
                # be loading — wait its own start_timeout, else the configured one
                budget = self._ready_budget(ref)
                if self._wait_engine(up, budget):
                    return True, None
                return False, _err(f"started but not ready after {budget:g}s "
                                   f"(probed {up.url}/models)", "starting_timeout", "server_error")
            return False, _err(f"rig-switch did not answer: {err or status}", "switch_error", "api_error")
        # running, or a machine with no catalogue to ask: wait for the engine
        if self._probe(up):
            return True, None
        if state == "active" or entry is None:
            if self._wait_engine(up, self.cfg.ready_timeout_s):
                return True, None
            return False, _err(f"{ref.id} is starting and has not answered within "
                               f"{self.cfg.ready_timeout_s:g}s", "starting_timeout", "server_error")
        return False, _err(f"{ref.id} is not answering", "engine_unreachable", "server_error")

    def _not_running(self, ref: ModelRef) -> dict:
        """409: what runs now, and until when the machine is held."""
        m = ref.machine
        cat = m.catalog(self.cfg.catalog_ttl_s) or {}
        running = [f"{m.display}/{e.get('id')}" for e in (cat.get("models") or [])
                   if isinstance(e, dict) and e.get("state") == "active"]
        out = {"error": {"message": f"{ref.id} is not running and this key may not switch it",
                         "type": "invalid_request_error", "code": "model_not_running",
                         "running": running}}
        if cat.get("hold_until"):
            out["error"]["hold_until"] = cat["hold_until"]
        return out

    def _refusal(self, ref: ModelRef, body: dict) -> dict:
        """A rig-switch refusal (hold, busy, a job already running) as a 409."""
        kind = str(body.get("error") or "refused")
        out = {"error": {"message": self.secrets.clean(str(body.get("message") or kind)),
                         "type": "invalid_request_error", "code": f"switch_{kind}"}}
        for k in ("until", "hold_until", "running", "warnings"):
            if k in body:
                out["error"][k] = body[k]
        return out

    def catalog(self, user: dict) -> dict:
        """/catalog: every machine, whether its rig-switch answers, and the
        models it offers with their state — filtered like /v1/models."""
        out = []
        regions = self._regions(user)
        for m in self.cfg.machines:
            if regions is not None and not regions:
                continue   # a key with no regions gets nothing, and asks no one
            m.ask_again()
            cat = m.catalog(self.cfg.catalog_ttl_s)
            entries = self.entries(m)
            rec = self.maintenance.state(m.display)
            out_of = not rec["in_service"]   # still listed in full, as out_of_service
            models, mine = [], []
            for e in entries:
                mid = str(e["id"])
                if not _is_chat(e):
                    continue  # not a chat model: not offered here
                # Listed whatever the config knows: /catalog says what the
                # machine has, and a machine whose rig-switch names an id the
                # gateway has no engine for still has that model (models()
                # lists it too — the two listings agree).
                if not self._region_ok(regions, m.serving_region(mid)):
                    continue  # not in a region this key may use
                ref = self._stamp(ModelRef(m, f"{m.display}/{mid}", e, None), m)
                if not self.visible(ref, user):
                    continue  # not this key's to know about, family name included
                listed = {"id": ref.id, "engine": e.get("engine"), "label": e.get("label"),
                          "state": "out_of_service" if ref.out_of_service else e.get("state"),
                          "restricted": ref.restricted,
                          "family": e.get("family")}
                if ref.out_of_service and ref.oos_note:
                    listed["note"] = ref.oos_note
                ctx = self.context_of(ref)
                if ctx is not None:
                    listed["context"] = ctx      # from the engine's /props, or not at all
                if "vision" in e:
                    # Passed through as the catalogue states it; an entry
                    # without the key gets no field, not a guessed false.
                    listed["vision"] = bool(e["vision"])
                models.append(listed)
                mine.append(e)
            families = sorted({str(e["family"]) for e in mine if e.get("family")}
                              - self._model_ids(entries))
            # A family is offered as one model but answered by whichever member
            # runs, so its vision is every (visible) member's: True only when
            # all of them have it.
            family_vision = _family_vision(mine)
            # Every family carries its label: the [family_labels] entry when
            # the config names it, else the family id itself.
            labels = {f: (self.cfg.family_label(f) or f) for f in families}
            machine = {**m.info(), "name": m.display, "has_rig_switch": bool(m.catalog_url),
                       "reachable": cat is not None, "auto_switch": m.auto_switch,
                       "hold_until": (cat or {}).get("hold_until"),
                       "in_service": not out_of,
                       "models": models, "families": families,
                       "family_labels": labels,
                       "family_vision": {f: bool(family_vision.get(f)) for f in families}}
            if out_of and rec["note"]:
                machine["note"] = rec["note"]   # why the machine is out, as the models say
            out.append(machine)
        # any/<family>: families whose allowed members live on 2+ machines,
        # listed with their members and where each member is
        return {"machines": out, "families": [f.describe() for f in self.cross_families(user)]}

    # -- usage ---------------------------------------------------------------

    def usage_by_key(self, subject: str | None = None, days: int = 7,
                     end_user: str | None = None, now: float | None = None) -> list[dict]:
        """Per customer key, per UTC day: requests, tokens in and out, read from
        the usage log. Only the last `days` days, the newest first. A line with
        no key_id is an operator's and has no subject, so it is not counted
        here; a key with no lines in the window is listed with none. With
        `end_user`, only the lines logged for that end user are counted."""
        today = utc_day(now if now is not None else time.time())
        oldest = today - (max(days, 1) - 1) * 86400
        rows = self.users.list_keys(subject)
        wanted = {r["key_id"] for r in rows}
        totals: dict[str, dict[int, list]] = {}
        for obj in read_usage_lines(self.cfg.usage_log):
            kid = obj.get("key_id")
            if kid not in wanted:
                continue
            if end_user is not None and obj.get("end_user") != end_user:
                continue
            epoch = parse_log_time(obj.get("time"))
            if epoch is None or epoch < oldest:
                continue
            tin, tout = _tokens(obj)
            day = totals.setdefault(str(kid), {}).setdefault(utc_day(epoch), [0, 0, 0])
            day[0] += 1
            day[1] += tin
            day[2] += tout
        out = []
        for r in rows:
            per = totals.get(r["key_id"], {})
            out.append({**r, "days": [{"day": time.strftime("%Y-%m-%d", time.gmtime(d)),
                                       "requests": v[0], "tokens_in": v[1], "tokens_out": v[2]}
                                      for d, v in sorted(per.items(), reverse=True)]})
        return out

    def usage_by_subject(self, subject: str | None = None, days: int = 7,
                         end_user: str | None = None, now: float | None = None) -> list[dict]:
        """Per person, per UTC day: what they spent, and from where — the apps
        that carried them or their own keys. Read from the usage log, over the
        last `days` days, newest first.

        A line is that person's when it carries an X-Rig-End-User (an app spent
        it against them) or when its key belongs to them, and it is counted
        once: in `apps` when it carries an end user, in `own_keys` when it does
        not. That is the same split the counters are kept under (count_ids), so
        the two add up to the `total` the person was limited by.

        Every subject with a key is listed, even with nothing spent; a person an
        app carries and who holds no key of their own appears once they have.
        With `end_user`, only that person's lines are counted."""
        today = utc_day(now if now is not None else time.time())
        oldest = today - (max(days, 1) - 1) * 86400
        rows = self.users.list_keys(subject)
        mine = {r["key_id"]: r["subject"] for r in rows}
        subjects = {r["subject"] for r in rows}
        spent: dict[str, dict[int, dict]] = {}

        def blank() -> dict:
            return {"requests": 0, "tokens_in": 0, "tokens_out": 0, "total": 0,
                    "apps": {"requests": 0, "tokens": 0},
                    "own_keys": {"requests": 0, "tokens": 0}}

        for obj in read_usage_lines(self.cfg.usage_log):
            kid, eu = obj.get("key_id"), obj.get("end_user")
            who = eu or mine.get(kid)
            if not who or (subject is not None and who != subject):
                continue
            if end_user is not None and eu != end_user:
                continue
            epoch = parse_log_time(obj.get("time"))
            if epoch is None or epoch < oldest:
                continue
            tin, tout = _tokens(obj)
            subjects.add(who)
            day = spent.setdefault(who, {}).setdefault(utc_day(epoch), blank())
            part = day["apps"] if eu else day["own_keys"]
            day["requests"] += 1
            day["tokens_in"] += tin
            day["tokens_out"] += tout
            day["total"] += tin + tout
            part["requests"] += 1
            part["tokens"] += tin + tout

        out = []
        for who in sorted(subjects):
            per = spent.get(who, {})
            day_list = [dict(d, day=time.strftime("%Y-%m-%d", time.gmtime(k)))
                        for k, d in sorted(per.items(), reverse=True)]
            budget = self.person_limits(who)[1]
            out.append({"subject": who,
                        "keys": sorted(k for k, s in mine.items() if s == who),
                        "daily_token_budget": budget,
                        # what is left of today's total, or None when the person
                        # is not limited by one (0 is unlimited)
                        "remaining_today": None if not budget else
                                             max(0, budget - per.get(today, {}).get("total", 0)),
                        "days": day_list})
        return out

    # -- chat ----------------------------------------------------------------
    def prepare(self, body: dict, user: dict):
        """(status, error_or_None, ref, (ref, upstream, payload)). The resolved
        model comes back with the failure as well as the success, so the usage
        line can name the model even when the request never reached an engine."""
        refusal = self.region_refusal(body.get("model"), user)
        if refusal is not None:
            # decided from the config alone, before any switch, catalogue call
            # or engine contact
            return 403, refusal, None, None
        model_id = body.get("model")
        if isinstance(model_id, str) and "/" in model_id and model_id.split("/", 1)[0] != "any":
            m = self.cfg.resolve_machine(model_id.split("/", 1)[0])
            if m is not None:
                refusal = self.oos_refusal(m)
                if refusal is not None:
                    # refused before any switch is considered, and the usage
                    # line still names the machine and the id that was asked
                    # for: a lightweight ref, no engine ever reached
                    return 503, refusal, self.asked_ref(model_id), None
        ref = self.resolve(body.get("model"), user)
        if isinstance(ref, tuple):
            closed = ref[1]["error"]["code"] == "catalogue_unavailable"
            return ref[0], ref[1], self.asked_ref(model_id) if closed else None, None
        if not ref.is_chat:
            # an image or embedding server is not something to chat with: refuse
            # here, before any switch is even considered
            return 400, _err(f"{ref.id} is not a chat model", "not_a_chat_model"), ref, None
        up = self.engine_up(ref)
        if up is None:
            return 404, _err(f"no engine configured for {ref.id}", "model_not_found"), ref, None
        ok, err = self.ensure_running(ref, user)
        if not ok:
            code = (err.get("error") or {}).get("code", "")
            status = 403 if code == "restricted_forbidden" else (409 if code in
                     ("model_not_running",) or code.startswith("switch_") else 503)
            return status, err, ref, None
        payload = {k: v for k, v in body.items() if k != "stream"}
        payload["model"] = ref.live_id or ref.model   # the engine knows its own id
        payload.setdefault("messages", [])
        return 200, None, ref, (ref, up, payload)

    def call_engine(self, up: Upstream, payload: dict) -> tuple[int | None, object, str]:
        """One non-streaming completion: quick to connect, patient to read."""
        conn = resp = None
        try:
            conn, resp = engine_open(up.url + "/chat/completions", payload,
                                     up.headers(self.secrets), self.cfg.read_timeout_s)
            raw = resp.read()
            try:
                return resp.status, json.loads(raw or b"null"), ""
            except ValueError:
                return resp.status, None, "the engine's reply was not JSON"
        except (OSError, http.client.HTTPException) as e:
            return None, None, self._timeout_text(e, self.cfg.read_timeout_s)
        finally:
            close_engine(conn, resp)

    def count_tokens(self, up: Upstream, text: str) -> tuple[int | None, int | None, str]:
        """(status, tokens, error): the engine's own tokenizer on `text`. The route is
        beside the OpenAI API, like /props; Strata and llama.cpp both serve it."""
        conn = resp = None
        try:
            conn, resp = engine_open(up.root + "/tokenize", {"content": text},
                                     up.headers(self.secrets), TOKENIZE_TIMEOUT_S)
            raw = resp.read()
            if resp.status != 200:
                return resp.status, None, f"upstream HTTP {resp.status}"
            got = json.loads(raw or b"null")
            got = got if isinstance(got, dict) else {}
            n = got.get("count")                    # Strata; llama.cpp gives the list alone
            if type(n) is not int and isinstance(got.get("tokens"), list):
                n = len(got["tokens"])
            return (200, n, "") if type(n) is int else (502, None, "the engine gave no count")
        except ValueError:
            return 502, None, "the engine's reply was not JSON"
        except (OSError, http.client.HTTPException) as e:
            return None, None, self._timeout_text(e, TOKENIZE_TIMEOUT_S)
        finally:
            close_engine(conn, resp)

    @staticmethod
    def _timeout_text(e, read_timeout: float) -> str:
        """A timeout says which limit it was, so a slow model is not mistaken
        for a dead one."""
        if isinstance(e, TimeoutError):
            return (f"the engine did not answer within {read_timeout:g}s "
                    "(read_timeout_s; connecting allows 5s)")
        return str(e)[:200]

    def log(self, user: dict, ref: ModelRef | None, status: int, usage: dict | None,
            ms: float, err: str = "", code: str | None = None) -> None:
        """One usage line per request, refusals and upstream failures alike. A
        customer key is named by its key_id — never by the subject's email
        address, and never by the key — so the log can be read without carrying
        who a key belongs to. An operator's key keeps its name, as it always
        has. `err` is the message, `code` the error code; a request that never
        reached an engine spends no tokens."""
        tin, tout = usage_tokens(usage)
        fields = {"model": ref.id if ref else None,
                  "machine": ref.machine.name if ref else None,
                  "region": ref.machine.serving_region(ref.model) if ref else None,
                  "tokens_in": tin,
                  "tokens_out": tout,
                  "status": status, "duration_ms": round(ms, 1)}
        if user.get("key_id"):
            fields["key_id"] = user["key_id"]
        else:
            fields["user"] = user.get("name")
        if user.get("end_user"):
            fields["end_user"] = user["end_user"]
        if err:
            fields["error"] = self.secrets.clean(err)
        if code:
            fields["error_code"] = code
        self.usage.write(**fields)
        # Every counter this caller belongs to is spent, not only the ones a
        # limit was read from — so a rebuild from this line lands on the same
        # numbers as the running count.
        for ident in self.count_ids(user):
            self.quota.spend(ident, tin + tout)


def _err(message: str, code: str, type_: str = "invalid_request_error") -> dict:
    return {"error": {"message": message, "type": type_, "code": code}}


def reset_iso(epoch: int) -> str:
    """A reset time in the shape the usage log keeps its own times, so a client
    reads it without guessing a time zone."""
    return (datetime.datetime.fromtimestamp(int(epoch), datetime.timezone.utc)
            .astimezone().strftime("%Y-%m-%dT%H:%M:%S%z"))


def _limit_error(t: dict, kind: str, limit, when: str, wait: float,
                 resets_at: int | None = None) -> dict:
    """The 429 for a counter that is full: which one it is, how big its limit
    is, and when it is back, `wait` seconds from now. A chat by a key of its own
    is simply "the rate limit"; one counted against a person or an app says so.

    A client reads the fields and need not take the message apart:
    `retry_after_s` is whole seconds, rounded up and never 0 (the Retry-After
    header carries the same), and `resets_at` that moment in UTC."""
    who = "" if t["who"] == "key" else t["who"] + " "
    limit = int(limit) if float(limit).is_integer() else float(limit)
    if resets_at is None:
        resets_at = math.ceil(time.time() + wait)
    out = {"type": "rate_limit_error", "limit": limit,
           "retry_after_s": max(math.ceil(wait), 1),
           "resets_at": datetime.datetime.fromtimestamp(
               resets_at, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    if kind == "rate":
        return {"message": f"{who}rate limit reached ({limit:g} per minute), {when}",
                "code": t["rate_code"], "window": "minute", **out}
    return {"message": f"{who}daily token limit reached ({limit} tokens), {when}",
            "code": t["day_code"], "window": "day", **out,
            "reset_time": reset_iso(resets_at)}


# --------------------------------------------------------------------------- service

class _Responder:
    """JSON in, JSON out, errors scrubbed: everything both listeners need,
    mixed into http.server.BaseHTTPRequestHandler, which supplies the socket."""

    server_version = "rig-gateway"
    protocol_version = "HTTP/1.1"
    gateway: Gateway = None  # bound by make_server()

    def log_message(self, fmt, *args):  # stdout belongs to the usage log
        pass

    # -- plumbing
    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, code: int, obj) -> None:
        self._send(code, json.dumps(obj).encode(), "application/json")

    def _error(self, status: int, message: str, type_: str = "invalid_request_error", **extra) -> None:
        self._json(status, {"error": {"message": self.gateway.secrets.clean(message),
                                      "type": type_, **extra}})

    def _query(self) -> dict:
        """The query string, one value per name."""
        pairs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        return {k: v[-1] for k, v in pairs.items()}

    def _body(self) -> dict | None:
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            n = -1
        if n < 0 or n > MAX_BODY:
            self._error(400, "body too large or unreadable")
            return None
        try:
            data = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            self._error(400, "body is not JSON")
            return None
        if not isinstance(data, dict):
            self._error(400, "body must be a JSON object")
            return None
        return data


class Handler(_Responder, http.server.BaseHTTPRequestHandler):
    gateway: Gateway = None

    def _user(self) -> dict | None:
        u = self.gateway.users.authenticate(self.headers.get("Authorization"))
        if u is None:
            self._error(401, "missing or invalid API key", "authentication_error",
                        code="invalid_api_key")
        return u

    def _counted(self, user: dict):
        """The 429 for a chat that is over one of the limits it is counted
        against, or None when it is within all of them — and then it has spent
        a rate slot in each. A chat and a /v1/tokenize ask: a listing and a
        /switch are logged and never counted (G1).

        The body says which limit was reached and when it resets — the app's
        own rate window, the person's rate window, or either one's daily
        tokens. Nothing is spent when one of them refuses."""
        targets = self.gateway.count_targets(user)
        limiter = self.gateway.limiter
        for t in targets:
            ok, wait = limiter.peek(t["id"], t["rate"])
            if not ok:
                return (_limit_error(t, "rate", limiter.effective(t["rate"]),
                                     f"resets in {wait:g}s", wait), "rate")
        for t in targets:
            if not self.gateway.quota.allowed(t["id"], t["budget"]):
                resets = self.gateway.quota.resets_at()
                return (_limit_error(t, "tokens", t["budget"] or 0,
                                     f"resets at {reset_iso(resets)}",
                                     resets - self.gateway.quota.now(), resets), "tokens")
        for t in targets:
            limiter.take(t["id"])
        return None

    def _end_user(self, user: dict) -> None:
        """X-Rig-End-User — honoured for keys listed in app_keys only, and only
        with a valid email: the usage log then carries the end user's email.
        Anywhere else, or with anything else, it is ignored."""
        raw = self.headers.get("X-Rig-End-User")
        if not raw:
            return
        ident = user.get("key_id") or user.get("name")
        if ident not in self.gateway.cfg.app_keys:
            return
        try:
            user["end_user"] = check_subject(raw)
        except ValueError:
            pass

    # -- routes
    def do_GET(self):
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if path == "/health":
            return self.health()
        if path != "/v1/models" and path != "/catalog":
            return self._error(404, f"no route {path}")
        user = self._user()
        if user is None:
            return
        self._end_user(user)
        t0 = time.monotonic()
        if path == "/v1/models":
            body = {"object": "list",
                    "data": [m.describe() for m in self.gateway.models(user)]}
        else:
            body = self.gateway.catalog(user)
        # A listing is logged like any other request — one usage line, the key
        # that asked on it — but it is never counted: no rate window, no daily
        # tokens. Only POST /v1/chat/completions spends anything.
        self.gateway.log(user, None, 200, None, (time.monotonic() - t0) * 1000, "")
        return self._json(200, body)

    def do_POST(self):
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if path not in ("/v1/chat/completions", "/v1/tokenize", "/switch"):
            return self._error(404, f"no route {path}")
        user = self._user()
        if user is None:
            return
        # Only a chat is counted, in chat() itself; /switch is logged but spends
        # nothing, so a key over its limit is still answered here.
        self._end_user(user)
        body = self._body()
        if body is None:
            return
        if path == "/switch":
            return self.switch(body, user)
        if path == "/v1/tokenize":
            return self.tokenize(body, user)
        return self.chat(body, user)

    def health(self):
        out = {"ok": True, "machines": []}
        for m in self.gateway.cfg.machines:
            cat = m.catalog(self.gateway.cfg.catalog_ttl_s)
            out["machines"].append({"name": m.name, "has_rig_switch": bool(m.catalog_url),
                                    "reachable": cat is not None,
                                    "models": len((cat or {}).get("models") or [])})
        return self._json(200, out)

    def _log_request(self, user: dict, ref, status: int, err, t0: float) -> None:
        """The usage line for a request this handler answers with an error: the
        message and the code come from the error body, and the resolved model —
        when there is one — goes on the line too, so a refusal is counted
        against the model it was asked about."""
        body = err.get("error") if isinstance(err, dict) else None
        body = body if isinstance(body, dict) else {}
        self.gateway.log(user, ref, status, None, (time.monotonic() - t0) * 1000,
                         str(body.get("message") or ""), code=body.get("code"))

    def _over_limit(self, user: dict, t0: float) -> bool:
        """True when the caller is over a limit, and has been answered with the 429."""
        over = self._counted(user)
        if over is None:
            return False
        body, kind = over
        if kind == "tokens":                 # a full budget is a refusal like any other
            # The line carries the code, not the sentence: the message
            # names a token budget, and the log's secret scrubber would
            # eat the word. error_code says which limit was reached.
            self.gateway.log(user, None, 429, None, (time.monotonic() - t0) * 1000,
                             body["code"], code=body["code"])
        self._send(429, json.dumps({"error": body}).encode(), "application/json",
                   {"Retry-After": str(body["retry_after_s"])})
        return True

    def tokenize(self, body: dict, user: dict) -> None:
        """{"model", "content"} -> {"model", "count"}: how many tokens the model's engine
        makes of a text. Held to what a chat is: the key, its regions and models, and the
        same limits; it takes a rate slot and, as nothing is generated, no daily tokens.
        It never starts a model: one that is not running is the 409 a chat gets from a
        key that may not switch. The text is not logged and the token ids are not sent."""
        t0 = time.monotonic()
        text = body.get("content")
        if not isinstance(text, str):
            return self._error(400, "content must be a string", code="bad_content")
        if len(text.encode("utf-8", "surrogatepass")) > TOKENIZE_MAX_BYTES:
            # before anything is counted: this one costs the caller nothing
            return self._error(413, f"content is over {TOKENIZE_MAX_BYTES} bytes", code="too_large")
        if self._over_limit(user, t0):
            return
        status, err, ref, prepared = self.gateway.prepare(
            {"model": body.get("model")}, {**user, "switch": False})
        if status != 200:
            self._log_request(user, ref, status, err, t0)
            return self._json(status, err)
        st, n, cerr = self.gateway.count_tokens(prepared[1], text)
        self.gateway.log(user, ref, st or 0, None, (time.monotonic() - t0) * 1000, cerr,
                         code="upstream_error" if cerr else None)
        if cerr:
            return self._error(502, cerr, "upstream_error", code="upstream_error")
        return self._json(200, {"model": ref.id, "count": n})

    def chat(self, body: dict, user: dict) -> None:
        # A chat is the only thing that is counted, so every limit it is
        # counted against is checked here and nowhere else: the rate windows
        # first (they cost nothing to refuse), then the daily tokens. A chat
        # over its tokens still leaves one usage line, as any refusal does; a
        # chat over its rate leaves none, as it always has.
        t0 = time.monotonic()
        if self._over_limit(user, t0):
            return
        status, err, ref, prepared = self.gateway.prepare(body, user)
        if status != 200:
            self._log_request(user, ref, status, err, t0)
            return self._json(status, err)
        ref, up, payload = prepared
        if body.get("stream"):
            return self.stream(up, {**payload, "stream": True}, user, ref, t0)
        st, resp, cerr = self.gateway.call_engine(up, payload)
        if st in (401, 403):
            return self._engine_auth(st, user, ref, t0)
        usage = resp.get("usage") if isinstance(resp, dict) else None
        served = st == 200 and isinstance(resp, dict)
        self.gateway.log(user, ref, st or 0, usage, (time.monotonic() - t0) * 1000,
                         "" if served else (cerr or f"upstream HTTP {st}"),
                         code=None if served else "upstream_error")
        if not served:
            return self._json(st or 502, {"error": {
                "message": self.gateway.secrets.clean(cerr or f"upstream HTTP {st}"),
                "type": "upstream_error", "code": "upstream_error"}})
        resp = dict(resp)
        resp["model"] = ref.id  # the client asked for the gateway id, not the engine's
        # Which machine answered, as its clients know it (the display name):
        # for any/<family> the member that was picked, else the machine the id
        # names. The internal name stays in the usage log, and nowhere else.
        return self._send(200, json.dumps(resp).encode(), "application/json",
                          {"X-Rig-Machine": ref.machine.display})

    def _engine_auth(self, status: int, user: dict, ref: ModelRef, t0: float) -> None:
        """502 for an engine's 401 or 403, streamed or not; the log keeps which it was."""
        self.gateway.log(user, ref, status, None, (time.monotonic() - t0) * 1000,
                         f"upstream HTTP {status}", code=UPSTREAM_AUTH["code"])
        self._json(502, {"error": UPSTREAM_AUTH})

    def _engine_refused(self, resp, user: dict, ref: ModelRef, t0: float) -> None:
        """The answer to a streamed chat that the engine refused before any stream: its
        status and its own error, the message cleaned of secrets. What is not an error
        object, or is no answer for a client (a redirect), is a plain upstream_error. The
        log gets the status, not the sentence: an engine may quote the prompt in it."""
        status = resp.status
        if status in (401, 403):
            return self._engine_auth(status, user, ref, t0)
        try:
            said = json.loads(resp.read(ENGINE_ERROR_MAX) or b"null")
        except ValueError:
            said = None
        said = said if isinstance(said, dict) else {}
        said = said.get("error") or said            # some engines have no envelope
        said = {"message": said} if isinstance(said, str) else said if isinstance(said, dict) else {}
        # only what an OpenAI error has, and llama.cpp's numbers for a prompt too long
        error = {k: self.gateway.secrets.clean(said[k]) if isinstance(said[k], str) else said[k]
                 for k in ("message", "type", "param", "code", "n_prompt_tokens", "n_ctx")
                 if isinstance(said.get(k), (str, int))}
        if not isinstance(error.get("message"), str) or not error["message"].strip():
            error["message"] = f"upstream HTTP {status}"
        error = {"type": "upstream_error", "code": "upstream_error", **error}
        self.gateway.log(user, ref, status, None, (time.monotonic() - t0) * 1000,
                         f"upstream HTTP {status}", code="upstream_error")
        extra = {"X-Rig-Machine": ref.machine.display}
        if (resp.getheader("Retry-After") or "").isdigit():
            extra["Retry-After"] = resp.getheader("Retry-After")
        self._send(status if status >= 400 else 502, json.dumps({"error": error}).encode(),
                   "application/json", extra)

    def stream(self, up: Upstream, payload: dict, user: dict, ref: ModelRef, t0: float) -> None:
        """The engine's SSE, passed through. The usage of the last chunk is logged. An
        engine that refuses the chat has no stream: its status and error are the answer."""
        usage, status, cerr, sent = {}, None, "", False
        conn = resp = None
        try:
            conn, resp = engine_open(up.url + "/chat/completions", payload,
                                     up.headers(self.gateway.secrets), self.gateway.cfg.read_timeout_s)
            status = resp.status
            if not 200 <= status < 300:
                return self._engine_refused(resp, user, ref, t0)
            self.send_response(200)
            self.send_header("Content-Type", resp.getheader("Content-Type", "text/event-stream"))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Rig-Machine", ref.machine.display)
            # SSE has no end the server can promise: close when it is over
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            while True:
                line = resp.readline()
                if not line:
                    break
                sent = True
                if line.startswith(b"data:"):
                    try:
                        chunk = json.loads(line[5:].strip() or b"null")
                    except ValueError:
                        chunk = None
                    if isinstance(chunk, dict) and isinstance(chunk.get("usage"), dict):
                        usage = chunk["usage"]
                self.wfile.write(line)
                self.wfile.flush()
        except (OSError, http.client.HTTPException) as e:
            status = status or 0
            cerr = Gateway._timeout_text(e, self.gateway.cfg.read_timeout_s) if isinstance(e, TimeoutError) \
                else str(getattr(e, "reason", e))[:200]
        finally:
            close_engine(conn, resp)
        self.gateway.log(user, ref, status or 0, usage or None,
                         (time.monotonic() - t0) * 1000, cerr,
                         code=None if (status == 200 and not cerr) else "upstream_error")
        if not sent:  # nothing reached the client yet: answer with a normal error
            self._json(status if status and status >= 400 else 502,
                       {"error": {"message": self.gateway.secrets.clean(cerr or "upstream error"),
                                  "type": "upstream_error", "code": "upstream_error"}})

    def switch(self, body: dict, user: dict) -> None:
        t0 = time.monotonic()
        if not user.get("switch"):
            self.gateway.log(user, None, 403, None, (time.monotonic() - t0) * 1000,
                             "this key may not switch models", code="switch_forbidden")
            return self._error(403, "this key may not switch models", "permission_error",
                               code="switch_forbidden")
        ref = self.gateway.resolve(body.get("model"), user)
        if isinstance(ref, tuple):
            closed = ref[1]["error"]["code"] == "catalogue_unavailable"
            self._log_request(user, self.gateway.asked_ref(body.get("model")) if closed else None, ref[0], ref[1], t0)
            return self._json(ref[0], ref[1])
        status, resp, cerr = self.gateway.do_switch(ref.machine, ref.model, bool(body.get("force")))
        if status is None:
            self.gateway.log(user, ref, 502, None, (time.monotonic() - t0) * 1000,
                             f"rig-switch did not answer: {cerr}")
            return self._error(502, f"rig-switch did not answer: {cerr}", "api_error")
        if isinstance(resp, dict) and resp.get("error"):
            resp = self.gateway._refusal(ref, resp)
            self._log_request(user, ref, status, resp, t0)
        else:
            self.gateway.log(user, ref, status, None, (time.monotonic() - t0) * 1000, "")
        return self._json(status, resp)


class AdminHandler(_Responder, http.server.BaseHTTPRequestHandler):
    """The admin API, on its own listener (admin_bind:admin_port): make and
    revoke customer keys, report what they used, and take a machine out of
    service or bring it back.

    A key is born with what [key_defaults] says: it can name a subject and a
    label and nothing else, a request cannot ask for more, and only the CLI
    moves a limit afterwards.
    """

    gateway: Gateway = None

    def _admin(self) -> bool:
        """The bearer token, compared by hash so that neither its length nor a
        wrong one says anything about the right one."""
        cfg = self.gateway.cfg
        want = cfg.secrets.get(cfg.admin_token_file)
        header = self.headers.get("Authorization") or ""
        got = header[7:].strip() if header.startswith("Bearer ") else ""
        if not want or not got or not hmac.compare_digest(hashlib.sha256(want.encode()).hexdigest(),
                                                          hashlib.sha256(got.encode()).hexdigest()):
            self._error(401, "missing or invalid admin token", "authentication_error",
                        code="invalid_admin_token")
            return False
        return True

    # -- routes
    def do_GET(self):
        if not self._admin():
            return
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if path == "/admin/keys":
            return self.list_keys()
        if path == "/admin/usage":
            return self.usage()
        if path == "/admin/machines":
            return self.machines()
        return self._error(404, f"no route {path}")

    def machines(self):
        """/admin/machines: every machine's state — in service, or taken out
        with its note and the moment that happened (`since`)."""
        out = []
        for m in self.gateway.cfg.machines:
            rec = self.gateway.maintenance.state(m.display)
            out.append({"name": m.display, "in_service": rec["in_service"],
                        "note": rec["note"], "since": rec["since"]})
        return self._json(200, {"machines": out})

    def set_machine(self, name: str):
        """POST /admin/machines/<name>: take a machine out of service or bring
        it back — {"in_service": false, "note": "..."} or {"in_service": true}.
        The note is required going out (it is what clients are shown), bounded,
        and dropped coming back. Nothing else is set here: permissions, limits
        and regions stay with the config and the CLI."""
        body = self._body()
        if body is None:
            return
        asked = sorted(set(body) - {"in_service", "note"})
        if asked:
            return self._error(400, f"{', '.join(asked)} is not set here "
                                    "(only in_service and a note are)")
        if "in_service" not in body:
            return self._error(400, "in_service is required", code="in_service_required")
        m = self.gateway.cfg.resolve_machine(urllib.parse.unquote(name))
        if m is None:
            return self._error(404, f"no such machine: {name}", code="no_such_machine")
        try:
            rec = self.gateway.maintenance.set(m.display, body["in_service"], body.get("note"))
        except ValueError as e:
            return self._error(400, str(e))
        except OSError:
            return self._error(500, "the maintenance mark could not be written", "server_error")
        return self._json(200, {"name": m.display, **rec})

    def list_keys(self):
        subject = self._query().get("subject") or None
        if subject is not None:
            try:
                check_subject(subject)
            except ValueError as e:
                return self._error(400, str(e))
        return self._json(200, {"keys": self.gateway.users.list_keys(subject)})

    def usage(self):
        q = self._query()
        try:
            days = int(q.get("days") or 7)
        except ValueError:
            return self._error(400, "days must be a number")
        if not 1 <= days <= 365:
            return self._error(400, "days must be between 1 and 365")
        subject = q.get("subject") or None
        if subject is not None:
            try:
                check_subject(subject)
            except ValueError as e:
                return self._error(400, str(e))
        end_user = q.get("end_user") or None
        if end_user is not None:
            try:
                check_subject(end_user)
            except ValueError as e:
                return self._error(400, str(e))
        return self._json(200, {"days": days,
                                "keys": self.gateway.usage_by_key(subject, days, end_user),
                                # the same window, per person: how much of what
                                # they spent came from the apps that carried
                                # them and how much from their own keys
                                "subjects": self.gateway.usage_by_subject(subject, days, end_user)})

    def do_POST(self):
        if not self._admin():
            return
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        prefix = "/admin/machines/"
        if path.startswith(prefix):
            return self.set_machine(path[len(prefix):])
        if path != "/admin/keys":
            return self._error(404, f"no route {path}")
        body = self._body()
        if body is None:
            return
        # Anything but a subject and a label is refused by name: a permission, a
        # region or a limit is never asked for over HTTP.
        asked = sorted(set(body) - {"subject", "label"})
        if asked:
            return self._error(400, "a key is born with what [key_defaults] says — "
                                    f"{', '.join(asked)} is not set or raised here "
                                    "(only the CLI moves a limit)")
        try:
            key, view = self.gateway.users.create_key(body.get("subject"), body.get("label", ""),
                                                      self.gateway.cfg.key_defaults)
        except ValueError as e:
            return self._error(400, str(e))
        except LookupError as e:
            return self._error(409, str(e), code="too_many_keys")
        return self._json(201, {"key": key, "warning": "this is the only time the key exists: "
                                                       "only its sha256 is stored", **view})

    def do_DELETE(self):
        if not self._admin():
            return
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        prefix = "/admin/keys/"
        if not path.startswith(prefix):
            return self._error(404, f"no route {path}")
        key_id = path[len(prefix):]
        subject = self._query().get("subject") or None
        if subject is None:
            return self._error(400, "revoking names its subject: a subject may only revoke its own key",
                               code="subject_required")
        try:
            check_subject(subject)
        except ValueError as e:
            return self._error(400, str(e))
        result = self.gateway.users.revoke_key(key_id, subject)
        if result == "no_such_key":
            return self._error(404, f"no such key: {key_id}", code="no_such_key")
        if result == "subject_mismatch":
            return self._error(403, f"{key_id} is not {subject}'s key", "permission_error",
                               code="subject_mismatch")
        return self._json(200, {"revoked": key_id, "status": STATUS_REVOKED})


class _Service(http.server.ThreadingHTTPServer):
    """ThreadingHTTPServer with a listen backlog wide enough that a burst of
    concurrent clients is queued, not refused (the default is 5)."""
    request_queue_size = 64


def make_server(gw: Gateway, bind: str, port: int) -> http.server.ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"gateway": gw})
    return _Service((bind, port), handler)


def make_admin_server(gw: Gateway, bind: str, port: int) -> http.server.ThreadingHTTPServer:
    handler = type("AdminBoundHandler", (AdminHandler,), {"gateway": gw})
    return _Service((bind, port), handler)


def start_admin(cfg: Config, gw: Gateway) -> http.server.ThreadingHTTPServer | None:
    """The admin listener, or None when there is to be none: no admin_port (the
    default — the public API serves alone), a port out of range, or no readable
    admin_token_file. It is never left listening without a token to check."""
    if not cfg.admin_port:
        print("admin API off (set admin_port to enable it)", flush=True)
        return None
    if not 1 <= cfg.admin_port <= 65535:
        print(f"rig-gateway: admin_port {cfg.admin_port} is not in 1-65535: the admin API is off",
              file=sys.stderr)
        return None
    if not cfg.secrets.get(cfg.admin_token_file):
        print("rig-gateway: the admin API is off: admin_token_file is missing or unreadable "
              "(set it to enable the admin API)", file=sys.stderr)
        return None
    srv = make_admin_server(gw, cfg.admin_bind, cfg.admin_port)
    threading.Thread(target=srv.serve_forever, daemon=True, name="admin").start()
    print(f"admin API on http://{cfg.admin_bind}:{cfg.admin_port}/", flush=True)
    return srv


def serve(config_path: Path, bind: str | None = None, port: int | None = None) -> int:
    cfg = load_config(config_path)
    if not cfg.users_file:
        print("rig-gateway: the config has no users_file", file=sys.stderr)
        return 2
    users = Users(cfg.users_file)
    users.check()
    usage = UsageLog(cfg.usage_log, cfg.secrets,
                     checkpoint_every=cfg.checkpoint_every, log_key_file=cfg.log_key_file)
    # the budget is counted from the log, so a restart hands out no fresh one
    gw = Gateway(cfg, users, usage, quota=Quota(cfg.usage_log))
    host, p = (bind or cfg.bind), (port if port is not None else cfg.port)
    if not isinstance(p, int) or p <= 0 or p > 65535:
        print("rig-gateway: no usable port — set port in the config or pass --port "
              "(1-65535); refusing to listen on nothing", file=sys.stderr)
        return 2
    httpd = make_server(gw, host, p)
    print(f"rig-gateway on http://{host}:{p}/  machines={','.join(cfg.machine_names)}", flush=True)
    admin = start_admin(cfg, gw)

    def _terminate(signum, frame):
        raise KeyboardInterrupt   # a SIGTERM is a clean stop: anchor the log on the way out

    try:
        signal.signal(signal.SIGTERM, _terminate)
    except ValueError:
        pass                        # not the main thread: no shutdown hook, nothing to anchor
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        if admin is not None:
            admin.shutdown()
            admin.server_close()
        usage.close()
    return 0


# --------------------------------------------------------------------------- CLI

def explain(cfg: Config, model_id: str) -> tuple[list[str], bool]:
    """What a chat for this public id would meet, found out by reading only: the
    catalogues and the engines' /models and /props. Nothing is switched, chatted
    or written. It is told for a key that may do everything, so what is refused
    here is refused to all. Returns (lines, whether it would be served)."""
    gw = Gateway(cfg, None, UsageLog(None, cfg.secrets, echo=False), Quota(None))
    regions = {r for m in cfg.machines for r in [m.region, *(u.region for u in m.upstreams)] if r}
    user = {"name": "explain", "restricted": True, "switch": True, "regions": sorted(regions)}
    lines = [f"model: {model_id}"]

    def refuse(why):
        return [*lines, f"decision: refuse, {why}"], False

    refusal = gw.region_refusal(model_id, user)
    ref = (403, refusal) if refusal is not None else gw.resolve(model_id, user)
    if isinstance(ref, tuple):
        err = ref[1]["error"]
        return refuse(f"{ref[0]} {err['code']}: {err['message']}")
    m, up = ref.machine, gw.engine_up(ref)
    lines.append(f"answered by: {m.display}/{ref.model}")
    lines.append(f"engine: {up.url if up else 'none configured'}")
    if up is not None:
        sent = "Authorization" in up.headers(cfg.secrets)
        lines.append("authorization header: " + (
            "yes" if sent else f"no ({up.key_file} cannot be read by this user, or is empty)"
            if up.key_file else "no"))
    if ref.entry is not None:
        lines.append(f"catalogue state: {ref.state}")
    elif m.catalog_url:
        lines.append(f"catalogue state: unknown, the rig-switch at {m.catalog_url} did not answer "
                     "with one: only keys with the restricted permission may use this machine")
    else:
        lines.append("catalogue state: none, this machine has no rig-switch")
    context = gw.context_of(ref)
    lines.append("context: " + (
        f"{context}, from GET {up.root}/props" if context is not None else
        "none: only a running model has one" if ref.entry is not None and ref.state != "active" else
        "none: no catalogue says that it runs" if ref.entry is None or up is None else
        f"none: GET {up.root}/props gave no number"))
    own = entry_start_timeout(ref.entry)
    lines.append(f"ready budget: {gw._ready_budget(ref):g}s, "
                 + ("the model's start_timeout" if own else "the config's ready_timeout_s"))
    if not ref.is_chat:
        return refuse("400 not_a_chat_model")
    if up is None:
        return refuse("404 model_not_found: no engine is configured for it")
    if ref.entry is not None and ref.state != "active":
        if not m.auto_switch:
            return refuse(f"409 model_not_running: auto_switch is off for {m.display}")
        held = (m.catalog(cfg.catalog_ttl_s) or {}).get("hold_until")
        return [*lines, f"decision: switch, a key with the switch permission starts it through "
                f"{m.display}'s rig-switch" + (f" (held until {held}: it may refuse)" if held
                                               else "")], True
    if gw._probe(up):
        return [*lines, "decision: use now"], True
    return [*lines, "decision: use now, once the engine answers: it does not at the moment, and a "
            f"chat waits up to {cfg.ready_timeout_s:g}s for it"], True


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="rig-gateway", description="one OpenAI front for every rig")
    ap.add_argument("--config", default=str(DEFAULT_CONFIG), help=f"config TOML (default {DEFAULT_CONFIG})")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("serve", help="run the service")
    sp.add_argument("--bind")
    sp.add_argument("--port", type=int)
    au = sub.add_parser("adduser", help="make a key (printed once)")
    au.add_argument("name")
    au.add_argument("--restricted", action="store_true", help="may use restricted models")
    au.add_argument("--switch", action="store_true", help="may start models via rig-switch")
    au.add_argument("--region", action="append", default=[], metavar="R",
                    help="region this key may use (repeatable; e.g. CA allows CA and CA-QC)")
    rv = sub.add_parser("revoke", help="drop a key")
    rv.add_argument("name")
    sr = sub.add_parser("set-regions", help="replace a key's region allow-list")
    sr.add_argument("name")
    sr.add_argument("regions", nargs="*", metavar="R",
                    help="regions to allow; none clears the list")
    sub.add_parser("users", help="list users (names and flags, never keys)")
    kl = sub.add_parser("keys", help="list customer keys (ids and records, never keys)")
    kl.add_argument("--subject", help="only this subject's keys")
    sl = sub.add_parser("set-limits", help="a key's rate and daily token budget")
    sl.add_argument("name", metavar="NAME_OR_KEY_ID",
                    help="a customer key_id, or the name of one of your own keys")
    sl.add_argument("--rate", type=float, help="requests per minute (0: the global rate)")
    sl.add_argument("--daily-tokens", type=int, help="tokens in+out per UTC day (0: unlimited)")
    ex = sub.add_parser("explain", help="what a chat for a model id would meet (read-only)")
    ex.add_argument("model", help="a public id: CA-1/strata, CA-1/<family>, any/<family>")
    vl = sub.add_parser("verify-log", help="check a usage log's chain and checkpoints")
    vl.add_argument("path")
    vl.add_argument("--key-file", help="the HMAC key the checkpoint lines were made with")
    a = ap.parse_args(argv)

    try:
        return run(a)
    except ValueError as e:         # the config or the users file: the sentence names the setting
        print(f"rig-gateway: {e}", file=sys.stderr)
        return 2


def run(a) -> int:
    if a.cmd == "serve":
        return serve(Path(a.config), a.bind, a.port)

    if a.cmd == "verify-log":
        key = None
        if a.key_file:
            try:
                key = Path(a.key_file).read_text().strip() or None
            except OSError:
                print(f"rig-gateway: cannot read {a.key_file}", file=sys.stderr)
                return 2
        ok, problem = verify_chain(a.path, key)
        if ok:
            print(f"{a.path}: chain and checkpoints intact", flush=True)
            return 0
        n, seq, why = problem
        where = f"line {n}" + (f", seq {seq}" if seq is not None else "")
        print(f"{a.path}: {where}: {why}", file=sys.stderr)
        return 1

    cfg = load_config(Path(a.config))  # validates the config before touching users
    if a.cmd == "explain":
        lines, served = explain(cfg, a.model)
        print("\n".join(lines))
        return 0 if served else 1
    if not cfg.users_file:
        print("rig-gateway: the config has no users_file", file=sys.stderr)
        return 2
    users = Users(cfg.users_file)
    users.check()
    try:
        if a.cmd == "adduser":
            key = users.add(a.name, a.restricted, a.switch, regions=a.region)
            print(key)
            print("this is the only time the key exists: only its sha256 is stored",
                  file=sys.stderr)
            return 0
        if a.cmd == "set-regions":
            if users.set_regions(a.name, a.regions):
                print(f"{a.name}: regions = {', '.join(a.regions) or '(none)'}", file=sys.stderr)
                return 0
            print(f"no such user: {a.name}", file=sys.stderr)
            return 1
        if a.cmd == "revoke":
            if users.revoke(a.name):
                print(f"revoked {a.name}", file=sys.stderr)
                return 0
            print(f"no such user: {a.name}", file=sys.stderr)
            return 1
        if a.cmd == "users":
            for u in users.describe():
                line = f"{u['name']}\trestricted={u['restricted']}\tswitch={u['switch']}"
                if u["regions"]:
                    line += f"\tregions={','.join(u['regions'])}"
                print(line)
            return 0
        if a.cmd == "keys":
            rows = users.list_keys(a.subject)
            if not rows:
                print("(no customer keys)" + (f" for {a.subject}" if a.subject else ""))
                return 0
            for r in rows:
                print(f"{r['key_id']}\t{r['subject']}\t{r['label']}\tstatus={r['status']}"
                      f"\trate={r['rate_limit_per_min']}\tdaily_tokens={r['daily_token_budget']}"
                      f"\tcreated={r['created']}\tlast_used={r['last_used'] or 'never'}")
            return 0
        if a.cmd == "set-limits":
            if a.rate is None and a.daily_tokens is None:
                print("set-limits needs --rate or --daily-tokens", file=sys.stderr)
                return 2
            kind = users.set_limits(a.name, rate=a.rate, daily_tokens=a.daily_tokens)
            if kind == "no_such":
                print(f"no such key or user: {a.name}", file=sys.stderr)
                return 1
            set_what = [("rate", a.rate, "/min"), ("daily_tokens", a.daily_tokens, "/day")]
            print(f"{a.name} ({'customer key' if kind == 'key' else 'operator key'}): "
                  + ", ".join(f"{name} = {value}{unit}" if value is not None
                              else f"{name} unchanged" for name, value, unit in set_what),
                  file=sys.stderr)
            return 0
    except ValueError as e:
        print(f"rig-gateway: {e}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    sys.exit(main())