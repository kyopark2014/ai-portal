export type Role = "admin" | "user";
export interface User { email: string; name: string; picture: string; role: Role; can_review?: boolean; reviewing?: number }
export interface PublicConfig {
  projectName: string;
  authProvider?: string;
  cognitoClientId?: string;
  cognitoDomain?: string;
  loginPath?: string;
}

/** Cognito Hosted UI → Entra ID. 세션 만료(401) 시 여기로 보낸다. */
export const LOGIN_PATH = "/api/auth/login";
let loginRedirecting = false;

/** API 401이면 Entra 로그인으로 보낸다. 초기 /api/me 실패는 call() 이라 여기 안 탄다. */
export function redirectToLogin() {
  if (loginRedirecting || typeof location === "undefined") return;
  loginRedirecting = true;
  location.href = LOGIN_PATH;
}

async function call<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(path, { credentials: "same-origin", ...init });
  if (!res.ok) throw Object.assign(new Error(`HTTP ${res.status}`), { status: res.status });
  return res.json() as Promise<T>;
}

export const getConfig = () => call<PublicConfig>("/api/config");
export const getMe = () => call<User>("/api/me");
export const logout = () => call<{ ok: boolean; logoutUrl?: string }>("/api/auth/logout", { method: "POST" });

// ── catalog ──
export type Kind = "prompt" | "mcp" | "agent" | "skill";
export interface Item {
  id: number; kind: Kind; name: string; description: string; owner: string; source: "portal" | "aws";
  ext_id: string | null; data: Record<string, any>; desc_edited: boolean; can_edit: boolean; usable?: boolean;
  registry_id: string | null; registry_record_id: string | null; registry_status: string | null;
  created_at: number; updated_at: number; status_at?: number | null; registry_error?: string;
}
export interface RegistryInfo { registry_id: string; name: string; status: string; authorizer: string; auto_approval: boolean | null }
const json = (method: string, body?: unknown): RequestInit => ({
  method, headers: { "Content-Type": "application/json" }, body: body === undefined ? undefined : JSON.stringify(body),
});

async function readError(res: Response): Promise<string> {
  let msg = `HTTP ${res.status}`;
  try {
    const b = await res.json();
    if (typeof b.detail === "string") msg = b.detail;
    else if (b.detail) msg = b.detail.map((d: any) => `${(d.loc || []).slice(1).join(".")}: ${d.msg}`).join("; ");
  } catch { /* */ }
  return msg;
}

async function callErr<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(path, { credentials: "same-origin", ...init });
  if (!res.ok) {
    const msg = await readError(res);
    if (res.status === 401) redirectToLogin();
    throw Object.assign(new Error(msg), { status: res.status });
  }
  return res.json() as Promise<T>;
}
export const listItems = (kind: Kind, q = "") => callErr<{ items: Item[] }>(`/api/catalog/${kind}?q=${encodeURIComponent(q)}`).then((r) => r.items);
export const create = (path: string, body: unknown) => callErr<Item>(`/api/${path}`, json("POST", body));
export const uploadSkill = (name: string, file: File, description: string) => {
  const fd = new FormData();
  fd.append("name", name); fd.append("description", description); fd.append("file", file);
  return callErr<Item>("/api/skills/upload", { method: "POST", body: fd });   // Content-Type 은 브라우저가 boundary 와 함께 지정
};
export const updatePrompt = (id: number, body: unknown) => callErr<Item>(`/api/prompts/${id}`, json("PUT", body));
export const refreshPrompt = (id: number) => callErr<Item>(`/api/prompts/${id}/refresh`, json("POST"));
export const testMcp = (id: number) => callErr<{ status: number; tools_status: number; body: string }>(`/api/mcp/${id}/test`, json("POST"));
export const setDescription = (kind: Kind, id: number, description: string) => callErr<Item>(`/api/catalog/${kind}/${id}/description`, json("PATCH", { description }));
export const remove = (kind: Kind, id: number) => callErr<{ ok: boolean; deleted?: string[] }>(`/api/catalog/${kind}/${id}`, json("DELETE"));
export interface GatewayTarget { name: string; target_id: string; status: string }
export const listMcpGatewayTargets = (id: number) =>
  callErr<{ gateway_id: string; region: string; targets: GatewayTarget[] }>(`/api/catalog/mcp/${id}/targets`);
