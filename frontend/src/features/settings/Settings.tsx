import { useEffect, useId, useRef, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { api } from "../../lib/api";
import { useDisplayDensity } from "../../lib/useDisplayDensity";
import { useSession } from "../../lib/session";
import { useTheme } from "../../lib/useTheme";
import { useToast } from "../../lib/toast";
import { WorkspaceHeading } from "../ReviewWorkspace";
import { SupportModal } from "../support/SupportModal";
import { TelegramSettings } from "./TelegramSettings";
import { useAnimationQuality, ANIMATION_QUALITIES } from "../../lib/useAnimationQuality";
import "./settings.css";

const providers: Record<string, string> = {
  claude: "Claude (Anthropic)", openai: "OpenAI", gemini: "Gemini", deepseek: "DeepSeek",
  groq: "Groq", huggingface: "Hugging Face", openrouter: "OpenRouter", mistral: "Mistral",
  together: "Together AI", xai: "xAI (Grok)",
};
const sections = [
  ["workspace", "Không gian làm việc"], ["session", "Phiên ACE"], ["display", "Hiển thị"],
  ["ai", "AI & Models"], ["telegram", "Telegram"], ["about", "Hỗ trợ & phiên bản"],
] as const;

export function Settings() {
  const [params] = useSearchParams();
  const section = sections.find(([id]) => id === params.get("section"))?.[0] ?? "workspace";
  return <div className="settings-workspace review-workspace route-workspace">
    <WorkspaceHeading title="Settings" description="Quản lý phiên, hiển thị, kết nối và hỗ trợ ACE Studio." />
    <nav className="settings-tabs" aria-label="Nhóm cài đặt">
      {sections.map(([id, label]) => <Link key={id} to={id === "workspace" ? "/settings" : "/settings?section=" + id}
        aria-current={id === section ? "page" : undefined}>{label}</Link>)}
    </nav>
    <div className="settings-stage">
      {section === "workspace" && <WorkspaceSettings />}
      {section === "session" && <SessionSettings />}
      {section === "display" && <DisplaySettings />}
      {section === "ai" && <ProviderSettings />}
      {section === "telegram" && <TelegramSettings />}
      {section === "about" && <AboutSettings />}
    </div>
  </div>;
}

function WorkspaceSettings() {
  const { toast } = useToast();
  const [tag, setTag] = useState(() => localStorage.getItem("ace2-tag") || "");
  const [winner, setWinner] = useState(() => localStorage.getItem("ace2-winnertag") || "");
  return <section className="settings-card settings-card-wide">
    <WorkspaceHeading level={2} title="Nhãn nghiên cứu" description="Nhãn tùy chọn cho công việc mô phỏng." />
    <form className="settings-stack" onSubmit={event => {
      event.preventDefault();
      localStorage.setItem("ace2-tag", tag);
      localStorage.setItem("ace2-winnertag", winner);
      toast("Đã lưu nhãn mô phỏng.", "ok");
    }}>
      <div className="settings-form-grid">
        <label className="fld"><span>Mọi alpha</span><input value={tag} onChange={event => setTag(event.target.value)} /></label>
        <label className="fld"><span>Alpha đạt</span><input value={winner} onChange={event => setWinner(event.target.value)} /></label>
      </div>
      <footer><button className="btn">Lưu nhãn</button></footer>
    </form>
  </section>;
}

function SessionSettings() {
  const { s, openLogin, refresh } = useSession();
  const [checking, setChecking] = useState(false);
  return <section className="settings-card settings-card-wide">
    <WorkspaceHeading level={2} title="Phiên ACE" description="Phiên BRAIN áp dụng cho workspace này." />
    <dl className="settings-facts">
      <div><dt>Tài khoản</dt><dd>{s.display_name || s.user_id}</dd></div>
      <div><dt>Trạng thái</dt><dd><span className="review-badge" data-tone={s.remaining < 600 ? "warn" : "ok"}>
        {s.remaining < 600 ? "Sắp hết hạn" : "Đã xác minh"}</span></dd></div>
      <div><dt>Thời gian còn lại</dt><dd>{s.remaining_human || "Chưa có mốc"}</dd></div>
    </dl>
    <footer>
      <button type="button" className="btn" onClick={openLogin}>Renew BRAIN session</button>
      <button type="button" className="btn ghost" disabled={checking} onClick={async () => {
        setChecking(true); await refresh(); setChecking(false);
      }}>{checking ? "Đang kiểm tra…" : "Kiểm tra lại phiên"}</button>
    </footer>
  </section>;
}

function DisplaySettings() {
  const { theme, setTheme } = useTheme();
  const { density, setDensity } = useDisplayDensity();
  const { quality, setQuality } = useAnimationQuality();
  return <section className="settings-card settings-card-wide">
    <WorkspaceHeading level={2} title="Hiển thị" />
    <div className="settings-form-grid">
      <label className="fld"><span>Giao diện</span><select aria-label="Giao diện" value={theme} onChange={event => setTheme(event.target.value)}>
        <option value="dark">Tối</option><option value="light">Sáng</option>
      </select></label>
      <label className="fld"><span>Mật độ</span><select aria-label="Mật độ" value={density} onChange={event => {
        const next = event.target.value;
        if (next === "standard" || next === "comfortable") setDensity(next);
      }}>
        <option value="standard">Chuẩn</option><option value="comfortable">Thoải mái</option>
      </select></label>
      <label className="fld"><span>Chất lượng chuyển động nền</span><select value={quality} onChange={event => setQuality(event.target.value)}>
        {ANIMATION_QUALITIES.map(item => <option key={item.id} value={item.id}>{item.label}</option>)}
      </select></label>
    </div>
  </section>;
}

type KeyStatus = Record<string, boolean>;
type ProviderResponse = { available?: string[]; preferred?: string };
type Models = { models: string[]; current: string; default?: string };
const knownProvider = (value?: string) => !!value && Object.prototype.hasOwnProperty.call(providers, value);

function ProviderSettings() {
  const [status, setStatus] = useState<KeyStatus>();
  const [profile, setProfile] = useState<ProviderResponse>();
  const [provider, setProvider] = useState("gemini");
  const [modelData, setModelData] = useState<{ provider: string; data: Models }>();
  const [keyProvider, setKeyProvider] = useState("gemini");
  const [secret, setSecret] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const [revision, setRevision] = useState(0);
  const modelId = useId();
  const providerRef = useRef(provider);
  providerRef.current = provider;
  const models = modelData?.provider === provider ? modelData.data : undefined;

  useEffect(() => {
    let current = true;
    void Promise.all([
      api.get<{ status?: Record<string, { set?: boolean }> }>("/settings/keys"),
      api.get<ProviderResponse>("/settings/providers"),
    ]).then(([keys, options]) => {
      if (!current) return;
      if (keys.error || options.error) setError("Chưa đọc được cấu hình AI tại máy.");
      else {
        setStatus(Object.fromEntries(Object.keys(providers).map(id => [id, keys.status?.[id]?.set === true])));
        setProfile({ preferred: knownProvider(options.preferred) ? options.preferred : "",
          available: options.available?.filter(knownProvider) ?? [] });
        if (revision === 0 && options.preferred && knownProvider(options.preferred)) {
          setProvider(options.preferred);
          setKeyProvider(options.preferred);
        }
      }
    });
    return () => { current = false; };
  }, [revision]);

  useEffect(() => {
    let current = true;
    void api.get<Models>(`/settings/providers/${provider}/models?live=false`).then(result => {
      if (!current) return;
      if (result.error) setError("Chưa đọc được model đã lưu.");
      else setModelData({ provider, data: result });
    });
    return () => { current = false; };
  }, [provider]);

  async function act(operation: () => Promise<void>) {
    setBusy(true); setMessage(""); setError("");
    try { await operation(); }
    catch { setError("Không cập nhật được cấu hình AI. Hãy thử lại."); }
    finally { setBusy(false); }
  }

  async function changeKey(mode: "save" | "delete" | "clear") {
    if (mode === "save" && !secret.trim()) return;
    if (mode !== "save" && !window.confirm(mode === "clear" ? "Xóa toàn bộ khóa AI đã lưu?" : "Xóa khóa AI đã chọn?")) return;
    await act(async () => {
      const result = mode === "save" ? await api.post("/settings/keys", { updates: { [keyProvider]: secret.trim() } }) :
        await api.post(mode === "clear" ? "/settings/keys/clear" : `/settings/keys/${keyProvider}/delete`);
      if (result.error) { setError("Không lưu được thay đổi của khóa AI."); return; }
      setSecret("");
      setMessage(mode === "save" ? "Đã lưu khóa tại máy." : "Đã xóa khóa đã chọn.");
      setRevision(value => value + 1);
    });
  }

  return <>
    <section className="settings-card settings-card-wide">
      <WorkspaceHeading level={2} title="AI & Models" description="Xem cấu hình đã lưu. Tải model trực tuyến và kiểm tra kết nối chỉ chạy khi bạn yêu cầu." />
      <div className="settings-form-grid">
        <label className="fld"><span>Provider ưu tiên</span><select value={profile?.preferred || ""} disabled={busy || !profile}
          onChange={event => {
            const value = event.target.value;
            void act(async () => {
              const result = await api.post("/settings/providers", { preferred: value });
              if (result.error) setError("Không lưu được provider ưu tiên.");
              else { setMessage("Đã lưu provider ưu tiên."); setRevision(n => n + 1); }
            });
          }}>
          <option value="">Tự động</option>
          {Array.from(new Set([...(profile?.available ?? []), profile?.preferred].filter(Boolean))).map(id =>
            <option key={id} value={id}>{providers[id!]}</option>)}
        </select></label>
        <label className="fld"><span>Provider để xem model</span><select value={provider} disabled={busy}
          onChange={event => { setProvider(event.target.value); setError(""); setMessage(""); }}>
          {Object.entries(providers).map(([id, name]) => <option key={id} value={id}>{name}</option>)}
        </select></label>
        <label className="fld" htmlFor={modelId}><span>Model</span>
          <select id={modelId} aria-label="Model" value={models?.current || ""} disabled={busy || !models}
            onChange={event => {
              const value = event.target.value;
              void act(async () => {
                const result = await api.post<{ current?: string }>(`/settings/providers/${provider}/model`, { model: value });
                if (result.error) setError("Không lưu được model cho provider này.");
                else if (models) {
                  setModelData({ provider, data: { ...models, current: result.current ?? value } });
                  setMessage("Đã lưu model.");
                }
              });
            }}>
            <option value="">Mặc định của provider</option>
            {Array.from(new Set([models?.current, ...(models?.models ?? [])].filter(Boolean))).map(id =>
              <option key={id} value={id}>{id}</option>)}
          </select>
        </label>
      </div>
      <footer>
        <button className="btn ghost" disabled={busy} onClick={() => void act(async () => {
          const result = await api.get<Models>(`/settings/providers/${provider}/models?live=true`);
          if (result.error) setError("Chưa tải được danh sách model.");
          else if (providerRef.current === provider) setModelData({ provider, data: result });
        })}>Tải danh sách model</button>
        <button className="btn ghost" disabled={busy || status?.[provider] !== true}
          onClick={() => void act(async () => {
            const result = await api.post<{ ok?: boolean }>(`/settings/providers/${provider}/test`);
            if (result.ok) setMessage("Kết nối provider đã xác minh.");
            else setError("Không xác minh được kết nối provider.");
          })}>Test selected provider</button>
      </footer>
    </section>
    <section className="settings-card settings-card-wide">
      <WorkspaceHeading level={2} title="Khóa API lưu tại máy" />
      <form onSubmit={event => { event.preventDefault(); void changeKey("save"); }}>
        <div className="key-workbench">
          <label className="fld"><span>Provider</span><select value={keyProvider} disabled={busy}
            onChange={event => { setKeyProvider(event.target.value); setSecret(""); setError(""); setMessage(""); }}>
            {Object.entries(providers).map(([id, name]) => <option key={id} value={id}>{name}</option>)}
          </select></label>
          <label className="fld"><span>API key</span><input type="password" autoComplete="new-password" spellCheck={false}
            value={secret} onChange={event => setSecret(event.target.value)} disabled={busy} /></label>
          <button className="btn" disabled={busy || !secret.trim()}>Save key</button>
        </div>
      </form>
      <footer>
        <span className="review-badge" data-tone={status?.[keyProvider] ? "ok" : undefined}>
          {!status ? "Đang đọc trạng thái" : status[keyProvider] ? "Đã cấu hình" : "Chưa cấu hình"}</span>
        <button type="button" className="btn ghost" disabled={busy || status?.[keyProvider] !== true}
          onClick={() => void changeKey("delete")}>Xóa khóa đã chọn</button>
        <button type="button" className="btn ghost" disabled={busy || !status || !Object.values(status).some(Boolean)}
          onClick={() => void changeKey("clear")}>Xóa toàn bộ khóa AI</button>
      </footer>
    </section>
    {error && <p className="settings-result bad" role="alert">{error}</p>}
    {message && <p className="settings-result good" role="status">{message}</p>}
  </>;
}

type Update = { current?: string; latest?: string; frozen?: boolean; available?: boolean };
function AboutSettings() {
  const { toast, toastErr } = useToast();
  const [supportOpen, setSupportOpen] = useState(false);
  const [update, setUpdate] = useState<Update>();
  const [busy, setBusy] = useState(false);
  return <>
    <section className="settings-card">
      <WorkspaceHeading level={2} title="Hỗ trợ" description="Gửi lỗi hoặc đề xuất cho người duy trì ACE Studio." />
      <footer><button className="btn ghost" onClick={() => setSupportOpen(true)}>Report an issue</button></footer>
    </section>
    <section className="settings-card">
      <WorkspaceHeading level={2} title="Phiên bản ACE Studio" />
      <p>{!update ? "Chưa kiểm tra bản cập nhật." :
        update.frozen === false ? "Bản cài từ mã nguồn" : update.available ? "Có phiên bản " + update.latest : "Đã cập nhật"}
        {update?.current && " · Đang chạy " + update.current}</p>
      <footer>
        <button className="btn ghost" disabled={busy} onClick={async () => {
          setBusy(true);
          const result = await api.get<Update>("/update/check");
          setBusy(false);
          if (result.error && !result.current) toastErr("Chưa kiểm tra được bản cập nhật.");
          else setUpdate(result);
        }}>Kiểm tra cập nhật</button>
        {update?.available && <button className="btn" disabled={busy} onClick={async () => {
          if (!window.confirm("Cập nhật rồi khởi động lại ACE Studio?")) return;
          setBusy(true);
          const result = await api.post("/update/apply");
          if (result.error) { setBusy(false); toastErr("Cập nhật chưa thành công."); }
          else toast("Đang cập nhật ACE Studio.");
        }}>Cập nhật và khởi động lại</button>}
      </footer>
    </section>
    <SupportModal open={supportOpen} onClose={() => setSupportOpen(false)} />
  </>;
}
