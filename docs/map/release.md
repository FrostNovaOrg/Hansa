# `hansa/release.py`, `hansa/changelog.py`

## Responsibility

How a lane's base branch goes out: the request (`hansa release`), what would go out and the scan of it for the principal's forbidden words and mailboxes, the principal's answer on the page or by a one-time code, the start of the target's command outside the sandbox, its end, a stop, the CI watch after it, and automatic releases after a merge. `hansa/changelog.py` collects the workers' changelog lines for the changes a target has not yet sent out. The alert that asks the principal is [alerts](alerts.md)'; the server round that calls this is [run](run.md)'s; a lane's targets are set through [cli](cli.md) and checked in [desk](desk.md).

## Where to enter

- `hansa/release.py::ask`: record a request, with what goes out and its scan.
- `hansa/release.py::answer` and `hansa/release.py::answer_by_code`: the principal's yes or no, on the page or through the coordinator.
- `hansa/release.py::stale`: why a request no longer matches what the principal saw.
- `hansa/release.py::tick`: the server's round for releases; `hansa/release.py::start` and `hansa/release.py::finish` around a target's command.
- `hansa/release.py::forbidden_in` and `hansa/release.py::PatternScan`: the forbidden-word scan, also used at a merge and a task title.
- `hansa/release.py::after_merge_gate`: whether an automatic target goes out now.
- `hansa/release.py::watch_open`: the CI watch after a release.
- `hansa/changelog.py::lines`: the changelog lines of a release's range.

## Data

`.hansa/releases.json` (every request, its answer and its end; no agent may edit it), each release's output under `.hansa/releases/`, the release checkouts, and the codes' keys (only an HMAC of a code is kept).

## Dependencies

It imports `run`, `desk`, `outside` and `states` at load, so `run` imports `release` inside functions only. It reaches `alert`, `page_messages`, `disk` and `memory` inside functions. `views`, `cli`, `cost`, `goals`, `menu`, `web` and `changelog` import it at load, so it cannot import any of them at load; `run`, `desk`, `alert`, `disk`, `notify` and `plugin` import it inside functions.

## Traps

- A yes stands only while the base branch, the command line and the outside files are what the principal saw; any new input to a release must join that comparison (`stale`), or a changed release goes out on an old yes.
- A release runs outside the sandbox; its `release_files` changes need a verification, and the rules for them are on [the releases page](../releases.md#files-a-release-runs-outside-the-sandbox).
- One release or merge holds a repository at a time (`holds_repo`, `merging_on`); keep a new kind of work in that rule.
- The scan reads without the desk lock and records only if what it read is still current; keep that order.
- Release states are words the page and the docs use; a test compares them.

## Parts of the file

- `OPEN` to `PatternScan`: release states, and bounded matching of forbidden words, mailbox addresses and exceptions.
- `releases_file` to `merging_on`: release records, and which release or merge holds a repository.
- `_OutgoingBasis` to `direct_commits`: the Git range, and hansa's merges told apart from direct commits that would go out.
- `_binary_blobs` to `_has_commit`: scanning changed content, names, commit text and commands, and the findings shown.
- `repository_input` to `_record`: capturing and scanning a release's input, eligibility, and recording the request against the rechecked repository.
- `stale` to `_answered`: obsolete requests, voiding them, and recording the principal's answer.
- `CODE_ALPHABET` to `code_text`: one-time release codes: issue, track, expire, redeem.
- `stop_release` to `_signal_each`: stop requests and the signals to process groups.
- `checkout_dir` to `_recover`: release checkouts, the command's start and end, and recovering an interrupted start.
- `watch_open` to `_watch_tick`: the CI watch after a release.
- `merges_text` to `tick`: automatic after-merge releases and the server's round.
- `when` to `at_work`: release states, checks, output, pictures, page rows and current activity, in words.

## Documentation

[Releases and alerts](../releases.md#how-a-release-goes-out), [Forbidden words before a release](../releases.md#forbidden-words-before-a-release), [Principles](../principles.md).
