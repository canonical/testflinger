# Copyright (C) 2025 Canonical Ltd.
"""Constants for the Testflinger CLI."""

SNAP_NAME = "testflinger-cli"
SNAP_PRIVATE_DIRS = [
    "/tmp",  # noqa: S108
]

LOG_FORMAT = (
    "%(levelname)s: %(asctime)s %(filename)s:%(lineno)d -- %(message)s"
)
LOG_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

TESTFLINGER_SERVER = "https://testflinger.canonical.com"
TESTFLINGER_ERROR_THRESHOLD = 3

# Retry settings for requests that fail due to transient errors
DEFAULT_MAX_RETRIES = 5
DEFAULT_BACKOFF_BASE = 5  # seconds
DEFAULT_BACKOFF_MAX = 60  # seconds
RETRYABLE_STATUS_CODES = (502, 503, 504)

DEFAULT_RESERVE_TIMEOUT = 3600
DEFAULT_SECRET_EXPIRATION = 60 * 60 * 24 * 365  # year in seconds
# Mirrors the server limit for a mark-broken description
MARK_BROKEN_DESCRIPTION_MAX = 2000

EVENTS_CHOICES = [
    "event_name",
    "timestamp",
    "message",
    "detail",
    "exit_code",
    "phase",
]
