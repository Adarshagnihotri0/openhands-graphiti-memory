"""Service behaviour against real graphiti-core result types (no mocks of the service)."""

from __future__ import annotations

import asyncio

import pytest

from graphiti_memory.client.graphiti_client import GraphitiClient, safe_group_id
from graphiti_memory.config.settings import GraphitiConfig
from graphiti_memory.exceptions import GraphTimeoutError
from graphiti_memory.models import BugFixMemory, DecisionMemory, MemoryQuery, MemoryType, MemoryUpdate
from graphiti_memory.pipeline import MemoryPipeline
from graphiti_memory.service.memory_scorer import MemoryScorer
from graphiti_memory.service.memory_service import MemoryService
from graphiti_memory.tests.fake_graphiti import FakeGraphitiClient
from graphiti_memory.utils.logging import MemoryLogger


@pytest.fixture
def config() -> GraphitiConfig:
    return GraphitiConfig(
        repository_scope="acme/api",
        branch_scope="main",
        auto_update_similar=False,
        max_retries=3,
        retry_delay=0.1,
        timeout_seconds=1.0,
    )


@pytest.fixture
def parts(config: GraphitiConfig):
    logger = MemoryLogger(config)
    client = FakeGraphitiClient(config, logger)
    scorer = MemoryScorer(config, logger)
    service = MemoryService(config, client, scorer, logger)
    return client, service, MemoryPipeline(config, client, service, scorer, logger)


def bug(title: str = "Login crash", **extra) -> BugFixMemory:
    return BugFixMemory(
        title=title,
        content="Tokens expired during refresh. Refresh now retries once.",
        bug_type="race",
        root_cause="expired token",
        solution="retry refresh",
        repository="acme/api",
        module="auth",
        confidence=0.9,
        **extra,
    )


async def test_search_maps_graphiti_facts_back_to_typed_memories(parts) -> None:
    _client, service, _ = parts
    stored = bug()
    await service.store_memory(stored)

    results = await service.search_memories(MemoryQuery(query_text="token refresh retries", repositories=["acme/api"]))

    assert [r.memory.uuid for r in results] == [stored.uuid]
    memory = results[0].memory
    assert memory.memory_type is MemoryType.BUG_FIX
    assert (memory.repository, memory.module, memory.confidence) == ("acme/api", "auth", 0.9)
    assert any("retries" in fact for fact in results[0].matched_entities)
    assert 0 < results[0].score <= 1


async def test_filters_apply_to_rebuilt_metadata(parts) -> None:
    _client, service, _ = parts
    await service.store_memory(bug())
    await service.store_memory(
        DecisionMemory(
            title="Token store",
            content="We chose Redis for token refresh state.",
            decision_type="storage",
            rationale="fast",
            repository="acme/api",
        )
    )
    query = MemoryQuery(query_text="token refresh", repositories=["acme/api"], memory_types=[MemoryType.DECISION])
    results = await service.search_memories(query)
    assert [r.memory.memory_type for r in results] == [MemoryType.DECISION]
    assert (
        await service.search_memories(
            MemoryQuery(query_text="token refresh", min_confidence=0.95, repositories=["acme/api"])
        )
        == []
    )


async def test_repositories_are_isolated(parts) -> None:
    _client, service, _ = parts
    await service.store_memory(bug())
    other = await service.search_memories(MemoryQuery(query_text="token refresh", repositories=["acme/web"]))
    assert other == []


async def test_invalidated_facts_are_not_recalled(parts) -> None:
    client, service, _ = parts
    await service.store_memory(bug())
    for edge in client.edges:
        edge.invalid_at = edge.created_at
    assert await service.search_memories(MemoryQuery(query_text="token refresh", repositories=["acme/api"])) == []


