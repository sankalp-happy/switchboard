"""Messages to the operator's webhook when something needs a person."""

import asyncio
import html
import logging
import time
from contextvars import ContextVar

from core import http
from core.config import settings

logger = logging.getLogger("switchboard.alerts")

REPEAT_SECONDS = 3600.0
TIMEOUT_SECONDS = 10.0
MAX_EVENTS = 1000

# ponytail: in this process only, so a restart can repeat an alert. Move it to the database if
# that gets annoying.
_quiet_until: dict[str, float] = {}  # by event, oldest first
_tasks: set[asyncio.Task] = set()  # the event loop itself keeps only weak references

# A webhook's URL is its password, and httpx logs the URL of every request.
_posting = ContextVar("posting", default=False)
logging.getLogger("httpx").addFilter(lambda record: not _posting.get())


def send(event: str, text: str, once: bool = False) -> None:
    """
    Post `text` in the background. The same `event` is sent at most once an hour, or only
    once ever if `once` is set. Never put a key, a token or a provider's error text in either.
    """
    if not settings.ALERT_WEBHOOK_URL:
        return
    now = time.monotonic()
    if now < _quiet_until.get(event, now):
        return
    _quiet_until.pop(event, None)
    if len(_quiet_until) >= MAX_EVENTS:
        del _quiet_until[next(iter(_quiet_until))]
    _quiet_until[event] = now + REPEAT_SECONDS
    task = asyncio.create_task(_deliver(event, text, once))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def _deliver(event: str, text: str, once: bool) -> None:
    if problem := await post(text):
        logger.warning("Could not send an alert: %s", problem)
    elif once:  # not before, so that one failed delivery does not lose it for good
        _quiet_until[event] = float("inf")


async def post(text: str) -> str | None:
    """Returns what went wrong, without the URL, or None if the webhook accepted it."""
    posting = _posting.set(True)
    try:
        async with asyncio.timeout(TIMEOUT_SECONDS):
            response = await http.client().post(
                settings.ALERT_WEBHOOK_URL,
                # Slack reads <...> as links and mentions, such as <!channel>.
                json={"text": html.escape(text, quote=False)},
            )
    except Exception as e:  # only its type, because the text can contain the URL
        return f"the webhook could not be reached ({type(e).__name__})"
    finally:
        _posting.reset(posting)
    return None if response.is_success else f"the webhook answered {response.status_code}"
