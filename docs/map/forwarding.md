# `hansa/web.py`

## Responsibility

The page server and its API. This card covers the front desk's `/d/<id>/` route, account desk summaries and the header desk menu. See [page](page.md) for the rest of the API and UI.

## Where to enter

- `hansa/web.py::_desk_request` selects the target and strips the prefix, keeping the query. `hansa/web.py::_forward_desk` sends the request. A prefixed shell goes to the target's `/`.
- `hansa/views.py::listed_desk_ids` derives IDs from resolved paths in the account's desk list. `hansa/views.py::desk_page` checks eligibility for listing and forwarding. `hansa/desk.py::Desk.read_web_token` reads the target's existing private key without writes.
- `hansa/cli.py::cmd_serve` records prefix support via `hansa/run.py::record_serve_code` after binding and saving the host and port. `hansa/views.py::supports_page_prefix` requires a matching server PID and integer `page_prefix_version` of at least 1.
- `hansa/ui.html::serverRoot` finds the front's root even on a prefixed page. `hansa/ui.html::loadDesks` asks that root's `/api/desks` on load, on menu open, every minute while visible and on return to the page. A failed refresh keeps the header and open menu as they were.
- `hansa/ui.html::renderDesks` shows the menu for an account list of two or more desks. `hansa/ui.html::deskRow` shows waits and reasons, marks the current desk and offers eligible destinations or the front's root. `hansa/ui.html::goToDesk` keeps the key in session storage for the destination path, out of the address.

## Request checks in order

1. Check request framing. POST then requires a valid bearer and `X-Hansa: 1`, followed by the account bearer and a loopback front bind. A non-loopback front returns `page_read_only`.
2. GET `/d/<id>` redirects to `/d/<id>/`, preserving the query. The shell is public. Other GETs under the prefix require the account bearer. Reject nested desk routes before looking up the ID.
3. Refuse the front's own ID (`self`) or an ID absent from the account's list (`no_such_desk`). Check target records. In order, check that the server is running (`not_running`), there is no port hold (`port_held`), the page address was recorded (`no_page`), the bind is loopback (`not_local`), prefix support was recorded (`old`), the account owns the desk and can read its valid private page key (`not_ours`), and the ID is unique (`same_id`). Unreadable target records also give `not_ours`.
4. Filter the forwarded headers. CR, LF or NUL in an allowed value closes the connection with 400 `invalid_forward_header`. For POST, cap the body at 1 MiB before sending `100 Continue` or reading the body. An incomplete body gives `invalid_length`. The front buffers POST bodies in memory, so settings forms and pause reasons can hit the cap.
5. Forward with the target's desk bearer, a local Host and the allowed headers. The front adds `Via` for outside requests. The target applies its own `settings_from_outside` and outside POST exceptions (see [page](page.md)).

## Data

Root GET `/api/desks` in `hansa/web.py::_get` uses `hansa/views.py::desks`. Account keys get rows without addresses, a list problem if any, and `here` (the front's ID if listed, otherwise null). Desk keys get `account: false` and an empty list, including when the request was forwarded with the target's key. The list is read-only.

## Dependencies

The front uses the account's desk list and each target's server and page records and private page key. The target receives its own key and serves the unprefixed route. The menu uses the front's API and the shared header controls in `hansa/ui.html::headerMenuButton`.

## Traps

- `hansa/web.py::_desk_forward_timeout` gives the exchange 30 seconds from connect through reply by default, with a 2-second connect timeout. Ping gets 95 seconds (90-second check), alert test 40 (30-second command plus 5 for cleanup), and push test 35 (30-second push). Alert tests run command and push in parallel.
- POST goes once and the front buffers its reply. `not_reached` covers a failed connection or send, or a missing, incomplete or invalid GET reply before streaming starts. `no_reply` covers an incomplete or invalid reply after POST may have changed something. An interrupted GET stream closes. A complete reply needs `X-Hansa-Serve: 1` and valid length framing (a 304 can omit the length). A marked 401 or 403 gives `key_refused`.
- `hansa/web.py::DESK_ROUTE_PROBLEMS` defines the coded replies. Refused public shell lookups all give the same plain 404. Coded API refusals use 404 for `no_such_desk`, 409 for the front's own ID or an ineligible target, 413 for `too_large`, and 502 for `not_reached`, `no_reply` and `key_refused`. The UI uses `hansa/ui.html::DESK_ROUTE_CODES`, `hansa/ui.html::deskRouteText` and `hansa/ui.html::serverMessagesZh`.

## Tests

- `tests/test_page.py::ForwardedDeskRequestTest` covers `/api/desks`, routing and check order, headers and outside rules, eligibility and keys, body limits, deadlines and reply handling.
- `tests/test_page.py::PageTest` covers menu rendering and navigation in both languages, phone width and translated route errors. Its `tests/test_page.py::PageTest.test_desk_chooser_polls_each_minute_while_visible_and_refreshes_on_return` and `tests/test_page.py::PageTest.test_desk_chooser_rejected_refresh_keeps_the_open_menu_and_header` cover refresh timing and request failures.

## Documentation

[Opening the page from outside](../desk.md#opening-the-page-from-outside-the-machine), [page settings](../desk.md#settings-on-the-web-page), [page internals](page.md), [desk summaries](views.md).
