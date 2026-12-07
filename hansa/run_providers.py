"""Provider environments, failure diagnostics, rests, probes and queue availability."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import unquote, urlsplit

from . import account, after
from .desk import (
    DEFAULT_COOL_MINUTES, Desk, _above, account_home, claude_bin, desks_list_problem, key_name,
    now, old_codex_provider, provider_entry, read_json, work_lane_problem,
)
from .rests import rest_kind
from .run_checks import busy_lanes, slots_taken
from .run_processes import LOOK_LIMIT, not_looking, server_state
from .run_records import config_home
from .run_sandbox import BASE_ENV, sandbox_held, sandbox_held_text, srt_bin, worker_read_denials
from .run_worktrees import full_paths
from .states import occupied_lane

# Only the wording providers use for "out of quota", so a task that is itself
# about rate limits does not rest a provider when it fails for another reason.
CREDIT = re.compile(r"credit balance is too low|\bout of credits\b|API Error: 402\b|"
                    r"insufficient[_ ]balance|insufficient_quota|余额不足", re.I)
QUOTA = re.compile(r"API Error: 429|rate_limit_error|usage limit reached|"
                   r"you(?:'|’)ve hit your [\w' ]{0,40}limit|"  # Claude Code's own line for a subscription's limit
                   r"insufficient quota|quota exceeded|too many requests|额度不足|额度已用", re.I)
CREDIT_LOW = "credit balance too low"  # unusable_reason's words for credit, unless an adapter names the plan
QUOTA_STATUS = {429}
AUTH = re.compile(r"authentication_error|invalid (x-)?api[ -]key|API Error: 40[13]\b|permission_error", re.I)
AUTH_STATUS = {401, 403}
LOGIN = re.compile(r"Not logged in|Please run /login", re.I)  # Claude Code itself has no login for this provider
# HTTP 400/404 alone can mean a bad request or a missing route. The adapter tests compare these
# patterns with the standalone Codex shim's copies.
NO_MODEL = re.compile(r"\bmodel[_ -]not[_ -](?:found|available|supported|exist)\b|"
                      r"\b(?:unknown|unsupported|no such)[_ -]model\b|\bis not a valid model\b|"
                      r"\bmodel\b[^\n]{0,120}?\b(?:does not exist|doesn't exist|may not exist|not found|not exist|"
                      r"(?:is |is currently )?not (?:available|supported))\b", re.I)
HTTP_STATUS = re.compile(r"(?:\b(?:API Error|Codex failed|status(?: code)?|HTTP)\s*:?\s*|^\s*)([1-5]\d\d)\b|"
                         r"\b(5\d\d) (?:Internal|Bad Gateway|Service Unavailable|Gateway Time)", re.I | re.M)
# A subscription's login that has run out: Claude Code says so with HTTP 401 and an authentication_error, which
# is no key to save but a login to make again (unusable_reason gives it as "login" for a subscription provider)
LOST_LOGIN = re.compile(r"OAuth token (?:has expired|has been revoked|is expired)", re.I)
# The connection to the provider failed, or the provider did (overloaded, a server error): nothing the task
# did, and nothing that says the provider's key or quota is wrong. The provider waits for a passing check.
# Only on Claude Code's own error lines: one that begins "API Error" (a 5xx, a connection or timeout, the provider
# overloaded, unable to connect), one that begins with a connection reset, refused, closed or lost while the
# computer was asleep, a socket hang up or a fetch that failed (after an "Error:" maybe), one that ends
# "(ENETUNREACH)", or the API's own overloaded error. A test that timed out, or a log line saying
# "overloaded", is the task's output, not a dropped connection. The phrase found is the one named group that matched.
NETWORK = re.compile(r"^[ \t]*(?:[\w.]*Error:[ \t]+)?(?P<server>API Error:?[ \t]*5\d\d)\b|"
                     r"^[ \t]*(?:[\w.]*Error:[ \t]+)?API Error:?[^\n]{0,80}?(?P<api>Repeated 529 Overloaded errors|"
                     r"ECONNRESET|ECONNREFUSED|ECONNABORTED|ETIMEDOUT|EPIPE|EAI_AGAIN|ENOTFOUND|ENETUNREACH|"
                     r"EHOSTUNREACH|Unable to connect to API(?![ \t]*:)|"  # not "...: SSL certificate ...": no drop
                     r"Connection (?:dropped|error|reset|closed|refused|timed out|lost)|socket hang up|fetch failed|"
                     r"(?:request|connection) tim(?:ed[ -]?out|eout)|overloaded_error|\boverloaded\b)|"
                     r"^[ \t]*(?:[\w.]*Error:[ \t]+)?(?:(?:read|write|connect)[ \t]+)?(?P<line>ECONNRESET|ECONNREFUSED|"
                     r"Connection (?:reset|refused|closed|lost while your computer was asleep)|socket hang up|"
                     r"fetch failed)|"
                     r"\((?P<unreach>ENETUNREACH)\)[ \t.]*$|"  # the network itself out of reach, at a line's end
                     r"\"type\"[ \t]*:[ \t]*\"(?P<json>overloaded_error)\"", re.I | re.M)
OVERLOADED_STATUS = 529
PROBE_MINUTES = 3  # unreachable providers: one check per interval, outside serve's loop
MODEL_VARS = ("ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL",
              "ANTHROPIC_DEFAULT_HAIKU_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL")
# When the provider's safety check flags a request, Claude Code by default runs it again on another model and stays
# there, and the run can end as an ordinary success. No run hansa starts (worker, verifier, their continuations, a
# provider check; not the coordinator's own session) does: the flagged request ends the run as an error. Both
# switches, the setting in the --settings object (isolated: above a repository's own settings) and the variable
# (provider_env; Claude Code 2.1.312 and later read it). A lane's env cannot set it: its CLAUDE_ names are refused
# (desk.RUN_ENV_PREFIXES), and it reaches only the commands in the sandbox (env_file), not Claude Code.
NO_MODEL_SWITCH = {"switchModelsOnFlag": False}
NO_MODEL_SWITCH_ENV = {"CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK": "1"}
# A worker's checklist: with this, Claude Code 2.1.329 offers TodoWrite, whose list is the session's own (held in
# memory, by session or subagent), in place of the four task tools, which can be pointed at another session's list.
NO_SHARED_CHECKLIST_ENV = {"CLAUDE_CODE_ENABLE_TASKS": "0"}
# Every variable provider_env sets for the provider itself; the rest of its environment is the caller's
PROVIDER_VARS = ("CLAUDE_CODE_MAX_RETRIES", "CLAUDE_CONFIG_DIR", "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN",
                 "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", *MODEL_VARS)
KEY_REST_MINUTES = 24 * 60  # until the principal changes the key (saving a key clears the rest)
# or logs in (then a check that answers clears it)
TRIES = 3  # a task's tries before it fails
# A run that ends on its provider's usage limit puts the task back in the queue without using a try, this
# many times; after that each such end counts as a try, so a provider that hits its limit again right after
# each rest does not hold one task forever.
LIMIT_RETURNS = 5
REST_CAP = 31 * 86400  # the longest rest a reset time read from an error gives (a monthly allowance)
MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
# The zone after a time: "(Europe/Berlin)", as Claude Code prints the subscription's reset; UTC, GMT, Z; an offset.
_ZONE = r"(?:\s*\(([A-Za-z][\w+-]*(?:/[\w+-]+)*)\)|\s*\b(UTC|GMT)\b|(Z)\b|\s*([+-]\d{2}:?\d{2})\b)?"
# The forms of a limit's reset time in an error, each read by reset_time:
#   a Unix time: Claude Code's "Claude AI usage limit reached|1760000000", the API's
#     anthropic-ratelimit-unified-reset, Claude Code's resets_at
RESET_UNIX = re.compile(r"(?:limit reached\||ratelimit-unified-reset\"?\s*[:=]\s*\"?|resets_?at\"?\s*[:=]\s*\"?)"
                        r"(\d{10})(?!\d)", re.I)
#   seconds from now: a retry-after header, when a message passes it on
RESET_AFTER = re.compile(r"retry[-_ ]after\"?\s*[:=]\s*\"?(\d{1,7})(?![\d.])", re.I)
#   "in N minutes" or "in N hours" (seconds too) after words that say the limit ends or to try again then
RESET_IN = re.compile(r"(?:reset|try|retry|again|available|wait)\w*\b[^.\n]{0,30}?\bin\s+(\d{1,5}(?:\.\d+)?)\s*"
                      r"(seconds?|secs?|s|minutes?|mins?|m|hours?|hrs?|h)\b", re.I)
#   a date and time: "2026-08-08 00:00 UTC" (a gateway's spend limit), ISO 8601
RESET_ISO = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})[T ](\d{1,2}):(\d{2})(?::(\d{2}))?(?:\.\d+)?" + _ZONE)
#   Claude Code's subscription reset more than a day out: "resets Oct 9, 3pm (Europe/Berlin)",
#   "resets Jan 2, 2027, 3:30pm (Europe/Berlin)"
RESET_DAY = re.compile(r"\b(" + "|".join(MONTHS) + r")[a-z]*\.?\s+(\d{1,2})(?:,\s*(\d{4}))?,?\s+(?:at\s+)?"
                       r"(\d{1,2})(?::(\d{2}))?\s*([ap]\.?m\.?)" + _ZONE, re.I)
#   a clock time: Claude Code's "You've hit your session limit · resets 3pm (Europe/Berlin)", "resets at 15:00"
RESET_CLOCK = re.compile(r"\bresets?\s+(?:at\s+)?(\d{1,2})(?!\d)(?::(\d{2}))?\s*([ap]\.?m\.?)?" + _ZONE, re.I)
# The provider's safety check stopped the run: the principal decided that such a run is for a person to handle, not
# a failure to route around (safety_stopped, block). Its stop_reason, from Claude Code on any provider or from the
# Codex converter (contrib/codex/shim),
SAFETY_STOPS = {"content_filter", "refusal"}
# or, on an error, a safety notice at the start of the adapter's diagnostic when supplied, otherwise at the start
# of the result. An optional "API Error: " may precede the fixed words, and the model name may vary.
SAFETY_NOTICE = re.compile(r"(?:API Error: )?(?:[^\n]{1,200}?'s safeguards flagged this (?:message|session)"
                           r"|[^\n]{1,200}? can't help with this\. Start a new session to continue\."
                           r"|Claude Code is unable to respond to this request, which appears to violate our Usage Policy"
                           r"|Output blocked by content filtering policy)")
# or, on an error with api_error_status 400 (Claude Code on another provider's Anthropic-style address), that
# provider's words for such a stop after "API Error: 400": Kimi's (content_filter, considered high risk) and DeepSeek's
SAFETY_400 = re.compile(r"API Error: 400\b(?=.*?(?:\bcontent_filter\b|considered high risk|Content Exists Risk))",
                        re.I | re.S)


def _zone(m, first: int):
    """The zone a reset time names (groups first..first+3 of _ZONE): a tzinfo; None for the machine's local
    time, when it names none; False when it names one hansa does not know."""
    from datetime import timedelta, timezone
    name, utc, z, offset = m.group(first, first + 1, first + 2, first + 3)
    if utc or z:
        return timezone.utc
    if offset:
        sign, digits = (-1 if offset[0] == "-" else 1), offset[1:].replace(":", "")
        return timezone(sign * timedelta(hours=int(digits[:2]), minutes=int(digits[2:])))
    if name:
        if name.upper() in ("UTC", "GMT"):
            return timezone.utc
        try:
            from zoneinfo import ZoneInfo
            return ZoneInfo(name)
        except Exception:  # noqa: BLE001 - not a zone (or no zone data): unsure of the time
            return False
    return None


def _hour(h: str, ampm) -> int:
    h = int(h)
    if not ampm:
        return h
    return -1 if not 1 <= h <= 12 else h % 12 + (12 if ampm[0].lower() == "p" else 0)


def reset_time(text: str, at: float | None = None):
    """When a provider's usage limit resets, as its error says (see RESET_UNIX and the forms after it): a Unix
    time, or None when the error gives none, or hansa is unsure of the one it gives. A time without a zone is the
    machine's local time; a clock time alone is its next coming."""
    try:
        return _reset_time(text, at)
    except Exception:  # noqa: BLE001 - a line hansa cannot read (an impossible offset, say): no reset time
        return None


