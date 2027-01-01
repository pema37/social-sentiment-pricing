# backend/core/sentry.py
"""
Sentry error tracking and performance monitoring.

FIX (2026-12-10): tokens in the request's query string and URL are redacted before an
event or a transaction is sent (_scrub_request_tokens). The WebSocket endpoints take the
JWT as ?token=..., and the SDK reports a request's query string as it came.

FIX (2026-12-15): what a request or a function held no longer goes to Sentry.
  * No request body (max_request_body_size="never"). The SDK's FastAPI integration put
    the JSON or form body of every request on every error event and on every sampled
    transaction, whatever send_default_pii says: a new password, a refresh token and
    every address typed went out as they were sent.
  * No local variables (include_local_variables=False). Each frame of an error event
    carried its variables: FastAPI's copies of the body and, in the store integrations,
    the decrypted access token (BUG-497).
  * The scrubber looks at every depth and knows this API's names (_event_scrubber). The
    SDK's default one matches whole key names at the top level only: "token", not
    access_token. It also takes the query string of an outgoing request out of spans
    and breadcrumbs: the search providers put their API key in it.
  * The OAuth callback's code, state and hmac, Shopify's session parameter and the
    billing return's state are redacted in the query string, like tokens (BUG-500), and
    so is a parameter with one of the scrubber's names (an address, a password).
  * _before_send and _before_send_transaction take a request body and the frames'
    variables off an event that still has them, whichever path built it.

FIX (2026-12-23): what a library's exception says no longer goes to Sentry (BUG-711). Our
logs give an exception's type and our answers fixed texts, but every event of an exception
carried its text, and a library writes what it was given into it: SQLAlchemy a statement's
parameters (addresses, password hashes), httpx a URL with its query string (an API key).
  * The text of a library's exception is blanked, and so is that of every exception behind
    an HTTPException, which keeps the detail the route chose. Python's own exceptions and
    this application's keep theirs. Types, mechanisms and frames always stay.
  * Where a text that stays, or the event's log line, repeats a blanked one, it says
    [removed] (_withhold_texts).
  * The events the SDK's own Gemini and OpenAI integrations send of every failed model call,
    with the provider's text, are dropped: services/ai_generator.py logs the failure by its
    type. In most places that is a warning, and Sentry gets the lines from ERROR up only.
  * describe_exception() and describe_traceback() tell the same of an exception to whoever
    logs one or sends an alert about it (core/exception_handlers.py).

FIX (2026-12-24): of the address of an outgoing request only the scheme, the host and the
port go to Sentry (BUG-1015). The SDK records every request with its address, in a span and
in a breadcrumb, and the secret of a webhook (Slack, Discord, Zapier) is in the path
(_cut_outgoing_addresses).

FIX (2026-12-29): a failed Celery task reaches Sentry with its stack trace (BUG-942).
  * The event is that of the ERROR line workers/celery_app.py logs. task_failure_event() adds
    the exception with its frames; what the exception says can repeat the task's arguments and
    is blanked (_withhold_texts). A task that has logged the exception with its frames itself,
    and then lets it out, has made the event already: there is no second one.
  * The worker and beat start the SDK without its Celery integration: that one makes a second
    event of the failure, puts the task's arguments on every event, does not see a failure
    outside the task's own code (a result that cannot be stored), and sends a transaction for
    one run in ten. Lines of Celery and kombu that repeat a failure, or hold a job's message or
    the broker's address, make no event there (_SILENT_IN_CELERY).
  * Where the integration is active, in the API's process, only the task's name is left of what
    it writes about the task's arguments, in events and in transactions (_drop_task_arguments).

FIX (2026-12-29): an ERROR line of a structlog logger (core.logging.get_logger) makes an event like
that of a standard logger: its text as the title, its fields as extra data, and the exception it was
logged with (_LoggingIntegration, BUG-832). The SDK took the whole record for the text, with the time
and the correlation id, which are new in every line, and never saw the exception.

FIX (2026-12-29): one exception makes one event, whoever reports it on its way out of a request or a
task (_was_sent, BUG-834). An unanswered error of a route made three: two log lines and the
handler's report; a line in the service made it four.

NEW (2026-12-31, BUG-709): when the day's total for AI is spent, core/ai_spend.py logs one ERROR line. What every
request that is refused from then on logs, two or three lines each, makes no event (_says_no_model_answered).
"""

