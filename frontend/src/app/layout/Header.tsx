import { useEffect, useLayoutEffect, useRef, useState, type MouseEvent, type RefObject } from "react";
import { api } from "../../lib/api";
import { useMarketContext } from "../../lib/store";
import { useSession } from "../../lib/session";
import { useTheme } from "../../lib/useTheme";
import { useDisplayDensity } from "../../lib/useDisplayDensity";
import { HeaderJobs } from "../HeaderJobs";
import { SupportModal } from "../../features/support/SupportModal";
import { workspaceContext, workspaceScopeLabel } from "../workspaceContext";

interface Props {
  mnemonic: string;
  title: string;
  drawerOpen: boolean;
  commandOpen: boolean;
  slashEnabled: boolean;
  commandTrigger: RefObject<HTMLButtonElement>;
  drawerTrigger: RefObject<HTMLButtonElement>;
  onOpenCommand: () => void;
  onOpenDrawer: () => void;
  onSlashChange: (enabled: boolean) => void;
  onNavigate: (path: string, keyboard: boolean) => void;
}

export function Header({ mnemonic, title, drawerOpen, commandOpen, slashEnabled, commandTrigger,
  drawerTrigger, onOpenCommand, onOpenDrawer, onSlashChange, onNavigate }: Props) {
  const { ctx, transferStudy, exitTransferStudy } = useMarketContext();
  const { s: session, loginOpen, openLogin, refresh } = useSession();
  const { theme, setTheme } = useTheme();
  const { density, setDensity } = useDisplayDensity();
  const [supportOpen, setSupportOpen] = useState(false);
  const [profileOpen, setProfileOpen] = useState(false);
  const [update, setUpdate] = useState<{ latest?: string; available?: boolean; error?: string }>({});
  const header = useRef<HTMLElement>(null);
  const profile = useRef<HTMLDivElement>(null);
  const profileTrigger = useRef<HTMLButtonElement>(null);
  const profileOpener = useRef<HTMLButtonElement | null>(null);
  const marketTrigger = useRef<HTMLButtonElement>(null);
  const workspace = workspaceContext({ market: ctx, accountKey: session.user_id,
    sessionState: session.ok ? "verified" : session.state === "expired" ? "expired" : "unverified" });
  const market = workspaceScopeLabel(workspace.market);
  const transfer = transferStudy && [
    "Transfer #" + transferStudy.id,
    transferStudy.contexts.map((context) => context.region + " D" + context.delay).join(" ↔ "),
    transferStudy.selected_field_ids.length + " fields",
  ].join(" · ");
  const expiring = session.remaining > 0 && session.remaining < 3600;
  const status = expiring ? "Expiring" : "Active";

  useLayoutEffect(() => {
    const row = header.current!;
    const shell = row.parentElement!;
    const measure = () => shell.style.setProperty("--header-h", row.getBoundingClientRect().height + "px");
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(row);
    return () => observer.disconnect();
  }, []);

  useEffect(() => {
    const check = () => api.get<{ available?: boolean; latest?: string; frozen?: boolean; error?: string }>("/update/check")
      .then((details) => setUpdate(details?.available ? { available: true, latest: details.latest }
        : details?.frozen && details.error ? { error: String(details.error) } : {}))
      .catch(() => {});
    void check();
    const timer = window.setInterval(check, 3600000);
    return () => window.clearInterval(timer);
  }, []);

  function closeProfile(restoreFocus: boolean) {
    setProfileOpen(false);
    if (restoreFocus) (profileOpener.current ?? profileTrigger.current)?.focus();
  }

  useEffect(() => {
    if (!profileOpen) return;
    const dismiss = (event: PointerEvent) => {
      const target = event.target as Node;
      if (!profile.current?.contains(target) && !marketTrigger.current?.contains(target)) closeProfile(false);
    };
    document.addEventListener("pointerdown", dismiss);
    return () => document.removeEventListener("pointerdown", dismiss);
  }, [profileOpen]);

  useEffect(() => {
    if (drawerOpen || commandOpen || loginOpen) setProfileOpen(false);
  }, [drawerOpen, commandOpen, loginOpen]);

  function toggleProfile(event: MouseEvent<HTMLButtonElement>) {
    profileOpener.current = event.currentTarget;
    setProfileOpen(!profileOpen);
    if (profileOpen) return;
    // Market context opens the same panel from earlier in the tab order.
    if (event.currentTarget === marketTrigger.current) profileTrigger.current?.focus();
  }

  function go(path: string, event: MouseEvent<HTMLButtonElement>) {
    closeProfile(true);
    onNavigate(path, event.detail === 0);
  }

  async function signOut() {
    closeProfile(true);
    const confirmed = window.confirm(
      "Sign out of ACE Studio?\n\nThis will delete the saved BRAIN session from this computer and lock the workspace. You will have to log in to BRAIN again before using ACE Studio.\n\nYour research database, catalogs, templates, settings, and API keys will not be deleted."
    );
    if (!confirmed) return;
    const out = await api.post<{ ok?: boolean; message?: string }>("/session/logout");
    if (!out?.ok) {
      window.alert(out?.message || "ACE could not remove the saved BRAIN session. Sign out was not completed.");
      return;
    }
    await refresh();
    window.location.assign("/");
  }

  const displayControls = (
    <>
      <select aria-label="Theme" value={theme} onChange={(event) => setTheme(event.target.value)}>
        <option value="dark">Dark</option>
        <option value="light">Light</option>
      </select>
      <select aria-label="Display density" value={density}
        onChange={(event) => setDensity(event.target.value === "comfortable" ? "comfortable" : "standard")}>
        <option value="standard">Standard</option>
        <option value="comfortable">Comfortable</option>
      </select>
    </>
  );

  return (
    <>
      <header ref={header} className="header" onKeyDown={(event) => {
        if (event.key === "Escape" && profileOpen && !event.defaultPrevented) {
          event.preventDefault();
          closeProfile(true);
        }
      }}>
        <button ref={drawerTrigger} type="button" className="icon-btn drawer-trigger" onClick={onOpenDrawer}
          aria-expanded={drawerOpen} aria-controls={drawerOpen ? "workspace-drawer" : undefined}
          aria-haspopup="dialog" aria-label="Open navigation" title="Open navigation">☰</button>
        <div className="header-screen" role="group" aria-label={mnemonic + " " + title} title={title}>
          <span className="mnemonic">{mnemonic}</span><strong className="header-screen-title">{title}</strong>
        </div>
        {workspace.environment === "synthetic" && <span className="workspace-environment">Dữ liệu giả lập</span>}
        <button ref={commandTrigger} type="button" className="shell-control command-trigger" onClick={onOpenCommand}
          aria-label="Open Command Bar" aria-haspopup="dialog" aria-keyshortcuts={slashEnabled ? "Control+K Meta+K /" : "Control+K Meta+K"}
          title="Open Command Bar (Ctrl+K / Cmd+K)">
          <span>Tìm trang</span> <kbd>Ctrl+K</kbd>
        </button>
        <button ref={marketTrigger} type="button" className="shell-control market-trigger" onClick={toggleProfile}
          aria-expanded={profileOpen} aria-controls={profileOpen ? "workspace-profile" : undefined}
          aria-label={"Market context, " + (transfer || market)} title={transfer || market}>
          {transfer ? "TRN" : ctx.region}<span className="market-delay"> · D{ctx.delay}</span>
        </button>
        <HeaderJobs />
        <div className="header-display">{displayControls}</div>
        <div className="profile-menu" ref={profile}>
          <button ref={profileTrigger} type="button" className="shell-control profile-trigger" onClick={toggleProfile}
            aria-expanded={profileOpen} aria-controls={profileOpen ? "workspace-profile" : undefined}
            aria-label={"Profile and display, session " + status + (session.user_id ? ", " + session.user_id : "")}>
            <span className={expiring ? "session-warn" : "session-ok"}>{status}</span>
            <span className="header-user">{session.user_id}</span><span aria-hidden="true">⌄</span>
          </button>
          {profileOpen && (
            <section id="workspace-profile" className="profile-popover" aria-label="Profile and display">
              <div className="profile-context">
                <strong>{session.display_name || session.user_id || "BRAIN account"}</strong>
                {session.user_id && session.user_id !== session.display_name && session.display_name && <code>{session.user_id}</code>}
                <span>Session {status.toLowerCase()}{session.remaining_human && " · " + session.remaining_human}</span>
                <span>{transfer || market}</span>
              </div>
              {transferStudy && <>
                <button type="button" onClick={(event) => go("/regions", event)}>Open Transfer Lab</button>
                <button type="button" onClick={() => { exitTransferStudy(); closeProfile(true); }}>Exit transfer mode</button>
              </>}
              <div className="profile-display">{displayControls}</div>
              <label className="profile-shortcut">
                <input type="checkbox" checked={slashEnabled} onChange={(event) => onSlashChange(event.target.checked)} />
                Open Command Bar with /
              </label>
              <button type="button" onClick={(event) => go("/my-alphas", event)}>My Alphas</button>
              <button type="button" onClick={(event) => go("/settings", event)}>Settings</button>
              {(update.available || update.error) && (
                <button type="button" title={update.error} onClick={(event) => go("/settings?section=about", event)}>
                  {update.available ? "Update available" + (update.latest ? " · " + update.latest : "") : "Update check failed"}
                </button>
              )}
              <button type="button" onClick={() => { closeProfile(true); setSupportOpen(true); }}>Report an issue</button>
              <button type="button" onClick={() => { closeProfile(true); openLogin(); }}>Renew BRAIN session</button>
              <button type="button" className="profile-danger" onClick={signOut}>Sign out &amp; lock</button>
            </section>
          )}
        </div>
      </header>
      <SupportModal open={supportOpen && !loginOpen} onClose={() => setSupportOpen(false)} />
    </>
  );
}
