import { useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { api } from "../../lib/api";
import { useToast } from "../../lib/toast";

export function SupportModal({ open, onClose }: { open: boolean; onClose: () => void }) {
  const { toast, toastErr } = useToast();
  const [cat, setCat] = useState<"bug" | "idea" | "question">("bug");
  const [msg, setMsg] = useState("");
  const [email, setEmail] = useState("");
  const [logs, setLogs] = useState(false);
  const [busy, setBusy] = useState(false);
  const [fallback, setFallback] = useState("");
  const dialog = useRef<HTMLDialogElement>(null);
  const close = useRef<HTMLButtonElement>(null);

  useLayoutEffect(() => {
    const modal = dialog.current;
    if (!open || !modal) return;
    const opener = document.activeElement;
    modal.showModal();
    close.current?.focus();
    return () => {
      modal.close();
      if (opener instanceof HTMLElement && opener.isConnected) opener.focus({ preventScroll: true });
    };
  }, [open]);

  function dismiss() {
    setMsg("");
    setEmail("");
    setLogs(false);
    setFallback("");
    onClose();
  }
  if (!open) return null;

  async function send() {
    if (!msg.trim() || busy) return;
    setBusy(true);
    setFallback("");
    try {
      const result = await api.post<{ ok?: boolean; error?: string }>("/support/report", {
        category: cat, message: msg, email, include_logs: logs,
      });
      if (result.ok) {
        toast("Thanks — your report was sent.", "ok");
        dismiss();
        return;
      }
      toastErr("Could not send the report.");
    } catch {
      toastErr("Could not send the report.");
    } finally {
      setBusy(false);
    }
    setFallback("ACE Studio issue report\nType: " + cat + "\n" +
      (email ? "From: " + email + "\n" : "") + "\n" + msg.trim());
  }

  async function copyReport() {
    try {
      await navigator.clipboard.writeText(fallback);
      toast("Report copied.");
    } catch {
      toastErr("Clipboard unavailable. Select the report text to copy it.");
    }
  }

  return createPortal(
    <dialog ref={dialog} className="support-modal" aria-labelledby="support-title"
      onCancel={(event) => { event.preventDefault(); if (!busy) dismiss(); }}
      onClick={(event) => { if (!busy && event.target === event.currentTarget) dismiss(); }}>
      <header className="support-header">
        <h2 id="support-title">Report an issue</h2>
        <button type="button" ref={close} className="icon-btn" onClick={dismiss} disabled={busy} aria-label="Close support">×</button>
      </header>
      <div className="modal-body support-body">
        <p className="settings-note">Không đưa mật khẩu, khóa API hoặc token Telegram vào báo cáo.</p>
        <div className="seg" role="group" aria-label="Report type">
          {(["bug", "idea", "question"] as const).map((category) => (
            <button type="button" key={category} aria-pressed={cat === category}
              className={"seg-btn" + (cat === category ? " on" : "")} onClick={() => setCat(category)}>
              {category === "bug" ? "Bug" : category === "idea" ? "Idea" : "Question"}
            </button>
          ))}
        </div>
        <label className="fld"><span>What happened or what would you like?</span>
          <textarea rows={4} value={msg} onChange={(event) => setMsg(event.target.value)}
            placeholder="Describe the issue, steps to reproduce, or your idea…" />
        </label>
        <label className="fld"><span>Your email (optional)</span>
          <input type="email" value={email} onChange={(event) => setEmail(event.target.value)} placeholder="you@example.com" />
        </label>
        <label className="support-logs">
          <input type="checkbox" checked={logs} onChange={(event) => setLogs(event.target.checked)} />
          Attach recent app logs
        </label>
        {fallback && (
          <div className="support-fallback">
            <p role="status">Couldn’t send automatically. Copy your report to send it to the maintainer.</p>
            <pre>{fallback}</pre>
            <button type="button" className="btn ghost sm" onClick={copyReport}>Copy report</button>
          </div>
        )}
      </div>
      <footer className="modal-actions support-actions">
        <button type="button" className="btn ghost sm" onClick={dismiss} disabled={busy}>Cancel</button>
        <button type="button" className="btn sm" onClick={send} disabled={busy || !msg.trim()}>
          {busy ? "Sending…" : "Send report"}
        </button>
      </footer>
    </dialog>,
    document.body
  );
}
