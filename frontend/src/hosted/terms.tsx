import { useEffect, useState } from "react";
import { api, describe, validTerms, type Terms } from "./client";

// Terms / privacy / disclaimer draft. The server is the single source
// of the wording and version; consent is recorded against that version.
export function useTerms() {
  const [terms, setTerms] = useState<Terms | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    api<Terms>("/terms", "GET", undefined, validTerms)
      .then(setTerms)
      .catch(err => setError(describe(err)));
  }, []);
  return {terms, error};
}

export function TermsBox({terms, error, agreed, setAgreed}: {
  terms: Terms | null; error: string;
  agreed: boolean; setAgreed(value: boolean): void;
}) {
  if (error) return <p role="alert" className="alert">약관 안내를 불러오지 못했습니다. {error}</p>;
  if (!terms) return <p role="status">약관 안내 확인 중</p>;
  return <div className="terms-box">
    <p className="muted">{terms.notice} (버전 {terms.version})</p>
    <div className="terms-scroll" tabIndex={0} aria-label="약관·개인정보·면책 안내">
      {terms.sections.map(section => <section key={section.title}>
        <h3>{section.title}</h3><p>{section.body}</p>
      </section>)}
    </div>
    <label className="consent-check">
      <input type="checkbox" checked={agreed}
        onChange={e => setAgreed(e.target.checked)} required />
      위 약관·개인정보 처리·면책 안내를 읽고 동의합니다.
    </label>
  </div>;
}
