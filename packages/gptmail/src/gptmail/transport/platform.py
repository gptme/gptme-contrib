"""Opt-in experimental client for the proposed platform-mail HTTPS API.

No CLI dispatch or credential discovery: the caller explicitly supplies an
origin and a projected mail-purpose token file. Acceptance is not delivery.
"""

import json
import random
import re
import time
import uuid
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import requests


class PlatformMailError(RuntimeError):
    """Payload/credential-free failure with stable local code and HTTP status."""

    def __init__(self, code: str, status: int | None = None):
        self.code = code
        self.status = status
        super().__init__(f"platform_mail:{code}" + (f" (status={status})" if status else ""))


def _text(value: Any, *, empty: bool = True) -> str:
    if (
        not isinstance(value, str)
        or (not empty and not value)
        or any(ord(c) < 32 or ord(c) == 127 for c in value)
    ):
        raise ValueError("invalid header value")
    return value


def _identifier(value: Any) -> str:
    text = _text(value, empty=False)
    if len(text.encode("utf-8")) > 1024 or text in {".", ".."} or "/" in text or "\\" in text:
        raise ValueError("invalid opaque ID")
    return text


def _subject(value: Any) -> str:
    # Inbound subjects are sender-controlled display text, not request headers.
    # Normalize controls rather than letting one message poison the whole inbox.
    if not isinstance(value, str):
        raise ValueError("invalid subject")
    return "".join(" " if ord(ch) < 32 or ord(ch) == 127 else ch for ch in value)


