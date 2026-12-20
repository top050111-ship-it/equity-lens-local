import { Component, type ReactNode } from "react";

// Last-resort render boundary: a malformed payload or a component bug
// must show a recoverable message instead of a blank page. "다시 시도"
// remounts the subtree; "페이지 새로고침" is the hard reset. Unsaved
// drafts live above the tab panels, so a subtree reset does not lose
// them, but a full reload can — the copy says so.
export class ErrorBoundary extends Component<
  {children: ReactNode; label?: string},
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
