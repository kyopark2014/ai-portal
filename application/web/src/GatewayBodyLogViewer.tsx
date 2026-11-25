import { useEffect, useRef, useState } from "react";
import * as api from "./api";
import type { GatewayBodyLogDetail, GatewayBodyLogRow } from "./api";

const ymd = (d: Date) => new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
const daysAgo = (n: number) => { const d = new Date(); d.setDate(d.getDate() - n); return ymd(d); };
const kb = (n: number | null) => (n == null ? "-" : n < 1024 ? `${n} B` : n < 1048576 ? `${(n / 1024).toFixed(1)} KB` : `${(n / 1048576).toFixed(1)} MB`);
const local = (iso: string | null) => {
  if (!iso) return "-";
  const t = new Date(iso);
  if (isNaN(+t)) return iso;
  const p = (n: number) => String(n).padStart(2, "0");
  return `${t.getFullYear()}. ${t.getMonth() + 1}. ${t.getDate()}. ${p(t.getHours())}:${p(t.getMinutes())}:${p(t.getSeconds())}`;
};

/** 관리자 «Gateway 본문 로그»: Athena 비동기 조회 + 행 클릭 시 S3 본문 상세. */
export default function GatewayBodyLogViewer() {
  const [retention, setRetention] = useState(90);
  const [note, setNote] = useState("");
  const [bucket, setBucket] = useState("");
  const [f, setF] = useState({
    start: daysAgo(6), end: ymd(new Date()), user: "", model: "",
    status: "", provider: "", client: "", streaming: "",
  });
  const [phase, setPhase] = useState<"idle" | "running" | "done" | "failed">("idle");
  const [err, setErr] = useState("");
  const [qid, setQid] = useState("");
  const [elapsed, setElapsed] = useState(0);
  const [rows, setRows] = useState<GatewayBodyLogRow[]>([]);
  const [meta, setMeta] = useState<{ truncated: boolean; scanned: number | null }>({ truncated: false, scanned: null });
  const [detail, setDetail] = useState<GatewayBodyLogDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const alive = useRef(0);
  const set = (k: string, v: string) => setF((p) => ({ ...p, [k]: v }));

  useEffect(() => () => { alive.current++; }, []);
  useEffect(() => {
    api.gatewayBodyLogMeta().then((r) => {
      setRetention(r.retention_days); setNote(r.note); setBucket(r.bucket);
    }).catch((e) => setErr(e.message));
  }, []);

  async function run(e: React.FormEvent) {
    e.preventDefault();
    const my = ++alive.current;
    setErr(""); setRows([]); setDetail(null); setPhase("running"); setElapsed(0);
    const t0 = Date.now();
    try {
      const started = await api.gatewayBodyLogStart({ ...f });
      setQid(started.query_id);
      if (started.empty) {
        setRows([]); setMeta({ truncated: false, scanned: 0 }); setPhase("done");
        return;
      }
      for (;;) {
        await new Promise((r) => setTimeout(r, 1500));
        if (alive.current !== my) return;
        setElapsed(Math.round((Date.now() - t0) / 1000));
        const st = await api.gatewayBodyLogStatus(started.query_id);
        if (st.state === "SUCCEEDED") break;
        if (st.state === "FAILED" || st.state === "CANCELLED") throw new Error(st.reason || `조회가 ${st.state} 되었습니다`);
      }
      const r = await api.gatewayBodyLogResults(started.query_id);
      if (alive.current !== my) return;
      setRows(r.rows); setMeta({ truncated: r.truncated, scanned: r.scanned_bytes }); setPhase("done");
    } catch (x: any) {
      if (alive.current !== my) return;
      setErr(x.message); setPhase("failed");
    }
  }

  async function openDetail(r: GatewayBodyLogRow) {
    const dt = r.date || (r.requested_at || "").slice(0, 10);
    if (!r.request_id || !dt) { setErr("상세에 필요한 request_id/date 가 없습니다"); return; }
    setDetailLoading(true); setErr("");
    try {
      const d = await api.gatewayBodyLogDetail(r.request_id, dt, r.s3_path || "");
      setDetail(d);
    } catch (x: any) {
      setErr(x.message);
    } finally {
      setDetailLoading(false);
    }
  }

  const who = (r: GatewayBodyLogRow) => r.user_email || r.sso_subject || r.user_id || "-";
  const byUser = Object.entries(rows.reduce<Record<string, number>>((m, r) => {
    const k = who(r); m[k] = (m[k] ?? 0) + 1; return m;
  }, {})).sort((a, b) => b[1] - a[1]).slice(0, 5);

  return (
    <section className="card" aria-labelledby="gbl-h">
      <h2 id="gbl-h">Gateway 본문 로그</h2>
      <p className="sub">
        AWSome AI Gateway 요청·응답 본문을 Athena 로 조회합니다. 본문은 마스킹되지 않습니다.
        로그는 {retention}일 보관됩니다{bucket ? ` · s3://${bucket}` : ""}.
      </p>
      {note && <p className="note">{note}</p>}
      <form onSubmit={run} className="form">
        <div className="row2">
          <label className="field"><span className="lbl">시작일</span>
            <input type="date" required value={f.start} min={daysAgo(retention)} max={f.end}
              onChange={(e) => set("start", e.target.value)} /></label>
          <label className="field"><span className="lbl">종료일</span>
            <input type="date" required value={f.end} min={f.start} max={ymd(new Date())}
              onChange={(e) => set("end", e.target.value)} /></label>
        </div>
        <div className="row2">
          <label className="field"><span className="lbl">요청자 (선택)</span>
            <input placeholder="이메일 일부" value={f.user} onChange={(e) => set("user", e.target.value)} /></label>
          <label className="field"><span className="lbl">Model (선택)</span>
            <input placeholder="model alias 일부" value={f.model} onChange={(e) => set("model", e.target.value)} /></label>
        </div>
        <div className="row2">
          <label className="field"><span className="lbl">Status</span>
            <select value={f.status} onChange={(e) => set("status", e.target.value)}>
              <option value="">전체</option>
              <option value="success">success</option>
              <option value="error">error</option>
              <option value="partial">partial</option>
            </select></label>
          <label className="field"><span className="lbl">Streaming</span>
            <select value={f.streaming} onChange={(e) => set("streaming", e.target.value)}>
              <option value="">전체</option>
              <option value="true">streaming</option>
              <option value="false">non-streaming</option>
            </select></label>
        </div>
        <div className="row2">
          <label className="field"><span className="lbl">Provider (선택)</span>
            <input placeholder="BEDROCK 등" value={f.provider} onChange={(e) => set("provider", e.target.value)} /></label>
          <label className="field"><span className="lbl">Client (선택)</span>
            <input placeholder="other, codex…" value={f.client} onChange={(e) => set("client", e.target.value)} /></label>
        </div>
        <div className="actions">
          <button className="btn" disabled={phase === "running"}>
            {phase === "running" ? `조회 중… ${elapsed}초` : "조회"}
          </button>
        </div>
      </form>

      {err && <p className="note error" role="alert">{err}</p>}
      {detailLoading && <p className="hint">본문 불러오는 중…</p>}

      {phase === "done" && (
        <div className="lv-results">
          <div className="page-head">
            <h3 style={{ flex: 1, margin: 0 }}>결과 {rows.length}건{meta.truncated ? "+" : ""}</h3>
            {qid && !qid.startsWith("00000000") && (<>
              <a className="btn ghost" href={api.gatewayBodyLogDownloadUrl(qid, "csv")}>CSV 다운로드</a>
              <a className="btn ghost" href={api.gatewayBodyLogDownloadUrl(qid, "json")}>JSON 다운로드</a>
            </>)}
          </div>
          <p className="hint">
            요청자 상위: {byUser.map(([u, n]) => `${u} (${n})`).join(", ") || "-"} · 스캔 {kb(meta.scanned)}
            {meta.truncated ? " · 화면에는 최근 500건만 표시합니다." : ""}
          </p>
          <div className="tablewrap"><table className="lv-table">
            <thead><tr>
              <th>시간</th><th>요청자</th><th>Prompt</th><th>Model</th><th>Status</th><th>Stream</th><th>Provider</th><th>Client</th>
            </tr></thead>
            <tbody>
              {rows.length === 0 && (
                <tr><td colSpan={8} className="empty">
                  조건에 맞는 로그가 없습니다. Firehose 버퍼(~1분) 때문에 방금 호출은 잠시 뒤에 보입니다.
                </td></tr>
              )}
              {rows.map((r) => (
                <tr key={r.request_id} onClick={() => openDetail(r)} style={{ cursor: "pointer" }}
                  title="클릭하면 요청·응답 본문을 봅니다">
                  <td className="lv-time">{local(r.requested_at)}</td>
                  <td>{who(r)}</td>
                  <td style={{ maxWidth: 360, whiteSpace: "pre-wrap", wordBreak: "break-word",
                    display: "-webkit-box", WebkitLineClamp: 2, WebkitBoxOrient: "vertical", overflow: "hidden" }}>
                    {r.prompt_preview || <span className="hint">-</span>}
                  </td>
                  <td>{r.model_alias || "-"}</td>
                  <td className="lv-result">
                    {r.status === "success" ? <span className="badge st-APPROVED">success</span>
                      : r.status === "error" ? <span className="badge st-REJECTED">error</span>
                      : r.status === "partial" ? <span className="badge">partial</span>
                      : (r.status || "-")}
                  </td>
                  <td>{r.is_streaming ? "yes" : "no"}</td>
                  <td>{r.provider || "-"}</td>
                  <td>{r.client || "-"}</td>
                </tr>
              ))}
            </tbody>
          </table></div>
        </div>
      )}

      {detail && (
        <div className="card" style={{ marginTop: "1rem" }} role="dialog" aria-label="본문 상세">
          <div className="page-head">
            <h3 style={{ flex: 1, margin: 0 }}>본문 상세 · {detail.request_id}</h3>
            <button type="button" className="btn ghost" onClick={() => setDetail(null)}>닫기</button>
          </div>
          <p className="hint">
            {detail.user_email || detail.sso_subject || "-"} · {detail.model_alias} · {detail.status}
            {detail.is_streaming ? " · streaming" : ""} · {local(detail.requested_at)}
          </p>
          {detail.prompt_preview && <p><strong>Prompt</strong> {detail.prompt_preview}</p>}
          <h4>request_body</h4>
          <pre style={{ whiteSpace: "pre-wrap", maxHeight: 320, overflow: "auto" }}>
            {JSON.stringify(detail.request_body, null, 2)}
          </pre>
          <h4>response_body</h4>
          <pre style={{ whiteSpace: "pre-wrap", maxHeight: 320, overflow: "auto" }}>
            {JSON.stringify(detail.response_body, null, 2)}
          </pre>
          {detail.error != null && (<>
            <h4>error</h4>
            <pre style={{ whiteSpace: "pre-wrap" }}>{JSON.stringify(detail.error, null, 2)}</pre>
          </>)}
        </div>
      )}
    </section>
  );
}
