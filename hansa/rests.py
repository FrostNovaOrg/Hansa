"""Account-wide rests, identified only by hashes; local state survives an unavailable account file."""
import fcntl
import hashlib
import json
import time
from pathlib import Path

from .desk import adapter_kind, claude_home, connected_providers, key_name, provider_entry, read_json, stored, write_json

# How a provider rests (a provider state's rest_how, the page's `how`; blank when it does not, or for the kinds
# below): until the reset time its error gave, for cool_minutes, for another desk's limit, for credit, or for an
# unknown model. docs/desk.md lists these names, and a test ties them together.
REST_HOWS = ("reset", "fixed", "shared", "credit", "model")
# Why it rests (rest_kind; blank when it does not): those, a lost login or a rejected key.
REST_KINDS = (*REST_HOWS, "login", "key")


def rest_fields(kind, reason, *, until=0, minutes=None, how=None) -> dict:
    if how is None:
        how = kind if kind in REST_HOWS else ""
    return dict(cool_until=until, reason=reason, rest_how=how, rest_kind=kind, rest_minutes=minutes)


def start_rest(desk, name, kind, reason, *, until=0, minutes=None, how=None, **also) -> None:
    desk.set_provider_state(name, **rest_fields(kind, reason, until=until, minutes=minutes, how=how), **also)


def ended_fields(*, credit=False, model=False) -> dict:
    fields = dict(cool_until=0, reason="", rest_how="", rest_kind="", rest_minutes=None)
    if credit:
        fields.update(credit_since=0, credit_plan="")
    if model:
        fields.update(model_since=0, model_unknown="")
    return fields


def end_rest(desk, name, *, credit=False, model=False, **also) -> None:
    desk.set_provider_state(name, **ended_fields(credit=credit, model=model), **also)


def rest_kind(state: dict) -> str:
    """Read the saved kind, recognizing old records from before it was stored separately."""
    if "rest_kind" in state:
        return state["rest_kind"]
    reason = str(state.get("reason", ""))
    if reason.startswith("not logged in"):
        return "login"
    if reason.startswith("key rejected"):
        return "key"
    return state.get("rest_how") or ""


def rests_file():
    from .up import desks_file
    return desks_file().with_name("provider-rests.json")


def fingerprint(value):
    return hashlib.sha256(json.dumps(value).encode()).hexdigest()


def login(desk, name, p):
    """The fingerprint of the login whose usage rests are shared. p: the entry as provider_entry gives it (an entry
    with `connection` has the named entry's)."""
    if p["kind"] == "subscription":
        return fingerprint(str(claude_home(desk.state_dir, name, p).resolve()))
    if adapter := adapter_kind(p):  # an adapter kind's sign-in folder (Codex's home)
        home = p.get(adapter["home_field"])
        if not isinstance(home, str) or not home.startswith("/"):
            return ""
        return fingerprint({adapter["home_field"]: stored(str(Path(home).resolve()))})
    owner = key_name(name, p)
    return fingerprint([p.get("base_url"), desk.read_key(owner)]) if desk.has_key(owner) else ""


def same_login(desk, s, name) -> list:
    """The other entries of this desk on the same connection as `name`: the same login fingerprint (login), so an
    entry with `connection` and one written the old way with the same login alike. [] when it has none."""
    def of(n, p):
        try:
            return login(desk, n, p) if isinstance(p, dict) else ""
        except (KeyError, TypeError, AttributeError, OSError, ValueError):
            return ""  # a hand-edited entry that validate refuses shares nothing
    provs = connected_providers(s)
    key = of(name, provs.get(name))
    return [n for n, p in sorted(provs.items()) if key and n != name and of(n, p) == key]


def read():
    try:
        entries = read_json(rests_file(), {})
        return entries if isinstance(entries, dict) else {}
    except (OSError, ValueError):
        return {}


def record(desk, name, *, checked=False, **fields):
    """A good check ends the login's usage rest only for its recorded model (or an old, unlabelled rest).
    Return the checked login/rest fingerprint so this provider can ignore that rest even for another model."""
    checked_rest = ""
    try:
        p = provider_entry(desk.settings(), name)
        key = login(desk, name, p)
        if not key:
            return
        path = rests_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path.with_suffix(".lock"), "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            entries = read()
            old = entries.get(key)
            entry = old.copy() if isinstance(old, dict) else {}
            if checked:
                if not entry:
                    return ""
                checked_rest = fingerprint([key, entry.get("cool_since", 0)])
                if entry.get("model") not in (None, fingerprint(p["model"])):
                    return checked_rest
                entry.update(cool_until=0, cool_cleared=time.time(), quota_probe_ok=fields.get("quota_probe_ok", 0))
            else:
                entry.update(fields, source=fingerprint(str(desk.root)))
                if "cool_since" in fields:
                    entry.update(model=fingerprint(p["model"]), provider=fingerprint(name))
            entries[key] = entry
            write_json(path, entries)
    except (OSError, ValueError):
        pass  # sharing is best effort; local rest/check state does not depend on this file
    return checked_rest


def include(desk, states):
    entries = read()
    if not entries:
        return states
    for name, p in connected_providers(desk.settings()).items():
        try:
            key = login(desk, name, p)
            entry = entries.get(key)
            if not isinstance(entry, dict):
                continue
            credit, until, cleared, since, cool_cleared, reset, probe_ok = (entry.get(k, 0) for k in
                ("credit_since", "cool_until", "credit_cleared", "cool_since", "cool_cleared", "cool_reset", "quota_probe_ok"))
            if not all(isinstance(x, (int, float)) and 0 <= x < float("inf")
                       for x in (credit, until, cleared, since, cool_cleared, reset, probe_ok)):
                continue
            credit = credit if credit > cleared else 0
            st = states.setdefault(name, {})
            if entry.get("model") in (None, fingerprint(p["model"])) and probe_ok:
                st["quota_probe_ok"] = max(st.get("quota_probe_ok", 0), probe_ok)
            if st.get("credit_since") and st["credit_since"] <= cleared:
                st["credit_since"] = 0
            # Keep this distinction while usage limits can belong to one configured model: a check
            # of another model frees only that provider, and only until the next recorded limit.
            if (cool_cleared and entry.get("model") in (None, fingerprint(p["model"]))
                    and st.get("rest_how") in ("fixed", "reset") and not st.get("credit_since")
                    and st.get("cool_since", 0) <= cool_cleared):
                st.update(ended_fields())
            own_desk = entry.get("source") == fingerprint(str(desk.root))
            own_provider = own_desk and entry.get("provider") in (None, fingerprint(name))
            if own_provider or st.get("quota_checked") == fingerprint([key, since]):
                until = 0
            if own_desk:
                credit = 0  # this desk already rests its entries on this login itself (run.rest_provider)
            if credit or until > time.time():
                if not st.get("credit_since") and (credit or until > st.get("cool_until", 0)):
                    st.update(rest_fields("credit" if credit else "shared", "another desk found the usage limit",
                                          until=until, how="shared"),
                              credit_since=credit, shared_rest=True, cool_since=since, cool_reset=reset,
                              quota_probe_blocked=entry.get("quota_probe_blocked", False))
        except (OSError, ValueError):
            continue
    return states