/** Gateway 삭제 확인창 본문: target 목록을 한 줄씩 보여 준다. */
export function gatewayDeleteLines(targets: GatewayTarget[], opts: { registry?: boolean } = {}): string[] {
  const lines = ["AgentCore Gateway와 아래 target이 AWS에서 함께 삭제됩니다."];
  if (targets.length === 0) lines.push("연결된 target이 없습니다.");
  else {
    lines.push(`함께 삭제되는 target (${targets.length}):`);
    for (const t of targets) lines.push(`· ${t.name}${t.status ? ` · ${t.status}` : ""}`);
  }
  if (opts.registry) lines.push("Agent Registry의 record도 함께 삭제됩니다.");
  lines.push("이 작업은 되돌릴 수 없습니다.");
  return lines;
}
export const getSync = () => callErr<{ running: boolean; last: number | null; error: string; added: Record<string, number> }>("/api/sync");
export const syncNow = () => callErr<{ started: boolean }>("/api/sync", json("POST"));
export const registerItem = (kind: Kind, id: number, body?: { gateway_item_id?: number }) =>
  callErr<Item>(`/api/catalog/${kind}/${id}/register`, json("POST", body ?? {}));
export const agentStatus = (id: number) => callErr<Item>(`/api/catalog/agent/${id}/status`, json("POST"));
export const refreshRegistry = (kind: Kind, id: number) => callErr<Item & { registry_reason: string }>(`/api/catalog/${kind}/${id}/registry/refresh`, json("POST"));
export const submitRegistry = (kind: Kind, id: number) => callErr<Item>(`/api/catalog/${kind}/${id}/registry/submit`, json("POST"));

// ── prompt 테스트 (Gateway) ──
export const getAgentModels = () => callErr<{ models: GwModel[] }>("/api/agents/models");
export interface GwModel { id: string; provider: string; endpoint: "chat" | "messages" | null; usable: boolean }
export interface ChatMsg { role: "user" | "assistant"; content: string }
export const getGatewayModels = (refresh = false) =>
  callErr<{ models: GwModel[]; gateway: string }>(`/api/gateway/models${refresh ? "?refresh=true" : ""}`);

/** SSE 스트리밍 채팅. 서버 오류는 HTTP 상태로, 스트림 중 오류는 onEvent({error}) 로 전달된다. */
export async function streamChat(
  body: { model: string; messages: ChatMsg[]; prompt_id?: number | null; values?: Record<string, string>; max_tokens?: number },
  onEvent: (e: { t?: string; done?: boolean; error?: string; usage?: Record<string, number>; ms?: number }) => void,
  signal?: AbortSignal,
) {
  const res = await fetch("/api/chat", { ...json("POST", body), credentials: "same-origin", signal });
  if (!res.ok) {
    const msg = await readError(res);
    if (res.status === 401) redirectToLogin();
    throw new Error(msg);
  }
  const reader = res.body!.getReader(); const dec = new TextDecoder(); let buf = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += dec.decode(value, { stream: true });
    let i: number;
    while ((i = buf.indexOf("\n\n")) >= 0) {
      const line = buf.slice(0, i).trim(); buf = buf.slice(i + 2);
      if (line.startsWith("data:")) { try { onEvent(JSON.parse(line.slice(5))); } catch { /* */ } }
    }
  }
}
export const cancelApproval = (kind: Kind, id: number) => callErr<Item>(`/api/catalog/${kind}/${id}/registry/cancel`, json("POST"));

// ── 승인 큐 (관리자) ──
export type RecStatus = "PENDING_APPROVAL" | "APPROVED" | "REJECTED" | "DEPRECATED" | "DRAFT";
export interface RegRecord {
  recordId: string; name: string; description: string; recordType: string; status: string;
  recordVersion: string; createdAt: string | null; updatedAt: string | null;
  portal: { id: number; kind: Kind; name: string; owner: string } | null;
  reviewers?: string[]; can_decide?: boolean;
}
export interface RegDetail extends RegRecord { statusReason: string; content: unknown; registryId: string }
export const listApprovals = (status: RecStatus = "PENDING_APPROVAL") =>
  callErr<{ records: RegRecord[]; registryId: string }>(`/api/approvals?status=${status}`);
