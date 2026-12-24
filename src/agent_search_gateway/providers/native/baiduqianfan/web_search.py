"""Qianfan web search."""

from ....contracts.options import PreparedOptions
from ....contracts.results import KeywordSearchHit
from ....errors import ExecutionFailure, InputFailure
from ....observability.diagnostics import CandidateCounts
from ..web_common import candidate_rejection_reason, require_list, require_object
from .common import QianfanClient


class WebSearch(QianfanClient):
    operation = "web_search"

    async def _search(self, query: str, options: PreparedOptions) -> list[KeywordSearchHit]:
        stage = self.operation
        root = await self._request(
            stage,
            {
                "messages": [{"role": "user", "content": query}],
                "search_source": "baidu_search_v2",
            },
            options,
        )
        references = require_list(root.get("references"), self.name, stage, "references")
        counts = CandidateCounts(len(references))
        hits: list[KeywordSearchHit] = []
        for item in references:
            url_source = item
            try:
                record = require_object(item, self.name, stage, "result")
                kind = record.get("type")
                url_source = self._web_url_source(record, kind)
                label = {"image": "Image", "video": "Video"}.get(str(kind), "")
                hits.append(self._hit(record, url=url_source.get("url"), stage=stage, label=label))
            except (ExecutionFailure, InputFailure):
                counts.reject(candidate_rejection_reason(url_source, "url"))
                continue
            counts.accept()
        self._log_counts(counts)
        return hits

    def _web_url_source(self, record: dict[str, object], kind: object) -> dict[str, object]:
        url = record.get("url")
        if (url is None or (isinstance(url, str) and not url.strip())) and kind in (
            "image",
            "video",
        ):
            return require_object(
                record.get(str(kind)), self.name, self.operation, f"result.{kind}"
            )
        return record
