"""Transactional email, sent from an email template in PostHog or from content in your code.

Setup:

1. In PostHog, open the email template under Workflows, make it transactional,
   and copy its ID. ``template_id`` is that UUID.
2. Create a project secret API key (``phs_...``) with the "Send transactional
   email" preset (``transactional_email:write``) in your project settings. Add
   ``transactional_email:read`` too if you read email statuses with a key that
   can't send. Keys made with ``hog_flow:write`` still work. The project API key
   (``phc_...``) captures events but cannot send email.
3. Send from the client you already use, or from :class:`Emails` in a process
   that only sends email:

```python
from posthog import Posthog

posthog = Posthog("phc_...", secret_key="phs_...", host="https://eu.i.posthog.com")
result = posthog.emails.send(
    to="user@example.com",
    template_id="<template UUID>",
    template_data={"name": "Ada"},  # fills {{ variables.name }}
    distinct_id="user_123",
    idempotency_key="welcome:user_123",
)
print(result.id)  # the queued email

# Content you rendered for this recipient, named by a key
posthog.emails.send(
    to="user@example.com",
    template_key="password-reset",
    subject="Reset your password",
    html=rendered_html,
    distinct_id="user_123",
)
```

``posthog.emails`` above is the client's property. For async code, use
``AsyncPosthog`` or :class:`AsyncEmails` with ``posthog[async]`` installed.

Where sends go: a client on PostHog Cloud sends to its region's app host,
``us.posthog.com`` or ``eu.posthog.com``. For any other ``host``, such as a
reverse proxy, set ``app_host`` on the client, because the proxy must not
receive the secret key. :class:`Emails` takes the app host as ``host``.

What a result means: PostHog queued the email. Delivery happens later, and the
template's workflow in PostHog shows its sends, deliveries and failures.

Timeouts and retries: each request times out after 15 seconds. A send retries
network errors, rate limits and an unavailable service twice, waiting about 1
and then 2 seconds, or the server's ``Retry-After`` if that is longer. A
``Retry-After`` over 30 seconds raises at once. Every attempt sends the same
idempotency key, so a retry never sends twice. Set
``email_request_max_retries=0`` on the client, or ``max_retries=0`` on
:class:`Emails`, when a job runner already retries the send, and pass an
``idempotency_key`` that names the email, such as ``welcome:user_123``.

Moving from another email provider: set ``migrated_from``, such as
``"resend"``, on the client or on :class:`Emails`, so PostHog knows where your
sends came from.

Attachments: a code send takes ``attachments``, at most 10 files and 40 MB per
message after Base64 encoding, about 29 MB of files. Without ``text``, the
HTML counts twice, since PostHog derives the text from it. The client checks
both before any request. It then asks PostHog which files it lacks, uploads
each of those to the https URL PostHog answers, without the secret key, and
sends the email naming each file by its SHA-256. A file the project already
sent uploads nothing, and the same bytes in two attachments upload once. An
upload retries like a send when the storage is unreachable or answers a
passing fault. A failed upload sends no email. A plain HTTP upload URL is
refused before any upload unless the client's host is plain HTTP too, as in
local development. The upload URL's host is not the app host, so a network
that limits outbound requests must allow it.

Errors: a send that is not queued raises :class:`EmailError`. Branch on
``code``. The ones a setup usually hits:

- ``missing_secret_key``: the client has no ``secret_key``.
- ``missing_app_host``: the client's ``host`` is not PostHog Cloud. Set ``app_host``.
- ``authentication_failed`` (401) or ``permission_denied`` (403): the key is
  wrong, or it lacks ``transactional_email:write``.
- ``not_found`` (404): the template ID is wrong, transactional email is not
  enabled for the project, or the client talks to a self-hosted PostHog
  older than 2026-11-18.
- ``client_disabled``: the client is disabled, so it sends nothing.
- ``client_closed``: the client is shut down.

A send with attachments can also raise:

- ``too_many_attachments`` or ``message_too_large``: the email is over the
  limits above. The client raises these before any request.
- ``invalid_attachment``: the client can't send a file, such as one without
  content.
- ``attachment_upload_failed``: PostHog's file storage refused an upload or
  answered with a redirect, which the client never follows. ``message`` and
  ``why`` carry its answer, and ``field`` names the attachment.
- ``network_error`` with ``field`` naming an attachment: the file storage
  didn't answer, such as when a firewall blocks its host.
- ``api_error`` with ``field`` naming an attachment: PostHog named an upload
  URL that isn't https. Fix the file storage's URL. Nothing was uploaded.
- ``upload_quota_exceeded`` (429): the project uploaded its daily limit of
  file bytes. Files it already sent don't count.
- ``field_not_accepted`` with ``field`` ``attachments``: the project can't send
  files yet.
- ``not_found`` (404) with ``field`` ``attachments``: this PostHog version
  doesn't take files yet, or sending email from code is off for the project.
  ``message`` carries PostHog's answer, and no email was sent.

A code send with ``headers`` or ``tags`` can also raise ``invalid_header`` or
``invalid_tag`` when PostHog refuses a name or value,
``sandbox_fields_unsupported`` when it comes from the PostHog test sender, and
``field_not_accepted`` from a PostHog version that doesn't take them yet.
A template send doesn't take either: the client raises ``TypeError``.

Status: ``emails.get(message_id)`` reads what happened to a sent email, for
30 days after the send, as an :class:`EmailStatus`. A key with only
``transactional_email:read`` can read statuses but not send. ``get`` raises
``not_found`` (404) for an unknown ID, an email older than 30 days, for a
few seconds after the send, or from a self-hosted PostHog older than 2026-11-18.

Scheduling: pass ``scheduled_at``, an aware ``datetime`` or an ISO 8601 string
such as ``2026-12-01T09:00:00Z`` or ``2026-12-01 11:00:00.5+02:00``, to send the
email up to 7 days later. Only PostHog Cloud
schedules emails: on any other app host, such as a reverse proxy or a custom
domain, a send with ``scheduled_at`` raises ``scheduling_requires_cloud``
before any request. A naive ``datetime``, or a string that isn't a date, a
``T`` or a space, a time and ``Z`` or a ``+HH:MM`` offset, raises
``ValueError`` before any request. The client rounds the time up to the next
millisecond, so the email never goes out early. A result with ``status``
``"scheduled"`` carries the confirmed ``scheduled_at``; ``get`` reads
``scheduled`` until the email goes out. A time that has already passed sends
the email now, and the result's ``status`` is ``"queued"``. The client accepts
that answer only for a time at most 60 seconds ahead of its clock at the send's
first attempt, however long the answer or a retry takes: for a time further
ahead it raises ``schedule_not_confirmed``, so an email PostHog didn't
schedule never reads as scheduled or sent on time. Compute the time
once and reuse it on your own retries: the idempotency key covers it, so the
same key with another time raises ``idempotency_key_reused``. To stop scheduled
emails before they go out, disable the email's workflow in PostHog until they
have reached a final status. That refuses every new send of it meanwhile.

```python
from datetime import datetime, timedelta, timezone

result = posthog.emails.send(
    to="user@example.com",
    template_id="<template UUID>",
    scheduled_at=datetime.now(timezone.utc) + timedelta(days=1),
)
print(result.status, result.scheduled_at)  # scheduled, the time in UTC
```

Batches: ``emails.batch`` sends the same template or content to up to 100
recipients in one request, one email each, with ``template_data`` per recipient
for a template. It waits 45 seconds for the answer. Each recipient has its own
``idempotency_key``, given or made by the client, that every retry reuses.
Check each result's ``status``:

- ``queued``: PostHog accepted the email.
- ``failed``: PostHog refused it, and ``error`` says why, such as a suppressed
  address.
- ``unconfirmed``: the client can't tell whether PostHog accepted it, such as
  after a lost answer or a 409 other than ``batch_unavailable``. Send it again
  with the same key within 24 hours of the first request that used it, so it
  goes out once. After a lost answer, a later refusal of the whole request
  leaves every recipient ``unconfirmed`` too, and its error says some emails
  may still go out.

More than 100 recipients raises ``ValueError`` before anything is sent. A request
that fails as a whole, such as a rate limit past its retries, raises
:class:`EmailBatchError`, whose ``results`` hold every recipient. ``code``
``content_too_large`` on a 413 means the request was larger than PostHog takes
at once: split the recipients into smaller batches, as its ``fix`` says, and
when the shared content or ``template_data`` alone passes the limit, which
splitting doesn't help, send less of it. On a 400 it means the shared content or
``template_data`` is too large to copy to every recipient, and its ``message``
says what to send less of. ``batch_unavailable`` (409) means the project
can't send batches yet: send each email the batch didn't queue with ``send``
and its recipient's ``idempotency_key``. A 404 ``not_found`` that names no
``field`` means PostHog found no template with that ``template_id``, or batch
sends aren't available for the project: check the template ID, and if it's
right, send each recipient on its own with ``send``, the same content and its
recipient's ``idempotency_key``, until batch sends are available. A batch takes no ``cc``, ``bcc``,
``attachments`` or ``scheduled_at``.

```python
result = posthog.emails.batch(
    template_id="<template UUID>",
    recipients=[
        {"to": "ada@example.com", "template_data": {"name": "Ada"}},
        {"to": "alan@example.com", "template_data": {"name": "Alan"}},
    ],
)
retry = [r for r in result.results if r.status == "unconfirmed"]
```

Cleanup: ``shutdown()`` on the client closes its email connections. Close a
standalone :class:`Emails` with ``close()`` or a ``with`` block.

Testing without network calls: pass your own transport, ``session`` to
:class:`Emails` or ``http_client`` to :class:`AsyncEmails`, with a fake adapter
or ``httpx.MockTransport``. Any library that mocks ``requests`` or ``httpx``
works too. A disabled client sends nothing and raises ``client_disabled``.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import importlib
import json
import logging
import math
import random
import re
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from types import TracebackType
from typing import (
    Any,
    Awaitable,
    Callable,
    Literal,
    Mapping,
    Optional,
    Sequence,
    TypedDict,
    TypeVar,
    Union,
    overload,
)
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import requests
from typing_extensions import NotRequired, Unpack

from .capture_send import _parse_retry_after
from .request import (
    EU_APP_ENDPOINT,
    US_APP_ENDPOINT,
    DatetimeSerializer,
    determine_app_host,
)
from .utils import clean
from .version import VERSION

__all__ = [
    "AsyncEmails",
    "BatchEmailResult",
    "BatchRecipient",
    "CodeBatchArgs",
    "CodeEmailArgs",
    "EmailAttachment",
    "EmailBatchError",
    "EmailError",
    "EmailStatus",
    "EmailTracking",
    "EmailWarning",
    "Emails",
    "SendBatchResult",
    "SendEmailResult",
    "TemplateBatchArgs",
    "TemplateEmailArgs",
]

log = logging.getLogger("posthog")

_SEND_PATH = "/api/messaging/send/email/"
_UPLOADS_PATH = "/api/messaging/attachments/uploads/"
_STATUS_PATH = "/api/messaging/emails/{message_id}/"
_BATCH_PATH = "/api/messaging/send/email_batch/"
_BATCH_MAX_RECIPIENTS = 100
_POSTHOG_PIPELINE_WAIT = 30.0
_BATCH_ATTEMPT_TIMEOUT = _POSTHOG_PIPELINE_WAIT + 15.0
_TEMPLATE_KEY = re.compile(r"[a-zA-Z0-9_-]{1,400}")
_MAX_RETRY_DELAY = 30.0
_IDEMPOTENCY_KEY = re.compile(r"^[\x21-\x7e]{1,255}$")
_HEADER_TOKEN = re.compile(r"[\x21-\x7e]+")
_IN_FLIGHT_CODES = frozenset({"idempotency_key_in_flight"})
_UNCONFIRMED_SLOT_CODES = _IN_FLIGHT_CODES | {"delivery_unavailable", "api_error"}
_QUOTA_CODES = frozenset({"quota_limited"})
_DAILY_QUOTA_CODES = frozenset({"upload_quota_exceeded"})
_MAX_ATTACHMENTS = 10
_STORAGE_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
_MAX_MESSAGE_BYTES = 40_000_000
_HEADERS_AND_MIME_BOUNDARIES_BYTES = 64 * 1024
_SUBJECT_BYTES_PER_ENCODED_WORD = 42
_ENCODED_WORD_BYTES = 75
_MESSAGE_LIMIT = "40 MB after Base64 encoding, about 29 MB of files"
_STORAGE_ERROR = re.compile(r"<(Code|Message)>([^<]{1,500})</\1>")


class EmailError(Exception):
    """PostHog did not queue the email, or the client could not tell whether it did.

    Branch on ``code``, PostHog's stable error code, or on ``name``, a coarse
    category of the failure. The message never contains the secret key or the
    request body.

    Codes a setup usually hits are ``missing_secret_key``,
    ``missing_app_host``, ``authentication_failed`` or ``not_authenticated``
    (401), ``permission_denied`` (403), ``not_found`` (404, also from a
    self-hosted PostHog older than 2026-11-18), ``client_disabled`` and
    ``client_closed``. A ``network_error`` or a 503
    doesn't mean the email failed, because PostHog can still have queued it,
    unless ``field`` names an attachment. Retry with the same
    ``idempotency_key`` you passed to ``send``. The key the client makes for
    itself isn't returned, so pass your own when you retry outside the client.

    Attributes:
        name: A coarse category of the failure.
        code: PostHog's stable error code.
        message: What went wrong. It never contains the secret key or the request body.
        status_code: The HTTP status of the response, or ``None`` when none arrived.
        why: PostHog's explanation of the failure, when it gave one.
        fix: What to change to fix it, when PostHog said.
        docs_url: A docs page about the error, when PostHog gave one.
        field: The request field the error is about, when there is one.
        retry_after: Seconds to wait before retrying, when PostHog said.
        message_id: The message ID of an email PostHog accepted, when the
            error is about that email, such as ``schedule_not_confirmed``.
    """

    def __init__(
        self,
        *,
        name: str,
        code: str,
        message: str,
        status_code: Optional[int] = None,
        why: Optional[str] = None,
        fix: Optional[str] = None,
        docs_url: Optional[str] = None,
        field: Optional[str] = None,
        retry_after: Optional[float] = None,
        message_id: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.name = name
        self.code = code
        self.message = message
        self.status_code = status_code
        self.why = why
        self.fix = fix
        self.docs_url = docs_url
        self.field = field
        self.retry_after = retry_after
        self.message_id = message_id


@dataclass(frozen=True)
class EmailWarning:
    """A warning PostHog returned about a send that it queued. The client also logs it.

    Attributes:
        code: PostHog's stable warning code.
        message: What PostHog warns about.
        fix: What to change, when PostHog said.
    """

    code: str
    message: str
    fix: Optional[str] = None


@dataclass(frozen=True)
class SendEmailResult:
    """The accepted email. ``id`` is its message ID.

    Attributes:
        id: The email's message ID.
        replayed: ``True`` when the response says PostHog replayed an earlier send for
            the same ``idempotency_key`` instead of sending again.
        warnings: Warnings PostHog returned about the request.
        status: ``"scheduled"`` when the email waits for its ``scheduled_at``,
            ``"queued"`` when it goes out now.
        scheduled_at: When a scheduled email goes out, in UTC. ``None`` for
            an email that goes out now, also when ``scheduled_at`` had
            already passed when PostHog accepted it.
    """

    id: str
    replayed: bool = False
    warnings: tuple[EmailWarning, ...] = ()
    scheduled_at: Optional[datetime] = None

    @property
    def status(self) -> Literal["queued", "scheduled"]:
        return "queued" if self.scheduled_at is None else "scheduled"


class EmailAttachment(TypedDict):
    """A file sent with the email.

    Args:
        filename: The file name the recipient sees, such as ``invite.ics``.
        content: The file as ``bytes``, ``bytearray`` or ``memoryview``, or
            Base64 encoded as a string on one line with its padding, as
            ``base64.b64encode`` gives. PostHog can't fetch a file from a path
            or URL.
        content_type: The MIME type. Without it, the type follows the file name.
        content_id: Shows the file inline: reference it in ``html`` as
            ``<img src="cid:logo">`` with ``content_id`` ``logo``.
    """

    filename: str
    content: Union[bytes, bytearray, memoryview, str]
    content_type: NotRequired[str]
    content_id: NotRequired[str]


class _RecipientArgs(TypedDict):
    to: str
    distinct_id: NotRequired[Optional[str]]
    idempotency_key: NotRequired[Optional[str]]
    max_retries: NotRequired[Optional[int]]
    scheduled_at: NotRequired[Optional[Union[datetime, str]]]


class TemplateEmailArgs(_RecipientArgs):
    """A send of an email template made in PostHog, named by its ID.

    Args:
        to: One recipient email address.
        template_id: The UUID of a template made transactional in PostHog.
        template_data: Values for the template's ``{{ variables.* }}``
            placeholders.
        distinct_id: The recipient's distinct ID in your product.
        idempotency_key: 1 to 255 visible ASCII characters.
        max_retries: Overrides the client's maximum number of retries for this
            send. ``0`` turns retries off.
        scheduled_at: When to send the email, up to 7 days ahead, on PostHog
            Cloud only. See :meth:`Emails.send`.
    """

    template_id: Union[str, UUID]
    template_data: NotRequired[Optional[Mapping[str, Any]]]


class EmailTracking(TypedDict, total=False):
    """Which kinds of tracking a send with ``template_key`` turns on.

    A key you leave out keeps its default.

    Args:
        opens: Counts opens with PostHog's open pixel. Defaults to ``True``.
        clicks: Counts clicks by sending the email's links through PostHog's
            click tracking. Defaults to ``False`` for a sensitive email and
            ``True`` for any other. Needs ``opens``: PostHog refuses a send
            with ``opens=False`` and ``clicks=True``.
        engagement: Captures the email's engagement events (sent,
            delivered, opened, clicked, bounced) as events of the recipient.
            Defaults to ``True``. A project whose admin turned engagement
            capture off captures nothing, whatever the send asks.
    """

    opens: bool
    clicks: bool
    engagement: bool


class CodeEmailArgs(_RecipientArgs):
    """A send of email content that your code rendered for one recipient, named by a key.

    The content goes out as is. To send a React email, render it to HTML in
    your app first.

    An optional field passed as ``None`` counts as left out.

    A PostHog version that doesn't take a field yet, such as ``cc``, refuses
    the send with an error that names the field in ``EmailError.field``. It
    never drops the field and sends the rest.

    Args:
        to: One recipient email address.
        template_key: Names the email, so its metrics, logs and status group
            under it. Letters, digits, ``-`` and ``_``, at most 400.
        subject: The subject line.
        html: The HTML body. Give ``html``, ``text`` or both.
        text: The plain-text body. Without it, PostHog derives it from
            ``html``. HTML with no text in it, such as a single image, goes out
            without a plain-text part.
        from_: A verified sender, such as ``"Acme <hello@example.com>"``.
        reply_to: One address or a list of addresses. An empty list sends no reply-to.
        cc: One address or a list of addresses that get a visible copy, at
            most 10.
        bcc: One address or a list of addresses that get a hidden copy, at
            most 10.
        attachments: Files sent with the email: at most 10 files and 40 MB
            per message after Base64 encoding, about 29 MB of files. The
            client checks both before any request. It uploads each file that
            PostHog doesn't hold yet, then sends the email. A file the client
            can't send raises :class:`EmailError` with ``code``
            ``invalid_attachment``.
        capture_engagement: Deprecated, use ``tracking={"engagement": False}``.
            It keeps working, but PostHog refuses a send that sets both
            ``capture_engagement`` and ``tracking``. Captures the email's
            engagement events as events of the recipient. Defaults to
            ``True``. A project whose admin turned engagement capture off
            captures nothing, whatever the send asks. A template made in
            PostHog follows the project's setting, so the template form
            doesn't take it.
        sensitive: Marks the email as sensitive, such as one that carries
            login links, reset tokens or codes. A sensitive email keeps its
            links as they are unless ``tracking`` turns clicks on, leaves its
            subject off engagement events, and keeps its content out of
            PostHog's logs. Without it, a send whose ``template_key`` matches
            a template saved in PostHog follows that template's setting, and
            any other send is sensitive. The template form doesn't take it.
        tracking: What PostHog tracks for this email. Without it, PostHog
            counts opens with its open pixel, captures engagement events, and
            counts clicks only when the email isn't sensitive. ``True`` turns
            on opens, clicks and engagement events. ``False`` turns off all
            tracking, including kinds PostHog adds later: PostHog can't count
            the email's opens or clicks, and captures no engagement events.
            An :class:`EmailTracking` dict turns each kind on or off, and a
            key you leave out keeps its default. Turn clicks on for a
            sensitive email only when its links are safe to send through
            PostHog's click tracking. The template form doesn't take it.
        headers: From SDK 8.10.0. Email headers that PostHog puts on the email
            itself, not on the HTTP request, as a mapping of header names to
            string values. PostHog takes at most 8: ``In-Reply-To``,
            ``References``, ``List-Unsubscribe``, ``List-Unsubscribe-Post``,
            ``List-Id``, and any ``X-`` header except ``X-PostHog-`` and
            ``X-SES-`` ones. A name is letters, digits and ``-``, at most 77,
            and appears once regardless of case. A value is 1 to 870 ASCII
            characters with no control characters, such as line breaks or
            tabs. Only an ``X-`` header takes non-ASCII text, at most 200
            UTF-8 bytes. A header that PostHog sets itself, such as
            ``List-Unsubscribe`` on a marketing email, keeps PostHog's value.
            PostHog refuses any other header with ``invalid_header``. The
            client checks only that it is a mapping, and leaves an empty one
            out.
        tags: From SDK 8.10.0. Names and values that PostHog adds to the
            email's events as ``$email_tags``, such as ``{"plan": "pro"}``,
            for a breakdown on ``properties.$email_tags.plan``. PostHog takes
            at most 10. A name is 1 to 64 letters, digits, ``_`` and ``-``,
            and starts with a letter or digit. A value is 1 to 256 of the same
            characters. PostHog refuses any other tag with ``invalid_tag``.
            The client checks only that it is a mapping, and leaves an empty
            one out.
        distinct_id: The recipient's distinct ID in your product.
        idempotency_key: 1 to 255 visible ASCII characters. Template sends
            and code sends share one set of keys: a key already used for
            another email, or for a ``template_id`` send, raises
            ``idempotency_key_reused``. A retry with the same key returns the
            first send's result, also when its workflow was paused since.
        max_retries: Overrides the client's maximum number of retries for this
            send. ``0`` turns retries off.
        scheduled_at: When to send the email, up to 7 days ahead, on PostHog
            Cloud only. See :meth:`Emails.send`.
    """

    template_key: str
    subject: str
    html: NotRequired[Optional[str]]
    text: NotRequired[Optional[str]]
    from_: NotRequired[Optional[str]]
    reply_to: NotRequired[Optional[Union[str, Sequence[str]]]]
    cc: NotRequired[Optional[Union[str, Sequence[str]]]]
    bcc: NotRequired[Optional[Union[str, Sequence[str]]]]
    attachments: NotRequired[Optional[Sequence[EmailAttachment]]]
    capture_engagement: NotRequired[Optional[bool]]
    sensitive: NotRequired[Optional[bool]]
    tracking: NotRequired[Optional[Union[bool, EmailTracking]]]
    headers: NotRequired[Optional[Mapping[str, str]]]
    tags: NotRequired[Optional[Mapping[str, str]]]


_ATTACHMENT_FIELDS = frozenset(EmailAttachment.__annotations__)
_OPTIONAL_CODE_FIELDS = frozenset(
    {
        "html",
        "text",
        "from_",
        "reply_to",
        "cc",
        "bcc",
        "attachments",
        "capture_engagement",
        "scheduled_at",
        "sensitive",
        "tracking",
        "headers",
        "tags",
    }
)


@dataclass(frozen=True)
class EmailStatus:
    """What happened to an email that ``send()`` queued.

    ``status`` is one of:

    - ``scheduled``: the email waits for its ``scheduled_at``.
    - ``queued``: the email waits to go out.
    - ``sent``: PostHog handed the email to the email provider.
    - ``failed``: the email was not sent, and ``reason`` says why.
    - ``delivered``: the recipient's mail server accepted the email.
    - ``bounced`` and ``complained``: the recipient's mail provider reported
      them after delivery.

    Later SDK versions can see values this list does not have yet.
    ``reason`` says why a failed email was not sent, such as
    ``provider_error`` or ``recipient_suppressed``, or gives the bounce type of
    a bounced email: ``hard``, ``soft`` or ``unknown``. It is ``None`` otherwise.

    Attributes:
        id: The email's message ID.
        status: Where the email is now, one of the values above.
        created_at: When PostHog queued the email.
        status_at: When the email reached its current status.
        reason: Why a failed email was not sent, or a bounced email's bounce type.
    """

    id: str
    status: str
    created_at: datetime
    status_at: datetime
    reason: Optional[str] = None


class BatchRecipient(TypedDict):
    """One recipient of :meth:`Emails.batch`. Each gets its own email.

    Args:
        to: The recipient's email address.
        distinct_id: The recipient's distinct ID in your product.
        idempotency_key: 1 to 255 visible ASCII characters, a different one
            for each recipient of the call. Without it, the client makes one
            that covers its own retries but not a second call, so pass keys
            you store when a batch may be cut off and run again: a rerun
            within 24 hours replays the emails that went out instead of
            sending them twice. A single send and a batch recipient with the
            same key and the same email replay each other. Never
            reuse a key for another email: PostHog refuses a key it saw
            with a different recipient, template or data with
            ``idempotency_key_reused``, but two such sends at the same moment
            can both read ``queued`` while only one email goes out.
        template_data: Only with ``template_id``: values for this recipient,
            merged over the batch's ``template_data``. A top-level key set here
            replaces the same key there.
    """

    to: str
    distinct_id: NotRequired[Optional[str]]
    idempotency_key: NotRequired[Optional[str]]
    template_data: NotRequired[Optional[Mapping[str, Any]]]


class _BatchArgs(TypedDict):
    recipients: Sequence[BatchRecipient]
    max_retries: NotRequired[Optional[int]]


class TemplateBatchArgs(_BatchArgs):
    """A batch of an email template made in PostHog, named by its ID.

    Args:
        recipients: 1 to 100 recipients, sent in one request.
        template_id: The UUID of a template made transactional in PostHog.
        template_data: Values for the template's ``{{ variables.* }}``
            placeholders, shared by every recipient.
        max_retries: Overrides the client's maximum number of retries for
            the batch request. ``0`` turns retries off.
    """

    template_id: Union[str, UUID]
    template_data: NotRequired[Optional[Mapping[str, Any]]]


class CodeBatchArgs(_BatchArgs):
    """A batch of email content your code rendered, the same for every recipient.

    Takes the fields of :class:`CodeEmailArgs` but ``to``, ``distinct_id``,
    ``idempotency_key``, ``cc``, ``bcc``, ``attachments`` and
    ``scheduled_at``. A recipient can't carry ``template_data``: send
    personalized content with a ``template_id`` batch, or with
    :meth:`Emails.send`.
    """

    template_key: str
    subject: str
    html: NotRequired[Optional[str]]
    text: NotRequired[Optional[str]]
    from_: NotRequired[Optional[str]]
    reply_to: NotRequired[Optional[Union[str, Sequence[str]]]]
    capture_engagement: NotRequired[Optional[bool]]
    sensitive: NotRequired[Optional[bool]]
    tracking: NotRequired[Optional[Union[bool, EmailTracking]]]


_BATCH_RECIPIENT_FIELDS = frozenset(BatchRecipient.__annotations__)


BatchStatus = Literal["queued", "failed", "unconfirmed"]


@dataclass(frozen=True)
class BatchEmailResult:
    """What happened to one recipient of :meth:`Emails.batch`.

    ``status`` is one of:

    - ``queued``: PostHog accepted the email. Read its status with
      :meth:`Emails.get` to see whether it went out.
    - ``failed``: PostHog didn't queue the email, and ``error`` says why.
    - ``unconfirmed``: the client can't tell whether PostHog queued the
      email, such as after a lost answer, or a refusal that came after an
      attempt got no answer. It may still go out. Send it again with the same
      ``idempotency_key`` within 24 hours of the first request that used it,
      so it goes out once.

    Attributes:
        index: The recipient's position in ``recipients``.
        to: The recipient's email address.
        idempotency_key: The recipient's key, given or made by the client.
        status: One of the values above.
        message_id: The email's message ID, when PostHog named it.
        replayed: ``True`` when an earlier send with the same key had already
            queued the email, so no new email was sent.
        error: Why the email is not ``queued``. For an ``unconfirmed``
            email, ``message`` says PostHog didn't confirm it and it may
            still go out, ``code`` and ``status_code`` are the last answer's,
            and ``fix`` says to send it again with the same key.
    """

    index: int
    to: str
    idempotency_key: str
    status: BatchStatus
    message_id: Optional[str] = None
    replayed: bool = False
    error: Optional[EmailError] = None


@dataclass(frozen=True)
class SendBatchResult:
    """The answer to :meth:`Emails.batch`.

    Attributes:
        results: One result per recipient, in the order of ``recipients``.
        warnings: Warnings PostHog returned about the batch, each once.
    """

    results: tuple[BatchEmailResult, ...]
    warnings: tuple[EmailWarning, ...] = ()


class EmailBatchError(EmailError):
    """The request of :meth:`Emails.batch` failed as a whole.

    The fields describe that request's error. ``results`` holds every
    recipient, as ``failed``, or as ``unconfirmed`` when an attempt got no
    answer and may have queued them, or PostHog answered 409 with a code other
    than ``batch_unavailable``. Then ``message`` says some emails may still
    go out, whatever PostHog answered last, and ``fix`` says to send each
    recipient again with the same key and read each recipient's result.

    Attributes:
        results: One result per recipient, in the order of ``recipients``.
    """

    def __init__(
        self,
        error: EmailError,
        results: tuple[BatchEmailResult, ...],
    ) -> None:
        super().__init__(
            name=error.name,
            code=error.code,
            message=error.message,
            status_code=error.status_code,
            why=error.why,
            fix=error.fix,
            docs_url=error.docs_url,
            field=error.field,
            retry_after=error.retry_after,
        )
        self.results = results


@dataclass(frozen=True)
class _File:
    sha256: str
    content: bytes
    first_attachment_index: int

    @property
    def size(self) -> int:
        return len(self.content)


@dataclass(frozen=True)
class _Upload:
    file: _File
    url: str
    method: str
    headers: dict[str, str]


@dataclass(frozen=True)
class _PreparedSend:
    path: str
    body: bytes
    idempotency_key: str
    max_retries: Optional[int] = None
    files: tuple[_File, ...] = ()
    scheduled_at: Optional[datetime] = None
    caller_set_key: bool = False


def _prepare(args: Mapping[str, Any]) -> _PreparedSend:
    is_template_form = "template_id" in args
    if is_template_form == ("template_key" in args):
        raise TypeError("Pass either template_id or template_key.")
    form = TemplateEmailArgs if is_template_form else CodeEmailArgs
    unexpected = sorted(set(args) - set(form.__annotations__))
    if unexpected:
        raise TypeError(
            f"send() got arguments that the {'template' if is_template_form else 'code'} "
            f"form doesn't take: {', '.join(unexpected)}."
        )
    if "to" not in args:
        raise TypeError("send() is missing the argument to.")
    scheduled_at = _requested_time(args.get("scheduled_at"))
    if is_template_form:
        return _prepare_send(
            args["to"],
            args["template_id"],
            args.get("template_data"),
            args.get("distinct_id"),
            args.get("idempotency_key"),
            args.get("max_retries"),
            scheduled_at,
        )
    return _prepare_code_send(args, scheduled_at)


def _prepare_code_send(
    args: Mapping[str, Any], scheduled_at: Optional[datetime]
) -> _PreparedSend:
    args = {
        name: value
        for name, value in args.items()
        if value is not None or name not in _OPTIONAL_CODE_FIELDS
    }
    if "subject" not in args:
        raise TypeError("send() is missing the argument subject.")
    to, distinct_id, idempotency_key = _recipient(
        args["to"], args.get("distinct_id"), args.get("idempotency_key")
    )
    max_retries = _retry_limit(args.get("max_retries"))
    template_key = args["template_key"]
    if not isinstance(template_key, str) or not _TEMPLATE_KEY.fullmatch(template_key):
        raise ValueError(
            "template_key can only have letters, digits, hyphens (-) and underscores (_), at most 400."
        )
    content = _code_content(args)

    references, files = _attachments(args.get("attachments", []), content)

    payload: dict[str, Any] = {"to": to, "template_key": template_key, **content}
    if distinct_id is not None:
        payload["distinct_id"] = distinct_id
    payload.update(_sender(args))
    if references:
        payload["attachments"] = references
    payload.update(_schedule_field(scheduled_at))
    return _PreparedSend(
        path=_SEND_PATH,
        body=_encode(payload),
        idempotency_key=idempotency_key,
        max_retries=max_retries,
        files=_each_file_once(files),
        scheduled_at=scheduled_at,
        caller_set_key=args.get("idempotency_key") is not None,
    )


def _code_content(args: Mapping[str, Any], method: str = "send") -> dict[str, str]:
    content = {"subject": _nonempty_text(args, "subject")}
    content.update(
        {field: _string(args, field) for field in ("html", "text") if field in args}
    )
    if "html" not in content and "text" not in content:
        raise TypeError(f"{method}() needs html, text or both.")
    if not (content.get("html") or content.get("text")):
        raise ValueError("html or text must be a nonempty string.")

    return content


def _sender(args: Mapping[str, Any]) -> dict[str, Any]:
    sender: dict[str, Any] = {}
    if "from_" in args:
        sender["from"] = _nonempty_text(args, "from_")
    for field in ("reply_to", "cc", "bcc"):
        addresses = _addresses(field, args[field]) if field in args else []
        if addresses:
            sender[field] = addresses
    for flag in ("capture_engagement", "sensitive"):
        if flag in args:
            if not isinstance(args[flag], bool):
                raise TypeError(f"{flag} must be True or False.")
            sender[flag] = args[flag]
    if "tracking" in args:
        sender["tracking"] = _tracking(args["tracking"])
    for field in ("headers", "tags"):
        if field in args:
            if not isinstance(args[field], Mapping):
                raise TypeError(f"{field} must be a mapping of names to values.")
            if args[field]:
                sender[field] = dict(args[field])
    return sender


def _tracking(value: Any) -> Union[bool, dict[str, Any]]:
    if isinstance(value, bool):
        return value
    if isinstance(value, Mapping):
        return dict(value)
    raise TypeError(
        "tracking must be True, False or a dict of opens, clicks and engagement."
    )


def _addresses(field: str, value: Any) -> list[str]:
    addresses = [value] if isinstance(value, str) else value
    if not isinstance(addresses, Sequence) or not all(
        isinstance(address, str) for address in addresses
    ):
        raise TypeError(f"{field} must be one address or a list of addresses.")
    if not all(address.strip() for address in addresses):
        raise ValueError(f"{field} must not hold a blank address.")
    return list(addresses)


def _each_file_once(files: Sequence[_File]) -> tuple[_File, ...]:
    by_hash: dict[str, _File] = {}
    for file in files:
        by_hash.setdefault(file.sha256, file)
    return tuple(by_hash.values())


def _invalid_attachment(message: str, field: str) -> EmailError:
    return EmailError(
        name="validation_error",
        code="invalid_attachment",
        message=message,
        field=field,
    )


def _attachments(
    attachments: Any, content: Mapping[str, str]
) -> tuple[list[dict[str, str]], tuple[_File, ...]]:
    if isinstance(
        attachments, (str, bytes, bytearray, memoryview, Mapping)
    ) or not isinstance(attachments, Sequence):
        raise _invalid_attachment("attachments must be a list of files.", "attachments")
    if len(attachments) > _MAX_ATTACHMENTS:
        raise _over_the_limit(
            "too_many_attachments",
            f"An email carries at most {_MAX_ATTACHMENTS} files, so no email was sent.",
            fix=f"Send at most {_MAX_ATTACHMENTS} files, and link to any others "
            "from the email body.",
        )
    checked = [
        _checked_attachment(index, file) for index, file in enumerate(attachments)
    ]
    _check_message_size(
        [
            _content_size(f"attachments__{index}", file.get("content"))
            for index, file in enumerate(checked)
        ],
        content,
    )
    prepared = [_attachment(index, file) for index, file in enumerate(checked)]
    return [reference for reference, _ in prepared], tuple(file for _, file in prepared)


def _checked_attachment(index: int, file: Any) -> Mapping[str, Any]:
    field = f"attachments__{index}"
    if not isinstance(file, Mapping):
        raise _invalid_attachment(
            "An attachment is a mapping with filename and content. "
            "Pass the file's bytes as its content.",
            field,
        )
    if "path" in file:
        raise _invalid_attachment(
            "PostHog can't fetch an attachment from a path or URL. "
            "Read the file and pass its bytes as content instead.",
            f"{field}__path",
        )
    unknown = [name for name in file if name not in _ATTACHMENT_FIELDS]
    if unknown:
        raise _invalid_attachment(
            "An attachment takes filename, content, content_type and content_id, "
            f"not {unknown[0]}.",
            f"{field}__{unknown[0]}",
        )
    if not isinstance(file.get("filename"), str) or not file["filename"]:
        raise _invalid_attachment(
            "An attachment needs a filename, such as 'invoice.pdf'.",
            f"{field}__filename",
        )
    for name in ("content_type", "content_id"):
        if name in file and not isinstance(file[name], str):
            raise _invalid_attachment(
                f"An attachment's {name} must be a string.", f"{field}__{name}"
            )
    return file


def _content_size(field: str, content: Any) -> int:
    if isinstance(content, (bytes, bytearray, memoryview)):
        size = memoryview(content).nbytes
    elif isinstance(content, str):
        data_end = len(content)
        while data_end and content[data_end - 1] == "=":
            data_end -= 1
            if len(content) - data_end > 2:
                raise _not_standard_base64(field)
        size = data_end * 3 // 4
    else:
        raise _invalid_attachment(
            "An attachment needs content: bytes or a Base64 string. "
            "Convert a list of byte values with bytes(content).",
            f"{field}__content",
        )
    if not size:
        raise _invalid_attachment(
            "An attachment's content is empty, and an empty file gives the "
            "recipient nothing to open. Leave the file out.",
            f"{field}__content",
        )
    return size


def _attachment(index: int, file: Mapping[str, Any]) -> tuple[dict[str, str], _File]:
    content = _file_bytes(f"attachments__{index}", file["content"])
    sha256 = hashlib.sha256(content).hexdigest()
    reference = {"sha256": sha256, "filename": file["filename"]}
    for name in ("content_type", "content_id"):
        if name in file:
            reference[name] = file[name]
    return reference, _File(
        sha256=sha256, content=content, first_attachment_index=index
    )


def _file_bytes(field: str, content: Union[bytes, bytearray, memoryview, str]) -> bytes:
    if not isinstance(content, str):
        return bytes(content)
    try:
        return base64.b64decode(content, validate=True)
    except (binascii.Error, ValueError):
        raise _not_standard_base64(field) from None


def _not_standard_base64(field: str) -> EmailError:
    return _invalid_attachment(
        "An attachment's content string must be standard Base64 on one line "
        "with its padding, as base64.b64encode gives. Pass the file's bytes "
        "instead, such as text.encode() for text.",
        f"{field}__content",
    )


def _check_message_size(file_sizes: Sequence[int], content: Mapping[str, str]) -> None:
    if (
        file_sizes
        and _estimated_message_bytes(file_sizes, content) > _MAX_MESSAGE_BYTES
    ):
        raise _over_the_limit(
            "message_too_large",
            f"These files make the email larger than {_MESSAGE_LIMIT}, so no email was sent.",
            fix="Send fewer or smaller files, or link to large files from the email body.",
        )


def _over_the_limit(code: str, message: str, *, fix: str) -> EmailError:
    return EmailError(
        name="validation_error",
        code=code,
        message=message,
        why=f"An email carries at most {_MAX_ATTACHMENTS} files and {_MESSAGE_LIMIT}.",
        fix=fix,
        field="attachments",
    )


def _estimated_message_bytes(
    file_sizes: Sequence[int], content: Mapping[str, str]
) -> int:
    html, text = content.get("html") or "", content.get("text") or ""
    body_sizes = [len(body.encode("utf-8")) for body in (html, text or html) if body]
    return (
        _HEADERS_AND_MIME_BOUNDARIES_BYTES
        + sum(_base64_transfer_bytes(size) for size in [*file_sizes, *body_sizes])
        + _encoded_subject_bytes(content["subject"])
    )


def _encoded_subject_bytes(subject: str) -> int:
    return (
        _ceil_div(len(subject.encode("utf-8")), _SUBJECT_BYTES_PER_ENCODED_WORD)
        * _ENCODED_WORD_BYTES
    )


def _base64_transfer_bytes(size: int) -> int:
    return _ceil_div(_ceil_div(size, 3) * 4 * 78, 76)


def _ceil_div(dividend: int, divisor: int) -> int:
    return -(-dividend // divisor)


def _string(args: Mapping[str, Any], name: str) -> str:
    value = args[name]
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string.")
    return value


def _nonempty_text(args: Mapping[str, Any], name: str) -> str:
    value = _string(args, name)
    if not value:
        raise ValueError(f"{name} must not be empty.")
    return value


def _encode(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(
        payload, cls=DatetimeSerializer, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def _prepare_send(
    to: str,
    template_id: Union[str, UUID],
    template_data: Optional[Mapping[str, Any]],
    distinct_id: Optional[str],
    idempotency_key: Optional[str],
    max_retries: Optional[int] = None,
    scheduled_at: Optional[datetime] = None,
) -> _PreparedSend:
    caller_set_key = idempotency_key is not None
    to, distinct_id, idempotency_key = _recipient(to, distinct_id, idempotency_key)
    max_retries = _retry_limit(max_retries)
    template, message_data = _template(template_id, template_data)
    payload: dict[str, Any] = {
        "template_id": template,
        "to": to,
        "message_data": message_data,
    }
    if distinct_id is not None:
        payload["distinct_id"] = distinct_id
    payload.update(_schedule_field(scheduled_at))
    return _PreparedSend(
        path=_SEND_PATH,
        body=json.dumps(payload, cls=DatetimeSerializer).encode("utf-8"),
        idempotency_key=idempotency_key,
        max_retries=max_retries,
        scheduled_at=scheduled_at,
        caller_set_key=caller_set_key,
    )


def _template(template_id: Any, template_data: Any) -> tuple[str, dict[str, Any]]:
    try:
        template_uuid = (
            template_id if isinstance(template_id, UUID) else UUID(template_id)
        )
    except (TypeError, ValueError, AttributeError):
        raise ValueError("template_id must be the template's UUID.") from None
    if template_data is not None and not isinstance(template_data, Mapping):
        raise TypeError("template_data must be a mapping.")
    return str(template_uuid), clean(dict(template_data or {}))


def _recipient(
    to: Any, distinct_id: Any, idempotency_key: Any
) -> tuple[str, Optional[str], str]:
    if not isinstance(to, str):
        raise TypeError("to must be one email address as a string.")
    if not to.strip():
        raise ValueError("to must not be empty.")
    if distinct_id is not None and (
        not isinstance(distinct_id, str) or not distinct_id
    ):
        raise ValueError("distinct_id must be a nonempty string.")
    if idempotency_key is None:
        idempotency_key = str(uuid4())
    elif not isinstance(idempotency_key, str) or not _IDEMPOTENCY_KEY.match(
        idempotency_key
    ):
        raise ValueError(
            "idempotency_key must be 1 to 255 visible ASCII characters without spaces."
        )
    return to, distinct_id, idempotency_key


def _retry_limit(max_retries: Any) -> Optional[int]:
    if max_retries is not None and (
        isinstance(max_retries, bool)
        or not isinstance(max_retries, int)
        or max_retries < 0
    ):
        raise ValueError("max_retries must be a nonnegative integer.")
    return max_retries


_TIME_NEEDS_OFFSET = (
    "scheduled_at must be an ISO 8601 time with a timezone offset, such as "
    "2026-12-01T09:00:00Z or 2026-12-01T09:00:00+02:00."
)


def _requested_time(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.utcoffset() is None:
            raise ValueError(
                "scheduled_at has no timezone, so the email could go out at the wrong "
                "time. Pass an aware datetime, such as "
                "datetime.now(timezone.utc) + timedelta(hours=1)."
            )
        return _ceil_to_millisecond(value)
    if isinstance(value, str):
        parsed = _schedule_time(value)
        if parsed is None:
            raise ValueError(_TIME_NEEDS_OFFSET)
        return _ceil_to_millisecond(parsed)
    raise TypeError(
        "scheduled_at must be an aware datetime or an ISO 8601 string with an offset."
    )


def _ceil_to_millisecond(when: datetime) -> datetime:
    try:
        return _ceil_to_millisecond_in_utc(when)
    except OverflowError:
        raise ValueError(
            "scheduled_at is past the latest time the client can send. "
            "PostHog schedules an email up to 7 days ahead."
        ) from None


def _ceil_to_millisecond_in_utc(when: datetime) -> datetime:
    utc = when.astimezone(timezone.utc)
    plain = datetime(
        utc.year,
        utc.month,
        utc.day,
        utc.hour,
        utc.minute,
        utc.second,
        utc.microsecond,
        tzinfo=timezone.utc,
    )
    nanoseconds = getattr(when, "nanosecond", 0)
    if isinstance(nanoseconds, int) and nanoseconds % 1000:
        plain += timedelta(microseconds=1)
    below_a_millisecond = plain.microsecond % 1000
    if below_a_millisecond:
        plain += timedelta(microseconds=1000 - below_a_millisecond)
    return plain


def _schedule_field(scheduled_at: Optional[datetime]) -> dict[str, str]:
    if scheduled_at is None:
        return {}
    return {
        "scheduled_at": f"{scheduled_at:%Y-%m-%dT%H:%M:%S}."
        f"{scheduled_at.microsecond // 1000:03d}Z"
    }


def _status_path(message_id: Union[str, UUID]) -> str:
    try:
        message_uuid = message_id if isinstance(message_id, UUID) else UUID(message_id)
    except (TypeError, ValueError, AttributeError):
        raise ValueError(
            "message_id must be the message ID that send() returned."
        ) from None
    return _STATUS_PATH.format(message_id=message_uuid)


def _validate_options(
    timeout: float, max_retries: int, migrated_from: Optional[str]
) -> None:
    _validate_timeout(timeout)
    if (
        isinstance(max_retries, bool)
        or not isinstance(max_retries, int)
        or max_retries < 0
    ):
        raise ValueError("max_retries must be a nonnegative integer.")
    if migrated_from is not None and not (
        isinstance(migrated_from, str) and _HEADER_TOKEN.fullmatch(migrated_from)
    ):
        raise ValueError(
            "migrated_from must be visible ASCII characters, such as 'resend'."
        )


def _validate_timeout(timeout: float) -> None:
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or timeout <= 0
    ):
        raise ValueError("timeout must be a finite positive number of seconds.")


def _text(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and value else None


def _error_name(status: Optional[int], code: str) -> str:
    if code == "missing_secret_key" or status == 401:
        return "missing_api_key"
    if status is None:
        return "service_unavailable" if code == "network_error" else "application_error"
    if status in (409, 422):
        return _idempotency_error_name(status, code)
    if status == 429:
        if code in _DAILY_QUOTA_CODES:
            return "daily_quota_exceeded"
        return (
            "monthly_quota_exceeded" if code in _QUOTA_CODES else "rate_limit_exceeded"
        )
    return {
        400: "validation_error",
        403: "invalid_permission",
        404: "not_found",
        503: "service_unavailable",
    }.get(status, "application_error")


def _idempotency_error_name(status: int, code: str) -> str:
    if status == 409:
        return (
            "validation_error"
            if code in ("template_outdated", "batch_unavailable")
            else "concurrent_idempotent_requests"
        )
    # The template send route also answers 422 for send checks such as recipient_suppressed.
    return (
        "invalid_idempotent_request"
        if code == "idempotency_key_reused"
        else "validation_error"
    )


def _sdk_error(code: str, message: str, status: Optional[int] = None) -> EmailError:
    return EmailError(
        name=_error_name(status, code), code=code, message=message, status_code=status
    )


def _retry_after(header: Optional[str]) -> Optional[float]:
    seconds = _parse_retry_after(header)
    if seconds is None or not math.isfinite(seconds):
        return None
    return max(0.0, seconds)


def _json_object(body: bytes) -> dict[str, Any]:
    try:
        payload = json.loads(body)
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _send_parser(prepared: _PreparedSend) -> _Parse[SendEmailResult]:
    scheduled_at = prepared.scheduled_at
    caller_key = prepared.idempotency_key if prepared.caller_set_key else None
    first_attempt = _now()

    def parse(
        status: int, body: bytes, retry_after_header: Optional[str]
    ) -> SendEmailResult:
        fields = _json_object(body)
        if not 200 <= status < 300:
            raise _response_error(fields, status, retry_after_header)
        message_id = _text(fields.get("message_id"))
        if message_id is None:
            raise _sdk_error(
                "api_error", "PostHog answered without a message ID.", status
            )
        result = SendEmailResult(
            id=message_id,
            replayed=fields.get("replayed") is True,
            warnings=_parse_warnings(fields.get("warnings")),
        )
        if scheduled_at is None:
            return result
        if _confirms_schedule(fields, scheduled_at):
            return replace(result, scheduled_at=scheduled_at)
        if _sends_now(fields) and scheduled_at - first_attempt <= _SEND_NOW_LEEWAY:
            return result
        raise _schedule_not_confirmed(message_id, status, caller_key)

    return parse


def _now() -> datetime:
    return datetime.now(timezone.utc)


_SEND_NOW_LEEWAY = timedelta(seconds=60)


def _sends_now(fields: Mapping[str, Any]) -> bool:
    return (
        fields.get("status") == "queued"
        and "scheduled_at" in fields
        and fields["scheduled_at"] is None
    )


def _confirms_schedule(fields: Mapping[str, Any], requested: datetime) -> bool:
    answered = fields.get("scheduled_at")
    return (
        fields.get("status") == "scheduled"
        and isinstance(answered, str)
        and _schedule_time(answered) == requested
    )


def _schedule_not_confirmed(
    message_id: str, status: int, caller_key: Optional[str]
) -> EmailError:
    read = (
        f"Read the email's status with emails.get('{message_id}') before you send "
        "it again. A 404 right after the send means PostHog hasn't recorded its "
        "first status yet, so read again a few seconds later."
    )
    if caller_key is None:
        again = (
            " Don't send the email again: the client made this send's "
            "idempotency_key, so any new send makes a second email."
        )
    else:
        again = (
            f" Any send of it again uses idempotency_key '{caller_key}' and the same "
            "request, within 24 hours of the first request that used that key, so "
            "it can't make a second email. After those 24 hours, read the status "
            "instead: the key no longer guards against a second email."
        )
    return EmailError(
        name="application_error",
        code="schedule_not_confirmed",
        message=f"PostHog accepted email {message_id} without confirming its "
        "scheduled_at, so it may go out at another time.",
        status_code=status,
        fix=read + again,
        field="scheduled_at",
        message_id=message_id,
    )


def _parse_warnings(warnings: Any) -> tuple[EmailWarning, ...]:
    return tuple(
        EmailWarning(
            code=_text(warning.get("code")) or "warning",
            message=_text(warning.get("detail")) or _text(warning.get("message")) or "",
            fix=_text(warning.get("fix")),
        )
        for warning in (warnings if isinstance(warnings, list) else [])
        if isinstance(warning, dict)
    )


def _timestamp(value: Any) -> Optional[datetime]:
    text = _text(value)
    if text is None:
        return None
    try:
        # fromisoformat reads a trailing Z only from Python 3.11.
        return datetime.fromisoformat(
            text[:-1] + "+00:00" if text.endswith("Z") else text
        )
    except ValueError:
        return None


_SCHEDULE_TIME = re.compile(
    r"(?P<date>[0-9]{4}-[0-9]{2}-[0-9]{2})[T ]"
    r"(?P<hour_and_minute>(?:[01][0-9]|2[0-3]):[0-5][0-9])"
    r"(?::(?P<second>[0-5][0-9])(?:[.,](?P<fraction>[0-9]+))?)?"
    r"(?P<offset>Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)


def _schedule_time(text: str) -> Optional[datetime]:
    written = _SCHEDULE_TIME.fullmatch(text)
    if written is None:
        return None
    offset = "+00:00" if written["offset"] == "Z" else written["offset"]
    try:
        return datetime.fromisoformat(
            f"{written['date']}T{written['hour_and_minute']}:"
            f"{written['second'] or '00'}{offset}"
        ) + _fraction_rounded_up(written["fraction"] or "")
    except (ValueError, OverflowError):
        return None


def _fraction_rounded_up(digits: str) -> timedelta:
    microseconds = int(digits[:6].ljust(6, "0"))
    if digits[6:].strip("0"):
        microseconds += 1
    return timedelta(microseconds=microseconds)


def _parse_status_response(
    status: int, body: bytes, retry_after_header: Optional[str]
) -> EmailStatus:
    fields = _json_object(body)
    if not 200 <= status < 300:
        raise _response_error(fields, status, retry_after_header)
    message_id = _text(fields.get("id"))
    delivery_status = _text(fields.get("status"))
    created_at = _timestamp(fields.get("created_at"))
    status_at = _timestamp(fields.get("status_at"))
    if (
        message_id is None
        or delivery_status is None
        or created_at is None
        or status_at is None
    ):
        raise _sdk_error(
            "api_error", "PostHog answered without an email status.", status
        )
    return EmailStatus(
        id=message_id,
        status=delivery_status,
        created_at=created_at,
        status_at=status_at,
        reason=_text(fields.get("reason")),
    )


def _pending_uploads_parser(
    files: Sequence[_File], plain_http_allowed: bool
) -> _Parse[list[_Upload]]:
    def parse(
        status: int, body: bytes, retry_after_header: Optional[str]
    ) -> list[_Upload]:
        fields = _json_object(body)
        if status == 404:
            raise _upload_route_not_found(fields, retry_after_header)
        if not 200 <= status < 300:
            attr = _attachments_field(fields.get("attr"), files)
            raise _response_error({**fields, "attr": attr}, status, retry_after_header)
        slots = fields.get("files")
        if not isinstance(slots, list) or len(slots) != len(files):
            raise _no_upload_slots(status)
        pending = (
            _pending_upload(slot, file, status) for slot, file in zip(slots, files)
        )
        uploads = [upload for upload in pending if upload is not None]
        for upload in uploads:
            if not plain_http_allowed and not upload.url.lower().startswith("https://"):
                raise _upload_url_not_https(upload.file.first_attachment_index, status)
        return uploads

    return parse


def _attachments_field(attr: Any, files: Sequence[_File]) -> Any:
    if not isinstance(attr, str) or not attr.startswith("files"):
        return attr
    index = attr.split("__")[1] if attr.startswith("files__") else ""
    if index.isdigit() and int(index) < len(files):
        return f"attachments__{files[int(index)].first_attachment_index}"
    return "attachments"


def _pending_upload(slot: Any, file: _File, status: int) -> Optional[_Upload]:
    if not isinstance(slot, dict) or slot.get("sha256") != file.sha256:
        raise _no_upload_slots(status)
    if slot.get("status") == "present":
        return None
    url, method, headers = (
        _text(slot.get("url")),
        _text(slot.get("method", "PUT")),
        slot.get("headers"),
    )
    if (
        slot.get("status") != "upload"
        or url is None
        or method is None
        or not isinstance(headers, dict)
        or not all(isinstance(value, str) for value in headers.values())
    ):
        raise _no_upload_slots(status)
    return _Upload(file=file, url=url, method=method, headers=headers)


def _upload_route_not_found(
    fields: Mapping[str, Any], retry_after_header: Optional[str]
) -> EmailError:
    unanswered = {
        "code": "not_found",
        "why": "This PostHog version doesn't take attachments yet, or sending "
        "email from code is off for the project.",
        "fix": "Send the email without attachments, or check that the project "
        "can send email from code.",
    }
    answered = {key: value for key, value in fields.items() if value is not None}
    return _response_error(
        {**unanswered, **answered, "attr": "attachments"}, 404, retry_after_header
    )


def _upload_url_not_https(index: int, status: int) -> EmailError:
    return EmailError(
        name=_error_name(status, "api_error"),
        code="api_error",
        message=f"PostHog named an upload URL that isn't https, so attachments[{index}] "
        "would travel unencrypted. No email was sent.",
        status_code=status,
        why="PostHog's file storage is set up with a plain HTTP URL.",
        fix="Fix the file storage's URL so it uses https. For local development "
        "over plain HTTP, give the client a host that starts with http://.",
        field=f"attachments__{index}",
    )


def _no_upload_slots(status: int) -> EmailError:
    return _sdk_error(
        "api_error", "PostHog answered without an upload slot for each file.", status
    )


def _upload_parser(index: int) -> _Parse[None]:
    def parse(status: int, body: bytes, retry_after_header: Optional[str]) -> None:
        if not 200 <= status < 300:
            raise _upload_error(index, status, body, retry_after_header)

    return parse


def _upload_error(
    index: int, status: int, body: bytes, retry_after_header: Optional[str]
) -> EmailError:
    answer = dict(_STORAGE_ERROR.findall(body.decode("utf-8", "replace")))
    storage_answer = " ".join(filter(None, (f"HTTP {status}", answer.get("Code"))))
    return EmailError(
        name=_storage_error_name(status),
        code="attachment_upload_failed",
        message=f"PostHog's file storage refused the upload of attachments[{index}] "
        f"with {storage_answer}, so no email was sent.",
        status_code=status,
        why=answer.get("Message"),
        fix="Send the email again, which asks for a fresh upload URL. If the "
        "upload keeps failing, check whether a proxy between your app and "
        "PostHog's file storage changes or holds up uploads.",
        field=f"attachments__{index}",
        retry_after=_retry_after(retry_after_header),
    )


def _storage_error_name(status: int) -> str:
    if status == 429:
        return "rate_limit_exceeded"
    if status in _STORAGE_RETRY_STATUSES:
        return "service_unavailable"
    return "application_error"


def _response_error(
    fields: Mapping[str, Any], status: int, retry_after_header: Optional[str]
) -> EmailError:
    code = _text(fields.get("code")) or "api_error"
    return EmailError(
        name=_error_name(status, code),
        code=code,
        message=_text(fields.get("detail")) or f"PostHog answered HTTP {status}.",
        status_code=status,
        why=_text(fields.get("why")),
        fix=_text(fields.get("fix")),
        docs_url=_text(fields.get("docs_url")),
        field=_text(fields.get("attr")),
        retry_after=_retry_after(retry_after_header),
    )


def _held_by_another_request(error: EmailError) -> bool:
    return error.status_code == 409 and error.code in _IN_FLIGHT_CODES


def _is_retryable(error: EmailError) -> bool:
    # A send carries an idempotency key, so a retry can't queue a second email. A status read changes nothing.
    if error.status_code is None:
        return error.code == "network_error"
    if error.code == "attachment_upload_failed":
        return error.status_code in _STORAGE_RETRY_STATUSES
    if error.status_code == 409:
        return _held_by_another_request(error)
    if error.status_code == 429:
        return error.code not in _QUOTA_CODES | _DAILY_QUOTA_CODES
    return error.status_code == 503


def _retry_delay(error: EmailError, attempt: int, max_retries: int) -> Optional[float]:
    if attempt >= max_retries or not _is_retryable(error):
        return None
    # Retrying before a longer Retry-After would break the server's rate limit.
    if error.retry_after is not None and error.retry_after > _MAX_RETRY_DELAY:
        return None
    backoff = min(_MAX_RETRY_DELAY, 2.0**attempt * random.uniform(0.8, 1.2))
    return max(backoff, error.retry_after or 0.0)


def _no_op() -> None:
    pass


def _log_warnings(result: Union[SendEmailResult, SendBatchResult]) -> None:
    for warning in result.warnings:
        log.warning("PostHog email warning %s: %s", warning.code, warning.message)


def _headers(
    secret_key: str,
    migrated_from: Optional[str],
    *,
    has_body: bool = False,
    idempotency_key: Optional[str] = None,
) -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {secret_key}",
        "Accept": "application/json",
        "User-Agent": f"posthog-python/{VERSION}",
    }
    if has_body:
        headers["Content-Type"] = "application/json"
    if idempotency_key is not None:
        headers["Idempotency-Key"] = idempotency_key
    if migrated_from is not None:
        headers["X-PostHog-Migrated-From"] = migrated_from
    return headers


_SEND_NOT_DONE = "no email was sent"
_GET_NOT_DONE = "no email status was read"
_SEND_KEY_NEEDED = "Sending email needs secret_key, a project secret API key with the transactional_email:write scope."
_GET_KEY_NEEDED = (
    "Reading an email status needs secret_key, a project secret API key with the "
    "transactional_email:read or transactional_email:write scope."
)
_ResultT = TypeVar("_ResultT")
_Parse = Callable[[int, bytes, Optional[str]], _ResultT]


class _BearerAuth(requests.auth.AuthBase):
    def __init__(self, headers: dict[str, str]) -> None:
        self._headers = headers

    def __call__(self, request: requests.PreparedRequest) -> requests.PreparedRequest:
        # Setting auth explicitly stops requests from substituting .netrc credentials.
        request.headers.update(self._headers)
        return request


def _storage_unreachable(index: int, exc: Exception) -> EmailError:
    return EmailError(
        name="service_unavailable",
        code="network_error",
        message=f"PostHog's file storage didn't answer the upload of attachments[{index}] "
        f"({type(exc).__name__}), so no email was sent.",
        fix="Send the email again. If it keeps failing, check that your network "
        "lets the app reach PostHog's file storage.",
        field=f"attachments__{index}",
    )


def _files_body(files: Sequence[_File]) -> bytes:
    return _encode(
        {"files": [{"sha256": file.sha256, "size": file.size} for file in files]}
    )


@dataclass(frozen=True)
class _BatchMember:
    index: int
    to: str
    idempotency_key: str
    wire: dict[str, Any]


def _prepare_batch(args: Mapping[str, Any]) -> _BatchRun:
    is_template_form = "template_id" in args
    if is_template_form == ("template_key" in args):
        raise TypeError("Pass either template_id or template_key.")
    form = TemplateBatchArgs if is_template_form else CodeBatchArgs
    unexpected = sorted(set(args) - set(form.__annotations__))
    if unexpected:
        raise TypeError(
            f"batch() got arguments that the {'template' if is_template_form else 'code'} "
            f"form doesn't take: {', '.join(unexpected)}. A batch takes no scheduled_at, "
            "cc, bcc or attachments, and each recipient's to goes in recipients."
        )
    if "recipients" not in args:
        raise TypeError("batch() is missing the argument recipients.")
    max_retries = _retry_limit(args.get("max_retries"))
    shared = (
        _template_batch_email(args) if is_template_form else _code_batch_email(args)
    )
    members = _batch_members(args["recipients"], is_template_form)
    return _BatchRun(shared, members, max_retries)


def _template_batch_email(args: Mapping[str, Any]) -> dict[str, Any]:
    template, message_data = _template(args["template_id"], args.get("template_data"))
    return {"template_id": template, "message_data": message_data}


def _code_batch_email(args: Mapping[str, Any]) -> dict[str, Any]:
    args = {
        name: value
        for name, value in args.items()
        if value is not None or name not in _OPTIONAL_CODE_FIELDS
    }
    if "subject" not in args:
        raise TypeError("batch() is missing the argument subject.")
    template_key = args["template_key"]
    if not isinstance(template_key, str) or not _TEMPLATE_KEY.fullmatch(template_key):
        raise ValueError(
            "template_key can only have letters, digits, hyphens (-) and underscores (_), at most 400."
        )
    return {
        "template_key": template_key,
        **_code_content(args, "batch"),
        **_sender(args),
    }


def _batch_members(recipients: Any, is_template_form: bool) -> list[_BatchMember]:
    if isinstance(recipients, (str, bytes, Mapping)) or not isinstance(
        recipients, Sequence
    ):
        raise TypeError("recipients must be a list of recipients, each a dict with to.")
    if not recipients:
        raise ValueError("recipients must hold at least one recipient.")
    if len(recipients) > _BATCH_MAX_RECIPIENTS:
        raise ValueError(
            f"A batch takes at most {_BATCH_MAX_RECIPIENTS} recipients, and recipients "
            f"holds {len(recipients)}, so no email was sent. Split them into batches "
            f"of at most {_BATCH_MAX_RECIPIENTS}."
        )
    first_with_key: dict[str, int] = {}
    members = []
    for index, recipient in enumerate(recipients):
        where = f"recipients[{index}]"
        if not isinstance(recipient, Mapping) or "to" not in recipient:
            raise TypeError(
                f"{where} must be a dict with to, such as {{'to': 'user@example.com'}}."
            )
        unknown = sorted(set(recipient) - _BATCH_RECIPIENT_FIELDS)
        if unknown:
            raise TypeError(
                f"{where} takes only to, distinct_id, idempotency_key and template_data, "
                f"not {', '.join(unknown)}."
            )
        try:
            to, distinct_id, key = _recipient(
                recipient["to"],
                recipient.get("distinct_id"),
                recipient.get("idempotency_key"),
            )
        except (TypeError, ValueError) as exc:
            raise type(exc)(f"{where}: {exc}") from None
        wire: dict[str, Any] = {"to": to, "idempotency_key": key}
        if distinct_id is not None:
            wire["distinct_id"] = distinct_id
        data = recipient.get("template_data")
        if data is not None:
            if not is_template_form:
                raise TypeError(
                    f"{where} has template_data, but a batch with template_key sends the same "
                    "content to every recipient. Send personalized content with a template_id "
                    "batch or with send()."
                )
            if not isinstance(data, Mapping):
                raise TypeError(f"{where}: template_data must be a mapping.")
            wire["message_data"] = clean(dict(data))
        first = first_with_key.setdefault(key, index)
        if first != index:
            raise ValueError(
                f"recipients[{index}] has the same idempotency_key as recipients[{first}]. "
                "Give each recipient its own key."
            )
        members.append(_BatchMember(index, to, key, wire))
    return members


_BATCH_NOT_FOUND = {
    True: (
        "PostHog found no template with this template_id, or batch sends aren't "
        "available for this project",
        "Check template_id. If it's right, send each recipient on its own with "
        "send() and its idempotency_key until batch sends are available.",
    ),
    False: (
        "Batch sends or sending from code aren't available for this project",
        "If the project can send email from code, send each recipient on its own "
        "with send() and its idempotency_key until batch sends are available.",
    ),
}


def _batch_not_found(template_form: bool) -> dict[str, str]:
    cause, fix = _BATCH_NOT_FOUND[template_form]
    return {
        "code": "not_found",
        "detail": cause + ", so PostHog sent no email of this request.",
        "fix": fix,
    }


def _said(value: Any) -> Optional[str]:
    text = _text(value)
    return text if text and text.strip() else None


def _readable_code(fields: Mapping[str, Any]) -> Optional[str]:
    return _said(fields.get("code"))


def _batch_response_error(
    fields: Mapping[str, Any],
    status: int,
    retry_after_header: Optional[str],
    recipient_count: int,
    template_form: bool,
) -> EmailError:
    fields = {key: value for key, value in fields.items() if value is not None}
    code = _readable_code(fields)
    if (
        status == 404
        and code in (None, "not_found", "api_error")
        and not _text(fields.get("attr"))
    ):
        fields = _batch_not_found(template_form)
    if status == 413 and not code:
        fields = {**fields, "code": "content_too_large"}
    if status == 413 and not _said(fields.get("fix")):
        fields = {
            **fields,
            "fix": "Split the recipients into smaller batches and send each with batch()."
            if recipient_count > 1
            else "Send less template_data or content for this recipient.",
        }
    if fields.get("code") == "batch_unavailable":
        fields = {
            **fields,
            "fix": "Until batch sends are on for the project, send each email the "
            "batch didn't queue with send() and its recipient's idempotency_key.",
        }
    return _response_error(fields, status, retry_after_header)


def _slot_error(error: Any, message_id: Optional[str]) -> EmailError:
    if not isinstance(error, dict):
        return EmailError(
            name="application_error",
            code="api_error",
            message="PostHog answered without a readable result for this email, so it may still go out.",
            message_id=message_id,
        )
    code = _said(error.get("code")) or "api_error"
    status = error.get("status")
    status_code = (
        status if isinstance(status, int) and not isinstance(status, bool) else None
    )
    return EmailError(
        name=_error_name(status_code, code),
        code=code,
        message=_text(error.get("detail"))
        or f"PostHog didn't queue this email: {code}.",
        status_code=status_code,
        message_id=message_id,
    )


_SEND_AGAIN = (
    "Send it again with the same idempotency_key within 24 hours of the first request "
    "that used it, so it goes out once."
)


_SEND_EACH_AGAIN = (
    "Send each recipient again with the same idempotency_key within 24 hours of the "
    "first request that used it, so each email goes out once, and read each "
    "recipient's result."
)


def _unconfirmed(message_id: Optional[str], cause: EmailError) -> EmailError:
    return EmailError(
        name=cause.name,
        code=cause.code,
        message="PostHog didn't confirm this email, so it may still go out.",
        status_code=cause.status_code,
        fix=_SEND_AGAIN,
        docs_url=cause.docs_url,
        field=cause.field,
        retry_after=cause.retry_after,
        message_id=message_id,
    )


class _BatchRun:
    """The one request of a batch call, and what PostHog answered for each recipient."""

    def __init__(
        self,
        shared: Mapping[str, Any],
        members: list[_BatchMember],
        max_retries: Optional[int],
    ) -> None:
        self.members = members
        self.max_retries = max_retries
        self.body = _encode(
            {**shared, "recipients": [member.wire for member in members]}
        )
        self.results: tuple[BatchEmailResult, ...] = ()
        self.warnings: list[EmailWarning] = []
        self.maybe_queued = False
        self.template_form = "template_id" in shared

    def _result(
        self, member: _BatchMember, status: BatchStatus, **fields: Any
    ) -> BatchEmailResult:
        return BatchEmailResult(
            index=member.index,
            to=member.to,
            idempotency_key=member.idempotency_key,
            status=status,
            **fields,
        )

    def lost(self) -> None:
        """An attempt got no usable answer, so it may have queued every recipient."""
        self.maybe_queued = True

    def answer(
        self,
        status: int,
        body: bytes,
        retry_after_header: Optional[str],
    ) -> None:
        fields = _json_object(body)
        if not 200 <= status < 300:
            failure = _batch_response_error(
                fields,
                status,
                retry_after_header,
                len(self.members),
                self.template_form,
            )
            unsettled_conflict = (
                status == 409 and _readable_code(fields) != "batch_unavailable"
            )
            if status >= 500 or unsettled_conflict:
                self.lost()
            raise failure
        slots = fields.get("results")
        if not isinstance(slots, list) or len(slots) != len(self.members):
            self.lost()
            raise _sdk_error(
                "api_error",
                "PostHog answered the batch without a result for each recipient.",
                status,
            )
        self.results = tuple(
            self._settle(member, slot if isinstance(slot, dict) else {})
            for member, slot in zip(self.members, slots)
        )
        for warning in _parse_warnings(fields.get("warnings")):
            if warning not in self.warnings:
                self.warnings.append(warning)

    def _settle(
        self, member: _BatchMember, slot: Mapping[str, Any]
    ) -> BatchEmailResult:
        message_id = _text(slot.get("message_id"))
        error = slot.get("error")
        if error is None and slot.get("status") == "queued" and message_id:
            return self._result(
                member,
                "queued",
                message_id=message_id,
                replayed=slot.get("replayed") is True,
            )
        answer = _slot_error(error, message_id)
        if self.maybe_queued or answer.code in _UNCONFIRMED_SLOT_CODES:
            return self._result(
                member,
                "unconfirmed",
                message_id=message_id,
                error=_unconfirmed(message_id, answer),
            )
        return self._result(member, "failed", message_id=message_id, error=answer)

    def result(self) -> SendBatchResult:
        return SendBatchResult(results=self.results, warnings=tuple(self.warnings))

    def failure(self, error: EmailError) -> EmailBatchError:
        """The request failed as a whole, so every recipient shares its error."""
        if self.maybe_queued:
            results = tuple(
                self._result(member, "unconfirmed", error=_unconfirmed(None, error))
                for member in self.members
            )
            error = EmailError(
                name=error.name,
                code=error.code,
                message="PostHog didn't confirm this batch, so some of its emails "
                "may still go out.",
                status_code=error.status_code,
                fix=_SEND_EACH_AGAIN,
                docs_url=error.docs_url,
                field=error.field,
                retry_after=error.retry_after,
            )
        else:
            results = tuple(
                self._result(member, "failed", error=error) for member in self.members
            )
        return EmailBatchError(error, results)


class _EmailsBase:
    def __init__(
        self,
        secret_key: Optional[str],
        *,
        host: Optional[str],
        timeout: float,
        max_retries: int,
        disabled: bool,
        migrated_from: Optional[str],
    ) -> None:
        _validate_options(timeout, max_retries, migrated_from)
        self.secret_key = secret_key.strip() if isinstance(secret_key, str) else None
        self.host = determine_app_host(host)
        self.timeout = timeout
        self.max_retries = max_retries
        self.disabled = disabled
        self.migrated_from = migrated_from
        self._parent_disabled: Callable[[], bool] = lambda: False
        self._admit: Callable[[], Optional[Callable[[], None]]] = lambda: _no_op
        self._host_error: Optional[str] = None

    def _is_disabled(self) -> bool:
        return self.disabled or self._parent_disabled()

    def _start(self, not_done: str) -> Callable[[], None]:
        if self._is_disabled():
            raise _sdk_error(
                "client_disabled", f"The PostHog client is disabled, so {not_done}."
            )
        finish = self._admit()
        if finish is None:
            raise _sdk_error(
                "client_closed", f"The PostHog client is shut down, so {not_done}."
            )
        return finish

    def _still_admitted(self) -> bool:
        finish = self._admit()
        if finish is None:
            return False
        finish()
        return True

    def _retry_while_admitted(self) -> Callable[[], None]:
        """Before each retry of a batch request, stop when the client shut down."""
        attempts = 0

        def check() -> None:
            nonlocal attempts
            attempts += 1
            if attempts > 1 and not self._still_admitted():
                raise _sdk_error(
                    "client_closed",
                    "The PostHog client is shut down, so it didn't retry the "
                    "batch request.",
                )

        return check

    def _secret_key(self, key_needed: str) -> str:
        if self._host_error:
            raise _sdk_error("missing_app_host", self._host_error)
        if not self.secret_key:
            raise _sdk_error("missing_secret_key", key_needed)
        return self.secret_key

    def _batch_timeout(self) -> float:
        return max(float(self.timeout), _BATCH_ATTEMPT_TIMEOUT)

    def _check_schedulable(self, prepared: _PreparedSend) -> None:
        if prepared.scheduled_at is None or self.host in (
            US_APP_ENDPOINT,
            EU_APP_ENDPOINT,
        ):
            return
        raise EmailError(
            name="application_error",
            code="scheduling_requires_cloud",
            message="Scheduled sends work only on PostHog Cloud (us.posthog.com or "
            f"eu.posthog.com), and this client sends to {_without_credentials(self.host)}, "
            "so no email was sent.",
            why="A PostHog that doesn't schedule emails would send this one at once.",
            fix="Send without scheduled_at, or send through PostHog Cloud's app host. "
            "A reverse proxy or custom domain can't schedule emails yet.",
            field="scheduled_at",
        )


def _without_credentials(host: str) -> str:
    try:
        parts = urlsplit(host)
    except ValueError:
        return "its app host"
    if "@" not in parts.netloc:
        return host
    return parts._replace(netloc=parts.netloc.rsplit("@", 1)[1]).geturl()


class Emails(_EmailsBase):
    """Sends transactional email from PostHog email templates or from content in your code.

    ``host`` is your PostHog app host. PostHog Cloud ingestion hosts map to the
    app host, so ``us.i.posthog.com`` sends to ``us.posthog.com``. Any other
    host is used as given, so for a self-hosted PostHog pass its app URL, never
    a proxy that must not see the secret key. From SDK 8.0.2, a self-hosted
    PostHog must be from 2026-11-18 or later. Older PostHog versions answer
    every email call with a 404, which raises ``not_found``.

    Retries: a send retries up to ``max_retries`` times after a network error,
    a 409 ``idempotency_key_in_flight``, a 429 other than ``quota_limited`` or
    ``upload_quota_exceeded``, or a 503. It waits about 1 second, then 2,
    doubling to at most 30, or the server's ``Retry-After`` when that is
    longer. A ``Retry-After`` over 30 seconds raises at once. Every attempt
    sends the same idempotency key, so a retry never sends the email twice. An
    attachment upload also retries a 429, 500, 502, 503 or 504 from the file
    storage, and ``get`` retries like a send. Set ``max_retries=0`` when a job
    runner already retries the send.

    ``timeout`` is in seconds, per request. Pass ``session`` to send through
    your own ``requests.Session``, for example a test double.
    ``migrated_from``, such as ``"resend"``, tells PostHog which provider your
    sends came from.
    """

    def __init__(
        self,
        secret_key: Optional[str],
        *,
        host: Optional[str] = None,
        timeout: float = 15,
        max_retries: int = 2,
        disabled: bool = False,
        session: Optional[requests.Session] = None,
        migrated_from: Optional[str] = None,
    ) -> None:
        super().__init__(
            secret_key,
            host=host,
            timeout=timeout,
            max_retries=max_retries,
            disabled=disabled,
            migrated_from=migrated_from,
        )
        self._session: Optional[requests.Session] = session
        self._owns_session = session is None
        self._session_lock = threading.Lock()

    @overload
    def send(self, **kwargs: Unpack[TemplateEmailArgs]) -> SendEmailResult: ...

    @overload
    def send(self, **kwargs: Unpack[CodeEmailArgs]) -> SendEmailResult: ...

    def send(self, **kwargs: Any) -> SendEmailResult:
        """Queue one email, from a template in PostHog or from content in your code.

        Pass exactly one form. The template form, from SDK 7.81.0, names a
        template made in PostHog with ``template_id``. The code form, from SDK
        7.84.0, names the email with ``template_key`` and passes ``subject``
        and ``html``, ``text`` or both: see :class:`CodeEmailArgs` for each of
        its fields in full. Use SDK 8.0.2 or later, because earlier versions
        call ``/api/projects/@current/...`` paths, which PostHog is removing.

        Args:
            to: Required. One recipient email address.
            template_id: Required in the template form. The UUID of a template
                made transactional in PostHog.
            template_data: Template form. Values for the template's
                ``{{ variables.* }}`` placeholders. Values are encoded the way
                capture encodes properties.
            template_key: Required in the code form. Names the email, so its
                metrics, logs and status group under it.
            subject: Required in the code form. The subject line.
            html: Code form. The HTML body. Give ``html``, ``text`` or both.
            text: Code form. The plain-text body. Without it, PostHog derives
                it from ``html``.
            from_: Code form. A verified sender. The underscore avoids the
                ``from`` keyword.
            reply_to: Code form. One address or a list of addresses.
            cc: Code form, from SDK 7.91.0. One address or a list, at most 10.
            bcc: Code form, from SDK 7.91.0. One address or a list, at most 10.
            attachments: Code form, from SDK 7.91.0. A list of
                :class:`EmailAttachment` dicts, at most 10 files.
            sensitive: Code form, from SDK 7.89.0. Marks an email that carries
                login links, reset tokens or codes.
            tracking: Code form, from SDK 7.89.0. ``True``, ``False`` or an
                :class:`EmailTracking` dict.
            capture_engagement: Code form. Deprecated, use
                ``tracking={"engagement": False}``.
            headers: Code form, from SDK 8.10.0. Email headers for the email
                itself, as a mapping of names to string values: at most 8,
                ``In-Reply-To``, ``References``, ``List-Unsubscribe``,
                ``List-Unsubscribe-Post``, ``List-Id`` or any ``X-`` header
                except ``X-PostHog-`` and ``X-SES-``. :class:`CodeEmailArgs`
                gives the limits on values.
            tags: Code form, from SDK 8.10.0. Names and values that PostHog
                adds to the email's events as ``$email_tags``, at most 10.
                :class:`CodeEmailArgs` gives the limits.
            distinct_id: The recipient's distinct ID in your product. The
                email's events go to this person. Without it, they go to a
                person whose distinct ID is the email address.
            idempotency_key: 1 to 255 visible ASCII characters. A send with a
                key that PostHog has already accepted queues nothing and returns
                the first send's result. Without it, the client makes a key
                that covers its own retries. Pass a key derived from what the
                email is for, such as ``welcome:user_123``, to cover retries
                outside this call, too. PostHog keeps a key for 7 days, so
                finish your own retries within 7 days of the first send.
            max_retries: Overrides the client's maximum number of retries for
                this send. ``0`` turns retries off.
            scheduled_at: When to send the email, up to 7 days ahead: an aware
                ``datetime``, or an ISO 8601 string with an offset, such as
                ``"2026-12-01T09:00:00+02:00"``. The client rounds it up to the
                next millisecond and sends that time on every retry. A time at
                or before now sends the email now. Only a client on PostHog
                Cloud schedules.

        Returns:
            The accepted email. A result means PostHog queued or scheduled the
            email, not that it was delivered. ``status`` says which.

        Raises:
            EmailError: PostHog did not queue the email, the client could
                not tell whether it did after the retries that :class:`Emails`
                describes, or, with ``schedule_not_confirmed``, PostHog queued
                it without confirming the time. Branch on ``code``.
                With attachments, ``code`` is ``too_many_attachments``,
                ``message_too_large`` or ``invalid_attachment`` before any
                request, ``attachment_upload_failed`` when the storage
                refused an upload, and ``network_error`` with ``field``
                naming the attachment when the storage didn't answer.
                With ``scheduled_at``, ``code`` is
                ``scheduling_requires_cloud`` before any request when the
                client's host isn't PostHog Cloud, and
                ``schedule_not_confirmed`` when PostHog accepted the email
                without confirming the time, or answered that it goes out now
                for a time more than 60 seconds ahead of the client's clock
                at the first attempt.
                ``message_id`` then
                names the email, which may go out at another time.
                With ``headers`` or ``tags``, ``code`` is ``invalid_header`` or
                ``invalid_tag`` when PostHog refuses one,
                ``sandbox_fields_unsupported`` from the PostHog test sender,
                and ``field_not_accepted`` from a PostHog version that doesn't
                take them yet.
            TypeError, ValueError: An argument has the wrong type or format,
                such as a ``scheduled_at`` without a timezone, the call passes
                both ``template_id`` and ``template_key`` or neither, or it
                passes a field its form doesn't take. Nothing is sent.

        Examples:
            ```python
            emails.send(
                to="user@example.com",
                template_id="0190f6d2-7c1e-7b3a-9f5e-1c2d3e4f5a6b",
                template_data={"name": "Ada"},
                distinct_id="user_123",
                idempotency_key="welcome:user_123",
            )
            emails.send(
                to="user@example.com",
                template_key="password-reset",
                subject="Reset your password",
                html=rendered_html,
                distinct_id="user_123",
            )
            # Email headers and event tags (not from the PostHog test sender)
            emails.send(
                to="user@example.com",
                template_key="order-shipped",
                subject="Your order shipped",
                html=rendered_html,
                headers={"X-Entity-Ref-ID": "order-1234"},
                tags={"plan": "pro"},
            )
            ```
        """
        prepared = _prepare(kwargs)
        finish = self._start(_SEND_NOT_DONE)
        try:
            secret_key = self._secret_key(_SEND_KEY_NEEDED)
            self._check_schedulable(prepared)
            result = self._deliver(prepared, secret_key)
        finally:
            finish()
        _log_warnings(result)
        return result

    @overload
    def batch(self, **kwargs: Unpack[TemplateBatchArgs]) -> SendBatchResult: ...

    @overload
    def batch(self, **kwargs: Unpack[CodeBatchArgs]) -> SendBatchResult: ...

    def batch(self, **kwargs: Any) -> SendBatchResult:
        """Queue the same email for up to 100 recipients, one email each.

        Pass the template form, with ``template_id``, or the code form, with
        ``template_key``: see :class:`TemplateBatchArgs` and
        :class:`CodeBatchArgs`. The client sends every recipient in one
        request.

        Each recipient has an ``idempotency_key``, given or made by the
        client, that every retry reuses, so a retry never queues an email
        twice.

        Args:
            recipients: 1 to 100 recipients, each a :class:`BatchRecipient`.
            template_id: The UUID of a template made transactional in PostHog.
            template_data: Values for the template, shared by every recipient.
            template_key: Names the email of the code form. With it, pass the
                content as :meth:`send` takes it.
            max_retries: Overrides the client's maximum number of retries for
                the request. ``0`` turns retries off.

        Returns:
            A result per recipient, in the order of ``recipients``. Check each
            ``status``: ``queued``, ``failed`` or ``unconfirmed``. Send an
            ``unconfirmed`` email again with the same key to make sure it goes
            out once.

        Raises:
            EmailBatchError: The request failed as a whole. ``results`` holds
                every recipient. ``code`` is ``content_too_large`` on a 413 when
                the request was larger than PostHog takes at once: split the
                recipients into smaller batches, or send less shared content
                or ``template_data`` when that alone passes the limit. On a 400
                the shared content or ``template_data`` is too large to copy to
                every recipient, and ``message`` says what to send less of. ``batch_unavailable`` means the project
                can't send batches yet: send each email the batch didn't
                queue with :meth:`send` and its recipient's
                ``idempotency_key``. ``client_closed`` means the client shut
                down before a retry.
            EmailError: The client sent nothing, such as when it is disabled.
            TypeError, ValueError: An argument has the wrong type or format,
                such as more than 100 recipients or two recipients with the
                same ``idempotency_key``.

        Examples:
            ```python
            result = emails.batch(
                template_id="0190f6d2-7c1e-7b3a-9f5e-1c2d3e4f5a6b",
                recipients=[
                    {"to": "ada@example.com", "template_data": {"name": "Ada"}},
                    {"to": "alan@example.com", "template_data": {"name": "Alan"}},
                ],
            )
            for email in result.results:
                if email.status != "queued":
                    print(email.to, email.status, email.error)
            ```
        """
        run = _prepare_batch(kwargs)
        finish = self._start(_SEND_NOT_DONE)
        try:
            secret_key = self._secret_key(_SEND_KEY_NEEDED)
            headers = _headers(secret_key, self.migrated_from, has_body=True)
            try:
                self._call(
                    self._batch_attempt(run, headers), run.answer, run.max_retries
                )
            except EmailError as error:
                raise run.failure(error) from error
        finally:
            finish()
        result = run.result()
        _log_warnings(result)
        return result

    def _batch_attempt(
        self, run: _BatchRun, headers: dict[str, str]
    ) -> Callable[[], requests.Response]:
        send = self._posthog_request(
            "POST", _BATCH_PATH, run.body, headers, self._batch_timeout()
        )
        retry = self._retry_while_admitted()

        def attempt() -> requests.Response:
            retry()
            try:
                return send()
            except requests.exceptions.RequestException:
                run.lost()
                raise

        return attempt

    def _deliver(self, prepared: _PreparedSend, secret_key: str) -> SendEmailResult:
        if prepared.files:
            self._upload(prepared, secret_key)
        headers = _headers(
            secret_key,
            self.migrated_from,
            has_body=True,
            idempotency_key=prepared.idempotency_key,
        )
        return self._call(
            self._posthog_request("POST", prepared.path, prepared.body, headers),
            _send_parser(prepared),
            prepared.max_retries,
        )

    def _upload(self, prepared: _PreparedSend, secret_key: str) -> None:
        headers = _headers(secret_key, self.migrated_from, has_body=True)
        uploads = self._call(
            self._posthog_request(
                "POST", _UPLOADS_PATH, _files_body(prepared.files), headers
            ),
            _pending_uploads_parser(
                prepared.files, self.host.lower().startswith("http://")
            ),
            prepared.max_retries,
        )
        for upload in uploads:
            self._call(
                self._storage_request(upload),
                _upload_parser(upload.file.first_attachment_index),
                prepared.max_retries,
            )

    def get(self, message_id: Union[str, UUID]) -> EmailStatus:
        """Read what happened to an email that :meth:`send` queued.

        Needs a ``secret_key`` with the ``transactional_email:read`` or
        ``transactional_email:write`` scope.

        Args:
            message_id: The ``id`` of the :class:`SendEmailResult` that
                :meth:`send` returned.

        Returns:
            The email's latest status, for 30 days after the send.

        Raises:
            EmailError: PostHog did not answer with a status. ``code`` is
                ``not_found`` for an unknown ID, an email older than 30 days,
                for a few seconds after the send, or from a self-hosted
                PostHog older than 2026-11-18. The client doesn't retry
                ``not_found``, so right after a send, try again a few times
                with a short wait before you treat the email as missing.
            ValueError: ``message_id`` is not a message ID.

        Examples:
            ```python
            result = emails.send(to="user@example.com", template_id="...")
            status = emails.get(result.id)
            if status.status == "bounced":
                print(status.reason)
            ```
        """
        path = _status_path(message_id)
        finish = self._start(_GET_NOT_DONE)
        try:
            headers = _headers(self._secret_key(_GET_KEY_NEEDED), self.migrated_from)
            return self._call(
                self._posthog_request("GET", path, None, headers),
                _parse_status_response,
            )
        finally:
            finish()

    def _posthog_request(
        self,
        method: str,
        path: str,
        body: Optional[bytes],
        headers: dict[str, str],
        timeout: Optional[float] = None,
    ) -> Callable[[], requests.Response]:
        session, auth = self._get_session(), _BearerAuth(headers)
        return lambda: session.request(
            method,
            self.host + path,
            data=body,
            auth=auth,
            timeout=self.timeout if timeout is None else timeout,
            allow_redirects=False,
        )

    def _storage_request(self, upload: _Upload) -> Callable[[], requests.Response]:
        session = self._get_session()
        request = requests.Request(
            upload.method, upload.url, data=upload.file.content, headers=upload.headers
        ).prepare()
        transport = session.merge_environment_settings(
            upload.url, {}, False, None, None
        )

        def send() -> requests.Response:
            try:
                return session.send(
                    request, timeout=self.timeout, allow_redirects=False, **transport
                )
            except requests.exceptions.RequestException as exc:
                raise _storage_unreachable(
                    upload.file.first_attachment_index, exc
                ) from None

        return send

    def _call(
        self,
        send: Callable[[], requests.Response],
        parse: _Parse[_ResultT],
        max_retries: Optional[int] = None,
    ) -> _ResultT:
        retries = self.max_retries if max_retries is None else max_retries
        for attempt in range(retries + 1):
            try:
                response = send()
                try:
                    return parse(
                        response.status_code,
                        response.content,
                        response.headers.get("Retry-After"),
                    )
                finally:
                    response.close()
            except requests.exceptions.RequestException as exc:
                error = _sdk_error("network_error", "The request to PostHog failed.")
                error.__cause__ = exc
            except EmailError as exc:
                error = exc
            delay = _retry_delay(error, attempt, retries)
            if delay is None:
                raise error
            time.sleep(delay)
        raise AssertionError("unreachable")

    def close(self) -> None:
        """Close the HTTP connections this client opened. A ``session`` you passed in stays open."""
        with self._session_lock:
            if self._session is not None and self._owns_session:
                self._session.close()
                self._session = None

    def __enter__(self) -> Emails:
        return self

    def __exit__(
        self,
        exc_type: Optional[type[BaseException]],
        exc: Optional[BaseException],
        traceback: Optional[TracebackType],
    ) -> None:
        self.close()

    def _get_session(self) -> requests.Session:
        with self._session_lock:
            if self._session is None:
                session = requests.Session()
                session.mount("https://", requests.adapters.HTTPAdapter(max_retries=0))
                session.mount("http://", requests.adapters.HTTPAdapter(max_retries=0))
                self._session = session
            return self._session


class AsyncEmails(_EmailsBase):
    """The async counterpart of :class:`Emails`. Needs ``posthog[async]``.

    Pass ``http_client`` to send through your own ``httpx.AsyncClient``, for
    example one with an ``httpx.MockTransport`` in tests.
    """

    def __init__(
        self,
        secret_key: Optional[str],
        *,
        host: Optional[str] = None,
        timeout: float = 15,
        max_retries: int = 2,
        disabled: bool = False,
        http_client: Any = None,
        migrated_from: Optional[str] = None,
    ) -> None:
        super().__init__(
            secret_key,
            host=host,
            timeout=timeout,
            max_retries=max_retries,
            disabled=disabled,
            migrated_from=migrated_from,
        )
        self._client: Any = http_client
        self._owns_client = http_client is None

    @overload
    async def send(self, **kwargs: Unpack[TemplateEmailArgs]) -> SendEmailResult: ...

    @overload
    async def send(self, **kwargs: Unpack[CodeEmailArgs]) -> SendEmailResult: ...

    async def send(self, **kwargs: Any) -> SendEmailResult:
        """Queue one email, from a template in PostHog or from content in your code.

        Takes the same arguments and raises the same errors as
        :meth:`Emails.send`.

        Examples:
            ```python
            await emails.send(
                to="user@example.com",
                template_id="0190f6d2-7c1e-7b3a-9f5e-1c2d3e4f5a6b",
                template_data={"name": "Ada"},
                distinct_id="user_123",
            )
            ```
        """
        prepared = _prepare(kwargs)
        finish = self._start(_SEND_NOT_DONE)
        try:
            secret_key = self._secret_key(_SEND_KEY_NEEDED)
            self._check_schedulable(prepared)
            result = await self._deliver(prepared, secret_key)
        finally:
            finish()
        _log_warnings(result)
        return result

    @overload
    async def batch(self, **kwargs: Unpack[TemplateBatchArgs]) -> SendBatchResult: ...

    @overload
    async def batch(self, **kwargs: Unpack[CodeBatchArgs]) -> SendBatchResult: ...

    async def batch(self, **kwargs: Any) -> SendBatchResult:
        """Queue the same email for many recipients, one email each.

        Takes the same arguments, returns the same result and raises the same
        errors as :meth:`Emails.batch`.
        """
        run = _prepare_batch(kwargs)
        finish = self._start(_SEND_NOT_DONE)
        try:
            secret_key = self._secret_key(_SEND_KEY_NEEDED)
            headers = _headers(secret_key, self.migrated_from, has_body=True)
            try:
                await self._call(
                    self._batch_attempt(run, headers), run.answer, run.max_retries
                )
            except EmailError as error:
                raise run.failure(error) from error
        finally:
            finish()
        result = run.result()
        _log_warnings(result)
        return result

    def _batch_attempt(
        self, run: _BatchRun, headers: dict[str, str]
    ) -> Callable[[], Awaitable[Any]]:
        httpx, _ = self._get_client()
        send = self._posthog_request(
            "POST", _BATCH_PATH, run.body, headers, self._batch_timeout()
        )
        retry = self._retry_while_admitted()

        async def attempt() -> Any:
            retry()
            try:
                return await send()
            except httpx.RequestError:
                run.lost()
                raise

        return attempt

    async def _deliver(
        self, prepared: _PreparedSend, secret_key: str
    ) -> SendEmailResult:
        if prepared.files:
            await self._upload(prepared, secret_key)
        headers = _headers(
            secret_key,
            self.migrated_from,
            has_body=True,
            idempotency_key=prepared.idempotency_key,
        )
        return await self._call(
            self._posthog_request("POST", prepared.path, prepared.body, headers),
            _send_parser(prepared),
            prepared.max_retries,
        )

    async def _upload(self, prepared: _PreparedSend, secret_key: str) -> None:
        headers = _headers(secret_key, self.migrated_from, has_body=True)
        uploads = await self._call(
            self._posthog_request(
                "POST", _UPLOADS_PATH, _files_body(prepared.files), headers
            ),
            _pending_uploads_parser(
                prepared.files, self.host.lower().startswith("http://")
            ),
            prepared.max_retries,
        )
        for upload in uploads:
            await self._call(
                self._storage_request(upload),
                _upload_parser(upload.file.first_attachment_index),
                prepared.max_retries,
            )

    async def get(self, message_id: Union[str, UUID]) -> EmailStatus:
        """Read what happened to an email that :meth:`send` queued.

        Takes the same argument and raises the same errors as
        :meth:`Emails.get`.
        """
        path = _status_path(message_id)
        finish = self._start(_GET_NOT_DONE)
        try:
            headers = _headers(self._secret_key(_GET_KEY_NEEDED), self.migrated_from)
            return await self._call(
                self._posthog_request("GET", path, None, headers),
                _parse_status_response,
            )
        finally:
            finish()

    def _posthog_request(
        self,
        method: str,
        path: str,
        body: Optional[bytes],
        headers: dict[str, str],
        timeout: Optional[float] = None,
    ) -> Callable[[], Awaitable[Any]]:
        _, client = self._get_client()
        # An injected client may carry its own auth and timeout, so set both per request: auth=None keeps
        # the secret key's Bearer header, and the request timeout applies whatever the client's default.
        return lambda: client.request(
            method,
            self.host + path,
            content=body,
            headers=headers,
            auth=None,
            timeout=self.timeout if timeout is None else timeout,
        )

    def _storage_request(self, upload: _Upload) -> Callable[[], Awaitable[Any]]:
        httpx, client = self._get_client()
        request = httpx.Request(
            upload.method,
            upload.url,
            content=upload.file.content,
            headers=upload.headers,
            extensions={"timeout": httpx.Timeout(self.timeout).as_dict()},
        )

        async def send() -> Any:
            try:
                return await client.send(request, auth=None, follow_redirects=False)
            except httpx.RequestError as exc:
                raise _storage_unreachable(
                    upload.file.first_attachment_index, exc
                ) from None

        return send

    async def _call(
        self,
        send: Callable[[], Awaitable[Any]],
        parse: _Parse[_ResultT],
        max_retries: Optional[int] = None,
    ) -> _ResultT:
        httpx, _ = self._get_client()
        retries = self.max_retries if max_retries is None else max_retries
        for attempt in range(retries + 1):
            try:
                response = await send()
                try:
                    return parse(
                        response.status_code,
                        response.content,
                        response.headers.get("Retry-After"),
                    )
                finally:
                    await response.aclose()
            except httpx.RequestError as exc:
                error = _sdk_error("network_error", "The request to PostHog failed.")
                error.__cause__ = exc
            except EmailError as exc:
                error = exc
            delay = _retry_delay(error, attempt, retries)
            if delay is None:
                raise error
            await asyncio.sleep(delay)
        raise AssertionError("unreachable")

    async def aclose(self) -> None:
        """Close the HTTP connections this client opened. An ``http_client`` you passed in stays open."""
        if self._client is not None and self._owns_client:
            client, self._client = self._client, None
            await client.aclose()

    async def __aenter__(self) -> AsyncEmails:
        return self

    async def __aexit__(
        self,
        exc_type: Optional[type[BaseException]],
        exc: Optional[BaseException],
        traceback: Optional[TracebackType],
    ) -> None:
        await self.aclose()

    def _get_client(self) -> tuple[Any, Any]:
        try:
            httpx = importlib.import_module("httpx")
        except ImportError:
            raise RuntimeError(
                "Async email sending needs httpx. Install it with `posthog[async]`."
            ) from None
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=self.timeout, follow_redirects=False
            )
        return httpx, self._client


_EmailsT = TypeVar("_EmailsT", bound=_EmailsBase)


def _client_emails(
    factory: Callable[..., _EmailsT],
    secret_key: Optional[str],
    client_host: Optional[str],
    is_disabled: Callable[[], bool],
    admit: Callable[[], Optional[Callable[[], None]]],
    *,
    app_host: Optional[str],
    timeout: float,
    max_retries: int,
    migrated_from: Optional[str],
) -> _EmailsT:
    if app_host:
        emails = factory(
            secret_key,
            host=app_host,
            timeout=timeout,
            max_retries=max_retries,
            migrated_from=migrated_from,
        )
        emails._parent_disabled = is_disabled
        emails._admit = admit
        return emails
    inferred_host = determine_app_host(client_host)
    is_cloud = inferred_host in (US_APP_ENDPOINT, EU_APP_ENDPOINT)
    emails = factory(
        secret_key,
        host=inferred_host if is_cloud else None,
        timeout=timeout,
        max_retries=max_retries,
        migrated_from=migrated_from,
    )
    if not is_cloud:
        # A custom host is often an ingestion proxy, which must not receive the secret key.
        emails._host_error = (
            "The client's host is not PostHog Cloud, so the client can't tell where to send email. "
            "Set app_host to your PostHog app host on the client."
        )
    emails._parent_disabled = is_disabled
    emails._admit = admit
    return emails
