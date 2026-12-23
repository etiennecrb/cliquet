"""The server's clock, and a time as text. What reads the time takes a clock, so that a test can
give its own."""

from datetime import UTC, datetime


def utc_now() -> datetime:
    """The time in UTC: the clock of whatever is given no other."""
    return datetime.now(UTC)


def iso(at: datetime | None) -> str | None:
    """A time as ISO 8601 text, or None."""
    return None if at is None else at.isoformat()
