const errors: Record<string, string> = {
  sign_in_required: "ChatGPT로 로그인해 주세요.",
  session_required: "세션이 만료되었거나 철회되었습니다. 다시 로그인해 주세요.",
  invitation_invalid: "이 이메일의 유효한 일회용 초대 코드를 확인해 주세요.",
  permission_required: "이 계정에는 접근 권한이 없습니다.",
  origin_denied: "현재 접속 주소에서 요청을 확인하지 못했습니다. 페이지를 다시 열고 시도해 주세요.",
  not_found: "요청한 저장물을 찾을 수 없습니다.",
  invalid_input: "입력한 데이터의 형식과 합계를 확인해 주세요.",
  portfolio_changed: "저장 내역이 변경됐습니다. 다시 불러온 후 시도하세요.",
  analysis_unavailable: "현재 이 계정에서 해당 AI 분석을 실행할 수 없습니다.",
  analysis_already_saved: "이 보고서에 이미 같은 분석 결과가 저장되어 있습니다.",
  deep_symbol_limit: "종목 수가 심층 분석 범위를 초과합니다.",
  quota_exhausted: "사용 가능 횟수 또는 예산에 도달했습니다.",
  queue_full: "대기 중인 작업이 많습니다. 잠시 후 다시 요청해 주세요.",
  intent_conflict: "분석 요청이 이미 등록되어 있습니다.",
  billing_unknown: "청구 내역이 확인될 때까지 이 분석을 다시 실행할 수 없습니다.",
  service_unavailable: "서비스 연결을 확인하고 다시 시도해 주세요.",
  report_limit: "보고서는 최대 100개 저장할 수 있습니다.",
  deadline: "작업 시간 한도에 도달했습니다.",
  verification_failed: "결과 검증에 실패했습니다.",
  stage_incomplete: "일부 분석 단계의 근거 또는 결과가 부족합니다.",
  worker_interrupted: "분석 작업이 중단되었습니다.",
  analysis_interrupted: "분석을 계속할 수 없습니다.",
  queue_expired: "작업 대기 시간이 만료되었습니다.",
};

export class ApiError extends Error {
  constructor(public status: number, public code: string) {
    super(errors[code] ?? "요청을 완료할 수 없습니다.");
  }
}
export const describe = (error: unknown) => error instanceof Error ? error.message : "요청을 완료할 수 없습니다.";
export const reasonLabel = (reason: string) => errors[reason] ?? reason;
export const apiUrl = (route: string) => "/api/hosted" + route;

export async function api<T>(route: string, method = "GET", body?: unknown): Promise<T> {
  const response = await fetch(apiUrl(route), {
    method, credentials: "same-origin", cache: "no-store",
    headers: body === undefined ? undefined : {"Content-Type": "application/json"},
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (response.status === 204) return undefined as T;
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    throw new ApiError(response.status, data.error ?? "service_unavailable");
  }
  return await response.json() as T;
}
export const won = (n: string | null) => n === null ? "—" : "₩" + Number(n).toLocaleString("ko-KR", {maximumFractionDigits: 0});
export const timestamp = (seconds: number) => new Intl.DateTimeFormat("ko-KR", {
  dateStyle: "medium", timeStyle: "short", timeZone: "Asia/Seoul",
}).format(seconds * 1000);
