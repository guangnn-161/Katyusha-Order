import { useId, useLayoutEffect, useRef, useState } from "react";
import { useToast } from "./toast";

export function AlphaCell({ expr, max = 52 }: { expr?: string | null; max?: number }) {
  const { toast, toastErr } = useToast();
  const valueId = useId();
  const toggle = useRef<HTMLButtonElement>(null);
  const revealToggle = useRef(false);
  const [expandedValue, setExpandedValue] = useState<string | null>(null);
  useLayoutEffect(() => {
    if (!revealToggle.current) return;
    revealToggle.current = false;
    toggle.current?.focus({ preventScroll: true });
    toggle.current?.scrollIntoView({ block: "nearest", inline: "nearest" });
  }, [expandedValue]);
  if (expr == null || expr === "") return <span className="mut" aria-label="Alpha expression unavailable">—</span>;
  const value = expr;
  const truncated = value.length > max;
  const expanded = expandedValue === value;

  async function copy() {
    try {
      await navigator.clipboard.writeText(value);
      toast("Alpha copied.");
    } catch {
      setExpandedValue(value);
      toastErr("Clipboard unavailable. Select the full alpha to copy it.");
    }
  }

  return (
    <span className="alpha-cell" data-expanded={expanded} onKeyDown={(event) => {
      if (event.key !== "Escape" || !expanded || !truncated) return;
      event.preventDefault();
      event.stopPropagation();
      revealToggle.current = true;
      setExpandedValue(null);
    }}>
      <code id={valueId}>{truncated && !expanded ? value.slice(0, max) + "…" : value}</code>
      {truncated && (
        <button ref={toggle} type="button" className="alpha-copy" aria-expanded={expanded} aria-controls={valueId}
          aria-label={expanded ? "Collapse alpha expression" : "View full alpha expression"}
          onClick={(event) => {
            event.stopPropagation();
            revealToggle.current = event.detail === 0;
            setExpandedValue(expanded ? null : value);
          }}>
          {expanded ? "Collapse" : "View full"}
        </button>
      )}
      <button type="button" className="alpha-copy" title="Copy the full alpha" aria-label="Copy the full alpha"
        onClick={(event) => { event.stopPropagation(); void copy(); }}>
        <svg aria-hidden="true" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
          <rect x="9" y="9" width="11" height="11" rx="2" /><path d="M5 15V5a2 2 0 0 1 2-2h10" />
        </svg>
      </button>
    </span>
  );
}