import logging
import re
import sys
import traceback
from bisect import bisect_right
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, suppress
from itertools import accumulate
from operator import attrgetter

import sentry_sdk
from celery.exceptions import SoftTimeLimitExceeded, TimeLimitExceeded
from sentry_sdk.integrations.celery import CeleryIntegration
from sentry_sdk.integrations.fastapi import FastApiIntegration
from sentry_sdk.integrations.logging import LoggingIntegration, ignore_logger
from sentry_sdk.integrations.redis import RedisIntegration
from sentry_sdk.integrations.sqlalchemy import SqlalchemyIntegration
from sentry_sdk.scrubber import DEFAULT_DENYLIST, EventScrubber
from sentry_sdk.utils import event_from_exception

from core.config import settings
from core.logging import REDACTED, TokenRedactingFilter, arguments_of, get_logger, redact_tokens, with_arguments

logger = get_logger(__name__)

# Off: the SDK adds no cookies, no client address and no signed-in user to an event.
_SEND_DEFAULT_PII = False

# Keys whose values the scrubber replaces, on top of the SDK's own list (password, secret,
# api_key, token, session, authorization and more). A key is matched whole, in any case.
_SCRUBBED_KEYS = (
    "access_token",
    "refresh_token",
    "new_password",
    "current_password",
    "old_password",
    "password_hash",
    "hashed_password",
    "email",
    # The query string of an outgoing request, which the SDK records with the request's
    # span and breadcrumb. Whole, not by parameter: every service names its key its own
    # way (SerpAPI ?api_key=, Google ?key=).
    "http.query",
)

# Query parameters of a request to this API whose values are redacted, as whole names in
# any case: the scrubber's names, and what Shopify's redirects carry, which is the OAuth
# callback's code and state, the hmac that signs them, the session parameter of the
# embedded app, and the billing return's signed state. A name with "token" in it is
# redacted too, as before.
_SECRET_QUERY_PARAMETERS = frozenset(
    name.lower() for name in (*DEFAULT_DENYLIST, *_SCRUBBED_KEYS, "code", "state", "hmac", "session")
)

# This application's packages: their exceptions, like Python's own, may tell their texts.
_OWN_PACKAGES = frozenset({"api", "core", "db", "main", "models", "schemas", "services", "workers"})

# The mechanism on the events of the SDK's own integrations for the AI providers' libraries.
_AI_INTEGRATIONS = ("google_genai", "openai")

# The mechanism on the exception a Celery task ended with, ours (task_failure_event) and the SDK's.
_CELERY_TASK = "celery"

# On an exception that an event was sent with: the trace of that event.
_SENT = "sent_to_sentry_in"

# Loggers whose ERROR lines make no event in the worker and beat. Their lines stay in the log.
_SILENT_IN_CELERY = (
    "celery.app.trace",  # repeats a task's failure, with what the exception says
    "celery.worker.request",  # repeats a hard time limit and a lost process
    "celery.concurrency.asynpool",  # a process that did not come up: the pool kills it and says so
    "celery.backends.redis",  # each try to reach Redis again: some 20 for every job that cannot be sent
    "celery.worker.consumer.*",  # a job's arguments and headers; the broker's address, every 30 s while it is away
    "celery.worker.strategy",  # a job's arguments
    "kombu.*",  # a whole job that could not be put back
)

# The same in the API: their lines tell of an exception that the SDK or capture_exception() reports.
_SILENT_IN_THE_API = ("core.exception_handlers", "core.middleware")

# The lines that make an event. The SDK takes nothing of the others, no breadcrumb either: what they
# hold is not looked through for what may not be told (_withhold_texts reads an event's own parts).
_EVENT_LEVEL = logging.ERROR

# An address: its scheme, any user and password, its host and port, and the rest.
_ADDRESS = re.compile(
    r"([a-z][a-z0-9+.-]*://)(?:[^/?#\\]*@)?((?:\[[0-9a-f:.]+\]|[\w.-]+)(?::\d+)?)(?:[/?#].*)?", re.I | re.S
)

# What stands where a text that may not be told was repeated.
_REMOVED = "[removed]"

# So many characters are enough to know a text by its beginning, where it was cut short.
_BEGINNING = 30

# A line break, as it is and as repr() writes it.
_LINE_BREAK = re.compile(r"\n|\\n")

# How Python's tracebacks join an exception to the one it came from.
_DIRECT_CAUSE = "\nThe above exception was the direct cause of the following exception:\n\n"
_DURING_HANDLING = "\nDuring handling of the above exception, another exception occurred:\n\n"


