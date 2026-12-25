"""Qianfan agentic search."""

from ....contracts.options import PreparedOptions
from ....contracts.results import KeywordSearchHit
from ....errors import ExecutionFailure, InputFailure
from ....observability.diagnostics import CandidateCounts
from ..web_common import (
    candidate_rejection_reason,
    failure,
    optional_string,
    require_list,
    require_object,
)
from .common import QianfanClient


class AgenticSearch(QianfanClient):
    operation = "agentic_search"

    async def _search(self, query: str, options: PreparedOptions) -> list[KeywordSearchHit]:
        stage = self.operation
        root = await self._request(stage, {"query": query}, options)
        groups: list[tuple[str, list[object]]] = []
        for container, key, label in (
            ("web_page_result", "web_pages", ""),
            ("image_result", "images", "Image"),
            ("video_result", "videos", "Video"),
            ("card_result", "cards", ""),
        ):
            if container not in root:
                continue
            group = require_object(root[container], self.name, stage, container)
            if key in ("images", "videos", "cards") and key in group and group[key] is None:
                groups.append((label, []))
                continue
            items = require_list(group.get(key), self.name, stage, key)
            if container != "card_result":
                groups.append((label, items))
        if not groups and "card_result" not in root:
            raise failure(self.name, stage, "response is missing a result container")

        counts = CandidateCounts(sum(len(items) for _, items in groups))
        hits: list[KeywordSearchHit] = []
        for label, items in groups:
            for item in items:
                try:
                    hits.append(self._agentic_hit(item, label))
                except (ExecutionFailure, InputFailure):
                    counts.reject(candidate_rejection_reason(item, "url"))
                    continue
                counts.accept()
        self._log_counts(counts)
        return hits

    def _agentic_hit(self, item: object, label: str) -> KeywordSearchHit:
        stage = self.operation
        record = require_object(item, self.name, stage, "result")
        raw_content = ""
        if not label:
            raw_content = optional_string(record.get("content"), self.name, stage, "result.content")
        return self._hit(
            record, url=record.get("url"), stage=stage, label=label, raw_content=raw_content
        )
