"""Real and recording HTTP executors for provider adapter contract tests."""

import xml.etree.ElementTree as ET
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass

import httpx

from agent_search_gateway.models import RetryPolicy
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


class RecordingJsonExecutor:
    def __init__(self, responses: list[object]) -> None:
        self._responses = list(responses)
        self.requests: list[RecordedRequest] = []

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
        self.requests.append(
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
        return self._pop_response()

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
        self.requests.append(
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
        response = self._pop_response()
        if not isinstance(response, str):
            raise AssertionError("expected text response")
        return response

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
        self.requests.append(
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
        response = self._pop_response()
        if not isinstance(response, str):
            raise AssertionError("expected XML response")
        return ET.fromstring(response)

    def _pop_response(self) -> object:
        if not self._responses:
            raise AssertionError("unexpected HTTP request")
        response = self._responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response


class RecordingTextExecutor:
    def __init__(self, responses: list[str | BaseException]) -> None:
        self._responses = list(responses)
        self.requests: list[RecordedRequest] = []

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
        self.requests.append(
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
        if not self._responses:
            raise AssertionError("unexpected HTTP request")
        response = self._responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response


class RecordingHttpExecutor:
    def __init__(
        self,
        *,
        json_responses: list[object] | None = None,
        text_responses: list[str | BaseException] | None = None,
    ) -> None:
        self._json_responses = list(json_responses or [])
        self._text_responses = list(text_responses or [])
        self.requests: list[RecordedRequest] = []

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
        self.requests.append(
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
        if not self._json_responses:
            raise AssertionError("unexpected JSON HTTP request")
        response = self._json_responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response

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
        self.requests.append(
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
        return self._pop_text()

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
        self.requests.append(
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
        return ET.fromstring(self._pop_text())

    def _pop_text(self) -> str:
        if not self._text_responses:
            raise AssertionError("unexpected text HTTP request")
        response = self._text_responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response