def _reset_time(text, at):
    from datetime import datetime, timedelta
    at = time.time() if at is None else at
    text = str(text or "").replace(" ", " ").replace("\xa0", " ").replace("\xb7", " ")

    def when(y, mo, d, h, mi, s, tz):
        if tz is False or not (0 <= h <= 23 and 0 <= mi <= 59 and 0 <= s <= 59):
            return None
        try:
            return datetime(y, mo, d, h, mi, s, tzinfo=tz).timestamp()
        except (ValueError, OverflowError):
            return None

    found = None
    if m := RESET_UNIX.search(text):
        found = float(m.group(1))
    elif m := RESET_AFTER.search(text):
        found = at + int(m.group(1))
    elif m := RESET_IN.search(text):
        unit = m.group(2).lower()
        found = at + float(m.group(1)) * (3600 if unit.startswith("h") else 60 if unit.startswith("m") else 1)
    elif m := RESET_ISO.search(text):
        found = when(*map(int, m.group(1, 2, 3, 4, 5)), int(m.group(6) or 0), _zone(m, 7))
    elif m := RESET_DAY.search(text):
        tz = _zone(m, 7)
        args = (MONTHS.index(m.group(1).lower()[:3]) + 1, int(m.group(2)), _hour(m.group(4), m.group(6)),
                int(m.group(5) or 0), 0, tz)
        if m.group(3):
            found = when(int(m.group(3)), *args)
        else:  # the year that puts it nearest to now: Jan 2 read on Dec 31 is next year's, Dec 31 read on Jan 1 last
            year = datetime.fromtimestamp(at, tz or None).year
            near = [t for t in (when(y, *args) for y in (year - 1, year, year + 1)) if t is not None]
            found = min(near, key=lambda t: abs(t - at)) if near else None
    elif (m := RESET_CLOCK.search(text)) and (m.group(2) or m.group(3)):  # "resets 3" alone is no time
        tz = _zone(m, 4)
        if tz is not False:
            day = datetime.fromtimestamp(at, tz or None)
            found = when(day.year, day.month, day.day, _hour(m.group(1), m.group(3)), int(m.group(2) or 0), 0, tz)
            if found is not None and found < at - 3600:  # that time today has passed: tomorrow's
                found = (datetime.fromtimestamp(found, tz or None) + timedelta(days=1)).timestamp()
    if found is None or found < at - 3600:  # long past: not this limit's reset
        return None
    return found


def credit_plan_text(plan: str, *, quoted: bool = False) -> str:
    """A plan message as recorded now, or a display excerpt of older, unquoted words."""
    return Desk.display_text(plan, width=160, quote=True) if plan and not quoted else plan


def provider_credit_notice(desk: Desk, event: dict) -> str:
    """The notice of a credit rest, including plan messages from earlier events."""
    plan = event.get("plan") or ""
    if "text" in event and (not plan or event.get("plan_quoted")):
        return event["text"]
    name, at = event["provider"], event["since"]
    others = [n for n in event.get("providers") or [] if n != name]
    also = f" (and {', '.join(others)}, on the same connection)" if others else ""
    message = ("provider message " + credit_plan_text(desk.redact(plan), quoted=event.get("plan_quoted", False))
               if plan else "credit balance too low")
    if plan:
        confirmation = "one of them has its plan upgraded" if others else "its plan is upgraded"
    else:
        confirmation = "one of them is topped up" if others else "it is topped up"
    return (f"provider {name}{also}: {message} at "
            f"{time.strftime('%H:%M', time.localtime(at))}; {'they rest' if others else 'it rests'} until you "
            f"say on the page that {confirmation}")


