"""Reading a request's body, for the servers Starlette runs: the preview's and the sandbox's."""

from starlette.exceptions import HTTPException
from starlette.requests import Request

from cliquet.limits import size_text


async def read_body(request: Request, limit: int) -> bytes:
    """A request's body, of at most `limit` bytes. One that states a larger length is refused
    with a 413 before any of it is read, and one that sends more is refused once it has."""
    too_large = HTTPException(413, f"a request's body is at most {size_text(limit)}")
    stated = request.headers.get("content-length")
    if stated is not None and (not stated.isdigit() or int(stated) > limit):
        raise too_large
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            raise too_large
    return bytes(body)