def _event_scrubber() -> EventScrubber:
    """
    The scrubber every event and transaction passes before the hooks below: it replaces
    the value of each key named above, at any depth of the request's headers, the extra
    data, the user, and the data of breadcrumbs and spans. While send_default_pii is off
    it filters the SDK's names for a client's address as well, as the SDK's own does.
    """
    return EventScrubber(
        denylist=[*DEFAULT_DENYLIST, *_SCRUBBED_KEYS],
        recursive=True,
        send_default_pii=_SEND_DEFAULT_PII,
    )


# What core/logging.py adds to every line. An event has it elsewhere, or does not need it.
_FIELDS_OF_EVERY_LINE = ("level", "logger", "timestamp", "app", "version", "environment")


class _LoggingIntegration(LoggingIntegration):
    """The SDK's own, which reads the lines of core.logging.get_logger(), too."""

    def __init__(self) -> None:
        super().__init__(level=None, event_level=_EVENT_LEVEL, sentry_logs_level=None)

    def _handle_record(self, record: logging.LogRecord) -> None:
        if record.levelno < _EVENT_LEVEL:
            return
        with suppress(Exception):  # logging a line must not fail
            record = _as_a_standard_record(record)
        super()._handle_record(record)


def _copied(value, depth: int = 10):
    """
    A field of a line in dicts and lists of its own: the scrubber writes into those of an event. A
    tuple as a list: the scrubber looks into no tuple.
    """
    if not isinstance(value, dict | list | tuple):
        return value
    if depth == 0:  # deeper than the events of the SDK go
        return _REMOVED
    if isinstance(value, dict):
        return {key: _copied(each, depth - 1) for key, each in value.items()}
    return [_copied(each, depth - 1) for each in value]


def _as_a_standard_record(record: logging.LogRecord) -> logging.LogRecord:
    """The record of a structlog line, whose message is a dict, as a standard logger would have made it."""
    line = record.msg
    if not isinstance(line, dict) or "event" not in line:
        return record
    exc_info = line.get("exc_info")
    if isinstance(exc_info, BaseException):
        exc_info = (type(exc_info), exc_info, exc_info.__traceback__)
    elif exc_info and not isinstance(exc_info, tuple):  # True: the one being handled
        exc_info = sys.exc_info()
    text, arguments = line["event"], arguments_of(line)
    fields = {
        name: _copied(value)
        for name, value in line.items()
        if name not in ("event", "positional_args", "exc_info", *_FIELDS_OF_EVERY_LINE)
    }
    if arguments:
        try:
            with_arguments(str(text), arguments)
        except Exception:  # they do not fit the text
            fields["positional_args"], arguments = _copied(arguments), ()
    standard = logging.makeLogRecord(
        {**vars(record), "msg": text, "args": arguments, "exc_info": exc_info or None, "fields": fields}
    )
    TokenRedactingFilter().filter(standard)
    return standard


def configure_sentry(in_celery: bool = False) -> None:
    """
    Initialize Sentry SDK if DSN is configured. in_celery: in the Celery worker and beat, which
    report a task's failure themselves (see the module docstring, 2026-12-29).
    """

    if not settings.SENTRY_DSN:
        logger.info("Sentry DSN not configured, skipping initialization")
        return

    try:
        sentry_sdk.init(
            dsn=settings.SENTRY_DSN,
            environment=settings.ENVIRONMENT,
            release=f"{settings.APP_NAME}@{settings.APP_VERSION}",
            # Performance monitoring
            traces_sample_rate=settings.SENTRY_TRACES_SAMPLE_RATE,
            profiles_sample_rate=settings.SENTRY_PROFILES_SAMPLE_RATE,
            # Integrations
            integrations=[
                FastApiIntegration(transaction_style="endpoint"),
                SqlalchemyIntegration(),
                RedisIntegration(),
                *([] if in_celery else [CeleryIntegration()]),
                _LoggingIntegration(),
            ],
            # Not only off the list: the SDK enables it by itself wherever Celery is installed
            disabled_integrations=[CeleryIntegration] if in_celery else None,
            # Data scrubbing: no personal data added, no request body, no local variables,
            # and the values of the keys named above filtered wherever they are
            send_default_pii=_SEND_DEFAULT_PII,
            max_request_body_size="never",
            include_local_variables=False,
            event_scrubber=_event_scrubber(),
            # Filter out what is no error, and the health checks
            before_send=_before_send,
            before_send_transaction=_before_send_transaction,
        )
        for name in _SILENT_IN_CELERY if in_celery else _SILENT_IN_THE_API:
            ignore_logger(name)
    except Exception as e:
        logger.warning("Sentry initialization failed", error_type=type(e).__name__)
        return

    logger.info(
        "Sentry initialized",
        environment=settings.ENVIRONMENT,
        traces_sample_rate=settings.SENTRY_TRACES_SAMPLE_RATE,
    )


