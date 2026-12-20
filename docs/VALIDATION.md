# 검증 기록

## 현재 기준선 · 2026년 12월 20일 KST 실측

아래 수치는 2026-12-20 심층 분석 후속 수정(PR 1~5 묶음)과 초대 단계 1·1.5를 적용한
작업 트리에서 합성 데이터만으로 실측한 현재 기준선입니다. 이 문서의
그 아래 기록(v2.0 이하)은 당시 수치의 역사 기록이며 현재 개수가
아닙니다.

| 검증 | 결과 |
|---|---|
| 백엔드 회귀 검사 | 490개 통과 (`cd backend && python -m unittest discover -s tests`) |
| 호스팅 백엔드 검사 | 40개 통과 (`python -m unittest discover -s hosted/tests -t .`, 합성 SQLite) |
| 프런트엔드 계약 검사 | 28개 단언 통과 (`node frontend/tests/contracts.mjs`) |
| 호스팅·Sites 계약 검사 | 19개 통과 (`node --experimental-transform-types --test frontend/tests/hosted-contracts.mjs deployment/sites/tests.mjs`) |
| 타입 검사 | 로컬·호스팅 모두 통과 (`tsc --noEmit`, `tsc --noEmit -p tsconfig.hosted.json`) |
| 빌드 | 로컬·공개·호스팅 빌드 통과 (`vite build`, `vite build --mode public --outDir dist-public`, `vite build --config vite.hosted.config.ts`). CI가 커밋된 `dist`/`dist-public` 신선도를 강제합니다. `dist-hosted`는 gitignore 대상이고 패키징 때 `deployment/sites/build.mjs`가 다시 빌드하므로 커밋본 신선도가 아니라 CI 호스팅 빌드 성공(`hosted.html` 생성 포함)을 게이트로 둡니다 |
| doctor | 파일 31개·의존성 7개 점검 통과 (`python backend/doctor.py`). httpx는 테스트 전용, yfinance는 미사용이라 요구하지 않습니다 |

자동 테스트는 실제 모델 호출, 실제 계좌, 외부 제공자의 실시간 응답을
포함하지 않습니다. 실모델 어댑터와 실데이터 수집 연결, 실배포는 아직
없으며 합성·모의 경로만 검증됐습니다.

## v2.0 (역사 기록)

| 검증 | 결과 |
|---|---|
| 백엔드 회귀 검사 | 347개 통과. 개인 API의 공개 모드 차단, 로컬 호스트 및 출처 경계, Codex 로그인·환경 격리, 가격 이력 대체 경로, 선택 재검토를 포함합니다. |
| 첫 종합 분석 | 공식 공시가 기업 분석의 기존 인용에 없어도 새 보고서에서 근거로 사용되는 경우와 검토에 실패한 후보가 제외되는 경우를 재현했습니다. |
| 프런트엔드 | TypeScript 검사, 데이터 계약 검사 13개, 로컬·공개 화면 빌드 통과. |

백엔드 회귀 검사에는 저장 자료와 모의 응답을 사용했습니다. 실제 토스 계좌, Codex 실호출과 외부 제공자의 실시간 가격 이력은 이 검증 범위에 포함되지 않습니다.

## v1.6.0 · 2026년 12월 7일 KST

| 검증 | 결과 |
|---|---|
| Python 회귀 검사 | 310개 통과. 원본 테스트 280개와 신규 테스트 30개 |
| 프런트엔드 | TypeScript와 데이터 계약 5개 통과. 로컬·공개용 화면 빌드 성공 |
| Chromium 실제 클릭 | 데스크톱 및 모바일에서 수기 추가·수정·삭제, ETF 선택, 중복 오류, 저장 후 화면 전환, 재시작 후 유지 확인 |
| 국내·미국 혼합 입력 | 150,000원씩 보유한 예시의 총액 300,000원과 비중 50%씩 확인 |
| 수기 분석 경로 | 토스·OpenAI 키 없이 기존 CLI의 저장 수량 평가를 실행. 분석 버튼은 저장본의 식별자를 사용하며 API 키 설정 누락을 화면에 표시 |
| 보고서 화면 | 저장된 로켓랩 실측 결과를 수기 분석 요청에 연결해 부분 완료 표시, 재무표, 원문 보기, Markdown 다운로드 확인 |
| 시연 경로 | 공개 시연에서 수기 입력 화면과 보유 내역 API의 접근 제한 확인 |
| OpenAI Responses | 모의 응답으로 기업·거시·종합 생성과 근거 검토 전체, JSON 스키마, 출력 제한, 응답 거부·잘림, 추론·캐시 포함 비용 집계 확인 |

