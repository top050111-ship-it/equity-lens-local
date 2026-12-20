import { Component, type ReactNode } from "react";

// Last-resort render boundary: a malformed payload or a component bug
// must show a recoverable message instead of a blank page. "다시 시도"
// remounts the subtree; "페이지 새로고침" is the hard reset.
// Compact mode wraps one hosted tab panel: the workspace above it
// stays mounted, so the portfolio draft, import preview and invite
// code survive and other tabs remain reachable; only state local to
// the crashed panel is lost on retry. The full-page mode is the
// app-level boundary, where a reload can lose unsaved edits — the
// copy in each mode says exactly that.
export class ErrorBoundary extends Component<
  {children: ReactNode; label?: string; compact?: boolean},
  {failed: boolean}
> {
  state = {failed: false};

  static getDerivedStateFromError() {
    return {failed: true};
  }

  componentDidCatch(error: unknown) {
    // Keep the cause in the console for diagnosis; never render raw
    // error text (it may contain payload fragments) to the user.
    console.error("ErrorBoundary", this.props.label ?? "app", error);
  }

  render() {
    if (!this.state.failed) return this.props.children;
    if (this.props.compact) {
      return <section className="card" style={{lineHeight: 1.6}}>
        <h2 style={{fontSize: 18}}>이 탭 화면을 표시하지 못했습니다</h2>
        <p role="alert">일시적인 오류이거나 예상과 다른 응답을 받았습니다.
          저장된 포트폴리오와 보고서는 그대로이며, 저장되지 않은 포트폴리오
          편집 내용과 표시 중인 초대 코드도 유지됩니다. 다른 탭으로
          이동할 수도 있습니다. 이 탭에서 입력 중이던 다른 내용은
          다시 시도하면 사라질 수 있고, 페이지를 새로고침하면 저장되지
          않은 편집 내용도 사라집니다.</p>
        <div style={{display: "flex", gap: 8}}>
          <button type="button" onClick={() => this.setState({failed: false})}>이 탭 다시 시도</button>
          <button type="button" onClick={() => location.reload()}>페이지 새로고침</button>
        </div>
      </section>;
    }
    return <main style={{maxWidth: 560, margin: "10vh auto", padding: "0 20px",
      fontFamily: "system-ui, sans-serif", lineHeight: 1.6}}>
      <h1 style={{fontSize: 22}}>화면을 표시하지 못했습니다</h1>
      <p role="alert">일시적인 오류이거나 예상과 다른 응답을 받았습니다.
        다시 시도해도 저장된 포트폴리오와 보고서는 그대로입니다.
        저장되지 않은 편집 내용은 새로고침하면 사라질 수 있습니다.</p>
      <div style={{display: "flex", gap: 8}}>
        <button type="button" onClick={() => this.setState({failed: false})}>다시 시도</button>
        <button type="button" onClick={() => location.reload()}>페이지 새로고침</button>
      </div>
    </main>;
  }
}
