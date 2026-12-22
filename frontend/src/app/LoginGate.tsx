import { useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { api } from "../lib/api";
import { useSession } from "../lib/session";
import { Wordmark } from "../lib/Logo";
import { syntheticWorkspace } from "./workspaceContext";
import "./login.css";

type LoginReply = { state?: string; url?: string; job_running?: number };
type LoginFormProps = { renewing?: boolean; onDone: () => Promise<boolean> };

function verificationUrl(value: unknown) {
  if (typeof value !== "string") return "";
  try {
    const url = new URL(value, window.location.origin);
    if (syntheticWorkspace() && url.origin === window.location.origin && url.pathname === "/__fixture/biometrics") return url.href;
    if (url.origin === "https://api.worldquantbrain.com" && !url.username && !url.password && !url.hash &&
      /^\/authentication\/[A-Za-z0-9_./~-]+$/.test(url.pathname)) return url.href;
  } catch { /* Invalid challenges never get a link. */ }
  return "";
}

export function AuthLanding({ checking, expired, destination }: {
  checking: boolean; expired?: boolean; destination?: string;
}) {
  const { refresh } = useSession();
  const [slow, setSlow] = useState(false);
  const [allowLogin, setAllowLogin] = useState(false);
  useEffect(() => {
    if (!checking) { setSlow(false); setAllowLogin(false); return; }
    const timer = window.setTimeout(() => setSlow(true), 12000);
    return () => window.clearTimeout(timer);
  }, [checking]);
  const verifying = checking && !allowLogin;
  return <main className="auth-landing">
    <section className="auth-copy">
      <div className="auth-brand"><Wordmark markSize={38} fontSize={22} /></div>
      <h1>Không gian nghiên cứu alpha</h1>
      <p>Dùng tài khoản WorldQuant BRAIN để mở dữ liệu, ca mô phỏng và hồ sơ alpha đã lưu.</p>
      {syntheticWorkspace() && <span className="workspace-environment">Dữ liệu giả lập</span>}
      {destination && <p className="auth-trust">Đích sau xác minh <strong>{destination}</strong></p>}
      <p className="auth-credit">ACE Studio · Fred Mwaniki</p>
    </section>
    <section className="auth-card" aria-labelledby="sign-in-heading">
      <header>
        <h2 id="sign-in-heading">{verifying ? "Checking your BRAIN session…" : "Sign in to continue"}</h2>
        <p>{verifying ? "Đang kiểm tra phiên đã lưu trước khi mở workspace." :
          expired ? "Phiên BRAIN đã hết hạn. Xác minh lại để tiếp tục." :
            "Đăng nhập từ web hoặc dùng Telegram nếu bot đã liên kết."}</p>
      </header>
      {verifying ? <div className="auth-checking">
        <p role="status">Đang xác nhận tài khoản BRAIN…</p>
        {slow && <div className="workspace-actions">
          <button type="button" className="btn ghost" onClick={() => void refresh()}>Retry verification</button>
          <button type="button" className="btn ghost" onClick={() => setAllowLogin(true)}>Sign in instead</button>
        </div>}
      </div> : <BrainLoginForm onDone={refresh} />}
    </section>
  </main>;
}

export function LoginGate() {
  const { s, loginOpen, closeLogin, refresh } = useSession();
  const dialogRef = useRef<HTMLDialogElement>(null);
  const open = loginOpen && s.ok;

  useLayoutEffect(() => {
    const dialog = dialogRef.current;
    if (!open || !dialog) return;
    const opener = document.activeElement;
    dialog.showModal();
    return () => {
      dialog.close();
      if (opener instanceof HTMLElement && opener.isConnected) opener.focus({ preventScroll: true });
    };
  }, [open]);

  if (!open) return null;
  return <dialog ref={dialogRef} className="login-box login-renew" aria-labelledby="renew-session-title"
    onCancel={event => { event.preventDefault(); closeLogin(); }}
    onClick={event => { if (event.target === event.currentTarget) closeLogin(); }}>
    <header className="login-header">
      <h2 id="renew-session-title">Renew your BRAIN session</h2>
      <button type="button" className="btn ghost sm" onClick={closeLogin} aria-label="Close renewal" autoFocus>×</button>
    </header>
    <BrainLoginForm renewing onDone={async () => {
      const verified = await refresh();
      if (verified) closeLogin();
      return verified;
    }} />
  </dialog>;
}

function BrainLoginForm({ onDone, renewing = false }: LoginFormProps) {
  const { s, refresh } = useSession();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const [url, setUrl] = useState("");
  const [busy, setBusy] = useState(false);
  const [forcePrompt, setForcePrompt] = useState(false);
  const [saved, setSaved] = useState(false);
  const [changeCredentials, setChangeCredentials] = useState(false);
  const [telegram, setTelegram] = useState(false);
  const [telegramWaiting, setTelegramWaiting] = useState<{ remaining: number; generation?: string } | null>(null);
  const running = useRef(false);
  const mounted = useRef(true);
  const errorId = useId();
  const useSaved = saved && !changeCredentials;

  useEffect(() => {
    mounted.current = true;
    void api.get<{ credentials_saved?: boolean }>("/settings/login/status").then(result => {
      if (mounted.current) setSaved(result.credentials_saved === true);
    });
    void api.get<{ available?: boolean }>("/session/telegram/status").then(result => {
      if (mounted.current) setTelegram(result.available === true);
    });
    return () => { mounted.current = false; };
  }, []);

  useEffect(() => {
    if (!telegramWaiting) return;
    const tick = window.setInterval(() => void refresh(), 5000);
    return () => window.clearInterval(tick);
  }, [refresh, telegramWaiting]);

  useEffect(() => {
    if (!telegramWaiting || !s.ok || s.remaining < 600) return;
    const renewed = s.generation && telegramWaiting.generation
      ? s.generation !== telegramWaiting.generation : s.remaining > telegramWaiting.remaining;
    if (renewed) {
      setTelegramWaiting(null);
      void onDone();
    }
  }, [onDone, s, telegramWaiting]);

  async function perform(operation: () => Promise<void>) {
    if (running.current) return;
    running.current = true;
    setBusy(true);
    setError("");
    try { await operation(); }
    finally {
      running.current = false;
      if (mounted.current) setBusy(false);
    }
  }

  async function confirmAccount() {
    setPassword("");
    setEmail("");
    setUrl("");
    setMessage("Đang xác nhận tài khoản BRAIN…");
    await onDone();
  }

  async function begin(force = false) {
    if (!useSaved && (!email.trim() || !password)) {
      setError("Nhập email và mật khẩu BRAIN để tiếp tục.");
      return;
    }
    await perform(async () => {
      setForcePrompt(false);
      setUrl("");
      setMessage("Đang gửi yêu cầu xác thực…");
      const result = await api.post<LoginReply>("/settings/login/begin", {
        email: useSaved ? null : email.trim(), password: useSaved ? null : password, force,
      });
      if (!mounted.current) return;
      if (result.job_running && !force) {
        setMessage("");
        setForcePrompt(true);
      } else if (result.state === "done" && !result.error) {
        await confirmAccount();
      } else if (result.state === "biometrics" && !result.error) {
        const link = verificationUrl(result.url);
        if (!link) {
          setPassword("");
          setMessage("");
          setError("Liên kết xác minh không hợp lệ. Hãy thử lại từ ACE Studio.");
          return;
        }
        setPassword("");
        setMessage("Mở trang BRAIN để tự xác minh, sau đó quay lại xác nhận.");
        setUrl(link);
      } else {
        setPassword("");
        setMessage("");
        setError("Đăng nhập BRAIN chưa thành công. Kiểm tra thông tin rồi thử lại.");
      }
    });
  }

  async function finish() {
    await perform(async () => {
      setMessage("Đang kiểm tra kết quả xác minh…");
      const result = await api.postTimed<LoginReply>("/settings/login/complete", {}, 35000);
      if (!mounted.current) return;
      if (result.state === "done" && !result.error) await confirmAccount();
      else {
        setMessage("");
        setError("BRAIN chưa xác nhận sinh trắc học. Hoàn tất xác minh trên BRAIN rồi thử lại.");
      }
    });
  }

  async function requestTelegram() {
    await perform(async () => {
      setMessage("");
      const messages: Record<string, string> = {
        sent: "Mở Telegram, chọn Xác thực BRAIN và hoàn tất xác minh.",
        pending: "Đã có yêu cầu trong Telegram. Mở bot để tiếp tục.",
        busy: "Có ca đang hoạt động. Chờ ca dừng an toàn rồi thử lại.",
        waiting: "Đã gửi yêu cầu gần đây. Đợi một lúc trước khi thử lại.",
        unavailable: "Bot chưa sẵn sàng. Có thể đăng nhập từ web.",
      };
      try {
        const response = await fetch("/api/session/telegram/renew", {
          method: "POST", credentials: "same-origin", cache: "no-store",
          headers: { "Content-Type": "application/json", "X-Memetic-Request": "1" }, body: "{}",
        });
        const result = response.ok ? await response.json() : {};
        if (!mounted.current) return;
        setMessage(messages[result.state] || messages.unavailable);
        if (result.state === "sent" || result.state === "pending") {
          setTelegramWaiting({ remaining: s.remaining, generation: s.generation });
        }
      } catch { if (mounted.current) setError(messages.unavailable); }
    });
  }

  return <form className="auth-form" onSubmit={event => {
    event.preventDefault();
    if (url) void finish(); else void begin();
  }}>
    <div className="auth-form-body">
      {renewing && <p className="auth-renew-note">Xác minh phiên để tiếp tục làm việc. ACE sẽ kiểm tra lại tài khoản trước khi mở đích.</p>}
      {url ? <a className="auth-bio-link" href={url} target="_blank" rel="noopener noreferrer">Open biometrics page ↗</a>
        : useSaved ? <div className="auth-saved">
          <span><strong>Có thông tin đăng nhập đã lưu</strong><small>Có thể dùng lại thông tin lưu tại máy.</small></span>
          <button type="button" className="text-action" onClick={() => { setChangeCredentials(true); setError(""); }}>Use different credentials</button>
        </div> : <div className="auth-fields">
          <label className="fld"><span>Email</span><input type="email" autoComplete="username" inputMode="email"
            value={email} onChange={event => setEmail(event.target.value)} aria-describedby={error ? errorId : undefined}
            aria-invalid={!!error} autoFocus={!renewing} /></label>
          <label className="fld"><span>Password</span><input type="password" autoComplete="current-password"
            value={password} onChange={event => setPassword(event.target.value)}
            aria-describedby={error ? errorId : undefined} aria-invalid={!!error} /></label>
          {saved && <button type="button" className="text-action" onClick={() => {
            setChangeCredentials(false); setEmail(""); setPassword(""); setError("");
          }}>Use saved credentials instead</button>}
        </div>}
      {error && <p id={errorId} className="auth-message auth-error" role="alert">{error}</p>}
      {message && <p className="auth-message" role="status">{message}</p>}
      {forcePrompt && <div className="auth-message" role="group" aria-label="Xác nhận phiên đang chạy">
        <p>Có tác vụ đang chạy. Đăng nhập lại có thể làm tác vụ mất phiên BRAIN.</p>
        <div className="workspace-actions">
          <button type="button" className="btn ghost" onClick={() => setForcePrompt(false)}>Hủy</button>
          <button type="button" className="btn danger" onClick={() => void begin(true)}>Log in anyway</button>
        </div>
      </div>}
    </div>
    <div className="auth-actions">
      <button type="submit" className="btn auth-primary" disabled={busy || forcePrompt}>
        {url ? "Finish biometrics" : renewing ? "Renew session" : "Sign in to BRAIN"}
      </button>
      {telegram && !url && <button type="button" className="btn ghost" onClick={() => void requestTelegram()}
        disabled={busy || !!telegramWaiting}>Xác thực qua Telegram</button>}
    </div>
  </form>;
}