def rest_provider(desk: Desk, s: dict, name: str, kind: str, why: str, text: str = "", *, model: str = "",
                  plan: bool = False) -> float | None:
    """Rest an unusable provider. Credit and unknown models have no end time and are announced once here;
    a credit rest for a plan that cannot use the provider keeps a quoted excerpt of the adapter's plan_upgrade;
    usage limits use their reset time and a minute (at most REST_CAP), else cool_minutes, and callers announce
    those timed rests with provider_rest_news after saving the task's final state or the completed provider check."""
    from .rests import record, same_login, start_rest
    with desk.lock():
        why = desk.redact(why)  # under the lock that stores it, so a key saved meanwhile is taken out too
        st = desk.provider_state().get(name) or {}
        if st.get("credit_since"):
            return None  # neither another failure nor a coordinator's check can end a credit rest
        t = time.time()
        if kind == "model":
            if not st.get("model_since"):
                model = desk.redact(model or provider_entry(s, name)["model"])
                reason = model_text(model, kind=provider_entry(s, name)["kind"])
                start_rest(desk, name, "model", reason, model_since=t, model_unknown=model,
                           unreachable_since=0, unreachable_reason="")
                desk.event("provider_model", provider=name, since=t, model=model,
                           text=f"provider {name}: {reason}")
            return None
        if st.get("model_since") and kind != "credit":
            return None  # another failing run cannot put a time limit on this rest
        # Credit, a lost login and a rejected key belong to the connection: the desk's other entries on it
        # (rests.same_login) rest with this one, and one line names them all.
        states = desk.provider_state()
        if kind == "credit":
            reason = desk.redact(why)
            upgrade = credit_plan_text(reason) if plan else ""
            others = [n for n in same_login(desk, s, name) if not (states.get(n) or {}).get("credit_since")]
            for n in [name, *others]:
                start_rest(desk, n, "credit", f"provider message {upgrade}" if upgrade else reason,
                           credit_since=t, credit_plan=upgrade, credit_plan_quoted=bool(upgrade),
                           unreachable_since=0, unreachable_reason="")
            record(desk, name, credit_since=t, cool_until=0)
            event = {"provider": name, "since": t, **({"plan": upgrade, "plan_quoted": True} if upgrade else {}),
                     **({"providers": [name, *others]} if others else {})}
            desk.event("provider_credit", **event, text=provider_credit_notice(desk, event))
            return None
        if kind != "quota":
            until = t + 60 * KEY_REST_MINUTES
            others = [n for n in same_login(desk, s, name)
                      if not ((states.get(n) or {}).get("credit_since") or (states.get(n) or {}).get("model_since"))]
            for n in [name, *others]:
                start_rest(desk, n, kind, why, until=until)
            return until
        # A tiny request can succeed while real work still exceeds the limit. Keep this guard
        # for that next rest, including other tasks finishing into it, until it ends or is checked.
        blocked = st.get("quota_probe_ok", 0) > st.get("quota_probe_used", 0) or (
            st.get("quota_probe_blocked", False) and st.get("cool_until", 0) > t)
        desk.set_provider_state(name, quota_probe_blocked=blocked, quota_probe_used=t)
        try:
            reset = reset_time(text, t)
        except Exception as e:  # noqa: BLE001 - only a detail: the rest falls back to the fixed length
            desk.event("detail_unread", provider=name, what="reset time", error=str(e)[:300])
            reset = None
        if reset is not None:
            until = min(max(reset, t) + 60, t + REST_CAP)
            start_rest(desk, name, "reset", why, until=until, cool_since=t)
        else:
            minutes = s.get("cool_minutes", DEFAULT_COOL_MINUTES)
            until = t + 60 * minutes
            start_rest(desk, name, "fixed", why, until=until, minutes=minutes, cool_since=t)
        record(desk, name, cool_until=until, cool_since=t, cool_reset=reset or 0,
               quota_probe_blocked=blocked)
        return until


def login_rest(st: dict) -> bool:
    """A rest for a lost login or a rejected key (rest_provider), which the connection's other entries share."""
    return not st.get("credit_since") and rest_kind(st) in ("login", "key")


def adapter_login_hint(reason: str) -> str:
    """The remedy an adapter supplied in a lost-login diagnostic (unusable_reason)."""
    prefix = "not logged in; "
    return reason[len(prefix):] if reason.startswith(prefix) else ""


def clear_login_rests(desk: Desk, s: dict, name: str) -> None:
    """A good check of `name` ends the lost-login or rejected-key rest of the desk's other entries on its
    connection (rests.same_login)."""
    from .rests import end_rest, same_login
    states = desk.provider_state()
    for n in same_login(desk, s, name):
        if login_rest(states.get(n) or {}):
            end_rest(desk, n)


def provider_rest_news(desk: Desk, s: dict, name: str) -> None:
    """Tell the coordinator when a timed rest leaves tasks without a provider. Keep the reason on disk so
    another rest after the fixed interval or a server restart stays quiet until a run finishes."""
    with desk.lock():
        st = desk.provider_state().get(name, {})
        why = desk.redact(st.get("reason") or "")
        # credit and unknown-model rests are told once by rest_provider (provider_credit, provider_model)
        if st.get("credit_since") or st.get("model_since") or st.get("cool_until", 0) <= time.time() or not why \
                or st.get("rest_notice_reason") == why:
            return
        from .rests import same_login
        states = desk.provider_state()
        # the desk's other entries on its connection resting for the same reason (a lost login, a rejected key:
        # rest_provider) are told in this one line, and stay quiet after it
        group = [name, *(n for n in same_login(desk, s, name)
                         if desk.redact((states.get(n) or {}).get("reason") or "") == why
                         and (states.get(n) or {}).get("cool_until", 0) > time.time()
                         and (states.get(n) or {}).get("rest_notice_reason") != why)]
        tasks = desk.tasks()
        queued = [m for m in tasks if m["state"] == "queued"]
        if not queued:
            return
        looks = waiting_looks(desk, s, tasks)
        busy = busy_lanes(desk, tasks)
        waiting = []
        for m in queued:
            detail = waiting_detail(desk, s, m, busy, looks)
            if detail["waiting_code"] == "lanes" and any(
                    r["code"] == "providers" and any(p["values"]["provider"] in group and p["code"] == "rest"
                                                     for p in r["values"]["providers"])
                    for r in detail["waiting_values"]["reasons"]):
                waiting.append(m["id"])
        if not waiting:
            return
        until = st["cool_until"]
        how = rest_text(st)
        also = f" (and {', '.join(group[1:])}, on the same connection)" if group[1:] else ""
        reason = Desk.display_text(why, quote=True)
        line = (f"provider {name}{also}: resting until {time.strftime('%m-%d %H:%M', time.localtime(until))} (reason {reason})"
                + (f": {how}" if how else "") + " · waiting: " + ", ".join(waiting[:5])
                + (f" (+{len(waiting) - 5} more)" if len(waiting) > 5 else "")
                # a task still running on it returns to the queue later, and no second post names it
                + (f" · tasks still running on {' or '.join(group)} may join them: hansa status"
                   if any(m["state"] == "running" and m.get("provider") in group for m in tasks) else ""))
        desk.event("provider_rested", provider=name, reason=why, until=until, tasks=waiting, text=line,
                   **({"providers": group} if group[1:] else {}))
        for n in group:
            desk.set_provider_state(n, rest_notice_reason=why)


def credit_text(st: dict) -> str:
    """The principal alone ends a credit rest; the same words on the page and in the command views."""
    since, plan = st.get("credit_since"), st.get("credit_plan") or ""
    plan = credit_plan_text(plan, quoted=st.get("credit_plan_quoted", False))
    return ((f"rests until the principal says on the page that its plan is upgraded; provider message {plan} since " if plan else
             "rests until the principal says it is topped up on the page; credit balance too low since ")
            + time.strftime('%m-%d %H:%M', time.localtime(since))
            + ("; another desk found it" if st.get("shared_rest") else "")) if since else ""


