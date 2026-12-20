"""Terms / privacy / disclaimer draft shown before invite acceptance.

DRAFT ONLY: this text is a product draft for the owner's review, not
legal advice and not a reviewed legal document. The owner must confirm
the wording (and the retention/backup periods below) before any real
invitation is sent. Bump TERMS_VERSION whenever the text changes:
accounts that consented to an older version are asked again.

Section 5's wording depends on the deployment's encryption state
(off / transition / on), so consent is recorded against a
state-specific token (``<TERMS_VERSION>:<state>``), never the bare
version: consenting under plaintext wording does not cover the
key-loss disclosure that arrives with encryption, and consenting
under encrypted wording does not cover a rollback to plaintext.
The one coverage exception is transition -> on: the transition
wording already discloses both remaining plaintext rows and key
loss, so finishing reencrypt does not force a second consent.
A bare pre-suffix record matches no state and re-consents once.
"""
from __future__ import annotations

TERMS_VERSION = "2026-12-20-draft-9"
ENCRYPTION_STATES = ("off", "transition", "on")


def consent_version(state: str) -> str:
    """Consent token for one encryption state's wording."""
    if state not in ENCRYPTION_STATES:
        raise ValueError("unknown encryption state")
    return f"{TERMS_VERSION}:{state}"


def consent_covers(recorded: str, state: str) -> bool:
    """Whether a recorded consent token covers the current state.

    Exact state match, plus transition covering on (see module
    docstring). Every other state change -- off to transition/on,
    on to transition/off, transition to off -- needs re-consent.
    """
    if recorded == consent_version(state):
        return True
    return state == "on" and recorded == consent_version("transition")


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
     "기록을 수집합니다. 로그인 세션마다 기기의 대략적인 종류(브라우저·운영체제 "
     "계열)와 네트워크 식별 해시의 일부를 세션 관리 화면 표시용으로 보관합니다"
     "(OIDC 로그인 세션은 네트워크 해시가 없을 수 있습니다). "
     "암호화가 켜진 경우에도 암호화 대상은 포트폴리오·보고서 내용과 개인 API "
     "키(모델 BYOK와 FRED·OpenDART 데이터 키)이며, 이메일·초대 기록·로그인 "
     "식별자·세션 메타데이터·사용량·비용 "
     "원장·감사 기록 같은 운영 메타데이터는 평문으로 저장됩니다. "
     "증권 계좌번호와 계좌 비밀번호는 수집하지 않습니다."),
    ("3. 보유 기간 (초안)",
     "계정이 유지되는 동안 보관합니다. 초대 코드는 발급 후 24시간, 로그인 세션은 "
     "최대 8시간 유효합니다. 종료된 작업 기록과 정산 완료 비용 원장은 운영·정산 "
     "목적으로 일정 기간(런북 기준 작업 90일, 원장 400일) 보관한 뒤 정리합니다."),
    ("4. 삭제와 백업 만료 (초안)",
     "계정을 삭제하면 라이브 데이터베이스의 포트폴리오·보고서·세션은 즉시 "
     f"삭제됩니다. 다만 삭제 이전에 만들어진 백업에는 최대 {BACKUP_RETENTION_DAYS}일 "
     "동안 사본이 남을 수 있으며, 그 기간이 지나면 만료됩니다. 백업을 복원하는 "
     "경우 삭제·철회 기록을 다시 적용한 뒤에만 서비스를 재개합니다."),
    ("5. 운영자 열람 가능성 (초안)", "{encryption_notice}"),
    ("6. 모델 전송 범위 (초안)",
     "AI 요약이 켜진 경우에만, 요약 검증에 필요한 최소 정보(보유 종목 수, "
     "가장 큰 비중과 그 종목, 상위 3종목 합산 비중, 기준일)가 모델 제공자"
     "(OpenAI)에게 전송됩니다. 심층 분석 권한이 있는 계정이 심층 분석을 "
     "실행하면, 보유 종목의 종목·시장·통화와 공개 공시·시세 출처의 내용"
     "(출처 제목·주소·종류 포함), 그리고 그 공개 출처에서 파생된 관찰·"
     "논점·경고 문구가 같은 제공자에게 전송됩니다. 파생 문구에도 보유 "
     "수량·평가액·비중 수치는 넣지 않으며, 그런 수치가 섞인 파생 문구는 "
     "전송 전에 제외합니다. 요약은 "
     "위 비중 %만 전송하고, 심층은 비중도 전송하지 않습니다. 수량과 "
     "평가액 같은 절대 금액, 이메일과 계정 식별자는 요약과 심층 어느 "
     "쪽에도 전송하지 않습니다. 공개 공시·시세·거시 지표 원본은 수집 시각과 "
     "출처와 함께 공유 캐시에 보관되어 다른 이용자의 분석에도 재사용될 "
     "수 있으나, 계정 식별자와 수집에 쓰인 키는 캐시에 저장하지 않고 심층 "
     "분석 결과 자체는 "
     "이용자 간에 재사용하지 않습니다. 제공자는 API로 보낸 자료를 모델 "
     "학습에 사용하지 않으며, "
     "응답 저장을 끈 상태로 호출하지만, 남용 방지 로그에 프롬프트와 응답이 "
     "최대 30일 보관될 수 있습니다(법령이나 안전상 필요한 경우 더 길 수 "
     "있음). 별도 무보관(Zero Data Retention) 승인을 받은 상태가 아니므로 "
     "무보관을 보장하지 않습니다. 처리는 기본적으로 전 세계 인프라에서 "
     "이뤄질 수 있으며, 한국 지역은 저장 전용이라 한국 내 처리만을 보장하지 "
     "않습니다. 계정을 삭제해도 이미 전송된 자료의 제공자 로그는 위 기간이 "
     "지나야 만료됩니다. AI가 꺼져 있으면 모델 전송이 일어나지 않습니다."),
    ("7. 데이터 지연과 partial 표시 (초안)",
     "시세와 공시 자료는 지연되거나 일부만 확보될 수 있습니다. 일별 시세는 "
     "완료된 거래 세션의 종가만 사용하므로 장중 가격은 반영되지 않습니다. "
     "출처가 차단되거나 한도가 소진되는 등 자료가 부족하면 보고서는 부분 "
     "완료(partial)로 표시되고 그 사유가 함께 적힙니다. 만료된 캐시를 "
     "실패한 조회의 대체물로 몰래 사용하지 않습니다. partial 보고서의 "
     "수치는 확정값으로 취급하지 마세요."),
    ("8. 중단·쿼터 변경·초대 철회 (초안)",
     "운영자는 비용·보안·운영 사정에 따라 AI 기능을 중단하거나, 계정별 사용 "
     "쿼터를 변경하거나, 초대와 계정 접근을 철회할 수 있습니다. 초대 코드는 "
     "양도할 수 없으며, 제3자에게 전달된 경우 접근이 철회될 수 있습니다."),
    ("9. 개인 API 키(BYOK)와 로그인 방식 (초안)",
     "운영자가 BYOK를 켠 경우, 이용자는 자기 모델 제공자 API 키를 등록해 "
     "그 키로 AI 분석 비용을 직접 부담할 수 있습니다. 운영자 키 없이 "
     "이용자 부담(BYOK)만 허용하는 구성도 가능하며, 그 경우 운영자 비용 "
     "작업은 열리지 않습니다. 등록한 키는 암호화되어 "
     "저장되고, 이용자가 BYOK로 실행한 작업에서만 해당 제공자에게 전송되며, "
     "운영자 비용 원장과 섞이지 않습니다. 키를 삭제하면 대기 중인 BYOK "
     "작업은 취소되고 실행 중인 작업은 취소 요청되며, 이후 BYOK 작업은 "
     "실행되지 않고 운영자 키로 몰래 대체되지 않습니다. 키를 교체하면 "
     "대기 중인 BYOK 작업은 실행 시점에 새로 등록된 키를 사용합니다. "
     "키 유출·과금에 대한 "
     "책임은 키 소유자에게 있으니 제공자 쪽 사용 한도를 함께 설정하세요. "
     "운영자가 데이터 키 등록을 켠 경우, 이용자는 자기 FRED·OpenDART API "
     "키를 등록할 수 있고 심층 보고서 수집은 운영자 키보다 그 키를 먼저 "
     "사용합니다. 등록한 데이터 키는 암호화되어 저장되고 본인 보고서 "
     "수집에서만 해당 제공자에게 전송되며, 내보내기 파일에는 키와 그 "
     "지문이 포함되지 않습니다. 키가 거부되면 운영자 키로 몰래 대체하지 "
     "않고 그 사유를 적어 부분 완료(partial)로 표시합니다. 데이터 키를 "
     "삭제하면 이후 수집부터 그 키를 사용하지 않습니다. "
     "다만 공개 원본 공유 캐시는 예외입니다. 이미 캐시에 있는 공개 "
     "원본은 키 유효성과 무관하게 재사용될 수 있어, 등록한 키가 "
     "만료·거부 상태여도 캐시만으로 수집이 끝난 보고서는 그 키가 "
     "검증되지 않았다는 사실을 함께 표시합니다. 반대로 개인 키도 "
     "운영자 키도 없는 경우에도 캐시에 있는 공개 원본은 재사용될 수 "
     "있고, 캐시에 없는 자료는 라이브로 조회하지 않고 그 사유를 "
     "적어 부분 완료로 표시합니다. 등록한 데이터 키를 복호화할 수 "
     "없게 되면(암호화 키 교체·손실 등) 그 키로는 수집하지 못하고, "
     "복호화할 수 없다는 사실을 보고서에 표시한 뒤 운영자 키가 "
     "활성화된 경우에 한해 운영자 경로로 수집하거나, 그렇지 않으면 "
     "캐시 재사용 또는 부분 완료로 처리합니다. "
     "로그인은 플랫폼(Sites) 신원 확인이 기본이며, 운영자가 OIDC 로그인을 "
     "켠 경우 그 신원 제공자의 이메일 확인을 거친 계정도 같은 초대·세션 "
     "규칙을 적용받습니다."),
)


