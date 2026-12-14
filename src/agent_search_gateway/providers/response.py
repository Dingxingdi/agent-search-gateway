"""Private, attempt-local response view for HTTP callbacks."""

from collections.abc import Callable, Iterator, Mapping
from typing import Generic, TypeVar, cast

import httpx

T_co = TypeVar("T_co", covariant=True)
_UNDECODED = object()


class ResponseHeaders(Mapping[str, str]):
    """Read-only view of HTTPX headers with case-insensitive lookup."""

    __slots__ = ("_headers",)

    def __init__(self, headers: httpx.Headers) -> None:
        self._headers = headers

    def __getitem__(self, key: str) -> str:
        return self._headers[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._headers)

    def __len__(self) -> int:
        return len(self._headers)

    def get_list(self, key: str, split_commas: bool = False) -> list[str]:
        return self._headers.get_list(key, split_commas=split_commas)


class ResponseContext(Generic[T_co]):
    """Share the executor-selected payload within one HTTP attempt.

    The size callback reports buffered bytes, or None when unavailable. A None
    decoder gives custom-codec callbacks a metadata-only view.
    """

    __slots__ = (
        "_status_code",
        "_is_success",
        "_headers",
        "_buffered_body_size",
        "_decode",
        "_value",
        "_error",
    )

    def __init__(
        self,
        *,
        status_code: int,
        is_success: bool,
        headers: httpx.Headers,
        buffered_body_size: Callable[[], int | None],
        decode: Callable[[], T_co] | None,
    ) -> None:
        self._status_code = status_code
        self._is_success = is_success
        self._headers = ResponseHeaders(headers)
        self._buffered_body_size = buffered_body_size
        self._decode = decode
        self._value: object = _UNDECODED
        self._error: Exception | None = None

    @property
    def status_code(self) -> int:
        return self._status_code

    @property
    def is_success(self) -> bool:
        return self._is_success

    @property
    def headers(self) -> ResponseHeaders:
        return self._headers

    @property
    def body_empty(self) -> bool:
        """Check whether an available buffered body contains zero bytes."""
        return self._buffered_body_size() == 0

    @property
    def payload(self) -> T_co:
        """Return the shared decoded value or re-raise its original decode error."""
        if self._error is not None:
            raise self._error
        if self._value is _UNDECODED:
            decode = self._decode
            if decode is None:
                raise RuntimeError("No standard decoder for this response context")
            try:
                self._value = decode()
            except Exception as exc:
                self._error = exc
                raise
        return cast(T_co, self._value)
