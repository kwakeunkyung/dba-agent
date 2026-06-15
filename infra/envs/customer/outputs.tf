############################################
# Network
############################################

output "vpc_id"             { value = local.vpc_id }
output "private_subnet_ids" { value = local.private_subnet_ids }
output "public_subnet_ids"  { value = local.public_subnet_ids }

############################################
# AgentCore
############################################

output "ecr_repository_url"         { value = module.agentcore.ecr_repository_url }
output "agentcore_runtime_role_arn" { value = module.agentcore.runtime_role_arn }

############################################
# MCP 접속 env — register_runtime.py 가 읽어 Runtime 환경변수로 주입
# (컨테이너 안 MCP 서버들이 자기 자원에 접속하는 데 필요)
############################################

output "mcp_runtime_env" {
  value = {
    # PostgreSQL (postgres-mcp)
    PG_HOST          = var.customer_pg_host
    PG_DBNAME        = var.customer_pg_dbname
    PG_SECRET_ARN    = var.customer_pg_secret_arn
    PG_PORT          = "5432"
    # MySQL (benborla mysql-mcp)
    MYSQL_HOST       = var.customer_mysql_host
    MYSQL_DB         = var.customer_mysql_dbname
    MYSQL_SECRET_ARN = var.customer_mysql_secret_arn
    MYSQL_PORT       = "3306"
    # Prometheus (pab1it0 prometheus-mcp)
    PROMETHEUS_URL   = var.customer_prometheus_url
    # MSK (msk-metrics PoC)
    KAFKA_CLUSTER_NAME  = var.customer_msk_cluster_name
    KAFKA_DEFAULT_TOPIC = var.customer_kafka_default_topic
    KAFKA_DEFAULT_CG    = var.customer_kafka_default_cg
    # 프롬프트 인프라 식별자
    INFRA_PROM_INSTANCE_ID  = var.customer_prom_instance_id
    INFRA_AURORA_CLUSTER_ID = var.customer_aurora_cluster_id
    INFRA_AURORA_WRITER_ID  = var.customer_aurora_writer_id
    INFRA_AURORA_READER_ID  = var.customer_aurora_reader_id
    INFRA_MYSQL_DB_ID       = var.customer_mysql_db_id
    INFRA_MSK_CLUSTER_NAME  = var.customer_msk_cluster_name
    INFRA_LOG_BUCKET        = var.customer_log_bucket
  }
}

############################################
# Streamlit
############################################

output "streamlit_url"      { value = module.streamlit.cloudfront_url }
output "streamlit_alb_dns"  { value = module.streamlit.alb_dns_name }
output "streamlit_repo_url" { value = module.streamlit.streamlit_repo_url }

output "ecs_cluster_name" { value = aws_ecs_cluster.this.name }
