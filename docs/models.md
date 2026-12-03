# Choosing models

[简体中文](zh-CN/models.md)

These are the models and effort levels the maintainers use on their own desks and suggest as of November 2026, so keep the date in mind as models change.

## Coordinator

| Model | Effort |
|---|---|
| Claude Mythos 5.2 or Claude Fable 5.2 | `xhigh` for planning (turning a goal into a design and tasks), `high` for managing (queuing tasks, reading results, merging and releasing) |
| Claude Opus 5.5 | `max` |

The principal sets the model and effort under Settings → Coordinator on the web page. In a session `hansa coordinator` started, with hansa's mod loaded, a saved change goes out from the session's next turn, when the page's provider is the session's own or a subscription on the same login; a provider on another endpoint or login, and a cleared effort, wait for the next start. A session `hansa up` starts from a recorded command starts with the page's effort, and its model when the page's provider is a subscription on the session's own login, wherever the command names none of its own, and from then on gets the page's changes from the next turn, as above. A session recorded with `hansa notify on` but started some other way gets none of them until `hansa up` or `hansa coordinator` starts it. `hansa status` says which holds for the desk's session, and the status line under the session's prompt shows the model and effort each request went out with, so the principal can see whether a change took. This was checked in Claude Code's test kit on versions 2.1.332 to 2.1.334; no older version could be tried. [Settings on the web page](desk.md#settings-on-the-web-page)

So, between planning and managing, the principal changes the level on the page, without a restart. Typing a level after Claude Code's `/effort`, or pressing Enter in its slider, would save it as the account's default for later sessions too. With a subscription or an API key, changing the effort keeps the prompt cache on the models that Claude Code's documentation on prompt caching names (as of November 2026: Fable 5.1 and later, Opus 5.5, Sonnet 5.5 and Haiku 5.5); on other models, or through Bedrock or a gateway, the next request rereads the whole conversation without the cache. Changing the model always loses it: each model has its own cache.

The coordinator's helpers (scout, reviewer, operator) need not run on the coordinator's model: the principal can give them a cheaper one under the same settings (Helpers' model; empty means the coordinator's model).
Beside it, **Helpers' effort** sets one effort for all three. A save rewrites the helpers' definitions in the desk's `.claude/agents/`, and Claude Code uses them for the next helper the coordinator starts; when hansa could not rewrite them, `hansa status` and the note after the save say why, and they wait for the next start. **Each helper's own** keeps the shipped levels (`medium` for scout and operator, `high` for reviewer).

## Workers and verifiers

- Claude Opus 5.5
- GPT-6.2 Astra and GPT-6.2 Sol, both through [Codex](codex.md)
- DeepSeek V4.1 Flash 1017, through its [Anthropic-compatible endpoint](getting-started.md#log-in-the-principals-step)

Each lane names its providers, and verifying with a different model can catch things the first model missed. [Several models, on purpose](../README.md#several-models-on-purpose)

## Security audits

The maintainers do not suggest running a security audit of your project in hansa unless your account is enrolled in the provider's verification programme for security work (Anthropic's Cyber Verification Program, or CVP, for Claude). Without that verification, the provider's safety checks are likely to stop the run.