# What the principal changes when a provider does not know its model, by the provider's kind: a Codex or Antigravity
# provider's model is in settings; a subscription has a login and no key; a compatible endpoint has a key that may be wrong.
MODEL_CHANGES = {"codex": "its model in settings", "antigravity": "its model in settings",
                 "subscription": "its model on the page (Settings, Providers)",
                 "compatible": "its model or key on the page (Settings, Providers)"}


def model_change_text(kind: str = "compatible") -> str:
    return MODEL_CHANGES.get(kind, MODEL_CHANGES["compatible"])


def model_text(model: str, *, kind: str = "compatible") -> str:
    """A model rest has no deadline; use the same remedy in checks and provider views. kind: the provider's."""
    return (f"the provider does not know model {model}; rests until a check answers or the principal changes "
            + model_change_text(kind))


def strip_trailing_v1(url: str) -> str:
    """Suggest a base URL by removing only the final API route, preserving query and fragment."""
    if not isinstance(url, str) or re.search(r"[\s\\\x00-\x1f\x7f]", url):
        return ""
    match = re.fullmatch(r"(https?://[^/?#]+(?:/[^?#]*)?)/v1(?:/messages)?/?([?#].*)?", url, re.I | re.ASCII)
    if not match:
        return ""
    try:
        parts = urlsplit(url)
        # urlsplit separates the authority but also accepts forbidden host characters.
        host = unquote(parts.hostname or "")
        if not host or re.search(r"[\s\x00-\x1f\x7f#%/<>?@\[\\\]\^|]", host):
            return ""
        parts.port  # raises ValueError for a malformed or out-of-range port
    except ValueError:
        return ""
    return match[1] + (match[2] or "")


def rest_text(st: dict) -> str:
    """Why a resting provider rests that long (its state, provider_state), or ''."""
    if st.get("rest_how") == "reset":
        return "the reset time its error gave, and a minute"
    if st.get("rest_how") == "fixed" and st.get("rest_minutes"):
        return f"no reset time in its error, so its rest of {st['rest_minutes']} minutes"
    return ""


def quota_probe_reason(st: dict, s: dict, at: float) -> str:
    """Why a timed rest cannot be checked automatically; empty means eligible, when work waits."""
    if st.get("credit_since") or st.get("rest_how") not in ("reset", "fixed", "shared"):
        return "this is not a usage-limit rest"
    if st.get("quota_probe_blocked"):
        return "a run hit the usage limit again after a successful automatic check"
    if st.get("rest_how") != "reset" and not st.get("cool_reset"):
        return "no reset time was recorded"
    if st.get("cool_until", 0) - at <= 60 * s.get("cool_minutes", DEFAULT_COOL_MINUTES):
        return "the rest ends within the next check interval"
    return ""


def quota_probe_text(st: dict, s: dict) -> str:
    if not st.get("credit_since") and st.get("cool_until", 0) <= time.time():
        return ""
    reason = quota_probe_reason(st, s, time.time())
    if reason:
        return f"hansa does not check this rest automatically: {reason}"
    return f"hansa checks it automatically every {s.get('cool_minutes', DEFAULT_COOL_MINUTES)} minutes while work waits"


def providers_waited_for(desk: Desk, s: dict, tasks: list) -> dict:
    """Queued tasks with no ready alternative, using their lanes and outage affinity."""
    waiting = {}
    ready = {p for p in s["providers"] if not provider_problem(desk, s, p)}
    for m in tasks:
        if m.get("state") != "queued" or after.pending(m, tasks):
            continue
        lanes = [m["lane"]] if m.get("lane") else s["lanes"]
        providers = {p for ln in lanes if ln in s["lanes"] and not work_lane_problem(s, ln,
                     verifying=m.get("kind") == "verify" and bool(m.get("lane")))
                     for p in task_providers(s, ln, m)}
        if not providers & ready:
            for p in providers:
                waiting[p] = waiting.get(p, 0) + 1
    return waiting


def attempt_used_try(attempt: dict) -> bool:
    """Whether one run used a try, including older usage-limit and network attempts without a count flag."""
    kind = attempt.get("kind")
    if kind == "limit":
        return bool(attempt.get("counted"))
    if kind == "network":
        return bool(attempt.get("counted", True))
    return kind not in ("killed", "credit", "login", "model", "conversation")


def tries_used(attempts: list) -> int:
    return sum(attempt_used_try(attempt) for attempt in attempts)


def task_providers(s: dict, lane: str, m: dict) -> list:
    """A dropped run waits for its own provider; other tasks keep their lane's provider order."""
    order = s["lanes"][lane].get("providers", [])
    last = (m.get("attempts") or [{}])[-1]
    return [last["provider"]] if last.get("kind") == "network" and last.get("provider") in order else order


def unreachable_text(st: dict) -> str:
    since = st.get("unreachable_since")
    if not since:
        return ""
    text = (f"unreachable since {time.strftime('%H:%M', time.localtime(since))} "
            f"({st.get('unreachable_reason', '')}); checked every {PROBE_MINUTES:g} minutes")
    check = st.get("check") or {}
    if check.get("at", 0) >= since:
        text += f"; last at {time.strftime('%H:%M', time.localtime(check['at']))}: {check['detail']}"
    return text


CODEX_ADAPTER = Path(__file__).resolve().parent.parent / "contrib" / "codex" / "bin" / "claude-or-codex"


def codex_login(p: dict) -> str:
    """The same login command in provider explanations and lost-login remedies."""
    return f"CODEX_HOME={shlex.quote(p['codex_home'])} {shlex.quote(p['codex_path'])} login"


def provider_login_remedy(p: dict) -> dict:
    """The exact command and account used by provider views and the page: an adapter kind's own sign-in (ADAPTERS)."""
    if adapter := adapter_of(p):
        return {"login": f"`{adapter['login'](p)}`"}
    # Start Claude Code as the worker does. On macOS, setting even the default config dir can use a different keychain entry.
    login = f"CLAUDE_CONFIG_DIR={shlex.quote(p['config_dir'])} claude" if p.get("config_dir") else "claude"
    remedy = {"login": f"`{login}`"}
    if account.LINUX and account.uid() != 0:  # a principal on a server usually works as root
        who = account.name_of(account.uid())
        as_root = f"env {login}" if p.get("config_dir") else login
        remedy.update(account=who, root=f"`runuser -u {who} -- {as_root}`")
    return remedy


def provider_login_problem(p: dict, name: str, reason: str) -> str:
    remedy = provider_login_remedy(p)
    how = remedy["login"]
    if "account" in remedy:
        how += f" as {remedy['account']} (from root: {remedy['root']})"
    return f"{reason}; log in with {how}, then `hansa ping {name}` brings it back"


def codex_problem(p: dict) -> str:
    """Installation checks belong here, not in the rules for saving provider settings."""
    for label, path in (("Codex adapter", CODEX_ADAPTER), ("Codex program", p["codex_path"])):
        if not os.path.isfile(path) or not os.access(path, os.X_OK):
            return f"{label} cannot be run: {path} (missing or not an executable file)"
    shim = CODEX_ADAPTER.parent.parent / "shim" / "hansa_codex_shim.py"
    if not shim.is_file():
        return f"Codex adapter is missing: {shim}"
    return ""


ANTIGRAVITY_ADAPTER = Path(__file__).resolve().parent.parent / "contrib" / "antigravity" / "bin" / "claude-or-agy"
ANTIGRAVITY_SYSTEMS = ("darwin",)  # the systems (sys.platform) the Antigravity adapter has been tried on
ANTIGRAVITY_MAC_ONLY = "Antigravity adapter has been tried on macOS only, and this machine is not a Mac"


def antigravity_login(p: dict) -> str:
    """agy's sign-in for this provider: agy opened with the workers' folder as its HOME, where it keeps its sign-in
    (it has no option for another place), quoted as codex_login quotes."""
    return f"HOME={shlex.quote(p['antigravity_home'])} {shlex.quote(p['antigravity_path'])}"


