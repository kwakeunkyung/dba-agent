"""로컬 stdio MCP 서버 레지스트리.

AgentCore Runtime 컨테이너 안에서 직접 spawn 할 10개 MCP 서버의 실행 정보를 정의한다.
기존 mcp_tools/<tool>/{handler.py,handler.mjs} 의 준비 로직(Secrets Manager 에서
DB 자격증명 fetch → connection string/env 구성)을 그대로 이식했다.

- 외부 MCP 서버(community/awslabs)는 컨테이너에 설치된 실행파일/모듈을 직접 spawn.
- PoC 도구는 dbaops_agent.tools.poc_servers.<name> FastMCP 모듈을 spawn.
- AWS 를 호출하는 서버는 부모(에이전트) 프로세스 env 를 그대로 물려받아 컨테이너
  IAM 롤 자격증명(AWS_CONTAINER_CREDENTIALS_*)을 사용한다.

서버 이름(prefix)은 기존 Gateway target 이름과 동일하게 유지한다 — 도구 이름이
`<server>___<tool>` 형태가 되어 mcp_auto / mcp_tools 의 네임스페이스 규약과 호환된다.

각 서버는 enabled() 가 True 인 경우에만 기동된다. 외부 자원(PG/MySQL/Prometheus)이
없는 고객은 해당 env 를 비워두면 그 서버를 건너뛴다.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from dataclasses import dataclass
from typing import Callable

import boto3
from mcp import StdioServerParameters

logger = logging.getLogger(__name__)


def _full_env(overrides: dict | None = None) -> dict:
    """부모 프로세스 env 전체 + override. AWS 자격증명/리전이 자식에 전파되도록 한다."""
    env = dict(os.environ)
    if overrides:
        env.update({k: v for k, v in overrides.items() if v is not None})
    env.setdefault("HOME", "/tmp")
    env.setdefault("AWS_REGION", os.environ.get("AWS_REGION") or os.environ.get("BEDROCK_REGION", "ap-northeast-2"))
    env.setdefault("FASTMCP_LOG_LEVEL", os.environ.get("FASTMCP_LOG_LEVEL", "INFO"))
    return env


def _secret(secret_arn: str) -> dict:
    sm = boto3.client("secretsmanager")
    return json.loads(sm.get_secret_value(SecretId=secret_arn)["SecretString"])


# ───────────────────────── 외부 MCP 서버 ─────────────────────────


def _pg_params() -> StdioServerParameters:
    """crystaldba/postgres-mcp (restricted RO). PG_SECRET_ARN 에서 user/password fetch."""
    secret_arn = os.environ["PG_SECRET_ARN"]
    host = os.environ["PG_HOST"]
    dbname = os.environ.get("PG_DBNAME", "dbaops")
    port = os.environ.get("PG_PORT", "5432")
    creds = _secret(secret_arn)
    url = (
        f"postgresql://{creds['username']}:{creds['password']}"
        f"@{host}:{port}/{dbname}?sslmode=require"
    )
    return StdioServerParameters(
        command="postgres-mcp",
        args=["--access-mode", "restricted", "--transport", "stdio", url],
        env=_full_env(),
    )


def _mysql_params() -> StdioServerParameters:
    """benborla/mcp-server-mysql (RO default). MYSQL_SECRET_ARN 에서 creds fetch."""
    creds = _secret(os.environ["MYSQL_SECRET_ARN"])
    entry = os.environ.get(
        "MYSQL_MCP_ENTRY",
        "/opt/mysql-mcp/node_modules/@benborla29/mcp-server-mysql/dist/index.js",
    )
    env = _full_env({
        "MYSQL_HOST": os.environ.get("MYSQL_HOST"),
        "MYSQL_PORT": os.environ.get("MYSQL_PORT", "3306"),
        "MYSQL_USER": creds.get("username", "dbaops_admin"),
        "MYSQL_PASS": creds.get("password"),
        "MYSQL_DB":   os.environ.get("MYSQL_DB", "dbaops"),
        "ALLOW_INSERT_OPERATION": "false",
        "ALLOW_UPDATE_OPERATION": "false",
        "ALLOW_DELETE_OPERATION": "false",
    })
    return StdioServerParameters(command="node", args=[entry], env=env)


def _prometheus_params() -> StdioServerParameters:
    """pab1it0/prometheus-mcp-server. self-hosted Prometheus HTTP API 직접 쿼리."""
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "prometheus_mcp_server.main"],
        env=_full_env({
            "PROMETHEUS_URL": os.environ.get("PROMETHEUS_URL", ""),
            "PROMETHEUS_MCP_SERVER_TRANSPORT": "stdio",
        }),
    )


def _py_module_params(module: str, overrides: dict | None = None) -> StdioServerParameters:
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", module],
        env=_full_env(overrides),
    )


# ───────────────────────── 레지스트리 ─────────────────────────


@dataclass
class ServerSpec:
    name: str                                   # Gateway target 과 동일한 prefix
    build: Callable[[], StdioServerParameters]  # spawn 직전 실행 (secret 신선도)
    enabled: Callable[[], bool]


def _has(*keys: str) -> bool:
    return all(os.environ.get(k) for k in keys)


SERVERS: list[ServerSpec] = [
    # 외부 MCP 서버 (community)
    ServerSpec("community-postgres", _pg_params, lambda: _has("PG_HOST", "PG_SECRET_ARN")),
    ServerSpec("community-mysql", _mysql_params, lambda: _has("MYSQL_HOST", "MYSQL_SECRET_ARN")),
    ServerSpec("community-prometheus", _prometheus_params, lambda: _has("PROMETHEUS_URL")),
    # 외부 MCP 서버 (awslabs) — 컨테이너 롤 자격증명 사용, 항상 활성
    ServerSpec("awslabs-cloudwatch",
               lambda: _py_module_params("awslabs.cloudwatch_mcp_server.server"),
               lambda: True),
    ServerSpec("awslabs-aws-doc",
               lambda: _py_module_params("awslabs.aws_documentation_mcp_server.server"),
               lambda: True),
    ServerSpec("awslabs-aws-api",
               lambda: _py_module_params("awslabs.aws_api_mcp_server.server",
                                         {"READ_OPERATIONS_ONLY": "true"}),
               lambda: True),
    # PoC FastMCP 서버 — 항상 활성
    ServerSpec("rds-pi",
               lambda: _py_module_params("dbaops_agent.tools.poc_servers.rds_pi"),
               lambda: True),
    ServerSpec("msk-metrics",
               lambda: _py_module_params("dbaops_agent.tools.poc_servers.msk_metrics"),
               lambda: True),
    ServerSpec("s3-log-fetch",
               lambda: _py_module_params("dbaops_agent.tools.poc_servers.s3_log_fetch"),
               lambda: True),
    ServerSpec("aws-api",
               lambda: _py_module_params("dbaops_agent.tools.poc_servers.aws_api"),
               lambda: True),
]


def enabled_servers() -> list[ServerSpec]:
    """현재 env 기준으로 기동 가능한 서버만 반환."""
    out: list[ServerSpec] = []
    for s in SERVERS:
        try:
            if s.enabled():
                out.append(s)
            else:
                logger.info("MCP server %s disabled (required env missing) — skipping", s.name)
        except Exception as e:  # noqa: BLE001
            logger.warning("MCP server %s enabled-check failed: %s — skipping", s.name, e)
    return out
