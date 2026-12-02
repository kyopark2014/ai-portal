import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import * as api from "./api";
import type { Item, Kind, User } from "./api";
import ConfirmDialog, { type ConfirmSpec } from "./ConfirmDialog";
import { CreateModal, DetailModal } from "./Modals";
import ReviewerPicker from "./ReviewerPicker";

export const KINDS: { kind: Kind; label: string; icon: string; blurb: string }[] = [
  { kind: "prompt", label: "Prompt", icon: "✎", blurb: "Amazon Bedrock Prompt Management" },
  { kind: "mcp", label: "MCP", icon: "⌁", blurb: "Gateway · Runtime · Custom endpoint" },
  { kind: "skill", label: "Skill", icon: "✦", blurb: "Git / S3 스킬" },
  { kind: "agent", label: "Agent", icon: "◈", blurb: "AgentCore harness · runtime" },
];

/** MCP 하위 유형: Gateway(AgentCore), Runtime(계정 runtime MCP), Custom(endpoint 직접 등록). */
export type McpSub = "all" | "gateway" | "runtime" | "custom";
export const MCP_SUBS: { id: McpSub; label: string; blurb: string }[] = [
  { id: "all", label: "All", blurb: "Gateway · Runtime · Custom endpoint" },
  { id: "gateway", label: "Gateway", blurb: "AgentCore Gateway" },
  { id: "runtime", label: "Runtime", blurb: "이 계정의 AgentCore runtime MCP" },
  { id: "custom", label: "Custom", blurb: "원격 endpoint 를 직접 등록한 MCP" },
];

export function mcpSubOf(it: Item): Exclude<McpSub, "all"> {
  const k = it.data?.kind;
  if (k === "gateway" || k === "runtime") return k;
  return "custom";
}

/** 카드 배지: Registry 상태를 사람이 읽는 말로. APPROVED 는 '등록'(등록 승인 완료)이다. */
export function statusText(st: string | null, usable?: boolean): string {
  if (st === "APPROVED" && usable) return "사용 가능";      // 사용 승인·IAM MCP·Skill/Prompt(등록만) 등
  return ({ APPROVED: "등록", PENDING_APPROVAL: "승인 대기", DRAFT: "초안", REJECTED: "거절됨", DEPRECATED: "Deprecated", CREATING: "등록 중", UPDATING: "갱신 중" } as Record<string, string>)[st ?? ""] ?? (st ?? "");
}

/** runtime MCP 승인 프로세스 배지. Gateway 연결이 끝나면 «승인 완료». */
export function runtimeApprovalBadge(d: Record<string, any> | undefined): { text: string; cls: string } | null {
  if (!d || d.kind !== "runtime" || !d.approval_required) return null;
  if (d.approval_gateway_id) return { text: "승인 완료", cls: "badge st-APPROVED" };
  return { text: "승인 필요", cls: "badge st-PENDING_APPROVAL" };
}

function ApprovalBadge({ data }: { data: Record<string, any> | undefined }) {
  const b = runtimeApprovalBadge(data);
  return b ? <span className={b.cls}>{b.text}</span> : null;
}

/** Runtime 카드 정렬: 승인 완료 → 등록 → 그 외. 작을수록 위. */
function runtimeCardRank(it: Item): number {
  const d = it.data || {};
  if (d.kind === "runtime" && d.approval_required && d.approval_gateway_id) return 0; // 승인 완료
  if (it.registry_status === "APPROVED") return 1; // 등록
  if (it.registry_status === "PENDING_APPROVAL") return 2;
  if (it.registry_status === "DRAFT" || it.registry_status === "CREATING" || it.registry_status === "UPDATING") return 3;
  if (it.registry_status) return 4;
  return 5;
}

export function ago(ts: number): string {
  const s = Math.max(0, Date.now() / 1000 - ts);
  if (s < 60) return "방금 전";
  if (s < 3600) return `${Math.floor(s / 60)}분 전`;
  if (s < 86400) return `${Math.floor(s / 3600)}시간 전`;
  return `${Math.floor(s / 86400)}일 전`;
}

