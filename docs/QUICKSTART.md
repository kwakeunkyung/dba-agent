# Quickstart — 샌드박스 계정에 처음부터 배포하기

DBAOps-Agent 를 자기 AWS 샌드박스 계정에 띄우는 step-by-step 가이드. **이 문서대로 따라가면 ~30~60분 후 CloudFront URL 로 UI 접속 가능**.

문서 안 명령은 모두 그대로 복사해서 실행할 수 있게 적었다. `<...>` 자리만 자기 값으로 치환.

---

## 0. 들어가기 전에 — 5분 체크

다음이 준비됐는지 확인:

- [ ] AWS 샌드박스 계정 (관리자 권한)
- [ ] 본인 PC: AWS CLI v2, Terraform 1.7+, Docker (buildx 포함), Python 3.12+, git
- [ ] **`boto3` Python 패키지** 설치 (`pip install boto3` — register 스크립트가 import)
- [ ] 분석할 대상이 있는 리소스 (최소 1개):
  - RDS PostgreSQL **또는** RDS MySQL endpoint + Secrets Manager secret
  - 또는 EC2 위의 Prometheus URL
  - 또는 MSK cluster
  - 또는 S3 log bucket
- [ ] 위 리소스에 도달 가능한 VPC (subnet + SG)
- [ ] **AgentCore Runtime 이 외부 HTTP 도달 가능** (컨테이너 안 MCP 서버가 docs.aws.amazon.com / Bedrock / Secrets Manager 호출). 없으면 `awslabs-aws-doc` 도구가 동작 안 함, 일부 다른 도구도 timeout.
- [ ] **분석 대상 리소스의 secret 이 `{"username": "...", "password": "..."}` JSON 형식**. RDS 의 `master_user_secret` 자동 발급은 이 형식 ✅. 직접 만든 secret 이라면 키 이름 확인.

위 중 하나도 없으면 PoC 시연 자체가 안 됨. 데모만 보고 싶다면 RDS PG 1대 정도만이라도 미리 띄워둘 것.

---

## 1. AWS 자격증명 + 샌드박스 계정 ID 확인

```bash
# 본인 PC 에서
aws configure
# Access Key ID, Secret Access Key, Default region (ap-northeast-2), output (json) 입력

# 또는 SSO 사용자라면:
aws sso login --profile <profile>
export AWS_PROFILE=<profile>

# 확인
aws sts get-caller-identity
```

출력의 `Account` 값을 메모. 아래에서 `<ACCOUNT_ID>` 자리에 사용.

---

## 2. IAM 권한 받기 (이미 admin 이면 skip)

샌드박스라 보통 admin 일 것. 아니면 `docs/CUSTOMER_ONBOARDING.md` 의 IAM JSON 을 클라우드 팀에 요청.

**확인 명령**:
```bash
aws ec2 describe-vpcs --max-items 1 --region ap-northeast-2 --no-cli-pager
aws bedrock list-foundation-models --region ap-northeast-2 --no-cli-pager --query 'modelSummaries[?contains(modelId,`opus-4`)].modelId'
```

둘 다 정상 응답이 와야 함.

---

## 3. Bedrock 모델 호출 가능 여부 확인

```bash
aws bedrock-runtime invoke-model \
  --model-id global.anthropic.claude-opus-4-7 \
  --region ap-northeast-2 \
  --body '{"messages":[{"role":"user","content":"hi"}],"anthropic_version":"bedrock-2023-05-31","max_tokens":10}' \
  --cli-binary-format raw-in-base64-out \
  /tmp/bedrock_test.json
cat /tmp/bedrock_test.json
```

`{"id":"msg_...","type":"message","role":"assistant",...}` 응답 오면 OK. `AccessDeniedException` 떨어지면 IAM policy 의 `bedrock:InvokeModel` 액션이 부여돼있는지 확인 (Step 2 의 IAM JSON).