def antigravity_problem(p: dict) -> str:
    """As codex_problem, after the one thing that comes first: the adapter has been tried on macOS only."""
    if sys.platform not in ANTIGRAVITY_SYSTEMS:
        return ANTIGRAVITY_MAC_ONLY
    for label, path in (("Antigravity adapter", ANTIGRAVITY_ADAPTER), ("Antigravity program", p["antigravity_path"])):
        if not os.path.isfile(path) or not os.access(path, os.X_OK):
            return f"{label} cannot be run: {path} (missing or not an executable file)"
    shim = ANTIGRAVITY_ADAPTER.parent.parent / "shim" / "hansa_antigravity_shim.py"
    if not shim.is_file():
        return f"Antigravity adapter is missing: {shim}"
    return ""


def provider_program(p: dict, claude: str = "") -> str:
    """An adapter kind (ADAPTERS; Codex) always uses this installation's adapter, regardless of how serve was started."""
    adapter = adapter_of(p)
    return str(adapter["program"]()) if adapter else claude or claude_bin()


def adapter_of(p) -> dict | None:
    """The ADAPTERS entry of a provider entry's kind; None for a built-in or unknown kind, or not an entry."""
    kind = p.get("kind") if isinstance(p, dict) else None
    return ADAPTERS.get(kind) if isinstance(kind, str) else None


def worker_adapter(p: dict | None) -> dict | None:
    """The adapter a worker uses, including Codex's earlier compatible-provider setup."""
    return adapter_of(p) or (ADAPTERS["codex"] if p and old_codex_provider(p) else None)


def adapter_label(p: dict) -> str:
    """The adapter of the provider's kind (ADAPTERS) by name, as a sentence says it: "Codex adapter" for an entry that
    gives none, as every adapter run was once Codex's."""
    return (adapter_of(p) or {}).get("label") or "Codex adapter"


def adapter_problem(p: dict) -> str:
    """Why the adapter of the provider's kind (ADAPTERS) cannot run here; '' when it can, or for a built-in kind."""
    adapter = adapter_of(p)
    return adapter["problem"](p) if adapter else ""


def provider_problem(desk: Desk, s: dict, name: str) -> str:
    """Why this provider cannot take work right now; '' when it can."""
    p = provider_entry(s, name)
    if not p:
        return "not in settings"
    if "kind" not in p:  # a hand-edited file must still let ping and waiting reasons explain the problem
        return "no kind in settings"
    if problem := adapter_problem(p):
        return problem
    st = desk.provider_state().get(name, {})
    if st.get("credit_since"):
        return credit_text(st)
    if st.get("model_since"):
        return model_text(st["model_unknown"], kind=p["kind"])
    if p["kind"] == "compatible":
        if not p.get("base_url"):
            return "no endpoint address"
        if not desk.has_key(key_name(name, p)):
            return "no key"
    kind = rest_kind(st)
    resting = st.get("cool_until", 0) > time.time()
    reason = st.get("reason", "")
    if adapter_of(p) and (kind == "login" or (kind == "key" and resting)):
        # An earlier rest can carry old key wording; keep its deadline when the provider's kind changes.
        if kind == "key":
            reason = reason.replace("key rejected", "login rejected", 1)
        return provider_login_problem(p, name, reason)
    if resting:
        if kind == "key":
            return f"{reason}; saving a new key brings it back"
        if kind == "login":
            if p["kind"] == "compatible":
                if adapter_login_hint(reason):
                    return f"{reason}, then `hansa ping {name}` brings it back"
                return f"{reason}; saving a new key brings it back, or `hansa ping {name}` once it arrives"
            return provider_login_problem(p, name, reason)
        how = rest_text(st)
        return (f"resting until {time.strftime('%m-%d %H:%M', time.localtime(st['cool_until']))} ({st.get('reason', '')})"
                + (f": {how}" if how else ""))
    return unreachable_text(st)


def codex_read_policy(desk: Desk, *, check: bool = False) -> str:
    """HANSA_CODEX_READ_POLICY: what the Codex adapter keeps from a run, with its exception for ~/.codex/packages.
    check: the adapter builds a provider check's sandbox from check_denied."""
    # Preserve the saved entries for the package exception, even when a built-in denial names the same path.
    own = account_home()
    packages = os.path.join(own, ".codex", "packages")
    denied = worker_read_denials(desk, account_codex=False)
    # Keep another denial's identity when a link makes it equal the resolved .codex deny.
    aliases = [x for x in [*denied, *full_paths([desk.root])]
               if _above(x, packages) or _above(packages, x)]
    policy = {"home": own, "denied": [*desk.settings().get("workers_may_not_read", []), *aliases]}
    if check:
        policy["check_denied"] = denied  # the adapter builds the check's sandbox
    return json.dumps(policy)


def codex_env(p: dict) -> dict:
    """The Codex adapter's settings for one run on this provider, besides its read policy (codex_read_policy)."""
    env = {"HANSA_CODEX_RUN": "1", "HANSA_CODEX_BIN": p["codex_path"],
           "HANSA_CODEX_HOME": p["codex_home"], "HANSA_CODEX_SRT": srt_bin(),
           "HANSA_CODEX_WEB_SEARCH": p["web_search"],
           "HANSA_CODEX_DISABLE": " ".join(p["disabled_features"])}
    if p.get("ca_file"):
        env["HANSA_CODEX_CA_FILE"] = p["ca_file"]
    return env


def antigravity_read_policy(desk: Desk, *, check: bool = False) -> str:
    """HANSA_ANTIGRAVITY_READ_POLICY, in the shape the Antigravity shim reads: home, the account's home folder;
    denied, the principal's saved list of what workers may not read, full paths only (the shim refuses others);
    check_denied, for a provider check alone, the worker read denials (the adapter builds the check's sandbox)."""
    saved = desk.settings().get("workers_may_not_read", [])
    policy = {"home": account_home(),
              "denied": [x for x in saved if isinstance(x, str) and x.startswith("/")] if isinstance(saved, list) else []}
    if check:
        policy["check_denied"] = [str(x) for x in worker_read_denials(desk)]
    return json.dumps(policy)


def antigravity_env(p: dict) -> dict:
    """The Antigravity adapter's settings for one run on this provider, besides its read policy."""
    return {"HANSA_ANTIGRAVITY_RUN": "1", "HANSA_ANTIGRAVITY_BIN": p["antigravity_path"],
            "HANSA_ANTIGRAVITY_HOME": p["antigravity_home"], "HANSA_ANTIGRAVITY_SRT": srt_bin()}


# What hansa does for a provider of an adapter kind, whose program runs in place of `claude`, by kind: read here, in
# hansa/run_providers.py, for the run's program, environment and failures, and hansa/run_workers.py starts and goes on
# with its runs. Its keys are those of hansa/desk.py's ADAPTER_KINDS, which holds the kind's settings (its sign-in
# folder's field among them, home_field). An entry: "program", the adapter hansa starts in place of claude (a
# function, read at each start); "problem", its installation check ('' when it can run); "read_env", the variables of
# what the adapter keeps from a run, given before the rest (desk, check: for a provider check); "env", the kind's
# other variables for one run (the provider's entry); "login", the sign-in command a lost login's remedy names. Its
# runs get the Read rules of adapter runs (start) and not NO_SHARED_CHECKLIST_ENV; a missing claude holds no lane
# whose providers are all of adapter kinds (hansa/run.py's Dispatcher). A run of such a kind never goes on in an
# earlier conversation (continuation, restarted); its 401 or 403 is a lost sign-in, in a run and a provider check
# alike (unusable_reason's codex). MODEL_CHANGES needs an entry for each kind here. "label", the adapter's name in a
# sentence (adapter_label); "turn_unit", what its ceiling counts (total_time_note).
ADAPTERS = {
    "codex": {"program": lambda: CODEX_ADAPTER, "problem": lambda p: codex_problem(p),
              "read_env": lambda desk, check=False: {"HANSA_CODEX_READ_POLICY": codex_read_policy(desk, check=check)},
              "env": lambda p: codex_env(p), "login": lambda p: codex_login(p), "label": "Codex adapter",
              "turn_unit": "commands and file changes"},
    "antigravity": {"program": lambda: ANTIGRAVITY_ADAPTER, "problem": lambda p: antigravity_problem(p),
                    "read_env": lambda desk, check=False: {
                        "HANSA_ANTIGRAVITY_READ_POLICY": antigravity_read_policy(desk, check=check)},
                    "env": lambda p: antigravity_env(p), "login": lambda p: antigravity_login(p),
                    "label": "Antigravity adapter", "turn_unit": "tool steps"},
}


