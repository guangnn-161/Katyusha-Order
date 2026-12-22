// Canonical ACE Studio brand mark.  The original PNG is intentionally reused everywhere
// (favicon, landing page, sidebar) so the product never drifts between unrelated marks.
export function LogoMark({ size = 26 }: { size?: number }) {
  return (
    <img src="/ace-studio.png" alt="ACE Studio" width={size} height={size}
      style={{ width: size, height: size, objectFit: "contain", borderRadius: Math.max(4, Math.round(size * .22)), display: "block", flex: "0 0 auto" }} />
  );
}

// Backward-compatible named export used by auth/legacy surfaces.
export const Logo = LogoMark;

export function Wordmark({ markSize = 26, fontSize = 18 }: { markSize?: number; fontSize?: number }) {
  return (
    <span className="ace-wordmark" style={{ display: "inline-flex", alignItems: "center", gap: 8, whiteSpace: "nowrap", flexWrap: "nowrap", minWidth: 0 }}>
      <LogoMark size={markSize} />
      <span style={{
        fontFamily: "'Bahnschrift', 'Century Gothic', 'Trebuchet MS', 'Segoe UI Semibold', system-ui, sans-serif",
        fontWeight: 800, fontSize, letterSpacing: "1.35px", lineHeight: `${markSize}px`, whiteSpace: "nowrap",
      }}><span>ACE</span> <span style={{ color: "var(--acc)" }}>STUDIO</span></span>
    </span>
  );
}