export const getApproval = (id: string) => callErr<RegDetail>(`/api/approvals/${encodeURIComponent(id)}`);
export const resetDeprecated = (id: string) =>
  callErr<unknown>(`/api/approvals/${encodeURIComponent(id)}/reset`, json("POST", {}));
export const decide = (id: string, decision: "APPROVED" | "REJECTED" | "DEPRECATED", reason: string) =>
  callErr<{ recordId: string; status: string; statusReason: string }>(
    `/api/approvals/${encodeURIComponent(id)}/decision`, json("POST", { decision, reason }));

// ── MCP 테스트 (harness agent) ──
export interface McpAppPayload {
  resourceUri: string;
  html: string;
  tool: string;
  mcpServer?: string;
  mimeType?: string;
  csp?: Record<string, unknown>;
  toolResult?: {
    content: Array<{ type: string; text?: string; [key: string]: unknown }>;
    isError?: boolean;
  };
}
export interface McpEvent {
  t?: string; tool_start?: string; tool_call?: string; input?: string; tool_result?: string; tool?: string;
  mcpApp?: McpAppPayload; i?: number;
  stop?: string; done?: boolean; error?: string; status?: string; usage?: Record<string, number | null>;
}
export const mcpTestStatus = () => callErr<{ ready: boolean; harness_arn: string }>("/api/mcp/test-status");
export async function streamMcpChat(
  id: number, body: { messages: ChatMsg[]; session_id: string; prompt_id?: number | null }, onEvent: (e: McpEvent) => void, signal?: AbortSignal,
  path: "mcp" | "skills" = "mcp",
) {
  const res = await fetch(`/api/${path}/${id}/chat`, { ...json("POST", body), credentials: "same-origin", signal });
  if (!res.ok) {
    const msg = await readError(res);
    if (res.status === 401) redirectToLogin();
    throw new Error(msg);
  }
  const reader = res.body!.getReader(); const dec = new TextDecoder(); let buf = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += dec.decode(value, { stream: true });
    let i: number;
    while ((i = buf.indexOf("\n\n")) >= 0) {
      const line = buf.slice(0, i).trim(); buf = buf.slice(i + 2);
      if (line.startsWith("data:")) { try { onEvent(JSON.parse(line.slice(5))); } catch { /* */ } }
    }
  }
}

// ── Agent 테스트 ──
export async function streamAgentChat(
  id: number, body: { messages: ChatMsg[]; session_id: string; prompt_id?: number | null }, onEvent: (e: McpEvent) => void, signal?: AbortSignal,
) {
  const res = await fetch(`/api/agents/${id}/chat`, { ...json("POST", body), credentials: "same-origin", signal });
  if (!res.ok) {
    const msg = await readError(res);
    if (res.status === 401) redirectToLogin();
    throw new Error(msg);
  }
  const reader = res.body!.getReader(); const dec = new TextDecoder(); let buf = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += dec.decode(value, { stream: true });
    let i: number;
    while ((i = buf.indexOf("\n\n")) >= 0) {
      const line = buf.slice(0, i).trim(); buf = buf.slice(i + 2);
      if (line.startsWith("data:")) { try { onEvent(JSON.parse(line.slice(5))); } catch { /* */ } }
    }
  }
}
export const streamSkillChat: typeof streamMcpChat = (id, body, onEvent, signal) => streamMcpChat(id, body, onEvent, signal, "skills");

// ── 내 레코드 ──
export const myRecords = () => callErr<{ items: Item[]; counts: Record<string, number>; total: number }>("/api/my/records");

// ── 관리자(승인 가능한 사람) 관리 ──
export interface AdminEntry { email: string; removable: boolean }
export const listAdmins = () => callErr<{ admins: AdminEntry[]; me: string }>("/api/admins");
export const addAdmin = (email: string) => callErr<{ admins: AdminEntry[]; me: string }>("/api/admins", json("POST", { email }));
export const removeAdmin = (email: string) => callErr<{ admins: AdminEntry[]; me: string }>(`/api/admins?email=${encodeURIComponent(email)}`, json("DELETE"));

