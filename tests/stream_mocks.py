"""A mocked streaming HTTP response for tests that do not need a real socket."""

from unittest.mock import MagicMock


def stream_response(*chunks, length=None, status=200):
    """Mimic `requests.get(..., stream=True)`.

    The body is delivered through `response.raw.read1()`, as the downloader reads it. Each item of
    `chunks` is returned by one read1() call; an exception instance is raised at that point; after
    the last item read1() returns b"" (end of stream). `length` is the advertised Content-Length and
    defaults to the number of bytes in `chunks`.
    """
    if length is None:
        length = sum(len(c) for c in chunks if isinstance(c, bytes))
    response = MagicMock(status_code=status, headers={"content-length": str(length)})
    response.__enter__.return_value = response
    pending = iter(chunks)

    def read1(amount=None):
        item = next(pending, b"")
        if isinstance(item, BaseException):
            raise item
        return item

    response.raw.read1.side_effect = read1
    return response
