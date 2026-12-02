import { useEffect, useMemo, useState } from "react";
import * as api from "./api";
import { DetailModal } from "./Modals";

/** "에이전트 생성" 탭: 이름 → 모델·프롬프트 → Gateway → MCP → Skill → 인증 → 생성. */
const NAME_RE = /^[A-Za-z][A-Za-z0-9_]{0,39}$/;
const STEPS = ["이름", "모델·프롬프트", "Gateway", "MCP", "Skill", "인증"] as const;

function isGateway(i: api.Item): boolean {
  return i.data?.kind === "gateway";
}

/** Gateway: JWT → IAM. MCP: JWT → IAM. 이름은 알파벳순. */
function mcpSortKey(i: api.Item): [number, string] {
  const d = i.data || {};
  const jwt = d.kind === "gateway" ? d.authorizer === "CUSTOM_JWT" : d.auth === "JWT";
  const group = d.kind === "gateway" ? (jwt ? 0 : 1) : (jwt ? 2 : 3);
  return [group, (i.name || "").toLowerCase()];
}

function McpPick({ items, sel, toggle, empty }: {
  items: api.Item[]; sel: number[]; toggle: (id: number) => void; empty: string;
}) {
  if (items.length === 0) return <p className="hint">{empty}</p>;
  const ordered = [...items].sort((a, b) => {
    const [ga, na] = mcpSortKey(a), [gb, nb] = mcpSortKey(b);
    return ga !== gb ? ga - gb : na.localeCompare(nb);
  });
  return (
    <ul className="pick" style={{ listStyle: "none", padding: 0, margin: 0, display: "grid", gap: ".4rem" }}>
      {ordered.map((i) => {
        const d = i.data || {};
        const targets = Array.isArray(d.targets) ? (d.targets as string[]) : [];
        const isJwtGw = d.kind === "gateway" && d.authorizer === "CUSTOM_JWT";
        return (
          <li key={i.id}>
            <label style={{ display: "flex", gap: ".6rem", alignItems: "flex-start", cursor: "pointer" }}>
              <input type="checkbox" checked={sel.includes(i.id)} onChange={() => toggle(i.id)} />
              <span>
                <b>{i.name}</b>{" "}
                <span className="hint">
                  {d.kind === "gateway" ? `Gateway · ${d.authorizer || ""}` : d.kind === "runtime" ? `Runtime · ${d.auth || "IAM"}` : "Custom"}
                </span>
                {targets.length > 0 && (
                  <span className="mcp-targets">
                    <span className="mcp-targets-lbl">연결 MCP</span>
                    {targets.map((t) => (
                      <span key={t} className={`badge mcp-target${isJwtGw ? " mcp-target-jwt" : ""}`}>{t}</span>
                    ))}
                  </span>
                )}
                {i.description && <span className="hint" style={{ display: "block" }}>{i.description.slice(0, 120)}</span>}
              </span>
            </label>
          </li>
        );
      })}
    </ul>
  );
}

function Pick({ items, sel, toggle, empty, sub }: {
  items: api.Item[]; sel: number[]; toggle: (id: number) => void; empty: string; sub: (i: api.Item) => string;
}) {
  if (items.length === 0) return <p className="hint">{empty}</p>;
  return (
    <ul className="pick" style={{ listStyle: "none", padding: 0, margin: 0, display: "grid", gap: ".4rem" }}>
      {items.map((i) => (
        <li key={i.id}><label style={{ display: "flex", gap: ".6rem", alignItems: "flex-start", cursor: "pointer" }}>
          <input type="checkbox" checked={sel.includes(i.id)} onChange={() => toggle(i.id)} />
          <span><b>{i.name}</b> <span className="hint">{sub(i)}</span>
            {i.description && <span className="hint" style={{ display: "block" }}>{i.description.slice(0, 120)}</span>}</span>
        </label></li>
      ))}
    </ul>
  );
}

function needsJwt(items: api.Item[], ids: number[]) {
  return ids.some((id) => {
    const d = items.find((x) => x.id === id)?.data || {};
    return (d.kind === "gateway" && d.authorizer === "CUSTOM_JWT")
      || (d.kind === "runtime" && d.approval_required && d.approval_gateway_id);
  });
}

