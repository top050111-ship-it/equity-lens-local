# ADR — Equity Lens 비공개 호스팅

## 확인한 기준

- 원격 `main`은 PR #6을 병합한 `df37601dbde527012080ba7fcf50179df172fdf6`이다. 기존 로컬 작업 트리에는 이전 Codex 오류 및 시세 패치의 미커밋 변경이 있고, 새 작업은 이 원격 커밋에서 만든 별도 작업 트리에서 진행한다. [PR #6](https://github.com/top050111-ship-it/equity-lens-local/pull/6)
- 열린 PR #5의 헤드는 `ecba59051afba59aa7f02232a834137d1cb671f8`이다. 단일 소유자 비밀번호와 단일 데이터 디렉터리를 전제로 하므로 계정별 호스팅에 병합하지 않는다. [PR #5](https://github.com/top050111-ship-it/equity-lens-local/pull/5)
- 연결된 계정에서 소유 중인 두 Equity Lens 후보 Site는 Cloudflare 호스트와 `custom` 정책을 사용하고, 두 후보의 `external_visitor_invites_enabled`가 모두 `true`였다. 사용할 Site는 별도 승인 때 결정한다. 게시된 주소에서 미초대 사용자 배제 및 외부 사용자 ID 전달은 스테이징 인수 테스트로 확인한다.
- Sites는 로그인 방문자에게 Site별 안정적인 ID와 이메일을 서버 요청 헤더로 전달한다. Cloudflare Worker ES 모듈을 배포할 수 있고 프로세스의 메모리와 외부 연결에 제약이 있다. 지원 표면에 FastAPI, Python 프로세스나 이 분석용 장시간 실행 큐는 없다.

## 기존 경로와 분리 경계

| 실제 로컬 경로 | 호스팅 경로 |
|---|---|
| `backend/server.py`의 `current_workspace`, `analyze`, `run_job`과 `manual_portfolio.py`의 파일 리비전 | 별도 FastAPI 진입점, 검증된 계정과 DB 트랜잭션 |
| `backend/holdings_cache.py`, `manual_portfolio.py`의 저장본과 스냅샷 | 브라우저에서 최소 열을 선택해 미리보기, 명시적 저장과 리비전 비교 |
| `broker.value_snapshot`, `research_runtime.refresh_public_prices`, `price_history.py` | 기존 평가 코드를 재사용. 초기 호스팅은 입력 평가와 합성 데이터 제공자로 검증 |
| `portfolio_scenarios.calculate_scenarios`, `research_runtime.run_technical_agent` | 동일 계산기에 제한된 검증 자료와 합성 가격 이력 전달 |
| `research_runtime.collect_research`, `deep_research.run_deep_research`, `agents.Model`, `model_runtime.generate` | 계정별 작업 큐에서 기존 심층 파이프라인과 검증을 재사용. 로컬 제공자 호출 경로 대신 주입한 모의 제공자 사용 |
| `app.py`와 `research_render.py`의 보고서 조립, `server.selected_report_file`과 Markdown 다운로드 | 계정 소유 리포트 행과 소유자 검사 후 내보내기. `latest_report`, 개인 키와 로컬 데이터 디렉터리를 읽지 않음 |

## 결정

| 후보 | 실행, 인가, 복구, 운영 |
|---|---|
| Sites Worker와 D1만 사용 | Sites 로그인과 저장은 가능. 기존 Python 분석을 옮기고 별도 장시간 실행을 설계해야 해 이번 경로에 부적합 |
| Sites React와 동일 출처 프록시, 별도 FastAPI·워커·관리형 PostgreSQL | **채택.** 로그인은 Sites가 관리. API와 워커는 독립 실행하며 DB가 작업과 보고서를 보존. 두 프로세스와 DB 비용 및 운영 필요 |
| 별도 클라우드의 React·FastAPI, 관리형 OIDC와 이메일 허용 목록 | Sites 초대나 신원 전달 인수가 실패할 경우의 비공개 대안. 별도 HTTPS 주소와 인증 관리자 필요. 공개 접근으로 전환하지 않음 |

브라우저는 Sites와 같은 출처에만 앱 요청을 한다. Worker는 Sites 인증 헤더를 사용해 짧은 수명의 서버 간 서명 증명을 만든다. 브라우저가 보내는 인가 헤더를 전달하지 않는다. FastAPI는 증명 발행자, 대상, 만료, 메서드와 경로를 검증하고, 사이트 접속과 별도로 초대 회원과 폐기 가능한 앱 세션을 확인한다. 비공개 행은 인증된 계정의 내부 ID로 조회한다. 출처 확인은 쓰기 요청에 대한 추가 경계다.

작업 큐는 포트폴리오 입력과 기본 보고서를 고정한다. 재시작으로 전송 여부가 확실한 대기 작업은 다시 처리할 수 있다. 청구가 불확실한 호출은 보수적으로 예산을 잡아 둔 뒤 운영자가 청구 자료로 정산한다. 개인 데이터와 키는 독립된 경계에 둔다. 브라우저 키 보관함은 기기별 기능이며 서버 DB, 로그, 큐, 모델에 연결되지 않는다.
