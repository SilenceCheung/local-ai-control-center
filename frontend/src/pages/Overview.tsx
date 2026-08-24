import { useState } from "react";
import { api, type AgentInfo, type AppConfig, type RuntimeStatus } from "../api/client";
import { usePoll } from "../hooks/usePoll";
import { useMetricsStream } from "../hooks/useMetricsStream";
import {
  AdvisoryBanner, AliasField, Badge, CopyField, ErrorPanel, Section, Stat, StatusDot,
  fmtNum, fmtPct, fmtUptime,
} from "../components/ui";
import { useI18n } from "../i18n";

export default function Overview() {
  const { t } = useI18n();
  const { data: rt, refresh } = usePoll<RuntimeStatus>(() => api.get("/runtime/status"), 5000);
  const { data: cfg, refresh: refreshCfg } = usePoll<AppConfig>(() => api.get("/settings"), 30000);
  const { data: agents } = usePoll<AgentInfo[]>(() => api.get("/agents"), 30000);
  const { data: gw } = usePoll<{
    stats?: {
      scheduler?: { last_reject_code?: string | null };
      inflight_requests?: {
        request_id: string;
        cancel_requested?: boolean;
        requested_max_tokens?: number | null;
        effective_max_tokens?: number | null;
        budget_clipped?: boolean;
        finish_class?: string;
      }[];
      recent_requests?: {
        finish_class?: string;
        requested_max_tokens?: number | null;
        effective_max_tokens?: number | null;
      }[];
    } | null;
  }>(() => api.get("/gateway/stats"), 4000);
  const { latest, memoryAdvisory } = useMetricsStream(60);
  const [busy, setBusy] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);

  const act = async (action: "start" | "stop" | "restart") => {
    setBusy(action);
    setActionError(null);
    try {
      await api.post(`/runtime/${action}`);
    } catch (e) {
      setActionError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(null);
      void refresh();
    }
  };

  const running = rt?.status === "running";
  const starting = rt?.status === "starting" || busy !== null;
  const rm = latest?.runtime;
  const apiBase = cfg ? `http://${cfg.api.host}:${cfg.api.port}/v1` : "http://127.0.0.1:8080/v1";
  const lastReject = gw?.stats?.scheduler?.last_reject_code;
  const inflight = gw?.stats?.inflight_requests?.[0];
  const inflightId = inflight?.request_id;
  const lastRecent = gw?.stats?.recent_requests?.at(-1);
  const blockers: string[] = [];
  if (!rt) blockers.push(t("overview.block.control"));
  else {
    if (!running) blockers.push(t("overview.block.runtime"));
    if (rt.http_healthy !== true) blockers.push(t("overview.block.engine"));
  }
  if (lastReject === "local_queue_timeout") blockers.push(t("api.reject.timeout"));
  else if (lastReject === "duplicate_inflight") blockers.push(t("api.reject.duplicate"));
  else if (lastReject) blockers.push(t("api.reject.full"));

  const copyApi = async () => {
    await navigator.clipboard.writeText(apiBase);
  };
  const cancelInflight = async () => {
    if (!inflightId) return;
    setActionError(null);
    try {
      await api.post(`/gateway/requests/${inflightId}/cancel`);
    } catch (e) {
      setActionError(e instanceof Error ? e.message : String(e));
    }
  };

  return (
    <>
      <h1 className="page-title">{t("nav.overview")}</h1>
      <p className="page-sub">{t("overview.sub")}</p>

      {rt?.advisory && <AdvisoryBanner {...rt.advisory} />}
      {memoryAdvisory && <AdvisoryBanner {...memoryAdvisory} />}
      {rt?.status === "error" && rt.error && (
        <ErrorPanel
          what={t("overview.err.runtime")}
          detail={rt.error}
          onRetry={() => act("restart")}
        />
      )}
      {actionError && <ErrorPanel what={t("overview.err.action")} detail={actionError} />}

      <Section title={t("overview.readiness")}>
        <div className="card">
          <div className="row" style={{ gap: 10, marginBottom: 8 }}>
            <Badge kind={running && rt?.http_healthy ? "ok" : "warn"}>
              {running && rt?.http_healthy ? t("overview.ready.yes") : t("overview.ready.no")}
            </Badge>
            <span>
              {t("overview.ready.mode")}:{" "}
              {rt ? (rt.mode === "fast" ? t("overview.dflash.on") : t("overview.dflash.off")) : t("common.emdash")}
            </span>
          </div>
          <p style={{ margin: 0, color: "var(--text-2)", fontSize: 12.5 }}>
            {rt?.target_model ?? t("overview.no_target")}
            {" · "}
            {(agents ?? []).some((a) => a.status === "connected")
              ? t("overview.ready.agents.yes")
              : t("overview.ready.agents.no")}
          </p>
        </div>
      </Section>

      <Section title={t("overview.actions")}>
        <div className="card">
          <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
            {!running && (
              <button className="btn primary" disabled={starting} onClick={() => act("start")}>
                {busy === "start" ? t("overview.starting") : t("overview.start")}
              </button>
            )}
            {running && (
              <button className="btn danger" disabled={starting} onClick={() => act("stop")}>
                {busy === "stop" ? t("overview.stopping") : t("overview.stop")}
              </button>
            )}
            <button className="btn" type="button" onClick={() => { void copyApi(); }}>
              {t("overview.copy_api")}
            </button>
            {inflightId && (
              <button className="btn danger" type="button" onClick={() => { void cancelInflight(); }}>
                {t("api.cancel")}
              </button>
            )}
            {inflightId && (
              <span style={{ color: "var(--text-3)", fontSize: 11.5 }}>
                {inflight?.cancel_requested ? t("api.cancel.pending") : t("api.cancel.hint")}
                {inflight?.budget_clipped || (
                  inflight?.requested_max_tokens != null
                  && inflight?.effective_max_tokens != null
                  && inflight.requested_max_tokens !== inflight.effective_max_tokens
                ) ? (
                  <> · {t("api.budget.layers", {
                    requested: inflight.requested_max_tokens ?? "—",
                    effective: inflight.effective_max_tokens ?? "—",
                    engine: cfg?.runtime.default_max_tokens ?? "—",
                  })}</>
                ) : null}
              </span>
            )}
            {!inflightId && lastRecent?.finish_class === "budget_exhausted" && (
              <span style={{ color: "var(--text-3)", fontSize: 11.5 }}>
                {t("api.finish.budget_exhausted")}
                {lastRecent.requested_max_tokens != null && lastRecent.effective_max_tokens != null ? (
                  <> · {t("api.budget.layers", {
                    requested: lastRecent.requested_max_tokens,
                    effective: lastRecent.effective_max_tokens,
                    engine: cfg?.runtime.default_max_tokens ?? "—",
                  })}</>
                ) : null}
              </span>
            )}
          </div>
        </div>
      </Section>

      {blockers.length > 0 && (
        <Section title={t("overview.blockers")}>
          <div className="card">
            {blockers.map((row) => (
              <p key={row} style={{ margin: "0 0 8px", color: "var(--warn, #b45309)" }}>{row}</p>
            ))}
          </div>
        </Section>
      )}

      <Section title={t("overview.runtime")}>
        <div className="card">
          <div className="row between">
            <div className="row" style={{ gap: 10 }}>
              <StatusDot
                kind={running ? "ok" : rt?.status === "error" ? "err" : starting ? "warn" : "idle"}
                pulse={starting}
              />
              <div>
                <div style={{ fontWeight: 600, fontSize: 15 }}>
                  {t("overview.runtime.name")}&ensp;
                  <span style={{ fontWeight: 400, color: "var(--text-2)" }}>
                    {starting && busy ? `${busy}…` : rt?.status ?? "…"}
                  </span>
                </div>
                <div style={{ color: "var(--text-2)", fontSize: 12.5, marginTop: 2 }}>
                  {rt?.target_model ?? t("overview.no_target")}
                  {rt?.engine && running && <> · {rt.engine}</>}
                  {rt?.uptime_s != null && <> · {t("overview.up", { t: fmtUptime(rt.uptime_s) })}</>}
                </div>
              </div>
            </div>
            <div className="row">
              {!running && (
                <button className="btn primary" disabled={starting} onClick={() => act("start")}>
                  {busy === "start" ? t("overview.starting") : t("overview.start")}
                </button>
              )}
              {running && (
                <>
                  <button className="btn" disabled={starting} onClick={() => act("restart")}>
                    {busy === "restart" ? t("overview.restarting") : t("overview.restart")}
                  </button>
                  <button className="btn danger" disabled={starting} onClick={() => act("stop")}>
                    {busy === "stop" ? t("overview.stopping") : t("overview.stop")}
                  </button>
                </>
              )}
            </div>
          </div>

          {running && (
            <>
              <hr className="divider" style={{ margin: "16px 0" }} />
              <div className="grid" style={{ gridTemplateColumns: "repeat(4, 1fr)" }}>
                <Stat label={t("overview.mem")} value={fmtNum(latest?.mem_used_gb, 1)} unit="GB" />
                <Stat label={t("overview.gen")} value={fmtNum(rm?.decode_tok_s, 1)} unit="tok/s"
                      hint={t("overview.gen.hint")} />
                <Stat label={t("overview.ttft")} value={rm?.ttft_s != null ? fmtNum(rm.ttft_s, 2) : t("common.emdash")} unit="s"
                      hint={t("overview.ttft.hint")} />
                <Stat label={t("overview.context")} value={cfg ? `${Math.round(cfg.runtime.max_context / 1024)}K` : t("common.emdash")} />
              </div>
            </>
          )}
        </div>
      </Section>

      <Section title={t("overview.dflash")}>
        <div className="card">
          <div className="row between">
            <div className="row" style={{ gap: 10 }}>
              <StatusDot kind={running && rt?.mode === "fast" ? "ok" : "idle"} />
              <div>
                <div style={{ fontWeight: 600 }}>
                  DFlash&ensp;
                  {rt?.mode === "fast"
                    ? <Badge kind={running ? "ok" : "idle"}>{running ? t("overview.dflash.on") : t("overview.dflash.enabled_stopped")}</Badge>
                    : <Badge kind="idle">{t("overview.dflash.off")}</Badge>}
                </div>
                <div style={{ color: "var(--text-2)", fontSize: 12.5, marginTop: 2 }}>
                  {rt?.draft_model ?? cfg?.runtime.draft_model ?? t("overview.no_draft")}
                </div>
              </div>
            </div>
          </div>
          {running && rt?.mode === "fast" && (
            <>
              <hr className="divider" style={{ margin: "16px 0" }} />
              <div className="grid" style={{ gridTemplateColumns: "repeat(3, 1fr)" }}>
                <Stat label={t("overview.accept")} value={fmtPct(rm?.acceptance_rate)}
                      hint={t("overview.accept.hint")} />
                <Stat label={t("overview.prefill")} value={fmtNum(rm?.prefill_tok_s, 0)} unit="tok/s" />
                <Stat label={t("overview.rss")} value={fmtNum(rm?.rss_gb, 1)} unit="GB" />
              </div>
            </>
          )}
        </div>
      </Section>

      <Section title={t("overview.api")}>
        <div className="card">
          <div className="row between" style={{ marginBottom: 12 }}>
            <span className="row" style={{ gap: 10 }}>
              <StatusDot kind={rt?.http_healthy ? "ok" : "idle"} />
              <span style={{ fontWeight: 600 }}>{t("overview.api.name")}</span>
              <Badge kind={rt?.http_healthy ? "ok" : "idle"}>
                {rt?.http_healthy ? t("overview.api.healthy") : running ? t("overview.api.starting") : t("overview.api.stopped")}
              </Badge>
            </span>
          </div>
          <div className="grid" style={{ gridTemplateColumns: "1fr 1fr", gap: 8 }}>
            <CopyField value={apiBase} label={t("overview.base")} />
            {cfg ? (
              <AliasField
                alias={cfg.api.alias}
                aliasAuto={cfg.api.alias_auto}
                label={t("overview.model")}
                onSave={async (name) => {
                  await api.put("/settings", { api: { alias: name, alias_auto: false } });
                  void refreshCfg();
                }}
                onReset={async () => {
                  await api.put("/settings", { api: { alias_auto: true } });
                  void refreshCfg();
                }}
              />
            ) : (
              <CopyField value={t("common.emdash")} label={t("overview.model")} />
            )}
          </div>
        </div>
      </Section>

      <Section title={t("overview.agents")}>
        <div className="card" style={{ padding: "6px 20px" }}>
          {(agents ?? []).filter((a) => !a.not_supported_natively).map((a) => (
            <div className="kv" key={a.id}>
              <span className="k">{a.name}</span>
              <span className="v">
                {a.status === "connected" ? <Badge kind="ok">{t("overview.connected")}</Badge>
                  : a.status === "seen_before" ? <Badge kind="idle">{t("overview.seen")}</Badge>
                  : <Badge kind="idle">{t("overview.unknown")}</Badge>}
              </span>
            </div>
          ))}
        </div>
        <p style={{ color: "var(--text-3)", fontSize: 11.5, marginTop: 8 }}>
          {t("overview.agents.note")}
        </p>
      </Section>
    </>
  );
}
