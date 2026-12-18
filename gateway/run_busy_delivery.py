"""Busy-session command acceptance and steer delivery callbacks."""

import contextvars
import inspect


def _call_with_steer_delivery(method, text: str, on_delivered=None, *, human: bool = True) -> bool:
    """Native controls report insertion; legacy controls expose acceptance only."""
    parameters = inspect.signature(method).parameters
    kwargs = {}
    if on_delivered is not None and "on_delivered" in parameters:
        kwargs["on_delivered"] = on_delivered
    if "human" in parameters:
        kwargs["human"] = human
    accepted = bool(method(text, **kwargs))
    if accepted and on_delivered is not None and "on_delivered" not in kwargs:
        on_delivered()
    return accepted


# A local session's pre-command hook, awaited only after a busy slash command is accepted.
BUSY_ACCEPTED: contextvars.ContextVar = contextvars.ContextVar("busy_accepted", default=None)


async def _busy_accepted() -> None:
    hook = BUSY_ACCEPTED.get()
    if hook is not None:
        await hook()
