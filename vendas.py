import React, { createContext, useCallback, useContext, useEffect, useRef, useState } from "react";
import { AppState } from "react-native";
import { api, LogEntry, Stats } from "@/src/api";

const BASE_CYCLE_MS = 10000;
const MAX_BACKOFF_MS = 60000;
const MAX_CONSECUTIVE_ERRORS = 3;

export type AiStatus = "idle" | "diagnosing" | "healing" | "intervened";

export type AiDiagnosis = {
  timestamp: string;
  issue: string;
  actionTaken: string;
  resolved: boolean;
  recommendedDelayMs?: number;
};

type BotCtx = {
  active: boolean;
  running: boolean;
  logs: LogEntry[];
  stats: Stats | null;
  error: string | null;
  aiStatus: AiStatus;
  lastDiagnosis: AiDiagnosis | null;
  toggle: () => Promise<void>;
  refresh: () => Promise<void>;
  clearLogs: () => Promise<void>;
  runAiDiagnostic: () => Promise<void>;
};

const Ctx = createContext<BotCtx>(null as any);
export const useBot = () => useContext(Ctx);

export function BotProvider({ children }: { children: React.ReactNode }) {
  const [active, setActive] = useState(false);
  const [running, setRunning] = useState(false);
  const [logs, setLogs] = useState<LogEntry[]>([]);
  const [stats, setStats] = useState<Stats | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [foreground, setForeground] = useState(true);

  // Estados da IA de Autocorreção
  const [aiStatus, setAiStatus] = useState<AiStatus>("idle");
  const [lastDiagnosis, setLastDiagnosis] = useState<AiDiagnosis | null>(null);

  const busy = useRef(false);
  const mounted = useRef(true);
  const consecutiveErrors = useRef(0);
  const delayMs = useRef(BASE_CYCLE_MS);

  const refresh = useCallback(async () => {
    try {
      const [l, s] = await Promise.all([
        api<LogEntry[]>("/logs?limit=80"),
        api<Stats>("/stats"),
      ]);
      if (!mounted.current) return;
      setLogs(l);
      setStats(s);
      setError(null);
    } catch (e: any) {
      if (!mounted.current) return;
      setError(e.message || "Falha ao atualizar dados");
    }
  }, []);

  /**
   * Camada de IA: Analisa falhas, envia contexto para diagnóstico inteligente
   * e aplica autocorreção local e remota.
   */
  const runAiDiagnostic = useCallback(
    async (triggerError?: string) => {
      if (!mounted.current) return;
      setAiStatus("diagnosing");

      try {
        // Envia o erro atual e os últimos 15 logs para o endpoint de IA no backend
        const diagnosis = await api<AiDiagnosis>("/bot/ai-diagnose", {
          method: "POST",
          body: {
            error: triggerError ?? error,
            consecutiveErrors: consecutiveErrors.current,
            recentLogs: logs.slice(0, 15),
            stats,
          },
        });

        if (!mounted.current) return;
        setAiStatus("healing");
        setLastDiagnosis(diagnosis);

        // Ajusta o ritmo do robô conforme recomendação da IA
        if (diagnosis.recommendedDelayMs) {
          delayMs.current = Math.min(
            Math.max(diagnosis.recommendedDelayMs, BASE_CYCLE_MS),
            MAX_BACKOFF_MS
          );
        }

        await api("/logs", {
          method: "POST",
          body: {
            message: `[IA Guardiã] Falha detectada: ${diagnosis.issue} | Ação: ${diagnosis.actionTaken}`,
            level: diagnosis.resolved ? "success" : "warning",
          },
        }).catch(() => {});

        if (diagnosis.resolved) {
          consecutiveErrors.current = 0;
          setError(null);
          setAiStatus("idle");
        } else if (consecutiveErrors.current >= MAX_CONSECUTIVE_ERRORS) {
          // Se a IA não conseguiu resolver após múltiplas tentativas, pausa por segurança
          setActive(false);
          setAiStatus("intervened");
          await api("/logs", {
            method: "POST",
            body: {
              message: "[IA Guardiã] Robô pausado preventivamente após falhas persistentes.",
              level: "error",
            },
          }).catch(() => {});
        } else {
          setAiStatus("idle");
        }
      } catch {
        // Fallback local caso o próprio serviço de IA esteja offline
        const backoff = Math.min(BASE_CYCLE_MS * 2 ** consecutiveErrors.current, MAX_BACKOFF_MS);
        delayMs.current = backoff;

        const fallbackDiagnosis: AiDiagnosis = {
          timestamp: new Date().toISOString(),
          issue: triggerError || "Instabilidade de rede ou API indisponível",
          actionTaken: `Backoff ativado: próximo ciclo ajustado para ${backoff / 1000}s`,
          resolved: false,
          recommendedDelayMs: backoff,
        };

        if (mounted.current) {
          setLastDiagnosis(fallbackDiagnosis);
          setAiStatus(consecutiveErrors.current >= MAX_CONSECUTIVE_ERRORS ? "intervened" : "idle");
          if (consecutiveErrors.current >= MAX_CONSECUTIVE_ERRORS) {
            setActive(false);
          }
        }
      } finally {
        refresh();
      }
    },
    [error, logs, stats, refresh]
  );

  const cycle = useCallback(async () => {
    if (busy.current || !mounted.current) return;
    busy.current = true;
    setRunning(true);

    try {
      await api("/bot/cycle", { method: "POST" });

      // Ciclo bem-sucedido: reseta contadores de erro e normaliza o tempo
      consecutiveErrors.current = 0;
      delayMs.current = BASE_CYCLE_MS;
      if (mounted.current) {
        setError(null);
        if (aiStatus === "intervened") setAiStatus("idle");
      }
    } catch (e: any) {
      const msg = e?.message || "Erro desconhecido no ciclo";
      consecutiveErrors.current += 1;
      if (mounted.current) setError(msg);

      // Aciona a IA para diagnosticar e corrigir a falha imediatamente
      await runAiDiagnostic(msg);
    } finally {
      busy.current = false;
      if (mounted.current) setRunning(false);
      refresh();
    }
  }, [aiStatus, refresh, runAiDiagnostic]);

  useEffect(() => {
    mounted.current = true;
    refresh();
    const sub = AppState.addEventListener("change", (s) => setForeground(s === "active"));
    return () => {
      mounted.current = false;
      sub.remove();
    };
  }, [refresh]);

  // Loop inteligente com agendamento dinâmico (evita sobreposição de requisições)
  useEffect(() => {
    if (!active || !foreground) return;

    let timer: ReturnType<typeof setTimeout>;
    let cancelled = false;

    const loop = async () => {
      await cycle();
      if (!cancelled && active && foreground) {
        timer = setTimeout(loop, delayMs.current);
      }
    };

    loop();

    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [active, foreground, cycle]);

  const toggle = useCallback(async () => {
    const next = !active;
    if (next) {
      consecutiveErrors.current = 0;
      delayMs.current = BASE_CYCLE_MS;
      setAiStatus("idle");
    }

    await api("/logs", {
      method: "POST",
      body: next
        ? { message: "Robô ligado: iniciando verificação com IA Guardiã ativa", level: "success" }
        : { message: "Automação pausada pelo usuário", level: "info" },
    }).catch(() => {});

    setActive(next);
    if (!next) refresh();
  }, [active, refresh]);

  const clearLogs = useCallback(async () => {
    await api("/logs", { method: "DELETE" });
    refresh();
  }, [refresh]);

  return (
    <Ctx.Provider
      value={{
        active,
        running,
        logs,
        stats,
        error,
        aiStatus,
        lastDiagnosis,
        toggle,
        refresh,
        clearLogs,
        runAiDiagnostic: () => runAiDiagnostic(),
      }}
    >
      {children}
    </Ctx.Provider>
  );
}

