"""Valyu synchronous Contents."""

from collections.abc import Mapping

from ....contracts.options import (
    OperationPolicy,
    PreparedOptions,
    prepare_options,
)
from ....contracts.results import URLFetchCandidate
from ....errors import ExecutionFailure
from ....observability.diagnostics import (
    best_effort_diagnostics,
    safe_diagnostic_fields,
)
from ....url_normalization import NormalizedURL
from ...response import ResponseContext
from ..web_common import (
    OUT_OF_BAND_ACTIONS,
    failure,
    fetch_response_diagnostics,
    non_empty_string,
    normalized_match,
    parse_fetch_with_diagnostics,
    parser_diagnostics,
    require_list,
    require_object,
)
from .common import ValyuClient, _business_failure_diagnostics


class ValyuContents(ValyuClient):
    fetch_policy = OperationPolicy(
        protected=(
            ("urls",),
            ("url",),
            ("async",),
            ("summary",),
            ("screenshot",),
            *OUT_OF_BAND_ACTIONS,
        ),
    )

    async def fetch(
        self, url: NormalizedURL, *, effective_options: PreparedOptions | None = None
    ) -> URLFetchCandidate:
        options = effective_options or prepare_options(self.fetch_policy, {}, {})

        def parse(payload: object) -> URLFetchCandidate:
            return self._parse_fetch(payload, url)

        def diagnostics(response: ResponseContext[object]) -> Mapping[str, object]:
            if not response.is_success:
                return {"category": "http_status", "semantic_result": "error"}
            return fetch_response_diagnostics(response, parse)

        payload = await self._post(
            "/v1/contents",
            stage="fetch",
            diagnostics=diagnostics,
            core={"urls": [str(url)], "summary": False, "screenshot": False, "async": False},
            options=options,
        )
        with parser_diagnostics(private_options=options.private):
            return parse_fetch_with_diagnostics(payload, parse)

    def _parse_fetch(self, payload: object, url: NormalizedURL) -> URLFetchCandidate:
        root = require_object(payload, self.name, "fetch", "response")
        if root.get("success") is False:
            raise failure(
                self.name,
                "fetch",
                "provider reported unsuccessful contents",
                diagnostics=best_effort_diagnostics(lambda: _business_failure_diagnostics(root)),
            )
        if root.get("success") is not True:
            raise failure(self.name, "fetch", "success must be true")
        results = require_list(root.get("results"), self.name, "fetch", "results")
        for item in results:
            try:
                result = require_object(item, self.name, "fetch", "result")
                matches = normalized_match(
                    result.get("url"), url, self.name, "fetch", equivalent_root_paths=True
                )
            except ExecutionFailure:
                continue
            if matches:
                break
        else:
            raise failure(self.name, "fetch", "matching contents URL was not returned")
        if result.get("status") in ("failed", "not_found"):
            raise failure(
                self.name,
                "fetch",
                "provider reported unsuccessful contents result",
                diagnostics=best_effort_diagnostics(
                    lambda: {
                        **_business_failure_diagnostics(result),
                        **safe_diagnostic_fields({"upstream_status": result["status"]}),
                    }
                ),
            )
        if result.get("status") != "success":
            raise failure(self.name, "fetch", "result.status must be success")
        if "final_url" in result and not normalized_match(
            result["final_url"], url, self.name, "fetch", equivalent_root_paths=True
        ):
            raise failure(self.name, "fetch", "final contents URL is incompatible")
        content = non_empty_string(result.get("content"), self.name, "fetch", "result.content")
        return URLFetchCandidate(raw_content=content, content=content)
