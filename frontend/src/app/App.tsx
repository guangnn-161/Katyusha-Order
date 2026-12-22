import { lazy, memo, Suspense, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore, type ComponentType, type MouseEvent } from "react";
import { Navigate, Routes, Route, useLocation, useNavigate } from "react-router-dom";
import { ErrorBoundary } from "./ErrorBoundary";
import { Sidebar } from "./layout/Sidebar";
import { Header } from "./layout/Header";
import { CommandPalette } from "./CommandPalette";
import { CAMPAIGN_WORKSPACE_PATH, COMMAND_REGISTRY, matchCommandPath, type CommandRegistryEntry } from "./commandRegistry.mjs";
import { getTerminalPreferences, setTerminalPreference, subscribeTerminalPreferences } from "../lib/terminalPreferences.mjs";
import { Placeholder } from "../features/common/Placeholder";
import { ResearchProvider } from "../lib/store";
import { ToastProvider } from "../lib/toast";
import { SessionProvider, useSession } from "../lib/session";
import { WorkspacePersistence } from "../lib/persist";
import { AuthLanding, LoginGate } from "./LoginGate";
import { api } from "../lib/api";
import { ICONS } from "../lib/icons";
import { useButtonBusyFeedback } from "../lib/useButtonBusyFeedback";
import { localCampaignPath } from "../features/ops_center/campaigns/observerModel.mjs";
import { campaignLink } from "../features/ops_center/campaigns/links";
import type { NavGroup } from "./types";
import "./shell.css";
// Shared terminal styles must also be present when entering a lazy route directly.
import "../features/workspace.css";
import "../features/data/data.css";
const CommandCenter = lazy(() => import("../features/command/CommandCenter").then(m => ({ default: m.CommandCenter })));
const DataExplorer = lazy(() => import("../features/data/DataExplorer").then(m => ({ default: m.DataExplorer })));
const Generation = lazy(() => import("../features/generate/Generation").then(m => ({ default: m.Generation })));
const AutoPilot = lazy(() => import("../features/forge/AlphaForge").then(m => ({ default: m.AutoPilot })));
const Simulation = lazy(() => import("../features/simulate/Simulation").then(m => ({ default: m.Simulation })));
const Memetic = lazy(() => import("../features/memetic/Memetic"));
const EvolutionLab = lazy(() => import("../features/evolve/EvolutionLab").then(m => ({ default: m.EvolutionLab })));
const ResultsAnalytics = lazy(() => import("../features/results/ResultsAnalytics").then(m => ({ default: m.ResultsAnalytics })));
const Portfolio = lazy(() => import("../features/portfolio/Portfolio").then(m => ({ default: m.Portfolio })));
const PromptLibrary = lazy(() => import("../features/prompts/PromptLibrary").then(m => ({ default: m.PromptLibrary })));
const SuperAlpha = lazy(() => import("../features/super/SuperAlpha").then(m => ({ default: m.SuperAlpha })));
const OperatorAtlas = lazy(() => import("../features/operators/OperatorAtlas").then(m => ({ default: m.OperatorAtlas })));
const Settings = lazy(() => import("../features/settings/Settings").then(m => ({ default: m.Settings })));
const ResearchGraph = lazy(() => import("../features/graph/ResearchGraph").then(m => ({ default: m.ResearchGraph })));
const StrategyLab = lazy(() => import("../features/strategy/StrategyLab").then(m => ({ default: m.StrategyLab })));
const TemplateStudio = lazy(() => import("../features/templates/TemplateStudio").then(m => ({ default: m.TemplateStudio })));
const CatalogSync = lazy(() => import("../features/catalog/CatalogSync").then(m => ({ default: m.CatalogSync })));
const MyAlphas = lazy(() => import("../features/account/MyAlphas").then(m => ({ default: m.MyAlphas })));
const RegionAtlas = lazy(() => import("../features/regions/RegionAtlas").then(m => ({ default: m.RegionAtlas })));
const OsmosisAllocator = lazy(() => import("../features/osmosis/OsmosisAllocator").then(m => ({ default: m.OsmosisAllocator })));
const SubmissionHub = lazy(() => import("../features/submission_hub/SubmissionHub").then(m => ({ default: m.SubmissionHub })));
const QualityGuardsRadar = lazy(() => import("../features/quality_guards/QualityGuardsRadar"));

const RescueComboTuner = lazy(() => import("../features/rescue_tuner/RescueComboTuner"));
const OpsCenter = lazy(() => import("../features/ops_center/OpsCenter"));
const LocalCampaigns = lazy(() => import("../features/ops_center/campaigns/LocalCampaigns"));

const opsCenterPath = "/ops-center";
const isOpsCenterPath = (pathname: string) =>
  pathname.toLowerCase() === opsCenterPath || pathname.toLowerCase().startsWith(opsCenterPath + "/");