def _before_send(event, hint):
    """Filter events before sending to Sentry."""
    # Skip 404s and validation errors
    exc_info = hint.get("exc_info") if isinstance(hint, dict) else None
    error = exc_info[1] if isinstance(exc_info, tuple) and len(exc_info) == 3 else None
    if type(error).__name__ == "HTTPException" and getattr(error, "status_code", None) in (404, 422):
        return None

    # ... and an exception that an event was sent with: a line has shown it, and now it is let out
    if _was_sent(error, event):
        return None

    # Skip what the SDK's AI integrations report themselves: services/ai_generator.py logs it
    if any(_mechanism(exception) in _AI_INTEGRATIONS for exception in _exceptions(event)):
        return None

    # ... and that no model answered on a day whose total is spent: the owner has been told of that
    if any(map(_says_no_model_answered, _exceptions_at_hand(hint))) and _ai_day_is_spent():
        return None

    _withhold_texts(event, hint)
    _scrub(event)
    if error is not None:
        with suppress(Exception):  # one that takes no attribute
            setattr(error, _SENT, _trace_of(event))
    return event


def _says_no_model_answered(error: BaseException | None) -> bool:
    """
    Whether the exception says so (`no_answer`: services/ai_generator.py and its callers), or one that it was
    raised in place of. Another that came up while that one was being handled is none of it.
    """
    for _ in range(20):  # more than any chain here has; one can lead back to itself
        if error is None or getattr(error, "no_answer", None) is True:
            return error is not None
        error = (error.__cause__ or error.__context__) if error.__suppress_context__ else None
    return False


def _ai_day_is_spent() -> bool:
    """Imported on use: this module is loaded before the application's others."""
    from core.ai_spend import ai_day_is_spent

    return ai_day_is_spent()


def _trace_of(event) -> str | None:
    """The trace an event belongs to: every request and every task has one of its own."""
    contexts = event.get("contexts") if isinstance(event, dict) else None
    trace = contexts.get("trace") if isinstance(contexts, dict) else None
    return trace.get("trace_id") if isinstance(trace, dict) else None


def _was_sent(error: BaseException | None, event) -> bool:
    """Whether an event of this trace showed the exception. One that is raised again elsewhere is told again."""
    return getattr(error, _SENT, "") == _trace_of(event)


# The address of a health check: api/v1/routes/health.py has all of them below /health
_HEALTH_CHECK = re.compile(r"https?://[^/?#]*/health(?![^/?#])", re.IGNORECASE)


def _before_send_transaction(event, hint):
    """Filter transactions before sending to Sentry."""
    # Skip the health checks. By their address: a transaction is named after the endpoint's
    # function, not after its path (BUG-1136)
    request = event.get("request")
    url = request.get("url") if isinstance(request, dict) else None
    if isinstance(url, str) and _HEALTH_CHECK.match(url):
        return None

    _scrub(event)
    return event


def _exceptions(event) -> list[dict]:
    """The exceptions of an event, the outermost last."""
    exceptions = event.get("exception") if isinstance(event, dict) else None
    if isinstance(exceptions, dict):  # {"values": [...]}; the older form is the list itself
        exceptions = exceptions.get("values")
    return [entry for entry in exceptions if isinstance(entry, dict)] if isinstance(exceptions, list) else []


def _mechanism(exception: dict):
    """How the SDK came by an exception of an event: mostly the name of an integration."""
    mechanism = exception.get("mechanism")
    return mechanism.get("type") if isinstance(mechanism, dict) else None


def _package(module) -> str:
    return module.partition(".")[0] if isinstance(module, str) else ""


def _may_tell_its_text(module) -> bool:
    """
    Whether an exception may tell what it says, by the module of its class: one of Python's
    own (an event names no module for a builtin) or of this application. A library's may not:
    it writes what it was given into its texts.
    """
    return module is None or _package(module) in _OWN_PACKAGES or _package(module) in sys.stdlib_module_names


