# HR Advisor MCP (AgentCore Runtime)

Aurora PostgreSQL에 적재된 HR 임직원 정보를 자연어(text-to-SQL)로 조회하는
IAM 인증 MCP입니다. `installer.py`가 IAM → Docker/ECR → AgentCore Runtime으로
배포하고, `uninstaller.py`가 Runtime → ECR → IAM을 제거합니다.

포털 전체 설치(`python installer.py --hr-only`)는 Aurora 생성·CSV 적재 후
이 디렉터리의 installer를 호출하고, `gw-ai-portal` target까지 붙입니다.
제거는 `python uninstaller.py`가 이 uninstaller와 Aurora를 함께 지웁니다.

## Deploy

```bash
# MCP Runtime만 (Aurora 키가 config.json 에 있어야 함)
python installer.py
# python installer.py --skip-docker-build

# 제거 (Aurora 는 유지)
python uninstaller.py --yes
```

## Local

```bash
# installer가 만든 값을 담은 config.json 필요
# 또는: export AURORA_CLUSTER_ARN=... AURORA_SECRET_ARN=... AURORA_DATABASE=hrdb
python -m mcp_server_hr_advisor
```

## Runtime env / config.json

| 키 / 변수 | 설명 |
|-----------|------|
| `hr_aurora_cluster_arn` / `AURORA_CLUSTER_ARN` | Aurora cluster ARN |
| `hr_aurora_secret_arn` / `AURORA_SECRET_ARN` | Secrets Manager master secret ARN |
| `hr_aurora_database` / `AURORA_DATABASE` | DB 이름 (기본 `hrdb`) |
| `hr_aurora_cluster_id` | Cluster identifier |
| `region` / `AWS_REGION` | 리전 |
| `BEDROCK_MODEL_ID` | SQL 생성 모델 (기본 Claude Sonnet) |

## Tools

| Tool | 설명 |
|------|------|
| `query_hr(question)` | 자연어 → SQL 생성 + Aurora 실행 (권장) |
| `generate_query(question)` | SQL만 생성 |
| `execute_query(sql)` | SELECT/WITH만 Aurora Data API로 실행 |

## Docker image

`.dockerignore`가 화이트리스트로 런타임 파일만 포함합니다
(`mcp_server_hr_advisor.py`, `hr_text2ql.py`, `hr_schema.json`, `config.json`,
`requirements.txt`). `installer.py` / `uninstaller.py`는 이미지에 들어가지 않습니다.
