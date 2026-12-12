"""Extracted gateway run_turn_progress responsibility; consumed by TurnRunner."""
from __future__ import annotations

import asyncio
import dataclasses
import logging
import re
import threading
import time
from contextlib import suppress
from datetime import datetime
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from agent.i18n import t
from agent.interrupt_compat import _accepts_keyword
from agent.replay_cleanup import strip_stale_dangerous_confirmations
from gateway.config import Platform
from gateway.media_repair import repair_explicit_computer_use_media_paths
from gateway.platforms.base import BasePlatformAdapter
from gateway.platforms.typing_state import call_typing_with_metadata, typing_metadata_for_source
from gateway.run_turn_runner_progress import _ToolProgressLine, edit_progress_message, send_progress_text
from gateway.platforms.helpers import typing_metadata_for_turn
from gateway.turn_context import TurnContext
from hermes_cli.config import cfg_get
from utils import is_truthy_value

if TYPE_CHECKING:  # string annotations only; never imported at runtime (cycle)
    from gateway.run import GatewayRunner
    from gateway.run_turn_runner import TurnRunner

# Log-record parity with the origin module.
logger = logging.getLogger("gateway.run")


def _append_progress_repeat_count(message: str, occurrences: int) -> str:
    """Put a repeat counter after a closing code fence on its own line: ```` ``` (×N) ```` is not a
    valid closing fence, so Telegram/Markdown renderers would leave the block open."""
    suffix = f"(×{occurrences})"
    body = message.rstrip("\r\n")
    if re.search(r"(?:^|\n)[ \t]*```[ \t]*\r?\Z", body):
        line_end = "\r\n" if message.endswith("\r\n") else "\n"
        return f"{body}{line_end}{suffix}"
    return f"{message} {suffix}"


def _note_flood(st, result) -> bool:
    """True when a failed progress call was refused by flood control; arms ``st.flood_until``
    from ``retry_after``, else the wait stated in the error text (30s default), so no progress call fires into the open window. The update stays owed."""
    from gateway.delivery_ledger import flood_wait_seconds, is_flood_error
    error = getattr(result, "error", "") or ""
    if not (is_flood_error(error) or "flood" in error.lower() or "retry after" in error.lower()
            or getattr(result, "retry_after", None) is not None):
        return False
    try:
        wait = float(getattr(result, "retry_after", None) or 0.0)
    except (TypeError, ValueError):
        wait = 0.0
    if wait <= 0:
        wait = flood_wait_seconds(error, default=30.0)
    st.retry_wait = 0.0
    st.flood_until = max(st.flood_until, time.monotonic() + wait)
    return True


# Attempts a carried remainder (lines a content reset rolled out of a flood-held bubble, never
# shown) gets against non-flood send failures before the roll gives the group up.
_OWED_SEND_ATTEMPTS = 5


def _owed_send_failed(st) -> bool:
    """True when a failed send of a carried remainder should stay owed for a later tick: those lines
    exist nowhere else on screen, so a permission or network failure is retried (bounded) instead of
    dropped. The idle tick retries it (``_next_progress_line`` wakes for ``st.owed_fresh``)."""
    st.owed_send_failures += 1
    if st.owed_send_failures >= _OWED_SEND_ATTEMPTS:
        logger.warning("Progress: gave up on carried tool-progress lines after %d failed sends",
                       _OWED_SEND_ATTEMPTS)
        st.owed_send_failures, st.owed_fresh = 0, False
        return False
    st.owed_fresh = True
    return True


def _tool_lifecycle_payload(call_id, tool_name, args) -> dict:
    """The ``ToolStartPayload`` contract every client reads (``tool_id``/``name``/``context``),
    plus the ``tool_call_id``/``tool_name`` the gateway's own consumers were built on."""
    from agent.display import build_tool_preview, tool_labels_for_call
    name = str(tool_name or "tool")
    args = args if isinstance(args, dict) else {}
    from gateway.session_tool_events import bounded_args
    payload = {"tool_id": str(call_id or ""), "name": name, "context": build_tool_preview(name, args, max_len=80) or "",
               "tool_call_id": str(call_id or ""), "tool_name": name, "args": bounded_args(args)}
    if labels := [label.as_payload() for label in tool_labels_for_call(name, args)]:
        payload["labels"] = labels
    return payload


def _tool_complete_payload(call_id, tool_name, args, result, *, is_error=None, verbose=False) -> dict:
    """``tool.complete`` as every viewer reads it: the start contract plus the executor's verdict and
    the result (ACP renders paths/output and failure from it), and ``result_text`` under /verbose."""
    from gateway.session_tool_events import bounded_result
    if is_error is None:
        from agent.display import _detect_tool_failure
        is_error = _detect_tool_failure(tool_name, result)[0]
    payload = {**_tool_lifecycle_payload(call_id, tool_name, args), "is_error": bool(is_error),
               "result": bounded_result(result, is_error)}
    if verbose:
        from tui_gateway.tool_progress import _tool_result_text
        payload["result_text"] = _tool_result_text(result)
    return payload


def publish_worker_tool_event(authority, session_id, generation, frame) -> bool:
    """A managed worker's tool frame, published exactly as an in-process turn publishes its own
    (the shared viewer stream and this admission's API observers). False for any other frame."""
    kind = frame.get("type")
    fields = {"type", "tool_call_id", "name", "args"} | ({"result", "is_error"} if kind == "tool.complete" else set())
    if (kind not in ("tool.start", "tool.complete") or set(frame) != fields
            or not isinstance(frame["tool_call_id"], str) or not isinstance(frame["name"], str)
            or not isinstance(frame["args"], dict)
            or (kind == "tool.complete" and (not isinstance(frame["result"], str) or type(frame["is_error"]) is not bool))):
        return False
    call_id, name, args, result = frame["tool_call_id"], frame["name"], frame["args"], frame.get("result")
    if kind == "tool.start":
        payload = _tool_lifecycle_payload(call_id, name, args)
    else:
        verbose = getattr(authority.sessions[session_id], "tool_progress_mode", None) == "verbose"
        payload = _tool_complete_payload(call_id, name, args, result, is_error=frame["is_error"], verbose=verbose)
    authority.publish_execution(session_id, generation, kind, payload)
    from gateway.session_api_turn import publish_api_tool_event, publish_api_tool_progress
    publish_api_tool_event(authority, session_id, generation, kind, call_id, name, args, result)
    # A worker sends no progress events: progress-only observers get the executor's preview of its
    # args and the frame's own verdict, taken before the result was bounded.
    if kind == "tool.start":
        from agent.display import build_tool_preview
        publish_api_tool_progress(authority, session_id, generation, "tool.started", name,
                                  build_tool_preview(name, args), args)
    else:
        publish_api_tool_progress(authority, session_id, generation, "tool.completed", name, None, None,
                                  is_error=frame["is_error"], result=result)
    return True


