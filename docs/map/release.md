# `hansa/release.py`, `hansa/changelog.py`

## Responsibility

Base-branch releases and watches. [Alerts](alerts.md) asks the principal. [Run](run.md) calls the release round. [CLI](cli.md) and [desk](desk.md) set and validate targets. Changelog reads reports and Git history by target.

## Where a change starts

- to change target or note selection, request records or replacements: `hansa/release.py::ask`, `hansa/cli.py::cmd_release`
- to change which commits, push destinations or files the request shows: `hansa/release.py::ask`, `hansa/release.py::page_rows`
- to change `release_direct` holds or the `--direct` reason: `hansa/release.py::ask`, `hansa/release.py::direct_lines`
- to change forbidden-word scans, pattern limits or the optional mailbox rule and allowlist: `hansa/release.py::ask`, `hansa/release.py::words_in`
- to change scan findings or the advice after a hit: `hansa/release.py::hits_text`, `hansa/release.py::mailbox_refusal`
- to change which lane exceptions apply or how lapses are shown: `hansa/release.py::lane_words`, `hansa/release.py::lapsed_exceptions`
- to change task title refusals or task text and retry note warnings: `hansa/release.py::title_hits`, `hansa/release.py::text_hits`
- to change `--about` or warnings on target save: `hansa/cli.py::_lane_target`, `hansa/release.py::command_hits`
- to change `--after` or command input checks: `hansa/release.py::ask`, `hansa/release.py::tick`
- to change page answers or what voids a request after changes: `hansa/release.py::answer`, `hansa/release.py::page_rows`
- to change one-time code issuance, expiry or `hansa release yes|no`: `hansa/release.py::answer_by_code`, `hansa/release.py::new_code`
- to change releases without asking or explain a lapsed tick: `hansa/release.py::ask`, `hansa/release.py::tick_text`
- to change `--after-merge` timing and holds or the waiting batch display: `hansa/release.py::tick`, `hansa/release.py::after_merge_rows`
- to change `--fixed`, `--minutes`, launch, environment or log files: `hansa/release.py::tick`, `hansa/cli.py::_lane_target`
- to change `--watch`, `--watch-minutes` or how watches resume and end: `hansa/release.py::tick`, `hansa/cli.py::_lane_target`
- to change Stop, `--stop` or a late stop's outcome: `hansa/release.py::stop_release`, `hansa/release.py::tick`
- to change `hansa release`, `--show` or displayed log tails: `hansa/release.py::list_text`, `hansa/release.py::show_text`
- to change release states, pictures or running times in status and on the page: `hansa/release.py::page_rows`, `hansa/release.py::at_work`
- to change target, last release or release file details in `hansa explain lane`: `hansa/release.py::lane_lines`
- to change the changelog's range, report markers or missing entries: `hansa/changelog.py::lines`

## Data

`.hansa/releases.json` holds requests, outcomes and live code hashes. `.hansa/releases/` holds command and watch logs and exit records. Fixed releases and watches use `.hansa/release-checkouts/`. `secrets/release-code.hmac` holds the code hash key.

## Dependencies

Release loads desk, outside, run and states. Run and desk import it inside functions. Changelog imports its Git and history readers. The web server calls `hansa/views.py::status` for rows.

## Traps

- An explicit yes and a launch recheck the target, base tip, recognized inputs and push settings. Saved ticks use `hansa/desk.py::listed_mismatch`.
- Scan outside the desk lock. Recheck scan inputs before saving or starting.
- Release commands take turns per repository. Fixed releases allow merges and merge checks. Watches also allow later releases.
- A test ties request states to the docs and page.

## Parts of the file

- `hansa/release.py::OPEN` to `hansa/release.py::_MAILBOX_DOMAIN_END`: states, limits, launch script and scan constants.
- `hansa/release.py::Hold`: why an automatic request is held.
- `hansa/release.py::mailbox_domains` to `hansa/release.py::PatternScan`: mailbox and word matching, lane exceptions, pattern limits.
- `hansa/release.py::releases_file` to `hansa/release.py::repo_key`: record and log paths, record updates, repository identity.
- `hansa/release.py::lane_listed` to `hansa/release.py::merging_on`: saved permission, labels, limits, target order and merge conflicts.
- `hansa/release.py::_OutgoingBasis` to `hansa/release.py::direct_commits`: outgoing range and direct commits.
- `hansa/release.py::_binary_blobs` to `hansa/release.py::text_hits`: scan inputs, entry points and findings.
- `hansa/release.py::named_files` to `hansa/release.py::_has_commit`: named changed files, last successful release and commit lookup.
- `hansa/release.py::repository_input` to `hansa/release.py::_record`: command inputs, eligibility, scan reuse and request recording.
- `hansa/release.py::stale` to `hansa/release.py::_answered`: validity, voiding and answering.
- `hansa/release.py::CODE_ALPHABET` to `hansa/release.py::code_text`: issue codes, track delivery, expire, redeem and show status.
- `hansa/release.py::stop_release` to `hansa/release.py::_signal_each`: stop requests, recording child processes and signalling them.
- `hansa/release.py::checkout_dir` to `hansa/release.py::_recover`: worktrees, start checks, launch, completion and recovery.
- `hansa/release.py::watch_open` to `hansa/release.py::_watch_tick`: watch lifecycle.
- `hansa/release.py::merges_text` to `hansa/release.py::_after_merges`: after-merge batches, gates and waiting messages.
- `hansa/release.py::tick`: server round for releases and watches.
- `hansa/release.py::when` to `hansa/release.py::tick_text`: release, watch and target text for the CLI and page.
- `hansa/release.py::PICTURE_TASKS` to `hansa/release.py::page_rows`: page and status rows, including task pictures.
- `hansa/release.py::watch_minutes` to `hansa/release.py::at_work`: watch limits and running activity.

## Documentation

[Releases and alerts](../releases.md), [Release files and verifications](../releases.md#files-a-release-runs-outside-the-sandbox).
