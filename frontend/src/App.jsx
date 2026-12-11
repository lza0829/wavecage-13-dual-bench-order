import React, { useCallback, useEffect, useMemo, useState } from "react";

async function api(path, opts) {
  const r = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  if (!r.ok) {
    const t = await r.text();
    throw new Error(t || r.statusText);
  }
  return r.json();
}

function fmt(v, digits = 4) {
  if (v === null || v === undefined || v === "") return "—";
  const n = Number(v);
  if (!Number.isFinite(n)) return String(v);
  if (n !== 0 && (Math.abs(n) >= 1e4 || Math.abs(n) < 1e-3)) return n.toExponential(3);
  return n.toFixed(digits);
}

function Lamp({ ok, label, testid }) {
  const cls = ok == null ? "lamp" : ok ? "lamp ok" : "lamp bad";
  const text = ok == null ? "未跑" : ok ? "过" : "红";
  return (
    <span className={cls} data-testid={testid || "lamp"}>
      <i />
      {label ? `${label}·${text}` : text}
    </span>
  );
}

function Meter({ title, value, ok, ratio, gateKey, testid }) {
  const cls = ["meter", ok == null ? "idle" : ok ? "ok" : "bad"].join(" ");
  const width = Math.max(0, Math.min(100, (ratio ?? (ok ? 1 : 0.15)) * 100));
  return (
    <div className={cls} data-gate={gateKey || title} data-testid={testid || `meter-${title}`}>
      <div className="lab-row">
        <span>{title}</span>
        <Lamp ok={ok} />
      </div>
      <div className="val">{value ?? "—"}</div>
      <div className="bar">
        <i style={{ width: `${width}%` }} />
      </div>
    </div>
  );
}

function wavePath(values) {
  if (!values?.length) return "";
  let max = 1e-9;
  for (const v of values) max = Math.max(max, Math.abs(Number(v) || 0));
  const w = 640;
  const h = 140;
  const mid = h / 2;
  return values
    .map((v, i) => {
      const x = (i / Math.max(1, values.length - 1)) * w;
      const y = mid - ((Number(v) || 0) / max) * (h * 0.42);
      return `${i === 0 ? "M" : "L"}${x.toFixed(1)},${y.toFixed(1)}`;
    })
    .join(" ");
}

const SURFACE_KEYS = ["弦床轮廓", "闸列灯态", "摘要文本", "演练核对", "班次统计"];

