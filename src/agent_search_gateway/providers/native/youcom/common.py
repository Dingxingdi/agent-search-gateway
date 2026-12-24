"""You.com member classification and shared transports."""

import posixpath
from collections.abc import Callable, Mapping
from typing import Literal
from urllib.parse import unquote, urlsplit
from uuid import uuid4

import httpx

from ....contracts.options import (
    NativeOptions,
    OptionError,
)
from ....errors import ConfigFailure, ErrorCode
from ....observability import SecretValue
from ....observability.diagnostics import safe_diagnostic_fields
from ...http import ProviderResponseFailure
from ...response import ResponseContext
from ..web_common import (
    OUT_OF_BAND_ACTIONS,
    JsonRequester,
)
from .mcp import _FREE_ENDPOINT, decode_tool_response, tool_request

_DEFAULT_API_URL = "https://ydc-index.io"
_MCP_MAX_RESPONSE_BYTES = 8 * 1024 * 1024

_KNOWN_ERROR_CODES = frozenset(
    {
        "unauthorized",
        "payment_required",
        "forbidden",
        "invalid_request",
        "spend_cap_exceeded",
    }
)


def _is_free_mcp_endpoint(api_url: object) -> bool:
    if not isinstance(api_url, str):
        raise ConfigFailure(ErrorCode.CONFIG_ERROR, "Invalid You.com API URL")
    try:
        url = urlsplit(api_url)
    except ValueError:
        raise ConfigFailure(ErrorCode.CONFIG_ERROR, "Invalid You.com API URL") from None
    # IDNA treats these three characters as DNS label separators, as does HTTPX.
    host = unquote(url.hostname or "").lower().translate(str.maketrans("\u3002\uff0e\uff61", "..."))
    if host.rstrip(".") != "api.you.com":
        return False
    # Reject aliases of official MCP paths before they can be treated as REST roots.
    decoded_path = "/" + unquote(url.path).lstrip("/")
    if not (url.path.startswith("/mcp") or posixpath.normpath(decoded_path).startswith("/mcp")):
        return False
    scheme, _, remainder = api_url.partition("://")
    if (
        scheme.lower() == "https"
        and url.netloc.lower() in {"api.you.com", "api.you.com:443"}
        and url.path in {"/mcp/free", "/mcp/free/"}
        # Reconstruct the suffix to reject even empty query/fragment delimiters.
        and remainder == url.netloc + url.path
    ):
        return True
    raise ConfigFailure(ErrorCode.CONFIG_ERROR, "Unsupported You.com MCP endpoint")


def _use_free_mcp(api_url: object, has_api_key: bool) -> bool:
    use_mcp = _is_free_mcp_endpoint(api_url)
    if use_mcp and has_api_key:
        raise ConfigFailure(ErrorCode.CONFIG_ERROR, "You.com free MCP does not accept an API key")
    if not use_mcp and not has_api_key:
        raise ConfigFailure(ErrorCode.CONFIG_ERROR, "You.com REST requires an API key")
    return use_mcp


def _error_code(payload: object) -> str | None:
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    if isinstance(error, str) and error.strip():
        if error in _KNOWN_ERROR_CODES:
            return error
        code = payload.get("code")
        return code if isinstance(code, str) and code in _KNOWN_ERROR_CODES else "unknown"
    if isinstance(error, dict) and ("code" in error or "message" in error):
        code = error.get("code")
        return code if isinstance(code, str) and code in _KNOWN_ERROR_CODES else "unknown"
    results = payload.get("results")
    has_results = isinstance(results, dict) and isinstance(results.get("web"), list)
    detail = payload.get("detail")
    if not has_results and isinstance(detail, str) and detail.strip():
        return "unknown"
    return None


def _error_diagnostics(code: str) -> dict[str, object]:
    return safe_diagnostic_fields(
        {
            "category": "provider_response",
            "semantic_result": "error",
            "response_kind": "object",
            "upstream_code": code,
        }
    )


# Reserve the RPC envelope even before a credential has been selected.
_CONTROLS = (
    ("jsonrpc",),
    ("method",),
    ("id",),
    ("name",),
    ("tool",),
    ("tool_name",),
    ("toolName",),
    ("params",),
    ("arguments",),
    ("_meta",),
    ("metadata",),
    *OUT_OF_BAND_ACTIONS,
)

_MCP_HEADERS = {
    "mcpmethod",
    "mcpname",
    "mcpprotocolversion",
    "mcpsessionid",
    "payment",
    "paymentsignature",
}


def _validate_transport(fields: NativeOptions, kind: str) -> None:
    for key in fields:
        header = key.casefold().replace("-", "").replace("_", "")
        if header in {"accept", "contenttype"}:
            raise OptionError("Protected HTTP control")
        if kind == "free_mcp" and (
            header in _MCP_HEADERS or key.startswith("io.modelcontextprotocol/")
        ):
            raise OptionError("Protected MCP control")


class YouComClient:
    @staticmethod
    def transport_kind(options: Mapping[str, object], has_api_key: bool) -> str:
        use_mcp = _use_free_mcp(options.get("api_url", _DEFAULT_API_URL), has_api_key)
        return "free_mcp" if use_mcp else "rest"

    def __init__(
        self,
        *,
        name: str,
        api_url: str = _DEFAULT_API_URL,
        secret: SecretValue | None = None,
        http_executor: JsonRequester,
    ) -> None:
        self._use_mcp = _use_free_mcp(api_url, secret is not None)
        self.name = name
        self._api_url = _FREE_ENDPOINT if self._use_mcp else api_url
        self._secret = secret
        self._http = http_executor

    def _rest_headers(self) -> dict[str, str]:
        if self._secret is None:
            raise ConfigFailure(ErrorCode.CONFIG_ERROR, "You.com REST requires an API key")
        return {"X-API-Key": self._secret.reveal()}

    async def _call_mcp(
        self,
        tool_name: Literal["you-search", "you-extract"],
        arguments: Mapping[str, object],
        stage: str,
        parse: Callable[[object], object],
        *,
        private_options: bool,
    ) -> object:
        rpc_id = uuid4().hex
        headers, body = tool_request(rpc_id, tool_name, arguments)
        diagnostics: dict[str, object] = {}

        def decode(response: httpx.Response) -> object:
            payload = decode_tool_response(response, rpc_id, self.name, stage)
            parsed = parse(payload)
            diagnostics.update(semantic_result="success", response_kind="object")
            return parsed

        return await self._http.request_json(
            "POST",
            self._api_url,
            stage=stage,
            headers=headers,
            json_body=body,
            response_decoder=decode,
            response_diagnostics=lambda response: diagnostics,
            max_response_bytes=_MCP_MAX_RESPONSE_BYTES,
            preview_bodies=False,
            private_options=private_options,
            inherit_client_defaults=False,
        )

    def _inspect_response(
        self, response: ResponseContext[object], stage: str
    ) -> ProviderResponseFailure | None:
        if response.status_code != 200:
            return None
        try:
            payload = response.payload
        except ValueError:
            return None
        code = _error_code(payload)
        if code is None:
            return None
        return ProviderResponseFailure(
            self.name,
            stage,
            status_code=response.status_code,
            retryable=False,
            safe_reason="provider reported failure",
            diagnostics=_error_diagnostics(code),
        )
