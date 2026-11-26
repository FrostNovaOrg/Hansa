# Choosing models

[简体中文](zh-CN/models.md)

These are the models and effort levels the maintainers use on their own desks and suggest as of November 2026, so keep the date in mind as models change.

## Coordinator

| Model | Effort |
|---|---|
| Claude Mythos 5.2 or Claude Fable 5.2 | `xhigh` for planning (turning a goal into a design and tasks), `high` for managing (queuing tasks, reading results, merging and releasing) |
| Claude Opus 5.5 | `max` |

The principal sets the model and effort under Settings → Coordinator on the web page, and saved changes take effect the next time the coordinator starts. [Settings on the web page](desk.md#settings-on-the-web-page)

Between planning and managing, the level can be changed inside the running session, without a restart: Claude Code's `/effort` opens a slider, and the next message runs at the new level. In the slider, `s` applies the level to this session only (Claude Code 2.1.257 or later); Enter, or a level typed after `/effort`, also saves it as the account's default for later sessions. On the next start through `hansa coordinator`, the session goes back to the level set on the page. With a subscription or an API key, changing the effort keeps the prompt cache on the models that Claude Code's documentation on prompt caching names (as of November 2026: Fable 5.1 and later, Opus 5.5, Sonnet 5.5 and Haiku 5.5); on other models, or through Bedrock or a gateway, the next request rereads the whole conversation without the cache. Changing the model always loses it: each model has its own cache.

The coordinator's helpers (scout, reviewer, operator) need not run on the coordinator's model: the principal can give them a cheaper one under the same settings (Helpers' model; empty means the coordinator's model).
Beside it, **Helpers' effort** sets one effort for all three from the next coordinator start. **Each helper's own** keeps the shipped levels (`medium` for scout and operator, `high` for reviewer).

## Workers and verifiers

- Claude Opus 5.5
- GPT-6.2 Astra and GPT-6.2 Sol, both through [Codex](codex.md)
- DeepSeek V4.1 Flash 1017, through its [Anthropic-compatible endpoint](getting-started.md#log-in-the-principals-step)

Each lane names its providers, and verifying with a different model can catch things the first model missed. [Several models, on purpose](../README.md#several-models-on-purpose)

## Security audits

The maintainers do not suggest running a security audit of your project in hansa unless your account is enrolled in the provider's verification programme for security work (Anthropic's Cyber Verification Program, or CVP, for Claude). Without that verification, the provider's safety checks are likely to stop the run.
