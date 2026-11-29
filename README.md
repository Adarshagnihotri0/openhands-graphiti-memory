# OpenHands Graphiti Memory

**Long-term project memory for OpenHands agents, on a temporal knowledge graph.** After a task, the agent's lesson (a bug's root cause, a design decision, a convention) is stored as a [Graphiti](https://github.com/getzep/graphiti) episode. Before the next task, the facts Graphiti extracted are searched and the memories they came from are injected into the agent's context. It runs as OpenHands hooks or as an MCP server any MCP client can use.

```
 OpenHands task ends                                   OpenHands task starts
        │ task + result                                        │ task description
        ▼                                                      ▼
  classify (bug fix / decision / convention / ...)      search Graphiti facts (hybrid: BM25 + vectors + graph)
        │                                                      │ drop facts Graphiti has invalidated
  near-duplicate? ── yes ─► reinforce existing memory          │ fact → source episodes → memories
        │ no                                                   │ filter by type, scope, confidence
        ▼                                                      ▼
  episode "memory:<uuid>"  ──►  Graphiti extracts       "=== Relevant Project Memory ===" injected into the prompt
  body: the lesson               entities + facts
  metadata: type, scope,         (Neo4j)
  confidence (JSON)
```

## Why Graphiti

Vector-only memory finds similar text but can't say that *AuthService depends on TokenService*, or that a fact stopped being true last week. Graphiti extracts entities and relationships from each episode and keeps them **bi-temporal**: when a later episode contradicts a fact, the old fact is invalidated rather than deleted. This project uses that directly: invalidated facts are never recalled, so the agent isn't fed decisions that were later reversed.

## How it works

- **One memory = one episode.** The episode is named `memory:<uuid>`; its body is the human-readable lesson Graphiti extracts from; its `source_description` carries the memory's metadata as JSON (type, repository, branch, module, service, confidence, tags). Search results are Graphiti *facts*, and each fact lists the episodes that support it, so every hit maps back to a typed memory with its scope and confidence intact.
- **Scoped per repository and branch.** Each repository/branch pair is its own Graphiti `group_id`. Names like `owner/repo` or `feature/x` are made safe for Graphiti's group-id rules (`acme/api` → `acme-api`).
- **Updates are versions.** Graphiti is append-only, so an update writes a new episode for the same memory and then removes the old one. Facts only the old version supported disappear with it.
- **Deduplication.** A new lesson that closely matches an existing memory of the same type reinforces it (confidence +0.05, merged content) instead of adding a near-copy.
- **Fails open.** Every Graphiti call has a timeout and retries transient failures (connection resets, Neo4j `ServiceUnavailable`) with backoff. After a failed connection it waits 30 s before trying again, instead of paying the connection timeout on every call. Search returns nothing when the graph is down, so the agent runs without memory rather than failing.

## Design decisions

| Decision | Why | Trade-off |
|---|---|---|
| Delegate extraction to Graphiti | Entity resolution and temporal invalidation are the hard part; Graphiti does them | Extraction quality depends on the LLM Graphiti is configured with |
| Metadata in the episode, not a second database | Nothing to keep in sync; deleting the episode deletes everything | Metadata filters run after search, so the service over-fetches (3× the limit) |
| Rank-based relevance | Graphiti returns ranked facts without scores; inventing scores would be false precision | Scores mean "position in Graphiti's ranking", lightly weighted by memory importance |
| Heuristic classification (whole-word cues) | Deterministic and free; Graphiti already spends an LLM call per episode | Misses lessons phrased without cue words; those are stored as `implementation` |

The review that led to this design, including what was broken before, is in [docs/DESIGN_REVIEW.md](docs/DESIGN_REVIEW.md).

## Run it

Requires Python 3.10+, Neo4j 5 and an LLM endpoint for Graphiti (OpenAI, or anything that speaks Chat Completions).

```bash
docker compose up -d neo4j                 # Neo4j 5 on bolt://localhost:7687
cp .env.example .env                       # database, LLM and scope settings
pip install -e ".[dev]"
graphiti-memory-mcp                        # MCP server over stdio (logs go to stderr)
```

Register it with an MCP client, for example in an `mcpServers` config:

```json
{ "graphiti-memory": { "command": "graphiti-memory-mcp", "env": { "GRAPHITI_LLM_API_KEY": "…", "GRAPHITI_REPOSITORY_SCOPE": "acme/api" } } }
```

or as a container, which the client starts with stdin attached:

```json
{ "graphiti-memory": { "command": "docker", "args": ["run", "-i", "--rm", "--network", "host", "--env-file", "/path/to/.env", "graphiti-memory"] } }
```

**Settings** (`GRAPHITI_*` variables or `.env`):

| Setting | Default | |
|---|---|---|
| `DATABASE_URI`, `DATABASE_USER`, `DATABASE_PASSWORD`, `DATABASE_NAME` | `bolt://localhost:7687`, `neo4j`, `password`, `neo4j` | Neo4j; the password matches `docker-compose.yml` |
| `LLM_PROVIDER` | `openai` | `openai_compatible` for proxies and gateways (LiteLLM, vLLM, Ollama, a Bedrock proxy) |
| `LLM_MODEL`, `LLM_API_KEY`, `LLM_BASE_URL` | `gpt-4o-mini` | the LLM Graphiti uses to extract entities and facts |
| `EMBEDDER_MODEL`, `EMBEDDER_DIMENSION` | `text-embedding-3-small`, `1024` | embeddings and reranking use the LLM key and base URL unless `EMBEDDER_API_KEY` / `EMBEDDER_BASE_URL` are set |
| `REPOSITORY_SCOPE`, `BRANCH_SCOPE`, `GROUP_ID` | `default`, `main`, `openhands_default` | which partition of the graph memories go to |
| `RETRIEVAL_LIMIT`, `CONFIDENCE_THRESHOLD`, `MIN_CONFIDENCE_TO_STORE` | `10`, `0.7`, `0.5` | |
| `TIMEOUT_SECONDS`, `MAX_RETRIES`, `RETRY_DELAY`, `SEMAPHORE_LIMIT` | `30`, `3`, `1.0`, `10` | per-call timeout, retries for transient database errors, concurrent LLM calls |

**MCP tools:** `remember_architecture`, `remember_decision`, `remember_bug_fix`, `remember_convention`, `remember_relationship`, `search_memory`, `update_memory`, `delete_memory`, `recent_changes`, `get_status`.

**OpenHands hooks:**

```python
from graphiti_memory.config.settings import GraphitiConfig
from graphiti_memory.integration.openhands_hooks import OpenHandsMemoryIntegration, TaskContext

memory = OpenHandsMemoryIntegration(GraphitiConfig())
await memory.initialize()

ctx = TaskContext(task="Fix token refresh race", repository="acme/api", branch="main")
before = await memory.pre_task_hook(ctx.task, ctx)  # before.memory_context → prepend to the agent prompt
# ... agent works ...
after = await memory.post_task_hook(ctx.task, result_text, ctx)  # stored / updated / rejected counts
```

## Tests

```bash
ruff check . && ruff format --check .
mypy src examples               # strict
pytest -q                       # 48 tests
```

The service tests run against an in-memory stand-in for Graphiti that returns **real `graphiti-core` types** (`EntityEdge`, `EpisodicNode`), covering fact→memory mapping, metadata filters, repository isolation, invalidated facts, update versioning, deletion, fail-open search, retry and timeouts. The MCP tests drive the server through the SDK's request handlers and also start the real stdio process, checking that stdout carries nothing but JSON-RPC. CI runs all of it on Python 3.10–3.13 and builds the Docker image.

## Layout

```
src/graphiti_memory/
  client/        Graphiti adapter: retries, timeouts, safe group ids, reconnect backoff
  service/       memory service (store, search, update, delete, dedupe) and scorer
  integration/   OpenHands pre/post-task hooks and context builder
  mcp/           MCP server exposing the memory tools
  pipeline.py    before/after-task pipeline and lesson classification
  models.py      typed memories (architecture, decision, bug fix, convention, ...)
  tests/         unit and service tests, Graphiti stand-in
examples/        quickstart, and a smoke test with every model call going through a Bedrock proxy
docs/            architecture diagrams, redesign notes, design review
```

## Limitations

- Not yet measured: extraction quality and retrieval precision on a labelled set.
- The context builder can merge a code index (`code_search=`), but no code-index integration ships with it.
- Only Neo4j is supported as the graph database.
- Classification is cue-word based, so the memory type can be wrong for unusually phrased lessons. The content is stored either way.