class GatewayTurnProgressMixin:

    def _skip_discord_voice_consult_text_progress(self) -> bool:
        """True when this turn is a Grok Voice hand-off whose text stays out of the bound channel
        (no "running terminal" bubbles in #general for a spoken task; decided at turn start)."""
        return getattr(self._ctx, "voice_consult_silent", False)  # ty: ignore[missing-attribute]

    # ── shared thread→loop plumbing ─────────────────────────────────────────────────────────

    def _schedule(self, coro, log_message: str, loop=None):
        """Hop a coroutine from the agent's sync worker thread onto the gateway loop."""
        from gateway.run import safe_schedule_threadsafe
        return safe_schedule_threadsafe(
            coro, self._ctx._loop_for_step if loop is None else loop, logger=logger, log_message=log_message,
        )

    def _agent_interrupted(self) -> bool:
        """True once the user sent `stop` (agent_holder[0] is the shared agent handle)."""
        try:
            agent = self._ctx.agent_holder[0] if self._ctx.agent_holder else None
            return bool(agent is not None and getattr(agent, "is_interrupted", False))
        except Exception:
            return False

    def _stream_consumer(self):
        holder = self._ctx.stream_consumer_holder
        return holder[0] if holder else None

    def _drain_progress_queue(self) -> None:
        q = self._ctx.progress_queue
        with suppress(Exception):
            while not q.empty():
                q.get_nowait()

    def _track_progress_result(self, result) -> None:
        """Remember a delivered progress/status message id for end-of-turn cleanup."""
        ctx = self._ctx
        if ctx._cleanup_progress and getattr(result, "success", False) and getattr(result, "message_id", None):
            ctx.track_cleanup_id(str(result.message_id))

    def _track_future_cleanup_id(self, fut) -> None:
        try:
            res = fut.result()
        except Exception:
            return
        self._track_progress_result(res)

    # ── progress_callback (agent thread → progress queue) ───────────────────────────────────

    def progress_callback(self, event_type: str, tool_name: str | None = None, preview: str | None = None, args: dict | None = None, **kwargs):
        """Callback invoked by agent on tool lifecycle events."""
        ctx = self._ctx
        if local_viewer_turn(self):
            try:
                from gateway import local_viewer_events
                local_viewer_events.publish_progress(self, event_type, tool_name, preview, kwargs)
            except Exception:
                # Best-effort: a viewer frame never blocks the failure notice below, but a lost one is logged.
                logger.debug("Local viewer progress publish failed for %s", event_type, exc_info=True)
        # Failed subagent → one clean user-facing notice, handled FIRST, before every progress-queue
        # gate: platforms with tool_progress off must still hear about a dead delegation.
        if event_type == "subagent.complete":
            self._progress_subagent_notice(preview, kwargs)
            return
        self._progress_live_status(event_type, tool_name, args)
        # "log" mode: append tool.started lines to the log queue, silent in chat. Handled before
        # the progress_queue guard because log mode runs without a chat progress queue.
        if ctx.log_queue is not None and event_type == "tool.started" and tool_name and tool_name != "_thinking":
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            preview_str = f' "{preview}"' if preview else ""
            ctx.log_queue.put(f"{ts}  {tool_name}:{preview_str}".rstrip())
        if not ctx.progress_queue or not ctx._run_still_current():
            return
        # Live Discord supervisor consult: don't dump progress bubbles into the bound text
        # channel unless discord_text_mirror is on.
        if self._skip_discord_voice_consult_text_progress():
            return
        if event_type == "tool.completed" and not ctx.long_tool_hint_fired[0]:
            self._progress_onboarding_hint(kwargs)
            return
        # "_thinking" is assistant scratch text between tool calls, never ordinary tool progress:
        # only relayed when the platform explicitly opted into thinking_progress.
        if event_type == "_thinking" or tool_name == "_thinking":
            thinking_text = (preview if tool_name == "_thinking" else tool_name) if ctx._thinking_enabled else None
            if thinking_text:
                ctx.progress_queue.put(t("gateway.progress.thinking_prefix", text=thinking_text))
            return
        # Native task cards consume the ID-bearing tool_start/tool_complete callbacks instead;
        # name-correlated text events would duplicate cards and mispair concurrent same-tool calls.
        if ctx._native_slack_task_cards and event_type in {"tool.started", "tool.completed"}:
            return
        # tool_progress off → only _thinking passes (above). Only tool.started renders. clarify:
        # send_clarify IS the user-facing rendering (a bubble would duplicate it, and verbose mode
        # would dump the raw args JSON right under the prompt). Post-`stop`: N parallel tool calls
        # fire N tool.started events before the interrupt check, so a late stop must not render them.
        if (
            not ctx.tool_progress_enabled
            or event_type != "tool.started"
            # The adapter's send_clarify IS the user-facing rendering (interactive buttons or the
            # numbered-text fallback), so a progress bubble is pure duplication — and in verbose mode it
            # dumps the raw tool-call args JSON into the chat. Because
            # the progress queue drains on a background task, that raw JSON typically lands right underneath
            # the rendered prompt (#52374).
            or tool_name == "clarify"
            or self._agent_interrupted()
        ):
            return
        # "new" mode: only report when tool changes
        if ctx.progress_mode == "new" and tool_name == ctx.last_tool[0]:
            return
        ctx.last_tool[0] = tool_name
        msg = self._progress_build_message(tool_name, preview, args)
        if msg is not None:
            self._progress_emit(msg)

    def _progress_subagent_notice(self, preview, kwargs: dict) -> None:
        """Only terminal failure statuses render (same notice rail as credit warnings)."""
        ctx = self._ctx
        from gateway.warning_notifications import render_notification
        status = kwargs.get("status")
        try:
            from agent.subagents.progress import subagent_failure_notice_claimed
            from agent.subagents.spawn import SUBAGENT_FAILURE_STATUSES, format_subagent_failure_line
            claimed = kwargs.get("failure_notice_claimed")
            if claimed is None and status in SUBAGENT_FAILURE_STATUSES:
                # Only events that bypassed the delegation relay reach here without a decision.
                claimed = subagent_failure_notice_claimed(
                    child_session_id=kwargs.get("child_session_id"), child_goal=kwargs.get("goal"),
                    child_status=status, error=kwargs.get("summary") or preview,
                    failure_reason=kwargs.get("failure_reason"))
            if status in SUBAGENT_FAILURE_STATUSES and ctx._run_still_current() and not claimed:
                line = format_subagent_failure_line(
                    kwargs.get("goal"), status, error=kwargs.get("summary") or preview,
                    duration_seconds=kwargs.get("duration_seconds"), failure_reason=kwargs.get("failure_reason"),
                )
                render_notification(
                    lambda: self._schedule(self._runner._deliver_platform_notice(ctx.source, line), "subagent failure notice scheduling error"),
                    platform=ctx.source.platform, user_config=ctx.user_config)
        except Exception:
            logger.debug("subagent failure notice failed", exc_info=True)

    def _progress_live_status(self, event_type: str, tool_name, args) -> None:
        """Live status line (Slack assistant status): stash the tool phrase on the adapter; the
        _keep_typing refresh renders it. Plain dict write, safe from the sync worker thread."""
        ctx = self._ctx
        adapter = ctx._live_status_adapter
        if adapter is None or ctx._live_status_mode == "off" or tool_name == "_thinking":
            return
        try:
            if event_type == "tool.started" and tool_name and ctx._run_still_current():
                from agent.display import build_status_phrase
                call_typing_with_metadata(adapter.set_status_text, ctx.source.chat_id, build_status_phrase(tool_name, args if ctx._live_status_mode == "full" else None), metadata=typing_metadata_for_source(ctx.source, ctx.status_anchor_id))
            elif event_type == "tool.completed":
                # Between tools the model is genuinely "thinking" again — revert to the static default.
                call_typing_with_metadata(adapter.set_status_text, ctx.source.chat_id, None, metadata=typing_metadata_for_source(ctx.source, ctx.status_anchor_id))
        except Exception as err:
            logger.debug("live status update failed: %s", err)

    def _progress_onboarding_hint(self, kwargs: dict) -> None:
        """First-touch onboarding: the first time a tool exceeds _LONG_TOOL_THRESHOLD_S while
        streaming every tool (progress_mode == "all"), append a one-time /verbose hint."""
        from gateway.run import _hermes_home, _load_gateway_config
        ctx = self._ctx
        try:
            if (kwargs.get("duration") or 0) >= ctx._LONG_TOOL_THRESHOLD_S and ctx.progress_mode == "all":
                from agent.onboarding import TOOL_PROGRESS_FLAG, is_seen, mark_seen, tool_progress_hint_gateway
                cfg = _load_gateway_config()
                gate_on = is_truthy_value(cfg_get(cfg, "display", "tool_progress_command"), default=False)
                if gate_on and not is_seen(cfg, TOOL_PROGRESS_FLAG):
                    ctx.long_tool_hint_fired[0] = True
                    ctx.progress_queue.put(tool_progress_hint_gateway())
                    mark_seen(_hermes_home / "config.yaml", TOOL_PROGRESS_FLAG)
        except Exception as err:
            logger.debug("tool-progress onboarding hint failed: %s", err)

    @staticmethod
    def _preview_cap() -> int:
        """tool_preview_length (default 40): the one-line preview budget for "all"/"new" modes."""
        from agent.display import get_tool_preview_max_len
        pl = get_tool_preview_max_len()
        return pl if pl > 0 else 40

    def _progress_terminal_blocks(self, adapter, tool_name, args, emoji):
        """(full, short) fenced blocks for a terminal command on markdown platforms, else (None, None).

        No language tag: Slack mrkdwn renders it as a literal first code line. Verbose shows the FULL
        command; "all"/"new" truncate to one line capped at ``tool_preview_length``. Consecutive
        terminal calls drop the repeated header so back-to-back commands render as adjacent blocks.
        """
        if not (
            getattr(adapter, "supports_code_blocks", False) and tool_name == "terminal" and isinstance(args, dict)
            and isinstance(args.get("command"), str) and args["command"].strip()
        ):
            return None, None
        cmd_full = args["command"].rstrip()
        header = "" if self._ctx.last_was_terminal_block[0] else t("gateway.progress.tool_head", emoji=emoji, tool=tool_name) + "\n"
        cap = self._preview_cap()
        lines = cmd_full.splitlines()
        cmd_short = lines[0] if lines else cmd_full
        if len(cmd_short) > cap:
            cmd_short = cmd_short[:cap - 3] + "..."
        elif len(lines) > 1:
            cmd_short += " ..."
        return f"{header}```\n{cmd_full}\n```", f"{header}```\n{cmd_short}\n```"

    def _progress_build_message(self, tool_name, preview, args) -> Optional[str]:
        """Render the progress line. Verbose mode queues directly (no dedup) and returns None.

        Every interpolated tool label, preview and args dump passes through the delivery adapter's
        ``format_progress_literal`` (via ``format_tool_preview`` for compact previews), so a
        Markdown-parsing platform shows ``mcp__x__y``, ``**/*.md`` or ``\\s+`` verbatim."""
        ctx = self._ctx
        from agent.display import progress_tool_label
        emoji, label = progress_tool_label(tool_name, default="⚙️")
        try:
            adapter = self._runner._delivery_adapter_for(ctx.source)
        except Exception:
            adapter = None
        literal = getattr(adapter, "format_progress_literal", None) or (lambda text: text)
        tool = literal(label)
        code_full, code_short = self._progress_terminal_blocks(adapter, tool_name, args, emoji)
        verbose = ctx.progress_mode == "verbose"
        code = code_full if verbose else code_short
        ctx.last_was_terminal_block[0] = code is not None
        if verbose:
            if code is None and args:
                from agent.display import get_tool_preview_max_len, verbose_tool_args_text
                pl = get_tool_preview_max_len() if getattr(ctx, "user_config", None) is not None else 0
                _code_blocks = (
                    getattr(adapter, "supports_code_blocks", False)
                    and getattr(type(adapter) if adapter is not None else BasePlatformAdapter,
                                "format_progress_literal", None) is BasePlatformAdapter.format_progress_literal
                )
                args_str = verbose_tool_args_text(args, pl, _code_blocks)
                if not args_str.startswith("```") and adapter is not None:
                    args_str = adapter.format_progress_literal(args_str)
                code = t("gateway.progress.tool_verbose", emoji=emoji, tool=tool,
                         keys=literal(str(list(args.keys()))), args=args_str)
            elif code is None:
                code = (t("gateway.progress.tool_preview", emoji=emoji, tool=tool, preview=literal(preview)) if preview
                        else t("gateway.progress.tool_pending", emoji=emoji, tool=tool))
            ctx.progress_queue.put(code)
            return None
        if code is not None:
            return code
        if not preview:
            return t("gateway.progress.tool_pending", emoji=emoji, tool=tool)
        from agent.display import get_tool_verb, prepare_tool_preview, tool_verb_connector, verb_drops_preview
        prepared = prepare_tool_preview(tool_name, args, fallback=preview, max_len=self._preview_cap())
        preview = adapter.format_tool_preview(prepared) if adapter is not None else prepared.text
        # Friendly labels: human-phrased line for built-in tools ("🔍 Searching the web for ...")
        # by prefixing the verb onto the computed preview, so the command/url/query is kept.
        verb = get_tool_verb(tool_name)
        if not verb:
            return t("gateway.progress.tool_preview", emoji=emoji, tool=tool, preview=preview)
        return f"{emoji} {verb}" if verb_drops_preview(tool_name) else f"{emoji} {verb}{tool_verb_connector(tool_name)}{preview}"

    def _progress_emit(self, msg: str) -> None:
        """Dedup consecutive identical lines (execute_code boilerplate), then route to the native
        stream bubble when the consumer accepts tool progress, else the progress queue."""
        msg = _ToolProgressLine(msg)
        ctx = self._ctx
        sc = self._stream_consumer()
        native = sc is not None and getattr(sc, "accepts_tool_progress", False)
        if msg == ctx.last_progress_msg[0]:
            ctx.repeat_count[0] += 1
            if native:
                sc.on_tool_progress(_append_progress_repeat_count(msg, ctx.repeat_count[0] + 1))
            else:
                ctx.progress_queue.put(("__dedup__", msg, ctx.repeat_count[0]))
            return
        ctx.last_progress_msg[0], ctx.repeat_count[0] = msg, 0
        if native:
            sc.on_tool_progress(msg)
        else:
            ctx.progress_queue.put(msg)

    # Slack-native task-card publication lives in ``gateway.run_task_card_progress``.

    # ── editable progress bubbles (progress-queue drain) ────────────────────────────────────

    # Default minimum seconds between progress edits. An adapter may raise it with
    # ``PROGRESS_EDIT_INTERVAL`` (Telegram matches its per-chat interim-edit floor,
    # plugins/platforms/telegram/chat_budget.EDIT_FLOOR_SECS): a producer faster than the
    # transport delivers no extra updates, it only parks edits inside the chat's send lock.
    _PROGRESS_EDIT_INTERVAL = 3.0

    @classmethod
    def _progress_edit_interval(cls, adapter) -> float:
        try:
            value = float(getattr(adapter, "PROGRESS_EDIT_INTERVAL", None) or 0.0)
        except (TypeError, ValueError):
            value = 0.0
        return max(cls._PROGRESS_EDIT_INTERVAL, value)

    @staticmethod
    def _is_flood_refusal(result) -> bool:
        error = (getattr(result, "error", "") or "").lower()
        return getattr(result, "retry_after", None) is not None or any(w in error for w in ("flood", "retry after"))

    @staticmethod
    def _progress_deferred(st) -> bool:
        return time.monotonic() < max(st.defer_until, st.flood_until)

    @staticmethod
    def _abandon_progress_bubble(st) -> bool:
        """After a permanent edit failure, continue in a fresh bubble (True) unless the previous
        fresh bubble also failed, which means editing itself is unusable (False, can_edit off)."""
        if st.reanchored:
            st.can_edit = False
            return False
        logger.info("[%s] Progress bubble no longer editable, starting a fresh one", st.adapter.name)
        st.reanchored = True
        st.progress_msg_id = None
        return True

    @dataclasses.dataclass
    class _ProgressEditState:
        """Mutable editable-bubble state shared by ``send_progress_messages`` and its helpers."""
        adapter: Any
        progress_lines: list
        progress_msg_id: Any
        can_edit: bool
        _progress_len_fn: Any
        _PROGRESS_TEXT_LIMIT: int
        _edit_accepts_metadata: bool
        # A second failure before the fresh bubble edits successfully means edits are unusable.
        reanchored: bool = False
        # Buffer until the monotonic flood deadline, without editing, splitting or sending.
        defer_until: float = 0.0
        retry_wait: float = 0.0
        flood_until: float = 0.0
        # Accepted includes durable outbox deferral without a message id. Bubble resets keep this.
        tool_progress_sent: bool = False
        skipped_edits: int = 0
        progress_pause_logged: bool = False
        dirty: bool = False
        # (message_id, text) of bubbles a content reset closed while their update was flood-held.
        owed_bubbles: list[tuple[Any, str]] = dataclasses.field(default_factory=list)
        owed_fresh: bool = False
        owed_send_failures: int = 0
        owed_tail: Any = None
        owed_tail_failures: int = 0

    def _progress_edit_state(self, adapter) -> TurnRunner._ProgressEditState:
        ctx = self._ctx
        len_fn = adapter.message_len_fn if isinstance(adapter, BasePlatformAdapter) else len
        try:
            raw_limit = int(getattr(adapter, "MAX_MESSAGE_LENGTH", 4000) or 4000)
        except Exception:  # health: allow BLE001 -- moved unchanged from run_turn_runner.py (main has the same handler): a plugin adapter's odd MAX_MESSAGE_LENGTH falls back to 4000
            raw_limit = 4000
        # Per-chat resolution (relay adapter fronting N platforms): cap and length unit follow the
        # chat's underlying platform; native adapters return their scalar/property unchanged.
        if isinstance(adapter, BasePlatformAdapter):
            with suppress(Exception):
                raw_limit = int(adapter.max_message_length_for_chat(ctx.source.chat_id) or 4000)
                len_fn = adapter.message_len_fn_for_chat(ctx.source.chat_id)
        return self._ProgressEditState(
            adapter=adapter, progress_lines=[], progress_msg_id=None,
            # "separate" = one message per tool (pre-v0.9 behavior)
            can_edit=ctx.progress_grouping != "separate",
            _progress_len_fn=len_fn,
            # Leave room for platform quirks / formatting; tiny test adapters keep a usable limit.
            _PROGRESS_TEXT_LIMIT=max(1, raw_limit - (64 if raw_limit > 128 else 0)),
            # Overflow edits pass metadata (Telegram topic/thread routing) only when edit_message takes it.
            _edit_accepts_metadata=bool(ctx._progress_metadata) and _accepts_keyword(adapter.edit_message, "metadata"),
        )

    async def _edit_progress_message(self, st, message_id: str, content: str):
        from gateway.status_delivery import observe_card_send, track_progress_card
        with observe_card_send(self._ctx, "tool_progress_overflow", adapter=st.adapter, edited_id=str(message_id)):
            result = await edit_progress_message(st, self._ctx, message_id, content)
        # An overflow edit can also create new messages via the adapter.
        track_progress_card(self._ctx, result, "tool_progress_overflow", adapter=st.adapter, edited_id=str(message_id))
        return result

    @staticmethod
    def _progress_text(lines: list) -> str:
        text = "\n".join(str(line) for line in lines)
        return _ToolProgressLine(text) if any(isinstance(line, _ToolProgressLine) for line in lines) else text

    @staticmethod
    def _cap_sized_pieces(st, line) -> list:
        """One progress item as pieces that each fit the cap: a /verbose terminal block is one item of
        any length, and a group holding it would make the adapter split the message itself, so a
        partial delivery could no longer be settled or carried by line. Fences are closed/reopened."""
        text = str(line)
        if st._progress_len_fn(text) <= st._PROGRESS_TEXT_LIMIT:
            return [line]
        chunks = BasePlatformAdapter.truncate_message(text, st._PROGRESS_TEXT_LIMIT, len_fn=st._progress_len_fn)
        return [type(line)(re.sub(r" \(\d+/\d+\)$", "", chunk)) for chunk in chunks]

    def _split_progress_groups(self, st, lines: list) -> list[list]:
        """Partition progress lines into platform-sized editable bubbles."""
        groups: list[list] = []
        current: list = []
        for line in (piece for item in lines for piece in self._cap_sized_pieces(st, item)):
            candidate = current + [line]
            if current and st._progress_len_fn(self._progress_text(candidate)) > st._PROGRESS_TEXT_LIMIT:
                groups.append(current)
                candidate = [line]
            current = candidate
        return groups + ([current] if current else [])

    async def _send_progress_text(self, st, text: str):
        from gateway.status_delivery import observe_card_send, track_progress_card
        ctx = self._ctx
        with observe_card_send(ctx, "tool_progress"):
            result = await send_progress_text(st, ctx, text)
        track_progress_card(ctx, result, "tool_progress", adapter=st.adapter)
        return result

    @staticmethod
    def _hold_partial_tail(st, result) -> bool:
        """True when the adapter delivered a split payload only partly (its head is on screen and must
        never be sent again). The tail it reports certain-undelivered (``undelivered_chunks``) becomes
        ``st.owed_tail``; an uncertain tail (timeout) is not resent, as ``_send_with_retry`` does."""
        if not BasePlatformAdapter._is_partial_delivery(result):
            return False
        if result.raw_response.get("undelivered_chunks"):
            st.owed_tail = result
        return True

    def _settle_partial_progress(self, st, result, rest: list) -> bool:
        """A partly delivered progress group is settled, never retried whole: its unsent tail is owed on
        its own and the groups after it (``rest``) are carried as a fresh bubble that follows the tail."""
        if not self._hold_partial_tail(st, result):
            return False
        _note_flood(st, result)
        st.progress_msg_id, st.progress_lines = None, rest
        st.owed_fresh = bool(rest)
        return True

    async def _owed_tail_blocks(self, st) -> bool:
        """Deliver the owed tail of a partial split first; True while it is still owed (newer progress
        then waits behind it, so the chat reads in order)."""
        if st.owed_tail is None:
            return False
        resume = getattr(st.adapter, "_resume_partial_send", None)
        ctx = self._ctx
        from gateway.status_delivery import observe_card_send, track_progress_card
        result = None
        if resume is not None:
            with observe_card_send(ctx, "tool_progress_resume"):
                result = await resume(
                    ctx.source.chat_id, st.owed_tail, reply_to=ctx._progress_reply_to, metadata=ctx._progress_metadata)
            track_progress_card(ctx, result, "tool_progress_resume", adapter=st.adapter)
        if result is None or result.success:
            st.owed_tail, st.owed_tail_failures = None, 0  # landed, or the adapter cannot resume: never replay the head
            return False
        raw = result.raw_response if isinstance(result.raw_response, dict) else {}
        flooded = _note_flood(st, result)
        st.owed_tail_failures += 0 if flooded else 1
        if raw.get("undelivered_chunks") and (flooded or st.owed_tail_failures < _OWED_SEND_ATTEMPTS):
            st.owed_tail = result  # only what is still certain-undelivered stays owed
            return True
        if not flooded:
            logger.warning("Progress: gave up on the undelivered tail of a split tool-progress message")
        st.owed_tail, st.owed_tail_failures = None, 0
        return False

    async def _roll_progress_overflow_if_needed(self, st) -> bool:
        """Start fresh editable progress bubbles before a bubble exceeds limit.

        Returns True when it delivered/split the buffer or a transient edit failure left it
        intact for retry — either way the caller skips the normal send/edit path this tick.
        """
        if not st.progress_lines or not st.can_edit:
            return False
        groups = self._split_progress_groups(st, st.progress_lines)
        if len(groups) <= 1:
            return False
        if self._progress_deferred(st):
            return True
        if await self._owed_tail_blocks(st):
            return True  # newer bubbles wait behind the owed tail of an earlier split
        if st.progress_msg_id is not None:
            result = await self._edit_progress_message(st, st.progress_msg_id, self._progress_text(groups[0]))
            if self._settle_partial_progress(st, result, [line for g in groups[1:] for line in g]):
                return True
            if (result.raw_response or {}).get("skipped"):
                return True
            if result.success:
                st.reanchored = False
                groups = groups[1:]
            elif self._edit_failure_is_deferrable(st, result):
                # Keep the buffer intact; the next tick retries the same split.
                return True
            elif not self._abandon_progress_bubble(st):
                return False
            # An abandoned bubble never received groups[0], so it is re-sent below in a fresh one.
        for i, group in enumerate(groups):
            result = await self._send_progress_text(st, self._progress_text(group))
            if self._settle_partial_progress(st, result, [line for g in groups[i + 1:] for line in g]):
                return True
            if not result.success and (_note_flood(st, result) or (st.owed_fresh and _owed_send_failed(st))):
                st.progress_msg_id, st.progress_lines = None, [line for g in groups[i:] for line in g]
                st.owed_fresh = st.dirty = True
                return True
            if result.success and result.message_id:
                st.progress_msg_id = result.message_id
                st.owed_send_failures = 0
        st.owed_fresh = False
        st.dirty = not result.success
        # The newest continuation is the only mutable bubble: keep just its lines so later
        # edits update it instead of replaying the full transcript into new messages.
        st.progress_lines = groups[-1]
        return True

    @staticmethod
    def _is_reset_marker(raw) -> bool:
        return isinstance(raw, tuple) and len(raw) >= 1 and raw[0] == "__reset__"

    def _reset_progress_bubble(self, st) -> None:
        """Content bubble landed — close the tool-progress bubble so the next tool starts fresh
        below it; else tool edits hit the ORIGINAL message above (out of order)."""
        carried: list = []
        if st.dirty and st.can_edit and st.progress_msg_id is not None and st.progress_lines:
            first, *rest = self._split_progress_groups(st, st.progress_lines)
            st.owed_bubbles.append((st.progress_msg_id, self._progress_text(first)))
            carried = [line for group in rest for line in group]
        elif st.owed_fresh and st.progress_msg_id is None:
            carried = st.progress_lines
        st.owed_fresh = bool(carried)
        st.progress_msg_id, st.progress_lines = None, carried
        st.dirty = bool(carried)
        self._ctx.last_progress_msg[0], self._ctx.repeat_count[0] = None, 0

    def _progress_absorb(self, st, raw) -> Any:
        """Fold a queue item into the bubble buffer; returns the line to render this tick."""
        if isinstance(raw, tuple) and len(raw) == 3 and raw[0] == "__dedup__":
            _, base_msg, count = raw
            if not st.progress_lines:
                return base_msg
            st.progress_lines[-1] = type(base_msg)(_append_progress_repeat_count(base_msg, count + 1))
            st.dirty = True
            return st.progress_lines[-1]
        st.progress_lines.append(raw)
        st.dirty = True
        return raw

    async def _flush_owed_progress(self, st) -> bool:
        """Retry the original bubble after a reset, without sending into its refusal window."""
        if not st.owed_bubbles or self._progress_deferred(st):
            return False
        if not self._ctx._run_still_current() or self._agent_interrupted():
            return False
        result = await self._edit_progress_message(st, *st.owed_bubbles[0])
        if not (result.raw_response or {}).get("skipped"):
            partial = self._hold_partial_tail(st, result)
            deferred = not result.success and self._edit_failure_is_deferrable(st, result)
            if result.success or partial or not deferred:
                st.owed_bubbles.pop(0)
        return True

    async def _flush_progress_edit(self, st) -> None:
        await self._flush_owed_progress(st)
        # A deferred bubble may still hold an unsplit, over-limit buffer: never send that as one edit.
        if st.dirty and st.can_edit and st.progress_lines and st.progress_msg_id and not self._progress_deferred(st):
            with suppress(Exception):
                result = await self._edit_progress_message(st, st.progress_msg_id, self._progress_text(st.progress_lines))
                if result.success and not (result.raw_response or {}).get("skipped"):
                    st.dirty = False

    async def _drain_progress_on_cancel(self, st) -> None:
        ctx = self._ctx
        if self._agent_interrupted():
            self._drain_progress_queue()
            return
        deferred_on_entry = self._progress_deferred(st)
        with suppress(Exception):
            while not ctx.progress_queue.empty():
                raw = ctx.progress_queue.get_nowait()
                if self._agent_interrupted():
                    self._drain_progress_queue()
                    return
                if self._is_reset_marker(raw):
                    # Content-bubble marker during drain: close the current progress bubble
                    # and start a fresh one for tool lines that arrived after.
                    await self._roll_progress_overflow_if_needed(st)
                    await self._flush_progress_edit(st)
                    self._reset_progress_bubble(st)
                else:
                    self._progress_absorb(st, raw)
                    await self._roll_progress_overflow_if_needed(st)
        # Preserve overflow recovery when its first transient refusal happens during drain.
        # Retry once at its deadline, without waiting out an already deferred or flooded card.
        if not deferred_on_entry and st.retry_wait and self._progress_deferred(st):
            await asyncio.sleep(max(0.0, max(st.defer_until, st.flood_until) - time.monotonic()))
            if self._agent_interrupted():
                self._drain_progress_queue()
                return
        # Final edit with all remaining tools (only if editing works)
        if st.can_edit and st.progress_lines and st.progress_msg_id:
            await self._roll_progress_overflow_if_needed(st)
        await self._flush_progress_edit(st)

    async def _progress_restore_typing(self, st) -> None:
        ctx = self._ctx
        await asyncio.sleep(0.3)
        if ctx._run_still_current():
            # On this turn's own message, as its refresh: the chat's latest may be a newer one.
            await st.adapter.send_typing(ctx.source.chat_id, metadata=typing_metadata_for_turn(
                st.adapter, ctx.source.chat_id, ctx.status_anchor_id, ctx._progress_metadata))

    async def _progress_send_or_edit(self, st, msg) -> bool:
        """Deliver this tick's bubble. Returns False on a transient edit failure (retry next tick).

        Transient and flood failures keep the bubble and its lines for a later edit. A permanent
        failure (not found, permissions) moves progress to a fresh bubble; only a second one in a
        row sets can_edit=False.
        """
        if self._progress_deferred(st) or await self._owed_tail_blocks(st):
            return False
        if st.can_edit and st.progress_msg_id is not None:
            result = await self._edit_progress_message(st, st.progress_msg_id, "\n".join(st.progress_lines))
            if (result.raw_response or {}).get("skipped"):
                return True
            if result.success:
                st.reanchored = False
                st.dirty = False
                return True
            if self._settle_partial_progress(st, result, []):
                return True
            if self._edit_failure_is_deferrable(st, result):
                # The shared failure handler retains a bounded retry deadline.
                return self._is_flood_refusal(result)
            if self._abandon_progress_bubble(st):
                # The fresh bubble starts at the newest line; the dead one keeps what it shows.
                st.progress_lines = st.progress_lines[-1:]
        # First tool: send all accumulated text as a new message; editing unsupported: just this line.
        result = await self._send_progress_text(st, self._progress_text(st.progress_lines) if st.can_edit else msg)
        if self._settle_partial_progress(st, result, []):
            return True
        if not result.success and (_note_flood(st, result) or (st.owed_fresh and _owed_send_failed(st))):
            st.owed_fresh = st.dirty = True
            return True
        if result.success and result.message_id:
            st.progress_msg_id = result.message_id
            st.owed_fresh, st.owed_send_failures = False, 0
        if result.success:
            st.dirty = False
        return True

    def _progress_interval_for_chat(self, adapter) -> float:
        """An adapter may tighten its normal progress floor for a particular chat."""
        floor = self._progress_edit_interval(adapter)
        hook = getattr(type(adapter), "progress_edit_interval_for_chat", None)
        return max(floor, hook(adapter, self._ctx.source.chat_id)) if hook is not None else floor

    @classmethod
    def _edit_failure_is_deferrable(cls, st, result) -> bool:
        """Keep refused edits buffered without spending calls on every consumer tick."""
        floor = cls._progress_edit_interval(st.adapter)
        if cls._is_flood_refusal(result):
            from gateway.delivery_ledger import flood_wait_seconds
            st.retry_wait = 0.0
            stated = flood_wait_seconds(str(getattr(result, "error", "") or ""), default=floor)
            wait = max(float(getattr(result, "retry_after", None) or stated), floor)
            st.defer_until = time.monotonic() + wait
            logger.info("[%s] Progress edit flood control, deferring edits for %.1fs", st.adapter.name, wait)
            return True
        if getattr(result, "retryable", False):
            st.retry_wait = min(max(floor, st.retry_wait * 2), max(floor, 60.0))
            st.defer_until = time.monotonic() + st.retry_wait
            logger.debug("[%s] Transient progress edit failure, retrying in %.1fs", st.adapter.name, st.retry_wait)
            return True
        return False

    async def _collect_progress_batch(self, st) -> None:
        """Include arrivals during the wait without erasing a buffer at a content reset."""
        while not self._ctx.progress_queue.empty():
            raw = self._ctx.progress_queue.get_nowait()
            if self._agent_interrupted():
                continue
            if self._is_reset_marker(raw):
                await self._roll_progress_overflow_if_needed(st)
                await self._flush_progress_edit(st)
                self._reset_progress_bubble(st)
            else:
                self._progress_absorb(st, raw)

    async def _wait_for_progress_batch(self, st, last_edit_ts: float) -> None:
        while last_edit_ts or st.defer_until or st.flood_until:
            now = time.monotonic()
            # Initial sends retain the adapter's normal floor even without an anchor
            # (failed or outbox-deferred sends). Pressure only widens existing-card edits.
            interval = (self._progress_interval_for_chat(st.adapter) if st.can_edit and st.progress_msg_id is not None
                        else self._progress_edit_interval(st.adapter))
            remaining = max(max(st.defer_until, st.flood_until) - now,
                            interval - (now - last_edit_ts))
            if remaining <= 0:
                st.defer_until = st.flood_until = 0.0
                break
            await asyncio.sleep(remaining)
        # The first event is visible immediately, even if later events are already queued.
        if st.can_edit and (last_edit_ts or st.defer_until):
            await self._collect_progress_batch(st)

    async def _next_progress_line(self, st):
        while self._ctx.progress_queue.empty():
            if not self._ctx._run_still_current():
                return None
            if (st.owed_bubbles or st.owed_tail or st.owed_fresh or ((st.defer_until or st.flood_until) and st.dirty and st.progress_lines)) and not self._agent_interrupted():
                return None  # Retry a refused batch even if no further tool event arrives.
            await asyncio.sleep(0.3)
        return self._ctx.progress_queue.get_nowait()

    async def _deliver_flood_pending_progress(self, st) -> bool:
        """Advance one delivery tick, including a retry with no new tool event."""
        if self._progress_deferred(st) or not self._ctx._run_still_current() or self._agent_interrupted():
            return False
        if await self._flush_owed_progress(st) or await self._owed_tail_blocks(st):
            return True
        if not st.progress_lines or not st.dirty:
            return False
        return (await self._roll_progress_overflow_if_needed(st)
                or await self._progress_send_or_edit(st, st.progress_lines[-1]))

    async def send_progress_messages(self):
        from gateway.run_turn_progress_admission import editable_progress_adapter
        adapter = await editable_progress_adapter(self)
        if adapter is None:
            return
        ctx = self._ctx
        st = self._progress_edit_state(adapter)
        last_edit_ts = 0.0
        while True:
            try:
                if not ctx._run_still_current():
                    self._drain_progress_queue()
                    return
                raw = await self._next_progress_line(st)
                # Drain silently when interrupted: events queued in the window between tool parse
                # and interrupt processing should not render as bubbles.
                if self._agent_interrupted():
                    await asyncio.sleep(0)
                    continue
                if self._is_reset_marker(raw):
                    await self._roll_progress_overflow_if_needed(st)
                    await self._flush_progress_edit(st)
                    self._reset_progress_bubble(st)
                    continue
                if raw is not None:
                    self._progress_absorb(st, raw)
                await self._wait_for_progress_batch(st, last_edit_ts)
                if not ctx._run_still_current():
                    return
                if self._agent_interrupted():
                    continue
                had_owed_delivery = bool(st.owed_bubbles or st.owed_tail)
                if not await self._deliver_flood_pending_progress(st):
                    continue
                if had_owed_delivery:
                    last_edit_ts = time.monotonic()
                    continue
                last_edit_ts = time.monotonic()
                if not self._progress_deferred(st):
                    st.defer_until = 0.0
                await self._progress_restore_typing(st)
            except asyncio.CancelledError:
                await self._drain_progress_on_cancel(st)
                return
            except Exception as e:
                logger.error("Progress message error: %s", e)
                await asyncio.sleep(1)

    # ── ID-bearing lifecycle callbacks (agent thread) ───────────────────────────────────────

    def voice_ack_callback(self, call_id, tool_name, args):
        """tool_start_callback: speak a one-time ack in the voice channel."""
        ctx = self._ctx
        if ctx._voice_ack_guild[0] is None or not ctx._run_still_current():
            return
        # Grok Voice hand-off: a silent status note to the voice (rate-limited inside
        # narrate_tool) instead of the one-shot TTS ack.
        if getattr(ctx, "voice_consult_turn", False):
            _rt_ctrl = self._runner._voice_realtime_controller_for_ack(ctx)  # ty: ignore[missing-attribute]
            if _rt_ctrl is not None:
                _rt_ctrl.narrate_tool(tool_name)
            return
        # Any other turn (typed message) while a supervisor session is live: grok owns the
        # speaker — skip the classic TTS ack entirely. The session lives on the turn's own
        # (profile) adapter.
        _rt_session = getattr(self._runner._delivery_adapter_for(ctx.source), "voice_realtime_session", None)  # ty: ignore[missing-attribute]
        if _rt_session is not None and _rt_session(ctx._voice_ack_guild[0]) is not None:
            return
        if ctx._voice_ack_fired[0]:
            return
        ctx._voice_ack_fired[0] = True
        # The bot whose call the guild was resolved on (#139345), not the default profile's.
        adapter = self._runner._delivery_adapter_for(ctx.source)
        if adapter is None or not hasattr(adapter, "play_ack_in_voice"):
            return
        try:
            self._schedule(
                adapter.play_ack_in_voice(ctx._voice_ack_guild[0]), "voice ack scheduling error", loop=ctx._voice_ack_loop,
            )
        except Exception as err:
            logger.debug("voice ack schedule failed: %s", err)

    # Slack-native task cards ride agent.tool_start_callback / tool_complete_callback so start and
    # completion correlate by the REAL tool-call id; name-correlated progress_callback text events
    # would duplicate cards and mispair concurrent calls.

    def _native_card_gate(self) -> bool:
        ctx = self._ctx
        return (bool(ctx.progress_queue) and ctx._run_still_current() and not self._agent_interrupted()
                and not self._skip_discord_voice_consult_text_progress())

    # ── Slack-native task cards: ID-bearing lifecycle callbacks (#29483) ── These ride
    # agent.tool_start_callback / agent.tool_complete_callback so start/completion events correlate by the
    # REAL tool-call id — the name-correlated text events in progress_callback would duplicate cards and
    # mispair concurrent calls to the same tool.
    def native_tool_start_callback(self, call_id, tool_name, args):
        """Queue an ID-correlated native progress start from the agent thread."""
        if not self._native_card_gate():
            return
        from agent.display import build_tool_preview
        name = str(tool_name or "tool")
        self._ctx.progress_queue.put({
            "type": "tool.started", "tool_call_id": str(call_id or ""), "tool_name": name,
            "preview": build_tool_preview(name, args or {}, max_len=64) or "",
        })

    def native_tool_complete_callback(self, call_id, tool_name, args, result):
        """Queue the matching native completion using the real tool-call ID."""
        if not self._native_card_gate():
            return
        from agent.display import _detect_tool_failure
        name = str(tool_name or "tool")
        is_error, _ = _detect_tool_failure(name, result)
        self._ctx.progress_queue.put({
            "type": "tool.completed", "tool_call_id": str(call_id or ""), "tool_name": name, "is_error": bool(is_error),
        })

    def combined_tool_start_callback(self, call_id, tool_name, args):
        """Compose the voice ack + native task-card start consumers."""
        if local_viewer_turn(self):
            from gateway import local_viewer_events
            local_viewer_events.note_tool_start(self, call_id, tool_name, args)
        self._publish_execution("tool.start", _tool_lifecycle_payload(call_id, tool_name, args))
        self._publish_api_tool("tool.start", call_id, tool_name, args)
        if self._ctx._voice_ack_guild[0] is not None:
            self.voice_ack_callback(call_id, tool_name, args)
        if self._ctx._native_slack_task_cards:
            self.native_tool_start_callback(call_id, tool_name, args)

    def combined_tool_complete_callback(self, call_id, tool_name, args, result):
        from agent.display import _detect_tool_failure
        is_error, _ = _detect_tool_failure(tool_name, result)
        owner = self._approval_owner
        live = owner[0].sessions.get(owner[1]) if owner is not None else None
        # A session's /verbose (gateway/session_busy_controls.py) ships the Result block text.
        verbose = live is not None and (getattr(live, "tool_progress_mode", None) or self._ctx.progress_mode) == "verbose"
        payload = _tool_complete_payload(call_id, tool_name, args, result, is_error=is_error, verbose=verbose)
        if local_viewer_turn(self):
            from gateway import local_viewer_events
            payload.update(local_viewer_events.complete_fields(self, call_id, tool_name, args, result, is_error=is_error))
        self._publish_execution("tool.complete", payload)
        if local_viewer_turn(self) and isinstance(payload.get("todos"), list):
            # Task state is application data, not tool chrome: the full snapshot, as the TUI gateway emits it.
            self._publish_execution("todo.updated", {"todos": payload["todos"], "revision": payload.get("revision", 0)})
        self._publish_api_tool("tool.complete", call_id, tool_name, args, result)
        if local_viewer_turn(self):
            from gateway import local_viewer_events
            local_viewer_events.publish_control_if_changed(self)
        if self._ctx._native_slack_task_cards:
            self.native_tool_complete_callback(call_id, tool_name, args, result)

    # ── hook / status bridges (agent thread → gateway loop) ────────────────────────────────

    def _step_callback_sync(self, iteration: int, prev_tools: list) -> None:
        ctx = self._ctx
        if not ctx._run_still_current():
            return
        self._publish_execution("agent.step", {"iteration": iteration})
        if iteration > 1 and local_viewer_turn(self):
            # Each step after the first follows a finished API call: main's CLI repainted its status
            # bar from the agent's counters right then (the last call is covered at turn end).
            from gateway.session_usage import publish_usage
            publish_usage(self, ctx.agent_holder[0])
        if not ctx._hooks_ref.loaded_hooks:
            return
        # prev_tools may be list[str] or list[dict] with "name"/"result" keys. Normalise so
        # "tool_names" stays backward-compatible for user hooks that do ', '.join(tool_names).
        names = [(t.get("name") or "") if isinstance(t, dict) else str(t) for t in (prev_tools or [])]
        self._schedule(
            ctx._hooks_ref.emit("agent:step", {
                "platform": ctx.source.platform.value if ctx.source.platform else "",
                "user_id": ctx.source.user_id, "session_id": ctx.session_id,
                "iteration": iteration, "tool_names": names, "tools": prev_tools,
            }),
            "agent:step hook scheduling error",
        )

    def _event_callback_sync(self, event_type: str, context: dict) -> None:
        ctx = self._ctx
        try:
            asyncio.run_coroutine_threadsafe(ctx._hooks_ref.emit(event_type, context), ctx._loop_for_step)
        except Exception as e:
            logger.debug("event_callback hook error: %s", e)

    def _local_notice_callback_sync(self, notice) -> None:
        """``AgentNotice`` -> ``notification.show`` for local viewers (the TUI's payload)."""
        from gateway.warning_notifications import is_diagnostic_notice, render_notification
        ctx = self._ctx
        if ctx.mute_notification_reply or not self._status_live() or not str(notice.text or "").strip():
            return
        render_notification(lambda: self._publish_execution("notification.show", {
            "text": str(notice.text).strip(), "level": notice.level, "kind": notice.kind,
            "ttl_ms": notice.ttl_ms, "key": notice.key, "id": notice.id}),
            platform=ctx.source.platform, user_config=ctx.user_config, diagnostic=is_diagnostic_notice(notice))

    def _local_notice_clear_callback_sync(self, key, scope=None) -> None:
        """Recovery -> ``notification.clear`` for local viewers (main's TUI payload); ``scope`` per
        ``NotificationClearPayload``."""
        if key and self._status_live():
            self._publish_execution("notification.clear", {"key": str(key), **({"scope": scope} if scope else {})})

    def _status_live(self) -> bool:
        """Status adapter present and this run is still the current generation."""
        return bool(self._ctx._status_adapter) and self._ctx._run_still_current()

    def _send_status_text(self, text: str, metadata, log_message: str) -> None:
        from gateway.bot_peer_notices import automatic_notices_allowed
        ctx = self._ctx
        if not automatic_notices_allowed(ctx.source):
            return
        self._schedule(ctx._status_adapter.send(ctx._status_chat_id, text, metadata=metadata), log_message)

    def _status_callback_sync(self, event_type: str, message: str) -> None:
        from gateway.run import _prepare_gateway_status_message, _redact_gateway_user_facing_secrets
        from gateway.status_delivery import send_scoped_status
        from gateway.warning_notifications import is_warning_status, render_notification
        ctx = self._ctx
        if ctx.mute_notification_reply or not self._status_live():
            return
        # Lifecycle diagnostics (including provider fallback notices) are UI affordances for a
        # human caller. Sending them to a known bot peer can create a new inbound turn and a loop.
        from gateway.bot_peer_notices import automatic_notices_allowed
        if not automatic_notices_allowed(ctx.source):
            logger.debug("status_callback suppressed for bot-authored message: %s", event_type)
            return
        prepared = _prepare_gateway_status_message(
            ctx.source.platform, event_type, message, getattr(ctx.source, "chat_type", "dm"))
        if prepared is None:
            logger.debug(
                "status_callback suppressed for %s/%s: %s",
                ctx.source.platform.value if ctx.source.platform else "unknown", event_type,
                _redact_gateway_user_facing_secrets(str(message or ""))[:160],
            )
            return
        def present():
            if local_viewer_turn(self):
                from agent.conversation_compression import compaction_status_kind
                self._publish_execution("status.update", {"kind": compaction_status_kind(event_type, message),
                                                          "text": prepared})
                return
            fut = self._schedule(
                send_scoped_status(getattr(ctx, "_reply_latency_receipt", None), ctx._status_adapter,
                                   ctx._status_chat_id, event_type, prepared, ctx._status_thread_metadata),
                f"status_callback ({event_type}) scheduling error",
            )
            if fut is not None and ctx._cleanup_progress:
                fut.add_done_callback(self._track_future_cleanup_id)
        render_notification(present, platform=ctx.source.platform, user_config=ctx.user_config,
                            diagnostic=is_warning_status(event_type, message))


def _viewer_status_kind(kind, text):
    """The TUI's ``status.update`` kind: auto-compaction progress is re-tagged ``compacting``."""
    from agent.conversation_compression import is_compaction_progress_status
    return "compacting" if kind == "lifecycle" and is_compaction_progress_status(text) else str(kind)


def local_viewer_turn(runner) -> bool:
    """A local route's viewers read the canonical event stream; ``LocalSessionAdapter.send``
    publishes nothing, so status and notices go to that stream instead. So does a conversation its
    chat moved past (gateway/session_detached.py): it delivers through that same adapter."""
    source = getattr(runner._ctx, "source", None) if getattr(runner, "_approval_owner", None) is not None else None
    from gateway.session_detached import detached_route_of
    return getattr(source, "platform", None) == Platform.LOCAL or detached_route_of(source) is not None
