"""Terms / privacy / disclaimer draft shown before invite acceptance.

DRAFT ONLY: this text is a product draft for the owner's review, not
legal advice and not a reviewed legal document. The owner must confirm
the wording (and the retention/backup periods below) before any real
invitation is sent. Bump TERMS_VERSION whenever the text changes:
accounts that consented to an older version are asked again.
"""
from __future__ import annotations

TERMS_VERSION = "2026-12-20-draft-2"
# Proposed operational defaults, matching the runbook's backup proposal.
# The owner confirms these against the actual provider before launch.
BACKUP_RETENTION_DAYS = 7
DISCLAIMER = ("이 서비스의 보고서와 분석은 정보 제공과 개인 리서치 기록을 위한 것이며, "
              "투자 자문이나 특정 종목의 매수·매도 추천이 아닙니다. "
              "투자 결정과 그 결과는 이용자 본인의 책임입니다.")

SECTIONS = (
    ("1. 서비스 성격과 면책 (초안)",
     DISCLAIMER + " 표시되는 수치와 시나리오는 과거 자료와 입력값에 기반한 계산이며 "
     "미래 수익을 보장하지 않습니다."),
    ("2. 수집 항목 (초안)",
     "로그인 식별자(이메일과 플랫폼 계정 식별자), 초대 수락 기록, 이용자가 입력한 "
     "포트폴리오(종목·시장·수량 또는 평가액·비중), 생성한 보고서와 작업 상태, "
     "사용량·비용 원장, 그리고 초대 발급/철회·계정 삭제·내보내기 같은 운영 감사 "
     "기록을 수집합니다. 증권 계좌번호와 계좌 비밀번호는 수집하지 않습니다."),
    ("3. 보유 기간 (초안)",
     "계정이 유지되는 동안 보관합니다. 초대 코드는 발급 후 24시간, 로그인 세션은 "
     "최대 8시간 유효합니다. 종료된 작업 기록과 정산 완료 비용 원장은 운영·정산 "
     "목적으로 일정 기간(런북 기준 작업 90일, 원장 400일) 보관한 뒤 정리합니다."),
    ("4. 삭제와 백업 만료 (초안)",
     "계정을 삭제하면 라이브 데이터베이스의 포트폴리오·보고서·세션은 즉시 "
     f"삭제됩니다. 다만 삭제 이전에 만들어진 백업에는 최대 {BACKUP_RETENTION_DAYS}일 "
     "동안 사본이 남을 수 있으며, 그 기간이 지나면 만료됩니다. 백업을 복원하는 "
     "경우 삭제·철회 기록을 다시 적용한 뒤에만 서비스를 재개합니다."),
    ("5. 운영자 열람 가능성 (초안)",
     "포트폴리오와 보고서는 현재 서버에 암호화되지 않은 평문으로 저장됩니다. "
     "따라서 운영자(서비스를 운영하는 개인)가 기술적으로 저장 내용을 열람할 수 "
     "있는 구조입니다. 이 점을 이해하고, 공개되어도 되는 범위만 입력하세요."),
    ("6. 모델 전송 범위 (초안)",
     "AI 요약이 켜진 경우에만, 요약 검증에 필요한 최소 정보(보유 종목 수, "
     "가장 큰 비중과 그 종목, 상위 3종목 합산 비중, 기준일)가 모델 제공자"
     "(OpenAI)에게 전송됩니다. 수량과 평가액 같은 절대 금액, 이메일과 계정 "
     "식별자는 전송하지 않습니다. 심층 분석은 현재 실모델로 전송되지 "
     "않습니다. 제공자는 API로 보낸 자료를 모델 학습에 사용하지 않으며, "
     "응답 저장을 끈 상태로 호출하지만, 남용 방지 로그에 프롬프트와 응답이 "
     "최대 30일 보관될 수 있습니다(법령이나 안전상 필요한 경우 더 길 수 "
     "있음). 별도 무보관(Zero Data Retention) 승인을 받은 상태가 아니므로 "
     "무보관을 보장하지 않습니다. 처리는 기본적으로 전 세계 인프라에서 "
     "이뤄질 수 있으며, 한국 지역은 저장 전용이라 한국 내 처리만을 보장하지 "
     "않습니다. 계정을 삭제해도 이미 전송된 자료의 제공자 로그는 위 기간이 "
     "지나야 만료됩니다. AI가 꺼져 있으면 모델 전송이 일어나지 않습니다."),
    ("7. 데이터 지연과 partial 표시 (초안)",
     "시세와 공시 자료는 지연되거나 일부만 확보될 수 있습니다. 자료가 부족하면 "
     "보고서는 부분 완료(partial)로 표시되고 그 사유가 함께 적힙니다. partial "
     "보고서의 수치는 확정값으로 취급하지 마세요."),
    ("8. 중단·쿼터 변경·초대 철회 (초안)",
     "운영자는 비용·보안·운영 사정에 따라 AI 기능을 중단하거나, 계정별 사용 "
     "쿼터를 변경하거나, 초대와 계정 접근을 철회할 수 있습니다. 초대 코드는 "
     "양도할 수 없으며, 제3자에게 전달된 경우 접근이 철회될 수 있습니다."),
)


def terms_payload():
    return {
        "version": TERMS_VERSION,
        "draft": True,
        "notice": "아래 문구는 운영자 확인 전 초안이며 법률 자문이 아닙니다.",
        "backup_retention_days": BACKUP_RETENTION_DAYS,
        "disclaimer": DISCLAIMER,
        "sections": [{"title": title, "body": body} for title, body in SECTIONS],
    }
