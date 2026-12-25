"""Shared native Search/Fetch diagnostics and credential redaction contracts."""

import logging
from urllib.parse import quote, quote_plus, urlparse

import httpx
import pytest

from agent_search_gateway.contracts.results import KeywordSearchHit, URLFetchCandidate
from agent_search_gateway.credentials.retry import RetryPolicy
from agent_search_gateway.errors import ErrorCode, ExecutionFailure
from agent_search_gateway.observability import SecretValue
from agent_search_gateway.providers.http import HttpExecutor, HttpStatusFailure
from agent_search_gateway.providers.native.decodo.scrape import DecodoScrape
from agent_search_gateway.providers.native.decodo.search import DecodoSearch
from agent_search_gateway.providers.native.zenrows.scrape import ZenRowsFetch, ZenRowsSearch
from agent_search_gateway.url_normalization import normalize_url
from tests.support.logging import structured_test_logger, without_debug_body_previews


@pytest.mark.parametrize(
    ("provider", "web_type", "fetch_type"),
    [("zenrows", ZenRowsSearch, ZenRowsFetch), ("decodo", DecodoSearch, DecodoScrape)],
    ids=["zenrows", "decodo"],
)
@pytest.mark.parametrize(
    ("stage", "outcome"),
    [
        ("search", "success"),
        ("search", "http"),
        ("search", "business"),
        ("search", "transport"),
        ("fetch", "success"),
        ("fetch", "http"),
        ("fetch", "transport"),
    ],
)
async def test_native_redaction_with_registered_secret(
    provider: str,
    web_type: type[ZenRowsSearch] | type[DecodoSearch],
    fetch_type: type[ZenRowsFetch] | type[DecodoScrape],
    stage: str,
    outcome: str,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A fake placeholder; its space exercises the actual query credential encoding.
    secret = SecretValue("PRIVATE_AUTH EXAMPLE")
    credential = secret.reveal()
    logger, stream = structured_test_logger(f"tests.{provider}.native-redaction", secrets=[secret])
    monkeypatch.setattr(logger, "propagate", True)
    monkeypatch.setattr(f"{web_type.search.__module__}._LOGGER", logger)
    caplog.set_level(logging.DEBUG)
    requests: list[httpx.Request] = []
    response_bodies: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        echo = (
            f"Authorization: Bearer {credential}\n"
            f"{request.url}\n"
            f"{quote(str(request.url), safe='')}\n"
        )
        if outcome == "transport":
            raise httpx.ConnectError(echo, request=request)
        status = 401 if outcome == "http" else 200
        if stage == "fetch":
            body = "# PRIVATE_RESPONSE_BODY\n" + echo
            response_bodies.append(body)
            return httpx.Response(status, text=body, headers={"content-type": "text/markdown"})
        if provider == "zenrows":
            payload: dict[str, object] = {
                "marker": "PRIVATE_RESPONSE_BODY",
                "parsed": {
                    "organic_results": [
                        {
                            "url": "https://example.com/result",
                            "title": "Result",
                            "snippet": "PRIVATE_SNIPPET",
                        }
                    ]
                },
                "detail": echo,
            }
            if outcome == "business":
                payload.update(code="AUTH004", status=402)
        else:
            payload = {
                "marker": "PRIVATE_RESPONSE_BODY",
                "status": "failed" if outcome == "business" else "done",
                "message": echo,
                "search_results": [
                    {
                        "link": "https://example.com/result",
                        "title": "Result",
                        "description": "PRIVATE_SNIPPET",
                        "outline": ["PRIVATE_SNIPPET", "PRIVATE_OUTLINE"],
                    }
                ],
            }
        return httpx.Response(status, json=payload)

    surfaced = ""
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        executor = HttpExecutor(
            client, RetryPolicy(1, 0, 0, 5), provider_name=provider, logger=logger
        )
        web = web_type(
            name=provider,
            api_url=f"https://{provider}.example.test",
            secret=secret,
            http_executor=executor,
        )
        reader = fetch_type(
            name=provider,
            api_url=f"https://{provider}.example.test",
            secret=secret,
            http_executor=executor,
        )

        async def invoke() -> list[KeywordSearchHit] | URLFetchCandidate:
            if stage == "search":
                return await web.search("PRIVATE_QUERY")
            return await reader.fetch(normalize_url("https://example.com/page?query=PRIVATE_QUERY"))

        if outcome == "success":
            result = await invoke()
            if stage == "search":
                snippet = "PRIVATE_SNIPPET"
                if provider == "decodo":
                    snippet += " PRIVATE_OUTLINE"
                assert result == [KeywordSearchHit("https://example.com/result", "Result", snippet)]
            else:
                assert result == URLFetchCandidate(response_bodies[0], response_bodies[0])
        else:
            with pytest.raises(ExecutionFailure) as caught:
                await invoke()
            assert caught.value.code is ErrorCode.ALL_PROVIDERS_FAILED
            if outcome == "http":
                assert isinstance(caught.value, HttpStatusFailure)
                assert caught.value.status_code == 401
            elif outcome == "business":
                assert caught.value.diagnostics["category"] == "provider_response"
            else:
                assert isinstance(caught.value.__cause__, httpx.ConnectError)
            surfaced = f"{caught.value}\n{caught.value!r}\n{caught.value.diagnostics!r}"

    assert len(requests) == 1
    forbidden = {
        credential,
        f"Bearer {credential}",
        quote(credential, safe=""),
        quote_plus(credential),
        quote(quote_plus(credential), safe=""),
    }
    assert quote_plus(credential) != quote(credential, safe="")
    if provider == "zenrows":
        assert requests[0].url.params["apikey"] == credential
        authenticated_url = str(requests[0].url)
        query_string = urlparse(authenticated_url).query
        serialized_params = dict(pair.split("=", 1) for pair in query_string.split("&"))
        assert serialized_params["apikey"] == quote_plus(credential)
        fully_encoded_url = quote(authenticated_url, safe="")
        assert quote(quote_plus(credential), safe="") in fully_encoded_url
        forbidden.update({authenticated_url, fully_encoded_url})
    else:
        assert requests[0].headers["Authorization"] == f"Bearer {credential}"
    logged = stream.getvalue()
    assert f"endpoint=https://{provider}.example.test/v1/" in logged
    for value in forbidden:
        assert value not in logged
        assert value not in surfaced
    assert "PRIVATE_QUERY" not in logged
    assert "PRIVATE_SNIPPET" not in logged
    assert "PRIVATE_OUTLINE" not in logged + surfaced
    assert "PRIVATE_RESPONSE_BODY" not in without_debug_body_previews(logged)
    previews = [
        vars(record)["gateway_fields"]
        for record in caplog.records
        if getattr(record, "gateway_event", None) == "upstream_body_preview"
    ]
    assert len(previews) == 1
    if stage == "search":
        assert previews[0]["request_body_preview"] is None
        assert previews[0]["response_body_preview"] is None
        assert "PRIVATE_RESPONSE_BODY" not in logged
    elif outcome != "transport":
        assert "PRIVATE_RESPONSE_BODY" in logged
        assert "<redacted>" in logged