// ── 관리자 대시보드 / 레지스트리 관리 ──
export interface UserStat {
  email: string; name: string; login_count: number; first_login: number | null; last_login: number | null;
  kinds: Record<string, Record<string, number>>; statuses: Record<string, number>; total: number; is_admin: boolean;
}
export interface Dashboard {
  totals: { total_logins: number; unique_users: number; active_7d: number };
  users: UserStat[]; recent_logins: { email: string; name: string; logged_at: number }[];
  registry: { by_type: Record<string, Record<string, number>>; total: number; error: string }; admins: string[];
}
export const adminDashboard = () => callErr<Dashboard>("/api/admin/dashboard");
export const myRecordsAll = () => callErr<{ items: Item[]; counts: Record<string, number>; total: number }>("/api/my/records?scope=all");

// ── record 별 reviewer (관리자 전용) ──
export interface PickUser { email: string; name: string; is_admin: boolean; last_login: number | null }
export const searchUsers = (q: string, limit = 20) =>
  callErr<{ users: PickUser[]; total: number }>(`/api/reviewers/users?q=${encodeURIComponent(q)}&limit=${limit}`);
export const getReviewers = (recordId: string) => callErr<{ reviewers: string[] }>(`/api/reviewers/${encodeURIComponent(recordId)}`);
export const addReviewer = (record_id: string, email: string) => callErr<{ reviewers: string[] }>("/api/reviewers", json("POST", { record_id, email }));
export const removeReviewer = (record_id: string, email: string) =>
  callErr<{ reviewers: string[] }>(`/api/reviewers?record_id=${encodeURIComponent(record_id)}&email=${encodeURIComponent(email)}`, json("DELETE"));

export const registryInfo = () => callErr<RegistryInfo>("/api/registry");

// ── 승인 자동화 정책 ──
export interface Policy { auto_approval: boolean; auto_review: boolean; changed_by?: string; changed_at?: number }
export const getPolicy = () => callErr<Policy>("/api/policy");
export const setPolicy = (body: Partial<Pick<Policy, "auto_approval" | "auto_review">>) => callErr<Policy>("/api/policy", json("PUT", body));

// ── MCP·Agent 사용 신청 ──
export interface UsageState {
  applicable: boolean; registered?: boolean; can_use?: boolean; can_request?: boolean;
  usage_free?: boolean;   // IAM MCP 등 사용 신청 불필요
  status?: "NONE" | "PENDING" | "APPROVED" | "REJECTED"; reason?: string;
}
export interface UsageRequest {
  item_id: number; email: string; status: "PENDING" | "APPROVED" | "REJECTED"; requested_at: number;
  decided_at: number | null; decided_by: string; reason: string;
  mcp: { id: number; kind?: "mcp" | "agent"; name: string; owner: string; description: string };
}
export type UsageKind = "mcp" | "agent";
export const myUsage = (id: number, kind: UsageKind = "mcp") => callErr<UsageState>(`/api/${kind}/${id}/usage`);
export const cancelUsage = (id: number, kind: UsageKind = "mcp") => callErr<UsageState>(`/api/${kind}/${id}/usage`, json("DELETE"));
export const requestUsage = (id: number, kind: UsageKind = "mcp") => callErr<UsageState>(`/api/${kind}/${id}/usage`, json("POST"));
export const listUsageRequests = (status: "PENDING" | "APPROVED" | "REJECTED" = "PENDING") =>
  callErr<{ requests: UsageRequest[] }>(`/api/usage-requests?status=${status}`);
export const decideUsage = (itemId: number, email: string, decision: "APPROVED" | "REJECTED", reason = "") =>
  callErr<unknown>(`/api/usage-requests/${itemId}/${encodeURIComponent(email)}/decision`, json("POST", { decision, reason }));

// ── 에이전트 생성 (harness) ──
export interface AgentCreateBody {
  name: string; model: string; system_prompt: string; prompt_id: number | null;
  mcp_ids: number[]; skill_ids: number[]; auth: "IAM" | "JWT"; description?: string;
}
export const createAgent = (body: AgentCreateBody) => callErr<Item & { registry_error?: string }>("/api/agents/create", json("POST", body));
/** 에이전트 생성용 MCP(승인 필요 runtime 제외, Gateway 는 data.targets 포함). */
export const getAgentMcps = () => callErr<{ items: Item[] }>("/api/agents/mcps").then((r) => r.items);

