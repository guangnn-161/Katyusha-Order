import { Link } from "react-router-dom";
import { AlphaCell } from "../../lib/AlphaCell";
import { workspaceScopeLabel } from "../../app/workspaceContext";
import { originLabel, type AlphaLabDraft } from "./researchDraft";
import "./researchWorkspace.css";

export function AlphaLabDraftReview({ draft, onApply, applied = false, blocked }: {
  draft?: AlphaLabDraft;
  onApply?: () => void;
  applied?: boolean;
  blocked?: string;
}) {
  if (blocked) return <p className="research-draft-review" role="alert">{blocked} <Link to="/generate">Quay lại Alpha Lab</Link></p>;
  if (!draft) return null;
  return <section aria-label={"Bản nháp từ "+(draft.source || "Alpha Lab")} className="research-draft-review">
    <header className="workspace-controls">
      <h2>Bản nháp từ {draft.source || "Alpha Lab"}</h2>
      {onApply && <button className="btn sm" type="button" disabled={applied} onClick={onApply}>
        {applied ? "Đã đưa vào biểu mẫu" : "Dùng trong biểu mẫu"}
      </button>}
    </header>
    <p>{workspaceScopeLabel(draft.market)} · {draft.expressions.length} công thức đã chọn</p>
    {draft.settings && <p>{draft.settings.universes.join(", ")} · {draft.settings.neutralizations.join(", ")}
      · decay {draft.settings.decay} · trunc {draft.settings.truncation} · NaN {draft.settings.nan} · {draft.settings.period || "chưa chọn kỳ thử"}</p>}
    <p>Bấm dùng để thay nội dung biểu mẫu. Có thể khôi phục bản nháp trước.</p>
    <dl>
      <div><dt>Dataset nguồn</dt><dd>{draft.datasets.join(", ") || "Chưa có thông tin"}</dd></div>
      <div><dt>Field nguồn</dt><dd>{draft.fields.join(", ") || "Chưa có thông tin"}</dd></div>
      {draft.hypothesis && <div><dt>Giả thuyết dùng trong chỉ dẫn</dt><dd>{draft.hypothesis}</dd></div>}
      {draft.provider && <div><dt>Nhà cung cấp đã sinh công thức</dt><dd>{draft.provider}</dd></div>}
    </dl>
    <ul>{draft.expressions.map((expression) => <li key={expression}><AlphaCell expr={expression} /><small style={{display:"block"}}>{originLabel(draft.origins?.[expression])}</small></li>)}</ul>
    {draft.rejected.length > 0 && <details>
      <summary>Công thức bị loại ({draft.rejected.length})</summary>
      <ul>{draft.rejected.map(({ expr, issues }, index) => <li key={index}>
        <code>{expr}</code> · {issues.join(", ")}
      </li>)}</ul>
    </details>}
  </section>;
}
