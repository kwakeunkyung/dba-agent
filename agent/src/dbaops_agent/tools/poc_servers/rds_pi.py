"""rds-pi 로컬 MCP 서버 — Performance Insights top SQL by AAS.

기존 mcp_tools/rds_pi/handler.py 의 로직을 그대로 이식.

PI 의 GroupBy.Group 은 dimension 의 prefix 임. 사용자가 '.statement' 같은 dimension
full name 을 group 으로 보내면 InvalidArgument 가 나므로 group prefix 만 잘라 보낸다.
또한 PI 의 Identifier 는 DbiResourceId (db-XXXX) 만 받으므로 DBInstanceIdentifier 가
들어오면 RDS describe 로 자동 변환한다.
"""

from __future__ import annotations

import logging
from functools import lru_cache

import boto3
from mcp.server.fastmcp import FastMCP

logging.basicConfig(level="INFO")
logger = logging.getLogger("rds_pi")

mcp = FastMCP("rds-pi")

pi = boto3.client("pi")
rds = boto3.client("rds")


@lru_cache(maxsize=64)
def _resolve_dbi_resource_id(identifier: str) -> str:
    """DBInstanceIdentifier → DbiResourceId. 이미 db- prefix 면 그대로."""
    if not identifier:
        return identifier
    if identifier.startswith("db-"):
        return identifier
    try:
        resp = rds.describe_db_instances(DBInstanceIdentifier=identifier)
        instances = resp.get("DBInstances") or []
        if instances:
            rid = instances[0].get("DbiResourceId")
            if rid:
                logger.info("resolved %s → %s", identifier, rid)
                return rid
    except Exception as e:  # noqa: BLE001
        logger.warning("describe_db_instances(%s) failed: %s", identifier, e)
    return identifier


_VALID_GROUPS = {
    "db.sql_tokenized": "db.sql_tokenized.statement",
    "db.sql":           "db.sql.statement",
    "db.wait_event":    "db.wait_event.name",
    "db.host":          "db.host.id",
    "db.user":          "db.user.name",
    "db.application":   "db.application.name",
    "db.session_type":  "db.session_type.name",
    "db.query":         "db.query.statement",
}


def _normalize_group(name: str) -> tuple[str, str]:
    """LLM/사용자가 dimension 풀네임을 줘도 group prefix 로 정규화."""
    if not name:
        return "db.sql_tokenized", "db.sql_tokenized.statement"
    if name in _VALID_GROUPS:
        return name, _VALID_GROUPS[name]
    parts = name.split(".")
    if len(parts) >= 2:
        prefix = ".".join(parts[:2])
        if prefix in _VALID_GROUPS:
            return prefix, name
    return "db.sql_tokenized", "db.sql_tokenized.statement"


@mcp.tool()
def rds_performance_insights(db_id: str, start: str, end: str,
                             group_by: str = "db.sql_tokenized") -> dict:
    """RDS Performance Insights — top SQL by AAS for a given window.

    Handler accepts both DBInstanceIdentifier (e.g. 'dbaops-poc-aurora-pg-writer') and
    DbiResourceId ('db-XXXX'); DBInstanceIdentifier is auto-resolved via RDS
    DescribeDBInstances. group_by accepts a PI group prefix ('db.sql_tokenized' /
    'db.wait_event' / 'db.host' / 'db.user' / 'db.application') OR a full dimension name
    (e.g. 'db.sql_tokenized.statement') — truncated to prefix automatically.
    Returns {group, top_sql:[{label, statement, dimensions, aas}]}.

    Args:
        db_id:    DBInstanceIdentifier or DbiResourceId ('db-XXXX'). Both accepted.
        start:    ISO8601 UTC start time.
        end:      ISO8601 UTC end time.
        group_by: PI group prefix or dimension name. Default 'db.sql_tokenized'.
    """
    group, label_dim = _normalize_group(group_by or "db.sql_tokenized")
    resolved = _resolve_dbi_resource_id(db_id)

    resp = pi.get_resource_metrics(
        ServiceType="RDS",
        Identifier=resolved,
        MetricQueries=[
            {
                "Metric": "db.load.avg",
                "GroupBy": {"Group": group, "Limit": 10},
            }
        ],
        StartTime=start,
        EndTime=end,
        PeriodInSeconds=60,
    )
    top: list[dict] = []
    for s in resp.get("MetricList", []):
        dims = s.get("Key", {}).get("Dimensions", {})
        values = s.get("DataPoints") or []
        avg = sum(p["Value"] for p in values) / max(len(values), 1)
        top.append({
            "label":      dims.get(label_dim) or "",
            "statement":  dims.get("db.sql_tokenized.statement", ""),
            "dimensions": dims,
            "aas":        avg,
        })
    top.sort(key=lambda x: x["aas"], reverse=True)
    return {"group": group, "top_sql": top[:10]}


if __name__ == "__main__":
    mcp.run()
