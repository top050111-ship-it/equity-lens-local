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

배포한 HTTPS 주소의 `/portfolio/manual`에서 로그인한 뒤 보유 종목을 입력하세요. 보유 현황은 `/dashboard`에서 확인합니다. 기존 수기 포트폴리오를 옮길 때는 백업한 `manual/portfolio.json`과 같은 식별자의 보고서 하위 폴더를 새 서버의 데이터 디렉터리에 복사하면 됩니다.

## 시세와 분석 설정

수기 수량의 평가와 시세 갱신은 모델 키 없이 사용할 수 있습니다. Yahoo Finance 시세에 접속하려면 호스트에서 `query1.finance.yahoo.com`에 연결할 수 있어야 합니다. `TOSS_CLIENT_ID`, `TOSS_CLIENT_SECRET`을 호스트에 설정하면 수기 수량을 그대로 두고 토스 시세와 환율을 우선 조회합니다. 공개 시세는 시장과 제공자별로 지연될 수 있습니다.

보고서를 생성하려면 서버에서 쓸 모델을 별도로 설정합니다. Responses API를 사용하면 호스트 비밀 설정에 `OPENAI_API_KEY`를 넣고 `LLM_BACKEND=openai`, `LLM_MODEL`을 지정하세요. SEC·DART·FRED 자료 수집은 프로젝트 README의 수집 설정을 따릅니다. [모델 및 수집 설정](../README.md#2-모델수집-설정)

웹 모드는 비밀번호로 보호된 단일 소유자 작업 공간입니다. 외부 접속 URL에 실사용 계좌를 연결하기 전에 [보안 및 데이터 처리](../SECURITY.md)를 참고하세요.