def _is_http_exception(name, module) -> bool:
    return name == "HTTPException" and _package(module) in ("fastapi", "starlette")


def _chain(error: BaseException) -> list[BaseException]:
    """An exception and every other one it holds, each once: its cause, its context (also one
    that `from None` hides from a traceback), a group's members, and theirs."""
    chain, waiting, seen = [], [error], set()
    while waiting:
        error = waiting.pop()
        if error is None or id(error) in seen:
            continue
        seen.add(id(error))
        chain.append(error)
        waiting += (error.__cause__, error.__context__)
        if isinstance(error, BaseExceptionGroup):
            waiting += error.exceptions
    return chain


def _texts(error: BaseException) -> Iterator[str]:
    """What an exception says: its text, its repr() after the type's name, and the two
    attributes that the SDK prefers to the text."""
    for read in (str, repr, attrgetter("message"), attrgetter("detail")):
        try:
            text = read(error)
        except Exception:  # an attribute it does not have, a text it cannot give
            continue
        if isinstance(text, str):
            yield text.removeprefix(type(error).__name__)


def _library_texts(error: BaseException) -> Iterator[str]:
    """What the libraries' exceptions in a chain say, but for the detail of an HTTPException
    that nothing else came of: the route chose it."""
    for each in _chain(error):
        name, module = type(each).__name__, type(each).__module__
        if not _may_tell_its_text(module) and not (each is error and _is_http_exception(name, module)):
            yield from _texts(each)


def _forms(texts: Iterable[str]) -> list[str]:
    """
    The texts as something may repeat them: as they are, as repr() writes them, which is how
    a line shows a dict or a list that holds one, and with the tokens redacted that
    core/logging.py takes out of a line first.
    """
    forms = set()
    for text in texts:
        for form in {text.strip(), redact_tokens(text.strip())}:
            if any(character.isalnum() for character in form):
                in_repr = repr(f'"{form}')[2:-1]  # every apostrophe escaped, which repr() does not always do
                forms |= {form, in_repr, in_repr.replace("\\'", "'")}
    forms |= {redact_tokens(form) for form in forms}
    return list(forms)


def _places(text: str, value: str) -> Iterator[tuple[int, int]]:
    """Where a text stands in a value, from and to. A short one ("0", "name") counts as a whole word only."""
    start = value.find(text)
    while start >= 0:
        end = start + len(text)
        around = value[max(start - 1, 0) : start] + value[end : end + 1]
        if len(text) >= 8 or not any(character.isalnum() or character == "_" for character in around):
            yield start, end
            start = value.find(text, end)
        else:
            start = value.find(text, start + 1)


def _without_texts(withheld: list[str], value: str) -> str:
    """
    A text with [removed] in the place of each withheld one (_forms). One that was cut short is
    known by its beginning. Where it ends cannot be told: the rest of its line goes too, and all
    that follows if the withheld text has more than one line. (Its beginning can also stand in the
    source line that raised it, which a traceback shows: the lines behind that one stay.)
    """
    places = sorted(place for text in withheld for place in _places(text, value))
    starts, ends = [start for start, _ in places], [0, *accumulate((end for _, end in places), max)]
    for text in withheld:
        one_line = not _LINE_BREAK.search(text)
        for at, _ in _places(text[:_BEGINNING], value) if len(text) > _BEGINNING else ():
            # Its beginning may be part of texts that stand here whole, itself or one that begins
            # alike or quotes it: it was cut short here only if it goes on past the end of them.
            whole = max(ends[bisect_right(starts, at)] - at, 0)
            if whole < len(text) and value.startswith(text[: whole + 1], at):
                line_break = _LINE_BREAK.search(value, at) if one_line else None
                places.append((at, line_break.start() if line_break else len(value)))
                if not line_break:
                    break

    kept, position = [], 0
    for start, end in sorted(places):
        if start >= position:
            kept += (value[position:start], _REMOVED)
        position = max(position, end)
    return "".join(kept) + value[position:]


def _without(withheld: list[str], value, depth: int = 10):
    """A value of an event, and every part it is made of, without the withheld texts."""
    if isinstance(value, str):
        return _without_texts(withheld, value)
    if not withheld or not isinstance(value, dict | list | tuple):
        return value
    if depth == 0:  # deeper than the events of the SDK go
        return _REMOVED
    if isinstance(value, dict):
        return {key: _without(withheld, each, depth - 1) for key, each in value.items()}
    each = [_without(withheld, each, depth - 1) for each in value]
    return tuple(each) if isinstance(value, tuple) else each


