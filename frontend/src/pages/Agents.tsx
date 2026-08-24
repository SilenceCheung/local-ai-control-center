import { useState } from "react";
import { api, type AgentInfo } from "../api/client";
import { usePoll } from "../hooks/usePoll";
import { Badge, CopyField, ErrorPanel, Section } from "../components/ui";
import { useI18n } from "../i18n";

interface TestResult {
  ok: boolean; models_ok?: boolean; chat_ok?: boolean; reply?: string;
  elapsed_s?: number; error?: string; base_url?: string;
}

export default function Agents() {
  const { t } = useI18n();
  const { data: agents, refresh } = usePoll<AgentInfo[]>(() => api.get("/agents"), 20000);
  const [testing, setTesting] = useState(false);
  const [test, setTest] = useState<TestResult | null>(null);

  const runTest = async () => {
    setTesting(true); setTest(null);
    try {
      setTest(await api.post<TestResult>("/agents/test"));
    } catch (e) {
      setTest({ ok: false, error: e instanceof Error ? e.message : String(e) });
    } finally {
      setTesting(false); void refresh();
    }
  };

  return (
    <>
      <h1 className="page-title">{t("nav.agents")}</h1>
      <p className="page-sub">{t("agents.sub")}</p>

      <Section title={t("agents.shared")}>
        <div className="card">
          <div className="grid" style={{ gridTemplateColumns: "1fr", gap: 6 }}>
            <CopyField label={t("api.base")} value={(agents ?? [])[0]?.config.base_url ?? "http://127.0.0.1:8080/v1"} />
            <CopyField label={t("api.key")} value={(agents ?? [])[0]?.config.api_key ?? "local"} />
            <CopyField label={t("api.model")} value={(agents ?? [])[0]?.config.model ?? ""} />
          </div>
        </div>
      </Section>

      <Section
        title={t("agents.test_box")}
        actions={
          <button className="btn primary small" onClick={runTest} disabled={testing}>
            {testing ? t("agents.testing") : t("agents.test")}
          </button>
        }
      >
        <div className="card">
          {!test && !testing && (
            <p style={{ color: "var(--text-2)", margin: 0, fontSize: 12.5 }}>
              {t("agents.test.intro")}
            </p>
          )}
          {testing && <p style={{ margin: 0 }}><span className="spin" /> {t("agents.test.running")}</p>}
          {test && (
            test.ok ? (
              <div>
                <div className="row" style={{ gap: 8, marginBottom: 8 }}>
                  <Badge kind="ok">{t("agents.test.models")}</Badge>
                  <Badge kind="ok">{t("agents.test.chat", { s: test.elapsed_s ?? "—" })}</Badge>
                </div>
                <code style={{ fontSize: 11.5, color: "var(--text-2)" }}>reply: {test.reply}</code>
              </div>
            ) : (
              <ErrorPanel what={t("agents.test.fail")} detail={test.error ?? t("agents.unknown")} onRetry={runTest} />
            )
          )}
        </div>
      </Section>

      {(agents ?? []).map((a) => (
        <Section title={a.name} key={a.id}>
          <div className="card">
            <div className="row between" style={{ marginBottom: 12 }}>
              <span className="row" style={{ gap: 8 }}>
                {a.status === "connected" ? <Badge kind="ok">{t("agents.connected")}</Badge>
                  : a.status === "seen_before" ? <Badge kind="idle">{t("agents.seen")}</Badge>
                  : a.not_supported_natively ? <Badge kind="warn">{t("agents.needs_gateway")}</Badge>
                  : <Badge kind="idle">{t("overview.unknown")}</Badge>}
                <span style={{ color: "var(--text-3)", fontSize: 11.5 }}>{t("agents.protocol", { p: a.protocol.toUpperCase() })}</span>
              </span>
            </div>
            <p style={{ color: "var(--text-2)", fontSize: 12.5, marginTop: 0 }}>
              {a.instruction_key
                ? t(a.instruction_key as never, a.instruction_args)
                : t("agents.guide.missing")}
            </p>
            {a.verification && (
              <div className="grid" style={{ gridTemplateColumns: "1fr 1fr", gap: 6, marginBottom: 10 }}>
                {(["install", "config", "connect", "tools", "long_request"] as const).map((step) => (
                  <div key={step} className="row" style={{ justifyContent: "space-between" }}>
                    <span className="stat-label">{t(`agents.verify.${step}` as never)}</span>
                    <span>{t(`agents.verify.state.${a.verification?.[step] ?? (step === "tools" || step === "long_request" ? "absent" : "unknown")}` as never)}</span>
                  </div>
                ))}
              </div>
            )}
            {(a.instruction_key_note || a.contract_note || a.last_request_id || a.last_reject_code) && (
              <div className="grid" style={{ gridTemplateColumns: "1fr 1fr", gap: 6, marginBottom: 10 }}>
                {(a.instruction_key_note || a.contract_note) && (
                  <div style={{ gridColumn: "1 / -1", color: "var(--text-3)", fontSize: 11.5 }}>
                    {a.instruction_key_note ? t(a.instruction_key_note as never) : t("agent.contract.p1_chat")}
                  </div>
                )}
                {a.last_request_id && (
                  <div className="row" style={{ justifyContent: "space-between" }}>
                    <span className="stat-label">{t("agents.last_request")}</span>
                    <code style={{ fontSize: 11 }}>{a.last_request_id}</code>
                  </div>
                )}
                {a.last_reject_code && (
                  <div className="row" style={{ justifyContent: "space-between" }}>
                    <span className="stat-label">{t("agents.last_reject")}</span>
                    <code style={{ fontSize: 11 }}>{a.last_reject_code}</code>
                  </div>
                )}
              </div>
            )}
            {a.config_snippet && (
              <div style={{ marginTop: 10 }}>
                <div className="row between" style={{ marginBottom: 4 }}>
                  <span className="stat-label">{t("agents.snippet")}</span>
                  <button className="btn small" onClick={() => navigator.clipboard.writeText(a.config_snippet!)}>{t("common.copy")}</button>
                </div>
                <code style={{ display: "block", whiteSpace: "pre-wrap", fontSize: 11, background: "var(--surface-2)", padding: 10, borderRadius: 6, border: "1px solid var(--border)" }}>
                  {a.config_snippet}
                </code>
              </div>
            )}
          </div>
        </Section>
      ))}
    </>
  );
}
