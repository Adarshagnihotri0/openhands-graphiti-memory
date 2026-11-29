"""Core memory service for Graphiti integration."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

from graphiti_memory.client.graphiti_client import GraphitiClient, safe_group_id
from graphiti_memory.config.settings import GraphitiConfig
from graphiti_memory.exceptions import (
    MemoryNotFoundError,
    MemoryStorageError,
)
from graphiti_memory.models import (
    ArchitectureMemory,
    BugFixMemory,
    ConventionMemory,
    DecisionMemory,
    MemoryBase,
    MemoryQuery,
    MemoryType,
    MemoryUpdate,
    RelationshipMemory,
    SearchResult,
)
from graphiti_memory.service.memory_scorer import MemoryScorer
from graphiti_memory.utils.logging import MemoryLogger


class MemoryService:
    """
    Core service for managing durable project memory.

    Responsibilities:
    - Store and retrieve memories
    - Intelligent deduplication
    - Scoped memory by repository/branch/service/module
    - Automatic memory lifecycle management
    """

    def __init__(
        self,
        config: GraphitiConfig,
        client: GraphitiClient,
        scorer: MemoryScorer,
        logger: MemoryLogger,
    ) -> None:
        self.config = config
        self.client = client
        self.scorer = scorer
        self.logger = logger

    # ── Storage model ─────────────────────────────────────────────────────────
    #
    # Each memory is one Graphiti episode:
    #   name               "memory:<uuid>"  (lookup key; several versions may exist)
    #   content            memory.to_episode_content(), from which Graphiti extracts facts
    #   source_description JSON of every memory field except content
    # Search returns Graphiti facts (EntityEdge); each fact lists the episodes it came from,
    # which map back to memories with their type, scope and confidence intact.

    @staticmethod
    def episode_name(uuid: UUID) -> str:
        return f"memory:{uuid}"

    def _group_id(self, repository: str, branch: str) -> str:
        return safe_group_id(repository, branch, self.config.group_id)

    def _group_ids(self, query: MemoryQuery) -> list[str]:
        repositories = query.repositories or [self.config.repository_scope]
        return [self._group_id(repo, self.config.branch_scope) for repo in repositories]

    @staticmethod
    def _memory_from_episode(episode: Any) -> MemoryBase | None:
        """Rebuild a memory from an episode written by store_memory; None for foreign episodes."""
        if not str(episode.name).startswith("memory:"):
            return None
        try:
            fields = json.loads(episode.source_description)
            return MemoryBase.model_validate({**fields, "content": fields.get("content_text", "")})
        except (ValueError, TypeError):
            return None

    async def store_memory(self, memory: MemoryBase, check_duplicates: bool = True) -> UUID:
        """Store a memory. A near-duplicate of an existing memory updates it instead."""
        with self.logger.log_operation("store", memory.uuid, {"type": memory.memory_type}):
            if check_duplicates and self.config.auto_update_similar:
                similar = await self.find_similar_memory(memory)
                if similar:
                    return await self._update_existing_memory(similar, memory, similarity_score=similar[1])

            metadata = memory.model_dump(mode="json", exclude={"content"})
            metadata["content_text"] = memory.content
            try:
                await self.client.add_episode(
                    name=self.episode_name(memory.uuid),
                    episode_body=memory.to_episode_content(),
                    source_description=json.dumps(metadata, sort_keys=True),
                    group_id=self._group_id(memory.repository, memory.branch),
                    reference_time=memory.updated_at or memory.created_at,
                )
            except Exception as error:
                self.logger.log_graphiti_failure(error, "store_memory")
                if not self.config.fail_silently:
                    raise MemoryStorageError(
                        f"Failed to store memory: {error}", {"memory_uuid": str(memory.uuid)}
                    ) from error
                return memory.uuid

            self.logger.log_memory_created(memory.uuid, memory.memory_type.value, memory.title, memory.confidence)
            return memory.uuid

    async def retrieve_memory(self, uuid: UUID) -> MemoryBase | None:
        """Latest stored version of a memory, or None."""
        with self.logger.log_operation("retrieve", uuid):
            try:
                episodes = await self.client.find_episodes_by_name(self.episode_name(uuid))
            except Exception as error:
                self.logger.log_graphiti_failure(error, "retrieve_memory")
                return None
            versions = [m for m in (self._memory_from_episode(e) for e in episodes) if m is not None]
            if not versions:
                return None
            latest = max(versions, key=lambda m: m.updated_at or m.created_at)
            self.logger.log_memory_retrieved(uuid, latest.confidence, latest.title, "episode_lookup")
            return latest

    async def search_memories(self, query: MemoryQuery) -> list[SearchResult]:
        """Search Graphiti facts and return the memories they came from, most relevant first.

        Facts Graphiti has invalidated (superseded by later episodes) are skipped. Each
        memory appears once, with the facts that matched it in ``matched_entities``.
        Failures return [] so a memory outage never breaks the agent.
        """
        with self.logger.log_operation("search", metadata={"query": query.query_text[:50]}):
            started = datetime.now(timezone.utc)
            try:
                edges = await self.client.search_edges(
                    query=query.query_text, group_ids=self._group_ids(query), limit=query.limit * 3
                )
                current = [edge for edge in edges if edge.invalid_at is None and edge.expired_at is None]
                episode_uuids = list(dict.fromkeys(uuid for edge in current for uuid in edge.episodes))
                episodes = {e.uuid: e for e in await self.client.get_episodes(episode_uuids)}
            except Exception as error:
                self.logger.log_graphiti_failure(error, "search_memories")
                return []

            grouped: dict[UUID, tuple[MemoryBase, int, list[str]]] = {}
            for rank, edge in enumerate(current):
                for episode_uuid in edge.episodes:
                    episode = episodes.get(episode_uuid)
                    memory = self._memory_from_episode(episode) if episode else None
                    if memory is None or not self._matches_filters(memory, query):
                        continue
                    best = grouped.get(memory.uuid)
                    if best is None:
                        grouped[memory.uuid] = (memory, rank, [edge.fact])
                    else:
                        # Keep the newest version of the memory; record every matching fact.
                        newer = (
                            memory
                            if (memory.updated_at or memory.created_at) > (best[0].updated_at or best[0].created_at)
                            else best[0]
                        )
                        facts = best[2] if edge.fact in best[2] else [*best[2], edge.fact]
                        grouped[memory.uuid] = (newer, min(best[1], rank), facts)

            ranked = sorted(grouped.values(), key=lambda item: (item[1], str(item[0].uuid)))[: query.limit]
            results = [
                SearchResult(
                    memory=memory,
                    score=self._relevance(rank, memory),
                    matched_entities=facts,
                    retrieval_method="graphiti_hybrid_search",
                )
                for memory, rank, facts in ranked
            ]
            latency_ms = (datetime.now(timezone.utc) - started).total_seconds() * 1000
            self.logger.log_search_query(query.query_text, len(results), latency_ms)
            return results

    async def recent_memories(
        self, days: int, memory_type: MemoryType | None = None, limit: int = 20
    ) -> list[MemoryBase]:
        """Memories stored in the last ``days`` days, newest first. Failures return []."""
        query = MemoryQuery(query_text="", time_range_days=days, memory_types=[memory_type] if memory_type else None)
        try:
            # Over-fetch: other episodes in the group and older versions are filtered out below.
            episodes = await self.client.recent_episodes(self._group_ids(query), last_n=limit * 5)
        except Exception as error:
            self.logger.log_graphiti_failure(error, "recent_memories")
            return []
        seen: set[UUID] = set()
        memories: list[MemoryBase] = []
        for episode in episodes:
            memory = self._memory_from_episode(episode)
            if memory is None or memory.uuid in seen or not self._matches_filters(memory, query):
                continue
            seen.add(memory.uuid)
            memories.append(memory)
        return memories[:limit]

    async def update_memory(self, update: MemoryUpdate) -> MemoryBase | None:
        """Write a new version of a memory; older versions are removed once it is stored."""
        with self.logger.log_operation("update", update.uuid):
            existing = await self.retrieve_memory(update.uuid)
            if not existing:
                raise MemoryNotFoundError(str(update.uuid))
            old_episodes = await self.client.find_episodes_by_name(self.episode_name(update.uuid))

            changes: dict[str, Any] = {"updated_at": datetime.now(timezone.utc)}
            if update.title is not None:
                changes["title"] = update.title
            if update.content is not None:
                changes["content"] = update.content
            if update.confidence is not None:
                changes["confidence"] = update.confidence
            elif update.increment_confidence:
                changes["confidence"] = min(existing.confidence + 0.05, 1.0)
            if update.tags is not None:
                changes["tags"] = update.tags
            if update.metadata is not None:
                changes["metadata"] = {**existing.metadata, **update.metadata}
            updated = existing.model_copy(update=changes)

            await self.store_memory(updated, check_duplicates=False)
            for episode in old_episodes:
                await self.client.remove_episode(episode.uuid)

            self.logger.log_memory_updated(
                update.uuid,
                [f for f in ["title", "content", "confidence", "tags", "metadata"] if getattr(update, f) is not None],
            )
            return updated

    async def delete_memory(self, uuid: UUID) -> bool:
        """Remove every stored version of a memory. Graphiti drops facts no other episode supports."""
        with self.logger.log_operation("delete", uuid):
            try:
                episodes = await self.client.find_episodes_by_name(self.episode_name(uuid))
                for episode in episodes:
                    await self.client.remove_episode(episode.uuid)
                return bool(episodes)
            except Exception as error:
                self.logger.log_graphiti_failure(error, "delete_memory")
                return False

    async def get_related_memories(
        self,
        uuid: UUID,
        max_depth: int = 2,
        limit: int = 10,
    ) -> list[tuple[MemoryBase, list[str]]]:
        """Memories that share extracted facts with this one (one hop through Graphiti)."""
        memory = await self.retrieve_memory(uuid)
        if memory is None:
            return []
        results = await self.search_memories(
            MemoryQuery(
                query_text=f"{memory.title} {memory.content}", repositories=[memory.repository], limit=limit + 1
            )
        )
        return [(r.memory, r.matched_entities) for r in results if r.memory.uuid != uuid][:limit]

    # Convenience methods for specific memory types

    async def remember_architecture(
        self,
        title: str,
        content: str,
        component_type: str,
        dependencies: list[str] | None = None,
        interfaces: list[str] | None = None,
        responsibilities: list[str] | None = None,
        repository: str | None = None,
        module: str | None = None,
        service: str | None = None,
    ) -> UUID:
        """Store architecture knowledge."""
        memory = ArchitectureMemory(
            title=title,
            content=content,
            component_type=component_type,
            dependencies=dependencies or [],
            interfaces=interfaces or [],
            responsibilities=responsibilities or [],
            repository=repository or self.config.repository_scope,
            module=module,
            service=service,
        )
        return await self.store_memory(memory)

    async def remember_decision(
        self,
        title: str,
        decision_type: str,
        rationale: str,
        content: str,
        alternatives_considered: list[str] | None = None,
        trade_offs: str | None = None,
        repository: str | None = None,
    ) -> UUID:
        """Store design decision."""
        memory = DecisionMemory(
            title=title,
            content=content,
            decision_type=decision_type,
            rationale=rationale,
            alternatives_considered=alternatives_considered or [],
            trade_offs=trade_offs,
            repository=repository or self.config.repository_scope,
        )
        return await self.store_memory(memory)

    async def remember_bug_fix(
        self,
        title: str,
        bug_type: str,
        root_cause: str,
        solution: str,
        symptoms: list[str] | None = None,
        prevention: str | None = None,
        module: str | None = None,
        repository: str | None = None,
    ) -> UUID:
        """Store bug fix discovery."""
        memory = BugFixMemory(
            title=title,
            content=f"Bug: {root_cause}\nSolution: {solution}",
            bug_type=bug_type,
            root_cause=root_cause,
            solution=solution,
            symptoms=symptoms or [],
            prevention=prevention,
            module=module,
            repository=repository or self.config.repository_scope,
        )
        return await self.store_memory(memory)

    async def remember_convention(
        self,
        title: str,
        convention_type: str,
        rule: str,
        rationale: str,
        examples: list[str] | None = None,
        anti_patterns: list[str] | None = None,
        repository: str | None = None,
    ) -> UUID:
        """Store coding convention."""
        memory = ConventionMemory(
            title=title,
            content=rule,
            convention_type=convention_type,
            rule=rule,
            rationale=rationale,
            examples=examples or [],
            anti_patterns=anti_patterns or [],
            repository=repository or self.config.repository_scope,
        )
        return await self.store_memory(memory)

    async def remember_relationship(
        self,
        title: str,
        source_entity: str,
        target_entity: str,
        relation_type: str,
        properties: dict[str, Any] | None = None,
        module: str | None = None,
    ) -> UUID:
        """Store entity relationship."""
        from graphiti_memory.models import RelationType

        memory = RelationshipMemory(
            title=title,
            content=f"{source_entity} {relation_type} {target_entity}",
            source_entity=source_entity,
            target_entity=target_entity,
            relation_type=RelationType(relation_type),
            properties=properties or {},
            module=module,
            repository=self.config.repository_scope,
        )
        return await self.store_memory(memory)

    # Private helper methods

    async def find_similar_memory(self, memory: MemoryBase) -> tuple[MemoryBase, float] | None:
        """An existing memory of the same type that is nearly the same text, if any."""
        results = await self.search_memories(
            MemoryQuery(
                query_text=f"{memory.title} {memory.content}",
                repositories=[memory.repository],
                memory_types=[memory.memory_type],
                limit=5,
            )
        )
        for result in results:
            similarity = self.scorer.calculate_similarity(memory, result.memory)
            if similarity >= 0.75:
                return (result.memory, similarity)
        return None

    async def _update_existing_memory(
        self,
        existing: tuple[MemoryBase, float],
        new_memory: MemoryBase,
        similarity_score: float,
    ) -> UUID:
        existing_memory = existing[0]
        update = MemoryUpdate(
            uuid=existing_memory.uuid,
            content=self._merge_content(existing_memory.content, new_memory.content),
            tags=sorted(set(existing_memory.tags + new_memory.tags)),
            increment_confidence=True,
        )
        updated = await self.update_memory(update)
        return updated.uuid if updated else existing_memory.uuid

    @staticmethod
    def _merge_content(existing: str, new: str) -> str:
        return existing if new in existing else f"{existing}\n\n[Updated]\n{new}"

    @staticmethod
    def _matches_filters(memory: MemoryBase, query: MemoryQuery) -> bool:
        if query.memory_types and memory.memory_type not in query.memory_types:
            return False
        if query.repositories and memory.repository not in query.repositories:
            return False
        if query.modules and memory.module not in query.modules:
            return False
        if query.services and memory.service not in query.services:
            return False
        if query.tags and not set(query.tags) & set(memory.tags):
            return False
        if memory.confidence < query.min_confidence:
            return False
        if query.time_range_days:
            created = memory.created_at if memory.created_at.tzinfo else memory.created_at.replace(tzinfo=timezone.utc)
            if created < datetime.now(timezone.utc) - timedelta(days=query.time_range_days):
                return False
        return True

    def _relevance(self, rank: int, memory: MemoryBase) -> float:
        """Graphiti returns ranked facts without scores: 1.0 for the best, decaying by rank,
        weighted lightly by how important the scorer considers the memory."""
        rank_score = 1.0 / (1.0 + rank)
        return round(min(1.0, 0.8 * rank_score + 0.2 * self.scorer.calculate_memory_importance(memory)), 4)
