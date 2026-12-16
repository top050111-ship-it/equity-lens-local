# 개인 웹 앱 배포

Equity Lens를 HTTPS 호스트 한 곳에서 실행하면 브라우저만으로 종목 입력, 평가액 갱신과 보고서 확인을 할 수 있습니다. 호스트에는 Python 서버와 영구 저장소가 필요합니다. 저장소의 Dockerfile은 Python 서버와 빌드된 프런트엔드를 하나의 이미지로 실행합니다.

## 호스트 설정

| 설정 | 값 |
|---|---|
| 이미지 | 저장소 최상위 `Dockerfile`에서 빌드 |
| 인스턴스 | 1개. 웹과 분석 작업은 같은 서버에서 실행 |
| 서비스 포트와 상태 확인 | 컨테이너 `8000`, `GET /api/health` |
| HTTPS 종료 | 호스팅에서 제공하는 TLS를 사용 |
| `EQUITY_WEB_ORIGIN` | 호스트의 실제 HTTPS 출처. 예시 `https://equity.example` |
| `EQUITY_WEB_PASSWORD` | `python3 -c 'import secrets; print(secrets.token_urlsafe(32))'`로 생성해 호스트의 비밀 설정에 저장 |
| 데이터 볼륨 | 컨테이너의 `/var/lib/equity-lens`에 영구 디스크 연결. 컨테이너 사용자 UID `10001`에 쓰기 허용 |

배포한 HTTPS 주소의 첫 화면에서 로그인하면 리서치 대시보드가 열립니다. 이곳에서 기존 계좌·저장 자료, 수기 포트폴리오, 데이터 연결, 네 가지 분석과 보고서 내보내기로 이동할 수 있습니다. 가상 시연의 경로는 `/demo`입니다.

데이터 연결에서 `frozen_portfolio.json` 또는 수량·가격·환율이 포함된 `latest_portfolio.json`을 가져오면 저장 포트폴리오 모드의 새 분석에 사용합니다. 이전 보고서를 보려면 기존 `reports` 폴더의 JSON을 함께 가져오세요. 수기 포트폴리오의 편집 가능한 저장본과 해당 보고서 폴더를 통째로 옮길 때는 `manual/portfolio.json`과 같은 식별자의 보고서 하위 폴더를 새 서버의 데이터 디렉터리에 복사할 수 있습니다.

## 시세와 분석 설정

수기 수량의 평가와 시세 갱신은 모델 키 없이 사용할 수 있습니다. Yahoo Finance 시세에 접속하려면 호스트에서 `query1.finance.yahoo.com`에 연결할 수 있어야 합니다. `TOSS_CLIENT_ID`, `TOSS_CLIENT_SECRET`을 호스트에 설정하면 수기 수량을 그대로 두고 토스 시세와 환율을 우선 조회합니다. 공개 시세는 시장과 제공자별로 지연될 수 있습니다.

보고서를 생성하려면 서버에서 쓸 모델을 설정합니다. Responses API를 사용하면 호스트 비밀 설정에 `OPENAI_API_KEY`를 넣고 `LLM_BACKEND=openai`, `LLM_MODEL`을 지정하세요. 서버에서 Codex CLI 설치와 ChatGPT 로그인 또는 Ollama 실행을 관리하는 환경이라면 각각 `LLM_BACKEND=codex` 또는 `LLM_BACKEND=ollama`로 설정합니다. 실계좌를 읽으려면 호스트에 토스 인증 정보를 설정하고 `EQUITY_HOLDINGS_MODE=live`를 선택하세요. SEC·DART·FRED 자료 수집은 프로젝트 README의 수집 설정을 따릅니다. [모델 및 수집 설정](../README.md#2-모델수집-설정)

웹 모드는 비밀번호로 보호된 단일 소유자 작업 공간입니다. 외부 접속 URL에 실사용 계좌를 연결하기 전에 [보안 및 데이터 처리](../SECURITY.md)를 참고하세요.