def _timestamp(value: Any) -> datetime:
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)",
        value,
    ):
        raise ValueError("invalid timestamp")
    # Python 3.10 accepts only three/six fractional digits; normalize RFC3339
    # precision to microseconds before parsing, consistently across runtimes.
    value = re.sub(r"\.(\d+)", lambda match: "." + (match[1] + "000000")[:6], value)
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class PlatformMailTransport:
    """Fixed-origin, bounded requests client; not enabled by installation.

    Token files are re-opened on every HTTP attempt, including one 401 retry.
    No environment proxies/netrc, redirects, provider keys, HTML execution, or
    sender/mailbox selection. A caller may mount a standard requests adapter on
    ``_session`` in tests; there is deliberately no insecure constructor option.
    """

    channel = "platform-mail"
    MAX_RESPONSE_BYTES = 2 * 1024 * 1024
    MAX_SEND_BYTES = 1024 * 1024
    MAX_PAGES = 100
    MAX_ITEMS = 10000
    MAX_ATTEMPTS = 4
    MAX_RETRY_DELAY = 5.0
    _TRANSIENT = {429, 502, 503, 504}

    def __init__(self, origin: str, token_file: str | Path):
        try:
            if not isinstance(origin, str) or any(ord(c) <= 32 or ord(c) >= 127 for c in origin):
                raise ValueError
            parsed = urlsplit(origin)
            if (
                parsed.scheme != "https"
                or not parsed.hostname
                or parsed.path
                or parsed.query
                or parsed.fragment
                or parsed.username is not None
                or parsed.password is not None
                or "\\" in origin
                or "?" in origin
                or "#" in origin
                or "%" in parsed.netloc
            ):
                raise ValueError
            # Accessing port also rejects malformed/out-of-range ports.
            _ = parsed.port
            if not re.fullmatch(r"(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:]+\])(?::[0-9]+)?", parsed.netloc):
                raise ValueError
        except ValueError:
            raise ValueError(
                "origin must be a fixed HTTPS origin without path or credentials"
            ) from None
        self._base = origin + "/api/v1/mail"
        self._token_file = Path(token_file)
        self._session = requests.Session()
        self._session.trust_env = False
        self._session.hooks["response"].append(self._reject_redirect)

    @staticmethod
    def _reject_redirect(response: requests.Response, **kwargs: Any) -> None:
        # Even with allow_redirects=False, Session prepares response.next and
        # drains redirect bodies without a size bound. Hooks run before that
        # preparation: close and reject without reading any response content.
        if 300 <= response.status_code < 400:
            response.close()
            raise PlatformMailError("http_error", response.status_code)

    def close(self) -> None:
        self._session.close()

    def __enter__(self) -> "PlatformMailTransport":
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def _token(self) -> str:
        try:
            with self._token_file.open("rb") as stream:
                raw = stream.read(8193)
            if len(raw) > 8192:
                raise ValueError
            token = raw.decode("ascii").rstrip("\r\n")
            if not token or not re.fullmatch(r"[A-Za-z0-9._~+/=-]+", token):
                raise ValueError
            return token
        except (OSError, UnicodeError, ValueError):
            raise PlatformMailError("token_unavailable") from None

    def _delay(self, attempt: int, retry_after: str | None) -> None:
        delay = min(self.MAX_RETRY_DELAY, 0.25 * 2**attempt + random.uniform(0, 0.25))
        if retry_after:
            try:
                if retry_after.isascii() and retry_after.isdigit():
                    # Avoid parsing arbitrarily large integer strings.
                    requested = (
                        float(retry_after) if len(retry_after) < 10 else self.MAX_RETRY_DELAY
                    )
                else:
                    requested = (
                        parsedate_to_datetime(retry_after) - datetime.now(timezone.utc)
                    ).total_seconds()
                delay = min(self.MAX_RETRY_DELAY, max(delay, requested))
            except (ValueError, TypeError, OverflowError):
                pass
        time.sleep(delay)

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: bytes | None = None,
        key: str | None = None,
        expected: int = 200,
    ) -> dict[str, Any]:
        refreshed = False
        for attempt in range(self.MAX_ATTEMPTS):
            # Mail authentication is bearer-only; do not retain server cookies.
            self._session.cookies.clear()
            headers = {"Authorization": "Bearer " + self._token(), "Accept": "application/json"}
            if key is not None:
                headers.update({"Idempotency-Key": key, "Content-Type": "application/json"})
            try:
                with self._session.request(
                    method,
                    self._base + path,
                    params=params,
                    data=body,
                    headers=headers,
                    timeout=(5, 30),
                    allow_redirects=False,
                    stream=True,
                ) as response:
                    status = response.status_code
                    if status == 401 and not refreshed and attempt + 1 < self.MAX_ATTEMPTS:
                        refreshed = True
                        continue
                    if status in self._TRANSIENT and attempt + 1 < self.MAX_ATTEMPTS:
                        retry_after = response.headers.get("Retry-After")
                    elif status != expected:
                        raise PlatformMailError("http_error", status)
                    else:
                        raw = bytearray()
                        for chunk in response.iter_content(chunk_size=16384):
                            if len(raw) + len(chunk) > self.MAX_RESPONSE_BYTES:
                                raise PlatformMailError("response_too_large", status)
                            raw.extend(chunk)
                        try:
                            data = json.loads(raw.decode("utf-8"))
                        except (ValueError, UnicodeError, RecursionError):
                            raise PlatformMailError("invalid_response", status) from None
                        if not isinstance(data, dict) or "error" in data:
                            raise PlatformMailError("invalid_response", status)
                        return data
                self._delay(attempt, retry_after)
            except (
                requests.ConnectionError,
                requests.Timeout,
                requests.exceptions.ChunkedEncodingError,
            ):
                if attempt + 1 == self.MAX_ATTEMPTS:
                    raise PlatformMailError("network_error") from None
                self._delay(attempt, None)
            except requests.RequestException:
                raise PlatformMailError("network_error") from None
        raise PlatformMailError("retry_limit")  # defensive; each final attempt raises/returns

    def send(
        self,
        to: str,
        subject: str,
        content: str,
        *,
        reply_to: str | None = None,
        references: list[str] | None = None,
        idempotency_key: str | None = None,
    ) -> str:
        """Return the durable queued message ID, NOT proof of delivery.

        Persist an explicit key with the exact payload to reconcile an ambiguous
        result across invocations. Without it each invocation creates a new key.
        """
        # Cheap character preflight before JSON/UTF-8 allocation. The exact
        # encoded JSON limit below also counts escaping and reply metadata.
        if any(
            not isinstance(value, str) or len(value) > self.MAX_SEND_BYTES
            for value in (to, subject, content)
        ):
            raise ValueError("send body exceeds 1 MiB or is not text")
        if len(to) + len(subject) + len(content) > self.MAX_SEND_BYTES:
            raise ValueError("send body exceeds 1 MiB")
        _text(to, empty=False)
        _text(subject)
        if not re.fullmatch(r"[^\s<>@,;]+@[^\s<>@,;]+\.[^\s<>@,;]+", to):
            raise ValueError("one email recipient is required")
        if not isinstance(content, str):
            raise ValueError("content must be plain text")
        refs = references if references is not None else ([reply_to] if reply_to else [])
        if not isinstance(refs, list) or len(refs) > 100:
            raise ValueError("invalid references")
        for ref in refs:
            _identifier(ref)
        if reply_to is not None:
            _identifier(reply_to)
        key = str(uuid.uuid4()) if idempotency_key is None else idempotency_key
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9._~-]{1,200}", key):
            raise ValueError("invalid idempotency key")
        payload: dict[str, Any] = {"to": to, "subject": subject, "content": content}
        if reply_to is not None:
            payload["reply_to"] = reply_to
        if references is not None or reply_to is not None:
            payload["references"] = refs
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(body) > self.MAX_SEND_BYTES:
            raise ValueError("send body exceeds 1 MiB")
        result = self._request("POST", "/messages", body=body, key=key, expected=202)
        try:
            mid = _identifier(result["id"])
            _identifier(result["conversation_id"])
            # A replay can observe a queue item that has already progressed.
            _text(result["state"], empty=False)
        except (KeyError, ValueError, TypeError):
            raise PlatformMailError("invalid_response", 202) from None
        return mid

    def list_inbox(self, folder: str = "inbox") -> list[tuple[str, str, datetime]]:
        _text(folder, empty=False)
        if folder not in {"inbox", "sent", "archive"}:
            raise ValueError("unsupported folder")
        rows: list[tuple[str, str, datetime]] = []
        seen: set[str] = set()
        cursor = None
        for _ in range(self.MAX_PAGES):
            params: dict[str, Any] = {"folder": folder, "limit": 100}
            if cursor is not None:
                params["cursor"] = cursor
            page = self._request("GET", "/messages", params=params)
            try:
                items = page["items"]
                cursor = page["next_cursor"]
                if not isinstance(items, list) or len(items) > 100:
                    raise ValueError
                for item in items:
                    if folder == "sent":
                        # Queued outbound mail may not have been sent/received yet.
                        stamp = next(
                            (
                                item[field]
                                for field in ("sent_at", "created_at", "received_at")
                                if field in item and item[field] is not None
                            ),
                            None,
                        )
                    else:
                        stamp = item["received_at"]
                    rows.append(
                        (
                            _identifier(item["id"]),
                            _subject(item["subject"]),
                            _timestamp(stamp),
                        )
                    )
                if cursor is not None:
                    _text(cursor, empty=False)
                    if len(cursor) > 4096:
                        raise ValueError
            except (KeyError, ValueError, TypeError):
                raise PlatformMailError("invalid_response", 200) from None
            if len(rows) > self.MAX_ITEMS:
                raise PlatformMailError("pagination_limit")
            if cursor is None:
                return rows
            if cursor in seen:
                raise PlatformMailError("pagination_loop")
            seen.add(cursor)
        raise PlatformMailError("pagination_limit")

    def _message(self, message_id: str, include_thread: bool = False) -> dict[str, Any]:
        mid = _identifier(message_id)
        result = self._request(
            "GET",
            "/messages/" + quote(mid, safe=""),
            params={"include_thread": str(include_thread).lower()},
        )
        try:
            self._validate_message(result)
            if result["id"] != mid:
                raise ValueError
            if include_thread:
                thread = result["thread"]
                if not isinstance(thread, list) or len(thread) > 100:
                    raise ValueError
                for message in thread:
                    self._validate_message(message)
                    if message["conversation_id"] != result["conversation_id"]:
                        raise ValueError
                if not any(message["id"] == mid for message in thread):
                    raise ValueError
        except (KeyError, ValueError, TypeError):
            raise PlatformMailError("invalid_response", 200) from None
        return result

    @staticmethod
    def _validate_message(message: Any) -> None:
        if not isinstance(message, dict) or "error" in message:
            raise ValueError
        _identifier(message["id"])
        _identifier(message["conversation_id"])
        message["subject"] = _subject(message["subject"])
        _text(message["state"], empty=False)
        if not isinstance(message["content"], str):
            raise ValueError
        for field in ("received_at", "created_at", "updated_at", "sent_at"):
            if field in message and message[field] is not None:
                _timestamp(message[field])

    def read(self, message_id: str, include_thread: bool = False) -> str:
        """Render normalized plain-text fields only; ignore any HTML field."""
        message = self._message(message_id, include_thread)
        messages = message["thread"] if include_thread else [message]
        return "\n\n---\n\n".join(
            f"Subject: {m['subject']}\nState: {m['state']}\n\n{m['content']}" for m in messages
        )

    def conversation_id_for(self, message_id: str) -> str:
        return str(self._message(message_id)["conversation_id"])

    def status(self, message_id: str) -> str:
        """Read queue/handoff/delivery state, never re-send."""
        return str(self._message(message_id)["state"])

    def mailbox(self) -> dict[str, Any]:
        """Current authorized mailbox; no caller mailbox selector."""
        result = self._request("GET", "/mailbox")
        try:
            _identifier(result["id"])
            _text(result["address"], empty=False)
            if not isinstance(result["outbound_enabled"], bool):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise PlatformMailError("invalid_response", 200) from None
        return result
