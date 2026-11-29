"""Configuration settings for Graphiti memory system."""

from __future__ import annotations

from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class GraphitiConfig(BaseSettings):
    """Settings for the memory system, read from ``GRAPHITI_*`` environment variables or ``.env``.

    Every field here changes behaviour; there are no placeholders for features that don't exist.
    """

    model_config = SettingsConfigDict(env_prefix="GRAPHITI_", env_file=".env", extra="ignore")

    # Graph database (Neo4j 5)
    database_uri: str = Field(default="bolt://localhost:7687", description="Neo4j Bolt URI")
    database_user: str = Field(default="neo4j", description="Neo4j user")
    database_password: str = Field(default="password", description="Neo4j password (as in docker-compose.yml)")
    database_name: str = Field(default="neo4j", description="Neo4j database (Community edition has only 'neo4j')")

    # LLM used by Graphiti to extract entities and facts from episodes
    llm_provider: Literal["openai", "openai_compatible"] = Field(
        default="openai",
        description="'openai' for api.openai.com; 'openai_compatible' for proxies and gateways that implement "
        "Chat Completions (LiteLLM, vLLM, Ollama, Bedrock proxies)",
    )
    llm_model: str = Field(default="gpt-4o-mini", description="LLM model name")
    llm_temperature: float = Field(default=0.0, ge=0.0, le=2.0, description="LLM temperature")
    llm_api_key: str | None = Field(default=None, description="LLM API key")
    llm_base_url: str | None = Field(default=None, description="LLM API base URL, e.g. http://localhost:3000/v1")

    # Embeddings (and reranking) for search. They default to the LLM key and base URL.
    embedder_model: str = Field(default="text-embedding-3-small", description="Embedding model name")
    embedder_dimension: int = Field(default=1024, ge=64, le=8192, description="Embedding size stored in the graph")
    embedder_api_key: str | None = Field(default=None, description="Embedding API key (default: llm_api_key)")
    embedder_base_url: str | None = Field(default=None, description="Embedding API base URL (default: llm_base_url)")

    # Scoping: memories are partitioned by repository, branch and group
    group_id: str = Field(default="openhands_default", description="Group ID for repository isolation")
    repository_scope: str = Field(default="default", description="Repository identifier for multi-repo isolation")
    branch_scope: str = Field(default="main", description="Branch identifier for isolation")

    # Retrieval
    retrieval_limit: int = Field(default=10, ge=1, le=100, description="Maximum memories to retrieve")
    confidence_threshold: float = Field(
        default=0.7, ge=0.0, le=1.0, description="Minimum confidence score for retrieval"
    )

    # Performance and resilience
    semaphore_limit: int = Field(default=10, ge=1, le=100, description="Concurrent LLM calls Graphiti may make")
    max_retries: int = Field(default=3, ge=0, le=10, description="Attempts for transient database failures")
    retry_delay: float = Field(default=1.0, ge=0.1, description="Base delay between retries in seconds")
    timeout_seconds: float = Field(default=30.0, ge=1.0, description="Timeout per Graphiti operation")

    # Storage policy
    auto_update_similar: bool = Field(
        default=True, description="Update similar memories instead of creating duplicates"
    )
    min_confidence_to_store: float = Field(
        default=0.5, ge=0.0, le=1.0, description="Minimum confidence to store memory"
    )

    # Observability and failure handling
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = Field(default="INFO", description="Logging level")
    enable_metrics: bool = Field(default=True, description="Enable metrics collection")
    fail_silently: bool = Field(default=True, description="Let the agent continue when Graphiti is unavailable")

    @field_validator("group_id")
    @classmethod
    def validate_group_id(cls, v: str) -> str:
        """Validate group ID format."""
        import re

        if not re.match(r"^[a-zA-Z0-9_-]+$", v):
            raise ValueError("group_id must contain only alphanumeric, hyphen, or underscore")
        if len(v) > 64:
            raise ValueError("group_id must be 64 characters or less")
        return v

    def get_scoped_group_id(self) -> str:
        """Get fully scoped group ID including repository and branch."""
        return f"{self.repository_scope}_{self.branch_scope}_{self.group_id}"