def provider_env(desk: Desk, name: str, p: dict, run: bool = True, *, check: bool = False) -> dict:
    """Environment for one run on this provider. Starts clean, so a
    worker never inherits keys that are not its own. A run (run=False only for the coordinator's own
    session) has Claude Code's auto memory off, so it starts with nothing an earlier run in its project
    folder remembered (isolated says so too). Codex checks also get the worker read denials for their sandbox."""
    env = {k: os.environ[k] for k in BASE_ENV if k in os.environ}
    env["TERM"] = "dumb"
    if run:
        env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
        env.update(NO_MODEL_SWITCH_ENV)  # with switchModelsOnFlag in isolated: a flagged run ends, on its own model
    # 8 tries, with waits that double: Claude Code rides out a network drop of a minute or two inside
    # the run (its retries continue the same conversation; with 3 it gave up after about 20 seconds and
    # the run's work was lost). The cost: a rejected key takes about a minute longer to fail.
    # check_provider, which must answer at once, sets 0.
    env["CLAUDE_CODE_MAX_RETRIES"] = "8"
    adapter = adapter_of(p)
    if adapter:
        env.update(adapter["read_env"](desk, check=check))
    elif old_codex_provider(p):
        env["HANSA_CODEX_READ_POLICY"] = codex_read_policy(desk, check=check)
    if p["kind"] == "subscription":
        if p.get("config_dir"):
            env["CLAUDE_CONFIG_DIR"] = p["config_dir"]
    else:
        home = config_home(desk, name, p)
        home.mkdir(parents=True, exist_ok=True)
        env["CLAUDE_CONFIG_DIR"] = str(home)
        if adapter:
            env.update(adapter["env"](p))
            return env
        env.update({
            "ANTHROPIC_BASE_URL": p["base_url"],
            "ANTHROPIC_AUTH_TOKEN": desk.read_key(key_name(name, p)),
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        })
        for v in MODEL_VARS:
            env[v] = p["model"]
    return env


def isolated(cwd, settings: dict | None = None) -> list:
    """What keeps a Claude Code run hansa starts to its checkout and hansa's own instructions: no settings,
    plugins, hooks or CLAUDE.md of the user it runs as, no MCP servers but those hansa gives it, and no
    CLAUDE.md or .claude/rules from the folders above the checkout (the desk's card, the coordinator's, among them,
    and the copy of it hansa notify on puts in a session's folder that holds the desk).
    `settings` go into the same --settings object (a worker's sandbox, say). Auto memory is off, and so is
    the switch to another model after the provider's safety check flags a request (switchModelsOnFlag): --settings
    comes before the repository's project and local settings, so a repository cannot turn either back on."""
    above = []
    for d in dict.fromkeys([*Path(cwd).parents, *Path(cwd).resolve().parents]):
        above += [str(d / "CLAUDE.md"), str(d / "CLAUDE.local.md"), str(d / ".claude" / "CLAUDE.md"),
                  str(d / ".claude" / "rules" / "**")]
    return ["--setting-sources", "project,local", "--strict-mcp-config",
            "--settings", json.dumps({"claudeMdExcludes": above, **(settings or {}),
                                     "autoMemoryEnabled": False, **NO_MODEL_SWITCH})]


def run_diagnostic(run: dict) -> str:
    """Read the adapter's failure diagnostic when supplied, otherwise the result.
    An empty diagnostic is used as given, as when a ceiling or stop leaves a report without a provider error."""
    diagnostic = run.get("error_diagnostic")
    if not isinstance(diagnostic, str):
        diagnostic = run.get("result")
    return diagnostic if isinstance(diagnostic, str) else ""


def safety_stopped(run) -> bool:
    """The one place that decides whether the provider's safety check stopped this run (see SAFETY_STOPS).
    Check the stop reason and read any notice from the adapter's diagnostic when supplied, otherwise from the
    result. Called at every end (resume, wrap_up, finish) before anything else reads the run's result."""
    if not isinstance(run, dict) or not run:
        return False  # no result at all (killed, crashed): not this case
    if run.get("stop_reason") in SAFETY_STOPS:
        return True
    if run.get("is_error") is not True:
        return False
    said = run_diagnostic(run)
    if SAFETY_NOTICE.match(said.strip()):
        return True
    return str(run.get("api_error_status")) == "400" and bool(SAFETY_400.match(said.strip()))


def run_output_hidden(desk: Desk, m: dict) -> bool:
    """A safety stop hides the run from readers as soon as the provider records it. The task record takes
    over when block moves the result aside, including for a blocked task that was later replaced."""
    if m.get("blocked") or m.get("state") == "blocked" or m.get("phase") == "blocking":
        return True
    try:
        result = read_json(desk.state_dir / "runs" / m["id"] / "run.json")
    except UnicodeDecodeError:  # a partial write can end inside a UTF-8 character as well as inside the JSON
        result = None
    if result is None and m.get("state") == "running":  # block may have moved it since the reader loaded m
        return bool(desk.meta(m["id"]).get("blocked"))
    return safety_stopped(result)


def model_error(text: str, status=None) -> tuple:
    """The HTTP status and whether the error identifies an unknown model. Keep in step with the Codex shim."""
    if status is None and (m := HTTP_STATUS.search(text)):
        status = int(m.group(1) or m.group(2))
    return status, status in (None, 400, 404) and bool(NO_MODEL.search(text))


def unusable_reason(run: dict, err: str, subscription: bool = False, *, codex: bool = False):
    """Why this provider cannot be used: ("credit" | "quota" | "key" | "login" | "model" | "", words).
    codex: the provider is of an adapter kind (ADAPTERS; the name is Codex's, the first). An adapter kind's 401/403
    and a subscription's expired OAuth token need a login rather than a new key."""
    status = run.get("api_error_status")
    text = f"{run_diagnostic(run)} {err}" if (run.get("is_error") or not run) else ""
    if subscription and LOST_LOGIN.search(text):  # before the 401: no key brings a subscription back
        return "login", "not logged in (Please run /login)"
    if status == 402 or CREDIT.search(text):
        if run.get("plan_upgrade") and isinstance(run["plan_upgrade"], str):  # an adapter's words: the plan, not credit
            return "credit", run["plan_upgrade"]
        return "credit", CREDIT_LOW
    if status in QUOTA_STATUS:
        return "quota", f"out of quota (HTTP {status})"
    if codex and (status in AUTH_STATUS or AUTH.search(text) or LOGIN.search(text)):
        return "login", "not logged in" + (f" (HTTP {status})" if status in AUTH_STATUS else "")
    if status in AUTH_STATUS:
        return "key", f"key rejected (HTTP {status})"
    m = QUOTA.search(text)
    if m:
        return "quota", f"out of quota ({m.group(0)})"
    m = AUTH.search(text)  # before LOGIN: "Invalid API key · Please run /login" is a key problem
    if m:
        return "key", f"key rejected ({m.group(0)})"
    if LOGIN.search(text):
        if not subscription and run.get("login_hint"):
            # Keep an adapter's remedy in the rest reason; provider_problem adds this provider's ping command.
            return "login", f"not logged in; {run['login_hint']}"
        return "login", "not logged in (Please run /login)"
    if model_error(text, status)[1]:
        return "model", "the provider does not know the model"
    return "", ""