def _held(value, depth: int = 4) -> Iterator[BaseException]:
    """The exceptions in a value: itself, or in the dicts, lists and tuples it is made of."""
    if isinstance(value, BaseException):
        yield value
    elif depth and isinstance(value, dict | list | tuple):
        for each in value.values() if isinstance(value, dict) else value:
            yield from _held(each, depth - 1)


def _exceptions_at_hand(hint) -> Iterator[BaseException]:
    """
    The exceptions whose texts an event may repeat: the one being handled, the one the event
    reports and those its log record holds.

    Out of reach: a text logged after the except block, when nothing holds its exception any more
    (nor do the arguments of a line with a token in it: core/logging.py makes plain text of it).
    """
    hint = hint if isinstance(hint, dict) else {}
    in_record = (getattr(hint.get("log_record"), name, None) for name in ("exc_info", "msg", "args", "fields"))
    for value in (sys.exc_info(), hint.get("exc_info"), *in_record):
        yield from _held(value)


def _withhold_texts(event, hint) -> None:
    """
    Take what may not be told of an exception off an error event, in place (BUG-711):

      * behind an HTTPException, the text of every exception: the route chose the detail to be
        told in their place, and the SDK sends all of them with it;
      * of a Celery task's failure, the text of every exception: it can repeat the arguments;
      * otherwise the text of every exception of a library (_may_tell_its_text);
      * each of these texts where the log line, the message or the extra data repeats it, and a
        library's where an exception that keeps its own text does. (A detail that says what an
        error of ours behind it says stays: the route chose to tell it.)

    A token in a text that stays is redacted, as core/logging.py does in a line. Every exception
    keeps its type, module, mechanism and frames, so the events group as before. As in _scrub,
    nothing here may raise, whatever the event's shape.
    """
    if not isinstance(event, dict):
        return
    exceptions = _exceptions(event)
    of_a_task = bool(exceptions) and _mechanism(exceptions[-1]) == _CELERY_TASK
    behind_http = bool(exceptions) and _is_http_exception(exceptions[-1].get("type"), exceptions[-1].get("module"))
    library, others = [text for error in _exceptions_at_hand(hint) for text in _library_texts(error)], []
    for exception in exceptions[:-1] if behind_http and not of_a_task else exceptions:
        value, may_tell = exception.get("value"), _may_tell_its_text(exception.get("module"))
        if value is not None and (behind_http or of_a_task or not may_tell):
            exception["value"] = ""
            if isinstance(value, str):
                (others if may_tell else library).append(value)

    withheld = _forms(library)
    for exception in exceptions:
        if value := exception.get("value"):
            value = _without(withheld, value)
            exception["value"] = redact_tokens(value) if isinstance(value, str) else value
    withheld = _forms([*library, *others])
    for key in ("logentry", "message", "extra"):
        if key in event:
            event[key] = _without(withheld, event[key])


def _told(error: BaseException, name: str, withheld: list[str]) -> str:
    """`name` and, if the exception may tell it, what it says: "ValueError: plain", "IntegrityError"."""
    try:
        text = _without(withheld, str(error)) if _may_tell_its_text(type(error).__module__) else ""
    except Exception:  # a text it cannot give
        text = ""
    return f"{name}: {text}" if text else name


def describe_exception(error: BaseException) -> str:
    """
    What may be told of an exception in a log line or an alert: its type, and what it says if
    it is one of Python's own or this application's, with [removed] for what it repeats of a
    library's. The rule is that of the events sent to Sentry (_withhold_texts).
    """
    return _told(error, type(error).__name__, _forms(_library_texts(error)))


def describe_traceback(error: BaseException) -> str:
    """
    An exception's traceback as Python prints it, with every frame (file, line, function) of
    the exception and of those it came from, and their texts by the rule of describe_exception().
    The members of a group follow it.
    """
    withheld = _forms(_library_texts(error))
    tracebacks, waiting, seen = [], [error], set()
    while waiting:
        error, joint, printed = waiting.pop(0), "", []
        while error is not None and id(error) not in seen:  # the outermost first; Python prints it last
            seen.add(id(error))
            printed.append(_printed(error, withheld) + joint)
            if isinstance(error, BaseExceptionGroup):
                waiting += error.exceptions
            if error.__cause__ is not None:
                error, joint = error.__cause__, _DIRECT_CAUSE
            else:
                error, joint = None if error.__suppress_context__ else error.__context__, _DURING_HANDLING
        if printed:
            tracebacks.append("".join(reversed(printed)))
    return "\nA member of the exception group:\n\n".join(tracebacks)


