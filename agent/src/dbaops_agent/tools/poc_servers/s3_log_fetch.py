"""s3-log-fetch 로컬 MCP 서버 — S3 gz 로그 listing + byte-range/regex fetch.

기존 mcp_tools/s3_log_fetch/handler.py 의 로직을 그대로 이식. Lambda 의 prefix/key
분기 dispatch 대신 두 개의 별도 MCP 도구(s3_list_logs / s3_log_fetch)로 노출한다.
"""

from __future__ import annotations

import gzip
import io
import logging
import re
from datetime import datetime, timedelta, timezone

import boto3
from mcp.server.fastmcp import FastMCP

logging.basicConfig(level="INFO")
logger = logging.getLogger("s3_log_fetch")

mcp = FastMCP("s3-log-fetch")

s3 = boto3.client("s3")


@mcp.tool()
def s3_list_logs(bucket: str, prefix: str, max_keys: int = 100,
                 since_minutes: int | None = None) -> dict:
    """List S3 log objects under a prefix.

    log specialist 가 어떤 key 가 존재하는지 먼저 탐색할 때 사용. since_minutes 로
    최근 N 분 안에 last_modified 된 객체만 필터. 최신 객체가 위로 오게 정렬.

    Args:
        bucket:        S3 버킷명.
        prefix:        예: 'logs-burst/postgres/' or 'logs/mysql/2026/05/17/'.
        max_keys:      최대 1000, 기본 100.
        since_minutes: 최근 N 분 안에 last_modified 된 객체만.
    """
    kwargs = {"Bucket": bucket, "Prefix": prefix, "MaxKeys": min(max_keys, 1000)}
    cutoff: datetime | None = None
    if since_minutes:
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=int(since_minutes))

    objects: list[dict] = []
    is_truncated = False
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(**kwargs):
        for obj in page.get("Contents") or []:
            lm = obj.get("LastModified")
            if cutoff and lm and lm < cutoff:
                continue
            objects.append({
                "key": obj.get("Key"),
                "size": obj.get("Size"),
                "last_modified": lm.astimezone(timezone.utc).isoformat(timespec="seconds") if lm else None,
            })
            if len(objects) >= max_keys:
                is_truncated = True
                break
        if len(objects) >= max_keys:
            break

    objects.sort(key=lambda o: o.get("last_modified") or "", reverse=True)
    return {"objects": objects, "count": len(objects), "is_truncated": is_truncated}


@mcp.tool()
def s3_log_fetch(bucket: str, key: str, byte_range: list[int] | None = None,
                 regex: str | None = None, max_lines: int = 5000) -> dict:
    """Fetch gzipped log lines from S3 with byte-range and regex match.

    Args:
        bucket:     S3 버킷명.
        key:        S3 object key (e.g. logs-burst/postgres/2026/05/17/11/...log.gz).
        byte_range: [start, end] 바이트 범위 (옵션).
        regex:      Optional regex; only matching lines are returned.
        max_lines:  반환할 최대 라인 수.
    """
    kwargs: dict = {"Bucket": bucket, "Key": key}
    if byte_range:
        kwargs["Range"] = f"bytes={byte_range[0]}-{byte_range[1]}"

    obj = s3.get_object(**kwargs)
    raw = obj["Body"].read()
    if key.endswith(".gz"):
        raw = gzip.decompress(raw)

    pattern = re.compile(regex) if regex else None
    out: list[str] = []
    truncated = False
    for line in io.BytesIO(raw):
        decoded = line.decode("utf-8", errors="replace")
        if pattern and not pattern.search(decoded):
            continue
        out.append(decoded.rstrip())
        if len(out) >= max_lines:
            truncated = True
            break
    return {"lines": out, "truncated": truncated}


if __name__ == "__main__":
    mcp.run()
