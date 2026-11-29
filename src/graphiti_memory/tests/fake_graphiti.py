"""In-memory stand-in for a Graphiti-backed client, returning real graphiti-core types.

"Extraction" turns each sentence of an episode into one fact (``EntityEdge``) supported by
that episode; search ranks facts by word overlap. That is enough to exercise everything
the service does with Graphiti results: fact→episode mapping, invalidation, scoping,
versioning and deletion.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from graphiti_core.edges import EntityEdge
from graphiti_core.nodes import EpisodeType, EpisodicNode

from graphiti_memory.client.graphiti_client import GraphitiClient

_WORD = re.compile(r"[a-z0-9]+")


def _words(text: str) -> set[str]:
    return set(_WORD.findall(text.lower()))


class FakeGraphitiClient(GraphitiClient):
    def __init__(self, config: Any, logger: Any) -> None:
        super().__init__(config, logger)
        self._initialized = True
        self.episodes: dict[str, EpisodicNode] = {}
        self.edges: list[EntityEdge] = []
        self.fail_with: Exception | None = None

    @property
    def is_connected(self) -> bool:
        return True

    def _check(self) -> None:
        if self.fail_with:
            raise self.fail_with

    async def add_episode(
        self,
        name: str,
        episode_body: str,
        source_description: str,
        group_id: str,
        reference_time: datetime | None = None,
    ) -> EpisodicNode:
        self._check()
        now = datetime.now(timezone.utc)
        episode = EpisodicNode(
            uuid=str(uuid4()),
            name=name,
            group_id=group_id,
            source=EpisodeType.text,
            source_description=source_description,
            content=episode_body,
            created_at=now,
            valid_at=reference_time or now,
        )
        self.episodes[episode.uuid] = episode
        for sentence in filter(None, (part.strip() for part in re.split(r"[.\n]+", episode_body))):
            self.edges.append(
                EntityEdge(
                    uuid=str(uuid4()),
                    group_id=group_id,
                    source_node_uuid="s",
                    target_node_uuid="t",
                    created_at=now,
                    name="RELATES_TO",
                    fact=sentence,
                    episodes=[episode.uuid],
                )
            )
        return episode

    async def search_edges(self, query: str, group_ids: list[str], limit: int) -> list[EntityEdge]:
        self._check()
        wanted = _words(query)
        scored = [(len(wanted & _words(e.fact)), e) for e in self.edges if e.group_id in group_ids]
        return [edge for score, edge in sorted(scored, key=lambda item: -item[0]) if score > 0][:limit]

    async def get_episodes(self, uuids: list[str]) -> list[EpisodicNode]:
        self._check()
        return [self.episodes[uuid] for uuid in uuids if uuid in self.episodes]

    async def find_episodes_by_name(self, name: str) -> list[EpisodicNode]:
        self._check()
        found = [e for e in self.episodes.values() if e.name == name]
        return sorted(found, key=lambda e: e.created_at, reverse=True)

    async def recent_episodes(self, group_ids: list[str], last_n: int) -> list[EpisodicNode]:
        self._check()
        found = [e for e in self.episodes.values() if e.group_id in group_ids]
        return sorted(found, key=lambda e: e.valid_at, reverse=True)[:last_n]

    async def remove_episode(self, episode_uuid: str) -> None:
        self._check()
        self.episodes.pop(episode_uuid, None)
        for edge in self.edges:
            edge.episodes = [uuid for uuid in edge.episodes if uuid != episode_uuid]
        self.edges = [edge for edge in self.edges if edge.episodes]
