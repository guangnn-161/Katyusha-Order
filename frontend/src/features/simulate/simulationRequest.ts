import { api } from "../../lib/api";

// Save only the intent key. The expression list and market remain in the user's draft.
// A lost HTTP response must reuse the same key, even after a page reload.
export async function startSimulation(endpoint: string, account: string | undefined, body: Record<string, unknown>) {
  if (!account) return { error: "Chưa xác minh được tài khoản.", job_id: "" };
  try {
    const bytes = new TextEncoder().encode(JSON.stringify([account, endpoint, body]));
    const hash = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
    const key = "ace2:sim-intent:" + Array.from(hash, n => n.toString(16).padStart(2, "0")).join("");
    const request_id = localStorage.getItem(key) || crypto.randomUUID();
    localStorage.setItem(key, request_id);
    const start = await api.post<{job_id: string}>(endpoint, { ...body, account, request_id });
    if (start.job_id) localStorage.removeItem(key);
    return start;
  } catch {
    return { error: "Không xác định được trạng thái gửi. Hãy đối soát trước khi đổi cấu hình.", job_id: "" };
  }
}
