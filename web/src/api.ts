export interface SessionInfo {
  organization_id: string;
  principal_id: string;
  membership_id: string;
  display_name: string;
  roles: string[];
  can_manage_identity: boolean;
  can_manage_workflows: boolean;
  view_level: "executive" | "lead" | "member";
}

export interface DraftNode {
  node_id: string;
  title: string;
  expected_result: string;
  assignee_membership_id: string;
  executor_type: "human" | "agent" | "tool";
  depends_on: string[];
  verification_criteria?: string | null;
}

export interface ToolItem {
  tool_id: string;
  kind: string;
  name: string;
  version: string;
  description: string;
  side_effect_free: boolean;
}

let csrfToken = "";

export function setCsrf(token: string) {
  csrfToken = token;
}

export function readCsrfCookie(): string {
  const item = document.cookie.split("; ").find((v) => v.startsWith("duomit_csrf="));
  return item ? item.slice("duomit_csrf=".length) : "";
}

export async function api<T = Record<string, unknown>>(
  path: string,
  options: { method?: "GET" | "POST"; body?: unknown; csrf?: boolean } = {},
): Promise<T> {
  const headers: Record<string, string> = {};
  if (options.body !== undefined) {
    headers["Content-Type"] = "application/json";
  }
  if (options.csrf) {
    headers["X-Duomit-CSRF"] = csrfToken || readCsrfCookie();
  }
  const res = await fetch(`/api/${path}`, {
    method: options.method ?? "GET",
    headers,
    body: options.body !== undefined ? JSON.stringify(options.body) : undefined,
  });
  const data = await res.json();
  if (!res.ok) {
    throw new Error(data.message || `Request failed (${res.status})`);
  }
  return data as T;
}