async def test_update_replaces_the_stored_version(parts) -> None:
    client, service, _ = parts
    stored = bug()
    await service.store_memory(stored)
    updated = await service.update_memory(MemoryUpdate(uuid=stored.uuid, content="Refresh uses a mutex now."))

    assert updated is not None
    assert updated.content == "Refresh uses a mutex now."
    assert len(await client.find_episodes_by_name(service.episode_name(stored.uuid))) == 1
    assert (await service.retrieve_memory(stored.uuid)).content == "Refresh uses a mutex now."
    assert await service.search_memories(MemoryQuery(query_text="retries once", repositories=["acme/api"])) == []


async def test_delete_removes_every_version_and_its_facts(parts) -> None:
    client, service, _ = parts
    stored = bug()
    await service.store_memory(stored)
    assert await service.delete_memory(stored.uuid) is True
    assert await service.retrieve_memory(stored.uuid) is None
    assert client.edges == []
    assert await service.delete_memory(stored.uuid) is False


async def test_search_fails_open_when_the_graph_is_down(parts) -> None:
    client, service, pipeline = parts
    await service.store_memory(bug())
    client.fail_with = ConnectionError("neo4j down")
    assert await service.search_memories(MemoryQuery(query_text="token", repositories=["acme/api"])) == []
    assert await pipeline.before_task("fix the token refresh") == ""


async def test_pipeline_works_without_context_and_scopes_bug_fixes(parts, config) -> None:
    client, _service, pipeline = parts
    assert await pipeline.before_task("anything", None) == ""
    await pipeline.analyze_and_remember(
        "Fixed the crash: root cause was an expired token.", "bug_fix", {"repository": "acme/worker"}
    )
    episode = next(iter(client.episodes.values()))
    assert episode.group_id == safe_group_id("acme/worker", config.branch_scope, config.group_id)


def test_group_ids_are_safe_for_graphiti() -> None:
    assert safe_group_id("acme/api", "feature/x", "openhands") == "acme-api_feature-x_openhands"
    assert safe_group_id("", "main", "g") == "default_main_g"


class _FlakyGraph:
    """Minimal graph whose first calls fail with a transient error."""

    def __init__(self, failures: int, delay: float = 0.0) -> None:
        self.calls = 0
        self.failures = failures
        self.delay = delay

    async def search(self, **_kwargs):
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.calls <= self.failures:
            raise OSError("connection reset")
        return ["ok"]


async def test_retry_recreates_the_call_each_attempt(config) -> None:
    graph = _FlakyGraph(failures=2)
    client = GraphitiClient(config, MemoryLogger(config), graphiti=graph)  # type: ignore[arg-type]
    assert await client.search_edges("q", ["g"], 5) == ["ok"]
    assert graph.calls == 3


async def test_calls_time_out(config) -> None:
    config.max_retries = 1
    client = GraphitiClient(config, MemoryLogger(config), graphiti=_FlakyGraph(failures=0, delay=5))  # type: ignore[arg-type]
    with pytest.raises(GraphTimeoutError):
        await client.search_edges("q", ["g"], 5)


async def test_recent_memories_are_newest_first_and_filtered_by_type(parts):
    _, service, _ = parts
    first = await service.remember_decision(
        title="Use Postgres", decision_type="database", rationale="ACID", content="Postgres stores orders."
    )
    second = await service.remember_bug_fix(
        title="Fix race", bug_type="race condition", root_cause="shared cache", solution="lock it"
    )

    recent = await service.recent_memories(days=7)
    assert [m.uuid for m in recent] == [second, first]

    bugs = await service.recent_memories(days=7, memory_type=MemoryType.BUG_FIX)
    assert [m.uuid for m in bugs] == [second]


async def test_recent_memories_fail_open(parts):
    client, service, _ = parts
    client.fail_with = ConnectionError("down")
    assert await service.recent_memories(days=7) == []


async def test_context_builder_queries_memory_when_given_a_service(parts):
    from graphiti_memory.integration.context_builder import ContextBuilder

    _, service, _ = parts
    await service.remember_bug_fix(
        title="Token refresh race",
        bug_type="race condition",
        root_cause="two refreshes share one token",
        solution="serialize refresh with a lock",
    )
    context = await ContextBuilder(service.config, memory=service).build_context("token refresh race", max_tokens=500)
    assert "Token refresh race" in context
