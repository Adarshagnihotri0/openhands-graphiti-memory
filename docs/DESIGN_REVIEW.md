# Design review: November 2026

What the system claimed, what the code did against the real `graphiti-core` 0.32 API, and
what changed.

## 1. Retrieval returned nothing against real Graphiti

`Graphiti.search()` returns `list[EntityEdge]` (facts). The service unpacked each result as
`for node, score in nodes`, which raises `TypeError` on an `EntityEdge`; a blanket `except`
turned that into an empty list. Every search in production returned no memories. The test
suite never noticed because it mocked `search_nodes` to return `(node, score)` tuples, the
shape the code expected rather than the shape Graphiti returns.

**Fix:** search consumes facts as facts. Each fact lists its supporting episodes; episodes
map back to memories through metadata stored at write time. Tests now use a stand-in that
returns real `EntityEdge`/`EpisodicNode` objects, and fail on the old code.

## 2. Metadata could not survive a round trip

Even with the unpacking fixed, results were rebuilt as `ImplementationMemory` with the
configured default repository and no module, service or confidence. Filters by type, module
or service therefore excluded everything, and duplicate detection (which searches by type)
never matched.

**Fix:** each episode carries the memory's metadata as JSON in `source_description`, and
search rebuilds the memory from it.

## 3. Several Graphiti calls did not exist

`get_entity_node`, `get_entity_edge`, `delete_episode` and `clear` are not methods of
`graphiti_core.Graphiti`. Retrieve-by-id and delete always failed (silently). Memory ids were
never linked to episode ids, so even a correct call would not have found the episode.

**Fix:** episodes are named `memory:<uuid>` and found by name; deletion uses
`remove_episode`; updates write a new version and remove the old one.

## 4. Retries could not retry

`with_retry(coro)` received an already-created coroutine. A coroutine can be awaited once,
so a second attempt raises `RuntimeError: cannot reuse already awaited coroutine`. It also
retried only the project's own exception types, which Graphiti never raises, and used
`asyncio.timeout` (Python 3.11+) in a package declaring Python 3.10 support.

**Fix:** retries take a factory and build a fresh call per attempt, retry transient errors
(timeouts, `OSError`, Neo4j `ServiceUnavailable`/`SessionExpired`), and time out with
`asyncio.wait_for`. CI runs on 3.10–3.13. The custom `ConnectionError`/`TimeoutError` classes,
which shadowed Python built-ins, are now `GraphConnectionError`/`GraphTimeoutError`.

## 5. The automatic post-task hook stored nothing

`OpenHandsMemoryIntegration._store_candidate` was `pass` and `_find_similar_memory` always
returned `None`, while `post_task_hook` still reported a `stored_count`. Reinforcing a
duplicate would also have crashed: it called `update_memory(uuid=…, increment_confidence=…)`
on a method that takes a `MemoryUpdate`. A task mentioning both "fix" and "uses" produced two
copies of the same text as different memory types.

**Fix:** the hook builds one typed memory per task, reinforces a near-duplicate or stores a
new one, and counts rejections. A test runs the hook twice and checks one stored memory and
one reinforcement.

## 6. Smaller issues

- `before_task(task, None)` crashed on `None.get`.
- Bug-fix memories ignored the task's repository and were filed under the default scope.
- Graphiti rejects group ids containing `/`, so `owner/repo` or `feature/x` scopes failed.
- Classification matched substrings (`"fix"` in "prefix", `"uses"` in nearly any sentence)
  and checked architecture first, so most lessons became architecture. It now uses
  whole-word cues and the most specific type wins.
- After a failed connection every call retried the full connection; it now backs off 30 s.
- Naive `datetime.utcnow()` timestamps were mixed with timezone-aware ones from Graphiti.
- `pytest` was configured to look in a directory that does not exist.

## 7. Second pass: the MCP server, configuration and packaging

The memory core was correct after the first pass; the ways of running it were not.

- **The MCP server could not talk to a client.** Logging went to stdout, which is the JSON-RPC
  channel of a stdio server, so the first log line corrupted the protocol. Logs now go to
  stderr, and a test starts the real server process and checks that stdout carries only
  JSON-RPC.
- **Tool failures looked like successes.** Errors were returned as ordinary text results, so
  the agent could not tell that a call failed. They are now raised, and the SDK answers with
  `isError: true`. `get_status` no longer blocks for the connection timeout when Neo4j is down.
- **`recent_changes` ran a semantic search for the empty string**, so it could not return the
  memories of the last N days. It now reads episodes by time (`retrieve_episodes`).
- **Embeddings and reranking ignored the configuration.** No embedder or cross-encoder was
  passed to Graphiti, so its defaults read `OPENAI_API_KEY` and called api.openai.com even when
  the LLM was pointed at a proxy, and `GRAPHITI_EMBEDDER_MODEL` had no effect. All three
  clients are now built from the settings, and `openai_compatible` selects the Chat
  Completions client that proxies and gateways implement.
- **Ten settings did nothing** (`embedder_provider`, `fallback_to_cache`, `cache_ttl_seconds`,
  `enable_tracing`, `semantic_weight`, `graph_weight`, `memory_expiration_days`,
  `database_name`, `semaphore_limit`, `embedder_api_key`), and `llm_provider` /
  `database_provider` accepted values (Anthropic, Azure, FalkorDB) that were silently
  replaced by OpenAI and Neo4j. Unused settings are gone; `database_name`, `semaphore_limit`
  and the embedder settings are wired to Graphiti; providers accept only what is implemented.
- **Importing the package needed an undeclared dependency.** `config/__init__` imported a port
  detector that used `requests`, which only arrived transitively. The detector belonged to one
  example and moved there (now `httpx`). The dependency `graphiti-core[neo4j]>=0.29.1` named
  an extra that does not exist and allowed versions without the APIs the client uses; it is
  now `graphiti-core>=0.32,<1`.
- **The Docker image could not build** (it copied `graphiti_memory/` and an `architecture.svg`
  that do not exist, and installed before copying the source), and the compose file ran the
  stdio server as a daemon behind an HTTP health check it could never pass. The image now
  builds the package and runs `graphiti-memory-mcp` for a client to start with `docker run
  -i`; compose runs Neo4j only. CI builds the image and lists the tools through it.
- **The context builder never queried memory.** Without pre-fetched results it returned empty
  context ("Code Index MCP is hypothetical"). It now searches the memory service it is given,
  and merges a code index only when one is passed in. Injected lines now carry each memory's
  type and title instead of the first 100 characters of its content.
- **Smaller:** a `graphiti-memory-mcp` command; the server reports its own version, not the MCP
  SDK's; a `py.typed` marker so the strict types reach users; a clear error when no LLM key is
  set; an example and a "milestone 0" mock that imported modules that do not exist are removed.

## What remains

Extraction and retrieval quality are not measured on a labelled set, no code-index integration
ships with the context builder, only Neo4j is supported, and classification is heuristic.