ENCRYPTION_ON = (
    "포트폴리오와 보고서는 서버 저장 시 암호화되어 보관됩니다. 다만 서비스를 "
    "실행하는 서버는 요청을 처리하기 위해 복호화 키를 보유하므로, 운영자"
    "(서비스를 운영하는 개인)가 기술적으로 저장 내용을 열람할 수 있는 "
    "구조라는 점은 변하지 않습니다. 암호화는 데이터베이스나 백업이 유출될 "
    "때의 보호이며, 운영자 열람을 막는 장치가 아닙니다. 또한 암호화 키를 "
    "모두 잃으면 저장된 포트폴리오와 보고서는 복구할 수 없습니다. 이 점을 "
    "이해하고, 공개되어도 되는 범위만 입력하세요.")
ENCRYPTION_TRANSITION = (
    "포트폴리오와 보고서는 서버 저장 시 암호화되도록 설정되어 있으나, "
    "아직 암호화로 전환되지 않은 기존 평문 행이 남아 있습니다. 전환이 "
    "끝나기 전까지 그 행은 평문으로 보관되며, 운영자(서비스를 운영하는 "
    "개인)가 기술적으로 저장 내용을 열람할 수 있는 구조라는 점도 "
    "변하지 않습니다. 암호화는 데이터베이스나 백업이 유출될 때의 "
    "보호이며, 운영자 열람을 막는 장치가 아닙니다. 또한 암호화 키를 "
    "모두 잃으면 이미 암호화된 포트폴리오와 보고서는 복구할 수 "
    "없습니다. 이 점을 이해하고, 공개되어도 되는 범위만 입력하세요.")