---

## 4. State 저장소 만들기 (한 번만)

terraform state 를 저장할 S3 + DynamoDB lock 테이블:

```bash
ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
REGION=ap-northeast-2
BUCKET="dbaops-tfstate-${ACCOUNT_ID}-${REGION}"

# S3 bucket
aws s3api create-bucket \
  --bucket "${BUCKET}" \
  --create-bucket-configuration LocationConstraint=${REGION} \
  --region ${REGION}

aws s3api put-bucket-versioning \
  --bucket "${BUCKET}" \
  --versioning-configuration Status=Enabled

aws s3api put-bucket-encryption \
  --bucket "${BUCKET}" \
  --server-side-encryption-configuration '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}'

aws s3api put-public-access-block \
  --bucket "${BUCKET}" \
  --public-access-block-configuration BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true

# DynamoDB lock
aws dynamodb create-table \
  --table-name dbaops-tfstate-lock \
  --attribute-definitions AttributeName=LockID,AttributeType=S \
  --key-schema AttributeName=LockID,KeyType=HASH \
  --billing-mode PAY_PER_REQUEST \
  --region ${REGION}

echo "state bucket: ${BUCKET}"
echo "lock table:   dbaops-tfstate-lock"
```

성공하면 두 줄 출력.

---

## 5. Repo clone

```bash
git clone https://github.com/blait/DBAOps-Agent-nonTestbed.git
cd DBAOps-Agent-nonTestbed
```

---

## 6. 외부 리소스 정보 수집

terraform.tfvars 에 채울 값을 미리 모아둔다.

### VPC / Subnet (분석 대상 RDS 와 같은 VPC 권장)

```bash
# 기본 VPC 보기
aws ec2 describe-vpcs --region ${REGION} --no-cli-pager \
  --query 'Vpcs[*].{id:VpcId,cidr:CidrBlock,tag:Tags[?Key==`Name`]|[0].Value}' --output table

# 그 VPC 의 subnet 들
VPC_ID=<위에서_고른_vpc_id>
aws ec2 describe-subnets --region ${REGION} --no-cli-pager \
  --filters "Name=vpc-id,Values=${VPC_ID}" \
  --query 'Subnets[*].{id:SubnetId,cidr:CidrBlock,az:AvailabilityZone,public:MapPublicIpOnLaunch}' --output table
```

`MapPublicIpOnLaunch=true` → public, false → private. 양쪽에서 2개씩 필요.

### RDS PostgreSQL endpoint + secret

```bash
# 인스턴스 목록
aws rds describe-db-instances --region ${REGION} --no-cli-pager \
  --query 'DBInstances[*].{id:DBInstanceIdentifier,engine:Engine,endpoint:Endpoint.Address,status:DBInstanceStatus,secret:MasterUserSecret.SecretArn}' --output table

# 또는 cluster (Aurora) 목록
aws rds describe-db-clusters --region ${REGION} --no-cli-pager \
  --query 'DBClusters[*].{id:DBClusterIdentifier,engine:Engine,endpoint:Endpoint,secret:MasterUserSecret.SecretArn}' --output table
```

저장: `customer_pg_host`, `customer_pg_dbname`, `customer_pg_secret_arn`, `customer_aurora_cluster_id`, `customer_aurora_writer_id`.

### MySQL (있으면)

```bash
aws rds describe-db-instances --region ${REGION} --no-cli-pager \
  --query 'DBInstances[?Engine==`mysql`].{id:DBInstanceIdentifier,endpoint:Endpoint.Address,secret:MasterUserSecret.SecretArn}' --output table
```

### Prometheus URL

EC2 위에 self-hosted Prometheus 가 있으면 그 인스턴스의 private IP + port (`http://<ip>:9090`).