export default function AgentCreate({ user }: { user: api.User }) {
  const [step, setStep] = useState(0);
  const [name, setName] = useState("");
  const [models, setModels] = useState<api.GwModel[]>([]);
  const [model, setModel] = useState("");
  const [mode, setMode] = useState<"text" | "registry">("registry");
  const [text, setText] = useState("");
  const [promptId, setPromptId] = useState<number | null>(null);
  const [prompts, setPrompts] = useState<api.Item[]>([]);
  const [mcps, setMcps] = useState<api.Item[]>([]);
  const [skills, setSkills] = useState<api.Item[]>([]);
  const [gwSel, setGwSel] = useState<number[]>([]);
  const [mcpSel, setMcpSel] = useState<number[]>([]);
  const [skillSel, setSkillSel] = useState<number[]>([]);
  const [authKind, setAuthKind] = useState<"IAM" | "JWT">("IAM");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");
  const [loadErr, setLoadErr] = useState("");
  const [created, setCreated] = useState<api.Item | null>(null);

  const gateways = useMemo(() => mcps.filter(isGateway), [mcps]);
  const plainMcps = useMemo(() => mcps.filter((i) => !isGateway(i)), [mcps]);
  const allMcpIds = useMemo(() => [...gwSel, ...mcpSel], [gwSel, mcpSel]);
  const jwtForced = useMemo(() => needsJwt(mcps, allMcpIds), [mcps, allMcpIds]);
  useEffect(() => { if (jwtForced) setAuthKind("JWT"); }, [jwtForced]);

  useEffect(() => {
    api.getAgentModels().then((r) => {
      const ok = r.models.filter((m) => m.usable);
      setModels(ok); setModel((cur) => cur || (ok.find((m) => m.id.endsWith("claude-sonnet-5-5")) ?? ok[0])?.id || "");
    }).catch((e) => setLoadErr(`모델 목록: ${e.message}`));
    api.listItems("prompt").then((l) => { setPrompts(l); if (l.length === 0) setMode("text"); })
      .catch(() => setMode("text"));
    api.getAgentMcps().then(setMcps).catch(() => {});
    api.listItems("skill").then((l) => setSkills(l.filter((i) => i.usable || i.registry_status === "APPROVED"))).catch(() => {});
  }, [user.email]);

  const toggle = (set: (f: (p: number[]) => number[]) => void) => (id: number) =>
    set((p) => (p.includes(id) ? p.filter((x) => x !== id) : [...p, id]));
  const nameOk = NAME_RE.test(name);
  const promptOk = mode === "text" ? true : promptId !== null;
  const canNext = step === 0 ? nameOk : step === 1 ? !!model && promptOk : true;

  async function submit() {
    setBusy(true); setErr("");
    try {
      setCreated(await api.createAgent({
        name, model, system_prompt: mode === "text" ? text : "", prompt_id: mode === "registry" ? promptId : null,
        mcp_ids: allMcpIds, skill_ids: skillSel, auth: jwtForced ? "JWT" : authKind,
      }));
    } catch (e: any) { setErr(e.message); }
    setBusy(false);
  }
  function reset() {
    setStep(0); setName(""); setText(""); setPromptId(null); setMode("registry");
    setGwSel([]); setMcpSel([]); setSkillSel([]);
    setAuthKind("IAM"); setErr(""); setCreated(null);
  }

  return (
    <section className="card">
      <h2>에이전트 생성</h2>
      <ol className="steps" style={{ listStyle: "none", padding: 0, display: "flex", gap: ".5rem", flexWrap: "wrap" }} aria-label="진행 단계">
        {STEPS.map((s, i) => (
          <li key={s} aria-current={i === step ? "step" : undefined}
              className={i === step ? "badge" : "hint"} style={{ opacity: i <= step ? 1 : .6 }}>{i + 1}. {s}</li>
        ))}
      </ol>
      {loadErr && <p className="note error" role="alert">{loadErr}</p>}

      {step === 0 && (
        <label className="field"><span className="lbl">에이전트 이름</span>
          <span className="hint">영문으로 시작하고 a-z, A-Z, 0-9, _ (underscore) 만 사용할 수 있습니다 (최대 40자)</span>
          <input value={name} maxLength={40} autoFocus onChange={(e) => setName(e.target.value)} placeholder="my_agent" />
          {name && !nameOk && <span className="hint" role="alert">사용할 수 없는 이름입니다. a-z, A-Z, 0-9, _ 만, 첫 글자는 영문.</span>}
        </label>
      )}

      {step === 1 && (<>
        <label className="field"><span className="lbl">모델 <span className="hint">Amazon Bedrock</span></span>
          <select value={model} onChange={(e) => setModel(e.target.value)}>
            {models.length === 0 && <option value="">모델 목록 없음</option>}
            {models.map((m) => <option key={m.id} value={m.id}>{m.id}</option>)}
          </select></label>
        <div className="field"><span className="lbl">시스템 프롬프트</span>
          <div style={{ display: "flex", gap: "1rem" }}>
            <label><input type="radio" checked={mode === "text"} onChange={() => setMode("text")} /> 직접 입력</label>
            <label><input type="radio" checked={mode === "registry"} onChange={() => setMode("registry")} /> 레지스트리의 프롬프트</label>
          </div>
          {mode === "text"
            ? <textarea rows={6} maxLength={20000} value={text} onChange={(e) => setText(e.target.value)} placeholder="에이전트의 역할과 지침 (비워도 됩니다)" />
            : prompts.length === 0 ? <p className="hint">선택할 수 있는 프롬프트가 없습니다.</p>
            : <select value={promptId ?? ""} onChange={(e) => setPromptId(e.target.value ? Number(e.target.value) : null)}>
                <option value="">프롬프트를 선택하세요</option>
                {prompts.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}
              </select>}
        </div>
      </>)}

      {step === 2 && (<>
        <p className="sub">AgentCore Gateway 를 선택합니다 (선택 사항). 승인 필요 runtime 은 Gateway target 이므로 해당 Gateway(예: gw-ai-portal)를 고르세요.</p>
        <McpPick items={gateways} sel={gwSel} toggle={toggle(setGwSel)} empty="사용 가능한 Gateway 가 없습니다." />
      </>)}

      {step === 3 && (<>
        <p className="sub">Runtime·Custom MCP 를 선택합니다 (선택 사항). Gateway 에 이미 붙은 target 은 앞 단계에서 Gateway 로 고르세요.</p>
        <McpPick items={plainMcps} sel={mcpSel} toggle={toggle(setMcpSel)} empty="사용 가능한 Runtime·Custom MCP 가 없습니다." />
      </>)}

      {step === 4 && (<>
        <p className="sub">레지스트리의 Skill 을 하나 이상 선택합니다 (선택 사항).</p>
        <Pick items={skills} sel={skillSel} toggle={toggle(setSkillSel)} empty="선택할 수 있는 Skill 이 없습니다."
              sub={(i) => (i.data.source_type ?? "").toUpperCase()} />
      </>)}

      {step === 5 && (<>
        <div className="field" style={{ marginBottom: "1.25rem" }}><span className="lbl" style={{ marginBottom: ".4rem" }}>인증</span>
          {jwtForced ? (
            <p className="hint">JWT Gateway 가 선택되어 인증은 JWT 로 고정됩니다.</p>
          ) : (
            <>
              <label style={{ display: "block", marginBottom: ".6rem" }}><input type="radio" checked={authKind === "IAM"} onChange={() => setAuthKind("IAM")} /> IAM <span className="hint">AWS 자격 증명(SigV4)으로 호출</span></label>
              <label style={{ display: "block" }}><input type="radio" checked={authKind === "JWT"} onChange={() => setAuthKind("JWT")} /> JWT Tokens <span className="hint">Cognito 가 발급한 토큰으로 호출</span></label>
            </>
          )}
          {jwtForced && <label style={{ display: "block" }}><input type="radio" checked readOnly /> JWT Tokens <span className="hint">Cognito 가 발급한 토큰으로 호출</span></label>}
        </div>
        <h3 style={{ margin: "0 0 .6rem", paddingTop: "1rem", borderTop: "1px solid var(--line)", fontSize: ".9rem" }}>생성할 에이전트</h3>
        <dl className="kv">
          <div><dt>이름</dt><dd className="mono">{name}</dd></div><div><dt>모델</dt><dd className="mono">{model}</dd></div>
          <div><dt>프롬프트</dt><dd>{mode === "registry" ? prompts.find((p) => p.id === promptId)?.name : text.trim() ? `직접 입력 (${text.trim().length}자)` : "없음"}</dd></div>
          <div><dt>Gateway</dt><dd>{gateways.filter((m) => gwSel.includes(m.id)).map((m) => m.name).join(", ") || "없음"}</dd></div>
          <div><dt>MCP</dt><dd>{plainMcps.filter((m) => mcpSel.includes(m.id)).map((m) => m.name).join(", ") || "없음"}</dd></div>
          <div><dt>Skill</dt><dd>{skills.filter((m) => skillSel.includes(m.id)).map((m) => m.name).join(", ") || "없음"}</dd></div>
          <div><dt>인증</dt><dd>{jwtForced ? "JWT" : authKind}</dd></div>
        </dl>
      </>)}

      {err && <p className="note error" role="alert">{err}</p>}
      <div className="actions" style={{ marginTop: "1rem" }}>
        {step > 0 && <button type="button" className="btn ghost" disabled={busy} onClick={() => setStep((s) => s - 1)}>이전</button>}
        {step < STEPS.length - 1
          ? <button type="button" className="btn" disabled={!canNext || busy} onClick={() => setStep((s) => s + 1)}>다음</button>
          : <button type="button" className="btn" disabled={busy} onClick={submit}>{busy ? "생성 중…" : "생성"}</button>}
      </div>
      {created && <DetailModal item={created} user={user} onClose={reset} onChanged={setCreated} onDeleted={reset} />}
    </section>
  );
}