def network_reason(run: dict, err: str) -> str:
    """How the connection to the provider, or the provider itself, failed when the run ended on that and not
    on the task: "the connection to the provider failed (ECONNRESET)", say. '' when it ended otherwise."""
    if not run.get("is_error"):
        return ""
    status = run.get("api_error_status")
    if status == OVERLOADED_STATUS:
        return f"the provider was overloaded (HTTP {status})"
    if isinstance(status, int) and 500 <= status <= 599:
        return f"the provider had a server error (HTTP {status})"
    m = NETWORK.search(run_diagnostic(run) or err)
    if not m:
        return ""
    found = next(x for x in m.groups() if x)
    if re.search(r"overloaded|529", found, re.I):
        return f"the provider was overloaded ({found})"
    if re.fullmatch(r"API Error: 5\d\d", found, re.I):
        return f"the provider had a server error ({found})"
    return f"the connection to the provider failed ({found})"


def disk_short(desk: Desk) -> str:
    """Why new work waits for disk space or memory; disk takes precedence if both hold."""
    from . import disk, memory
    low = disk.held(desk)
    if low:
        return disk.short_text(desk, low)
    return memory.short_text(desk) if memory.held(desk) else ""


def waiting_looks(desk: Desk, s: dict, tasks: list | None = None, server: dict | None = None) -> dict:
    """What waiting_reason reads once for all queued tasks in a status response."""
    from . import disk, memory
    server = server_state(desk) if server is None else server
    low = disk.held(desk)
    resource = None
    if low:
        fl = disk.floor(s)
        resource = {"code": "disk", "values": {"volumes": [
            {"mount": v.get("mount"), "free": disk.gb(v.get("free") or 0),
             "floor": disk.floor_text(disk.vol_floor(fl, v)), "again": disk.gb(disk.vol_bar(fl, v))} for v in low]}}
    elif memory.held(desk):
        rec = memory.record(desk)
        fl = memory.machine_floor(memory.floor(s), rec)
        resource = {"code": "memory", "values": {"available": disk.gb(rec["available"]),
                    "floor": disk.floor_text(fl), "again": disk.gb((fl + memory.MARGIN) * disk.GB)}}
    tasks = desk.tasks() if tasks is None else tasks
    return {"tasks": tasks, "paused": desk.paused(),
            "disk": disk.short_text(desk, low) if low else memory.short_text(desk) if resource else "",
            "resource": resource, "server": server, "held": sandbox_held(desk),
            "lane_wait": {occupied_lane(x): x for x in tasks if x.get("lane_wait_since")},
            "not_looking": not_looking(desk, server), "desks": desks_list_problem(),
            "problems": {p: provider_problem(desk, s, p) for ln in s["lanes"].values() for p in ln.get("providers", [])},
            "provider_state": desk.provider_state()}


# The codes waiting_detail gives (waiting_code), in the order it tries them; docs/desk.md's tables and the page's
# waitReasons hold these names, and a test ties them together.
WAITING_CODES = ("after", "paused", "desks_list", "disk", "memory", "no_work_lanes", "no_lanes", "slot", "ready",
                 "lanes")
# a lane's reason in a `lanes` code's reasons
WAITING_LANE_CODES = ("missing_lane", "after_lane", "merge_lane", "verify_lane", "start", "sandbox", "busy",
                      "providers")
# a provider's reason in a `providers` lane reason's providers
WAITING_PROVIDER_CODES = ("missing_provider", "no_endpoint", "no_key", "credit", "model", "rest", "unreachable",
                          "unknown")


def waiting_detail(desk: Desk, s: dict, m: dict, busy: set, looks: dict | None = None) -> dict:
    """The unchanged command sentence alongside codes and values for the page's dictionaries.
    Nested reasons carry their own English fallback, so newer codes remain readable by older pages.
    Every code is one of WAITING_CODES, WAITING_LANE_CODES or WAITING_PROVIDER_CODES (tests/test_docs.py checks)."""
    from .page_messages import describe, provider
    lk = looks or waiting_looks(desk, s)

    def reason(code, text, **values):
        if "why" in values:
            values["why_message"] = describe(values["why"])
        return {"code": code, "values": values, "text": text}

    def result(code, text, **values):
        return {"waiting": text, "waiting_code": code, "waiting_values": values}

    dependencies = after.pending(m, lk["tasks"])
    if dependencies:
        return result("after", after.waiting(m, dependencies), task=m["id"],
                      base=m["after_target"]["base"], dependencies=dependencies)
    if lk["paused"]:
        return result("paused", "dispatch is paused")
    if lk.get("desks"):
        return result("desks_list", lk["desks"])
    if lk["disk"]:
        resource = lk["resource"]
        return result(resource["code"], lk["disk"], **resource["values"])
    lanes = [m["lane"]] if m.get("lane") else sorted(n for n in s["lanes"] if not work_lane_problem(s, n))
    if not lanes:
        return (result("no_work_lanes", "no lanes that take work in settings") if s["lanes"] else
                result("no_lanes", "no lanes in settings"))
    why = []
    held = lk["held"]
    for ln in lanes:
        if ln not in s["lanes"]:
            why.append(reason("missing_lane", f"lane {ln} is not in settings", lane=ln))
            continue
        if not after.lane_matches(s, m, ln):
            target = m["after_target"]
            why.append(reason("after_lane", f"lane {ln} is not on the dependency repository and base "
                              f"{target['base']} ({target['repo']})", lane=ln, **target))
            continue
        problem = work_lane_problem(s, ln, verifying=m.get("kind") == "verify" and bool(m.get("lane")))
        if problem:
            why.append(reason("merge_lane" if s["lanes"][ln].get("merge_lane") else "verify_lane", problem, lane=ln))
            continue
        if "start" in held.get(ln, {}):  # held for the machine or the lane (start_hold)
            h = held[ln]["start"]
            why.append(reason("start", f"HELD: lane {ln} cannot run: {sandbox_held_text(h, short=True, lane=ln)}",
                              lane=ln, cause=h.get("cause") or "", why=(str(h.get("why") or "?").splitlines() or ["?"])[0]))
            continue
        if "work" in held.get(ln, {}):
            h = held[ln]["work"]
            why.append(reason("sandbox", f"HELD: lane {ln} cannot run, {sandbox_held_text(h)}",
                              lane=ln, kind=h.get("kind") or "run", why=h.get("why") or "?"))
            continue
        if ln in busy:
            waiter = (lk.get("lane_wait") or {}).get(ln)
            why.append(reason("busy", f"lane {ln} is busy" + (
                f": {waiter['id']}'s worker's process is not known to be gone (hansa could not look for it "
                f"for {LOOK_LIMIT // 60} minutes)" if waiter else ""), lane=ln))
            continue
        order = task_providers(s, ln, m)
        probs = {p: lk["problems"][p] for p in order}
        ready = [p for p, prob in probs.items() if not prob]
        if ready:
            running = slots_taken(lk["tasks"])
            if running >= s["concurrency"]:
                return result("slot", f"waits for a free slot ({running} of {s['concurrency']} running; hansa concurrency)",
                              running=running, concurrency=s["concurrency"])
            why_not = lk["not_looking"]
            text = (f"ready for lane {ln} on {ready[0]}, but {why_not}" if why_not else
                    f"ready for lane {ln} on {ready[0]}; starts when `hansa serve` next looks (within seconds)")
            return result("ready", text, lane=ln, provider=ready[0], server=lk["server"]["state"],
                          seconds=lk["server"].get("quiet"))
        providers = []
        for p, problem in probs.items():
            st = lk["provider_state"].get(p, {})
            code = ({"not in settings": "missing_provider",
                     "no endpoint address": "no_endpoint", "no key": "no_key"}.get(problem)
                    or ("credit" if st.get("credit_since") else "model" if st.get("model_since")
                        else "rest" if st.get("cool_until", 0) > time.time()
                        else "unreachable" if st.get("unreachable_since") else "unknown"))
            detail = reason(code, problem, provider=p, since=st.get("credit_since") or st.get("unreachable_since"),
                            until=st.get("cool_until"), minutes=st.get("rest_minutes") if code == "rest" else None,
                            how=st.get("rest_how") if code == "rest" else None, **({"model": st["model_unknown"], "kind": (provider_entry(s, p) or {}).get("kind", "")}
                                                        if code == "model" else {}),
                            **({"plan": st["credit_plan"]} if code == "credit" and st.get("credit_plan") else {}),
                            why=(st.get("unreachable_reason") if code == "unreachable" else st.get("reason")) or "")
            if code == "rest" and st.get("rest_kind") in ("login", "key"):
                detail["values"]["problem_message"] = provider(problem, st, p, entry=provider_entry(s, p))
            providers.append(detail)
        why.append(reason("providers", f"lane {ln} has no provider ready ({'; '.join(f'{p}: {x}' for p, x in probs.items())})",
                          lane=ln, providers=providers))
    return (result("lanes", "; ".join(r["text"] for r in why), reasons=why) if why else
            result("slot", "waiting for a free slot"))


