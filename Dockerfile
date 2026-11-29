# MCP server for Graphiti memory. It speaks MCP over stdio, so an MCP client starts it:
#   docker build -t graphiti-memory .
#   docker run -i --rm --env-file .env --network host graphiti-memory
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install . && useradd --create-home --uid 1000 app

USER app
ENTRYPOINT ["graphiti-memory-mcp"]
