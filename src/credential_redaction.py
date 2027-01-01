"""Replace credential values while retaining diagnostic text and structure."""

from __future__ import annotations

import json
import logging
import re
import traceback
from builtins import BaseExceptionGroup
from collections import deque
from collections.abc import Callable, Mapping
from copy import copy
from functools import wraps
from threading import Lock
from typing import ParamSpec, TypeVar
from urllib.parse import quote, quote_plus

from azure.core.exceptions import HttpResponseError

# The standalone smoke CLI only installs azure-servicebus and its dependencies.
_YAML_MARK: type | None
try:
    from yaml.error import Mark
except ModuleNotFoundError as exc:
    if exc.name != "yaml":
        raise
    _YAML_MARK = None
else:
    _YAML_MARK = Mark

MASK = "***"
_FIELDS = (
    r"password|passwd|pwd|obs[_-]?password|client[_-]?secret|client[_-]?assertion|"
    r"(?:access|refresh|id|auth)[_-]?token|token|api[_-]?key|x[-_]api[-_]key|"
    r"x[-_]functions[-_]key|x[-_]identity[-_]header|sharedaccesskey|"
    r"account[_-]?key|instrumentationkey|private[_-]?key|sig"
)
_FIELD_NAME = re.compile(rf"(?:{_FIELDS}|authentication|authorization|proxy[-_]authorization)\Z", re.IGNORECASE)
_LINE_BREAKS = r"\r\n\x85\u2028\u2029"
_QUOTED_LINE_BREAK = rf"(?:\\)?[{_LINE_BREAKS}]"
_AFTER_MULTILINE_QUOTE = r"(?=$|[\s\0,;:&.)}\]])"
_QUOTED_FIELD_VALUE = (
    # A quote opening later diagnostic text is not the end of a multiline value.
    rf'''"(?P<double>(?:\\[^\0{_LINE_BREAKS}]|[^"\\\0{_LINE_BREAKS}]|(?P<double_break>{_QUOTED_LINE_BREAK}))*)"'''
    rf"(?(double_break){_AFTER_MULTILINE_QUOTE})"
    rf"|'(?P<single>(?:''|\\[^\0{_LINE_BREAKS}]|[^'\\\0{_LINE_BREAKS}]|(?P<single_break>{_QUOTED_LINE_BREAK}))*)'(?!')"
    rf"(?(single_break){_AFTER_MULTILINE_QUOTE})"
    # Stop incomplete values at a line ending or PyYAML's buffer sentinel.
    rf'''|(?P<unclosed>["'])[^\0{_LINE_BREAKS}]+'''
)
_FIELD = re.compile(
    rf"(?P<label>(?<![\w.-])['\"]?(?:{_FIELDS})['\"]?\s*[:=]\s*)"
    rf"""(?:{_QUOTED_FIELD_VALUE}|[^\s,;&'"\0}}\]]+)""",
    re.IGNORECASE,
)
_KEY_VAULT_ID = re.compile(r'''["']id["']\s*:\s*["']https://[^"'\s]+/secrets/[^"'\s]+''', re.IGNORECASE)
_KEY_VAULT_VALUE = re.compile(
    rf'''(?P<label>["']value["']\s*:\s*)(?:{_QUOTED_FIELD_VALUE})''',
    re.IGNORECASE,
)
_QUERY_CODE = re.compile(r"([?&](?:code|client_assertion)=)([^&#\s'\"]+)", re.IGNORECASE)
_AUTH_SCHEME = re.compile(
    r"\b((?:Bearer|Basic)\s+)(?:[A-Za-z0-9._~+/=-]*[0-9._~+/=-][A-Za-z0-9._~+/=-]*|[A-Za-z]{20,})",
    re.IGNORECASE,
)
_AUTH_HEADER = re.compile(
    r'''(\b(?:proxy[-_]authorization|authorization)["']?\s*[:=]\s*["']?(?:(?:Bearer|Basic)\s+)?)([^\s,:;'"}\]]+)''',
    re.IGNORECASE,
)
_AUTH_JSON = re.compile(r'''(["']authentication["']\s*:\s*["'])([A-Za-z0-9+/=]{40,})(["'])''', re.IGNORECASE)
_OBS_PASSWORD = re.compile(r"(\bpassword=')(.*?)(' subs=\d+ timeout=)", re.DOTALL)
_SAS = re.compile(r"\b(SharedAccessSignature\s+[^\r\n'\"]*?\bsig=)([^&\s'\"]+)", re.IGNORECASE)
_USERINFO = re.compile(r"(://[^\s/@:'\"]+:)([^\s/@'\"]+)(@)")
_PEM = re.compile(
    r"(-----BEGIN (?P<kind>[A-Z0-9 ]*PRIVATE KEY)-----)(.*?)(-----END (?P=kind)-----)",
    re.DOTALL,
)

# Azure batches telemetry after an invocation returns. Retain a bounded history
# of the known credentials used by this worker, including after a rotation.
_known: deque[tuple[str, ...]] = deque(maxlen=32)
_known_lock = Lock()
_P = ParamSpec("_P")
_R = TypeVar("_R")


def remember_credential(value: str) -> None:
    """Recognize an opaque credential even when it is echoed without a label."""
    pem = _PEM.fullmatch(value.strip())
    if pem is not None:
        value = pem[3].strip()
    if not value:
        return
    variants = tuple(dict.fromkeys((value, json.dumps(value)[1:-1], repr(value)[1:-1],
                                    quote(value, safe=""), quote_plus(value, safe=""))))
    with _known_lock:
        if variants not in _known:
            _known.append(variants)


