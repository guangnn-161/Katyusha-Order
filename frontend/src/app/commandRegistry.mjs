export const COMMAND_REGISTRY = Object.freeze([
  ["OVW", "command", "/", "System Overview", "Tổng quan hệ thống", "Overview", ["trạng thái", "tài nguyên"]],
  ["CAT", "catalog", "/catalog", "Data Catalog", "Danh mục dữ liệu", "Research", ["đồng bộ", "phạm vi", "universe"]],
  ["DAT", "data", "/data", "Data Explorer", "Khám phá dữ liệu", "Research", ["trường dữ liệu", "dataset", "field"]],
  ["STR", "strategies", "/strategies", "Strategy Lab", "Phòng chiến lược", "Research", ["giả thuyết", "hypothesis"]],
  ["PRM", "prompts", "/prompts", "Prompt Library", "Thư viện prompt", "Research", ["lời nhắc", "thư viện"]],
  ["TPL", "templates", "/templates", "Template Studio", "Soạn mẫu alpha", "Build", ["biểu mẫu", "recipe"]],
  ["LAB", "generate", "/generate", "Alpha Lab", "Phòng alpha", "Build", ["tạo alpha", "FastExpr"]],
  ["AUT", "autopilot", "/autopilot", "AutoPilot", "Tự động nghiên cứu", "Build", ["forge", "pipeline"]],
  ["MEM", "memetic", "/memetic", "Memetic", "Nghiên cứu Memetic", "Regular", ["chiến dịch", "vòng chạy"]],
  ["SIM", "simulate", "/simulate", "Simulation", "Mô phỏng", "Run", ["backtest", "chi phí"]],
  ["EVO", "evolution", "/evolution", "Evolution Lab", "Phòng tiến hóa", "Run", ["MAP-Elites", "TPE"]],
  ["SUP", "super", "/super", "SuperAlpha", "Tổ hợp SuperAlpha", "Run", ["combo", "adaptive search"]],
  ["GRF", "graph", "/graph", "Research Graph", "Đồ thị nghiên cứu", "Analyse", ["mạng lưới", "lineage"]],
  ["RES", "results", "/results", "Results & Analytics", "Kết quả và phân tích", "Analyse", ["Sharpe", "Fitness", "dossier"]],
  ["PRT", "portfolio", "/portfolio", "Portfolio Lab", "Phòng danh mục", "Analyse", ["danh mục", "đa dạng hóa"]],
  ["OSM", "osmosis", "/osmosis", "Osmosis Allocator", "Phân bổ Osmosis", "Analyse", ["điểm", "phân bổ"]],
  ["SUB", "submission-hub", "/submission-hub", "Submission Hub", "Trung tâm nộp alpha", "Analyse", ["Power Pool", "Genius", "Kho Chờ Nộp"]],
  ["QGR", "quality-guards", "/quality-guards", "Quality Guards & Radar", "Kiểm soát chất lượng và radar", "Analyse", ["preflight", "cách ly", "ladder"]],
  ["RCT", "rescue-tuner", "/rescue-tuner", "Rescue Combo Tuner", "Cứu hộ alpha và tinh chỉnh tổ hợp", "Analyse", ["phòng khám", "kiểm định độ bền"]],
  ["OPS", "ops-center", "/ops-center", "Ops Center", "Trung tâm vận hành", "Analyse", ["tác vụ", "overfit", "ROI"]],
  ["MYA", "account", "/my-alphas", "My Alphas", "Alpha của tôi", "Analyse", ["tài khoản", "alpha đã nộp"]],
  ["OPR", "operators", "/operators", "Operator Atlas", "Bản đồ toán tử", "Analyse", ["operators", "toán tử"]],
  ["TRN", "regions", "/regions", "Transfer Lab", "Phòng chuyển giao", "Analyse", ["vùng thị trường", "shared fields"]],
  ["SET", "settings", "/settings", "Settings", "Cài đặt", "Settings", ["tùy chọn", "kết nối"]],
].map(([mnemonic, navId, path, titleEn, titleVi, group, aliases]) => Object.freeze({
  mnemonic, navId, path, titleEn, titleVi, group, aliases: Object.freeze(aliases),
})));

const tabbedPaths = new Set(["/submission-hub", "/quality-guards", "/rescue-tuner", "/ops-center"]);
export const CAMPAIGN_WORKSPACE_PATH = "/ops-center/campaigns";
export const WORKSPACE_ORDER = Object.freeze([
  "Tổng quan", "Nghiên cứu", "Thực thi", "Vận hành", "Kết quả", "Danh mục", "Hệ thống",
]);
const workspaces = [
  ["command"],
  ["catalog", "data", "strategies", "prompts", "templates", "generate", "operators", "regions"],
  ["autopilot", "memetic", "simulate", "evolution", "super"],
  ["ops-center", "quality-guards", "rescue-tuner"],
  ["graph", "results", "account"],
  ["portfolio", "osmosis", "submission-hub"],
  ["settings"],
];
const workspaceById = new Map(workspaces.flatMap((ids, index) => ids.map(id => [id, WORKSPACE_ORDER[index]])));
export const workspaceGroup = (id) => workspaceById.get(id);
const campaignNames = ["chien dich regular", "orchestrator", "system observer"];
export function campaignCommand(query) {
  const normalized = normalizeCommandQuery(query);
  return normalized.length >= 4 && campaignNames.some(name => name.includes(normalized));
}

// Match the workspace identity without interpreting its tabs, query, or hash.
export function matchCommandPath(pathname) {
  const path = pathname.toLowerCase();
  if (path === "/") return COMMAND_REGISTRY[0];

  const base = path.replace(/\/+$/, "");
  const canonical = base === "/forge" ? "/autopilot" : base;
  return COMMAND_REGISTRY.find((entry) =>
    entry.path === canonical || (tabbedPaths.has(entry.path) && path.startsWith(entry.path + "/")),
  );
}

export function normalizeCommandQuery(value) {
  return value.trim().toLowerCase().normalize("NFD")
    .replace(/\p{M}/gu, "").replace(/đ/g, "d").replace(/\s+/g, " ");
}

const searchIndex = COMMAND_REGISTRY.map((entry) => ({
  entry,
  mnemonic: entry.mnemonic.toLowerCase(),
  titles: [entry.titleEn, entry.titleVi].map(normalizeCommandQuery),
  aliases: entry.aliases.map(normalizeCommandQuery),
  group: normalizeCommandQuery(entry.group),
}));

function searchRank(candidate, query) {
  if (candidate.mnemonic === query) return 0;
  if (candidate.mnemonic.startsWith(query)) return 1;
  if (candidate.titles.some((title) => title.includes(query))) return 2;
  if (candidate.aliases.some((alias) => alias.includes(query))) return 3;
  if (candidate.group.includes(query)) return 4;
  return -1;
}

// The authenticated shell can pass the currently available entries from its navigation metadata.
export function searchCommands(query, available = COMMAND_REGISTRY) {
  const normalized = normalizeCommandQuery(query);
  const availableIds = new Set(available.map((entry) => entry.navId));
  const candidates = searchIndex.filter(({ entry }) => availableIds.has(entry.navId));
  if (!normalized) return candidates.map(({ entry }) => entry);

  const ranked = [[], [], [], [], []];
  for (const candidate of candidates) {
    const rank = candidate.entry.navId === "ops-center" && campaignCommand(normalized)
      ? Math.max(searchRank(candidate, normalized), 0) : searchRank(candidate, normalized);
    if (rank >= 0) ranked[rank].push(candidate.entry);
  }
  return ranked.flat();
}