```bash
# Prometheus EC2 인스턴스 ID 확인
aws ec2 describe-instances --region ${REGION} --no-cli-pager \
  --filters "Name=tag:Name,Values=*prometheus*" \
  --query 'Reservations[].Instances[].{id:InstanceId,ip:PrivateIpAddress,az:Placement.AvailabilityZone}' --output table
```

저장: `customer_prometheus_url=http://<ip>:9090`, `customer_prom_instance_id=<i-xxxx>`.

### MSK cluster (있으면)

```bash
aws kafka list-clusters-v2 --region ${REGION} --no-cli-pager \
  --query 'ClusterInfoList[*].{name:ClusterName,arn:ClusterArn,type:ClusterType}' --output table
```

저장: `customer_msk_cluster_name`.

### S3 log bucket (있으면)

```bash
aws s3 ls --region ${REGION}
```

저장: `customer_log_bucket`, `customer_log_bucket_arn`.

### 보안 그룹 — 가장 중요한 사전 확인

**에이전트(AgentCore Runtime)가 RDS / Prometheus / MSK 에 도달**하려면 그쪽 SG 의 인바운드에 Runtime 네트워크 허용이 필요해. (예전엔 MCP Lambda SG 였음 — 이제 컨테이너 안 MCP 서버가 직접 접속)

**옵션 A — 사전에 wide-open**: 위 리소스들의 SG inbound 에 `<VPC CIDR>` 또는 0.0.0.0/0 으로 임시 허용. 데모 후 회수.

**옵션 B — 등록 후 추가**: Runtime 이 만들어지면 그 네트워크/SG 를 RDS/Prometheus/MSK SG inbound 에 추가. 자세히는 step 11.

샌드박스에서 Option A 가 가장 쉬움.

---

## 7. terraform.tfvars 작성

```bash
cd infra/envs/customer
cp terraform.tfvars.example terraform.tfvars
$EDITOR terraform.tfvars     # vi/nano/code 등
```

수집한 값으로 채움. **PG 쪽만 필수**, 나머지는 빈값 OK:

```hcl
environment = "customer"
region      = "ap-northeast-2"

create_vpc                  = false
customer_vpc_id             = "vpc-xxxxxxxx"
customer_private_subnet_ids = ["subnet-aaaa", "subnet-bbbb"]
customer_public_subnet_ids  = ["subnet-cccc", "subnet-dddd"]

customer_pg_host       = "your-aurora-pg.xxx.ap-northeast-2.rds.amazonaws.com"
customer_pg_dbname     = "postgres"
customer_pg_secret_arn = "arn:aws:secretsmanager:..."

# 옵션 — 비워도 됨
customer_mysql_host       = ""
customer_mysql_secret_arn = ""
customer_prometheus_url   = ""
customer_msk_cluster_name = ""
customer_log_bucket       = ""

customer_aurora_cluster_id = "your-aurora-cluster"
customer_aurora_writer_id  = "your-aurora-writer"
customer_prom_instance_id  = ""
customer_mysql_db_id       = ""
```

---

## 8. backend.tf 작성

```bash
# 같은 디렉토리 (infra/envs/customer)
ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)

cat > backend.tf <<EOF
terraform {
  backend "s3" {
    bucket         = "dbaops-tfstate-${ACCOUNT_ID}-ap-northeast-2"
    key            = "envs/customer/terraform.tfstate"
    region         = "ap-northeast-2"
    dynamodb_table = "dbaops-tfstate-lock"
    encrypt        = true
  }
}
EOF
```

---

## 9. 1차 apply — ECR repo / Runtime IAM / ECS / ALB / CloudFront 인프라

```bash
cd infra/envs/customer
terraform init
terraform apply -var=streamlit_image_pushed=false
```

`Plan: ~20 to add` 정도 나오면 yes 입력. (MCP Lambda 가 없어 예전보다 리소스가 적다.)

**완료까지 ~5분** (CloudFront 가 가장 느림). 끝나면 ECR repo(agent/streamlit), AgentCore Runtime 실행 역할, ECS cluster, ALB, CloudFront 가 만들어진 상태. Streamlit task 는 아직 없음 (이미지 미push).

