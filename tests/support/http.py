"""Real and recording HTTP executors for provider adapter contract tests."""

import xml.etree.ElementTree as ET
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass

import httpx

from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.providers.http import (
    HttpExecutor,
    RequestHeaders,
    ResponseDecoder,
    ResponseDiagnosticExtractor,
    ResponseInspector,
)
from agent_search_gateway.providers.response import ResponseContext


@asynccontextmanager
async def provider_response(provider: str, response: httpx.Response) -> AsyncIterator[HttpExecutor]:
    """Exercise the real executor with one offline response and no retries."""
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response)) as client:
        yield HttpExecutor(client, RetryPolicy(1, 0, 0, 5), provider_name=provider)


def json_response_context(response: httpx.Response) -> ResponseContext[object]:
    return ResponseContext(
        status_code=response.status_code,
        is_success=response.is_success,
        headers=response.headers,
        buffered_body_size=lambda: len(response.content),
        decode=response.json,
    )


def llm_text_response(request: httpx.Request, reply: str) -> httpx.Response:
    """Return one completed generation in the selected protocol's envelope."""
    path = request.url.path
    if path == "/v1/chat/completions":
        return httpx.Response(200, json={"choices": [{"message": {"content": reply}}]})
    block = {"type": "text", "text": reply}
    payload: dict[str, object]
    if path == "/v1/responses":
        payload = {
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "status": "completed",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": reply}],
                }
            ],
        }
    elif path == "/v1/messages":
        payload = {
            "type": "message",
            "role": "assistant",
            "stop_reason": "end_turn",
            "content": [block],
        }
    else:
        assert path == "/v1beta/interactions"
        payload = {
            "id": "private-interaction-id",
            "status": "completed",
            "steps": [{"type": "model_output", "content": [block]}],
        }
    return httpx.Response(200, json=payload)


def recording_response_transport(
    status_code: int, content: bytes
) -> tuple[httpx.MockTransport, list[httpx.Request]]:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status_code, content=content)

    return httpx.MockTransport(respond), requests


@dataclass(frozen=True, slots=True)
class RecordedRequest:
    method: str
    url: str
    stage: str
    headers: Mapping[str, str] | None
    params: Mapping[str, object] | None
    json_body: object | None
    response_mode: str
    preview_bodies: bool = True
    private_options: bool = False

    def __post_init__(self) -> None:
        if self.headers is not None:
            object.__setattr__(self, "headers", dict(self.headers))
        if self.params is not None:
            object.__setattr__(self, "params", deepcopy(dict(self.params)))
        object.__setattr__(self, "json_body", deepcopy(self.json_body))


def _pop_response(responses: list[object], error: str) -> object:
    if not responses:
        raise AssertionError(error)
    response = responses.pop(0)
    if isinstance(response, BaseException):
        raise response
    return response


class _TextRecorder:
    def __init__(self, responses: Sequence[object]) -> None:
        self._responses = list(responses)
        self.requests: list[RecordedRequest] = []

    def _record(self, request: RecordedRequest) -> object:
        self.requests.append(request)
        return _pop_response(self._responses, "unexpected HTTP request")

    async def request_text(
        self,
        method: str,
        url: str,
        *,
        stage: str,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, object] | None = None,
        json_body: object | None = None,
        response_diagnostics: ResponseDiagnosticExtractor | None = None,
        preview_bodies: bool = True,
        private_options: bool = False,
    ) -> str:
        response = self._record(
            RecordedRequest(
                method,
                url,
                stage,
                headers,
                params,
                json_body,
                "text",
                preview_bodies=preview_bodies,
                private_options=private_options,
            )
        )
        if not isinstance(response, str):
            raise AssertionError("expected text response")
        return response


class RecordingTextExecutor(_TextRecorder):
    def __init__(self, responses: list[str | BaseException]) -> None:
        super().__init__(responses)


class RecordingJsonExecutor(_TextRecorder):
    """Consume JSON, text and XML responses in the order they were queued."""

    async def request_json(
        self,
        method: str,
        url: str,
        *,
        stage: str,
        headers: RequestHeaders | None = None,
        params: Mapping[str, object] | None = None,
        json_body: object | None = None,
        response_inspector: ResponseInspector | None = None,
        response_diagnostics: ResponseDiagnosticExtractor | None = None,
        response_decoder: ResponseDecoder | None = None,
        max_response_bytes: int | None = None,
        preview_bodies: bool = True,
        private_options: bool = False,
        inherit_client_defaults: bool = True,
    ) -> object:
        request_headers = headers() if callable(headers) else headers
        return self._record(
            RecordedRequest(
                method,
                url,
                stage,
                request_headers,
                params,
                json_body,
                "json",
                preview_bodies=preview_bodies,
                private_options=private_options,
            )
        )

    async def request_xml(
        self,
        method: str,
        url: str,
        *,
        stage: str,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, object] | None = None,
        json_body: object | None = None,
        response_diagnostics: ResponseDiagnosticExtractor | None = None,
        preview_bodies: bool = True,
        private_options: bool = False,
    ) -> ET.Element:
        response = self._record(
            RecordedRequest(
                method,
                url,
                stage,
                headers,
                params,
                json_body,
                "xml",
                preview_bodies=preview_bodies,
                private_options=private_options,
            )
        )
        if not isinstance(response, str):
            raise AssertionError("expected XML response")
        return ET.fromstring(response)


class RecordingHttpExecutor(RecordingJsonExecutor):
    """Keep JSON responses separate from the queue shared by text and XML."""

    def __init__(
        self,
        *,
        json_responses: list[object] | None = None,
        text_responses: list[str | BaseException] | None = None,
    ) -> None:
        super().__init__(json_responses or [])
        self._text_responses: list[object] = list(text_responses or [])

    def _record(self, request: RecordedRequest) -> object:
        self.requests.append(request)
        if request.response_mode == "json":
            return _pop_response(self._responses, "unexpected JSON HTTP request")
        return _pop_response(self._text_responses, "unexpected text HTTP request")
