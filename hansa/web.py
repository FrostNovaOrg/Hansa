"""The principal's web page: status, settings (including keys) and cost.

It only reads and writes the desk's files and never calls a model. It listens on
127.0.0.1; open it through an SSH tunnel with the address `hansa web` prints.
The page keeps the address's token in sessionStorage for its origin and tab,
and sends it explicitly in Authorization. Changes also need X-Hansa: 1.
The HTML shell is public; every API request requires the desk or account bearer token.
A request from outside this machine (from_outside: a proxy's) may only read, answer or stop releases,
and pause or resume while the principal's switch, settings_from_outside, is off. A page bound beyond
this machine's own address (hansa serve --host outside:ADDRESS) counts every request as from outside,
whatever its Host says, and changes nothing.
"""
from __future__ import annotations

import contextlib
import gzip
import hashlib
import hmac
import http.client
import http.server
import ipaddress
import json
import os
import re
import socket
import sys
import threading
import time
import urllib.parse
from pathlib import Path

from . import alert, coord_antigravity, cost, disk, gaps, goals, history, notes, notify, page_messages, pictures, price_catalog, release, run, up, views
from .desk import Desk, KeyScrubError, SettingsError, account_web_token, compact_settings, coordinator_adapter_kind, event_record, lane_warnings, public_settings, read_json, settings_saved_only_by
from .run import CHECK_PROVIDER_TIMEOUT, check_provider
from .run_providers import run_output_hidden
from .run_results import quiet_process_event

UI = Path(__file__).with_name("ui.html")


def _accepts_gzip(value: str) -> bool:
    encodings = {}
    for item in value.lower().split(","):
        coding, *params = item.strip().split(";")
        quality = next((p.split("=", 1)[1].strip() for p in params if p.strip().startswith("q=")), "1")
        try:
            encodings[coding.strip()] = 0 < float(quality) <= 1
        except ValueError:
            encodings[coding.strip()] = False
    return encodings.get("gzip", encodings.get("*", False))


def _last_lines(path, n: int, block: int = 65536) -> list:
    """The last n lines of a file, as read_text().splitlines()[-n:] gives them, read from its end: the log grows
    with the desk, and the page asks for its latest events every few seconds."""
    with open(path, "rb") as fh:
        at = fh.seek(0, os.SEEK_END)
        parts, following, breaks = [], b"", 0
        tail, extra = b"", False
        # All str.splitlines() boundaries in UTF-8; count CRLF once, at its LF.
        boundary = re.compile(rb"\n|\r(?!\n)|[\v\f\x1c-\x1e]|\xc2\x85|\xe2\x80[\xa8\xa9]")
        while at > 0:
            end = at
            at = max(0, at - block)
            fh.seek(at)
            data = fh.read(end - at)
            parts.append(data)
            # Two bytes from the next block complete a split Unicode boundary or CRLF.
            scan = data + following
            breaks += sum(m.start() < len(data) for m in boundary.finditer(scan))
            following = scan[:2]
            # Count an unterminated final line too, even if its last character is incomplete.
            if len(tail) < 3:
                tail = (data + tail)[-3:]
                extra = not any(m.end() == len(tail) for m in boundary.finditer(tail))
            # Keep a line before the last n so each retained line starts in the file.
            if breaks + extra > n:
                break
    data = b"".join(reversed(parts))
    if at:  # cut where a character may go on: the rest of it, in the line that is left out
        data = data[next((i for i in range(min(4, len(data))) if not 0x80 <= data[i] < 0xC0), 0):]
    return data.decode("utf-8", errors="surrogateescape").splitlines()[1 if at else 0:][-n:]


def _events(desk: Desk, n: int = 60, kind: str = "") -> list:
    """The latest n events, newest first; with kinds (comma-separated), the latest n of those kinds in
    the whole log."""
    if not desk.events_path.exists():
        return []
    kinds = {k for k in kind.split(",") if k}
    lines = desk.events_path.read_text(encoding="utf-8", errors="surrogateescape").splitlines() \
        if kinds else _last_lines(desk.events_path, n)
    out, hidden = [], {}
    for line in reversed(lines if kinds else lines[-n:]):
        e = event_record(line)
        if e is None:
            continue
        if not kinds or (isinstance(e, dict) and e.get("event") in kinds):
            quiet = quiet_process_event(e)
            if quiet is not e:  # a safety stop may be waiting for its first round or its log rewrite
                tid = str(e.get("task") or "")
                if tid not in hidden:
                    try:
                        hidden[tid] = run_output_hidden(desk, desk.meta(tid))
                    except (SystemExit, OSError, ValueError):
                        hidden[tid] = True
                if hidden[tid]:
                    e = quiet
            out.append(e)
            if len(out) >= n:
                break
    return out


# A Host the browser sends for this machine's own address, the SSH tunnel's: any port, any letter case
LOOPBACK_HOST = re.compile(r"(127\.0\.0\.1|localhost|\[::1\])(:[0-9]{1,5})?", re.IGNORECASE)
ORIGIN_ADDRESS = re.compile(r"https?://(localhost|[0-9.]+|\[[0-9a-f:.]*:[0-9a-f:.]*\])(?::[0-9]{1,5})?", re.IGNORECASE)
# Headers a proxy adds; and every X-Forwarded-* header
PROXY_HEADERS = ("forwarded", "x-real-ip", "via")
SETTINGS_LOCAL_ONLY = ("settings and keys change only from this machine's own address (127.0.0.1 or localhost, "
                       "through the SSH tunnel), and this request came from outside it (through a proxy, say); "
                       "to allow it, turn on \"Allow changing settings from outside this machine\" in Settings, "
                       "Lanes, General, on the page opened at this machine's own address")