// ── runtime MCP 승인 프로세스 / Gateway target 등록 ──
export const listGateways = () => callErr<{ items: Item[] }>("/api/gateways").then((r) => r.items);
export const listJwtGateways = () => callErr<{ items: Item[] }>("/api/gateways/jwt").then((r) => r.items);
export const createGateway = (body: { name: string; description?: string }) =>
  callErr<Item>("/api/gateways", json("POST", body));
export const setRuntimeApproval = (id: number, body: { approval_required: boolean; gateway_item_id?: number | null }) =>
  callErr<Item>(`/api/mcp/${id}/approval-config`, json("POST", body));

// ── 로그 확인 (관리자) ──
export interface LogTarget { id: string; name: string; item_id: number }
export interface LogRow {
  time: string; user_email: string | null; caller: string | null; method: string; mcp_target: string | null; tool: string | null;
  arguments: string | null; blocked: boolean; block_reason: string | null; status: number | null; is_error: boolean;
  error_message: string | null; resp_bytes: number | null; latency_ms: number | null;
}
export interface LogQuery { kind: "mcp" | "agent"; target: string; start: string; end: string; user: string; tool: string; all_methods: boolean; only_problems: boolean }
export const logTargets = (kind: "mcp" | "agent") => callErr<{ targets: LogTarget[]; retention_days: number; note: string }>(`/api/admin/logs/targets?kind=${kind}`);
export const logStart = (q: LogQuery) => callErr<{ query_id: string }>("/api/admin/logs/query", json("POST", q));
export const logStatus = (id: string) => callErr<{ state: string; reason: string; scanned_bytes: number | null; millis: number | null }>(`/api/admin/logs/query/${id}`);
export const logResults = (id: string) => callErr<{ columns: string[]; rows: LogRow[]; truncated: boolean; scanned_bytes: number | null }>(`/api/admin/logs/query/${id}/results`);
export const logDownloadUrl = (id: string, format: "csv" | "json") => `/api/admin/logs/query/${id}/download?format=${format}`;

// ── Gateway 본문 로그 (관리자) ──
export interface GatewayBodyLogMeta {
  retention_days: number; bucket: string; table: string; workgroup: string; note: string;
}
export interface GatewayBodyLogRow {
  requested_at: string | null; request_id: string; user_email: string | null; user_id: string | null;
  sso_subject: string | null; provider: string | null; client: string | null; model_alias: string | null;
  status: string | null; is_streaming: boolean; date: string | null; s3_path: string | null;
  prompt_preview: string | null;
}
export interface GatewayBodyLogQuery {
  start: string; end: string; user: string; model: string; status: string;
  provider: string; client: string; streaming: string;
}
export interface GatewayBodyLogDetail extends GatewayBodyLogRow {
  prompt_preview: string | null;
  request_body: unknown; response_body: unknown; error: unknown; s3_key: string;
  completed_at?: string | null;
}
export const gatewayBodyLogMeta = () => callErr<GatewayBodyLogMeta>("/api/admin/gateway-body-logs/meta");
export const gatewayBodyLogStart = (q: GatewayBodyLogQuery) =>
  callErr<{ query_id: string; empty: boolean }>("/api/admin/gateway-body-logs/query", json("POST", q));
export const gatewayBodyLogStatus = (id: string) =>
  callErr<{ state: string; reason: string; scanned_bytes: number | null; millis: number | null }>(
    `/api/admin/gateway-body-logs/query/${id}`);
export const gatewayBodyLogResults = (id: string) =>
  callErr<{ columns: string[]; rows: GatewayBodyLogRow[]; truncated: boolean; scanned_bytes: number | null }>(
    `/api/admin/gateway-body-logs/query/${id}/results`);
export const gatewayBodyLogDownloadUrl = (id: string, format: "csv" | "json") =>
  `/api/admin/gateway-body-logs/query/${id}/download?format=${format}`;
export const gatewayBodyLogDetail = (requestId: string, dt: string, s3Path = "") => {
  const q = new URLSearchParams({ request_id: requestId, dt });
  if (s3Path) q.set("s3_path", s3Path);
  return callErr<GatewayBodyLogDetail>(`/api/admin/gateway-body-logs/detail?${q}`);
};