function subtitle(it: Item): string {
  const d = it.data;
  if (it.kind === "prompt") return d.model_id || "모델 미지정";
  if (it.kind === "mcp") {
    if (d.kind === "gateway") return `Gateway · ${d.region} · ${d.authorizer} · ${d.status}`;
    if (d.kind === "runtime") return `Runtime · ${d.auth} · ${d.status}`;
    return `Custom · ${d.endpoint || ""}`;
  }
  if (it.kind === "agent") return `${d.agent_type ?? "custom"}${d.status ? " · " + d.status : ""}`;
  return d.source_label || "";
}

function CardMenu({ name, canDelete, onOpen, onDelete, onReviewer }: { name: string; canDelete: boolean; onOpen: () => void; onDelete: () => void; onReviewer?: () => void }) {
  const [open, setOpen] = useState(false);
  const root = useRef<HTMLDivElement>(null);
  const btn = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (!open) return;
    const down = (e: MouseEvent) => { if (!root.current?.contains(e.target as Node)) setOpen(false); };
    const key = (e: KeyboardEvent) => { if (e.key === "Escape") { setOpen(false); btn.current?.focus(); } };
    document.addEventListener("mousedown", down); document.addEventListener("keydown", key);
    root.current?.querySelector<HTMLElement>('[role="menuitem"]')?.focus();
    return () => { document.removeEventListener("mousedown", down); document.removeEventListener("keydown", key); };
  }, [open]);
  const move = (e: React.KeyboardEvent) => {
    if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
    e.preventDefault();
    const items = Array.from(root.current!.querySelectorAll<HTMLElement>('[role="menuitem"]'));
    const i = items.indexOf(document.activeElement as HTMLElement);
    items[(i + (e.key === "ArrowDown" ? 1 : -1) + items.length) % items.length]?.focus();
  };
  const pick = (fn: () => void) => () => { setOpen(false); fn(); };
  return (
    <div className="menu" ref={root} onKeyDown={move}>
      <button ref={btn} type="button" className="kebab" aria-label={`${name} 메뉴`} aria-haspopup="menu" aria-expanded={open}
        onClick={() => setOpen(!open)}>⋮</button>
      {open && (
        <div className="menu-pop" role="menu">
          <button type="button" role="menuitem" onClick={pick(onOpen)}>Open</button>
          {onReviewer && <button type="button" role="menuitem" onClick={pick(onReviewer)}>Add reviewer</button>}
          {canDelete && <button type="button" role="menuitem" className="del" onClick={pick(onDelete)}>Delete</button>}
        </div>
      )}
    </div>
  );
}

const KIND_KEY = "ai-portal.explore.kind";
const VIEW_KEY = "ai-portal.explore.view";
const MCP_SUB_KEY = "ai-portal.explore.mcpSub";
const KIND_IDS: Kind[] = ["prompt", "mcp", "skill", "agent"];
const MCP_SUB_IDS: McpSub[] = ["all", "gateway", "runtime", "custom"];

function loadKind(): Kind {
  try {
    const v = localStorage.getItem(KIND_KEY);
    if (v && (KIND_IDS as string[]).includes(v)) return v as Kind;
  } catch { /* */ }
  return "prompt";
}
function loadView(): "grid" | "list" {
  try {
    const v = localStorage.getItem(VIEW_KEY);
    if (v === "grid" || v === "list") return v;
  } catch { /* */ }
  return "grid";
}
function loadMcpSub(): McpSub {
  try {
    const v = localStorage.getItem(MCP_SUB_KEY);
    if (v && (MCP_SUB_IDS as string[]).includes(v)) return v as McpSub;
  } catch { /* */ }
  return "all";
}