const rescueTunerPath = "/rescue-tuner";
const isRescueTunerPath = (pathname: string) =>
  pathname.toLowerCase() === rescueTunerPath || pathname.toLowerCase().startsWith(rescueTunerPath + "/");

const qualityGuardsPath = "/quality-guards";
const isQualityGuardsPath = (pathname: string) =>
  pathname.toLowerCase() === qualityGuardsPath || pathname.toLowerCase().startsWith(qualityGuardsPath + "/");

ICONS.scale ??= (
  <svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor"
       strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    <path d="M12 3v17m-4 0h8M4 7h16M6 7l-3 7h6L6 7Zm12 0-3 7h6l-3-7Z" />
  </svg>
);

const SCREENS: Record<string, ComponentType> = {
  "/": CommandCenter,
  "/data": DataExplorer,
  "/catalog": CatalogSync,
  "/my-alphas": MyAlphas,
  "/regions": RegionAtlas,
  "/generate": Generation,
  "/autopilot": AutoPilot,
  "/forge": AutoPilot,
  "/simulate": Simulation,
  "/memetic": Memetic,
  "/evolution": EvolutionLab,
  "/results": ResultsAnalytics,
  "/graph": ResearchGraph,
  "/portfolio": Portfolio,
  "/osmosis": OsmosisAllocator,
  "/submission-hub": SubmissionHub,
  "/quality-guards": QualityGuardsRadar,
  "/rescue-tuner": RescueComboTuner,
  "/ops-center": OpsCenter,
  "/prompts": PromptLibrary,
  "/super": SuperAlpha,
  "/operators": OperatorAtlas,
  "/settings": Settings,
  "/strategies": StrategyLab,
  "/templates": TemplateStudio,
};

/**
 * App-level authentication boundary.
 *
 * The old shell mounted every research screen and then painted a login modal over it. That was
 * visually confusing and still allowed the shell/store to issue local research requests before
 * authentication. The new boundary mounts *only* the session observer until BRAIN confirms a
 * session. No sidebar, store, navigation map or research screen exists behind the landing page.
 */
export function App() {
  useButtonBusyFeedback();
  const { pathname } = useLocation();
  if (localCampaignPath(pathname)) {
    return <ErrorBoundary key="campaign-local">
      <Suspense fallback={<p role="status">Đang mở chiến dịch…</p>}>
        <LocalCampaigns />
      </Suspense>
    </ErrorBoundary>;
  }
  return (
    <ToastProvider>
      <SessionProvider>
        <AuthenticatedApplication />
      </SessionProvider>
    </ToastProvider>
  );
}

const TAB_ACCOUNT = "ace2:workspace-account";
const LEGACY_OWNER = "ace2:legacy-workspace-owner";

function rememberedAccount() {
  try { return sessionStorage.getItem(TAB_ACCOUNT); } catch { return null; }
}

function prepareStorage(account: string) {
  let legacyOwner: string | undefined;
  try {
    legacyOwner = localStorage.getItem(LEGACY_OWNER) || account;
    localStorage.setItem(LEGACY_OWNER, legacyOwner);
  } catch { /* Scoped keys still work without a legacy fallback. */ }
  try { sessionStorage.setItem(TAB_ACCOUNT, account); } catch { /* Tab memory remains available. */ }
  return { account, legacyOwner };
}

function AuthenticatedApplication() {
  const { s, loading } = useSession();
  const location = useLocation();
  const navigate = useNavigate();
  const [storage, setStorage] = useState<ReturnType<typeof prepareStorage>>();
  const previousAccount = useRef(rememberedAccount());
  const account = s.ok ? s.user_id : undefined;
  const changedAccount = account && previousAccount.current && previousAccount.current !== account;
  const pendingResume = location.pathname === "/settings" ?
    (location.state as { campaignResume?: { search: string; account?: string } } | null)?.campaignResume : undefined;
  const resume = typeof pendingResume?.search === "string" ? pendingResume : undefined;

  useLayoutEffect(() => {
    if (!account || storage?.account === account || resume) return;
    if (changedAccount) {
      // Preserve a workspace or tab, but discard the previous account's IDs, bookmarks and handoffs.
      const params = new URLSearchParams(location.search);
      const search = location.pathname === "/results" && params.get("source") === "all" ? "?source=all"
        : location.pathname === "/settings" && params.has("section")
          ? "?" + new URLSearchParams({ section: params.get("section")! }) : "";
      navigate({ pathname: location.pathname, search }, { replace: true, state: null });
    }
    previousAccount.current = account;
    setStorage(prepareStorage(account));
  }, [account, changedAccount, location.pathname, location.search, navigate, resume, storage?.account]);

  if (!s.ok || !account) return <AuthLanding
    checking={loading || s.state === "unknown" || s.state === "loading"} expired={s.state === "expired"}
    destination={resume ? "Chiến dịch Regular" : matchCommandPath(location.pathname)?.titleEn} />;
  if (resume) return <Navigate replace
    to={changedAccount || (pendingResume?.account && pendingResume.account !== account) ? CAMPAIGN_WORKSPACE_PATH : campaignLink(
      Object.fromEntries(new URLSearchParams(resume.search))
    )} />;
  if (!storage || storage.account !== account) return <p role="status">Đang xác nhận tài khoản BRAIN…</p>;
  return <WorkspacePersistence.Provider value={storage}>
    <ResearchProvider key={account} account={account}><WorkspaceShell /></ResearchProvider>
  </WorkspacePersistence.Provider>;
}

