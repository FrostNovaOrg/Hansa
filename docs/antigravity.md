# Antigravity

hansa can run a worker with Google's Antigravity command line (`agy`) instead of Claude Code, through the optional
[Antigravity adapter](../contrib/antigravity/README.md), whose README holds the details. For running the
**coordinator seat** on Antigravity (`agy acp`), see [Antigravity ACP Coordinator Guide](antigravity-coordinator.md).

> **Give this provider a lane of its own.** On macOS `agy` opens a local port when it starts, so a lane that uses
> it must have `localhost` on its network list. With `localhost` listed, that lane's commands can reach every
> service listening on the machine's loopback, not only `agy`'s port. Use such a lane only where nothing on the
> machine's loopback must be kept from workers. See [what `localhost` opens](sandbox.md#a-lanes-network-list).

## Setting it up

1. Install `agy`. It must be outside the folders workers may not read.
2. On the page (Settings, Providers), use **Add provider** and choose the kind "Antigravity (Google's agy command
   line)". Fill in its "agy program (full path)", its "Antigravity home (full path)" and, as its model, the `agy` model to run.
   The home is a folder kept for `agy`: outside your own `~/.gemini`, the desk and the lanes' repositories
   (suggested: `~/antigravity-home`). The provider has no address and no key; it can run workers/verifiers via the
   adapter or the coordinator seat via [Antigravity ACP](antigravity-coordinator.md).
   Choosing the kind fills empty fields with what the server finds; review the paths and save to keep them.
3. Sign in once, in a terminal, with that folder as `agy`'s home: `HOME=<Antigravity home> <agy program>`, and
   sign in when it asks. The page and `hansa explain provider NAME` give the command with your paths. Plain `agy`
   signs in the account's own `~/.gemini`, not this provider.
4. Put the provider in a lane's providers: a lane of its own, with `localhost` on its network list (above).
5. Run `hansa ping NAME`. The check calls no model: it asks `agy` whether it is signed in, whether the model's
   quota has anything left, and whether it knows the model.
6. For a second model on the same program and home, use **Add a model** under that provider's card: a name, the
   model and an effort. It uses the card's program, home and sign-in; no second sign-in is needed.

## How it runs

hansa starts the adapter itself for such a provider and passes the provider's settings in the run's environment.
It keeps the Antigravity home from every run but that provider's own, so nothing needs adding to what workers
may not read. Of that folder a run may write only the few folders `agy` keeps its sign-in and its working data in
([which](../contrib/antigravity/README.md#what-it-needs)). A run's stored conversation is deleted from the folder
when the run ends, however it ended.

- **A lost sign-in** rests the provider until you sign in again with the command above and `hansa ping NAME`
  answers. The task moves to the lane's next provider without using a try.
- **A used-up quota** rests the provider until the time `agy` gives for its reset. A spend cap or prepaid balance
  reached rests it until you confirm a top-up on the page.
- **Model names** are `agy`'s ids, not the names `agy models` shows beside them. A name that ends in a level
  (`-low`, `-medium`, `-high`, `-xhigh`) carries its effort, and the task's effort is not passed then; a name
  without one runs at the task's or the provider's effort. A task's `--model` is not used; the provider's is.
- **Replies** in `hansa status` and `hansa show` count `agy`'s tool steps, apart from `command_status` steps that
  poll a running command. The lane's ceiling of turns counts the same steps, including unfamiliar tool kinds.
- **The report** of a successful run is `agy`'s last message, leaving out what it said between tool steps.
  `agy`'s own `response` joins every message, and the adapter uses it if no streamed message has text. A run
  stopped at a ceiling or cancelled keeps the messages written so far, and a run with refused actions keeps
  the refusal line and `agy`'s response. Unsuccessful runs with tool activity add up to nine recent tool steps,
  one shortened line each, newest last. A provider safety stop keeps its diagnostic alone. The adapter passes
  the full report text to hansa. Use `hansa show ID --report` to read the whole saved report.
- **Usage** shows as input what missed `agy`'s cache and as cache read what hit it; `agy` counts them apart.

Providers on one Antigravity home share their rests, as [Codex](codex.md) providers on one home do
(see [Tasks](tasks.md)). The [adapter's README](../contrib/antigravity/README.md#how-failures-read) lists the
other failures and what hansa does with each.

## What it does not do

- **Only macOS for now.** The adapter has not been run with a real `agy` on Linux; there hansa refuses to start it.
- **No going on in an earlier conversation.** A follow-up (`hansa retry`) or a repeated verification on this
  provider starts a new conversation, and so does a try hansa starts again by itself after a cut-off; `hansa show`
  says why. The adapter cannot continue a run stopped at its turn or time ceiling. hansa keeps the stopped
  run's answer when it leaves one, including its turn count, the messages `agy` had written and any recent
  tool steps the adapter had collected.
- **One sign-in folder serves one project.** `agy` keeps every run's stored data in its home, and while runs share
  that folder their commands can read each other's. Give each project its own Antigravity home, signed in on
  its own.
