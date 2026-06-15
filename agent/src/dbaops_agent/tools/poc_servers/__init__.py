"""PoC 특화 도구의 로컬 FastMCP stdio 서버 묶음.

기존 mcp_tools/{rds_pi,msk_metrics,s3_log_fetch,aws_api} Lambda 핸들러의 로직을
그대로 이식해, AgentCore Runtime 컨테이너 안에서 stdio MCP 서버로 직접 구동한다.
각 모듈은 `python -m dbaops_agent.tools.poc_servers.<name>` 로 실행되며
boto3 는 컨테이너(Runtime) IAM 롤 자격증명을 사용한다.
"""
