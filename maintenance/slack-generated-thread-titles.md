# Gateway Generated Titles

## Contract

Messaging gateway sessions use verb-first, sentence-case task titles by default without a style setting. Local CLI/TUI sessions retain the noun prompt and echo guard. The shared session-title worker performs generation off the turn path, preserving endpoint serialization, link context, held-title retries, profile context, and user-title authority.

Slack DM and Assistant threads keep their instant first-message placeholder, then receive at most one best-effort generated upgrade per cached thread. With `slack.channel_thread_titles` enabled (off by default), channel threads use the same title and show it at most once per cached thread on the root's first line, only where the text is ours to edit: a root our bot posted gains a bold first line unless it already leads with one, and the migrated Telegram opener (`*<title>*\nMoved from Telegram...`, posted by an `api_human_users` user through a user token) has only its bold line swapped, through the author's own `SLACK_USER_TOKEN`. Any other human root is never edited.

Patch identity: `slack-generated-thread-titles`.

`slack.assistant_thread_titles` remains the opt-out for both DM renames. `slack.channel_thread_titles` (default false) opts channel threads in, because their root edit is visible to other members. Global `auxiliary.title_generation.enabled` and `model_upgrade_enabled` continue controlling the shared worker.

## Preserve

- Use the platform adapter owning the turn, including workspace-scoped thread keys.
- Send only the LLM stage to Slack, not the session sidebar's derived stage.
- Reserve the bounded upgrade guard before API I/O, including API failures, so later callbacks cannot repeatedly overwrite a manual title.
- Fence the rename on session identity (reset, `/new`, removal), not run generation: a quick follow-up keeps the session and the titler never fires again for it. Respect config changes before the rename. Fail silently with debug logs.
- The verb-first prompt fixes sentence case and ignores `case_style` and raw `auxiliary.title_generation.instructions`, because global noun conventions can contradict the messaging title contract. Keep shared word bounds, language, recent-title avoidance, and structured `name_aliases`. Noun-style prompts retain the operator instructions unchanged.
- Ask the model for about 28 characters, the width Slack's mobile thread header shows, without enforcing it. The 80-character ceiling stays the only hard limit.
- Drop typographic apostrophes, which `agents.sessions.rename` rejects as `invalid_name`. Fall back to `assistant.threads.setTitle` only on `not_authorized`, which legacy Assistant roots return.
- Do not replace the shared worker with an intake-path model request.
- Channel threads do not call `agents.sessions.rename`: Slack documents it for channel thread sessions, but answers `session_not_found` where no agent session exists, and Hermes does not open one there.
- Skip a seeded opener Slack marks `edited`. Our own edit sets it, so the once-only rule survives restarts, and a manual rename is never overwritten.
- Claim the root ts as processed before `chat.update`. The edit echoes back as `message_changed`, and an unseen root's text edit by an `api_human_users` author would otherwise start a turn.
- Bot-root detection compares the root's `user` with our bot user ID, never `bot_id`: user-token posts carry the posting app's `bot_id`.
- Send blocks with every root edit when the root has blocks. `chat.update` keeps the old blocks when none are sent, so a text-only edit is invisible.

## Proof and Retirement

The agent tests cover prompt selection, independent echo guards, word and character bounds, configured noun conventions, structured preferences, and background style propagation. The gateway tests cover task titles on messaging lanes, noun titles on the local viewer path, and Slack placeholder, channel root, and single-upgrade guards. Use `python -m evals.session_titles --help` for an offline session replay against a configured model.

Upstream prior art: [NousResearch/hermes-agent#74385](https://github.com/NousResearch/hermes-agent/pull/74385) was closed. Retire this patch only when an accepted upstream implementation provides verb-first messaging titles, preserves local noun titles, and carries Slack's bounded single-upgrade behavior through the current title callback.

Contract tests: `tests/agent/test_task_title_style.py`, `tests/agent/test_task_title_policy.py`, `tests/gateway/test_session_title_rename_lane.py`, `tests/gateway/test_local_session_info_fields.py`, `tests/gateway/test_slack_generated_titles.py`.
