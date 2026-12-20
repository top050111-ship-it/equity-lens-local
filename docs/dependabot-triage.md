# Dependabot PR 처리 순서 (CI 도입 후 제안)

2026-12-20 기준 열린 PR 19건은 전부 Dependabot이다. CI
(`.github/workflows/ci.yml`)가 생기기 전에는 일괄 머지/닫기를 하지
않는다. 머지는 저장소 소유자 지시 후에만 한다. 아래는 CI가 PR에서
돌기 시작한 뒤의 제안 순서다.

## 원칙

- 한 번에 하나씩, CI 전체(백엔드·호스팅·프런트·빌드) 통과 후에만 머지.
- 실패한 PR은 닫지 말고 원인을 확인해 별도 수정 PR로 다룬다.
- 메이저 버전 업그레이드는 패치/마이너와 섞지 않는다.

## 제안 순서

1. **보안 명시 항목 먼저, 개별 처리**
   - #29 `next`, #28 `cross-spawn`, #18 `PyJWT`
   - 각각 CI 통과 확인 후 머지. 프런트 보안 항목은 계약 테스트와
     build/build:public까지 확인한다.
2. **백엔드 패치/마이너** (`/backend`, `/backend/hosted` pip)
   - 호스팅 인증·DB 경로(PyJWT·SQLAlchemy·psycopg)는 호스팅 테스트를,
     수집 경로는 백엔드 테스트를 기준으로 판단한다.
3. **프런트 패치/마이너** (`/frontend` npm)
   - typecheck·계약·빌드 통과가 조건. `dist`/`dist-public` 갱신이
     필요한 변경이면 같은 PR에서 재생성한다.
4. **Docker 베이스 이미지** (`/deployment/hosted`)
   - 이미지 빌드 후 호스팅 기동(health)까지 확인하고 머지한다.
5. **메이저 업그레이드는 마지막에 하나씩**
   - 릴리스 노트에서 파괴적 변경을 확인하고, 필요하면 적응 수정 PR을
     먼저 올린 뒤 머지한다.

## 처리 후

- `.github/dependabot.yml`에 그룹 업데이트(patch/minor 묶음)를
  도입하면 PR 수가 줄어든다. 보안 업데이트는 그룹에서 제외해
  개별 PR로 유지하는 구성을 권장한다.
