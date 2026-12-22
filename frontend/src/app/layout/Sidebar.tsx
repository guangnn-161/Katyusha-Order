import { useLayoutEffect, useRef, type MouseEvent } from "react";
import { Link } from "react-router-dom";
import { LogoMark } from "../../lib/Logo";
import { CAMPAIGN_WORKSPACE_PATH, matchCommandPath, WORKSPACE_ORDER, workspaceGroup } from "../commandRegistry.mjs";
import type { NavGroup } from "../types";

interface Props {
  nav: NavGroup[];
  pathname: string;
  collapsed: boolean;
  narrow: boolean;
  drawerOpen: boolean;
  onToggle: () => void;
  onDrawerClose: () => void;
  onNavigate: (event: MouseEvent<HTMLAnchorElement>) => void;
}

export function Sidebar({ nav, pathname, collapsed, narrow, drawerOpen, onToggle, onDrawerClose, onNavigate }: Props) {
  const dialog = useRef<HTMLDialogElement>(null);
  const toggle = useRef<HTMLButtonElement>(null);
  const active = useRef<HTMLAnchorElement>(null);
  const rail = !narrow && collapsed;
  const items = nav.flatMap(group => group.items);
  const ops = items.find(item => item.id === "ops-center" && item.ready);
  const groups = WORKSPACE_ORDER.map(group => ({
    group, items: items.filter(item => workspaceGroup(item.id) === group),
  })).filter(group => group.items.length);

  useLayoutEffect(() => {
    const modal = dialog.current;
    if (!narrow || !drawerOpen || !modal) return;
    modal.showModal();
    toggle.current?.focus();
    return () => modal.close();
  }, [drawerOpen, narrow]);

  useLayoutEffect(() => {
    active.current?.scrollIntoView({ block: "nearest", inline: "nearest" });
  }, [pathname, drawerOpen, narrow, nav]);

  if (narrow && !drawerOpen) return null;

  const contents = (
    <>
      <div className="sidebar-top">
        {!rail && <LogoMark size={24} />}
        {!rail && <strong>Katyusha Order</strong>}
        <button ref={toggle} type="button" className="icon-btn sidebar-toggle"
          aria-label={narrow ? "Close navigation" : rail ? "Expand navigation" : "Collapse navigation"}
          title={narrow ? "Close navigation" : rail ? "Expand navigation" : "Collapse navigation"}
          aria-expanded={narrow ? undefined : !rail} aria-controls="workspace-navigation"
          onClick={narrow ? onDrawerClose : onToggle}>
          <span aria-hidden="true">{narrow ? "×" : rail ? "»" : "«"}</span>
        </button>
      </div>
      <nav className="sidebar-nav" id="workspace-navigation" aria-label="Workspaces">
        {groups.map(({ group, items }) => (
          <div key={group} role="group" aria-label={group} className="nav-group">
            {!rail && <div className="nav-group-label" aria-hidden="true">{group}</div>}
            {items.map((item) => {
              const command = matchCommandPath(item.path);
              const selected = command ? command.path === matchCommandPath(pathname)?.path : item.path === pathname;
              return (
                <Link key={item.id} to={item.path} ref={selected ? active : undefined}
                  aria-current={selected ? "page" : undefined} onClick={onNavigate}
                  aria-label={item.label + (item.ready ? "" : " (coming soon)")} title={rail ? item.label : undefined}
                  className={"nav-link" + (selected ? " active" : "")}>
                  <span className="mnemonic">{command?.mnemonic ?? item.id.slice(0, 3).toUpperCase()}</span>
                  {!rail && <span>{item.label}{!item.ready && <small className="nav-soon">Coming soon</small>}</span>}
                </Link>
              );
            })}
            {group === "Vận hành" && ops && <Link className="nav-link nav-campaign" to={CAMPAIGN_WORKSPACE_PATH}
              onClick={onNavigate} aria-label="Chiến dịch Regular" title={rail ? "Chiến dịch Regular" : undefined}>
              <span className="mnemonic" aria-hidden="true">REG</span>{!rail && <span>Chiến dịch Regular</span>}
            </Link>}
          </div>
        ))}
      </nav>
    </>
  );

  return narrow ? (
    <dialog ref={dialog} id="workspace-drawer" className="sidebar sidebar-drawer" aria-label="Workspace navigation"
      onCancel={(event) => { event.preventDefault(); onDrawerClose(); }}
      onClick={(event) => {
        if (event.target !== event.currentTarget) return;
        const bounds = event.currentTarget.getBoundingClientRect();
        if (event.clientX < bounds.left || event.clientX > bounds.right) onDrawerClose();
      }}>
      {contents}
    </dialog>
  ) : <aside className={"sidebar" + (rail ? " collapsed" : "")}>{contents}</aside>;
}
