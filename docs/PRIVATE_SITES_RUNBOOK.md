# Equity Lens 비공개 호스팅 운영 초안

기준과 설계는 [호스팅 ADR](PRIVATE_SITES_ADR.md)에 있습니다. 이 브랜치는 최초 합성 인수용입니다. 운영 모드는 현재 승인된 소형·심층 제공자가 없으므로 AI를 비활성화합니다. 입력 평가와 기본 보고서는 독립해서 작동합니다.

## 합성 모드 재현

Python 3.12와 Node 24, pnpm 11을 준비합니다. 이 명령은 로컬 앱과 별도 DB 및 실행 진입점을 사용합니다.

```sh
python3 -m venv .venv-hosted
.venv-hosted/bin/python -m pip install -r backend/hosted/requirements.txt -r backend/requirements-dev.txt
(cd frontend && pnpm install --frozen-lockfile)
node deployment/sites/build.mjs
node deployment/sites/dev.mjs
```

[합성 실행 주소](http://127.0.0.1:5173/)의 합성 계정 선택에서 `owner` → **내 공간 열기** → **서비스 관리**로 이동합니다. `alice@example.test` 및 `bob@example.test`의 앱 초대 코드를 발급하고, **모의 AI 시작**을 눌러 필요 계정의 심층 권한을 설정할 수 있습니다. 다른 브라우저 프로필에서 `alice`와 `bob`으로 로그인해 해당 코드를 쓰고, `visitor`에 코드가 없어 입장할 수 있는 데이터 화면이 없는지 확인합니다. 이 모드는 테스트 주소에 코드를 발급할 수 있으며 메일을 보내지 않습니다.

기본 시세 시나리오를 모두 보고 싶으면 합성 종목 `FAMALPHA` (NASDAQ/USD), `FAMBETA` (NYSE/USD), `010009` (KOSPI/KRW)만 사용합니다. 일반 종목을 입력하면 수기 값으로 기본 보고서가 생성되고 시나리오는 확보된 이력에 따라 계산 불가로 표시됩니다.

### 파일 가져오기

- 기존 `frozen_portfolio.json`, `latest_portfolio.json`, 수기 `manual/portfolio.json`의 보유 스냅샷 또는 이 앱의 포트폴리오 `data`를 읽습니다. 보고서만 담긴 기존 JSON은 로컬 앱의 보고서 기능에서 확인합니다.
- CSV에는 `market,symbol,currency,as_of`가 필요합니다. 이어서 `quantity,price`와 USD 종목의 `usd_krw`, 또는 `value_krw`, 또는 전체 합이 100인 `weight_pct`를 사용합니다. 같은 기준일과 동일 평가 방식으로 맞춥니다.
- 브라우저가 파일의 최대 256KB와 30개 종목까지만 읽어 필요한 필드로 투영합니다. 미리보기에서 취소하거나 서버 검증이 실패하면 기존 저장본을 계속 사용합니다. 저장 시 서버에서 리비전과 값, 시장·통화를 다시 검증합니다.

## 검증 명령

```sh
(cd backend && ../.venv/bin/python -m unittest discover -s tests -q)
(cd backend && ../.venv-hosted/bin/python -m unittest hosted.tests.test_hosted -q)
frontend/node_modules/.bin/tsc -p frontend/tsconfig.hosted.json
node frontend/tests/contracts.mjs
node --experimental-transform-types --test frontend/tests/hosted-contracts.mjs deployment/sites/tests.mjs
(cd backend && ../.venv-hosted/bin/python -m hosted.benchmark --samples 8)
```

전용 루프백 테스트 PostgreSQL이 있으면 `EQUITY_HOSTED_TEST_DATABASE`에 접속 문자열을 설정하고 같은 호스팅 테스트를 실행합니다. 테스트는 매번 새 합성 스키마를 만들고 해당 스키마만 정리합니다.

브라우저 실행에는 테스트 환경에 Playwright와 Chromium이 필요합니다. 별도의 테스트 도구 폴더에 `npm install --prefix <테스트 도구 폴더> playwright` 후 `NODE_PATH`를 해당 폴더의 `node_modules`로 설정하거나 이미 설치된 Playwright를 사용합니다. `EQUITY_CHROMIUM`을 지정하지 않으면 Playwright가 설치한 Chromium을 사용합니다.

```sh
EQUITY_HOSTED_SCREENSHOTS="$PWD/synthetic-screens" node deployment/sites/browser-test.mjs
```

Chromium 검사는 로컬 합성 서버, 임시 DB와 새 브라우저 컨텍스트를 직접 관리합니다. 외부 Site나 실계정 세션은 사용하지 않습니다.

Codex Cloud의 본인용 HTTP 미리보기에서 합성 앱을 열 때는 미리보기 포트의 공개 호스트를 `CODEX_PREVIEW_HOST`로 런처에 전달합니다. 앱은 그 주소를 브라우저의 HTTPS 출처로 사용합니다. 일반 로컬 검증에서는 `http://127.0.0.1:5173`을 사용하고, 합성 앱을 다른 검증 프록시에서 열 때는 `dev.mjs --origin <브라우저 출처>`를 사용할 수 있습니다.

## 승인 후 스테이징 준비

1. 사용할 Site와 외부 **Viewer** 접근을 승인합니다. 대상 Site의 외부 초대 지원을 다시 읽고, **custom** 이메일 지정으로 초대합니다. 앱 초대 코드는 그와 별도로 발급합니다. 계정의 외부 초대가 허용되지 않으면 이메일 허용 목록과 관리형 OIDC를 지원하는 별도 클라우드 주소를 선택합니다.
2. 클라우드 API·워커와 관리형 PostgreSQL의 지역, 운영 주체, 보존 정책과 비용을 승인합니다. 두 프로세스는 같은 DB를 사용합니다. 연결은 `postgresql+psycopg://…?sslmode=verify-full`과 검증 가능한 CA를 사용합니다. `deployment/hosted/Dockerfile`, `compose.yaml`, `env.example`로 API와 워커를 준비합니다. 호스트 HTTPS와 인바운드 제약은 플랫폼에 설정합니다.
3. API 시작 전에 `python -m hosted.worker init-db`를 스키마 관리 역할로 한 번 실행합니다. API와 워커에 필요한 데이터 권한만 부여합니다. API는 `uvicorn hosted.app:create_app --factory --host 0.0.0.0 --port 8000 --no-access-log`, 워커는 `python -m hosted.worker run`으로 독립 실행합니다. 모의 분석 스테이징에서는 합성 DB·계정과 `EQUITY_HOSTED_ENV=staging`, `EQUITY_HOSTED_PROVIDER=mock`을 사용합니다. 실제 운영은 `production`, `disabled`로 시작합니다.
4. 승인된 Site ID로 `node deployment/sites/build.mjs --project-id <승인한 프로젝트 ID>`를 실행합니다. `deployment/sites/dist/server/index.js`에 React 빌드와 Cloudflare Worker를 넣고, Site의 호스팅 매니페스트를 생성합니다. `dev.mjs`와 합성 DB는 배포 산출물에 없습니다. 실제 Worker 런타임에 `EQUITY_HOSTED_API_ORIGIN`, `EQUITY_SITES_ISSUER`, `EQUITY_SITES_BRIDGE_SECRET`을 비밀 설정으로 넣습니다. API에 같은 발행자와 공유 비밀을 설정합니다. 소스나 앱 브라우저에는 값을 넣지 않습니다.
5. Worker가 실제로 신뢰할 수 있는 Sites 디스패치 뒤에서만 호출되며 방문자 헤더가 플랫폼에서 부여되는 것을 확인합니다. 정해진 Site 호스트, TLS, 짧은 증명과 HttpOnly 앱 세션을 확인합니다. Worker 우회 라우트와 브라우저의 직접 API 호출로 사용자 데이터를 받을 수 없어야 합니다. 외부 로그인 헤더 전달 또는 격리 인수에 실패하면 그 Site의 데이터 기능을 활성화하지 않습니다.
6. 사용자 Mac과 VS Code를 끈 채 다른 기기에서 두 합성 초대 계정으로 접근합니다. 각각 파일 확인 → 기본 보고서 저장 → 재접속 후 열기 → 내보내기 → 삭제를 확인합니다. 세 번째 미초대 계정은 Site와 앱에 들어가지 못해야 합니다. 각 계정에서 다른 계정의 저장물·작업을 읽거나 바꾸거나 삭제할 수 없는지 확인합니다.
7. Provider·시세 장애, 재시작, 백업 복원, 세션·초대 철회, 요약·심층 쿼터 경합과 청구 미확정 정산 인수를 마칩니다. 이후 기본 → 서비스 전용 소형 모델 → 허용 계정 심층 순서로 운영을 승인합니다.

### 배포 인수 체크리스트 (단계 1, 실행은 소유자 승인 후)

아래는 실행 가능한 인수 절차다. 각 항목은 합성 계정으로 확인하고, 결과를 날짜·확인자와 함께 기록한다. 하나라도 실패하면 데이터 기능을 켜지 않는다.

- [ ] **Site 선택·Viewer 초대**: 사용할 Site를 정하고 외부 Viewer를 custom 이메일로 초대한다. 미초대 계정으로 Site 주소에 접속해 로그인 화면 너머로 들어가지 못하는지 확인한다.
- [ ] **Worker 신원 헤더 신뢰 검증** (아래 절차 전체 통과 필수)
- [ ] **API·워커·관리형 PostgreSQL 배포**: 지역·운영 주체·보존·비용을 승인하고, `sslmode=verify-full` 연결과 플랫폼 비밀 설정을 확인한다. 레포·브라우저에 비밀값이 없는지 검색한다.
- [ ] **init-db와 권한 분리**: 스키마 관리 역할로 `python -m hosted.worker init-db`를 1회 실행한다(마이그레이션이 순서대로 적용되고 `schema_migrations`에 버전이 기록되는지 확인). API·워커 역할에는 DML 권한만 부여하고 DDL 권한이 없는지 확인한다.
- [ ] **합성 계정 인수**: 합성 계정 2개(초대 수락 시 약관 동의 기록 확인 → 포트폴리오 저장 → 기본 보고서 → 내보내기 확인 절차 → 삭제와 백업 잔존 고지 확인)와 미초대 1개(입장 불가)로 격리를 확인한다. 서로의 저장물·보고서·작업을 읽거나 지울 수 없어야 한다.
- [ ] **감사 로그 확인**: 관리자 화면에서 초대 발급/철회, 멤버 철회, AI 스위치, 계정 삭제, 내보내기 기록이 남고 포트폴리오·종목·토큰이 없는지 확인한다.
- [ ] **속도 제한 확인**: 초대 코드 오입력을 반복해도 점진 지연만 걸리고 올바른 코드가 잠기지 않는지, 내보내기 반복 시 429와 실제 대기 시간(`Retry-After`)이 오는지 확인한다.
- [ ] **API 단일 인스턴스 전제**: 초대/세션 점진 지연(`AttemptLimiter`)과 내보내기·기본 보고서 속도 제한(`SlidingWindowLimiter`)은 프로세스 메모리 상태다. API는 **인스턴스 1개·uvicorn 워커 1개**로만 배포한다(위 실행 명령의 기본값). 인스턴스나 워커를 늘리면 제한이 그 배수만큼 느슨해지고 지연 큐도 공유되지 않으므로, 수평 확장 전에 제한 상태를 DB나 Redis 같은 공유 저장소로 옮기는 변경을 먼저 배포한다. 워커 프로세스는 이 제한을 쓰지 않으므로 별도 실행해도 무방하다. 재시작하면 제한 상태가 초기화되는 점도 운영 기록에 남긴다.
- [ ] **백업 복원 리허설**: 격리 환경에 백업을 복원하고, 백업 이후의 삭제·철회 기록을 다시 적용한 뒤에만 트래픽을 붙이는 절차를 실제로 수행해 본다. 백업 만료 기간(기본 제안 7일)이 제공처에서 강제되는지 확인한다.
- [ ] **약관 문구 확정**: 약관·개인정보·면책 초안(`backend/hosted/terms.py`, 버전 표기)을 소유자가 확인하고, 보유·백업 기간 수치를 실제 제공처 정책과 맞춘 뒤 버전을 올려 재배포한다.

#### Worker 신원 헤더 신뢰 검증 절차

신원 헤더(`oai-authenticated-user-id`, `oai-authenticated-user-email`)는 Sites 디스패치가 부여할 때만 신뢰한다. 아래를 모두 확인한다.

1. **헤더 직접 주입 차단**: Site 주소를 거치지 않고 Worker 주소(또는 API 주소)에 신원 헤더를 직접 넣어 호출한다. 401이어야 한다. 브라우저 개발자 도구나 curl로 `oai-authenticated-user-email`을 임의 값으로 바꿔 Site 주소를 호출해도, 플랫폼이 헤더를 덮어써 본인 계정으로만 동작해야 한다.
2. **API 직접 호출 차단**: API 오리진에 신원 헤더만으로, 또는 위조한 Bearer 토큰으로 `/api/hosted/session`을 호출한다. 서명 검증 실패로 401이어야 한다. API 인바운드는 Worker에서만 닿도록 플랫폼에서 제한한다.
3. **클라이언트 IP 헤더 확인**: 속도 제한용 IP 해시는 게이트웨이가 `cf-connecting-ip`를 HMAC해 만든다. 클라이언트가 이 헤더를 직접 넣어 보낼 수 있는지(플랫폼이 덮어쓰는지) 확인하고, 주입이 가능하면 IP 제한은 보조 수단으로만 취급한다고 기록한다(계정 기준 제한이 본선이다).
4. **우회 라우트 확인**: Worker를 거치지 않는 정적 자산·API 경로, 쿼리 문자열, 다른 오리진에서의 쓰기 요청이 각각 차단되는지 확인한다.

### 계정 데이터와 운영 절차

- 활성 DB에서 계정 탈퇴 시 포트폴리오와 내 보고서·스냅샷·세션을 트랜잭션으로 삭제합니다. 계정 없이 남겨야 하는 진행 작업의 임대와 최소 비용 원장에는 이메일·종목·보고서 본문을 남기지 않습니다. 작업 종료 시점까지는 동시 실행·청구 정산을 계속 적용합니다.
- 관리자 화면은 이메일, 가입 상태, 심층 권한, 큐 및 비용 합계만 표시합니다. 초대 철회와 앱 로그아웃은 저장 데이터 접근과 해당 작업을 차단합니다. Sites Viewer 부여·회수는 Site에서 승인된 운영 절차로 함께 처리합니다.
- 세션 최대 8시간, 초대 24시간, 미실행 작업 대기 최대 1시간입니다. 워커가 대기 만료, 임대 만료, 만료 세션을 정리합니다. 미사용 만료 초대는 7일 후, 종료 작업 기록은 90일 후, 정산 완료 비용 원장은 400일 후 정리합니다. 계정 삭제 후 남는 비용 원장에는 계정 ID가 없습니다. 청구 미확정 예약은 보유하고 청구 확인 후에만 `python -m hosted.worker reconcile-confirmed-charge <job-id> <확인한 추가 microUSD>`를 사용합니다.
- 초기 백업 제안은 암호화된 PITR 7일, 접근은 승인된 운영자만, 장기 별도 스냅샷은 보존 대상에서 제외입니다. 삭제된 데이터는 라이브 DB에서 즉시 사라지고 기존 백업은 최대 7일 내 만료되도록 설정합니다. 운영 시작 전에 제공처가 기간을 강제하는지 확인하고, 복원은 격리한 뒤 백업 이후 삭제/철회 기록을 다시 적용한 후에만 트래픽을 붙입니다. 백업과 복원에 대한 실제 정책은 제공처 선택 시 승인 사항입니다.
- 브라우저 FRED 보관함은 PBKDF2-SHA-256 600,000회와 무작위 salt, AES-GCM 256 및 매 암호화마다 새 IV를 사용합니다. 계정별 암호문만 기기 저장소에 둡니다. 로그아웃·계정 전환·5분 유휴·수동 잠금에 키 참조를 지웁니다. 다른 기기, 주소 또는 브라우저 프로필의 보관함은 각 기기에서 삭제합니다. 브라우저가 해제 상태에서 침해되면 평문이 노출될 수 있습니다. 기기 동기화나 문구 복구 기능은 없습니다.

### 제공처별 활성화 조건

| 제공처 | 현재 동작과 승인 전 확인 |
|---|---|
| SEC EDGAR | 공개 상태 카드와 서비스 식별자, PostgreSQL 공유 250ms 요청 간격을 사용하는 전송 어댑터를 준비했습니다. 현재 실요청은 연결하지 않습니다. 식별자, fair access, 캐시와 재표시 범위를 확인합니다. [SEC EDGAR](https://www.sec.gov/search-filings/edgar-application-programming-interfaces) |
| FRED | 브라우저 모의 키만 지원합니다. 승인 시 직접 호출 CORS, 사용자별 키, 시계열 이용·캐시·표시 조건과 정확한 CSP를 검증합니다. [FRED API 약관](https://fred.stlouisfed.org/docs/api/terms_of_use.html) |
| OpenDART | 상태 카드와 기기 내 합성 응답만 제공합니다. 브라우저 직접 호출과 약관이 허용될 때 실키를 검토합니다. [OpenDART](https://opendart.fss.or.kr/) |
| 토스증권 | 파일 가져오기만 사용합니다. 실제 인증은 토스가 강제하는 주문 불가 조회 권한, 이용 조건과 직접 호출 지원을 확인한 뒤 별도 검토합니다. [토스증권 Open API](https://openapi.tossinvest.com/) |
| 주가·환율·뉴스 | 호스팅에서 외부 제공처를 초기 비활성화합니다. 출처별 이용, 조회 한도, 캐시, 표시·재배포 권한을 확인합니다. Cloud에서 이번에도 Yahoo·네이버 요청은 프록시 403으로 차단되었습니다. |
| 서비스용 모델 | 승인된 서버 API 프로젝트/키에만 연결합니다. 공급자 보관·삭제·지역·모델별 한도와 실제 사용량 회신을 확인합니다. 학습 미사용과 미보관은 별개입니다. [OpenAI API 데이터 관리](https://developers.openai.com/api/docs/guides/your-data) |
| 사용자 모델 키, 자체 모델 | 향후 로드맵. 이번 서버의 모델 호출은 모의 어댑터만 제공하며 실제 키 입력과 공개 모델 런타임을 활성화하지 않습니다. |

### 예산과 예시

기본 리포트의 모델 비용은 0입니다. 모의 정책은 계정당 UTC 일 4건·월 30건, 전체 동시 2건을 적용하며 계정·서비스 일월 비용 상한도 각각 적용합니다. 모의 예약 상한은 요약 $0.002, 심층 $0.15입니다. 요약 1회, 심층 최대 8종목·40문서·36모델 호출·180초입니다. 큐에서는 호출 전 최대액을 예약하고 실제 확인된 사용량으로 정산합니다. 실제 운영 상한과 정책은 별도 승인합니다.

아래는 **요약 $0.002, 심층 $0.05**의 계획 가정을 적용한 월간 모델 비용입니다.

| 월간 건수 | 요약 100% | 요약 80% / 심층 20% | 요약 50% / 심층 50% |
|---:|---:|---:|---:|
| 10 | $0.020 | $0.116 | $0.260 |
| 50 | $0.100 | $0.580 | $1.300 |
| 100 | $0.200 | $1.160 | $2.600 |

10% 재시도 예비비를 별도로 잡으면 80/20 예시에서 각각 $0.012, $0.058, $0.116입니다. 승인되거나 청구 확인된 재시도만 계산합니다. 현재 외부 모델 도구 비용은 0입니다. 향후 데이터 라이선스, 호출 도구 비용은 공급처별 별도입니다. 클라우드 인프라는 계획용으로 API $5–15, 워커 $5–20, 관리형 DB $15–45, 합계 월 $25–80을 가정합니다. 선택한 리전과 백업·트래픽·ChatGPT 플랜 비용은 견적에서 별도 확인합니다.
