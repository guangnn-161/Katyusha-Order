import { useId, useLayoutEffect, useRef, type ReactNode } from "react";
import { workspaceScopeLabel } from "../app/workspaceContext";
import "./executionWorkspace.css";

type Scope = Parameters<typeof workspaceScopeLabel>[0];

export function executionTime(value: string | number | null | undefined) {
  if (value == null || value === "") return "Chưa có mốc";
  const date = typeof value === "number" ? new Date(value * 1000) : new Date(value);
  return Number.isNaN(date.getTime()) ? "Chưa có mốc" : date.toLocaleString("vi-VN");
}

export function ExecutionScope({ scope, children }: { scope: Scope; children?: ReactNode }) {
  return <div className="execution-scope">
    <strong>{workspaceScopeLabel(scope)}</strong>{children}
  </div>;
}

export function ExecutionFacts({ facts }: {
  facts: ReadonlyArray<readonly [string, ReactNode]>
}) {
  return <dl className="execution-facts">{facts.map(([name, value]) => <div key={name}>
    <dt>{name}</dt><dd>{value ?? "Chưa xác minh"}</dd>
  </div>)}</dl>;
}

export function ActionDialog({ title, children, confirmLabel = "Xác nhận lệnh", blocked, pending, close, confirm }: {
  title: string; children: ReactNode; confirmLabel?: string; blocked?: boolean; pending?: boolean;
  close: () => void; confirm: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const closeButton = useRef<HTMLButtonElement>(null);
  const titleId = useId();
  useLayoutEffect(() => {
    const element = dialog.current;
    const opener = document.activeElement;
    if (!element) return;
    element.showModal();
    closeButton.current?.focus();
    return () => {
      element.close();
      if (opener instanceof HTMLElement && opener.isConnected) opener.focus();
    };
  }, []);
  return <dialog className="execution-dialog" ref={dialog} aria-labelledby={titleId}
    onCancel={event => { event.preventDefault(); if (!pending) close(); }}>
    <h3 id={titleId}>{title}</h3>
    {children}
    <footer className="workspace-controls">
      <button className="btn ghost" type="button" ref={closeButton} disabled={pending} onClick={close}>Đóng</button>
      <button className="btn" type="button" disabled={pending || blocked} onClick={confirm}>{confirmLabel}</button>
    </footer>
  </dialog>;
}