export default function Explore({ user }: { user: User }) {
  const [kind, setKindState] = useState<Kind>(loadKind);
  const [mcpSub, setMcpSubState] = useState<McpSub>(loadMcpSub);
  const [items, setItems] = useState<Item[]>([]);
  const [q, setQ] = useState("");
  const [mine, setMine] = useState(false);
  const [view, setViewState] = useState<"grid" | "list">(loadView);
  function setKind(k: Kind) {
    setKindState(k);
    try { localStorage.setItem(KIND_KEY, k); } catch { /* */ }
  }
  function setMcpSub(s: McpSub) {
    setMcpSubState(s);
    try { localStorage.setItem(MCP_SUB_KEY, s); } catch { /* */ }
  }
  function setView(v: "grid" | "list") {
    setViewState(v);
    try { localStorage.setItem(VIEW_KEY, v); } catch { /* */ }
  }
  const [loading, setLoading] = useState(true);
  const [err, setErr] = useState("");
  const [creating, setCreating] = useState(false);
  const [notice, setNotice] = useState<{ ok: boolean; text: string } | null>(null);
  const [open, setOpen] = useState<Item | null>(null);
  const [ask, setAsk] = useState<ConfirmSpec | null>(null);
  const [reviewerFor, setReviewerFor] = useState<Item | null>(null);
  const isAdmin = user.role === "admin";
  const [sync, setSync] = useState<{ running: boolean; error: string } | null>(null);

  const reqSeq = useRef(0);
  const load = useCallback(async () => {
    // 늦게 도착한 이전 요청(다른 탭/검색어)의 응답이 현재 화면을 덮어쓰지 않도록 순번으로 걸러낸다.
    const seq = ++reqSeq.current;
    setLoading(true); setErr("");
    try {
      const r = await api.listItems(kind, q);
      if (seq === reqSeq.current) setItems(r);
    } catch (e: any) { if (seq === reqSeq.current) setErr(e.message); }
    if (seq === reqSeq.current) setLoading(false);
  }, [kind, q]);

  // 비동기 콜백(동기화 폴링 등)이 항상 현재 탭 기준의 load를 호출하도록 최신 함수를 보관한다.
  const loadRef = useRef(load);
  loadRef.current = load;

  useEffect(() => { const t = setTimeout(load, q ? 250 : 0); return () => clearTimeout(t); }, [load, q]);

  // 로그인 직후 백그라운드 동기화 진행 상황을 확인하고, 끝나면 목록을 새로 읽는다.
  useEffect(() => {
    let alive = true, was = false;
    const tick = async () => {
      try {
        const s = await api.getSync();
        if (!alive) return;
        setSync(s);
        if (was && !s.running) loadRef.current();
        was = s.running;
        if (s.running) setTimeout(tick, 1500);
      } catch { /* 무시 */ }
    };
    tick();
    return () => { alive = false; };
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  const shown = useMemo(() => {
    let list = items;
    if (kind === "mcp" && mcpSub !== "all") list = list.filter((i) => mcpSubOf(i) === mcpSub);
    if (mine) list = list.filter((i) => i.owner === user.email);
    return [...list].sort((a, b) => {
      // Runtime: 승인 완료 → 등록 → 나머지
      if (kind === "mcp" && mcpSub === "runtime") {
        const ra = runtimeCardRank(a), rb = runtimeCardRank(b);
        if (ra !== rb) return ra - rb;
      } else {
        // 그 외: «사용 가능» 을 위에
        const ua = a.usable ? 1 : 0, ub = b.usable ? 1 : 0;
        if (ua !== ub) return ub - ua;
      }
      return (a.name || "").localeCompare(b.name || "", undefined, { sensitivity: "base" });
    });
  }, [items, kind, mcpSub, mine, user.email]);
  const meta = KINDS.find((k) => k.kind === kind)!;
  const mcpMeta = MCP_SUBS.find((s) => s.id === mcpSub)!;
  const blurb = kind === "mcp" ? mcpMeta.blurb : meta.blurb;

  async function onDelete(it: Item) {
    const doRemove = async () => {
      try { await api.remove(it.kind, it.id); setNotice({ ok: true, text: `"${it.name}" 을(를) 삭제했습니다.` }); load(); }
      catch (e: any) { setNotice({ ok: false, text: `삭제 실패: ${e.message}` }); }
    };
    if (it.kind === "mcp" && it.data?.kind === "gateway") {
      setNotice({ ok: true, text: `"${it.name}" target 목록을 불러오는 중…` });
      try {
        const { targets } = await api.listMcpGatewayTargets(it.id);
        setNotice(null);
        setAsk({
          title: `"${it.name}" Gateway를 삭제할까요?`,
          lines: api.gatewayDeleteLines(targets, { registry: !!it.registry_record_id }),
          confirmLabel: "삭제", danger: true, onConfirm: doRemove,
        });
      } catch (e: any) {
        setNotice({ ok: false, text: `target 목록 조회 실패: ${e.message}` });
      }
      return;
    }
    setAsk({
      title: `"${it.name}" 을(를) 삭제할까요?`,
      lines: [
        ...(it.kind === "prompt" && it.source === "portal" ? ["Bedrock Prompt Management의 prompt도 함께 삭제됩니다."] : []),
        ...(it.source === "aws" ? ["AWS에서 가져온 항목이라 포털 목록에서만 지워지며, 다음 동기화 때 다시 나타날 수 있습니다."] : []),
        ...(it.registry_record_id ? ["Agent Registry의 record도 함께 삭제됩니다."] : []),
        "이 작업은 되돌릴 수 없습니다."],
      confirmLabel: "삭제", danger: true, onConfirm: doRemove,
    });
  }

  async function resync() {
    await api.syncNow();
    setSync({ running: true, error: "" });
    const poll = async () => {
      const s = await api.getSync(); setSync(s);
      if (s.running) setTimeout(poll, 1500); else loadRef.current();
    };
    setTimeout(poll, 800);
  }

  return (
    <section aria-labelledby="explore-h">
      <div className="page-head">
        <h1 id="explore-h">레지스트리 탐색</h1>
        <span className={`sync ${sync?.running ? "on" : ""}`} role="status">
          {sync?.running ? "AWS 정보 동기화 중…" : sync?.error ? "동기화 실패" : "동기화됨"}
        </span>
        <button type="button" className="btn ghost" onClick={resync} disabled={sync?.running}>새로고침</button>
      </div>

      <div className="tabs" role="tablist" aria-label="종류">
        {KINDS.map((k) => (
          <button key={k.kind} role="tab" aria-selected={k.kind === kind} className={`tab ${k.kind === kind ? "on" : ""}`}
            onClick={() => { setKind(k.kind); setQ(""); }}>
            <span aria-hidden>{k.icon}</span> {k.label}
          </button>
        ))}
      </div>
      {kind === "mcp" && (
        <div className="tabs sub-tabs" role="tablist" aria-label="MCP 유형">
          {MCP_SUBS.map((s) => (
            <button key={s.id} role="tab" aria-selected={s.id === mcpSub} className={`tab ${s.id === mcpSub ? "on" : ""}`}
              onClick={() => setMcpSub(s.id)}>
              {s.label}
            </button>
          ))}
        </div>
      )}
      <p className="sub">{blurb}</p>

      <div className="toolbar">
        <input className="search" type="search" placeholder={`${kind === "mcp" && mcpSub !== "all" ? mcpMeta.label : meta.label} 검색`} aria-label="검색"
          value={q} onChange={(e) => setQ(e.target.value)} />
        <button type="button" className={`chip ${mine ? "on" : ""}`} aria-pressed={mine} onClick={() => setMine(!mine)}>내가 만든 것</button>
        <div className="seg" role="group" aria-label="보기 방식">
          <button type="button" aria-pressed={view === "list"} className={view === "list" ? "on" : ""} onClick={() => setView("list")}>목록</button>
          <button type="button" aria-pressed={view === "grid"} className={view === "grid" ? "on" : ""} onClick={() => setView("grid")}>카드</button>
        </div>
        {/* Gateway·Runtime 은 AWS 동기화로 들어오고, +등록 은 Custom(endpoint) 만 추가한다. */}
        {(kind !== "mcp" || mcpSub === "all" || mcpSub === "custom") && (
          <button type="button" className="btn" onClick={() => setCreating(true)}>
            {kind === "mcp" ? "+ Custom 등록" : "+ 등록"}
          </button>
        )}
      </div>

      {notice && <p className={`note ${notice.ok ? "ok" : "error"}`} role="status">{notice.text}
        <button type="button" className="link" onClick={() => setNotice(null)}> 닫기</button></p>}
      {err && <p className="note error" role="alert">{err}</p>}
      {loading ? <p className="sub">불러오는 중…</p> : shown.length === 0 ? (
        <div className="empty-box">
          <p>{q || mine || (kind === "mcp" && mcpSub !== "all")
            ? "조건에 맞는 항목이 없습니다."
            : `등록된 ${meta.label}이(가) 없습니다.`}</p>
        </div>
      ) : (
      view === "grid" ? (
        <div className="cards">
          {shown.map((it) => (
            <article className="item" key={it.id}>
              <header>
                <span className={`avatar-l k-${it.kind}`} aria-hidden>{it.name[0]?.toUpperCase()}</span>
                <h3 title={it.name}><button type="button" className="title-link" onClick={() => setOpen(it)}>{it.name}</button></h3>
                <CardMenu name={it.name} canDelete={it.can_edit} onOpen={() => setOpen(it)} onDelete={() => onDelete(it)}
                  onReviewer={isAdmin && it.registry_record_id ? () => setReviewerFor(it) : undefined} />
              </header>
              <p className="by">By {it.owner.split("@")[0]}{it.source === "aws" && it.owner !== "aws" && <span className="badge">AWS</span>}</p>
              <div className="preview">
                <p className="desc">{it.description || <em>설명 없음</em>}</p>
                <p className="mono sm">{subtitle(it)}</p>
              </div>
              <footer>
                <span title="상태가 바뀐 시각">{ago(it.status_at ?? it.updated_at)}</span>
                {it.kind === "mcp" && <ApprovalBadge data={it.data} />}
                {it.registry_status && <span className={`badge st-${it.registry_status}`}>{statusText(it.registry_status, it.usable)}</span>}
              </footer>
            </article>
          ))}
        </div>
        ) : (
        <div className="tablewrap"><table className="list-table">
          <thead><tr><th>이름</th><th>작성자</th><th>설명</th><th>상태 변경</th><th>상태</th><th /></tr></thead>
          <tbody>{shown.map((it) => (
            <tr key={it.id}>
              <td className="nm"><span className={`avatar-l k-${it.kind}`} aria-hidden>{it.name[0]?.toUpperCase()}</span>
                <button type="button" className="title-link" title={it.name} onClick={() => setOpen(it)}>{it.name}</button></td>
              <td className="nw">{it.owner.split("@")[0]}{it.source === "aws" && it.owner !== "aws" && <span className="badge">AWS</span>}</td>
              <td className="ds"><div className="clip2" title={it.description}>{it.description || <em>설명 없음</em>}</div>
                <div className="hint mono sm clip">{subtitle(it)}</div></td>
              <td className="nw">{ago(it.status_at ?? it.updated_at)}</td>
              <td className="nw">
                {it.kind === "mcp" && <ApprovalBadge data={it.data} />}
                {it.registry_status && <span className={`badge st-${it.registry_status}`}>{statusText(it.registry_status, it.usable)}</span>}
              </td>
              <td className="nw"><div className="acts">
                <button type="button" className="link" onClick={() => setOpen(it)}>Open</button>
                {isAdmin && it.registry_record_id && <button type="button" className="link" onClick={() => setReviewerFor(it)}>Add reviewer</button>}
                {it.can_edit && <button type="button" className="link del" onClick={() => onDelete(it)}>Delete</button>}
              </div></td>
            </tr>))}</tbody>
        </table></div>
        )
      )}

      {ask && <ConfirmDialog spec={ask} onClose={() => setAsk(null)} />}
      {reviewerFor && <ReviewerPicker item={reviewerFor} onClose={() => setReviewerFor(null)} />}
      {creating && <CreateModal kind={kind} onClose={() => setCreating(false)} onDone={(r) => {
        setCreating(false);
        if (kind === "mcp") setMcpSub("custom");
        load();
        setNotice(r.registry_error
          ? { ok: false, text: `"${r.name}" 을(를) 저장했지만 Registry 등록은 실패했습니다: ${r.registry_error}. 상세 화면에서 다시 시도할 수 있습니다.` }
          : { ok: true, text: `"${r.name}" 을(를) 등록했습니다${r.kind === "prompt" ? " (Prompt Management 저장 + 버전 게시)" : ""} · Registry ${r.registry_status ?? ""}` });
      }} />}
      {open && <DetailModal item={open} user={user} onClose={() => setOpen(null)}
        onChanged={(it) => { setOpen(it); load(); }} onDeleted={() => { setOpen(null); load(); }} />}
    </section>
  );
}
