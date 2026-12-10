# Hansa Agents

[![Tests](https://github.com/FrostNovaOrg/Hansa/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/FrostNovaOrg/Hansa/actions/workflows/tests.yml) ![Status: alpha](https://img.shields.io/badge/status-alpha-orange) ![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue) [![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

[简体中文](README.zh-CN.md)

**Hansa is a team of AI coding agents that builds and maintains your software product while you decide and approve.
You say what you want in plain language; a coordinator plans the work and keeps the project on record, agents from
several model makers build, test and check each other's work, and nothing ships until you approve it.**

It runs on an always-on machine you control, such as a Mac mini at home or a rented Linux server, and you reach it
over SSH from wherever you are. It is not a hosted service: the desk, its keys and its logins live on that machine.

- **Status:** Alpha (`0.5.0a1`): settings, commands and files may still change. Up to 0.4 the project was called Bellhop.
- **Runs on:** macOS or Linux, with Python 3.9+, git, Claude Code, Node 22.12.0+ and srt 0.0.79; [`hansa doctor`](#quick-start) checks them all.
- **Interfaces:** The `hansa` menu and command, and a web page over an SSH tunnel (a private link from your computer).

<!-- Demo video: a short walkthrough showing a request given to the coordinator, workers running, and a release approved. -->
## What it has done

Hansa is developed with Hansa. These figures come from one desk over the 60 days ending 2 November 2026; yours will differ.

| Measure | Figure |
|---|---|
| Changes merged | 345 |
| Merged without being sent back | 57% |
| Verifications with a verdict that said "does not hold" | 37% |
| Cost per merged change, at list prices | US$8.65, including coordinator, workers and verification |

More than a third of those verifications found that a change did not hold, which is what a second check is for.
With a subscription, your bill is the subscription fee; the cost per merged change above values tokens at list prices.

<!-- Screenshots: the Status tab's pipeline, the 24-hour timeline, and a release waiting for approval with its pictures. -->
## What else it does

- **Pictures as evidence before you approve:** workers and verifiers keep pictures of visible changes, shown on the task and listed on a waiting release's card ([Pictures a run keeps](docs/tasks.md#pictures-a-run-keeps)).
- **24-hour lane timeline and work calendar:** Work and cost shows a rolling 24-hour timeline of each lane's runs, checks and releases alongside a daily work calendar ([24-hour timeline](docs/desk.md#the-24-hour-timeline-in-work-and-cost), [work calendar](docs/desk.md#work-and-cost-periods-and-the-work-calendar)).
- **Encrypted Bark alerts and one-time release codes:** Bark phone pushes can be AES-encrypted so the push server sees ciphertext instead of the alert text, and encrypted Bark alerts (or your alert command) carry a one-time code to answer a waiting release through the coordinator ([Bark](docs/push-services.md#bark), [one-time codes](docs/releases.md#answering-on-the-page-or-with-a-one-time-code)).
- **Optional Linux test bench:** an isolated Linux VM for offline server, browser and terminal checks—optional, off by default, and needs macOS on Apple silicon ([Linux test bench](docs/bench.md)).

## Where Hansa stands

| | Editor assistant | Single terminal agent | Hosted agent service | Hansa |
|---|---|---|---|---|
| **Where it runs** | Your computer, inside your editor | Your computer, in one shell session | The provider's servers | An always-on machine you control |
| **Who drives work hour to hour** | You, request by request | You, turn by turn | The service's runner, from queued tasks | The coordinator queues tasks; workers run in the background |
| **Check before a change lands** | You review diffs in the editor | Commands you run or ask for | Repository CI and pull-request review | Hansa runs the lane's tests itself; a second worker checks code changes |
| **How a release goes out** | You push or deploy | You push or deploy, or approve a command | Your repository's merge and deploy flow | Merges and stops; releases only on your yes or a pre-approved target |
| **Initial setup** | Install an editor plug-in and sign in | Install one CLI and sign in | Sign in on the web and connect a repository | Always-on machine, command-line tools, SSH and a desk |

## Who it is for

**First, people who run a product but do not write code:** founders, studio owners, product leads. You talk to one
agent, the **coordinator**, which asks when something is unclear, suggests improvements and turns your wishes into
tasks. Day to day you get:

- the project run for you ([Goals and product decisions](docs/tasks.md#goals-and-product-decisions)): goals in your
  words, decisions with their reason and author, tasks and to-dos under each goal; per goal, the page shows progress,
  missing evidence, cost and rounds; a fresh session picks up from these records;
- a web page that shows the work under way, what waits for you, and what the work has cost; when you run several desks on one account, one address opens them all from the header menu;
- alerts on your phone or in team chat (Bark, ntfy, Telegram, Slack, Discord, WeCom, DingTalk, Feishu and more: [Push services](docs/push-services.md));
- approvals: releases wait for your yes, or for a target you approved in advance;
- several products on one machine: one **desk** (a folder holding a team's settings, tasks and history) per product, running for weeks with nobody watching.

**Second, developers** with more work than one agent session can handle.

**Two roles** (which may be one person):

- **Whoever sets it up** needs an always-on machine (a Mac or a Linux server) and is at ease with a command line: installing, signing in and reaching the machine over SSH. Claude Code can follow [SETUP.md](SETUP.md) and do it with them, one question at a time.
- **Whoever uses it day to day** says what they want in plain language, reads the page or their phone, and approves releases; they never need to read code.

**What it is not:**

- **Not an editor plug-in or a pair-programming chat.** You hand Hansa work and come back to results.
- **Not a hosted, mobile or remote-control product.** Hansa runs on your own machine; your phone gets alerts and the page.
- **Not for iterating on screen designs.** Do that elsewhere, then hand the finished design to Hansa as a task's input.

## Quick start

```sh
curl -fsSL https://raw.githubusercontent.com/FrostNovaOrg/Hansa/main/install.sh | sh
hansa doctor
hansa init ~/shop/desk --repo ~/shop/repo
hansa
```

If your shell cannot find `hansa`, add the `export PATH` line the installer printed.

Or open Claude Code on that machine and ask it to follow [SETUP.md](SETUP.md): it sets Hansa up with you, one question at a time.

`~/shop/repo` is your project's git repository: `hansa init` gives a new or empty project a repository and an empty
first commit; commit existing files first. `~/shop/desk` is the new desk. [Getting started](docs/getting-started.md) covers the rest.

To try Hansa first on a sample, without a project of your own, `hansa example` makes a sample project, a desk and a first task ([Try the sample first](docs/getting-started.md#try-the-sample-first)).

## How it works

```mermaid
flowchart LR
    Y["You"] --> C["The coordinator"]
    C --> W["Workers<br/>in sandboxes"]
    W --> T["Tests and<br/>a second check"]
    T -- "sent back" --> W
    T --> A["Your approval"]
    A --> R["Release"]
```

A **worker** is an agent that does one task in a fenced-off space (a sandbox), on its own copy of your code. A **lane**
is one such copy with its own rules: which model providers it uses, which hosts it may reach, its tests (its check)
and how it releases.

1. **The coordinator queues a task** (`hansa add`): one change a worker can make and check on its own.
2. **`hansa serve` stays running and starts it** on a free lane: a worker makes the change in its sandbox and reports.
3. **hansa commits and checks.** It runs the lane's tests itself, so the result does not depend on the worker's report.
4. **The coordinator reviews.** For code, another worker tries the change to see whether it holds (`hansa verify`);
   the coordinator then merges it or sends it back.
5. **You release.** hansa merges into the lane's base branch, where its work lands, and stops. It runs the lane's
   release command, such as a deploy, only after your approval or for a target you approved in advance.

Developers: [How work moves](docs/concepts.md#how-work-moves) has the detailed chart.

## Several models, on purpose

A lane can use a Claude Code login, any endpoint that speaks the Anthropic API (for example DeepSeek's or Kimi's),
Codex's command line through [`contrib/codex`](contrib/codex/README.md), or, on macOS, Google's Antigravity command
line, `agy` ([Antigravity](docs/antigravity.md)). One model can write a change and
another check it, and a provider at its usage limit hands its task to the next. The page totals the cost of all of them in one
place, and `hansa cost --by provider` breaks it down by provider.

See the maintainers' [model suggestions](docs/models.md).

## Your Claude Code, your login

Hansa runs the Claude Code you installed, using your own account or key to sign in. It does not include, change
or resell Claude Code. Worker usage counts against your own plan, under your provider's terms; heavy use reaches a
plan's limits sooner. Do not let other people use a desk through your subscription login: Anthropic's usage policy
does not allow services that route requests through consumer plans. Hansa is an independent project, not affiliated
with or endorsed by Anthropic or OpenAI.

## What keeps it safe

- **Workers run in the operating system's sandbox.** They write only where their lane allows, reach only the hosts it
  lists, and cannot read the desk's keys; web tools you allow on a lane run outside that list.
  [Workers and the sandbox](docs/sandbox.md)
- **The Claude Code coordinator is not sandboxed.** Claude Code asks you before each command not already allowed, and rules deny
  key access and direct code edits. Rules against pushing catch only the forms they name; for the rest, Claude Code
  asks you first. [Who changes what](docs/who-changes-what.md)
  The Antigravity coordinator decides through its own auto-review. [Antigravity coordinator guide](docs/antigravity-coordinator.md)
- **Releases wait for you**, or for a target you approved in advance. They run outside the sandbox, with the desk
  account's logins. [Releases and alerts](docs/releases.md)
- **Keys stay out of sight.** They live in `secrets/`, readable by hansa's account, and go only to the provider. hansa
  hides the keys it knows wherever they might appear and refuses to merge one, but cannot see into compressed files.
  The event log keeps what it recorded before a key was saved. [The desk](docs/desk.md#where-a-desks-files-are)
- **The page is private by default.** It listens only on the machine itself and needs the token in the address
  `hansa web` prints. `hansa serve --host outside:ADDRESS` opens it wider on purpose, and there it only shows.
  [The token](docs/who-changes-what.md#a-claude-code-sessions-identity-and-the-pages-token)

More: [Limits](docs/concepts.md#limits).

## Documentation

You do not need to read hansa's code to use it.

### Start here

| Document | What is in it |
|---|---|
| [Getting started](docs/getting-started.md) | Install, log in, create a desk, reach its page over SSH, finish the first task |
| [SETUP.md](SETUP.md) | For your Claude Code: say "read SETUP.md and set up Hansa with me" |
| [Concepts](docs/concepts.md) | Key terms, how work moves, the desk's files, macOS and Linux, limits, commands, upgrading |
| [Choosing models](docs/models.md) | Suggested models and effort for the coordinator, workers and verifiers |
| [How a desk is run](docs/principles.md) | The rules for running hansa, what enforces them and what they guard against |
| [Push services](docs/push-services.md) | Alerts to phones and chats: Bark, ntfy, Telegram, Slack, WeCom, DingTalk, Feishu and more |

### Reference

| Document | What is in it |
|---|---|
| [`hansa/card.md`](hansa/card.md) | The coordinator's standing instructions and every command; each desk holds a copy as `CLAUDE.md` |
| [Who changes what](docs/who-changes-what.md) | What you set on the page, what the coordinator sets, and what stays closed to it |
| [Workers and the sandbox](docs/sandbox.md) | What workers and verifiers may touch, write lists, allowed hosts, refused paths |
| [How a task runs](docs/tasks.md) | Time limits, resuming, retries after a dropped connection, providers' usage limits |
| [Releases and alerts](docs/releases.md) | Release targets, one-time codes, stopping a release, your alert command |
| [On a Linux server](docs/linux-server.md) | The coordinator as root, the desk as an ordinary account, Linux's sandbox |
| [Java and Maven in a lane](docs/java-and-maven.md) | Maven and Java in the sandbox, effects on build scripts, project requirements |
| [The desk: files, keys and notes](docs/desk.md) | Keys, the coordinator's rules and notes, free space, which desk files grow |
| [CHANGELOG.md](CHANGELOG.md) | Changes by version, including Bellhop's |
| [CONTRIBUTING.md](CONTRIBUTING.md) | How to change hansa, and the licensing of contributions |

`hansa help <topic>` prints a page from `docs/` in the terminal; `hansa help card` prints the card.

## Contributing and license

To change hansa, read [CONTRIBUTING.md](CONTRIBUTING.md).

[MIT](LICENSE). Copyright (c) 2026 FrostNovaOrg.

See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for third-party sources and licenses.
