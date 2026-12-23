"""Small helpers for the words people and agents read."""


def listed(names: list[str]) -> str:
    """Names joined as a sentence lists them: a, b and c. No names make an empty string."""
    if not names:
        return ""
    return " and ".join(filter(None, [", ".join(names[:-1]), names[-1]]))


def shortened(text: str, limit: int) -> str:
    """`text`, or its first characters and "...", in at most `limit` characters."""
    return text if len(text) <= limit else text[: limit - 3] + "..."