def _printed(error: BaseException, withheld: list[str]) -> str:
    """One exception of a traceback: its frames, its type with the module, what it may tell."""
    module, name = type(error).__module__, type(error).__qualname__
    if module not in ("builtins", "__main__"):
        name = f"{module}.{name}"
    frames = traceback.format_tb(error.__traceback__)
    header = ["Traceback (most recent call last):\n"] if frames else []
    return "".join([*header, *frames, _told(error, name, withheld), "\n"])


def _scrub(event) -> None:
    """
    What both hooks take off an event, in place. Nothing here may raise, whatever the
    event's shape: the SDK drops an event whose hook failed.
    """
    if not isinstance(event, dict):
        return
    _scrub_request_tokens(event)
    _cut_outgoing_addresses(event)
    _drop_request_body(event)
    _drop_frame_variables(event)
    _drop_task_arguments(event)


def _is_secret_parameter(name) -> bool:
    name = str(name).strip().lower()
    return "token" in name or name in _SECRET_QUERY_PARAMETERS


def _redact_query(query: str) -> str:
    """
    A query string with the value of each secret parameter replaced by [REDACTED]. The SDK
    hands the query string over percent-decoded, so a value is taken to end at the next "&".
    """
    pairs = []
    for pair in query.split("&"):
        name, equals, _ = pair.partition("=")
        pairs.append(f"{name}={REDACTED}" if equals and _is_secret_parameter(name) else pair)
    # ... and a token inside the value of another parameter (?next=/ws?token=...), as before
    return redact_tokens("&".join(pairs))


def _redact_url(url: str) -> str:
    """A URL with the secret parameters of its query string redacted, and any token=... in it."""
    address, question_mark, rest = url.partition("?")
    if question_mark:
        query, hash_sign, fragment = rest.partition("#")
        url = f"{address}?{_redact_query(query)}{hash_sign}{fragment}"
    return redact_tokens(url)


def _scrub_request_tokens(event) -> None:
    """
    Redact the secret parameters (token=..., access_token=..., code, state, hmac, session and
    the scrubber's names) in the event's request query string and URL, in place. The SDK
    sends the query string as text; a dict or a list of pairs, which the event format allows
    as well, has the values of those parameters redacted.
    """
    request = event.get("request") if isinstance(event, dict) else None
    if not isinstance(request, dict):
        return

    query = request.get("query_string")
    if isinstance(query, bytes):
        query = query.decode("latin-1")
    if isinstance(query, str):
        request["query_string"] = _redact_query(query)
    elif isinstance(query, dict):
        request["query_string"] = {
            name: REDACTED if _is_secret_parameter(name) else value for name, value in query.items()
        }
    elif isinstance(query, list):
        request["query_string"] = [
            [pair[0], REDACTED]
            if isinstance(pair, list | tuple) and len(pair) == 2 and _is_secret_parameter(pair[0])
            else pair
            for pair in query
        ]

    url = request.get("url")
    if isinstance(url, str):
        request["url"] = _redact_url(url)


def address_origin(address: str) -> str:
    """The scheme, host and port of an address; [REDACTED] for one that cannot be read."""
    parts = _ADDRESS.fullmatch(address.strip())
    return parts[1] + parts[2] if parts else REDACTED


def _cut_description(text: str) -> str:
    """What the SDK calls a request, "POST https://host/path", with the address cut."""
    method, space, address = text.partition(" ")
    if "/" in method:
        return address_origin(text)
    return f"{method} {address_origin(address)}" if space else text


def _outgoing_requests(event: dict) -> Iterator[dict]:
    """The records of outgoing requests in an event: breadcrumbs, spans, and the span it happened in."""
    breadcrumbs, spans, contexts = event.get("breadcrumbs"), event.get("spans"), event.get("contexts")
    if isinstance(breadcrumbs, dict):  # {"values": [...]}; the older form is the list itself
        breadcrumbs = breadcrumbs.get("values")
    for crumb in breadcrumbs if isinstance(breadcrumbs, list) else ():
        if isinstance(crumb, dict) and (crumb.get("type") == "http" or crumb.get("category") == "httplib"):
            yield crumb
    trace = contexts.get("trace") if isinstance(contexts, dict) else None
    for span in [*(spans if isinstance(spans, list) else ()), trace]:
        if isinstance(span, dict) and span.get("op") == "http.client":
            yield span


