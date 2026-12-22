/** Scoped to the Memetic route, including the isolated lab build. */
export const styles = `
.mo-screen {
  box-sizing: border-box;
  inline-size: 100%;
  max-inline-size: 1390px;
  min-inline-size: 0;
  margin: 0 auto;
  padding: clamp(14px, 2vw, 32px);
  container-type: inline-size;
  color: var(--fg);
  font: var(--text-body)/var(--leading) var(--sans);
  overflow-wrap: anywhere;
}
.shell-content > .mo-screen { overflow: auto; }
.mo-screen *{box-sizing:border-box}
.mo-screen :is(h1,h2,p,fieldset,dl){margin:0}
.mo-screen h1{font-size:var(--text-title);letter-spacing:-.025em}
.mo-screen h2{font-size:var(--text-section);font-weight:650}
.mo-screen header,.mo-state{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}
.mo-title{border-bottom:1px solid var(--line-2);padding-bottom:14px}
.mo-screen small,.mo-screen code,.mo-screen dd,.mo-state span,.mo-total strong{font:var(--text-table)/var(--leading-prose) var(--mono);font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
.mo-screen small,.mo-state span,.mo-screen summary{color:var(--acc);font-weight:600}
.mo-screen small{font-size:var(--text-label);letter-spacing:.045em}
.mo-state span{border:1px solid var(--acc-line);padding:5px 10px;background:var(--acc-weak)}
.mo-screen button,.mo-screen input,.mo-screen select{color:var(--fg);font:inherit;background:var(--bg);border:1px solid var(--line-2);border-radius:var(--radius);padding:7px 10px;min-height:36px;min-width:0;max-width:100%}
.mo-screen :is(button,summary,select,input[type=checkbox]){cursor:pointer}
.mo-screen button{font-weight:600;background:var(--surface-2);cursor:pointer}
.mo-screen .mo-main{background:var(--acc);color:var(--acc-fg);border-color:var(--acc)}
.mo-screen button:enabled:hover{background:var(--faint);border-color:var(--acc-line)}
.mo-screen .mo-main:enabled:hover{background:var(--acc-2);color:var(--acc-fg);border-color:var(--acc-2)}
.mo-screen :focus-visible{outline:var(--focus-width) solid var(--focus);outline-offset:var(--focus-offset)}
.mo-screen .mo-main:enabled:focus-visible{outline-color:var(--focus-on-fill);outline-offset:calc(-1 * var(--focus-width))}
.mo-screen :disabled,.mo-screen .mo-main:disabled{cursor:not-allowed;color:var(--mut-2);background:var(--faint);border-color:var(--line);opacity:1}
.mo-screen :is(section,aside){background:var(--surface);border:1px solid var(--line);border-radius:var(--radius);min-width:0;padding:18px;display:grid;gap:12px}
.mo-screen .mo-intro,.mo-screen .mo-results,.mo-screen>p,.mo-layout{margin-top:16px}
.mo-screen .mo-intro{justify-items:start;padding:26px;border-left:3px solid var(--acc)}
.mo-layout{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,.52fr);gap:16px;align-items:start}
.mo-screen .mo-form{min-width:0;border:0;padding:0;display:grid;gap:12px}
.mo-screen .mo-side{border-top:2px solid var(--acc)}
.mo-grid,.mo-list{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(150px,100%),1fr));gap:10px}
.mo-screen label{min-width:0;display:grid;align-content:end;gap:5px;font-size:var(--text-body)}
.mo-screen .mo-check{display:flex;align-items:center;gap:8px;align-self:end;min-height:36px;overflow-wrap:anywhere;cursor:pointer}
.mo-screen input[type=checkbox]{min-height:0;flex:none;width:16px;height:16px;margin:0;accent-color:var(--acc)}
.mo-list{background:var(--bg);padding:6px 12px;gap:1px 12px}
.mo-screen details{min-width:0;border-top:1px solid var(--line);padding-top:10px}
.mo-screen summary{cursor:pointer;font-size:var(--text-body)}
.mo-hint,.mo-intro p,.mo-screen dt{color:var(--mut);font-size:var(--text-body);overflow-wrap:anywhere}
.mo-screen .mo-warning{color:var(--warn);background:var(--warn-weak);padding:8px 12px;overflow-wrap:anywhere}
.mo-total{font-size:var(--text-body)}
.mo-total strong{font-size:var(--text-title);color:var(--acc);margin-right:5px}
.mo-bar{display:flex;gap:2px;height:6px}
.mo-bar span{background:var(--acc)}.mo-bar span:nth-child(2){background:var(--info)}.mo-bar span:nth-child(3){background:var(--warn)}.mo-bar span:nth-child(4){background:var(--ok)}
.mo-metrics>div{display:flex;gap:12px;justify-content:space-between;border-bottom:1px solid var(--line);padding:7px 0;min-width:0}
.mo-screen dd{margin:0;text-align:right}.mo-screen dt{min-width:0}
.mo-screen b{color:var(--ok)}
.mo-scroll{min-width:0;max-width:100%;overflow-x:auto;overflow-y:auto;max-block-size:60vh;max-block-size:60dvh;border:1px solid var(--line)}
.mo-screen .mo-scroll:focus-visible{outline-offset:calc(-1 * var(--focus-width))}
.mo-screen table{border-collapse:separate;border-spacing:0;text-align:left;width:100%;font-size:var(--text-table);font-variant-numeric:tabular-nums}
.mo-screen td,.mo-screen th{padding:9px;border-bottom:1px solid var(--line);vertical-align:top}
.mo-screen th{background:var(--surface-2);position:sticky;inset-block-start:0;z-index:1}
.mo-screen .numeric{text-align:right}
.mo-screen td:last-child{min-width:16rem;max-width:40rem}
.mo-mobile-counts{display:none}
@container (max-width:640px){
  .mo-mobile-counts{display:grid;grid-template-columns:1fr 1fr;gap:8px}
  .mo-mobile-counts span{display:flex;justify-content:space-between;background:var(--surface-2);padding:8px}
}
.mo-screen .mo-counts td:last-child{min-width:0}
.mo-screen .mo-counts :is(td,th){white-space:nowrap;font-variant-numeric:tabular-nums;text-align:right}
.mo-screen .mo-counts th:first-child{text-align:left;position:static}
.mo-screen .mo-counts tbody tr:first-child{background:var(--surface-2);font-weight:600}
.mo-screen progress{width:100%;height:9px;accent-color:var(--acc)}
.mo-screen>label{margin-top:16px;max-width:460px}
@container (max-width:790px){.mo-layout{grid-template-columns:minmax(0,1fr)}.mo-screen .mo-side{position:static}.mo-state{flex:1 1 100%}}
`;