const localNavigationPaths = new Set(["/", "/settings", "/submission-hub", qualityGuardsPath, rescueTunerPath, opsCenterPath]);
const narrowWorkspace = "(width < 960px)";

function workspaceNav(navRaw: NavGroup[]) {
  const nav = navRaw
    .map((group) => ({ ...group, items: group.items.filter((item) => item.path in SCREENS) }))
    .filter((group) => group.items.length);

  for (const command of COMMAND_REGISTRY) {
    if (!localNavigationPaths.has(command.path) || nav.some((group) =>
      group.items.some((item) => item.path === command.path))) continue;
    const item = { id: command.navId, path: command.path, label: command.titleEn, icon: "", ready: true };
    const group = nav.find((entry) => entry.group === command.group);
    if (group) group.items.push(item);
    else if (command.path === "/") nav.unshift({ group: command.group, items: [item] });
    else nav.push({ group: command.group, items: [item] });
  }
  return nav;
}

function hasActiveModal() {
  return !!document.querySelector(
    'dialog[open], [aria-modal="true"], .modal-overlay, .evidence-modal-backdrop, .transfer-sheet-backdrop'
  );
}

const WorkspaceShell = memo(function WorkspaceShell() {
  const { loginOpen } = useSession();
  const [navRaw, setNav] = useState<NavGroup[]>([]);
  const [navReady, setNavReady] = useState(false);
  const { sidebarCollapsed, slashShortcutEnabled } = useSyncExternalStore(
    subscribeTerminalPreferences, getTerminalPreferences
  );
  const [narrow, setNarrow] = useState(() => window.matchMedia(narrowWorkspace).matches);
  const [drawerLocation, setDrawerLocation] = useState<string>();
  const [commandOpen, setCommandOpen] = useState(false);
  const location = useLocation();
  const { pathname } = location;
  const navigate = useNavigate();
  const main = useRef<HTMLElement>(null);
  const commandTrigger = useRef<HTMLButtonElement>(null);
  const drawerTrigger = useRef<HTMLButtonElement>(null);
  const commandOpener = useRef<HTMLElement | null>(null);
  const focusDestination = useRef(false);
  const drawerOpen = narrow && !loginOpen && drawerLocation === location.key;
  const boundaryKey = isQualityGuardsPath(pathname) ? qualityGuardsPath
    : isRescueTunerPath(pathname) ? rescueTunerPath
    : isOpsCenterPath(pathname) ? opsCenterPath
    : pathname === "/submission-hub" || pathname.startsWith("/submission-hub/") ? "/submission-hub" : pathname;

  useEffect(() => {
    let active = true;
    void api.get<{ nav: NavGroup[] }>("/meta/nav").then(result => {
      if (active) { setNav(result.nav ?? []); setNavReady(true); }
    });
    return () => { active = false; };
  }, []);

  useEffect(() => {
    const media = window.matchMedia(narrowWorkspace);
    const sync = () => {
      setNarrow(media.matches);
      if (!media.matches) setDrawerLocation(undefined);
    };
    sync();
    media.addEventListener("change", sync);
    return () => media.removeEventListener("change", sync);
  }, []);

  useEffect(() => {
    setDrawerLocation(undefined);
    if (loginOpen) setCommandOpen(false);
  }, [location.key, loginOpen]);

  useLayoutEffect(() => {
    if (!focusDestination.current) return;
    focusDestination.current = false;
    if (!main.current) return;
    main.current.scrollTop = 0;
    main.current.focus({ preventScroll: true });
  }, [location.key]);

  const openCommand = useCallback(() => {
    if (loginOpen || hasActiveModal()) return;
    commandOpener.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    setCommandOpen(true);
  }, [loginOpen]);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.isComposing || event.keyCode === 229 || event.altKey) return;
      const commandKey = (event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k";
      const slashKey = slashShortcutEnabled && event.key === "/" && !event.ctrlKey && !event.metaKey;
      if ((!commandKey && !slashKey) || loginOpen || hasActiveModal()) return;
      const target = event.target;
      if (slashKey && target instanceof HTMLElement && (target.isContentEditable ||
        target.closest('input, textarea, select, [role="textbox"], [role="searchbox"], [role="combobox"]'))) return;
      event.preventDefault();
      openCommand();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [loginOpen, openCommand, slashShortcutEnabled]);

  function closeCommand() {
    setCommandOpen(false);
    requestAnimationFrame(() => {
      if (hasActiveModal()) return;
      const opener = commandOpener.current;
      const target = opener?.isConnected && opener !== document.body && opener.getClientRects().length
        ? opener : commandTrigger.current;
      target?.focus({ preventScroll: true });
    });
  }

  function go(path: string, keyboard: boolean) {
    focusDestination.current = keyboard;
    navigate(path);
  }

  function onSidebarNavigate(event: MouseEvent<HTMLAnchorElement>) {
    if (event.button !== 0 || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    focusDestination.current = drawerOpen || event.detail === 0;
    setDrawerLocation(undefined);
  }

  const nav = useMemo(() => workspaceNav(navRaw), [navRaw]);
  const routeItems = navRaw.flatMap((group) => group.items).filter((item) =>
    item.path in SCREENS && ![ "/", "/settings", "/submission-hub", qualityGuardsPath, rescueTunerPath, opsCenterPath ].includes(item.path)
  );
  const navItems = nav.flatMap((group) => group.items);
  const availableCommands = COMMAND_REGISTRY.filter((command) =>
    navItems.some((item) => item.id === command.navId && item.path === command.path && item.ready)
  );
  const current = matchCommandPath(pathname);
  const waitingForDestination = !navReady && current && !localNavigationPaths.has(current.path);
  const title = navItems.find((item) => item.path === current?.path)?.label ?? current?.titleEn ?? "Not found";

  function selectCommand(command: CommandRegistryEntry, destination?: string) {
    if (loginOpen || !availableCommands.includes(command)) return;
    setCommandOpen(false);
    if (command.navId === "ops-center" && destination === CAMPAIGN_WORKSPACE_PATH) {
      go(CAMPAIGN_WORKSPACE_PATH, true);
      return;
    }
    go(command.path, true);
  }

  return (
    <div className="shell">
      <Header mnemonic={current?.mnemonic ?? "—"} title={title}
        drawerOpen={drawerOpen} commandOpen={commandOpen} slashEnabled={slashShortcutEnabled}
        commandTrigger={commandTrigger} drawerTrigger={drawerTrigger} onOpenCommand={openCommand}
        onOpenDrawer={() => { if (!hasActiveModal()) setDrawerLocation(location.key); }}
        onSlashChange={(enabled) => setTerminalPreference("slashShortcutEnabled", enabled)}
        onNavigate={go} />
      <Sidebar nav={nav} pathname={pathname} collapsed={sidebarCollapsed} narrow={narrow} drawerOpen={drawerOpen}
        onToggle={() => setTerminalPreference("sidebarCollapsed", !sidebarCollapsed)}
        onDrawerClose={() => { setDrawerLocation(undefined); requestAnimationFrame(() => drawerTrigger.current?.focus()); }}
        onNavigate={onSidebarNavigate} />
      {/* This modal is renewal-only. A missing session unmounts the shell entirely. */}
      <LoginGate />
      {commandOpen && !loginOpen && (
        <CommandPalette available={availableCommands} onClose={closeCommand} onSelect={selectCommand} />
      )}
      <main className="shell-content" ref={main} tabIndex={-1} aria-label={title}>
        <ErrorBoundary key={boundaryKey}>
          <Suspense fallback={<div className="route-loading" role="status"><span className="spin"/> Opening screen…</div>}>
            {waitingForDestination ? <p className="route-loading" role="status">Đang đọc quyền mở màn…</p> : <Routes>
              {routeItems.map((it) => {
                const Screen = SCREENS[it.path];
                return (
                  <Route
                    key={it.id}
                    path={it.path}
                    element={Screen ? <Screen /> : <Placeholder title={it.label} ready={it.ready} />}
                  />
                );
              })}
              <Route path="/forge" element={<AutoPilot />} />
              <Route path="/submission-hub/:tab?" element={<SubmissionHub />} />
              <Route path="/quality-guards/:tab?" element={<QualityGuardsRadar />} />
              <Route path="/rescue-tuner/:tab?" element={<RescueComboTuner />} />
              <Route path="/ops-center/:tab?" element={<OpsCenter />} />
              <Route path="/" element={<CommandCenter readyPaths={navItems.filter(item => item.ready).map(item => item.path)} />} />
              <Route path="/settings" element={<Settings />} />
              <Route path="*" element={<Placeholder title="Not found" ready={false} />} />
            </Routes>}
          </Suspense>
        </ErrorBoundary>
      </main>
    </div>
  );
});
