"""Log summaries for failures whose original messages may contain secrets."""

import logging

from obsws_python.error import OBSSDKRequestError


def suppress_library_logs(namespace: str) -> None:
    """Keep a dependency namespace's unstructured records out of host handlers."""
    logger = logging.getLogger(namespace)
    if not any(isinstance(handler, logging.NullHandler) for handler in logger.handlers):
        logger.addHandler(logging.NullHandler())
    logger.propagate = False


def error_summary(error: Exception) -> str:
    """Keep the exception type and numeric OBS status, omitting response text."""
    kind = type(error).__name__
    if isinstance(error, OBSSDKRequestError) and type(error.code) is int:
        return f"{kind} (OBS status {error.code})"
    return kind
