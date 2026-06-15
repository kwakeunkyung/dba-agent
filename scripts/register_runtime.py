"""Bedrock AgentCore Runtime 멱등 등록/갱신 (Gateway/Cognito 없음).

MCP 도구는 Runtime 컨테이너 안에서 stdio 로 직접 구동되므로 Gateway / Cognito /
Lambda target 등록이 없다. 이 스크립트는 ECR 이미지로 AgentCore Runtime 만 생성/갱신하고,
컨테이너 안 MCP 서버들이 자기 자원(PG/MySQL/Prometheus/MSK/S3)에 접속하는 데 필요한
환경변수를 주입한다.

전제: terraform apply 가 끝났고 build_agent_image.sh 로 이미지가 push 돼 있다.

수행:
  1. terraform output 에서 runtime_role_arn, ecr_repository_url, mcp_runtime_env 를 읽는다.
  2. Agent runtime 멱등 생성/갱신.

호출:
  ENV=customer python scripts/register_runtime.py
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import boto3
from botocore.exceptions import ClientError

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("register_runtime")

ROOT = Path(__file__).resolve().parents[1]
ENV = os.environ.get("ENV", "customer")
TF_DIR = ROOT / "infra" / "envs" / ENV
REGION = os.environ.get("REGION", "ap-northeast-2")
RUNTIME_NAME = f"dbaops_{ENV}"


def tf_output() -> dict[str, Any]:
    res = subprocess.run(
        ["terraform", "output", "-json"],
        cwd=TF_DIR,
        check=True,
        capture_output=True,
        text=True,
    )
    raw = json.loads(res.stdout)
    return {k: v["value"] for k, v in raw.items()}


def _find_runtime(client) -> dict | None:
    paginator = client.get_paginator("list_agent_runtimes")
    for page in paginator.paginate():
        for rt in page.get("agentRuntimes", []):
            if rt.get("agentRuntimeName") == RUNTIME_NAME:
                return rt
    return None


def upsert_runtime(client, role_arn: str, ecr_uri: str, env_vars: dict[str, str]) -> dict:
    image_uri = f"{ecr_uri}:latest"
    cfg = {"containerConfiguration": {"containerUri": image_uri}}
    existing = _find_runtime(client)

    common = dict(
        description="DBAOps agent runtime (local-MCP)",
        roleArn=role_arn,
        agentRuntimeArtifact=cfg,
        networkConfiguration={"networkMode": "PUBLIC"},
        environmentVariables=env_vars,
    )
    if existing:
        rid = existing["agentRuntimeId"]
        logger.info("updating agent runtime %s (%s)", RUNTIME_NAME, rid)
        return client.update_agent_runtime(agentRuntimeId=rid, **common)
    logger.info("creating agent runtime %s", RUNTIME_NAME)
    return client.create_agent_runtime(agentRuntimeName=RUNTIME_NAME, **common)


def build_env(outputs: dict[str, Any]) -> dict[str, str]:
    """Runtime 환경변수 구성. terraform 의 mcp_runtime_env + Bedrock 설정 + 오버라이드."""
    env: dict[str, str] = {
        "BEDROCK_REGION":       REGION,
        "AWS_REGION":           REGION,
        "BEDROCK_MODEL_ID":     os.environ.get("BEDROCK_MODEL_ID", "global.anthropic.claude-opus-4-7"),
        "TOOL_BUDGET":          os.environ.get("TOOL_BUDGET", "128"),
        "DBAOPS_IGNORE_BUDGET": os.environ.get("DBAOPS_IGNORE_BUDGET", "1"),
        "LOG_LEVEL":            os.environ.get("LOG_LEVEL", "INFO"),
    }
    # terraform output 의 MCP 접속 env (빈 값은 제외해 해당 MCP 서버가 비활성화되도록)
    for k, v in (outputs.get("mcp_runtime_env") or {}).items():
        if v not in (None, ""):
            env[k] = str(v)
    # 환경변수로 직접 오버라이드 (운영자가 export 한 값 우선)
    for k in list(env.keys()) + [
        "PG_HOST", "PG_DBNAME", "PG_SECRET_ARN", "PG_PORT",
        "MYSQL_HOST", "MYSQL_DB", "MYSQL_SECRET_ARN", "MYSQL_PORT",
        "PROMETHEUS_URL", "KAFKA_CLUSTER_NAME", "KAFKA_DEFAULT_TOPIC", "KAFKA_DEFAULT_CG",
    ]:
        if os.environ.get(k):
            env[k] = os.environ[k]
    return env


def main(argv: list[str]) -> int:
    outputs = tf_output()
    role_arn = outputs["agentcore_runtime_role_arn"]
    ecr_uri = outputs["ecr_repository_url"]
    env_vars = build_env(outputs)

    ac = boto3.client("bedrock-agentcore-control", region_name=REGION)
    try:
        resp = upsert_runtime(ac, role_arn, ecr_uri, env_vars)
    except ClientError as e:
        logger.error("agent runtime upsert failed: %s", e)
        return 2

    arn = resp.get("agentRuntimeArn") or resp.get("agentRuntimeId")
    enabled = [k for k in ("PG_HOST", "MYSQL_HOST", "PROMETHEUS_URL") if env_vars.get(k)]
    print(json.dumps({
        "agentRuntimeArn": arn,
        "mcp_external_enabled": enabled,
        "note": "이 ARN 을 terraform -var=agentcore_runtime_arn 로 주입하세요.",
    }, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
