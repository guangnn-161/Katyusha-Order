export type CommandMnemonic =
  | "OVW" | "CAT" | "DAT" | "STR" | "PRM" | "TPL" | "LAB" | "AUT" | "MEM" | "SIM" | "EVO" | "SUP"
  | "GRF" | "RES" | "PRT" | "OSM" | "SUB" | "QGR" | "RCT" | "OPS" | "MYA" | "OPR" | "TRN" | "SET";

export type CommandNavId =
  | "command" | "catalog" | "data" | "strategies" | "prompts" | "templates" | "generate" | "autopilot"
  | "memetic" | "simulate" | "evolution" | "super" | "graph" | "results" | "portfolio" | "osmosis"
  | "submission-hub" | "quality-guards" | "rescue-tuner" | "ops-center" | "account" | "operators"
  | "regions" | "settings";

export type CommandPath =
  | "/" | "/catalog" | "/data" | "/strategies" | "/prompts" | "/templates" | "/generate" | "/autopilot"
  | "/memetic" | "/simulate" | "/evolution" | "/super" | "/graph" | "/results" | "/portfolio"
  | "/osmosis" | "/submission-hub" | "/quality-guards" | "/rescue-tuner" | "/ops-center" | "/my-alphas"
  | "/operators" | "/regions" | "/settings";

export type CommandGroup =
  | "Overview" | "Research" | "Build" | "Regular" | "Run" | "Analyse" | "Settings";

export interface CommandRegistryEntry {
  readonly mnemonic: CommandMnemonic;
  readonly navId: CommandNavId;
  readonly path: CommandPath;
  readonly titleEn: string;
  readonly titleVi: string;
  readonly group: CommandGroup;
  readonly aliases: readonly string[];
}

export const COMMAND_REGISTRY: readonly CommandRegistryEntry[];
export const CAMPAIGN_WORKSPACE_PATH: "/ops-center/campaigns";
export const WORKSPACE_ORDER: readonly string[];
export function workspaceGroup(id: string): string | undefined;
export function campaignCommand(query: string): boolean;
export function matchCommandPath(pathname: string): CommandRegistryEntry | undefined;
export function normalizeCommandQuery(value: string): string;
export function searchCommands(
  query: string,
  available?: readonly CommandRegistryEntry[],
): CommandRegistryEntry[];