ENCRYPTION_OFF = (
    "포트폴리오와 보고서는 현재 서버에 암호화되지 않은 평문으로 저장됩니다. "
    "따라서 운영자(서비스를 운영하는 개인)가 기술적으로 저장 내용을 열람할 수 "
    "있는 구조입니다. 이 점을 이해하고, 공개되어도 되는 범위만 입력하세요.")


def terms_payload(encryption_enabled: bool = False,
                  plaintext_remaining: int = 0,
                  state: str | None = None):
    # The encryption wording must match the actual deployment:
    # claiming encryption that is not configured would be false,
    # hiding configured encryption's key-loss risk would be
    # equally misleading, and claiming stored rows are encrypted
    # while legacy plaintext rows remain (keys on, reencrypt not
    # yet run) would be false too -- that state gets its own
    # transitional wording. Default (unknown) is the honest
    # legacy plaintext wording.
    if state is None:
        if not encryption_enabled:
            state = "off"
        elif plaintext_remaining:
            state = "transition"
        else:
            state = "on"
    notice = {"off": ENCRYPTION_OFF,
              "transition": ENCRYPTION_TRANSITION,
              "on": ENCRYPTION_ON}[state]
    return {
        # The version a client echoes back as consent is the
        # state-specific token, so a state flip between fetching
        # the terms and consenting cannot record consent to
        # wording the account never saw.
        "version": consent_version(state),
        "terms_version": TERMS_VERSION,
        "draft": True,
        "notice": "아래 문구는 운영자 확인 전 초안이며 법률 자문이 아닙니다.",
        "backup_retention_days": BACKUP_RETENTION_DAYS,
        "disclaimer": DISCLAIMER,
        "encryption_enabled": bool(encryption_enabled),
        "encryption_state": state,
        # No global plaintext-row count here: /terms answers any
        # platform identity, invited or not, and the count is
        # other accounts' operational detail. Admins see the
        # exact inventory on the admin screen instead.
        "sections": [{"title": title,
                      "body": body.replace("{encryption_notice}", notice)}
                     for title, body in SECTIONS],
    }