# Keep this list while outside requests need the principal's switch: new POST actions stay closed by default.
OUTSIDE_OPEN_POSTS = ("/api/pause", "/api/resume", "/api/release/answer", "/api/release/stop")
OUTSIDE_LOCAL_ONLY = ('POST {path} was refused from outside this machine; to allow it, turn on '
                      '"Allow changing settings from outside this machine" in Settings, Lanes, General, '
                      "on the page opened at this machine's own address (through the SSH tunnel)")

# A page served beyond this machine's own address (hansa serve --host outside:ADDRESS) changes nothing
WIDE_READ_ONLY = ("this page only shows, as hansa serve serves it beyond this machine's own address; make changes "
                  "on the page at this machine's own address (127.0.0.1, through the SSH tunnel)")

FORWARD_REQUEST_HEADERS = frozenset(("accept", "accept-encoding", "accept-language", "if-none-match"))
FORWARD_POST_HEADERS = (FORWARD_REQUEST_HEADERS - {"if-none-match"}) | {"content-type"}
FORWARD_BODY_LIMIT = 1024 * 1024
FORWARD_REPLY_HEADERS = frozenset((
    "content-type", "content-encoding", "content-length", "vary", "etag", "cache-control",
    "x-content-type-options", "content-security-policy", "content-disposition", "referrer-policy", "x-hansa-serve",
))
DESK_ROUTE_PROBLEMS = {
    "self": "This is the front desk. Open its page at /.",
    "no_such_desk": "This desk is not on the account's list.",
    "not_running": "The target desk's server is not running.",
    "port_held": "The target desk's page port is held.",
    "no_page": "The target desk has no recorded page address.",
    "not_local": "The target desk's page is not served on loopback.",
    "old": "The target desk's server does not support page prefixes.",
    "not_ours": "The target desk's records or private page key could not be verified.",
    "same_id": "More than one listed path has this desk ID.",
    "too_large": "The request to the target desk exceeds 1 MiB.",
    "not_reached": "The target desk's page did not give a complete hansa response.",
    "no_reply": "The target desk may have made the change, but its page did not give a complete hansa response.",
    "key_refused": "The target desk's server refused its own page key.",
}


def _desk_forward_timeout(path: str, *, post: bool) -> float:
    if post:
        route = urllib.parse.urlparse("/" + path.lstrip("/")).path
        if route == "/api/check":
            return CHECK_PROVIDER_TIMEOUT + 5
        if route == "/api/prices/fetch":
            return 25
        if route in ("/api/alert/test", "/api/alert/push-test"):
            from .alert_services import SERVICES
            push = max(service.deadline_s for service in SERVICES.values())
            # The command and its push channels run in parallel.
            limit = max(alert.TIMEOUT + alert.COMMAND_STOP_WAIT, push) if route == "/api/alert/test" else push
            return limit + 5
    return 30


def _time_left(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return remaining


@contextlib.contextmanager
def _desk_deadline(sock, deadline: float):
    # Socket timeouts renew with each recv, even inside HTTPResponse's header parser.
    # Shutdown interrupts the parser and the body reader, including on a response with Connection: close.
    def expire():
        with contextlib.suppress(OSError):
            sock.shutdown(socket.SHUT_RDWR)

    timer = threading.Timer(_time_left(deadline), expire)
    timer.daemon = True
    timer.start()
    try:
        yield
    finally:
        timer.cancel()


def _read_desk_chunks(response, remaining: int, deadline: float):
    while remaining:
        chunk = response.read1(min(65536, remaining))
        _time_left(deadline)
        if not chunk:
            raise http.client.IncompleteRead(b"", remaining)
        remaining -= len(chunk)
        yield chunk


def loopback(host: str) -> bool:
    """Whether hansa serve's --host is this machine's own address only (127.0.0.1, ::1, localhost)."""
    import ipaddress
    if host.strip().lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip().strip("[]")).is_loopback
    except ValueError:
        return False


def from_outside(headers) -> bool:
    """Check for a single loopback Host and for proxy or browser headers that mark an outside request."""
    try:
        hosts = []
        for name, value in headers.items():
            name = str(name).lower()
            if name in PROXY_HEADERS or name.startswith("x-forwarded-"):
                return True
            if name == "host":
                hosts.append(value)
            elif name == "origin":
                origin = ORIGIN_ADDRESS.fullmatch(value.strip(" \t"))
                if not origin:
                    return True
                host = origin[1].strip("[]").lower()
                if host != "localhost" and not ipaddress.ip_address(host).is_loopback:
                    return True
            elif name == "sec-fetch-site" and value.strip(" \t").lower() == "cross-site":
                return True
        return not (len(hosts) == 1 and LOOPBACK_HOST.fullmatch(hosts[0].strip()))
    except Exception:
        return True


NOT_FROM_PAGE = settings_saved_only_by("coordinator")


