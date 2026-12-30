# Equity Lens v2.0

**Evidence-Driven, Multi-Agent Investment Research Workspace**

![Python](https://img.shields.io/badge/Python-backend-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-API-009688?logo=fastapi&logoColor=white)
![React](https://img.shields.io/badge/React-frontend-61DAFB?logo=react&logoColor=black)
![TypeScript](https://img.shields.io/badge/TypeScript-frontend-3178C6?logo=typescript&logoColor=white)
![License](https://img.shields.io/badge/License-AGPL--3.0--or--later-blue)

Equity Lens is a personal investment research workspace with four specialized agents, evidence verification, and automated reporting. It supports local AI via Ollama and cloud-backed inference via Codex CLI or the OpenAI Responses API.

개인 포트폴리오를 운용하면서 기업 뉴스, 공식 공시, 거시경제 지표, 보유 비중과 시장 가격을 여러 화면에서 따로 확인해야 했던 불편함에서 시작한 프로젝트입니다. 한국·미국 주식과 ETF의 데이터를 한곳에 모으고, 서로 다른 분석 관점과 근거를 함께 검토할 수 있도록 설계했습니다.

v2.0에서는 기술적 분석 에이전트를 추가하고, 로컬·클라우드 모델 선택과 근거 전달 및 검증 구조를 강화했습니다. 증권사 계좌 없이 보유 종목을 직접 입력하거나 기존 토스 계좌·저장 포트폴리오를 연결할 수 있습니다.

> 투자 판단을 대신하거나 자동 매매를 수행하는 시스템이 아닙니다. 투자자가 원자료와 분석 근거를 직접 검토할 수 있도록 돕는 개인 리서치 도구입니다.

공개 시연은 가상 데이터를 사용합니다. 실제 보유 내역과 보고서는 로컬 앱에서 관리합니다. [보안 및 데이터 처리](SECURITY.md) · [검증 기록](docs/VALIDATION.md)

## 주요 기능 | Key Features

| 기능 | 설명 |
|---|---|
| 포트폴리오 분석 | 한국·미국 주식 및 ETF, 수기 입력·저장 자료·토스 계좌 연동, 원화 평가액과 비중 확인 |
| 멀티 에이전트 리서치 | 기업·포트폴리오, 거시경제, 종합 리서치, 기술적 분석의 네 가지 역할 |
| 공식자료 기반 분석 | DART·SEC 공시와 재무자료, ETF 공식 상품 문서, FRED 거시 시계열 활용 |
| 근거 검증 | 원문 인용, 수치·기간·출처 범위, 주장과 근거의 의미적 일치 여부 검토 |
| 기술적 분석 | RSI, MACD, 이동평균 등 일별 가격 지표와 조회 출처·기준일 표시 |
| 로컬·클라우드 AI | Ollama, Codex CLI(ChatGPT 계정 로그인), OpenAI Responses API 선택 |
| 보고서 및 복구 | Markdown·JSON 보고서, 실행 상태·누락 항목·진단 기록, 선택적 재분석 |

## 네 가지 분석 역할 | Research Agents

| 에이전트 | 역할 |
|---|---|
| 01 · Company & Portfolio | 기업별 공식자료·재무·뉴스 및 포트폴리오 노출과 집중 위험 분석 |
| 02 · Global Macro | 금리·환율·경기 등 독립적인 거시환경 분석 |
| 03 · Integrated Research | 기업·거시 근거를 연결하고 조건부 전달 경로, 반대 설명, 재검토 조건 제시 |
| 04 · Technical Analysis | 일별 가격 이력으로 기술적 지표를 계산하고 가격 자료 상태를 표시 |

기본 보고서는 기업·거시·종합 분석이 끝나면 저장됩니다. 기술적 분석 결과는 별도의 04 탭에서 확인할 수 있습니다. 네 가지 역할을 제공하지만 기술적 분석 결과가 모든 종합 논점에 자동으로 반영된다는 의미는 아닙니다.

## v2.0 업데이트 | What's New

- **기술적 분석 에이전트 추가:** RSI, MACD, 이동평균 등 가격 기반 지표를 제공하고 Yahoo 조회 제한에 대비해 네이버페이 증권과 Nasdaq 대체 경로를 추가했습니다.
- **로컬·클라우드 분석 환경:** Ollama 기반 로컬 추론을 유지하면서 Codex CLI 및 OpenAI Responses API를 통한 외부 모델 분석을 지원합니다. 클라우드 추론은 로컬 하드웨어의 모델 실행 부담을 낮추고 더 높은 성능의 모델과 확장된 문맥을 활용할 수 있는 기반을 제공합니다.
- **근거 전달 개선:** 첫 종합 분석에서 기업 분석의 채택 논점에 포함되지 않았던 종목별 공식 공시도 금리 관측과 함께 검토할 수 있도록 개선했습니다.
- **부분 완료 대응:** URA와 삼성전자에서 발생한 사례를 재현해 수정 경로를 확인했으며, 인용과 의미 검사를 통과한 논점을 반영합니다. Codex 사용량 제한이 발생하면 남은 호출을 보류하며, 저장 보고서에서 미완료 기업과 거시 연결을 선택해 다시 검토할 수 있습니다.
- **검증 범위 확대:** 2026년 12월 20일 후속 수정 적용 기준 백엔드 테스트 **507개**, 호스팅 백엔드 테스트 **131개**, 프런트엔드 데이터 계약 검사 **28개**, 호스팅·Sites 계약 테스트 **21개**를 통과했고, `doctor.py` 진단(파일 31개·의존성 7개)과 프런트엔드 타입 검사·로컬/공개/호스팅 빌드도 통과했습니다. 자세한 기준선은 [검증 기록](docs/VALIDATION.md)에 있습니다.

자동 테스트는 실제 모델의 분석 정확성이나 모든 외부 서비스에서의 성공을 보증하지 않습니다. 실제 모델을 사용한 새 보고서의 품질과 실행 안정성은 후속 검증 대상으로 관리합니다.

### 보고서 품질·진단 개선 (2026-12-30)

보고서 퀄리티를 높이는 방향으로 수집·검증·렌더링을 함께 손봤습니다. 실제 구현된 것만 적습니다.

- **수집 실패가 완료 판정에 반영됩니다.** 종목·공급처별 수집 상태(성공/부분/실패와 원인)를 구조화해 기록하고, 실제 수집 실패·stale 자료·만료 캐시 폴백이 있으면 모델 단계가 성공해도 보고서는 `partial`로 표시되며 누락 항목에 수집 사유가 들어갑니다. 저장된 수집 상태는 경고 문자열과 대조해 더 나쁜 판정을 채택하므로, 구 보고서의 경고만으로 남은 수집 실패도 완료로 숨지 않습니다. 다만 S-1 포함 고지, 적자 기업의 현금전환비율 미계산 사유, TTL 안의 시세 캐시 사용, ETF 경로 안내 같은 정보성 고지만으로는 `partial`이 되지 않습니다.
- **결론과 출처 표시를 개선했습니다.** 종목별 결론은 논점 개수 안내가 아니라 핵심 판단·반대 설명·다음 확인을 합성하고, 인용이 붙은 논점 옆에 출처 성격(공식 공시 본문/접수 목록/공식 재무 API/보도 제목 요약/코드 계산/사용자 지정 URL 발췌 등)과 primary 여부·공급처를 표시합니다. 출처를 찾지 못한 인용은 성격 미확인으로 표시합니다. 교차 검토는 차이 요약만 펼치고 전체 대조 표는 접어 반복을 줄였습니다. 종목 논점이나 거시 연결 중 하나라도 있는데 교차 검토가 비면 그 이유를 보고서에 남깁니다.
- **신뢰도와 중복 제거를 차등화했습니다.** 제목·요약만 인용한 논점은 낮은 신뢰도로, 서로 다른 공급처의 공식 primary 출처가 함께 뒷받침하는 사실만 높은 신뢰도로 표시합니다(SEC와 SEC EDGAR는 같은 공급처로 봅니다). 종목 논점에도 근거 강도 기준 신뢰도를 표시합니다. 표현만 바꾼 중복 문장도 결정적으로 걸러내되, 숫자·부호·방향·부정·정도(크게/소폭 등)가 다르면 합치지 않습니다.
- **수집 정확도를 보강했습니다.** SEC 등록신고서(S-1 등) 재무를 신규 상장사의 상장 전 맥락으로 포함하고 그 한계를 정보성 고지로 명시합니다(고지만으로 완료 판정을 막지는 않습니다). 기술 지표는 조정종가가 완전할 때 조정종가 기준으로 계산합니다. FRED 지표의 신선도·수정치, 시세·가격 이력 캐시 사용 여부와 그 나이, 로컬 만료 캐시 폴백 사용을 진단과 경고에 남기며, stale 자료와 만료 캐시 폴백은 `partial` 사유가 됩니다. 호스팅에서는 만료된 가격 이력 캐시를 라이브 조회 실패의 대체로 쓰지 않습니다. Yahoo 429는 짧은 `Retry-After`만 존중해 재시도합니다.
- **재무 지표의 빈칸에 사유가 붙습니다.** 음수 FCF와 적자 기업의 현금전환비율처럼 계산하지 않거나 음수가 되는 경우, 입력값과 함께 사유를 표시합니다. 현금전환비율 미계산 사유는 정보성 고지라 그 자체로 보고서를 `partial`로 만들지는 않습니다.
- **품질 회귀를 고정했습니다.** 동결 입력과 고정 결정 모델로 보고서 구조·게이트를 고정하는 오프라인 골든 테스트와 DART·ETF 합성 fixture를 추가했고, CI는 PR뿐 아니라 `main` push에서도 실행되며 커버리지를 정보성으로 보고합니다.

이 변경 기준 오프라인 테스트는 백엔드 660개, 호스팅 백엔드 153개가 통과했습니다. 프런트엔드 타입 검사와 빌드는 CI에서 확인합니다.

- 저장 보고서의 가져오기·재조회는 기존 `missing_items` 문자열 배열을 유지하면서 `missing_items_detail`에 항목별 유형과 위치를 보존합니다. 과거 수집 실패와 가격 이력 진단을 누락하지 않으며, 구조화 근거를 확인할 수 없는 오래된 누락 문자열은 보수적으로 부분 완료로 판정합니다.

#### 실제 리서치 결과에서 발견된 후속 개선

- 시세 조회가 제한되면 검증 가능한 동일 종목의 완료 거래일 종가를 참고할 수 있습니다. 최근 공개 시세, 종가 참고치, 수기 입력값 및 조회 실패를 구분하고 USD/KRW 기준과 평가 계산 시각을 함께 표시합니다. 수기 포트폴리오 원본 수량과 가격 입력은 변경하지 않습니다.
- 부분 완료 사유에서 정상적인 수기 입력·정해진 공시 수집 범위 안내를 실제 수집 실패와 구분합니다. 대체 시세 확보 시 원래 공급처의 실패는 출처 진단에 남기고, 해결되지 않은 뉴스·환율·자료 누락과 미검증 근거는 그대로 표시합니다.
- SEC 공시의 행정 통지와 실적 발표를 구별하고, IQM의 EUR 표시 연결 IFRS 3분기 공시표를 엄격하게 해석하는 발행사별 대체 경로를 추가했습니다. 정확한 표 구조·단위·기간이 확인되지 않으면 숫자를 채우지 않습니다.
- 한국어 날짜 표기·날짜별 지표값·FCF 계산 근거를 정교하게 검증하고, 근거가 부족한 클라우드 분석 및 거시 연결에는 설정된 호출 예산 안에서 제한적으로 재검토합니다. 고정 모델 비교에는 추가 호출을 하지 않습니다. 검토를 통과한 논점이 있는 종목 수와 실제 주제별 검토 범위를 구분하고, 진단과 전체 출처는 접어서 열어볼 수 있습니다.

한계도 그대로입니다. 골든 테스트는 구조와 게이트의 회귀를 막을 뿐 실제 모델의 의미 판단 품질을 측정하지 않습니다. 동봉한 모델 비교 실측은 여전히 확대 판정 보류 상태이며, "이전보다 보고서가 좋아졌다"는 실측 판정은 실제 모델 비교를 완주한 뒤에야 내릴 수 있습니다.

## 기술 스택 | Tech Stack

| 영역 | 기술 |
|---|---|
| Backend | Python · FastAPI |
| Frontend | React · TypeScript · Vite |
| AI | Ollama · Codex CLI · OpenAI Responses API |
| Data | Toss Securities Open API · SEC · DART · FRED · 공개 시세 |
| Outputs & Validation | Markdown · JSON · 백엔드 회귀 테스트 · 프런트엔드 데이터 계약 검사 |

## 비공개 호스팅 준비

합성 데이터로 검증한 Sites 연동의 [설계](docs/PRIVATE_SITES_ADR.md), [재현과 운영 준비](docs/PRIVATE_SITES_RUNBOOK.md), [검증 기록](docs/PRIVATE_SITES_VALIDATION.md)을 확인할 수 있습니다.

## 처음 실행하기

저장소를 내려받거나 ZIP을 압축 해제한 뒤 `backend`와 `frontend`가 보이는 폴더에서 터미널을 열고 실행하세요. 빌드된 프런트엔드가 포함된 배포본은 별도 Node.js 빌드 없이 Python 환경으로 시작할 수 있습니다. 빌드 결과가 없는 경우 아래 프런트엔드 설치·빌드 절차를 먼저 진행하세요. 실행 안내는 macOS와 Linux 기준입니다.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r backend/requirements.txt
test -f backend/.env || (umask 077; cp backend/env.example backend/.env)
python backend/server.py
```

서버를 켜 둔 상태에서 [포트폴리오 직접 입력](http://127.0.0.1:8000/portfolio/manual)을 여세요.

1. 거래소, 종목 코드, 보유 수량, 주당 평가가격을 입력합니다. 미국 종목은 달러, 국내 종목은 원화로 입력합니다. 미국 종목이 하나라도 있으면 1달러당 원화 환율도 필요합니다.
2. ETF는 자산 유형에서 **ETF·펀드**를 선택하세요. **설정에 따름**은 프로그램의 상품 목록과 종목 설정을 사용합니다. 종목명과 가격 기준 시각은 선택 사항입니다.
3. **저장하고 포트폴리오 보기**를 누르면 원화 평가액과 비중이 표시됩니다. **ANALYZE · 분석 요청**을 누르면 저장한 종목과 공개 자료로 보고서를 작성합니다. 수기 입력과 분석에는 증권사 계좌가 필요 없습니다. [수기 포트폴리오 대시보드](http://127.0.0.1:8000/dashboard?source=manual)
4. 다음 실행부터는 같은 폴더에서 `source .venv/bin/activate`와 `python backend/server.py`만 실행하세요. 입력한 종목과 결과는 서버를 껐다 켜도 남습니다.

분석 요청마다 저장된 보유 수량은 유지하고 공개 시세·환율을 다시 조회해 원화 평가액과 비중을 계산합니다. 공개 시세 확인에 실패하면 동일 종목의 검증 가능한 마지막 완료 거래일 종가를 참고할 수 있습니다. 종가·저장 가격·환율에 의존하는 결과는 참고치로 구분하고 실제 관측 시각과 공급처를 표시합니다. 조회 실패 시 최신가로 가장하지 않으며 확인 가능한 가격이 없으면 입력값과 기준 시각을 유지합니다. 평가 계산 시각은 시세 관측 시각과 다르며 실시간 체결 가격을 보장하지 않습니다. 수량과 입력값은 `backend/data/manual/portfolio.json`에, 보고서는 해당 저장본의 식별자로 구분한 하위 폴더에 보관합니다. `EQUITY_DATA_DIR`를 지정하면 그 폴더를 사용합니다. 보유 종목을 수정하면 새 내역에 맞춰 분석을 요청할 수 있습니다. 기존 계좌·저장 포트폴리오는 대시보드의 **계좌·저장 자료**에서 열 수 있습니다.

## 분석 모델 선택 | Local & Cloud AI

| 실행 방식 | 설정 | 인증·실행 조건 |
|---|---|---|
| Ollama (로컬) | `LLM_BACKEND=ollama` | 로컬 Ollama 설치 및 모델 다운로드 |
| Codex CLI (클라우드) | `LLM_BACKEND=codex` | Codex CLI 설치 및 ChatGPT 계정 로그인 |
| OpenAI Responses API (클라우드) | `LLM_BACKEND=openai` | API 키 및 사용 가능한 API 모델 |

Codex CLI 로그인 방식과 API 키를 사용하는 Responses API 방식은 별개의 연동 경로입니다. 클라우드 모델의 사용 가능 여부, 비용 및 사용량 제한은 선택한 계정과 실행 방식에 따라 달라집니다. 클라우드 추론을 사용해도 로컬 서버와 데이터 수집에는 실행 환경 및 네트워크가 필요합니다.

`backend/.env`에서 예제에 이미 있는 키의 값을 수정한 뒤 서버를 다시 시작합니다. 일상 분석의 기본값은 `LLM_BACKEND=ollama`, `LLM_MODEL=qwen3:4b`입니다. Ollama 앱을 실행하고 `ollama pull qwen3:4b`로 모델을 한 번 내려받으면 됩니다.

[Codex CLI](https://developers.openai.com/codex/cli/)를 설치한 뒤 `LLM_BACKEND=codex`, `LLM_MODEL=default`로 설정하세요. 터미널에서 `codex login`으로 ChatGPT 계정에 로그인하고 `codex login status`로 확인합니다. 서버가 설치된 실행 파일을 찾지 못하면 `command -v codex`로 경로를 확인하세요. 셸의 PATH에도 없다면 설치한 실행 파일의 위치를 확인해 `EQUITY_CODEX_EXECUTABLE`에 절대 경로를 넣습니다. `default`를 사용하면 CLI가 모델을 선택합니다. `python backend/doctor.py --model`은 선택한 모델에 연결해 JSON 응답을 확인합니다.

OpenAI Responses API로 일반 보고서를 만들 때는 다음처럼 설정하세요. 키는 자신의 컴퓨터에 있는 파일에 입력합니다. 아래 모델 이름은 기존 프로젝트 설정 예시이며, 현재 계정에서 실제로 사용 가능한 Responses API 및 구조화 출력 지원 모델로 바꿔야 합니다.

```dotenv
LLM_BACKEND=openai
LLM_MODEL=gpt-6.2-astra
OPENAI_API_KEY=
OPENAI_MAX_OUTPUT_TOKENS=32768
OPENAI_REASONING_EFFORT=high
```

추론 강도 지정이 필요 없는 모델은 `OPENAI_REASONING_EFFORT`를 비워 두세요. 로컬과 클라우드는 같은 재무·출처 검사를 거칩니다. 일반 클라우드 보고서는 종목당 최대 60개 출처와 58,000자 예산에서 최대 다섯 논점을 살피며 사업부, 경쟁 근거, 촉매의 선행 조건, 대안 설명과 다음 확인 사항을 요청합니다. Codex와 Responses API는 분석 입력을 OpenAI로 전송합니다. 설정별 전송 항목과 저장 범위는 [보안 및 데이터 처리](SECURITY.md)에 정리했습니다. 공개자료 수집에 필요한 SEC 연락처, DART·FRED 설정은 아래 2절을 참고하세요.

## 같은 자료로 모델 비교하기

첫 비교용으로 **2025년 11월 10일 기준 로켓랩(RKLB)**의 분기·9개월 누적 매출, 사업부 공시, 뉴트론 시험 조건과 미국 10년물 국채금리 관측을 담았습니다. 보고서에 표시되는 실행 시각과 자료 기준일을 구별하세요. 실제 계좌 정보가 들어 있지 않습니다. [고정 입력](examples/rklb_pilot.json) · [동봉한 실측 및 평가표](examples/verification/pilot/comparison.md) · [검증 기록](docs/VALIDATION.md)

평소에 쓰는 `LLM_BACKEND=ollama`, `LLM_MODEL=qwen3:4b` 설정을 유지하고 `backend/.env`의 `OPENAI_API_KEY`에 개인 키를 넣으세요. 동봉한 실측에서 이어갈 때는 `COMPARE_OPENAI_MODEL=gpt-6.2-astra`, `OPENAI_MAX_OUTPUT_TOKENS=32768`, `OPENAI_REASONING_EFFORT=`를 사용합니다. 비교용 입력·모델 설정이 바뀌면 새로운 결과 폴더에서 두 모델을 실행합니다.

```bash
python backend/compare_models.py run --only openai --output examples/verification
```

각 모델의 `report.md`와 `report.json`에는 결과와 사용한 근거가, `calls.jsonl`에는 실패와 보정 시도를 포함한 실제 응답 사용량이 있습니다. `pilot/comparison.md`에서 입력·출력·캐시·추론 토큰, 비용과 검토 통계를 비교하세요. 추론 토큰은 출력에 포함하며, 요금은 각 응답의 사용량에 모델 표준 단가를 적용한 추정액입니다. 로컬의 0달러는 제공자 요금입니다. Ollama가 별도로 전달하지 않는 세부 토큰, 미호출 모델, 자동 단가가 없는 모델은 미측정으로 표시합니다. 사용자 단가 설정은 `backend/env.example`에 있습니다.

양쪽 원문을 대조하고 `pilot/review.json`의 사실, 인용, 기간, 인과관계, 가독성에 0~2점과 근거를 기록하세요. 같은 명령을 다시 실행하면 저장한 결과와 평가를 읽어 판정을 갱신합니다. `partial`은 분석 또는 검토 단계의 일부가 보류되었음을 뜻하며 종료 코드는 2입니다. 완료된 모델 호출을 재실행하려면 새 출력 폴더를 지정하세요. 실행 중 중단된 유료 호출은 기록을 보존하므로 같은 폴더에서 자동으로 다시 과금되지 않습니다.

본인의 6종목으로 확대할 때는 한 번 수집한 전체 자료에서 첫 종목을 먼저 평가합니다. 아래 명령의 `RKLB`는 보유한 종목 코드로 바꾸세요. 자료를 직접 입력하고 저장한 경우의 예시입니다.

```bash
python backend/compare_models.py prepare --holdings backend/data/manual/portfolio.json --output backend/data/comparison-input.json
python backend/compare_models.py run --bundle backend/data/comparison-input.json --symbol RKLB --output backend/data/my-comparison
# 양쪽 보고서 대조 후 backend/data/my-comparison/pilot/review.json 편집
python backend/compare_models.py run --bundle backend/data/comparison-input.json --symbol RKLB --six --output backend/data/my-comparison
```

같은 번들에 6종목이 있고, 첫 종목의 양쪽 실행·사용량과 API 비용이 기록되어야 합니다. 기업·거시 입력 출처가 같고 API 결과가 완료되어야 하며, 핵심 네 항목이 악화되지 않고 다섯 항목의 총점이 향상되어야 확대됩니다. 비교 실행에서는 양쪽이 읽는 원자료와 판단 기준을 고정합니다. 일반 클라우드 보고서에서는 클라우드용 문맥 예산을 사용합니다.

## 보고서 읽기

새 심층 보고서는 생성 당시의 보유 내역과 근거를 기준으로 계산합니다. 기존 저장본은 그대로 유지됩니다.

- **01 기업·포트폴리오**에서 주식·ETF 내 비중 순으로 미검토 항목과 다음 확인 조건을 봅니다. 종목 논점과 거시 연결이 모두 통과한 비중은 검토 범위를 나타냅니다. 주제별 공백은 서로 겹칠 수 있습니다. 일부 종목만 다시 분석했거나 합계가 맞지 않으면 전체 지표를 보류합니다.
- **집중도와 민감도**에서 유효 종목 수는 비중 제곱 합의 역수입니다. 개별 종목 −10%, 원/달러 ±5%는 가정한 충격입니다. 예를 들어 달러 비중 60%에서 달러 가격이 10%, 환율이 5% 하락하면 전체 원화 평가액 변화는 `0.6 × (0.9 × 0.95 − 1) = −8.70%`입니다. 원화 표시 종목은 고정하고 환헤지, ETF 내부 중복, 영업 통화는 반영하지 않습니다.
- **03 종합 리서치**에서 최근 1·3·6·12·36·60·120개월 중 모든 종목과 필요한 환율의 연속 월말 이력이 있는 기간을 봅니다. 각 기간 시작에 보고서 비중으로 투자한 뒤 리밸런싱 없이 보유한 가상 원화 수익률입니다. 변동성은 12개월 이상 월수익률의 표본 표준편차를 연환산합니다. 월말 낙폭은 월중 손실을 놓칠 수 있습니다. 누적 수익률은 현지 수익, 환율, 교차효과로 나눠 보거나 종목별 기여도로 확인할 수 있습니다. 실제 계좌 성과와 다를 수 있습니다.
- **Markdown 저장본**에는 계정별 전년 비교와 입력 근거, 관측일별 거시지표 차이, 같은 날짜의 미국 국채 10년물과 2년물 금리차 및 기술 지표 경고가 포함됩니다. 비교 대상이 모호하거나 전년 기준값이 0 이하인 경우 증감률을 표시하지 않습니다.
- **JSON**의 `research_v2.portfolio_review`에서 `*_pct` 값은 퍼센트입니다. `portfolio_scenarios.historical_risk`의 수익률·비중·기여도는 소수입니다. 예를 들어 기여도 `-0.087`은 −8.70%p입니다. 롤링·모의 분포의 표본이 부족해도 관측 가능한 단기 경로는 별도로 남습니다. 시나리오 수집을 끄면 과거 경로도 생략합니다.

**재확인 조건**에서는 같은 종목 관측과 거시 관측을 근거로 삼은 세 분석의 해석, 반대 설명, 다음 확인 조건을 나란히 볼 수 있습니다. 검토 판정과 원문 인용을 해당 논점에 연결할 수 있으면 비교표를 표시합니다. 같은 자료를 공유한 경우 표에 명시하고, 직접 대조할 수 없는 논점의 확인 조건도 개별적으로 표시합니다.

**최대 낙폭**은 월말 고점에서 저점까지의 하락입니다. 각 종목의 기여도는 고점 당시 포트폴리오 비중에 저점까지의 원화 수익률을 곱해 구합니다. 양의 값은 같은 기간 포트폴리오 손실을 줄인 효과입니다. 회복 월은 저점 이후 포트폴리오가 해당 고점에 처음 도달한 월말입니다.

재무표에서 기간 시작·종료, 분기·반기 누적·9개월 누적·연간·기말 시점, 단위, 연결 범위를 확인하세요. 기업의 사업·경쟁·촉매 설명은 인용한 본문에 연결합니다. ETF는 확인한 공식 상품 문서를 표시합니다. 종합 보고서는 확인된 기업 노출과 거시 관측을 먼저 두고, 두 근거가 뒷받침하는 조건부 경로와 반대 설명을 제시합니다. 원문 대조에서 보류된 논점은 검토 기록에서 확인할 수 있습니다. 원시 자료의 날짜와 버전을 유지하므로 새 공시를 반영하려면 다시 수집하세요.

`complete`와 `partial`은 수집 상태까지 포함한 기업·거시·종합 분석의 실행 상태입니다. 실제 수집 실패·stale 자료·만료 캐시 폴백처럼 수집이 부분·실패이면 모델 단계가 끝나도 `partial`이며, 누락 항목에 수집 사유가 표시됩니다. S-1 포함 고지·TTL 안의 시세 캐시 사용·적자 현금전환 미계산 사유 같은 정보성 고지만으로는 `partial`이 되지 않습니다. 가격 이력 및 기술적 분석의 누락은 04 탭과 보고서의 별도 단계 상태에 표시됩니다. 보고서는 공개 자료를 검토하기 위한 초안입니다. 투자 판단에 사용하기 전에 출처와 관측 시점을 직접 확인하세요.

수기 입력 항목은 오픈소스 Ghostfolio의 종목·수량·통화·단가 구성을 참고하고 Equity Lens의 스냅숏에 맞춰 구현했습니다. [Ghostfolio 입력 처리](https://github.com/ghostfolio/ghostfolio/blob/main/apps/client/src/app/services/import-activities.service.ts) · [OpenAI 구조화 출력](https://developers.openai.com/api/docs/guides/structured-outputs) · [모델 단가](https://developers.openai.com/api/docs/pricing)

## 이전 버전 변경 사항 | Release History

### v1.6.0

- 수기 포트폴리오 입력·저장, 증권사 계좌 없이 분석하는 흐름 및 로컬·외부 모델 전환을 지원합니다.
- 고정 입력을 활용한 모델 비교와 토큰·비용·검토 결과 기록을 제공합니다.

### v1.5.0

v1.4.0에서 추가한 저장 포트폴리오 분석·고정 보관·근거 검토를 바탕으로, 공식자료 수집과 종목별 분석을 확장했습니다.

| 영역 | v1.5.0의 확장·보완 |
|---|---|
| 공식자료 | DART·SEC 공시, 재무 API, 일부 본문·실적 첨부 수집과 출처 추적 |
| 재무 계산 | 단일분기·누적·연간·시점 값과 통화·연결 범위를 구분한 정규화·계산 |
| 기업 분석 | 종목별 관측·해석·전달 경로·시간축·반대 설명·재검토 조건 생성 |
| 거시 연결 | 독립 거시 분석을 각 보유 종목과 별도로 연결하고, 연결 실패 시 기업 분석 보존 |
| 검증 | 수치·기간·출처 범위 검사, 원문 구절 대조, 일부 인과·상품 유형·티커 혼동 검사 |
| 오류 복구 | 인용이 섞인 논점의 격리 재검토, 오류 연결의 제한적 재작성, 저장 보고서의 선택 복구 |
| 진단 | 모델 호출 상태·토큰 사용량·검토 탈락·자료 생략·주제 누락 기록 |
| 화면 | 기존 요약 계약과 상세 메타데이터 보존, 공개용 재빌드의 시연 전용 설정 보완 |

### v1.5.0 당시 검증 범위

- 백엔드 회귀 테스트 **280개** 통과. v1.4.0에 기록된 83개에서 검증 범위를 확대했습니다.
- 프런트엔드 타입 검사, 데이터 계약 테스트 **5개**, 로컬·공개용 빌드 통과.
- 실제 저장된 6종목을 Qwen3:4b로 분석한 제공 결과에서 기업 분석 **6/6**, 기업–거시 연결 **6/6**, 전체 실행 완료를 확인했습니다.

자동 테스트에는 모의 응답·고정 입력을 사용합니다. 위 결과는 모든 종목·외부 API·모델·실행 환경에서의 성공을 보장하지 않습니다. 실제 보고서에도 일부 인과 오류, 기업·펀드 유형 혼동, 기간 표현 혼용이 남아 있어 후속 개선 대상으로 관리합니다.

## 분석 구조 | Research Workflow

```mermaid
flowchart TD
    A[수기 입력 / 저장 포트폴리오 / 토스 계좌] --> B[공개 시세 및 공식자료 수집]
    B --> C[재무 정규화 및 근거 구성]
    C --> D[01 기업·포트폴리오 분석]
    C --> E[02 독립 거시 분석]
    D --> F[03 기업·거시 근거 연결]
    E --> F
    C --> F
    F --> G[인용·의미 검토 및 누락 진단]
    G --> H[Markdown / JSON 기본 보고서]
    B --> I[04 기술적 분석]
    I --> J[기술적 지표 및 가격 이력 상태]
    H --> K[React 리서치 워크스페이스]
    J --> K
```

위 도식은 분석 역할과 주요 데이터 흐름을 나타냅니다. 실제 모델 호출 순서·병렬 실행·복구 여부는 설정과 실행 상태에 따라 달라질 수 있습니다. 독립 거시 분석에는 보유 내역을 입력하지 않습니다.

같은 모델이 생성과 별도 검토를 수행할 수 있습니다. 원문에 해당 구절이 있어도 주장 전체가 그 구절에서 도출되는지 별도로 검토해야 합니다.

## 1. 실행 환경과 설치

명령은 별도 표시가 없으면 **프로젝트 최상위 폴더**에서 실행합니다. 이미 사용하는 정상 Python 환경이 있다면 그대로 사용하세요.

- Python: 개발 검증 환경은 3.12이며, 사용자 macOS의 3.15 환경에서 실제 실행 결과를 확인했습니다.
- 파일 잠금을 사용하는 기존 경로는 macOS/Linux 기준입니다.
- 프런트엔드 개발 검사·재빌드: Node.js 22.13 이상, pnpm 11.25.0.
- 실제 분석에는 Ollama 모델, ChatGPT에 로그인한 Codex CLI 또는 Responses API 모델 설정이 필요합니다.

새 설치일 때의 예시:

```bash
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install -r backend/requirements.txt -r backend/requirements-dev.txt
# 오프라인 회귀 검사를 재현할 때는 검증에 사용한 직접 의존성 조합을 함께 고정합니다.
python3 -m pip install -r backend/requirements-tested.txt
```

`.env`가 없는 새 설치에서만 예제 파일을 복사합니다. 기존 인증정보 파일을 덮어쓰지 마세요.

```bash
test -f backend/.env || (umask 077; cp backend/env.example backend/.env)
```

## 2. 모델·수집 설정

`backend/.env`의 예시입니다. 기존 사용자 설정과 실제 설치된 모델 이름을 사용하세요.

```dotenv
LLM_BACKEND=ollama
LLM_MODEL=qwen3:4b
OLLAMA_PARALLEL_AGENTS=false
OLLAMA_NUM_CTX=16384
OLLAMA_NUM_PREDICT=4800
OLLAMA_TIMEOUT=900
EQUITY_HOLDINGS_MODE=cached
EQUITY_DATA_DIR=/absolute/path/to/equity-lens-local/data
EQUITY_RESEARCH_FILE=/absolute/path/to/frozen_portfolio.json
DART_API_KEY=본인의_DART_인증키
FRED_API_KEY=본인의_FRED_인증키
SEC_USER_AGENT="Equity Lens 본인의실제이메일주소"
```

- `EQUITY_DATA_DIR`: CLI·서버·워커에서 공유할 결과 폴더입니다. 비워두면 기본적으로 `backend/data`를 사용합니다. CLI의 `--output`이 우선합니다.
- `EQUITY_RESEARCH_FILE`: 저장 포트폴리오의 실제 경로입니다. CLI에서는 `--holdings`로 지정할 수 있습니다.
- `DART_API_KEY`: 한국 기업 공식자료 수집에 사용합니다.
- `SEC_USER_AGENT`: 실제 연락 가능한 이메일을 포함합니다. SEC 공개자료에는 별도의 API 키를 사용하지 않습니다.
- `FRED_API_KEY`: 거시 시계열 수집에 사용합니다. 관측 대상 기간과 발표 시각을 구분합니다.

설정 누락·접근 거절·요청 제한·원문 형식 변화는 수집 경고와 누락으로 기록합니다. 모든 자료 확보를 보장하지 않습니다. 로컬 모델도 설치와 서버 실행이 필요하며, 8GB 메모리 환경에서는 문맥 크기와 동시 실행에 주의하세요.

Codex는 ChatGPT 계정의 사용량 한도를, Responses API는 해당 API 계정의 요금과 한도를 따릅니다. [분석 모델 선택](#분석-모델-선택--local--cloud-ai) · [보안 및 데이터 처리](SECURITY.md)

## 3. 보고서 생성 전 단계별 검사

### 백엔드

```bash
python3 backend/doctor.py
```

파일·문법·필수 패키지·설정 형식을 확인합니다. 기본 명령은 실제 모델이나 토스 계좌를 호출하지 않습니다. `--model`은 별도의 실제 모델 검사 옵션입니다.

앞 단계에 오류가 없으면 자동 테스트를 실행합니다.

```bash
cd backend
python3 -m unittest discover -s tests -v
cd ..
```

### 프런트엔드

```bash
cd frontend
npx --yes pnpm@11.25.0 install --frozen-lockfile
npm run typecheck
npm run test:contracts
node --experimental-transform-types --test tests/hosted-contracts.mjs ../deployment/sites/tests.mjs
npm run build
cd ..
```

`ERR_PNPM_IGNORED_BUILDS`가 나오면 설치 후처리 승인 여부를 확인합니다. `npx --yes pnpm@11.25.0 approve-builds`에서 필요한 의존성을 선택할 수 있습니다. 프로젝트에서 확인한 대상에는 esbuild, unrs-resolver, workerd가 있습니다. npm·pnpm의 새 버전 알림은 필수 업데이트 지시가 아닙니다.

각 단계에 오류가 있으면 해당 환경·코드 문제부터 해결합니다. 이 검사만으로 실제 모델 응답이나 보고서 내용의 정확성이 입증되지는 않습니다.

## 4. 보유 내역과 출력 경로

아래 예시는 프로젝트 최상위의 `data`를 출력 폴더로 사용합니다. 실제 보유 파일은 Git에 포함하지 않습니다.

이관 전 실제 계좌의 전체 보유 내역을 고정 보관하는 경우:

```bash
python3 backend/app.py live --snapshot-only --freeze-holdings --output data
```

이 명령은 계좌를 조회하지만 AI 분석은 하지 않습니다. 기존 고정 보관본은 기본적으로 덮어쓰지 않습니다. 토스 인증정보와 정상 계좌 연결이 필요합니다.

이미 보유 파일이 있다면 다시 계좌를 조회할 필요가 없습니다. 파일의 실제 위치를 확인하고 `--holdings`에 지정하세요.

```bash
python3 backend/app.py cached --holdings data/frozen_portfolio.json --output data
```

기존 파일이 `backend/data`에 있다면 다음처럼 지정합니다.

```bash
python3 backend/app.py cached --holdings backend/data/frozen_portfolio.json --output data
```

위 두 명령 중 실제 보유 파일 위치에 맞는 **하나만** 실행합니다. cached 모드는 토스 계좌 조회 없이 저장 수량을 사용하지만, 공개자료 조회와 모델 분석은 실행합니다. 이후 매매·수량 변화가 자동 반영되는 것은 아닙니다. 시세 갱신 실패 시 기존 값과 기준 시각을 보존하고 경고를 남깁니다.

현재 계좌로 한 번 분석하려면 `python3 backend/app.py live --output data`를 사용합니다. `--watch`를 붙이면 반복 분석하므로 단일 검증 실행에는 붙이지 않습니다.

### 결과 파일

| 경로 — 위 예시의 출력 폴더 기준 | 내용 |
|---|---|
| `data/latest_portfolio.json` | 저장 보유 수량과 시세 기준의 포트폴리오 |
| `data/latest_report.md` | 최근 생성 보고서 |
| `data/reports/*.md`, `*.json` | 실행별 보고서·원자료·계산·검토 결과 |
| `data/analysis_status.json` | 완료·부분 완료·실패 상태와 보고서 식별자 |
| `data/research_previous.json` | 전회 대비 공시 식별자 비교 기준 |
| `data/diagnostics/` | 실행별 진단 기록 |

`complete=true`는 분석 실행 단계의 완료를 뜻합니다. 모든 주제의 분석 완료, 모든 자료의 수집 성공, 사실성이나 투자 적합성의 보증이 아닙니다.

## 5. 수집·평가·선택 재분석 도구

다음 파일 경로는 예시이므로 실제 파일명으로 지정하세요.

```bash
# 공식자료 수집만 확인 — AI·토스 호출 없음
python3 backend/research_tools.py collect --holdings data/frozen_portfolio.json

# 생성 보고서의 구조·인용·주제 누락 진단 — AI 호출 없음
python3 backend/research_tools.py evaluate --report data/reports/실제파일명.json

# 저장 원자료로 특정 종목 재분석 — 모델 호출 발생
python3 backend/research_tools.py replay --report data/reports/실제파일명.json --holdings data/frozen_portfolio.json --symbols RKLB --output data/replay

# 미완료 기업 분석과 오류 연결만 재검토 — 모델 호출 발생
python3 backend/repair_saved_links.py --report data/reports/실제파일명.json --holdings data/frozen_portfolio.json
```

`replay`는 선택한 종목의 기업 분석과 독립 거시 분석도 다시 실행합니다. `repair_saved_links.py`는 완료된 기업 분석, 독립 거시 분석, 기술적 분석, 재무수치와 출처를 재사용합니다. 필요한 경우 `--symbols 005930 SPCX URA`처럼 재검토할 종목을 지정할 수 있습니다. 결과는 프로젝트의 `data/link_repairs`에 별도 저장됩니다.

Codex 사용량 제한이 감지되면 해당 실행의 남은 모델 호출을 보류합니다. 사용량이 회복된 뒤 저장 보고서에서 미완료 종목만 재검토할 수 있습니다. 첫 종합 분석에서 종목에 해당하는 공식 공시의 주식형 펀드 운용 또는 해외 종속기업 차입한도 근거와 국채금리 관측이 있으면, 두 원문을 인용하는 조건부 후보를 먼저 검토합니다. 기존 기업 분석의 채택 논점이 인용하지 않은 공시도 이 검토에 사용할 수 있습니다. 조건부 후보와 모델이 작성한 논점에는 동일한 인용·의미 검사를 적용합니다.

모델 호출 수는 종목 수·논점 수·검토 묶음·오류 복구 여부에 따라 달라집니다. `research_v2.model_calls` 등 진단 기록에서 역할·상태·사용량을 확인할 수 있습니다. 늘어난 실행 시간이 곧 추론 품질 향상을 의미하지는 않습니다.

## 6. 로컬 화면과 공개 시연

CLI와 같은 출력 폴더를 서버에서도 지정합니다.

```bash
APP_MODE=local EQUITY_DATA_DIR="$PWD/data" python3 backend/server.py
```

- [저장 자료 대시보드](http://127.0.0.1:8000/dashboard): 현재 선택된 포트폴리오와 보고서.
- [데이터 연결](http://127.0.0.1:8000/connect): 경로 안내와 JSON 가져오기.
- [시연 첫 화면](http://127.0.0.1:8000/): 가상 데이터 시연.

서버 실행만으로 분석이 시작되지는 않습니다. 대시보드는 저장 결과를 주기적으로 읽습니다. CLI 분석 중에는 화면에서 추가 분석을 요청하지 마세요. 계좌·저장 자료 화면의 ANALYZE는 `EQUITY_HOLDINGS_MODE`를 따릅니다. 수기 화면의 ANALYZE는 방금 저장한 보유 내역을 사용합니다.

React 화면은 기업·포트폴리오, 독립 거시, 종합 리서치, 기술적 분석 탭을 제공합니다. 기업 탭에서 재무표와 출처를, 04 기술적 분석 탭에서 계산한 지표와 가격 이력 상태를 볼 수 있습니다. 상세 논점과 검토 기록은 Markdown·JSON에서 확인합니다. 실제 보고서의 Markdown 다운로드는 `/api/report/markdown`을 사용합니다.

공개 시연용으로 다시 빌드할 때는 다음 명령을 사용합니다.

```bash
cd frontend
npm run build:public
cd ..
```

공개 호스팅에는 `frontend/dist-public`의 정적 파일을 사용하세요. `/project`를 공유하려면 이 경로에서 `index.html`을 제공하도록 호스트를 설정하세요. 개인 API를 제공하는 로컬 FastAPI 서버는 본인 컴퓨터에서 실행합니다. [공개 시연 배포 범위](SECURITY.md#공개-시연과-로컬-앱)

## 7. 종목별 수집 설정

`backend/config.json`의 `instruments`에서 수집 경로와 분석 질문을 설정합니다.

| 설정 | 용도 |
|---|---|
| `issuer_symbol` | 주식 종류와 공시 발행회사를 연결. 우선주 등을 본회사 공시로 매핑 |
| `sector` | general·semiconductor·space·financials·fund 등 분석 질문 선택 |
| `asset_type` | company 또는 fund 경로 지정 |
| `fs_div` | 한국 기업 연결 CFS 또는 별도 OFS 기준 지정 |
| `fiscal_end_month` | 결산월. 지원하지 않는 정규화 범위는 경고·생략 |
| `reporting_currency` | SEC·DART 재무 보고 통화 지정. 주식 거래 통화와 구분 |
| `documents` | 사용자가 확인한 공식 IR·상품 HTML 문서 추가 |
| `questions` | 자료에서 확인할 질문. 사실이나 사용자의 투자 가설로 취급하지 않음 |

```json
{
  "instruments": {
    "005935": {"issuer_symbol": "005930", "sector": "semiconductor", "fs_div": "CFS", "fiscal_end_month": 12},
    "RKLB": {"sector": "space", "questions": ["수주잔고의 매출 전환과 현금회수 시점은 확인되는가?"], "documents": []},
    "SOXL": {"asset_type": "fund", "sector": "fund", "documents": []}
  }
}
```

위 조각은 전체 config.json을 대체하는 파일이 아닙니다. 기존 갱신 간격·수집 설정에 합쳐 사용합니다. PDF·로그인·JavaScript 렌더링이 필요한 자료의 수집은 제한될 수 있습니다.

## 8. 기술적 분석과 가격 데이터

기술적 분석은 일별 데이터에서 지표를 계산하며 별도 모델 호출이 필요 없습니다. 기본 보고서는 01~03 분석이 끝나면 저장되며, 04 결과가 뒤이어 반영될 수 있습니다.

Yahoo Finance에서 프록시 403, 요청 제한, 연결 실패, 응답 오류가 발생하면 동일 종목의 일봉을 네이버페이 증권에서 확인합니다. 미국 종목·ETF는 네이버 해외 일봉이 불가하면 Nasdaq을 이어서 시도합니다. 로컬에서는 공개 조회가 실패하면 최근 7일 안의 거래일을 포함하는 종목별 CSV 또는 만료 캐시(최대 7일, 나이와 함께 경고로 표시)를 확인합니다. 호스팅에서는 만료된 가격 이력 캐시를 대체로 쓰지 않고, TTL 안의 캐시만 나이와 함께 표시해 사용하며 실패하면 누락 사유를 남깁니다. 보고서에는 사용한 출처, 마지막 거래일과 누락 사유를 표시합니다.

기업 분석과 저장·수기 포트폴리오 평가에 쓰는 일반장 시세도 Yahoo에 시세가 없으면 검증된 네이버 시세를 사용합니다. 종목 식별자, 통화와 제공처의 관측 시각을 확인하고, 양쪽 공개 시세를 확보하지 못하면 기존 저장 가격과 시각을 유지합니다. 네이버 대체 범위는 지원 종목의 시세와 일봉입니다. Yahoo 뉴스와 USD/KRW는 기존 수집·누락 처리 경로를 따릅니다.

CSV를 사용하려면 `backend/data/price_history_imports/005930.csv`처럼 종목 코드로 저장합니다. `EQUITY_DATA_DIR`를 설정했다면 그 폴더 안에 `price_history_imports`를 만듭니다. 첫 행은 `date,close,volume`을 사용하고 날짜는 `YYYY-MM-DD`로 입력하세요. 거래량은 선택 사항이며 MA200은 최소 200거래일의 종가가 필요합니다. 한 파일 안에서는 통화와 가격 조정 기준을 맞추세요.

### 포트폴리오 수익률 시나리오

보고서 초반에 1년 누적 수익률과 5·10년 연환산 수익률(CAGR)의 중앙값, 10·90백분위, 기간 말 손실 빈도를 표시합니다. 저장·수기 포트폴리오에서도 원화 평가액으로 시작 비중을 정합니다. 각 과거 구간과 모델 경로는 시작할 때만 이 비중을 적용하고 이후 리밸런싱을 하지 않습니다. 세금, 거래비용과 추가 입출금은 반영하지 않습니다.

- **가격과 환율.** 기존 일봉 수집·캐시에서 Yahoo Finance 장기 일봉의 조정종가(`adjclose`)로 배당·분할을 반영합니다. 기술적 분석은 같은 응답에 있는 최근 1년을 사용하되, 조정종가가 전 세션 완전하면 조정종가 기준으로 지표를 계산하고, 조정종가가 없거나 일부 누락이면 일반 종가로 계산하며 그 왜곡 가능성을 경고로 표시합니다. 거래량은 일반 거래량을 사용합니다. USD 자산의 월말 조정종가에는 해당 월의 USD/KRW(`KRW=X`) 월말 일봉 종가를 곱합니다. Yahoo USD/KRW 일봉은 런던 현지 날짜를 사용하며 그 날짜가 모두 지난 뒤 2분의 유예를 적용한 관측값만 채택합니다. 공급처의 날짜·상품·통화 확인 정보가 누락되거나 다르면 환율을 계산에 사용하지 않습니다. 완료월의 마지막 평일 일봉이 아직 완료되지 않은 경우 앞선 일자를 대신 사용하지 않고 해당 월의 환율 계산을 보류합니다(완료 후 기존 7일 이내 관측 정책 적용). 주식의 서울·뉴욕 장마감 기준은 그대로입니다. 이전 FX 가격 캐시는 다시 수집하며, 날짜 정책 수정 이전에 생성한 원화 수익률 보고서는 전체 분석을 새로 실행해야 합니다(기존 저장본을 소급 수정하지 않습니다). 네이버페이 증권, Nasdaq, 일반 CSV는 기술적 분석의 대체 경로로 사용합니다. 시나리오는 현재 지원 거래소의 종목 식별자와 Yahoo 거래 통화·상품 유형·시간대가 확인된 자료를 사용합니다. [Yahoo Finance 조정종가 설명](https://help.yahoo.com/kb/SLN28256.html)
- **월말과 커버리지.** 보고서 가격 수집 기준 시각의 UTC 연월 이전까지만 완료월로 취급합니다. 각 시계열의 거래일 기준 월말에서 7일 이내에 있는 마지막 관측을 사용합니다. 가격과 환율의 마지막 거래일은 서로 다를 수 있습니다. 월말 관측이 비거나 그 날의 조정종가가 누락되면 결측으로 표시합니다. 가장 최근 완료월부터 모든 종목의 가격·환율이 연속으로 겹치는 구간만 사용합니다.
- **전체 비중.** 커버리지는 최근 완료월 수익률을 확인한 종목이 스냅샷 전체 평가액에서 차지하는 비중입니다. 기존 입력 범위는 등록된 주식·ETF이며, 스냅샷에 기록되지 않은 계좌 현금·기타 자산의 비중은 확인할 수 없습니다. 저장 스냅샷에 별도 전체 평가금액(`total_portfolio_value_krw`)이 있으면 이 값을 분모로 확인합니다. 미상장·현금 등 입력된 자산의 이력이나 평가금액이 빠졌거나, 최근 월말 가격·환율로 전체 비중을 설명할 수 없으면 분포를 표시하지 않습니다. 누락월을 0으로 채우거나 부분 포트폴리오의 비중을 100%로 환산하지 않습니다.
- **과거 롤링.** 오늘의 구성과 비중을 과거에 적용한 가상 결과입니다. 12·60·120개월 구간마다 시작점을 한 달씩 옮깁니다. 기간별 유효 구간이 최소 **24개**여야 백분위와 손실 비율을 표시합니다. 하위 10%를 가늠하기 위한 최소 표시 기준이며 서로 겹치는 구간은 독립 표본이 아닙니다.
- **몬테카를로.** 한 번의 추출로 전체 종목의 월별 수익률 벡터를 담은 연속 **3개월** 블록을 복원 추출합니다. 종목 동행과 분기 길이의 짧은 시계열 패턴을 일부 보존합니다. 기간별 **4,000경로**는 계산 비용과 표본 분위수 변동을 고려한 기본값이며 **시드 2026**으로 재현됩니다. 최소 연속 공통 이력은 **36·60·144개월**입니다. 짧은 이력에서 장기 수치를 외삽하는 범위를 제한하기 위해 5년에는 만 5년, 10년에는 만 12년의 관측을 요구합니다. 통과한 장기 수치도 블록을 반복한 모델 결과입니다. 관측 이력은 경로 수와 무관하며, 두 방법의 결과는 동일 이력을 쓰므로 독립 검증이 아닙니다.

`config.json`의 `"portfolio_scenarios": {"enabled": false}`로 이 섹션의 계산을 끌 수 있습니다. 저장 포트폴리오의 `--skip-price-refresh`는 평가용 현재 시세 갱신에만 적용합니다. 시나리오 실패는 다른 보고서 단계의 완료 상태에 영향을 주지 않습니다.

## 9. 한계와 후속 과제

- 공시 목록·일부 본문·표준 재무계정을 수집하며, 모든 공시·주석·첨부·어닝콜을 전수 분석하지 않습니다.
- SEC 기업 확장 태그, 사업부·고객·계약별 수치는 완전히 정규화하지 않습니다. DART 문서 형식·호출 제한 등으로 자료가 누락될 수 있습니다.
- 영업현금흐름에서 유형자산 취득 지출만 차감한 FCF 참고치는 회사 발표 FCF와 다를 수 있습니다.
- 기간·통화·연결 범위를 맞춘 계산도 원자료의 정확성이나 해석의 타당성까지 보장하지는 않습니다.
- 동일 모델의 검토는 잘못된 인과·상품 분류·기간 표현을 통과시킬 수 있습니다. 단일 시점 수치로 증가·감소를 단정하지 않아야 합니다.
- ETF의 일반 위험 문구만으로 새로운 호재·악재나 현재 편입 비중을 확인했다고 볼 수 없습니다.
- 저장 포트폴리오는 저장 수량 기준 연구 모드입니다. 과거 시점에 알 수 있었던 정보만 사용하는 백테스트가 아닙니다.
- 검증된 컨센서스·목표주가·자동 매매·개인 투자 가설 추적은 제공 범위 밖입니다.

다음 실측 과제는 실제 모델을 사용한 v2.0 보고서의 실행 안정성을 점검하고, 같은 근거 자료로 생성한 두 모델의 보고서를 대조해 부족한 주제와 검토 누락을 찾는 것입니다. 기술적 지표는 과거 가격에 기반하며 미래 수익률이나 매매 신호의 유효성을 보장하지 않습니다.

## 주요 파일

| 파일 | 역할 |
|---|---|
| `backend/manual_portfolio.py` | 수기 보유 내역 입력·검증·저장 |
| `backend/compare_models.py`, `backend/model_usage.py` | 고정 입력 비교와 토큰·비용 집계 |
| `backend/official_sources.py` | SEC·DART, 발행회사 매핑·캐시·본문 발췌 |
| `backend/financials.py` | 재무 정규화·기간 비교·계산·입력 연결 |
| `backend/deep_research.py` | 종목별 분석·검토·거시 연결·누락 점검 |
| `backend/agents.py` | 분석 계약·모델 호출 연결·근거 검토 |
| `backend/remaining_fixes.py` | 제한적 인용·연결 오류 검사와 복구 |
| `backend/model_runtime.py` | 모델 전송·스키마·호출 진단 |
| `backend/research_runtime.py` | CLI·워커의 공통 수집·분석 흐름 |
| `backend/research_render.py` | 상세 Markdown·재무표·출처·검토 기록 |
| `backend/research_tools.py` | 수집·평가·저장 자료 재분석 도구 |
| `backend/repair_saved_links.py` | 저장 보고서의 오류 연결 선택 복구 |
| `backend/price_history.py`, `backend/technical_analysis.py` | 가격 이력 조회와 기술 지표 계산 |
| `backend/doctor.py`, `backend/tests/` | 오프라인 설치 진단과 회귀 검사 |
| `frontend/src/`, `frontend/tests/` | 대시보드와 데이터 계약 검사 |

## 개인정보 및 데이터 처리

- Ollama를 사용하면 AI 추론은 로컬 환경에서 수행합니다. 다만 공개 공시·시세 수집에는 외부 데이터 제공자와의 통신이 필요할 수 있습니다.
- Codex CLI 또는 Responses API를 사용하는 경우 분석에 필요한 입력이 외부 모델 제공자에게 전달될 수 있습니다. 기존 설계는 모델로 보내는 보유 자료를 종목·시장·비중·가격 품질 등으로 제한하고 계좌번호·보유 수량·평가금액을 제외합니다.
- 공개 시연에는 가상 데이터를 사용하고 실제 보유 내역, 개인 보고서, 로그와 인증정보는 공개 저장소에 포함하지 마세요.

## 저장소와 라이선스

실제 보유 데이터와 인증정보 없이 시연 예제와 소스 코드를 공개합니다. 로컬 파일 관리, 외부 모델 전송, 취약점 제보는 [보안 및 데이터 처리](SECURITY.md)를 참고하세요.

Copyright (C) 2026 Seungbeom Hong (홍승범). 프로젝트의 저작권 표기와 [NOTICE](NOTICE), [LICENSE](LICENSE)의 **AGPL-3.0-or-later** 안내를 유지합니다. 외부 라이브러리·모델·데이터는 각각의 라이선스와 이용 조건을 따릅니다.

공식 참고 자료: [SEC 공개 API](https://www.sec.gov/search-filings/edgar-application-programming-interfaces), [OpenDART](https://opendart.fss.or.kr/), [FRED API](https://fred.stlouisfed.org/docs/api/fred/), [Vite 설정](https://vite.dev/config/).
