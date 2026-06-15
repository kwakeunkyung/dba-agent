"""msk-metrics 로컬 MCP 서버 — CloudWatch AWS/Kafka 메트릭 조회.

기존 mcp_tools/msk_metrics/handler.py 의 로직을 그대로 이식.

AWS/Kafka 메트릭은 dimension 조합에 따라 노출되는 메트릭이 다르다:
- BytesInPerSec / BytesOutPerSec / MessagesInPerSec → Cluster Name + Topic
- MaxOffsetLag / SumOffsetLag / EstimatedMaxTimeLag → Cluster Name + Consumer Group + Topic
- UnderReplicatedPartitions / GlobalPartitionCount (Provisioned only) → Cluster Name
"""

from __future__ import annotations

import logging
import os

import boto3
from mcp.server.fastmcp import FastMCP

logging.basicConfig(level="INFO")
logger = logging.getLogger("msk_metrics")

mcp = FastMCP("msk-metrics")

cw = boto3.client("cloudwatch")

_TOPIC_METRICS = {
    "BytesInPerSec", "BytesOutPerSec", "MessagesInPerSec",
    "FetchMessageConversionsPerSec", "ProduceMessageConversionsPerSec",
}
_CG_TOPIC_METRICS = {
    "MaxOffsetLag", "SumOffsetLag", "EstimatedMaxTimeLag",
}


def _build_dimensions(metric: str, cluster_name: str, topic: str | None,
                      consumer_group: str | None, broker_id: str | None,
                      partition: str | None) -> list[dict]:
    dims: list[dict] = [{"Name": "Cluster Name", "Value": cluster_name}]

    topic = topic or os.environ.get("KAFKA_DEFAULT_TOPIC", "dbaops.orders")
    consumer_group = consumer_group or os.environ.get("KAFKA_DEFAULT_CG", "dbaops-paused")

    if metric in _TOPIC_METRICS:
        dims.append({"Name": "Topic", "Value": topic})
    elif metric in _CG_TOPIC_METRICS:
        dims.append({"Name": "Consumer Group", "Value": consumer_group})
        dims.append({"Name": "Topic", "Value": topic})

    if broker_id:
        dims.append({"Name": "Broker ID", "Value": str(broker_id)})
    if partition is not None:
        dims.append({"Name": "Partition", "Value": str(partition)})

    return dims


@mcp.tool()
def msk_metrics(cluster_arn: str, metric: str, start: str, end: str,
                stat: str = "Average", period: int = 60,
                topic: str | None = None, consumer_group: str | None = None,
                broker_id: str | None = None, partition: str | None = None) -> dict:
    """AWS/Kafka (MSK) CloudWatch metrics.

    Per-metric dimensions: BytesInPerSec/BytesOutPerSec/MessagesInPerSec require
    Cluster Name + Topic; MaxOffsetLag/SumOffsetLag/EstimatedMaxTimeLag require
    Cluster Name + Consumer Group + Topic. Dimensions are auto-built when
    topic/consumer_group are provided (defaults dbaops.orders / dbaops-paused).

    Args:
        cluster_arn:    MSK cluster ARN. 'msk-cluster' placeholder 면 KAFKA_CLUSTER_NAME env 사용.
        metric:         예: BytesInPerSec, BytesOutPerSec, MessagesInPerSec, MaxOffsetLag, SumOffsetLag, UnderReplicatedPartitions
        start/end:      ISO8601 UTC.
        stat:           Average | Sum | Maximum | Minimum.
        period:         초 단위, 기본 60.
        topic:          토픽 이름. BytesIn/Out/MessagesIn 류는 필수. 미지정 시 dbaops.orders.
        consumer_group: consumer group 이름. MaxOffsetLag/SumOffsetLag 에 필수. 미지정 시 dbaops-paused.
        broker_id:      Provisioned 클러스터에서 broker 단위 분석 시.
        partition:      partition 단위 분석 시.
    """
    if cluster_arn.startswith("arn:"):
        cluster_name = cluster_arn.split("/")[-2]
    else:
        cluster_name = os.environ.get("KAFKA_CLUSTER_NAME", "dbaops-poc")

    dims = _build_dimensions(metric, cluster_name, topic, consumer_group, broker_id, partition)
    logger.info("msk_metrics %s: dims=%s", metric, [(d["Name"], d["Value"]) for d in dims])

    resp = cw.get_metric_data(
        MetricDataQueries=[
            {
                "Id": "m1",
                "MetricStat": {
                    "Metric": {
                        "Namespace": "AWS/Kafka",
                        "MetricName": metric,
                        "Dimensions": dims,
                    },
                    "Period": int(period),
                    "Stat": stat,
                },
                "ReturnData": True,
            }
        ],
        StartTime=start,
        EndTime=end,
    )
    pts = resp.get("MetricDataResults", [{}])[0]
    series = [
        {"ts": ts.isoformat(), "value": float(v)}
        for ts, v in zip(pts.get("Timestamps", []), pts.get("Values", []))
    ]
    return {
        "series":     series,
        "dimensions": [{"name": d["Name"], "value": d["Value"]} for d in dims],
        "metric":     metric,
        "stat":       stat,
    }


if __name__ == "__main__":
    mcp.run()
