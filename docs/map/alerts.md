# `hansa/alert.py`, `hansa/alert_bark.py`, `hansa/alert_chat.py`, `hansa/alert_http.py`, `hansa/alert_phone.py`, `hansa/alert_push.py`, `hansa/alert_services.py`, `hansa/aes.py`

## Responsibility

Telling the principal when something waits for them: which events and conditions call for an alert, gathering them into one batch, the wording in English or Chinese, and sending it to the principal's alert command and to each enabled push address. `hansa/alert_services.py` is the registry of push services, defined in `hansa/alert_phone.py` (ntfy, Gotify, PushDeer, ServerChan), `hansa/alert_chat.py` (chat bots and a JSON webhook) and `hansa/alert_bark.py` (Bark, with `hansa/aes.py` for its encryption); `hansa/alert_push.py` keeps the addresses and delivers to each on its own; `hansa/alert_http.py` sends every request from an isolated child process. Telling the coordinator is [notify](notify.md)'s; what a release asks is [release](release.md)'s.

## Where to enter

- `hansa/alert.py::from_event`: the alert an event calls for (`Desk.event` calls it).
- `hansa/alert.py::add` and `hansa/alert.py::send_due`: queuing, gathering and the send.
- `hansa/alert.py::run`: one run of the principal's alert command.
- `hansa/alert.py::start_thread`: the server's alert thread, with the stuck-server and unheard-session checks.
- `hansa/alert.py::KINDS` and `hansa/alert.py::URGENT`: the kinds of alert and which are urgent.
- `hansa/alert_services.py::SERVICES`: the push services; a new one is a definition here and its tests.
- `hansa/alert_push.py::apply` and `hansa/alert_push.py::send`: the page's edits to push addresses, and delivery.
- `hansa/alert_http.py::send`: the HTTPS request, its tries and its bounded result.

## Data

Under `.hansa/`: the queue of alerts, the last results, the recovery record, the coordinator-alert and review records, and the alert lock. Push addresses and their extra secrets live under `secrets/`, their metadata in the settings (`alert_push`).

## Dependencies

`alert` imports `desk` and the package at load, and `up`, `release`, `run`, `views`, `notify` and the push modules inside functions. `alert_push` imports `alert`, `alert_http`, `alert_services` and `desk` at load. `alert_http`, `alert_phone` and `aes` import nothing of hansa; `alert_http` also runs as a file under `python3 -I`, so secrets reach the child only on standard input. `cli`, `web`, `views` and the example import `alert` at load; `desk`, `release`, `notify`, `plugin` and `page_messages` inside functions.

## Traps

- No secret may reach a public result: the child prints indices, attempt counts and fixed fields only; masking is each service's.
- An alert holding a release's one-time code keeps no output of the command.
- Alert kinds are words the docs use; a test compares them. `hansa/alert.py` keeps its Chinese wording beside the English; each push service's Chinese names and hints are in its definition.
- Queued alerts that come close together go out in one run, and the runs are capped per hour; the principal's test (`hansa/alert.py::test`) goes out at once and uncapped.

## Documentation

[Alerts](../releases.md#alerts), [Push services](../push-services.md).
