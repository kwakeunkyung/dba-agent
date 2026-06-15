"""aws-api 로컬 MCP 서버 — boto3 read-only AWS API 묶음.

기존 mcp_tools/aws_api/handler.py 의 7개 sub-tool 을 각각 개별 MCP 도구로 노출.
모두 read-only (describe/list/get). boto3 는 컨테이너 IAM 롤 자격증명 사용.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

import boto3
from mcp.server.fastmcp import FastMCP

logging.basicConfig(level="INFO")
logger = logging.getLogger("aws_api")

mcp = FastMCP("aws-api")


def _client(service: str, region: str | None = None):
    return boto3.client(service, region_name=region)


def _serialize(obj: Any) -> Any:
    if isinstance(obj, datetime):
        return obj.astimezone(timezone.utc).isoformat(timespec="seconds")
    if isinstance(obj, dict):
        return {k: _serialize(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_serialize(v) for v in obj]
    return obj


def _truncate(obj: Any, max_chars: int = 12000) -> Any:
    import json
    s = json.dumps(obj, ensure_ascii=False, default=str)
    if len(s) <= max_chars:
        return obj
    return {"_truncated": True, "_total_chars": len(s), "preview": s[:max_chars] + "…"}


def _parse_ts(s: Any) -> datetime | None:
    if not s:
        return None
    if isinstance(s, datetime):
        return s
    if isinstance(s, str):
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    return None


@mcp.tool()
def describe_rds_instances(db_instance_identifier: str | None = None,
                           max_records: int | None = None) -> dict:
    """AWS RDS DescribeDBInstances — RDS DB 인스턴스 메타정보(엔진/버전/엔드포인트/storage/PI 활성 여부 등) 조회.

    Args:
        db_instance_identifier: 특정 인스턴스 id(예: dbaops-poc-mysql). 비우면 전체.
        max_records: 20~100.
    """
    rds = _client("rds")
    kwargs: dict[str, Any] = {}
    if db_instance_identifier:
        kwargs["DBInstanceIdentifier"] = db_instance_identifier
    if max_records:
        kwargs["MaxRecords"] = max(20, min(100, int(max_records)))
    resp = rds.describe_db_instances(**kwargs)
    items = []
    for db in resp.get("DBInstances", []):
        items.append({
            "id":              db.get("DBInstanceIdentifier"),
            "engine":          db.get("Engine"),
            "engine_version":  db.get("EngineVersion"),
            "instance_class":  db.get("DBInstanceClass"),
            "status":          db.get("DBInstanceStatus"),
            "endpoint":        (db.get("Endpoint") or {}).get("Address"),
            "port":            (db.get("Endpoint") or {}).get("Port"),
            "az":              db.get("AvailabilityZone"),
            "multi_az":        db.get("MultiAZ"),
            "storage_type":    db.get("StorageType"),
            "allocated_gb":    db.get("AllocatedStorage"),
            "pi_enabled":      db.get("PerformanceInsightsEnabled"),
            "publicly_accessible": db.get("PubliclyAccessible"),
        })
    return _serialize(_truncate({"db_instances": items, "count": len(items)}))


@mcp.tool()
def describe_rds_clusters(db_cluster_identifier: str | None = None) -> dict:
    """AWS RDS DescribeDBClusters — Aurora 클러스터/멤버(쓰기/리더/promotion_tier) 조회.

    Args:
        db_cluster_identifier: 특정 클러스터 id(비우면 전체).
    """
    rds = _client("rds")
    kwargs: dict[str, Any] = {}
    if db_cluster_identifier:
        kwargs["DBClusterIdentifier"] = db_cluster_identifier
    resp = rds.describe_db_clusters(**kwargs)
    items = []
    for c in resp.get("DBClusters", []):
        items.append({
            "id":              c.get("DBClusterIdentifier"),
            "engine":          c.get("Engine"),
            "engine_version":  c.get("EngineVersion"),
            "status":          c.get("Status"),
            "endpoint":        c.get("Endpoint"),
            "reader_endpoint": c.get("ReaderEndpoint"),
            "members": [
                {
                    "id":      m.get("DBInstanceIdentifier"),
                    "writer":  m.get("IsClusterWriter"),
                    "promotion_tier": m.get("PromotionTier"),
                }
                for m in (c.get("DBClusterMembers") or [])
            ],
        })
    return _serialize(_truncate({"db_clusters": items, "count": len(items)}))


@mcp.tool()
def describe_db_log_files(db_instance_identifier: str,
                          filename_contains: str | None = None) -> dict:
    """AWS RDS DescribeDBLogFiles — RDS 인스턴스에 적재된 DB 엔진 로그 파일 목록(파일명/크기/마지막 갱신).

    Args:
        db_instance_identifier: RDS DBInstanceIdentifier (필수).
        filename_contains: 파일명 부분 필터 (예: 'slowquery', 'error', 'audit'). 비우면 전체.
    """
    rds = _client("rds")
    kwargs: dict[str, Any] = {"DBInstanceIdentifier": db_instance_identifier, "MaxRecords": 100}
    if filename_contains:
        kwargs["FilenameContains"] = filename_contains
    resp = rds.describe_db_log_files(**kwargs)
    return _serialize(_truncate({
        "db_instance_identifier": db_instance_identifier,
        "log_files": [
            {
                "log_filename":  f.get("LogFileName"),
                "size":          f.get("Size"),
                "last_written":  f.get("LastWritten"),
            }
            for f in resp.get("DescribeDBLogFiles", [])
        ],
    }))


@mcp.tool()
def download_db_log_file_portion(db_instance_identifier: str, log_file_name: str,
                                 marker: str | None = None, regex: str | None = None,
                                 lines: int = 200) -> dict:
    """AWS RDS DownloadDBLogFilePortion — RDS 엔진 로그 파일에서 마지막 N 라인을 가져온다.

    marker 없이 호출하면 자동으로 끝까지 페이지를 돌며 누적. regex 가 있으면 매칭 라인만.
    log_file_name 은 describe_db_log_files 결과에서 가져오는 것을 권장.

    Args:
        db_instance_identifier: RDS DBInstanceIdentifier (필수).
        log_file_name: describe_db_log_files 결과의 log_filename. 추측 말고 먼저 list 호출.
        marker: 이어 받을 marker(생략 시 끝까지 자동 페이징).
        regex: 예: 'still waiting|deadlock', 'Query Text:|duration:' (slow query).
        lines: 마지막 N 라인 (기본 200, 최대 1000).
    """
    import re as _re

    target_lines = min(int(lines), 1000)
    pattern = _re.compile(regex) if regex else None
    rds = _client("rds")

    collected: list[str] = []
    cur_marker = marker or "0"
    final_marker: str | None = None
    pending = False
    pages = 0
    max_pages = 50

    while True:
        resp = rds.download_db_log_file_portion(
            DBInstanceIdentifier=db_instance_identifier,
            LogFileName=log_file_name,
            Marker=cur_marker,
            NumberOfLines=1000,
        )
        chunk = resp.get("LogFileData") or ""
        if chunk:
            for line in chunk.splitlines():
                if pattern and not pattern.search(line):
                    continue
                collected.append(line)
        final_marker = resp.get("Marker")
        pending = bool(resp.get("AdditionalDataPending"))
        pages += 1
        if marker:
            break
        if not pending:
            break
        if pages >= max_pages:
            break
        cur_marker = final_marker or cur_marker

    return _serialize(_truncate({
        "db_instance_identifier":  db_instance_identifier,
        "log_file_name":           log_file_name,
        "marker":                  final_marker,
        "additional_data_pending": pending,
        "pages_fetched":           pages,
        "total_matching_lines":    len(collected),
        "lines":                   collected[-target_lines:],
    }, max_chars=14000))


@mcp.tool()
def list_msk_clusters() -> dict:
    """AWS Kafka(MSK) ListClustersV2 — MSK Provisioned/Serverless 클러스터 목록."""
    out: list[dict] = []
    try:
        kafka = _client("kafka")
        for c in kafka.list_clusters_v2().get("ClusterInfoList", []):
            out.append({
                "name":     c.get("ClusterName"),
                "arn":      c.get("ClusterArn"),
                "type":     c.get("ClusterType"),
                "state":    c.get("State"),
                "creation": c.get("CreationTime"),
            })
    except Exception as e:  # noqa: BLE001
        logger.warning("list_clusters_v2 failed: %s", e)
    return _serialize(_truncate({"clusters": out, "count": len(out)}))


@mcp.tool()
def describe_ec2_instances(instance_ids: list[str] | None = None,
                           tag_name_contains: str | None = None,
                           max: int = 50) -> dict:
    """AWS EC2 DescribeInstances — EC2 인스턴스 상태/타입/AZ/Name 태그 조회.

    Args:
        instance_ids: i-xxxx... 목록.
        tag_name_contains: Name 태그 포함어 검색.
        max: 기본 50, 최대 100.
    """
    ec2 = _client("ec2")
    kwargs: dict[str, Any] = {"MaxResults": min(int(max), 100)}
    if instance_ids:
        kwargs.pop("MaxResults", None)
        kwargs["InstanceIds"] = instance_ids
    elif tag_name_contains:
        kwargs["Filters"] = [{"Name": "tag:Name", "Values": [f"*{tag_name_contains}*"]}]
    resp = ec2.describe_instances(**kwargs)
    items = []
    for r in resp.get("Reservations", []):
        for inst in r.get("Instances", []):
            tags = {t["Key"]: t["Value"] for t in (inst.get("Tags") or [])}
            items.append({
                "id":          inst.get("InstanceId"),
                "type":        inst.get("InstanceType"),
                "state":       (inst.get("State") or {}).get("Name"),
                "private_ip":  inst.get("PrivateIpAddress"),
                "az":          (inst.get("Placement") or {}).get("AvailabilityZone"),
                "launch_time": inst.get("LaunchTime"),
                "name_tag":    tags.get("Name"),
            })
    return _serialize(_truncate({"instances": items, "count": len(items)}))


_PI_VALID_GROUPS = {
    "db.sql_tokenized", "db.sql", "db.wait_event", "db.host", "db.user",
    "db.application", "db.session_type", "db.query",
}


def _normalize_pi_group(name: str) -> str:
    if not name:
        return "db.sql_tokenized"
    if name in _PI_VALID_GROUPS:
        return name
    parts = name.split(".")
    if len(parts) >= 2:
        prefix = ".".join(parts[:2])
        if prefix in _PI_VALID_GROUPS:
            return prefix
    return "db.sql_tokenized"


@mcp.tool()
def describe_pi_dimensions(dbi_resource_id: str, metric: str = "db.load.avg",
                           group_by: str = "db.sql_tokenized",
                           start: str | None = None, end: str | None = None) -> dict:
    """AWS Performance Insights DescribeDimensionKeys — RDS PI 의 그룹별 top dimension(SQL/wait_event/host 등) 조회.

    Args:
        dbi_resource_id: RDS DbiResourceId(예: db-XXXXXXXX).
        metric: 예: db.load.avg.
        group_by: PI group prefix: db.sql_tokenized | db.wait_event | db.host | db.user (default: db.sql_tokenized).
        start/end: ISO8601 UTC (생략 시 최근 1시간).
    """
    pi = _client("pi")
    group = _normalize_pi_group(group_by or "db.sql_tokenized")
    s = _parse_ts(start)
    e = _parse_ts(end)
    if not s or not e:
        e = datetime.now(timezone.utc)
        s = e - timedelta(hours=1)
    resp = pi.describe_dimension_keys(
        ServiceType="RDS",
        Identifier=dbi_resource_id,
        StartTime=s, EndTime=e,
        Metric=metric or "db.load.avg",
        GroupBy={"Group": group, "Limit": 10},
        PeriodInSeconds=60,
    )
    return _serialize(_truncate({
        "metric": metric or "db.load.avg",
        "group":  group,
        "keys": [
            {"dimensions": k.get("Dimensions"), "total": k.get("Total")}
            for k in resp.get("Keys") or []
        ],
        "aligned_start": resp.get("AlignedStartTime"),
        "aligned_end":   resp.get("AlignedEndTime"),
    }))


if __name__ == "__main__":
    mcp.run()