def _mask_field(match: re.Match[str]) -> str:
    for group, delimiter in (("double", '"'), ("single", "'")):
        if (value := match[group]) is not None:
            masked = re.sub(rf"[^{_LINE_BREAKS}]+", MASK, value)
            return f"{match['label']}{delimiter}{masked}{delimiter}"
    return match["label"] + (match["unclosed"] or "") + MASK


def redact_credentials(text: str) -> str:
    """Redact credentials in formatted logs, URLs, and tracebacks."""
    with _known_lock:
        variants = sorted({variant for group in _known for variant in group}, key=len, reverse=True)
    for value in variants:
        if value in text:
            # A value can itself be called "password"; keep labels intact.
            pattern = rf"(?<!\w){re.escape(value)}(?!\w)" if value.isalnum() else re.escape(value)
            if _FIELD_NAME.fullmatch(value):
                pattern += r"""(?!['"]?\s*[:=])"""
            text = re.sub(pattern, MASK, text)
    text = _PEM.sub(lambda m: m[1] + re.sub(r"[^\r\n]+", MASK, m[3]) + m[4], text)
    text = _OBS_PASSWORD.sub(lambda m: m[1] + (MASK if m[2] else "") + m[3], text)
    text = _USERINFO.sub(r"\g<1>***\g<3>", text)
    text = _QUERY_CODE.sub(r"\g<1>***", text)
    text = _SAS.sub(r"\g<1>***", text)
    text = _AUTH_HEADER.sub(r"\g<1>***", text)
    text = _AUTH_SCHEME.sub(r"\g<1>***", text)
    text = _AUTH_JSON.sub(r"\g<1>***\g<3>", text)
    if _KEY_VAULT_ID.search(text):
        text = _KEY_VAULT_VALUE.sub(_mask_field, text)
    return _FIELD.sub(_mask_field, text)


def redact_diagnostic(value, key: str = ""):
    """Preserve telemetry field names, containers, and noncredential values."""
    if isinstance(value, Mapping):
        identifier = value.get("id")
        is_vault_secret = isinstance(identifier, str) and _KEY_VAULT_ID.search(f'"id":"{identifier}"')
        return {
            name: MASK if is_vault_secret and name == "value" and isinstance(item, str) and item
            else redact_diagnostic(item, str(name))
            for name, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return type(value)(redact_diagnostic(item, key) for item in value)
    if isinstance(value, str):
        field = key.rsplit(".", 1)[-1]
        if value and _FIELD_NAME.fullmatch(field):
            scheme, _, _ = value.partition(" ")
            if field.lower().endswith("authorization") and scheme.lower() in ("basic", "bearer"):
                return f"{scheme} {MASK}"
            return MASK
        return redact_credentials(value)
    if isinstance(value, bytes):
        return redact_credentials(value.decode("utf-8", errors="surrogateescape")).encode(
            "utf-8", errors="surrogateescape",
        )
    return value


def install_log_redaction() -> None:
    """Redact Python records at creation, including records from SDK child loggers."""
    previous = logging.getLogRecordFactory()
    if getattr(previous, "_redacts_credentials", False):
        return

    def make_record(*args, **kwargs):
        record = previous(*args, **kwargs)
        try:
            message = record.getMessage()
        except (TypeError, ValueError):
            return record
        redacted = redact_credentials(message)
        if redacted != message:
            record.msg, record.args = redacted, ()
        if record.exc_info:
            stack = "".join(traceback.format_exception(*record.exc_info)).rstrip()
            redacted_stack = redact_credentials(stack)
            if redacted_stack != stack:
                # Standard handlers retain the entire traceback with only values masked.
                record.exc_text = redacted_stack
        if record.stack_info:
            record.stack_info = redact_credentials(record.stack_info)
        return record

    setattr(make_record, "_redacts_credentials", True)
    logging.setLogRecordFactory(make_record)


def redact_raised_credentials(function: Callable[_P, _R]) -> Callable[_P, _R]:
    """Keep the original exception type, traceback and cause for host serialization."""
    @wraps(function)
    def invoke(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        try:
            return function(*args, **kwargs)
        except Exception as error:
            pending: list[BaseException] = [error]
            seen = set()
            while pending:
                current = pending.pop()
                if id(current) in seen:
                    continue
                seen.add(id(current))
                current.args = redact_diagnostic(current.args)
                for key, value in vars(current).items():
                    replacement = _redact_error_detail(value, key)
                    if replacement != value:
                        setattr(current, key, replacement)
                if isinstance(current, HttpResponseError) and current.response is not None and not current.error:
                    # azure-core appends response.text() when formatting this exception.
                    response = copy(current.response)
                    read_text = response.text

                    def redacted_text(*args, _read=read_text, **kwargs):
                        return redact_credentials(_read(*args, **kwargs))

                    setattr(response, "text", redacted_text)
                    current.response = response
                # Built-in exception groups keep their members outside __dict__.
                if isinstance(current, BaseExceptionGroup):
                    pending.extend(current.exceptions)
                if current.__cause__ is not None:
                    pending.append(current.__cause__)
                if current.__context__ is not None:
                    pending.append(current.__context__)
            raise
    return invoke


def _redact_error_detail(value, key):
    if _YAML_MARK is None or not isinstance(value, _YAML_MARK) or not value.buffer:
        return redact_diagnostic(value, key)
    # PyYAML renders a snippet from its Mark rather than from Exception.args.
    redacted = redact_credentials(value.buffer)
    if redacted == value.buffer:
        return value
    mark = copy(value)
    mark.buffer = redacted
    mark.pointer = min(len(redacted), len(redact_credentials(value.buffer[:value.pointer])))
    return mark