```bash
terraform output streamlit_url
# https://dXXXXXX.cloudfront.net  ← 아직 502 (origin 비어있음)
```

---

## 10. 컨테이너 이미지 빌드 + 푸시

```bash
cd ../../..    # repo root

bash scripts/build_agent_image.sh       # AgentCore Runtime 이미지 (10 MCP 서버 내장)
bash scripts/build_streamlit_image.sh   # Streamlit UI 이미지
```

**전체 ~10분** (네트워크/도커 캐시에 따라 다름). agent 이미지는 6개 외부 MCP 서버(pip) +
Node MySQL MCP(npm) 를 함께 설치하므로 첫 빌드가 다소 길다.

각 스크립트는 ARM64 멀티-아키 빌드를 하므로 본인 PC 가 다른 아키여도 buildx 가 자동 처리.

---

## 11. ⚠️ AgentCore Runtime 네트워크 → 분석 대상 SG 인바운드 추가

MCP 서버가 에이전트 컨테이너 안에서 직접 PG/MySQL/Prometheus 에 접속하므로, 분석 대상
SG inbound 에 **AgentCore Runtime 이 나가는 네트워크(VPC/SG)** 를 허용해야 한다 (예전엔
MCP Lambda SG 였다).

- 분석 대상 RDS PG 의 SG → inbound 5432 from `<runtime-sg>` 추가
- 분석 대상 RDS MySQL → inbound 3306 from `<runtime-sg>`
- Prometheus EC2 → inbound 9090 from `<runtime-sg>`
- MSK cluster → inbound 9098 from `<runtime-sg>` (IAM SASL)

```bash
aws ec2 authorize-security-group-ingress \
  --group-id <target-sg> \
  --protocol tcp --port 5432 --source-group <runtime-sg> \
  --region ap-northeast-2
```

> Runtime 의 networkMode 가 `PUBLIC` 이라 고객 VPC 안 자원에 직접 접속이 어려운 환경이라면,
> 분석 대상 엔드포인트가 접근 가능한 경로(공인 엔드포인트 또는 VPC 연결)가 필요하다 — 환경에
> 맞게 클라우드 팀과 조율.

---

## 12. AgentCore Runtime 등록 (MCP 접속 env 주입)

terraform 으로는 못 만드는 영역 (AWS Bedrock AgentCore API). Python 스크립트로.

PG/MySQL/Prometheus/MSK 접속값과 `INFRA_*` 식별자는 **terraform output `mcp_runtime_env`**
(= tfvars 의 `customer_*` 값)에서 자동으로 읽어 Runtime 환경변수로 주입된다. 필요하면
환경변수로 직접 오버라이드할 수 있다:

```bash
cd ../../..    # repo root
pip install boto3 'mcp>=1.0'   # 처음 1회만

export ENV=customer
# (선택) tfvars 와 다르게 덮어쓰고 싶을 때만 export — 보통은 불필요
# export PG_HOST=... PG_SECRET_ARN=... PROMETHEUS_URL=...

python scripts/register_runtime.py
```

스크립트가 하는 일:
1. terraform output 에서 runtime_role_arn / ecr_repository_url / mcp_runtime_env 를 읽음
2. AgentCore Runtime 생성 (이미 있으면 update) — MCP 접속 env + INFRA_* env 주입
3. 빈 값인 접속 env(예: MySQL 없음)는 해당 MCP 서버가 컨테이너 안에서 자동 비활성화

**출력 끝부분의 `agentRuntimeArn` 값을 메모**. 다음 step 에서 사용.

확인:
```bash
aws bedrock-agentcore-control list-agent-runtimes --region ap-northeast-2 --no-cli-pager \
  --query 'agentRuntimes[?agentRuntimeName==`dbaops_customer`].{name:agentRuntimeName,arn:agentRuntimeArn,status:status}'
```

