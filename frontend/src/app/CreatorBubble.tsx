import { useEffect, useMemo, useState } from "react";

const PROFILE_URL = "https://support.worldquantbrain.com/hc/en-us/profiles/22502863900823";
const DISMISSED_KEY = "ace-creator-bubble-dismissed-at";
const QUIET_FOR_MS = 7 * 24 * 60 * 60 * 1000;
const MESSAGES = [
  "Enjoying ACE? Read Fred’s BRAIN posts ✦",
  "Take a research break—see what Fred is exploring.",
  "Found something useful? A post upvote helps a lot!",
];

export function CreatorBubble() {
  const initiallyQuiet = useMemo(() => {
    const dismissed = Number(localStorage.getItem(DISMISSED_KEY) || 0);
    return dismissed > 0 && Date.now() - dismissed < QUIET_FOR_MS;
  }, []);
  const [open, setOpen] = useState(false);
  const [message, setMessage] = useState(0);

  useEffect(() => {
    if (initiallyQuiet) return;
    const reveal = window.setTimeout(() => setOpen(true), 2800);
    const rotate = window.setInterval(() => setMessage(v => (v + 1) % MESSAGES.length), 9000);
    return () => { window.clearTimeout(reveal); window.clearInterval(rotate); };
  }, [initiallyQuiet]);

  function dismiss() {
    localStorage.setItem(DISMISSED_KEY, String(Date.now()));
    setOpen(false);
  }

  function visit() {
    window.open(PROFILE_URL, "_blank", "noopener,noreferrer");
    setOpen(false);
  }

  return <div className={"creator-bubble" + (open ? " open" : "")}>
    {open ? <div className="creator-speech" role="status">
      <button className="creator-dismiss" onClick={dismiss} aria-label="Minimize creator message" title="Hide for seven days">×</button>
      <span className="creator-label">CREATOR CORNER</span>
      <b>{MESSAGES[message]}</b>
      <div><button onClick={visit}>View posts ↗</button><small>Fred Mwaniki</small></div>
    </div> : null}
    <button className="creator-toon" onClick={() => setOpen(v => !v)} aria-label="Open Creator Corner" title="Creator Corner · Fred Mwaniki">
      <span className="creator-face"><i/><i/><b>⌣</b></span>
      <em>✦</em>
    </button>
  </div>;
}