export default function App() {
  const [snap, setSnap] = useState(null);
  const [status, setStatus] = useState(null);
  const [caseId, setCaseId] = useState("sine_safe");
  const [drillId, setDrillId] = useState("drill_stable");
  const [pathMode, setPathMode] = useState("甲");
  const [sideDrill, setSideDrill] = useState(false);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");
  const [drillResult, setDrillResult] = useState(null);
  const [exportOverride, setExportOverride] = useState(null);

  const catalogCases = snap?.目录工况 || [];
  const catalogDrills = snap?.目录演练 || [];
  const roundsMap = snap?.各工况最新轮次 || {};
  const drillLedger = snap?.演练记录 || [];
  const counters = snap?.班次 || null;

  const viewRound = roundsMap[caseId] || null;
  const solve = viewRound?.求解 || null;
  const asan = viewRound?.安检 || null;
  const gates = viewRound?.门闩 || null;
  const align = viewRound?.对齐 || null;

  // 弦床优先用完整位移表（与轮廓指纹同源），缺失时回退抽样。
  const contourValues = useMemo(() => {
    const full = solve?.位移全表;
    if (Array.isArray(full) && full.length) return full;
    return (solve?.位移抽样 || []).map((s) => s.位移);
  }, [solve]);
  const path = useMemo(() => wavePath(contourValues), [contourValues]);
  const sampleStrip = (solve?.位移抽样 || []).slice(0, 12);

  const currentCase = useMemo(
    () => catalogCases.find((c) => c.编号 === caseId),
    [catalogCases, caseId],
  );

  const summaryText = useMemo(() => {
    if (exportOverride && exportOverride.caseId === caseId) return exportOverride.text || "";
    return viewRound?.摘要?.文本 || "";
  }, [exportOverride, caseId, viewRound]);

  const refresh = useCallback(async () => {
    const [rd, st] = await Promise.all([api("/api/rounds"), api("/api/status")]);
    setSnap(rd);
    setStatus(st);
  }, []);

  useEffect(() => {
    refresh().catch((e) => setErr(String(e.message || e)));
  }, [refresh]);

  const runAction = async (kind) => {
    setBusy(true);
    setErr("");
    try {
      if (kind === "solve") {
        await api("/api/solve", {
          method: "POST",
          body: JSON.stringify({ 编号: caseId, 路径: pathMode }),
        });
      } else if (kind === "asan") {
        await api("/api/asan", {
          method: "POST",
          body: JSON.stringify({ 编号: caseId, 路径: pathMode }),
        });
      } else if (kind === "drill") {
        const r = await api("/api/drill", {
          method: "POST",
          body: JSON.stringify({ 编号: drillId, 路径: pathMode, 旁侧: sideDrill }),
        });
        setDrillResult(r);
        // 演练绑定工况可能与左轨当前选择不同：把工作台切到演练所属工况，
        // 使弦床/闸列/摘要立即显示该演练所开的同一轮。
        const bound = r?.演练记录?.工况编号 || r?.演练?.工况;
        if (bound) setCaseId(bound);
      }
      setExportOverride(null);
      await refresh();
    } catch (e) {
      setErr(String(e.message || e));
    } finally {
      setBusy(false);
    }
  };

  const writeSummary = async () => {
    setBusy(true);
    setErr("");
    try {
      const ex = await api(`/api/export?case=${encodeURIComponent(caseId)}`);
      setExportOverride({ caseId, text: ex.文本 || "", roundId: ex.轮次号 });
      await refresh();
    } catch (e) {
      setErr(String(e.message || e));
    } finally {
      setBusy(false);
    }
  };

  const selectCase = (id) => {
    setCaseId(id);
    setExportOverride(null);
  };

  const cflRatio = solve?.稳定比 != null ? Math.min(1, Number(solve.稳定比) / 1.2) : 0;
  const driftRatio =
    solve?.能量漂移 != null ? Math.min(1, 1 - Math.min(1, Number(solve.能量漂移) * 8)) : 0;
  const errRatio =
    solve?.最大对照误差 != null
      ? Math.min(1, 1 - Math.min(1, Number(solve.最大对照误差) * 40))
      : 0;

  const pathTag = viewRound?.路径标记 || "";
  const surfaceMap = align?.五处 || {};
  const ledgerNewestFirst = useMemo(() => [...drillLedger].reverse(), [drillLedger]);

  return (
    <div className="lab" data-testid="wavecage-lab">
      <aside className="rail">
        <div className="rail-brand">
          <strong>弦笼</strong>
          <em>波动求解实验台 · 轮次同轮对齐</em>
        </div>

        <h3>弦册</h3>
        <ul className="case-list" data-testid="case-list">
          {catalogCases.map((c) => {
            const cr = roundsMap[c.编号];
            const ready = cr?.门闩?.四项齐 && cr?.对齐?.对齐;
            return (
              <li key={c.编号}>
                <button
                  type="button"
                  className={caseId === c.编号 ? "on" : ""}
                  onClick={() => selectCase(c.编号)}
                  data-testid="case-button"
                  data-case-id={c.编号}
                  data-round-id={cr?.轮次号 || ""}
                >
                  <span className="t">
                    {c.标题}
                    {cr ? (
                      <span
                        className={`case-round-dot ${ready ? "ok" : "wait"}`}
                        title={`最新轮 ${cr.轮次号}｜四闸齐=${!!cr.门闩?.四项齐}｜对齐=${!!cr.对齐?.对齐}`}
                      />
                    ) : null}
                  </span>
                  <span className="s">
                    {c.边界} · {c.说明}
                    {cr ? ` · ${cr.轮次号}` : " · 尚无轮次"}
                  </span>
                </button>
              </li>
            );
          })}
        </ul>

        <div className="path-switch" data-testid="path-switch">
          <span className="path-switch-label">本次操作路径标记</span>
          <div className="path-seg">
            <button
              type="button"
              className={pathMode === "甲" ? "on" : ""}
              onClick={() => setPathMode("甲")}
              data-path="甲"
            >
              甲 · 正序
            </button>
            <button
              type="button"
              className={pathMode === "乙" ? "on" : ""}
              onClick={() => setPathMode("乙")}
              data-path="乙"
            >
              乙 · 倒序
            </button>
          </div>
        </div>

        <div className="rail-actions">
          <button
            type="button"
            className="primary"
            disabled={busy}
            onClick={() => runAction("solve")}
            data-testid="solve-btn"
          >
            推进求解
          </button>
          <button
            type="button"
            className="ghost"
            disabled={busy}
            onClick={() => runAction("asan")}
            data-testid="asan-btn"
          >
            净化安检
          </button>
          <button
            type="button"
            className="ghost"
            disabled={busy}
            onClick={() => refresh().catch((e) => setErr(String(e.message || e)))}
            data-testid="refresh-btn"
          >
            重读台账
          </button>
        </div>

        <div
          className="rail-meta"
          data-testid="counters"
          data-solve={counters?.求解次数 ?? status?.求解次数 ?? 0}
          data-asan={counters?.安检次数 ?? status?.安检次数 ?? 0}
          data-drill={counters?.演练次数 ?? status?.演练次数 ?? 0}
        >
          求解 {counters?.求解次数 ?? status?.求解次数 ?? 0} · 安检{" "}
          {counters?.安检次数 ?? status?.安检次数 ?? 0} · 演练{" "}
          {counters?.演练次数 ?? status?.演练次数 ?? 0}
          <br />
          轮次总数 {snap?.轮次总数 ?? 0} · 演练记录 {drillLedger.length}
          <br />
          普通二进制 {status?.普通二进制就绪 ? "就绪" : "缺"} · 净化二进制{" "}
          {status?.净化二进制就绪 ? "就绪" : "缺"}
        </div>
      </aside>

      <main className="bench">
        <div className="bench-head">
          <div>
            <h2 data-testid="bench-title">{currentCase?.标题 || "未选工况"}</h2>
            <p>{currentCase?.说明 || "从左侧弦册点选一条弦。"}</p>
          </div>
          <div className="bench-actions">
            <button
              type="button"
              className="ghost"
              disabled={busy}
              onClick={writeSummary}
              data-testid="export-btn"
            >
              写出弦况摘要
            </button>
          </div>
        </div>

        {viewRound ? (
          <div
            className="round-strip"
            data-testid="round-strip"
            data-round-id={viewRound.轮次号}
            data-case-id={viewRound.工况编号}
          >
            <span className="round-badge" data-testid="round-badge" data-round-id={viewRound.轮次号}>
              {viewRound.轮次号}
              <em>第 {viewRound.轮次序号} 轮</em>
            </span>
            <span className={`path-tag ${pathTag === "旁侧" ? "side" : pathTag ? "main" : "none"}`} data-testid="round-path-tag">
              {pathTag ? `路径${pathTag}` : "未标路径"}
            </span>
            <span className="round-source">{viewRound.来源说明}</span>
            <span className="round-time">{viewRound.更新时刻}</span>
            <span
              className={`chip ${viewRound.门闩?.四项齐 ? "ok" : "bad"}`}
              data-testid="four-gates-chip"
              data-ok={String(!!viewRound.门闩?.四项齐)}
            >
              四闸同轮齐·{viewRound.门闩?.四项齐 ? "是" : "否"}
            </span>
            <span
              className={`chip ${align?.对齐 ? "ok" : "bad"}`}
              data-testid="alignment-chip"
              data-ok={String(!!align?.对齐)}
            >
              五处对齐·{align?.对齐 ? "一致" : "分歧"}
            </span>
          </div>
        ) : (
          <div className="round-strip empty" data-testid="round-strip-empty">
            该工况尚无轮次记录。点「推进求解」开出本轮；只读旧摘要不会产生新轮次，也不会计数。
          </div>
        )}

        {err ? <div className="err" data-testid="error-banner">{err}</div> : null}

        <div className="string-stage" data-testid="string-stage" data-round-id={viewRound?.轮次号 || ""}>
          <div className="cap">
            <span>弦床 · 位移轮廓</span>
            <span data-testid="contour-meta">
              {solve
                ? `格点 ${solve.格点数 ?? contourValues.length} · 完整轮廓 ${contourValues.length} 点 · 指纹 ${
                    align?.五处?.弦床轮廓?.详情?.指纹 || viewRound?.摘要?.指纹 || ""
                  }`
                : "尚未推进"}
            </span>
          </div>
          <svg className="wave-svg" viewBox="0 0 640 140" preserveAspectRatio="none" data-testid="wave-svg">
            <line className="axis" x1="0" y1="70" x2="640" y2="70" />
            {path ? <path d={path} data-testid="wave-path" /> : null}
          </svg>
        </div>

        {sampleStrip.length ? (
          <div className="sample-strip" data-testid="sample-strip">
            {sampleStrip.map((s) => (
              <div key={s.序号}>
                #{s.序号}
                <b>{Number(s.位移).toFixed(4)}</b>
              </div>
            ))}
          </div>
        ) : (
          <div className="note">弦床空闲。选定工况后点「推进求解」，轮廓与抽样会落在这里。</div>
        )}

        <div className="note" data-testid="solve-note">
          {solve?.摘要 || status?.说明 || ""}
          {align?.问题?.length ? (
            <span className="align-problems"> 对齐分歧：{align.问题.join("；")}</span>
          ) : null}
        </div>

        <ul className="surface-list" data-testid="surface-list">
          {SURFACE_KEYS.map((k) => {
            const st = surfaceMap[k]?.状态 || "缺";
            return (
              <li key={k} className={`surface-item ${st === "齐" ? "ok" : "bad"}`} data-testid={`surface-${k}`} data-state={st}>
                <i />
                <span>{k}</span>
                <b>{st}</b>
              </li>
            );
          })}
        </ul>
      </main>

      <aside className="gates" data-testid="gates-panel" data-round-id={viewRound?.轮次号 || ""}>
        <h3>闸列</h3>
        <div className="gates-round" data-testid="gates-round">
          绑定轮次：{viewRound?.轮次号 || "—"}
          {viewRound ? `（${viewRound.工况编号}）` : ""}
        </div>
        <Meter
          gateKey="稳定比"
          title="稳定比"
          value={gates?.稳定比?.实际 != null ? fmt(gates.稳定比.实际, 4) : solve?.稳定比 != null ? fmt(solve.稳定比, 4) : null}
          ok={solve ? !!gates?.稳定比?.通过 : null}
          ratio={solve ? (gates?.稳定比?.通过 ? 0.85 : cflRatio) : 0}
        />
        <Meter
          gateKey="能量漂移"
          title="能量漂移"
          value={gates?.能量漂移?.实际 != null ? fmt(gates.能量漂移.实际, 5) : solve?.能量漂移 != null ? fmt(solve.能量漂移, 5) : null}
          ok={solve ? !!gates?.能量漂移?.通过 : null}
          ratio={solve ? (gates?.能量漂移?.通过 ? Math.max(0.35, driftRatio) : 0.2) : 0}
        />
        <Meter
          gateKey="对照误差"
          title="对照误差"
          value={gates?.对照误差?.实际 != null ? fmt(gates.对照误差.实际, 6) : solve?.最大对照误差 != null ? fmt(solve.最大对照误差, 6) : null}
          ok={solve ? !!gates?.对照误差?.通过 : null}
          ratio={solve ? (gates?.对照误差?.通过 ? Math.max(0.4, errRatio) : 0.18) : 0}
        />
        <Meter
          gateKey="内存安检"
          title="内存安检"
          value={gates?.内存安检?.实际 || null}
          ok={viewRound?.安检 ? !!viewRound.安检.安检净 : null}
          ratio={viewRound?.安检 ? (viewRound.安检.安检净 ? 1 : 0.25) : 0}
        />
        <Meter
          gateKey="求解耗时"
          title="求解耗时"
          value={gates?.求解耗时?.实际毫秒 != null ? `${gates.求解耗时.实际毫秒} ms` : null}
          ok={viewRound ? !!gates?.求解耗时?.通过 : null}
          ratio={viewRound ? 0.7 : 0}
        />
        <Meter
          gateKey="安检耗时"
          title="安检耗时"
          value={gates?.安检耗时?.实际毫秒 != null ? `${gates.安检耗时.实际毫秒} ms` : "未跑"}
          ok={viewRound?.安检 ? !!gates?.安检耗时?.通过 : null}
          ratio={viewRound?.安检 ? 0.8 : 0}
        />
        <div className="note gates-note">
          {asan?.安检说明 || "本轮尚未跑净化安检；内存闸如实记「未跑」，不借用其他轮次的安检值。"}
        </div>
      </aside>

      <footer className="foot">
        <section className="drill-section">
          <h3>演练条 · 台账记录 {drillLedger.length}</h3>
          <div className="drill-row">
            <select
              value={drillId}
              onChange={(e) => setDrillId(e.target.value)}
              data-testid="drill-select"
            >
              {catalogDrills.map((d) => (
                <option key={d.编号} value={d.编号}>
                  {d.标题}（{d.工况}）
                </option>
              ))}
            </select>
            <label className="side-check" data-testid="side-check-label">
              <input
                type="checkbox"
                checked={sideDrill}
                onChange={(e) => setSideDrill(e.target.checked)}
                data-testid="side-check"
              />
              旁侧干扰（不计入路径口径）
            </label>
            <div className="foot-actions">
              <button
                type="button"
                className="primary"
                disabled={busy}
                onClick={() => runAction("drill")}
                data-testid="drill-btn"
              >
                跑演练
              </button>
            </div>
          </div>
          <p className="note drill-desc" style={{ margin: 0 }}>
            {(catalogDrills.find((d) => d.编号 === drillId)?.说明) || ""}
            {"　"}当前路径标记：{pathMode}
            {sideDrill ? "；本次以「旁侧」入账，不混入甲乙路径统计" : ""}
          </p>
          {drillResult ? (
            <div className="last-drill" data-testid="last-drill-result" data-record-id={drillResult.演练记录?.记录id || ""}>
              <p className="note" style={{ marginTop: "0.5rem" }}>
                最近执行：「{drillResult.演练?.标题}」
                <span className={drillResult.演练通过 ? "ok-text" : "bad-text"}>
                  {drillResult.演练通过 ? " 通过" : " 未过"}
                </span>
                ｜记录 {drillResult.演练记录?.记录id}｜轮次 {drillResult.演练记录?.round_id}
                ｜路径 {drillResult.演练记录?.路径标记}
              </p>
              <ul className="checks">
                {(drillResult.核对 || []).map((k) => (
                  <li key={k.项} className={k.通过 ? "ok" : "bad"}>
                    {k.项}:{k.通过 ? "过" : "红"}
                  </li>
                ))}
              </ul>
            </div>
          ) : null}
          <ul className="drill-ledger" data-testid="drill-ledger">
            {ledgerNewestFirst.map((rec) => (
              <li
                key={rec.记录id}
                className={`drill-item ${rec.演练通过 ? "ok" : "bad"}`}
                data-record-id={rec.记录id}
                data-drill-id={rec.演练编号}
                data-path={rec.路径标记 || ""}
                data-round-id={rec.round_id}
              >
                <div className="drill-item-head">
                  <span className="d-id">{rec.记录id}</span>
                  <span className="d-title">{rec.演练标题}</span>
                  <span className={`path-tag ${rec.路径标记 === "旁侧" ? "side" : rec.路径标记 ? "main" : "none"}`}>
                    {rec.路径标记 || "未标"}
                  </span>
                  <span className="d-case">{rec.工况标题}</span>
                  <span className="d-time">{rec.执行时刻}</span>
                  <span className={`d-pass ${rec.演练通过 ? "ok-text" : "bad-text"}`}>
                    {rec.演练通过 ? "通过" : "未过"}
                  </span>
                </div>
                <ul className="checks compact">
                  {(rec.核对 || []).map((k, i) => (
                    <li key={`${rec.记录id}-${k.项}-${i}`} className={k.通过 ? "ok" : "bad"}>
                      {k.项}:{k.通过 ? "过" : "红"}
                    </li>
                  ))}
                </ul>
                <div className="d-meta">
                  轮次 {rec.round_id} · 四闸齐 {rec.四闸齐 ? "是" : "否"} · 同轮对齐{" "}
                  {rec.同轮对齐 ? "是" : "否"}
                  {rec.旁侧干扰 ? " · 旁侧干扰" : ""}
                </div>
              </li>
            ))}
            {!drillLedger.length ? <li className="drill-empty">尚无演练执行记录。</li> : null}
          </ul>
        </section>
        <section className="summary-section">
          <h3>弦况摘要 <span className="summary-round" data-testid="summary-round">{viewRound?.轮次号 || "无轮次"}</span></h3>
          <pre data-testid="summary-pre" data-round-id={viewRound?.轮次号 || ""}>
            {summaryText || "摘要空。选定工况并推进求解，或点「写出弦况摘要」导出当轮文本。"}
          </pre>
          <div className="summary-meta" data-testid="summary-meta">
            {exportOverride ? (
              <>已导出 {exportOverride.roundId || "（无轮次）"} 的摘要文本（与 /api/export?case={caseId} 同文）</>
            ) : viewRound ? (
              <>摘要指纹 {viewRound.摘要?.指纹} · 与闸列/弦床/演练/班次同轮同源</>
            ) : (
              <>读摘要不会产生新轮次；请先推进求解</>
            )}
          </div>
        </section>
      </footer>
    </div>
  );
}