`status: READY` 떨어질 때까지 ~30초 대기.

---

## 13. 2차 apply — Streamlit ECS service 띄우기

```bash
cd infra/envs/customer

RUNTIME_ARN=$(aws bedrock-agentcore-control list-agent-runtimes \
  --region ap-northeast-2 --no-cli-pager --output json \
  | python3 -c "import sys,json;d=json.load(sys.stdin);print(next(r['agentRuntimeArn'] for r in d['agentRuntimes'] if r['agentRuntimeName']=='dbaops_customer'))")

terraform apply \
  -var=streamlit_image_pushed=true \
  -var="agentcore_runtime_arn=${RUNTIME_ARN}"
```

ECS service 1개 + task 1개 가 뜸 (~2분).

```bash
# 상태 확인
aws ecs describe-services \
  --cluster dbaops-customer \
  --services dbaops-customer-streamlit \
  --region ap-northeast-2 --no-cli-pager \
  --query 'services[0].{desired:desiredCount,running:runningCount,events:events[0].message}'
```

`running: 1` 이고 events 가 `(service ...) has reached a steady state` 면 OK.

---

## 15. 접속 URL 확인 + 동작 검증

```bash
terraform output streamlit_url
# → https://dXXXXX.cloudfront.net
```

브라우저로 접속. **첫 로딩 ~30초** (CloudFront 가 origin 첫 cache miss 처리).

확인:
- [ ] 4개 탭 (`🖥️ OS·인프라` `🗄️ DB 성능` `📜 로그` `🧠 단일 에이전트`) 보임
- [ ] `🗄️ DB 성능` 탭 → "PG 활성 세션 보여줘" 같은 질문 입력
- [ ] 도메인 에이전트가 도구 호출 → 응답 받음
- [ ] 검증 카드 (passed) + 리포트 카드 (markdown + 차트) 표시

> **`🧪 시나리오 라이브 모니터` 탭은 PoC 시연용 자원 (ECS scenario generator) 이 customer 환경에 없어 동작하지 않아. 무시하세요.** 분석은 4개 탭으로만.

---

## 16. 트러블슈팅

| 증상 | 확인 / 해결 |
|---|---|
| **CloudFront 502** | `aws ecs describe-services ...` 로 task running 인지. ALB target health 도 (콘솔 → EC2 → Target Groups) |
| Streamlit task 가 STOPPED | `aws logs tail /ecs/dbaops-customer-streamlit --since 10m` 로 컨테이너 로그 확인. `AGENTCORE_RUNTIME_ARN` 미설정이 흔한 원인 — step 13 의 `-var=agentcore_runtime_arn=` 다시 |
| 응답에 "타임아웃" / "도구 호출 실패" | 컨테이너 안 MCP 서버가 RDS 등에 못 닿는 것. step 11 의 SG inbound 추가 |
| `register_runtime.py` 가 권한 에러 | `bedrock-agentcore-control:*` IAM 액션 누락. `docs/CUSTOMER_ONBOARDING.md` 의 `BedrockAgentCore` Sid 적용 |
| Bedrock 호출이 `AccessDeniedException` | IAM policy 의 `bedrock:InvokeModel` / `bedrock:InvokeModelWithResponseStream` 액션 부여 확인. region 도 ap-northeast-2 인지 |
| 이미지 빌드 실패 (linux/arm64 unsupported) | `docker buildx ls` 로 ARM64 builder 확인. Docker Desktop 4.x+ 또는 Linux 의 qemu-user-static 필요 |
| 에이전트 도구 목록이 비어있음 (no tools) | agent 이미지에 MCP 서버 설치가 누락. `scripts/build_agent_image.sh` 재빌드 (pyproject MCP 의존성 + Dockerfile npm 설치 확인) |
| `community-postgres` 가 `KeyError: 'username'` | 고객 secret 이 `{"user":"..."}` 같이 다른 키명. RDS 의 `master_user_secret` 자동 발급 secret 으로 교체하거나 `{"username":"..","password":".."}` 형식으로 재생성 |
| `awslabs-aws-doc` 호출이 timeout | Runtime 이 외부 HTTP(docs.aws.amazon.com) 에 못 나감. Runtime 네트워크 확인 |
| `register_runtime.py` 가 `ModuleNotFoundError` | `pip install boto3 'mcp>=1.0'` 후 재실행 |
| Aurora reader/writer 식별자가 prompt 에 안 보임 | step 7 의 `customer_aurora_writer_id` 등 채웠는지. 빈값이면 LLM 이 사용자에게 물어봄 — 동작은 하지만 UX 나쁨 |

