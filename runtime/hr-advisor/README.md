# HR Advisor MCP (AgentCore Runtime)

HR 임직원 정보를 자연어(text-to-SQL)로 조회하는 IAM 인증 MCP입니다.
데이터는 이미지에 포함된 `hr_data_sample.csv`이며, 호출마다 컨테이너 안의 **읽기 전용 인메모리 SQLite**에
적재해 조회합니다. DB 클러스터·시크릿·Data API 권한이 없고, SQLite authorizer가 SELECT 외 모든 동작
(쓰기, ATTACH, PRAGMA, 확장 로드)을 거부합니다. 한 번에 최대 500행까지 반환하며 5초 안에 끝나지 않는 쿼리는 중단합니다.

`installer.py`가 IAM → Docker/ECR → AgentCore Runtime으로 배포하고, `uninstaller.py`가 Runtime → ECR → IAM을 제거합니다.
포털 전체 설치(`python installer.py --hr-only`)는 이 디렉터리의 installer를 호출하고 `gw-ai-portal` target까지 붙입니다.

> 실제 인사 데이터를 연동하려면 이 구성은 적합하지 않습니다(데이터가 이미지에 들어갑니다).
> 그 경우 읽기 전용 DB 사용자와 호출자별 인가를 갖춘 별도 저장소를 사용하세요.

## Deploy

```bash
python installer.py
# python installer.py --skip-docker-build

python uninstaller.py --yes
```

## Local

```bash
python -m mcp_server_hr_advisor
```

## Config

| 키 / 변수 | 설명 |
|-----------|------|
| `region` / `AWS_REGION` | 리전 |
| `BEDROCK_MODEL_ID` | SQL 생성 모델 (기본 Claude Sonnet) |

## Tools

| Tool | 설명 |
|------|------|
| `query_hr(question)` | 자연어 → SQL 생성 + 읽기 전용 실행 |
| `generate_query(question)` | SQL만 생성 |

`execute_query`(임의 SQL 실행)는 제공하지 않습니다.

## Docker image

`.dockerignore`가 화이트리스트로 런타임 파일만 포함합니다
(`mcp_server_hr_advisor.py`, `hr_text2ql.py`, `hr_schema.json`, `hr_data_sample.csv`,
`config.json`, `requirements.txt`). `installer.py` / `uninstaller.py`는 이미지에 들어가지 않습니다.