def _settings_problems(problems: list) -> dict:
    return {"ok": False, "problems": problems,
            "problem_details": [getattr(p, "detail", {"code": "unknown", "values": {}}) for p in problems]}


def _save_settings(desk: Desk, body: dict) -> dict:
    from . import alert_push
    new = body.get("settings")
    rev = body.get("rev")
    changes = body.get("alert_push_changes", [])
    if not isinstance(new, dict):
        return _settings_problems(["settings must be an object"])
    if "rev" in body and not isinstance(rev, str):
        return _settings_problems(["settings revision must be text"])
    if not isinstance(changes, list):
        return _settings_problems(["push changes must be a list"])
    with desk.lock():
        on_disk = desk.settings()
        if rev is not None and rev != desk.settings_rev():
            return {"ok": False, "problems": ["the settings changed since this page loaded them (another tab or a command); "
                                              "press Reload, then make the change again"]}
        new = {**new, **{k: on_disk[k] for k in NOT_FROM_PAGE if k in on_disk}}
        new.setdefault("alert_push", on_disk["alert_push"])
        try:
            value, writes, removes = alert_push.prepare(desk, new, changes, by="page")
            new["alert_push"] = value
            old_ids = {e["id"] for e in alert_push.entries(on_disk)}
            removes += list(old_ids - {e["id"] for e in value})
        except ValueError as error:
            return _settings_problems([str(error)])
        problems = desk.save_settings(new, by="page", rev=rev, dry=True)
        if not problems:
            problems = alert_push.save(desk, new, writes, removes)
        if not problems:
            saved = desk.settings()
    if problems:
        return _settings_problems(problems)
    for name in saved["lanes"]:
        brief = desk.lanes_dir / name / "brief.md"
        brief.parent.mkdir(parents=True, exist_ok=True)
        brief.touch(exist_ok=True)
    warnings = lane_warnings(new)
    # A minutes box of the coordinator alert emptied on the page leaves its key out: say which default applies now
    emptied = _emptied_minutes(on_disk, new)
    reach = _coordinator_reach(desk, on_disk, saved)
    return {"ok": True, "problems": [], **({"lane_warnings": warnings} if warnings else {}),
            **({"coordinator_alert_defaults": emptied} if emptied else {}),
            **({"coordinator_reach": reach} if reach else {})}


def _antigravity_coordinator(settings: dict) -> bool:
    from .plugin import page_coordinator

    provider = page_coordinator(settings)["own"]
    return bool(coordinator_adapter_kind(provider)) and provider.get("kind") == "antigravity"


def _antigravity_busy_submit_mode(policy: dict) -> str:
    ui = policy.get("ui")
    mode = ui.get("busy_submit_mode") if isinstance(ui, dict) else None
    return mode if mode in coord_antigravity.BUSY_SUBMIT_MODES else "steer"


def _antigravity_status(desk: Desk) -> dict:
    live = notify.live_antigravity_status(desk)
    policy = coord_antigravity.load_policy(desk)
    aa = policy.get("auto_approve")
    aa = aa if isinstance(aa, dict) else {}
    mode = (live or {}).get("busy_submit_mode")
    if mode not in coord_antigravity.BUSY_SUBMIT_MODES:
        mode = _antigravity_busy_submit_mode(policy)
    return {"running": live is not None, "status": live or {}, "busy_submit_mode": mode, "auto_approve": {
        "enabled": bool(aa.get("enabled", True)), "backend": str(aa.get("backend", "agy_acp")),
        "two_stage": bool(aa.get("two_stage", True)),
    }}


def _coordinator_reach(desk: Desk, before: dict, s: dict) -> dict:
    """For the page's note after a save that changed the coordinator's or the helpers' settings, its provider's or the
    compaction thresholds. For Antigravity the page uses the session kind and whether the running host's provider
    entry changed model or effort. For Claude Code it uses plugin.reach and the state of the helper definitions."""
    from . import plugin
    from .cli import helpers_state
    try:
        changed_providers = s.get("providers") != before.get("providers")
        changed_settings = changed_providers or any(s.get(k) != before.get(k)
                                                    for k in ("coordinator", "helpers_model", "helpers_effort"))
        changed_limits = s.get("coordinator_compact") != before.get("coordinator_compact")
        if not changed_limits and not changed_settings:
            return {}
        st = plugin.status(desk)
        live = notify.live_antigravity_status(desk) if changed_providers else None
        recorded_ag = (st or {}).get("kind") == "antigravity"
        if live or recorded_ag or _antigravity_coordinator(s) or _antigravity_coordinator(before):
            reach = {"session": "antigravity"}
            provider = (live or {}).get("provider")
            if not provider and recorded_ag and st.get("running"):
                provider = st.get("provider")
            if isinstance(provider, str):
                old_entry, entry = before["providers"].get(provider), s["providers"].get(provider)
                if isinstance(old_entry, dict) and isinstance(entry, dict) and any(
                    (old_entry.get(key) or "") != (entry.get(key) or "") for key in ("model", "effort")
                ):
                    reach["provider_model_effort_changed"] = True
            return reach
        if not changed_settings and compact_settings(s)["working_at"] == compact_settings(before)["working_at"]:
            return {}
        r = plugin.reach(s, st)
        was = plugin.page_coordinator(before)
        moved = (r["provider"], r["page_model"]) != (was["provider"], was["model"])
        h = helpers_state(desk, s)
        return {"session": r["session"], "model": r["model"], "effort": r["effort"],
                "model_why": r.get("model_why", ""),
                "moved": moved,
                "helpers": h["state"], "why": h["why"]}
    except Exception:  # noqa: BLE001 - the page says what is true in every case
        return {}


