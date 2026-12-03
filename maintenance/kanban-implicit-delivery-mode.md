# Kanban implicit delivery mode

## Required behavior

Every implicit Kanban notification subscription takes its mode from
`kanban.auto_subscribe_delivery_mode` through one resolver,
`kanban_db_notify.resolve_implicit_delivery_mode`. This covers the agent ticket tool,
`/kanban create` auto-subscribe, and any `add_notify_sub` caller that passes no mode
(for example `hermes kanban create` and `notify-subscribe` without `--delivery-mode`).
An explicit valid mode still wins, an existing subscription row is never rewritten by
the setting, and unset or invalid config keeps `notify+wake`. `api_server` keeps a
wake mode because it has no passive delivery, and the TUI keeps its own notify default
unless config says otherwise.

## Provenance and patch

Fork patch identity: `kanban-implicit-delivery-mode`.

Before this patch only the agent ticket tool read the setting. Other creation paths
subscribed the originating chat with the schema default `notify`, which posted visible
"done" alerts despite `wake` being configured. Delivery is an own-fork patch to
`0xble/hermes-agent`.

## Verification

`tests/hermes_cli/test_kanban_implicit_delivery_mode.py` covers each creation path,
explicit override, and unset config.

## Retirement and rollback

Retire when upstream routes every implicit subscription through its own configured
mode. Roll back the resolver, its callers, the test, this unit, and its index row together.
