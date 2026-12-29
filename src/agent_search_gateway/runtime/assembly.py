"""Assemble instance execution, storage and public metadata for one daemon."""

import logging
from dataclasses import dataclass

import httpx

from ..config.resolve import ResolvedConfig
from ..contracts.inventory import PublicInventory
from ..fetch.sources import FetchScheduler
from ..fetch.workflow import FetchWorkflow
from ..llm.stages import LLMStages
from ..observability import log_event
from ..search.execution import SearchExecutor
from ..storage.paths import RuntimePaths
from ..storage.result_writer import ResultWriter
from ..storage.url_store import URLStore
from .bindings import RuntimeBindings, bind_processing, build_bindings
from .inventory import public_inventory
from .preflight import PreparedDependencies
from .privacy import OptionPrivacy
from .resources import HttpClientFactory


@dataclass(frozen=True, slots=True, repr=False)
class Runtime:
    bindings: RuntimeBindings
    store: URLStore
    search_orchestrator: SearchExecutor
    fetch_orchestrator: FetchWorkflow
    public_providers: PublicInventory
    option_privacy: OptionPrivacy

    @classmethod
    async def build(
        cls,
        config: ResolvedConfig,
        paths: RuntimePaths,
        *,
        prepared: PreparedDependencies | None = None,
        http_client_factory: HttpClientFactory = httpx.AsyncClient,
    ) -> "Runtime":
        bindings = await build_bindings(
            config, prepared=prepared, http_client_factory=http_client_factory
        )
        async with bindings.resources.close_on_error():
            timeout = config.retry.request_timeout_seconds
            processing = bind_processing(
                bindings.directory, config.fetch_llm, request_timeout_seconds=timeout
            )
            stages = LLMStages(fetch_scheduler=processing)
            store = URLStore()
            runtime = cls(
                bindings=bindings,
                store=store,
                search_orchestrator=SearchExecutor(
                    search_view=bindings.search_view,
                    store=store,
                    result_writer=ResultWriter(paths.results_dir),
                    paper_resolver=bindings.resolver,
                ),
                fetch_orchestrator=FetchWorkflow(
                    store=store,
                    scheduler=FetchScheduler(
                        bindings.fetch_view, stages, request_timeout_seconds=timeout
                    ),
                    stages=stages,
                    fetch_view=bindings.fetch_view,
                ),
                public_providers=public_inventory(bindings.directory),
                option_privacy=OptionPrivacy.from_bindings(bindings, config.fetch_llm),
            )
            _log_assembly(config, bindings)
            return runtime

    async def aclose(self) -> None:
        await self.bindings.aclose()


def _log_assembly(config: ResolvedConfig, bindings: RuntimeBindings) -> None:
    """Report each physical provider once per role without exposing credentials or defaults."""
    web: dict[str, bool] = {}
    academic: dict[str, bool] = {}
    llm: dict[str, bool] = {}
    oa: dict[str, bool] = {}
    proxy = {p.name: p.use_proxy for p in config.providers if p.active}
    for key, bound in bindings.directory.items():
        item = bound.resolved
        if item.kind == "llm":
            llm[key.provider] = proxy[key.provider]
        elif item.kind == "native":
            group = {"academic": academic, "resolve": oa}.get(item.interface, web)
            group[key.provider] = proxy[key.provider]

    def settings(providers: dict[str, bool]) -> str:
        return (
            ",".join(f"{name}:{str(enabled).lower()}" for name, enabled in providers.items()) or "-"
        )

    log_event(
        logging.getLogger(__package__),
        logging.DEBUG,
        "runtime_built",
        web_use_proxy=settings(web),
        academic_use_proxy=settings(academic),
        llm_use_proxy=settings(llm),
        oa_use_proxy=settings(oa),
        web_providers=",".join(web) or "-",
        web_provider_count=len(web),
        academic_providers=",".join(academic) or "-",
        academic_provider_count=len(academic),
        llm_providers=",".join(llm) or "-",
        llm_provider_count=len(llm),
        oa_resolver=next(iter(oa), "-"),
    )