### 로켓랩 첫 비교

공개 자료 기준일은 2025년 11월 10일입니다. SEC 원문에서 3개월 매출 155,080,000 USD와 9개월 누적 매출 422,147,000 USD를 서로 다른 기간의 표로 확인했습니다. 회사 발표에서 뉴트론 첫 발사가 자격시험과 인수 절차 완료를 전제로 한다는 점도 확인했습니다. [SEC 재무표](https://www.sec.gov/Archives/edgar/data/1819994/000181999425000021/R4.htm) · [로켓랩 실적 발표](https://investors.rocketlabcorp.com/news-releases/news-release-details/rocket-lab-announces-third-quarter-2025-financial-results-posts)

개발 중 로컬 실행에서 관측 횟수를 경과 일수로 바꾸거나 시험과 첫 발사의 순서를 뒤집은 문장이 나왔습니다. 원문 구절과 문자열이 일치해도 Space Systems의 매출로 발사 활동 증가와 시험 성공을 뒷받침할 수 없음을 추가 확인했습니다. 해당 오류를 재현하는 테스트를 추가했고, 원문 근거가 확인되지 않으면 이런 해석을 보고서에서 보류합니다.

최종 로컬 실측은 Ollama 0.11.10의 qwen3:4b Q4_K_M에서 4회 호출, 입력 4,232토큰, 출력 1,046토큰입니다. 추론 토큰은 별도 집계되지 않았으며 API 이용료는 0달러입니다. 모든 모델 논점이 근거 검토에서 보류되어 재무표와 원문만 남은 부분 완료 보고서입니다. 로컬 결과의 다섯 항목을 원문과 대조했고 근거를 평가 파일에 남겼습니다.

원문 대조 기록과 두 모델의 공통 평가 항목은 [비교 결과](../examples/verification/pilot/comparison.md)와 [로컬 보고서](../examples/verification/pilot/ollama/report.md)에 있습니다. 인증 키가 없는 검증 환경에서 OpenAI 실호출과 사용량·비용 측정은 보류했습니다. 모델 간 품질 우위를 판정한 후 6종목으로 확대할 수 있도록 비교 도구를 구성했습니다.

## 초기 로컬 서버 기록

검증일: 2026-09-17 UTC

- 최신 첨부의 app.py, agents.py, broker.py, collectors.py, common.py 로직을 유지하고 FastAPI 연결 계층을 추가.
- 원본 사이트 UI 컴포넌트·CSS를 로컬 Vite 앱에 이식.
- 프론트엔드 TypeScript 검사 통과.
- 로컬용 및 공개용 프로덕션 빌드 통과.
- 오프라인 API 테스트 통과: 빈 데이터 처리, Python 가상 결과 연동, 부분 보고서 업로드, 공개 모드 API 거부, 외부 클라이언트·Host·Origin 거부, 임의 파일 차단, 잘못된 상태 파일·출처 URL 거부, 중복 작업 거부, 빌드 HTML·정적 자산·직접 경로 응답.
- 테스트에는 실제 계좌·토스 키·Ollama 추론을 사용하지 않음.
- 브라우저 도구의 로컬 주소 접근 제한으로 로컬 화면의 실제 클릭·시각 검증은 수행하지 못함. 원본의 반응형 CSS와 인터랙션 컴포넌트를 유지했고, 빌드·타입 검사·API/정적 자산 검증으로 확인한 범위를 구분함.

테스트 환경 주요 버전: Python 3.12, FastAPI 0.141.1, Pydantic 2.13.5, Uvicorn 0.53.0, React 19.2.6, Vite 8.0.13, TypeScript 5.9.3.

확인한 한계: 작업 상태는 서버 메모리에만 유지되므로 서버 재시작 후 복원되지 않음. 실제 24시간 운영·다중 사용자·원격 개인 API는 이 로컬 패키지의 제공 범위가 아님. app.py의 Mac/Linux 파일 잠금을 사용함.
