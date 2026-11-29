#!/usr/bin/env python
"""Store and recall a memory with every model call going through an OpenAI-compatible proxy.

Graphiti needs an LLM (to extract facts), an embedder and a reranker. Here all three go through
a local Bedrock proxy such as https://github.com/Adarshagnihotri0/bedrock-evidence-gateway:

    BEDROCK_PROXY_URL=http://localhost:3000 \\
    GRAPHITI_LLM_MODEL=zai.glm-5 GRAPHITI_EMBEDDER_MODEL=amazon.titan-embed-text-v2 \\
    python examples/bedrock_proxy_smoke.py

Without BEDROCK_PROXY_URL it probes ports 3000 and 2999 for a /health endpoint.
Exit code 0 means the memory was stored and found again.
"""

from __future__ import annotations

import asyncio
import os
import sys
from datetime import datetime, timezone

import httpx

from graphiti_memory.client.graphiti_client import GraphitiClient
from graphiti_memory.config.settings import GraphitiConfig
from graphiti_memory.integration.context_builder import ContextBuilder
from graphiti_memory.models import ArchitectureMemory, MemoryQuery
from graphiti_memory.service.memory_scorer import MemoryScorer
from graphiti_memory.service.memory_service import MemoryService
from graphiti_memory.utils.logging import MemoryLogger


def find_proxy() -> str | None:
    """BEDROCK_PROXY_URL, or the first local port answering /health."""
    if url := os.getenv("BEDROCK_PROXY_URL"):
        return url.rstrip("/")
    for port in (3000, 2999):
        try:
            if httpx.get(f"http://localhost:{port}/health", timeout=2).status_code == 200:
                return f"http://localhost:{port}"
        except httpx.HTTPError:
            continue
    return None


async def main() -> int:
    proxy = find_proxy()
    if proxy is None:
        print("No proxy found: set BEDROCK_PROXY_URL or start one on port 3000 or 2999.")
        return 2

    config = GraphitiConfig(
        llm_provider="openai_compatible",
        llm_base_url=f"{proxy}/v1",
        llm_api_key=os.getenv("PROXY_API_KEY") or None,
        repository_scope="bedrock_smoke",
        group_id=f"smoke_{int(datetime.now(timezone.utc).timestamp())}",
    )
    print(f"proxy {proxy} · llm {config.llm_model} · embeddings {config.embedder_model}")

    logger = MemoryLogger(config)
    client = GraphitiClient(config, logger)
    service = MemoryService(config, client, MemoryScorer(config, logger), logger)
    try:
        await client.initialize()
        memory_id = await service.store_memory(
            ArchitectureMemory(
                title="LLM access goes through the Bedrock proxy",
                content="All model calls use the Bedrock proxy's OpenAI-compatible API, including embeddings.",
                component_type="integration",
                dependencies=["graphiti-core", "bedrock-proxy"],
                confidence=0.9,
            )
        )
        print(f"stored {memory_id}")

        results = await service.search_memories(MemoryQuery(query_text="How do we reach the LLM?", limit=5))
        found = any(r.memory.uuid == memory_id for r in results)
        print(f"search: {len(results)} result(s), stored memory {'found' if found else 'NOT found'}")

        context = await ContextBuilder(config, memory=service).build_context("How do we reach the LLM?", max_tokens=400)
        print(context)
        return 0 if found else 1
    finally:
        await client.close()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
