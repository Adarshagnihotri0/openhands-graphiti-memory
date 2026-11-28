"""Thin async adapter over graphiti-core with retries, timeouts and fail-open startup.

Only methods that exist on ``graphiti_core.Graphiti`` are used: ``add_episode``,
``search`` (returns ``EntityEdge`` facts), ``remove_episode`` and the underlying driver
for episode lookups by name.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any, TypeVar

from graphiti_core import Graphiti
from graphiti_core.edges import EntityEdge
from graphiti_core.llm_client import OpenAIClient
from graphiti_core.llm_client.config import LLMConfig
from graphiti_core.nodes import EpisodeType, EpisodicNode
from tenacity import AsyncRetrying, retry_if_exception, stop_after_attempt, wait_exponential

from graphiti_memory.config.settings import GraphitiConfig
from graphiti_memory.exceptions import GraphConnectionError, GraphOperationError, GraphTimeoutError
from graphiti_memory.utils.logging import MemoryLogger

T = TypeVar("T")

#: After a failed connection attempt, wait this long before trying again instead of
#: paying the connection timeout on every call while the database is down.
RECONNECT_BACKOFF_SECONDS = 30.0

_GROUP_ID_UNSAFE = re.compile(r"[^A-Za-z0-9_-]+")


def safe_group_id(*parts: str) -> str:
    """Graphiti group ids allow only ASCII letters, digits, '-' and '_'.

    Repository names such as ``owner/repo`` or branches such as ``feature/x`` are
    otherwise rejected by Graphiti, so unsafe runs are replaced with '-'.
    """
    return "_".join(_GROUP_ID_UNSAFE.sub("-", part).strip("-") or "default" for part in parts)


def _is_transient(error: BaseException) -> bool:
    """Retry timeouts and connection-level failures, never programming errors."""
    if isinstance(error, (asyncio.TimeoutError, GraphTimeoutError, GraphConnectionError, OSError)):
        return True
    name = type(error).__name__
    return name in {"ServiceUnavailable", "SessionExpired", "TransientError"}


class GraphitiClient:
    """Graphiti connection with retry, per-call timeout and graceful startup failure."""

    def __init__(self, config: GraphitiConfig, logger: MemoryLogger, graphiti: Graphiti | None = None) -> None:
        self.config = config
        self.logger = logger
        self._graphiti: Graphiti | None = graphiti
        self._initialized = graphiti is not None
        self._last_failure: float | None = None
        self._lock = asyncio.Lock()

    @property
    def is_connected(self) -> bool:
        return self._initialized and self._graphiti is not None

    async def initialize(self) -> None:
        """Connect and build indices. Raises GraphConnectionError on failure (the caller decides to fail open)."""
        if self._initialized:
            return
        async with self._lock:
            if self._initialized:
                return
            if self._last_failure is not None and time.monotonic() - self._last_failure < RECONNECT_BACKOFF_SECONDS:
                raise GraphConnectionError("Graphiti unavailable (recent connection failure)", {})
            try:
                graphiti = Graphiti(
                    uri=self.config.database_uri,
                    user=self.config.database_user,
                    password=self.config.database_password,
                    llm_client=self._create_llm_client(),
                )
                await asyncio.wait_for(graphiti.build_indices_and_constraints(), self.config.timeout_seconds)
            except Exception as error:
                self._last_failure = time.monotonic()
                self.logger.log_graphiti_failure(error, "initialization")
                raise GraphConnectionError(f"Failed to initialize Graphiti: {error}", {"error": str(error)}) from error
            self._graphiti = graphiti
            self._initialized = True
            self._last_failure = None
            self.logger.logger.info("Graphiti client initialized", database=self.config.database_provider)

    async def close(self) -> None:
        if self._graphiti:
            await self._graphiti.close()  # type: ignore[no-untyped-call]
        self._graphiti = None
        self._initialized = False

    async def _graph(self) -> Graphiti:
        await self.initialize()
        if self._graphiti is None:  # pragma: no cover - initialize() raises instead
            raise GraphConnectionError("Graphiti client not initialized", {})
        return self._graphiti

    async def _call(self, operation: str, make_call: Callable[[Graphiti], Awaitable[T]]) -> T:
        """Run one Graphiti call with a timeout, retrying transient failures.

        ``make_call`` is invoked afresh on every attempt: a coroutine object can only be
        awaited once, so retrying requires creating a new one.
        """
        graph = await self._graph()
        retryer = AsyncRetrying(
            stop=stop_after_attempt(max(1, self.config.max_retries)),
            wait=wait_exponential(multiplier=self.config.retry_delay, min=0.5, max=10.0),
            retry=retry_if_exception(_is_transient),
            reraise=True,
        )
        try:
            async for attempt in retryer:
                with attempt:
                    try:
                        return await asyncio.wait_for(make_call(graph), self.config.timeout_seconds)
                    except asyncio.TimeoutError as error:
                        raise GraphTimeoutError(operation, self.config.timeout_seconds) from error
        except (GraphTimeoutError, GraphConnectionError):
            raise
        except Exception as error:
            raise GraphOperationError(f"{operation} failed: {error}", {"error": str(error)}) from error
        raise GraphOperationError(f"{operation} did not run", {})  # pragma: no cover

    def _create_llm_client(self) -> OpenAIClient:
        return OpenAIClient(
            config=LLMConfig(
                api_key=self.config.llm_api_key or "",
                model=self.config.llm_model,
                temperature=self.config.llm_temperature,
                base_url=self.config.llm_base_url,
            )
        )

    # ── Operations ────────────────────────────────────────────────────────────

    async def add_episode(
        self,
        name: str,
        episode_body: str,
        source_description: str,
        group_id: str,
        reference_time: datetime | None = None,
    ) -> Any:
        """Add an episode; Graphiti extracts entities and facts from it."""
        return await self._call(
            "add_episode",
            lambda graph: graph.add_episode(
                name=name,
                episode_body=episode_body,
                source=EpisodeType.text,
                source_description=source_description,
                reference_time=reference_time or datetime.now(timezone.utc),
                group_id=group_id,
            ),
        )

    async def search_edges(self, query: str, group_ids: list[str], limit: int) -> list[EntityEdge]:
        """Hybrid search over extracted facts, best first."""
        return await self._call(
            "search", lambda graph: graph.search(query=query, group_ids=group_ids, num_results=limit)
        )

    async def get_episodes(self, uuids: list[str]) -> list[EpisodicNode]:
        if not uuids:
            return []
        return await self._call("get_episodes", lambda graph: EpisodicNode.get_by_uuids(graph.driver, uuids))

    async def find_episodes_by_name(self, name: str) -> list[EpisodicNode]:
        """Episodes with an exact name, newest first."""

        async def run(graph: Graphiti) -> list[EpisodicNode]:
            records, _summary, _keys = await graph.driver.execute_query(
                "MATCH (e:Episodic {name: $name}) RETURN e.uuid AS uuid ORDER BY e.created_at DESC",
                params={"name": name},
            )
            found = [str(record["uuid"]) for record in records]
            return await EpisodicNode.get_by_uuids(graph.driver, found) if found else []

        return await self._call("find_episodes_by_name", run)

    async def remove_episode(self, episode_uuid: str) -> None:
        await self._call("remove_episode", lambda graph: graph.remove_episode(episode_uuid))
