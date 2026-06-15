# syntax=docker/dockerfile:1.6
# AgentCore Runtime 컨테이너 — ARM64
# 에이전트 + 10개 MCP 서버(stdio)를 한 컨테이너에 함께 설치한다.
# Python MCP 서버(postgres-mcp / prometheus / awslabs 3종)는 pyproject 의존성으로 설치되고,
# MySQL MCP 서버(benborla/mcp-server-mysql, Node)는 npm 으로 /opt/mysql-mcp 에 설치한다.
FROM --platform=linux/arm64 python:3.12-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8080 \
    MYSQL_MCP_ENTRY=/opt/mysql-mcp/node_modules/@benborla29/mcp-server-mysql/dist/index.js

WORKDIR /app

# Node.js (MySQL MCP 서버용) 설치
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl ca-certificates gnupg \
    && curl -fsSL https://deb.nodesource.com/setup_20.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/*

# benborla/mcp-server-mysql (RO) 설치 — mcp_servers._mysql_params 의 MYSQL_MCP_ENTRY 와 일치
RUN mkdir -p /opt/mysql-mcp \
    && cd /opt/mysql-mcp \
    && npm install --omit=dev @benborla29/mcp-server-mysql@^2.0.8

COPY pyproject.toml ./
COPY src ./src

RUN pip install --upgrade pip && pip install .

EXPOSE 8080

# AgentCore Runtime 은 :8080/ping, :8080/invocations 를 호출한다.
CMD ["python", "-m", "dbaops_agent.runtime_entry"]