def waiting_reason(desk: Desk, s: dict, m: dict, busy: set, looks: dict | None = None) -> str:
    """Why a queued task is not running yet, in one line, for the command views."""
    return waiting_detail(desk, s, m, busy, looks)["waiting"]


def key_stamp(desk: Desk, name: str) -> tuple:
    """Which key file is there now (saving a key always makes a new file); () if none."""
    try:
        st = desk.key_file(name).stat()
    except (OSError, ValueError):
        return ()
    return st.st_ino, st.st_mtime_ns


def provider_stamp(desk: Desk, name: str, p: dict | None) -> str:
    """The effective settings and key file used by a request, safe to keep in a task record."""
    data = (key_stamp(desk, key_name(name, p)), p)
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def provider_unchanged(desk: Desk, s: dict, name: str, stamp: str | None) -> bool:
    """Under the desk lock, tell if the result still applies. Older runs have no stamp."""
    return stamp is None or stamp == provider_stamp(desk, name, provider_entry(s, name))


CHECK_PROVIDER_TIMEOUT = 90


def check_provider(desk: Desk, name: str, timeout: int = CHECK_PROVIDER_TIMEOUT, claude: str = "", *, quota_probe: bool = False) -> dict:
    """Send one tiny request through a provider and record whether it answered, through `claude` when it is given
    (the program a recorded hansa serve start runs), else through this process's; Codex always uses its adapter.
    A good answer names any
    rest_ended (quota, login, model) or rest_kept (credit), separately from the model detail."""
    from .page_messages import TRAILING_V1_NOTE, annotate, provider
    s = desk.settings()
    p = provider_entry(s, name)
    if not p:
        return annotate({"ok": False, "detail": "not in settings"}, ("detail",))
    prob = provider_problem(desk, s, name)
    if prob in ("no key", "no endpoint address", "no kind in settings") or \
            adapter_problem(p):
        return annotate({"ok": False, "detail": prob}, ("detail",))
    tmp = desk.state_dir / "check"
    tmp.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    stamp = provider_stamp(desk, name, p)
    kind = plan = ""
    try:
        # no tools: a model behind a compatible endpoint often calls one before it answers, and one turn ends there
        argv = [provider_program(p, claude), "-p", "--output-format", "json", "--max-turns", "1", "--model", p["model"], "--tools", ""]
        argv += isolated(tmp)
        env = {**provider_env(desk, name, p, check=True), "CLAUDE_CODE_MAX_RETRIES": "0"}
        r = subprocess.run(argv, cwd=str(tmp), env=env, input="Reply with the single word OK.",
                           capture_output=True, text=True, timeout=timeout)
        run = json.loads(r.stdout) if r.stdout.strip().startswith("{") else {}
        ok = bool(run) and not run.get("is_error") and "ok" in (run.get("result") or "").lower()
        kind, why = ("", "") if ok else \
            unusable_reason(run, r.stderr, p["kind"] == "subscription", codex=bool(adapter_of(p)))
        if kind == "credit" and why != CREDIT_LOW:
            plan = why
        # the model answered with a tool call and the one turn ran out: it is reachable all the same, unless
        # hansa's own readings (an API error status, a usage limit, a refused key) found something first
        stopped = not ok and not kind and not run.get("api_error_status") and \
            (run.get("subtype"), run.get("stop_reason"), run.get("terminal_reason")) == \
            ("error_max_turns", "tool_use", "max_turns") and bool(run.get("modelUsage")) and not run.get("result")
        if ok or stopped:
            ok, detail = True, ", ".join(run.get("modelUsage") or {})
            detail += ": answered, but stopped at the turn limit" if stopped else ""
        elif plan:
            detail = "provider message " + credit_plan_text(desk.redact(plan))
        elif kind == "model":
            detail = model_text(p["model"], kind=p["kind"])
            if p.get("kind") == "compatible" and (suggested := strip_trailing_v1(p.get("base_url", ""))):
                detail += TRAILING_V1_NOTE + suggested
        else:
            said = re.search(r'"message"\s*:\s*"([^"]{1,120})"', f"{run_diagnostic(run)} {r.stderr}")
            # the answer is redacted before the cut, which could split a key
            detail = (why or desk.redact((run.get("result") or r.stderr or r.stdout or "no answer").strip())[:200]) + \
                (f": {said.group(1)}" if said and why else "")
    except subprocess.TimeoutExpired:
        ok, detail = False, f"no answer in {timeout}s"
    except RuntimeError as e:
        ok, detail = False, str(e)
    except Exception as e:  # noqa: BLE001
        ok, detail = False, desk.redact(str(e))[:200]  # redacted before the cut, which could split a key
    at, seconds = now(), round(time.time() - t0, 1)
    with desk.lock():  # keys and settings are saved under this lock too, so nothing lands in between
        # redacted here, not before: a key or push secret saved while the request ran is taken out too
        detail = desk.redact(detail)
        result = {"ok": ok, "detail": detail, "at": at, "seconds": seconds}
        s = desk.settings()
        if not provider_unchanged(desk, s, name, stamp):
            changed = "settings" if adapter_of(p) else "key or settings"
            return annotate({**result, "ok": False, "detail": f"the provider's {changed} changed while this check "
                                                            "ran, so it says nothing about them now; check again"},
                            ("detail",))
        st = desk.provider_state().get(name) or {}
        if ok:
            rested_for = rest_kind(st)
            if st.get("credit_since"):
                result["rest_kept"] = "credit"
            elif st.get("model_since"):
                result["rest_ended"] = "model"
            elif adapter_of(p) and rested_for == "login":
                result["rest_ended"] = "login"
            elif st.get("cool_until", 0) > time.time():
                if st.get("rest_kind", st.get("rest_how")) in ("fixed", "reset", "shared"):
                    result["rest_ended"] = "quota"
                elif rested_for == "login":
                    result["rest_ended"] = "login"
        # the provider's kind names where an unknown model is changed (an Antigravity reply says antigravity)
        result = annotate(result, ("detail",), kind=p.get("kind") or "")
        if adapter_of(p) and kind == "login":
            # The page gets the Status row's remedy; terminal output and the stored reason keep detail.
            result["detail_message"] = provider(provider_login_problem(p, name, detail),
                                                {"reason": detail, "rest_kind": "login"}, name, entry=p)
        desk.set_provider_state(name, check=result)
        if ok and not st.get("credit_since"):
            from .rests import end_rest, record
            probe_ok = time.time() if quota_probe else 0
            checked_rest = record(desk, name, checked=True, quota_probe_ok=probe_ok)
            end_rest(desk, name, model=True, quota_checked=checked_rest, unreachable_since=0, unreachable_reason="",
                     quota_probe_ok=probe_ok, quota_probe_blocked=False)
            clear_login_rests(desk, s, name)
        elif kind and not quota_probe:
            desk.set_provider_state(name, unreachable_since=0, unreachable_reason="")
            rest_provider(desk, s, name, kind, plan or detail, f"{run_diagnostic(run)}\n{r.stderr}", model=p["model"],
                          plan=bool(plan))
        desk.event("provider_checked", provider=name, ok=ok, detail=detail)
        if kind and not quota_probe:  # a failed automatic check changes nothing, so it tells nothing either
            provider_rest_news(desk, s, name)
    desk.ready_news()
    return result
