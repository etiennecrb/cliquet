"""The server's clock. What reads the time takes a clock, so that a test can give its own."""

from datetime import UTC, datetime


def utc_now() -> datetime:
    """The time in UTC: the clock of whatever is given no other."""
    return datetime.now(UTC)
