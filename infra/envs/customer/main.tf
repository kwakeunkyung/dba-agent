############################################
# DBAOps-Agent — customer 환경
############################################
# 고객이 자기 PG/MySQL/Prometheus/MSK/S3 를 보유한 상태에서
# agent + UI + AgentCore 만 배포한다.
# MCP 도구는 별도 Lambda/Gateway 가 아니라 에이전트(AgentCore Runtime) 컨테이너 안에서
# stdio MCP 서버로 직접 구동된다. 따라서 MCP Lambda / Gateway / Cognito 가 없다.
#
# 2-pass apply 흐름:
#   1) terraform apply -var=streamlit_image_pushed=false
#      → ECR repo / VPC(옵션) / Runtime IAM 역할 / ECS cluster / ALB / CloudFront 생성
#   2) build_agent_image.sh + build_streamlit_image.sh 로 이미지 push
#   3) ENV=customer python scripts/register_runtime.py
#      → AgentCore Runtime 등록/갱신 (terraform 외부) + MCP 접속 env 주입
#   4) terraform apply -var=streamlit_image_pushed=true \
#                       -var=agentcore_runtime_arn=<arn>
#      → Streamlit ECS service 생성

############################################
# VPC — 신규 또는 고객 VPC
############################################

module "network" {
  count  = var.create_vpc ? 1 : 0
  source = "../../modules/network"

  environment         = var.environment
  vpc_cidr            = var.new_vpc_cidr
  azs                 = var.new_vpc_azs
  enable_nat_instance = true
  enable_s3_endpoint  = true
}

locals {
  vpc_id             = var.create_vpc ? module.network[0].vpc_id             : var.customer_vpc_id
  private_subnet_ids = var.create_vpc ? module.network[0].private_subnet_ids : var.customer_private_subnet_ids
  public_subnet_ids  = var.create_vpc ? module.network[0].public_subnet_ids  : var.customer_public_subnet_ids
}

############################################
# AgentCore (ECR + Runtime 실행 역할)
############################################
# MCP 서버가 컨테이너 안에서 Runtime 역할로 AWS 를 호출하므로, 데이터 접근 권한은
# agentcore 모듈의 Runtime 역할 정책에 포함돼 있다 (별도 MCP Lambda base role 없음).

module "agentcore" {
  source           = "../../modules/agentcore"
  environment      = var.environment
  region           = var.region
  bedrock_model_id = var.bedrock_model_id
}

############################################
# ECS cluster (Streamlit 용)
############################################

resource "aws_ecs_cluster" "this" {
  name = "dbaops-${var.environment}"
  setting {
    name  = "containerInsights"
    value = "disabled"
  }
}

resource "aws_ecs_cluster_capacity_providers" "this" {
  cluster_name       = aws_ecs_cluster.this.name
  capacity_providers = ["FARGATE", "FARGATE_SPOT"]

  default_capacity_provider_strategy {
    capacity_provider = "FARGATE_SPOT"
    weight            = 1
    base              = 0
  }
}

############################################
# Streamlit UI (CloudFront → ALB → Fargate Spot)
############################################

module "streamlit" {
  source = "../../modules/ecs_streamlit"

  environment           = var.environment
  region                = var.region
  vpc_id                = local.vpc_id
  public_subnet_ids     = local.public_subnet_ids
  private_subnet_ids    = local.private_subnet_ids
  ecs_cluster_arn       = aws_ecs_cluster.this.arn
  ecs_cluster_name      = aws_ecs_cluster.this.name
  agentcore_runtime_arn = var.agentcore_runtime_arn
  image_pushed          = var.streamlit_image_pushed
  # gen_security_group_id 미지정 — generator 없음, 빈값 default
}
