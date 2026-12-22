import type { Ctx } from "../../lib/store";

export type LabScope = { account?: string; market: Ctx };
export type LabInput = LabScope & {
  source: string;
  stage?: "ideate" | "generate";
  prompt?: string;
  datasets?: string[];
  operators?: string[];
  mode?: "single" | "multi";
};
export type LabRejection = { expr: string; issues: string[] };
export type ExpressionOrigin = {
  id: string; source: string; model?: string; provider?: string; experiment_id?: string;
  hypothesis_ids?: number[]; parent?: string; parent_id?: string; mutation?: string; selector?: string;
  alpha_id?: string; run_id?: number; repaired?: boolean;
};
export type OriginMap = Record<string, ExpressionOrigin>;
export type MarketSettings = {
  universes: string[]; neutralizations: string[]; decay: number; truncation: number;
  nan: string; period?: string; pasteurization?: string; maxTrade?: string;
};
export function originLabel(origin?: ExpressionOrigin) {
  if (!origin) return "Chưa lưu nguồn công thức";
  return [origin.id, origin.source, origin.provider, origin.model !== origin.source && origin.model,
    origin.selector !== origin.source && origin.selector, origin.repaired && "đã sửa bằng LLM",
    origin.hypothesis_ids?.length ? "Giả thuyết #" + origin.hypothesis_ids.join(", #") : "",
    origin.parent_id && "Cha " + origin.parent_id, origin.parent, origin.mutation].filter(Boolean).join(" · ");
}
export function selectedOrigins(expressions: string[], origins?: OriginMap): OriginMap {
  return Object.fromEntries(expressions.filter(expr => origins && Object.prototype.hasOwnProperty.call(origins, expr))
    .map(expr => [expr, origins![expr]]));
}
export type LabOrigin = { origins?: OriginMap; source?: string; version?: number;
  settings?: MarketSettings; fields: string[]; datasets: string[]; hypothesis?: string; provider?: string };
export type AlphaLabDraft = LabScope & LabOrigin & {
  expressions: string[];
  rejected: LabRejection[];
};

export function labScopeKey(scope: LabScope) {
  const { instrument, region, delay, universe } = scope.market;
  return JSON.stringify([scope.account, instrument, region, delay, universe]);
}

export function matchesLabScope(candidate: LabScope | null | undefined, current: LabScope) {
  return !!candidate?.account && !!candidate.market && labScopeKey(candidate) === labScopeKey(current);
}