def _cut_outgoing_addresses(event: dict) -> None:
    """
    Leave of every outgoing request's address the scheme, host and port, in place. For every
    host: a merchant may give any webhook address, and the path of many is their secret.
    """
    for record in _outgoing_requests(event):
        for key in ("description", "message"):
            if isinstance(record.get(key), str):
                record[key] = _cut_description(record[key])
        data = record.get("data")
        if isinstance(data, dict):
            data.pop("http.query", None)
            data.pop("http.fragment", None)
            for key, value in data.items():
                if isinstance(value, str) and (key == "url" or "://" in value):
                    data[key] = address_origin(value)


def _drop_request_body(event: dict) -> None:
    """
    Take the request body off the event. With max_request_body_size="never" the SDK leaves
    an empty placeholder; an event built some other way may hold the body itself.
    """
    request = event.get("request")
    if isinstance(request, dict):
        request.pop("data", None)


def _frames(event: dict) -> Iterator[dict]:
    """The stack frames of an event: of its exceptions, of its threads, and of its own stack trace."""
    stack_traces = [event.get("stacktrace")]
    for key in ("exception", "threads"):
        entries = event.get(key)
        if isinstance(entries, dict):  # {"values": [...]}; the older form is the list itself
            entries = entries.get("values")
        if isinstance(entries, list):
            stack_traces.extend(entry.get("stacktrace") for entry in entries if isinstance(entry, dict))
    for stack_trace in stack_traces:
        frames = stack_trace.get("frames") if isinstance(stack_trace, dict) else None
        if isinstance(frames, list):
            yield from (frame for frame in frames if isinstance(frame, dict))


def _drop_frame_variables(event: dict) -> None:
    """Take the local variables off every frame of the event (with include_local_variables=False there are none)."""
    for frame in _frames(event):
        frame.pop("vars", None)


def _drop_task_arguments(event: dict) -> None:
    """
    Leave the task's name of what the SDK's Celery integration notes on every event and transaction
    of a task: {"task_name": ..., "args": ..., "kwargs": ...}. The arguments are a merchant's data.
    """
    extra = event.get("extra")
    if isinstance(extra, dict) and "celery-job" in extra:
        job = extra["celery-job"]
        extra["celery-job"] = {"task_name": job.get("task_name") if isinstance(job, dict) else None}


@contextmanager
def task_failure_event(task: str, error: BaseException | None) -> Iterator[None]:
    """
    The event Sentry makes of an ERROR line logged inside shows the exception a Celery task ended
    with: its type and its frames, not what it says (_withhold_texts). The line itself need not hold
    the exception, which would print it into the log. No event if one was sent with this exception.
    """

    def show(event, hint):
        if _was_sent(error, event):
            return None
        event["transaction"] = task
        if error is not None:
            mechanism = {"type": _CELERY_TASK, "handled": False}
            event["exception"] = event_from_exception(error, sentry_sdk.get_client().options, mechanism)[0]["exception"]
        if isinstance(error, SoftTimeLimitExceeded | TimeLimitExceeded):
            # Where the limit struck is chance: one issue for each task, not one for each place
            event["fingerprint"] = [event["logentry"]["message"]]
        return event

    with sentry_sdk.new_scope() as scope:
        scope.add_event_processor(show)
        yield


def capture_exception(error: Exception, **context) -> None:
    """Capture an exception with additional context."""
    with sentry_sdk.new_scope() as scope:
        for key, value in context.items():
            scope.set_extra(key, value)
        sentry_sdk.capture_exception(error)


def capture_message(message: str, level: str = "info", **context) -> None:
    """Capture a message with additional context."""
    with sentry_sdk.new_scope() as scope:
        for key, value in context.items():
            scope.set_extra(key, value)
        sentry_sdk.capture_message(message, level=level)


def set_user(user_id: str, email: str | None = None, username: str | None = None) -> None:
    """Set user context for Sentry (the scrubber filters the address: only the id and the name arrive)."""
    sentry_sdk.set_user(
        {
            "id": user_id,
            "email": email,
            "username": username,
        }
    )
