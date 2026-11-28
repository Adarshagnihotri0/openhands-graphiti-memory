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

## What remains

Extraction and retrieval quality are not measured on a labelled set, the context builder's
code-index source is a placeholder, and classification is heuristic.