def _emptied_minutes(before: dict, after: dict) -> dict:
    """The coordinator alert's minutes (desk.COORDINATOR_ALERT) set before and left out by this save, with the
    default each now takes: {key: minutes}."""
    from .desk import COORDINATOR_ALERT
    was, now_ = before.get("coordinator_alert"), after.get("coordinator_alert")
    if not isinstance(was, dict) or not isinstance(now_, dict):
        return {}
    return {k: v for k, v in COORDINATOR_ALERT.items() if k in was and k not in now_}


def _post_text(value, field: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be text")
    return value


def _push_test(desk: Desk, body: dict) -> dict:
    from . import alert_push
    id = _post_text(body.get("id"), "id")
    if not alert_push.ID.fullmatch(id):
        return {"ok": False, "why": "no_address", "last": None}
    why = alert_push.test(desk, id)
    return {"ok": why == "sent", "why": why, "last": alert_push.last_result(desk, id)}


def _top_up_provider(desk: Desk, name: str) -> dict:
    """Only the authenticated principal's page calls this; no coordinator command clears credit rests."""
    with desk.lock():
        if name not in desk.settings()["providers"]:
            return {"ok": False, "problems": ["no such provider"]}
        states = desk.provider_state()
        if (states.get(name) or {}).get("credit_since"):
            from .rests import end_rest, record, same_login
            record(desk, name, credit_since=0, credit_cleared=time.time())
            # the desk's other entries on the same connection rested with it (run.rest_provider): back with it
            others = [n for n in same_login(desk, desk.settings(), name) if (states.get(n) or {}).get("credit_since")]
            for n in [name, *others]:
                end_rest(desk, n, credit=True)
            desk.event("provider_topped_up", provider=name, by="page", **({"providers": [name, *others]} if others else {}))
    desk.ready_news()
    return {"ok": True}


def start_web(desk: Desk, host: str = "127.0.0.1", port: int = 8765):
    desk_bearer = ("Bearer " + desk.web_token()).encode()
    # Beyond this machine's own address a client names any Host it likes: every request there is from outside.
    everyone_outside = not loopback(host)

    def outside(headers) -> bool:
        return everyone_outside or from_outside(headers)

    class Page(http.server.BaseHTTPRequestHandler):
        server_version = "hansa"
        protocol_version = "HTTP/1.1"
        timeout = 30.0

        def setup(self):
            saved = self.timeout
            if not hasattr(self.request, "settimeout"):
                self.timeout = None
            try:
                super().setup()
            finally:
                self.timeout = saved

        def log_message(self, *args):
            pass

        def parse_request(self):
            return super().parse_request() and self._valid_framing()

        def handle_expect_100(self):
            # The base parser can send 100 Continue before parse_request returns.
            if not self._valid_framing():
                return False
            if self.command == "POST" and urllib.parse.urlparse(self.path).path.startswith("/d/"):
                return True  # let the desk route decide whether to invite the client to send its body
            return super().handle_expect_100()

        def _valid_framing(self):
            # Check before dispatch so unread bytes cannot become the next request on a kept connection.
            lengths = {value.strip(" \t") for value in self.headers.get_all("Content-Length", [])}
            encoded = "Transfer-Encoding" in self.headers
            if (self.headers.defects or (encoded and (lengths or self.command == "POST"))
                    or any(not re.fullmatch(r"[0-9]+", length) for length in lengths)
                    or len({length.lstrip("0") for length in lengths}) > 1):
                return self._refuse_length()
            if self.command in ("GET", "HEAD") and (encoded or any(length.lstrip("0") for length in lengths)):
                self.close_connection = True
                self._bad_request("unexpected_body", "body", "request body is not allowed")
                return False
            return True

        def _refuse_length(self):
            self.close_connection = True
            self._bad_request("invalid_length", "Content-Length", "body needs a nonnegative Content-Length")
            return False

        def _account_authed(self, bearer: bytes) -> bool:
            return account_bearer is not None and hmac.compare_digest(bearer, account_bearer)

        def _authed(self) -> bool:
            bearer = self.headers.get("Authorization", "").encode()
            desk_ok = hmac.compare_digest(bearer, desk_bearer)
            account_ok = self._account_authed(bearer)
            return desk_ok or account_ok

        def _get_forbidden(self):
            return self._send(403, b"Open the address that `hansa web` prints.", "text/plain; charset=utf-8")

        def _post_forbidden(self):
            self.close_connection = True  # the unread body cannot become the next HTTP/1.1 request
            return self._send(403, {"error": "forbidden"})

        def _page_read_only(self):
            return self._send(200, {"ok": False, "code": "page_read_only", "problems": [WIDE_READ_ONLY],
                                    "problem_details": [{"code": "page_read_only", "values": {}}]})

        def _content_length(self) -> str:
            return self.headers.get("Content-Length", "0").strip(" \t").lstrip("0") or "0"

        def _settings_refused(self) -> bool:
            """A request from outside this machine, while the principal's switch is off."""
            # Reading the saved switch leaves legacy settings on disk until a normal settings read or save.
            return outside(self.headers) and desk._saved_settings().get("settings_from_outside") is not True

        def _send(self, code: int, body, ctype: str = "application/json; charset=utf-8", *, conditional=False,
                  headers=None):
            self.answering = True
            data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
            # Weak validators cover either content coding. Only the public shell may be stored;
            # poll validators and their data live in page memory, with auth checked before _send.
            conditional = conditional and self.command == "GET" and code == 200
            tag = 'W/"' + hashlib.sha256(data).hexdigest() + '"' if conditional else None
            if tag and any(t.strip().removeprefix("W/") in ("*", tag[2:])
                           for t in self.headers.get("If-None-Match", "").split(",")):
                code = 304
            compressed = code != 304 and not headers and _accepts_gzip(self.headers.get("Accept-Encoding", ""))
            if compressed:
                data = gzip.compress(data, mtime=0)
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            if code != 304:
                self.send_header("Content-Length", str(len(data)))
            if compressed:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
            self.send_header("Cache-Control", "private, no-cache" if tag and ctype.startswith("text/html")
                             else "private, no-store" if headers else "no-store")
            if tag:
                self.send_header("ETag", tag)
            if getattr(self, "close_connection", False):
                self.send_header("Connection", "close")
            self.send_header("Referrer-Policy", "no-referrer")
            # On every answer of hansa serve's own: the page tells them by it from what a proxy in front answers
            # (a sign-in page, a redirect, a 401 or 403); a proxy may replace Server.
            self.send_header("X-Hansa-Serve", "1")
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if code != 304 and self.command != "HEAD":
                self.wfile.write(data)

        def _bad_request(self, code: str, field: str, problem: str):
            return self._send(400, {"ok": False, "code": code, "field": field, "problems": [problem]})

        def _failed(self, error):
            """An answer the page can show, for a failure of the server's own (a record it cannot read, say),
            where the request would otherwise end with its connection dropped and the page say only that it
            could not fetch. Not once an answer has begun: then the connection goes."""
            if getattr(self, "answering", False):
                raise error
            self.close_connection = True  # a POST's body may be unread
            path = urllib.parse.urlparse(self.path).path
            problem = f"hansa serve could not answer {path}"
            if self._authed():
                problem += f": {type(error).__name__}: {error}"
            problem = problem[:500]
            return self._send(500, {"ok": False, "error": problem, "problems": [problem]})

        def do_GET(self):
            self.answering = False  # one handler answers each request of a kept-alive connection in turn
            try:
                return self._get()
            except SettingsError as e:
                return self._settings_unavailable(e)
            except Exception as e:
                return self._failed(e)

        def _settings_unavailable(self, error):
            return self._send(503, {"ok": False, "code": "settings_unavailable", "problems": [str(error)]})

        def _desk_problem(self, status: int, code: str, *, public: bool = False):
            if public:
                return self._send(404, b"Desk page not found.", "text/plain; charset=utf-8")
            return self._send(status, {"ok": False, "code": code, "problems": [DESK_ROUTE_PROBLEMS[code]]})

        def _desk_request(self, url):
            post = self.command == "POST"
            close_connection = getattr(self, "close_connection", False)
            if post:
                self.close_connection = True
                if not self._account_authed(self.headers.get("Authorization", "").encode()):
                    return self._post_forbidden()
                if everyone_outside:
                    return self._page_read_only()
            desk_id, slash, rest = url.path[len("/d/"):].partition("/")
            if not post and desk_id and not slash:
                location = urllib.parse.urlunsplit(("", "", url.path + "/", url.query, ""))
                return self._send(302, b"", "text/plain; charset=utf-8", headers={"Location": location})
            public = not post and not rest
            if not public:
                if not post and not self._account_authed(self.headers.get("Authorization", "").encode()):
                    return self._get_forbidden()
                if rest.lstrip("/").startswith("d/"):
                    return self._send(404, {"error": "not found"})
            if desk_id == views._desk_id(desk.root):
                return self._desk_problem(409, "self", public=public)
            roots = [root for root, listed_id in views.listed_desk_ids() if listed_id == desk_id]
            if not roots:
                return self._desk_problem(404, "no_such_desk", public=public)
            try:
                target = Desk(roots[0])
                page = views.desk_page(target, same_id=len(roots) > 1)
            except (OSError, ValueError, RuntimeError, AttributeError, TypeError):
                return self._desk_problem(409, "not_ours", public=public)
            if page.problem:
                return self._desk_problem(409, page.problem, public=public)
            permitted = FORWARD_POST_HEADERS if post else FORWARD_REQUEST_HEADERS
            headers = [(name, value) for name, value in self.headers.items() if name.lower() in permitted]
            for name, value in headers:
                if any(char in value for char in "\r\n\0"):
                    self.close_connection = True
                    return self._bad_request("invalid_forward_header", name,
                                             "forwarded header values cannot contain CR, LF or NUL")
            path = urllib.parse.urlunsplit(("", "", "/" + rest, url.query, ""))
            body = None
            if post:
                size = self._content_length()
                if len(size) > len(str(FORWARD_BODY_LIMIT)) or int(size) > FORWARD_BODY_LIMIT:
                    return self._desk_problem(413, "too_large")
                length = int(size)
                if self.request_version >= "HTTP/1.1" and self.headers.get("Expect", "").lower() == "100-continue":
                    super().handle_expect_100()
                body = self.rfile.read(length)
                if len(body) != length:
                    return self._refuse_length()
                self.close_connection = close_connection
            return self._forward_desk(page, path, body, headers)

        def _forward_desk(self, page, path: str, body: bytes | None, headers: list[tuple[str, str]]):
            host = f"[{page.host}]" if ":" in page.host else page.host
            authority = f"{host}:{page.port}"
            if not LOOPBACK_HOST.fullmatch(authority):
                # Some loopback bind addresses have no spelling from_outside accepts as a local Host.
                authority = f"localhost:{page.port}"
            post = body is not None
            failure = "not_reached"
            timeout = _desk_forward_timeout(path, post=post)
            deadline = time.monotonic() + timeout
            try:
                with contextlib.closing(http.client.HTTPConnection(page.host, page.port, timeout=2)) as conn:
                    conn.connect()
                    with _desk_deadline(conn.sock, deadline):
                        conn.sock.settimeout(None)  # the watchdog now bounds the whole exchange
                        conn.putrequest(self.command, path, skip_host=True, skip_accept_encoding=True)
                        conn.putheader("Host", authority)
                        conn.putheader("Authorization", "Bearer " + page.token)
                        for name, value in headers:
                            conn.putheader(name, value)
                        if outside(self.headers):
                            conn.putheader("Via", "1.1 hansa")
                        _time_left(deadline)
                        if post:
                            conn.putheader("X-Hansa", "1")
                            conn.putheader("Content-Length", str(len(body)))
                            conn.endheaders(body)
                            failure = "no_reply"
                        else:
                            conn.endheaders()
                        with conn.getresponse() as response:
                            _time_left(deadline)
                            return self._copy_desk_reply(response, deadline, failure, post=post)
            except (OSError, ValueError, http.client.HTTPException):
                if self.answering:
                    # Once headers and part of the body have been sent, closing signals an incomplete reply.
                    self.close_connection = True
                    return
                return self._desk_problem(502, failure)

        def _copy_desk_reply(self, response, deadline: float, failure: str, *, post: bool):
            if response.getheader("X-Hansa-Serve") != "1":
                return self._desk_problem(502, failure)
            if response.status in (401, 403):
                return self._desk_problem(502, "key_refused")
            length = response.getheader("Content-Length")
            if (response.getheader("Transfer-Encoding") is not None
                    or (length is not None and not re.fullmatch(r"[0-9]+", length))
                    or (length is None and response.status != 304)):
                return self._desk_problem(502, failure)
            remaining = 0 if response.status == 304 else int(length)
            chunks = _read_desk_chunks(response, remaining, deadline)
            # Keep a POST reply in memory so a cut-short answer can still report an uncertain change.
            first = b"".join(chunks) if post else next(chunks, b"")
            self.answering = True
            self.send_response_only(response.status)
            for name, value in response.getheaders():
                if name.lower() in FORWARD_REPLY_HEADERS:
                    self.send_header(name, value)
            self.end_headers()
            if first:
                self.wfile.write(first)
            for chunk in chunks:
                self.wfile.write(chunk)

        def _get(self):
            url = urllib.parse.urlparse(self.path)
            if url.path == "/":
                return self._send(200, UI.read_bytes(), "text/html; charset=utf-8", conditional=True)
            if url.path.startswith("/d/"):
                return self._desk_request(urllib.parse.urlsplit(self.path))
            if not self._authed():
                return self._get_forbidden()
            q = urllib.parse.parse_qs(url.query, keep_blank_values=True)
            if url.path == "/api/gaps":
                return self._send(200, gaps.page_list(desk))
            if url.path == "/api/notes":
                return self._send(200, notes.page_list(desk, q.get("archived", ["0"])[0] == "1"))
            if url.path == "/api/note":
                try:
                    return self._send(200, notes.page_note(desk, q.get("name", [""])[0], q.get("id", [""])[0]))
                except (OSError, ValueError):
                    return self._send(404, {"error": "note unavailable"})
            if url.path == "/api/status":
                status = views.status(desk)
                status["antigravity_coordinator"] = notify.live_antigravity_status(desk) is not None
                status["next_coordinator_kind"] = up.desk_coordinator_kind(desk)
                return self._send(200, status, conditional=True)
            if url.path == "/api/antigravity-status":
                return self._send(200, _antigravity_status(desk))
            if url.path == "/api/desks":
                if not self._account_authed(self.headers.get("Authorization", "").encode()):
                    return self._send(200, {"account": False, "desks": []}, conditional=True)
                summary = views.desks()
                here = None
                if not summary["problem"]:
                    own_id = views._desk_id(desk.root)
                    here = next((listed_id for _, listed_id in views.listed_desk_ids() if listed_id == own_id), None)
                rows = [{key: value for key, value in row.items() if key != "address"} for row in summary["desks"]]
                return self._send(200, {"account": True, "here": here, "desks": rows,
                                        "problem": summary["problem"]}, conditional=True)
            if url.path == "/api/goals":
                return self._send(200, goals.page_list(desk), conditional=True)
            if url.path == "/api/history":
                try:
                    last = int(q.get("last", ["50"])[0])
                except ValueError:
                    last = 0
                if last < 1:
                    return self._bad_request("invalid_query", "last", "last must be at least 1")
                kind, name = q.get("kind", [""])[0], q.get("name", [""])[0]
                if kind not in ("", "lane", "provider") or bool(kind) != bool(name):
                    return self._bad_request("invalid_query", "kind", "use lane or provider with a name, or neither")
                return self._send(200, history.read(desk, kind, name, last), conditional=True)
            if url.path == "/api/timeline":
                return self._send(200, views.timeline(desk))
            if url.path == "/api/todos":
                try:
                    page = int(q.get("page", ["1"])[0])
                except ValueError:
                    return self._bad_request("invalid_query", "page", "page must be a whole number")
                state = q.get("state", [""])[0]
                if state not in ("", "open", "closed"):
                    return self._bad_request("invalid_query", "state", "state must be open or closed")
                return self._send(200, views.todo_list(desk, page=page, state=state))
            if url.path == "/api/tasks":
                try:
                    page = int(q.get("page", ["1"])[0])
                except ValueError:
                    return self._bad_request("invalid_query", "page", "page must be a whole number")
                period = q.get("days", ["all"])[0]
                if period not in ("1", "7", "30", "90", "all"):
                    return self._bad_request("invalid_query", "days", "days must be 1, 7, 30, 90 or all")
                return self._send(200, views.task_list(desk, page=page, days=None if period == "all" else int(period),
                    **{k: q.get(k, [""])[0] for k in ("state", "lane", "words")}))
            if url.path == "/api/settings":
                # with the free space of the desk's volume, shown beside the floor (hansa/disk.py)
                # and whether this request came from outside this machine, where the page cannot save them
                # and whether hansa serve runs older code than is installed (run.serve_code): what to do about it
                stale = run.serve_code(desk, run.server_state(desk))
                mode = _antigravity_busy_submit_mode(coord_antigravity.load_policy(desk))
                return self._send(200, {**public_settings(desk), "disk_free": disk.desk_free(desk)[0],
                                        "from_outside": outside(self.headers), "read_only": everyone_outside,
                                        "serve_code": stale, "antigravity_ui": {"busy_submit_mode": mode},
                                        **({"serve_code_message": page_messages.describe(stale)} if stale else {})})
            if url.path == "/api/cost/calendar":
                return self._send(200, cost.calendar(desk))
            if url.path == "/api/cost":
                try:
                    period = q.get("days", ["7"])[0]
                    days = None if period == "all" else max(1, min(90, int(period)))
                except ValueError:
                    return self._bad_request("invalid_query", "days", "days must be a whole number or all")
                rep = cost.report(desk, days)
                if q.get("rows", ["0"])[0] != "1":
                    rep.pop("rows")
                return self._send(200, rep)
            if url.path == "/api/events":
                try:
                    n = max(1, min(200, int(q.get("n", ["60"])[0])))
                except ValueError:  # not a number: the default
                    n = 60
                return self._send(200, _events(desk, n, q.get("event", [""])[0]), conditional=True)
            if url.path == "/api/task":
                tid = q.get("id", [""])[0]
                if not re.fullmatch(r"t\d+", tid) or not (desk.tasks_dir / tid / "meta.json").is_file():
                    return self._send(404, {"error": "no such task"})
                return self._send(200, views.task_page(desk, tid))
            if url.path == "/api/picture":  # one kept picture of one task (hansa/pictures.py), by its number only
                return self._picture(q.get("task", [""])[0], q.get("n", [""])[0])
            return self._send(404, {"error": "not found"})

        def _picture(self, tid: str, n: str):
            """The bytes of picture n (from 0) of the task's record, as the page shows them; a picture opened by
            itself may do nothing (no script, no sniffing, a sandbox), and no shared cache keeps it. The name sent is
            the kept one, from the record. Anything else, including a file that no longer is what the record says,
            is the same not-found answer."""
            found = (pictures.kept_bytes(desk, tid, int(n)) if re.fullmatch(r"t[0-9]{1,9}", tid)
                     and re.fullmatch(r"[0-9]{1,4}", n) and (desk.tasks_dir / tid / "meta.json").is_file() else None)
            if not found:
                return self._send(404, {"error": "no such picture"})
            data, kind, name = found
            return self._send(200, data, pictures.MIME[kind], headers={
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'; sandbox",
                "Content-Disposition": f'inline; filename="{name}"'})

        def do_POST(self):
            self.answering = False
            if not self._authed() or self.headers.get("X-Hansa") != "1":
                return self._post_forbidden()
            try:
                path = urllib.parse.urlparse(self.path).path
                if path.startswith("/d/"):
                    return self._desk_request(urllib.parse.urlsplit(self.path))
                try:
                    size_str = self._content_length()
                    if len(size_str) > len(str(sys.maxsize)):
                        return self._refuse_length()
                    length = int(size_str)
                    if length > sys.maxsize:
                        return self._refuse_length()
                    if length > FORWARD_BODY_LIMIT:
                        self.close_connection = True
                        return self._send(413, {"ok": False, "code": "too_large", "problems": ["request body too large"]})
                    if length > 0:
                        data = self.rfile.read(length)
                        if len(data) != length:
                            return self._refuse_length()
                    else:
                        data = b"{}"
                except (OverflowError, ValueError):
                    return self._refuse_length()
                try:
                    body = json.loads(data)
                except ValueError:
                    return self._bad_request("invalid_json", "body", "body must be valid JSON")
                if not isinstance(body, dict):
                    return self._bad_request("invalid_type", "body", "body must be a JSON object")
                if everyone_outside:  # the key and the page's answers travel unencrypted there: it only shows
                    return self._page_read_only()
                if path not in OUTSIDE_OPEN_POSTS and self._settings_refused():
                    settings = path in ("/api/settings", "/api/key", "/api/antigravity-ui")
                    code = "settings_local_only" if settings else "outside_local_only"
                    problem = SETTINGS_LOCAL_ONLY if settings else OUTSIDE_LOCAL_ONLY.format(path=path)
                    return self._send(200, {"ok": False, "code": code, "problems": [problem],
                                            "problem_details": [{"code": code, "values": {}}]})
                if path == "/api/settings":
                    return self._send(200, _save_settings(desk, body))
                if path == "/api/antigravity-ui":
                    mode = body.get("busy_submit_mode")
                    if not isinstance(mode, str) or mode not in coord_antigravity.BUSY_SUBMIT_MODES:
                        return self._bad_request("invalid_value", "busy_submit_mode", "busy_submit_mode must be steer or queue")
                    problems = coord_antigravity.save_ui_busy_submit_mode(desk, mode)
                    return self._send(200, {"ok": False, "problems": problems} if problems else
                                      {"ok": True, "busy_submit_mode": mode})
                if path == "/api/prices/fetch":
                    targets = body.get("targets")
                    if "targets" in body and (
                        not isinstance(targets, list) or len(targets) > price_catalog.MAX_TARGETS
                        or any(not isinstance(t, dict) or not isinstance(t.get("model"), str)
                               or any(not isinstance(t.get(k, ""), str) for k in ("kind", "base_url"))
                               for t in targets)
                    ):
                        return self._bad_request("invalid_type", "targets",
                                                 "targets must be a list of up to 200 objects with a model string"
                                                 " and optional kind and base_url strings")
                    return self._send(200, price_catalog.fetch_desk_prices(desk, targets))
                if path == "/api/key":
                    provider = _post_text(body["provider"], "provider")
                    desk.write_key(provider, _post_text(body.get("key", ""), "key"), by="page")
                    return self._send(200, {"ok": True})
                if path == "/api/provider/top-up":
                    return self._send(200, _top_up_provider(desk, _post_text(body["provider"], "provider")))
                if path == "/api/pause":
                    reason = _post_text(body.get("reason", ""), "reason")
                    desk.pause(reason or "paused on the page", by="page")
                    return self._send(200, {"ok": True})
                if path == "/api/resume":
                    desk.resume(by="page")
                    return self._send(200, {"ok": True})
                if path == "/api/check":
                    return self._send(200, check_provider(desk, _post_text(body["provider"], "provider")))
                if path in ("/api/release/answer", "/api/release/stop"):
                    rid = body["id"]
                    if type(rid) not in (int, str):
                        raise ValueError("id must be a whole number")
                    rid = int(rid)
                    reason = _post_text(body.get("reason", ""), "reason")
                    if path == "/api/release/stop":
                        return self._send(200, release.stop_release(desk, rid, reason, by="page"))
                    yes = body.get("yes", False)
                    if not isinstance(yes, bool):
                        raise ValueError("yes must be true or false")
                    commit = _post_text(body.get("commit", ""), "commit")
                    command = _post_text(body.get("command", ""), "command")
                    return self._send(200, release.answer(desk, rid, yes, reason, commit, command, by="page"))
                if path == "/api/todos/close":  # the principal's answer to an open to-do, which closes it
                    n, answer = body.get("id"), body.get("answer")
                    if type(n) is not int:  # a bool is not a to-do's number
                        return self._bad_request("invalid_type", "id", "id must be a whole number")
                    if not isinstance(answer, str):
                        return self._bad_request("invalid_type", "answer", "answer must be text")
                    return self._send(200, {"ok": True, "ask": desk.answer_ask_from_page(n, answer)})
                if path == "/api/alert/test":  # the principal's test of the alert command; no command sends one
                    return self._send(200, alert.test(desk))
                if path == "/api/alert/push-test":
                    return self._send(200, _push_test(desk, body))
                if path == "/api/alert/push-preview":
                    from .alert_services import preview
                    return self._send(200, preview(body.get("address"), body.get("service", "recognize")))
                return self._send(404, {"error": "not found"})
            except SettingsError as e:
                return self._settings_unavailable(e)
            except KeyScrubError as e:
                return self._send(400, {"ok": False, "saved": True, "problems": [str(e)]})
            except (KeyError, ValueError, TypeError) as e:
                return self._send(400, {"ok": False, "problems": [str(e)]})
            except Exception as e:
                return self._failed(e)

    httpd = http.server.ThreadingHTTPServer((host, port), Page)
    token = account_web_token()  # only once, after binding succeeds even when serve tries several ports
    account_bearer = ("Bearer " + token).encode() if token else None
    threading.Thread(target=httpd.serve_forever, daemon=True, name="hansa-web").start()
    return httpd