---

## 17. 비용 예측

샌드박스용으로 24시간 켜둘 때 (서울 리전, 2026 Q2 기준 추정):

| 자원 | 월 비용 |
|---|---|
| ALB (Streamlit) | ~$16 |
| CloudFront (저트래픽) | ~$1 |
| ECS Fargate Spot 1 task (0.5 vCPU / 1 GB) | ~$3 |
| AgentCore Runtime (MCP 서버 내장, 호출당) | ?? — 별도 책정 |
| Bedrock Opus 4.7 호출 | 호출당 — 데모 1회 ~$0.05~0.20 |
| ECR storage 2 repo (agent/streamlit) | ~$0.5 |
| **합계 (인프라)** | **~$21/월** + Bedrock 호출 비용 (MCP Lambda 제거로 절감) |

데모 끝나면 step 18 destroy 로 거의 0 으로 회수.

---

## 18. 데모 종료 시 destroy

### 옵션 A — 일시 중단 (재개 가능)

```bash
# Streamlit task 만 0 으로
aws ecs update-service --cluster dbaops-customer --service dbaops-customer-streamlit \
  --desired-count 0 --region ap-northeast-2

# CloudFront disable
aws cloudfront list-distributions --region ap-northeast-2 --no-cli-pager \
  --query 'DistributionList.Items[?Comment==`DBAOps-Agent Streamlit demo`].Id'
# → 그 ID 의 distribution 을 콘솔 또는 CLI 로 disabled
```

### 옵션 B — 완전 삭제

```bash
cd infra/envs/customer
RUNTIME_ARN=$(...)

# 1) Streamlit service 먼저 destroy
terraform destroy \
  -target=module.streamlit \
  -var=streamlit_image_pushed=true \
  -var="agentcore_runtime_arn=${RUNTIME_ARN}"

# 2) AgentCore Runtime — 별도 (terraform 외부). Gateway/Cognito 는 없음.
aws bedrock-agentcore-control delete-agent-runtime \
  --agent-runtime-id <id> --region ap-northeast-2

# 3) 나머지 전체 destroy
terraform destroy \
  -var=streamlit_image_pushed=true \
  -var="agentcore_runtime_arn=${RUNTIME_ARN}"

# 4) ECR repo 안의 이미지 강제 삭제 (force_delete=true 라 자동)

# 5) state 까지 지우려면
aws s3 rb s3://dbaops-tfstate-${ACCOUNT_ID}-ap-northeast-2 --force --region ap-northeast-2
aws dynamodb delete-table --table-name dbaops-tfstate-lock --region ap-northeast-2
```

---

## 19. 다음 단계

- [docs/SERVICE_GUIDE.md](SERVICE_GUIDE.md) — 시스템 아키텍처 자세히
- [docs/EXTERNAL_RESOURCES.md](EXTERNAL_RESOURCES.md) — 외부 리소스 매핑 깊게
- [docs/CUSTOMER_ONBOARDING.md](CUSTOMER_ONBOARDING.md) — IAM 권한 요청서

질문이나 막힘이 있으면 issue 로.
