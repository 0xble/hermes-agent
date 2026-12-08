# Unicode TAG character stripping

## Fork patch identity

This maintenance unit owns the fork patch identity `unicode-tag-strip`.

## Behavior

Model-facing results from `skill_view`, `web_extract`, `web_search`, `browser_*`,
and `mcp_*` have invisible Unicode TAG characters removed through the existing
`strip_unicode_tags` helper. Only subdivision flags listed as
`RGI_Emoji_Tag_Sequence` in the [Unicode Emoji data](https://www.unicode.org/Public/18.0.0/emoji/emoji-sequences.txt)
keep their tags. Other sequences lose their tags but retain visible text,
including a black flag base if present. Clean text retains object identity.
`skill_view` is not added to the untrusted-wrapping set.

`read_file` is deliberately excluded. `patch` and `write_file` match against
disk bytes, so a display that hides TAG characters still on disk makes an exact
`old_string` miss, or lets a fuzzy fallback drop the characters silently.

## Source surfaces

- `agent/tool_dispatch_helpers.py`
- `tools/ansi_strip.py`
- `tests/agent/test_tool_dispatch_helpers.py`
- `tests/utils/test_unicode_tag_strip.py`

## Upstream status

Upstream already strips TAG characters from MCP tool results, resource content,
and tool descriptions, but its [sanitizer](https://github.com/NousResearch/hermes-agent/blob/a6d60eda2aa6d0bf59189a79647ca8e35600a141/utils/text.py)
does not limit its emoji exception to RGI flags. Related design:
[skills-guard Unicode TAG detection](https://github.com/NousResearch/hermes-agent/pull/6135)
detects the channel at skill-install time and does not strip loaded skill,
web, browser, or file results. No equivalent model-facing strip was found.

## Focused regression

`scripts/run_tests.sh tests/agent/test_tool_dispatch_helpers.py tests/utils/test_unicode_tag_strip.py`

## Retirement

Remove this patch when released upstream strips the same tool-result paths
through one shared helper and preserves only RGI subdivision flag sequences.

## Rollback

Revert the commit carrying `Fork-Patch: unicode-tag-strip`.

Contract tests: `tests/agent/test_tool_dispatch_helpers.py`, `tests/utils/test_unicode_tag_strip.py`.
