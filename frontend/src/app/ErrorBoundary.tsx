import { Component, type ReactNode } from "react";

export class ErrorBoundary extends Component<{ children: ReactNode }, { err: Error | null }> {
  state = { err: null as Error | null };
  static getDerivedStateFromError(err: Error) { return { err }; }
  componentDidCatch() { console.error("ACE screen failed to render."); }
  reset = () => this.setState({ err: null });

  render() {
    if (!this.state.err) return this.props.children;
    return (
      <section className="workspace-error" aria-labelledby="workspace-error-title">
        <div role="alert">
          <h1 id="workspace-error-title">Screen failed to load</h1>
          <p>Thử mở lại màn hình hoặc kiểm tra kết nối với backend ACE tại máy.</p>
        </div>
        <button type="button" className="btn" onClick={this.reset}>Try again</button>
      </section>
    );
  }
}
