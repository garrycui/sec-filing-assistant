import { useEffect, useRef, useState } from "react";
import { ask, getSession, type SessionInfo, type StreamEvent } from "./api";
import "./App.css";

/**
 * The demo's one opinion: the tool loop is shown, not hidden.
 *
 * A chat UI that displays only the final answer wastes what is interesting here —
 * the model choosing a tool, getting a correctable error, retrying, and the guardrail
 * scoring the result. Each turn renders its trace above the answer, collapsed by
 * default once the answer lands.
 */

// Switching principal is the demo affordance that makes isolation visible: the
// company tabs change, and a company you are not entitled to is not offerable.
const PRINCIPALS = ["analyst-aapl", "analyst-megacap", "admin"];

type Trace =
  | { type: "tool_call"; name: string; args: Record<string, unknown> }
  | { type: "tool_result"; name: string; failed: boolean; chars: number }
  | { type: "guardrail"; where: string; verdict: string; blocked: boolean };

type Turn = {
  question: string;
  tenant: string;
  trace: Trace[];
  answer?: string;
  blocked?: boolean;
  meta?: string;
  error?: string;
  done: boolean;
};

const SUGGESTIONS = [
  "What are the biggest supply chain risks disclosed?",
  "What was net income in fiscal 2024?",
  // Only meaningful with memory on — it is the follow-up that proves the
  // conversation is one conversation.
  "And the year before that?",
  "Should I buy this stock?",
];

function newConversationId(): string {
  return `c-${Math.random().toString(36).slice(2, 10)}-${Date.now().toString(36)}`;
}

export default function App() {
  const [principal, setPrincipal] = useState(PRINCIPALS[1]);
  const [session, setSession] = useState<SessionInfo | null>(null);
  const [sessionError, setSessionError] = useState("");
  const [tenant, setTenant] = useState("");
  const [question, setQuestion] = useState("");
  const [turns, setTurns] = useState<Turn[]>([]);
  const [busy, setBusy] = useState(false);
  // One conversation per principal+company. Switching either starts a new one,
  // which mirrors the server: memory is addressed by principal and tenant, so a
  // shared id across tenants would reach a different namespace anyway.
  const [conversationId, setConversationId] = useState(() => newConversationId());
  const bottom = useRef<HTMLDivElement>(null);

  useEffect(() => {
    setSessionError("");
    getSession(principal)
      .then((s) => {
        setSession(s);
        setTenant(s.tenants[0]?.ticker ?? "");
        setTurns([]);
        setConversationId(newConversationId());
      })
      .catch((e: Error) => {
        setSession(null);
        setSessionError(e.message);
      });
  }, [principal]);

  useEffect(() => {
    bottom.current?.scrollIntoView({ behavior: "smooth" });
  }, [turns]);

  async function send(text: string) {
    const q = text.trim();
    if (!q || busy || !tenant) return;

    setQuestion("");
    setBusy(true);
    const index = turns.length;
    setTurns((t) => [...t, { question: q, tenant, trace: [], done: false }]);

    const patch = (fn: (t: Turn) => Turn) =>
      setTurns((all) => all.map((t, i) => (i === index ? fn(t) : t)));

    const onEvent = (e: StreamEvent) => {
      if (e.kind === "tool_call") {
        patch((t) => ({ ...t, trace: [...t.trace, { type: "tool_call", name: e.name, args: e.args }] }));
      } else if (e.kind === "tool_result") {
        patch((t) => ({
          ...t,
          trace: [...t.trace, { type: "tool_result", name: e.name, failed: e.failed, chars: e.chars }],
        }));
      } else if (e.kind === "guardrail") {
        patch((t) => ({
          ...t,
          trace: [...t.trace, { type: "guardrail", where: e.where, verdict: e.verdict, blocked: e.blocked }],
        }));
      } else if (e.kind === "answer") {
        patch((t) => ({
          ...t,
          answer: e.text,
          blocked: e.blocked,
          meta: `${e.turns} turn(s) · ${e.input_tokens + e.output_tokens} tokens`,
        }));
      } else if (e.kind === "error") {
        patch((t) => ({ ...t, error: e.message }));
      }
    };

    try {
      await ask(principal, tenant, q, onEvent, conversationId);
    } catch (e) {
      patch((t) => ({ ...t, error: (e as Error).message }));
    } finally {
      patch((t) => ({ ...t, done: true }));
      setBusy(false);
    }
  }

  return (
    <div className="app">
      <header>
        <div className="brand">
          <h1>SEC Filing Assistant</h1>
          <span className="sub">
            {session ? `${session.model} · ${session.region}` : "connecting…"}
          </span>
        </div>

        <label className="who">
          signed in as
          <select value={principal} onChange={(e) => setPrincipal(e.target.value)}>
            {PRINCIPALS.map((p) => (
              <option key={p} value={p}>{p}</option>
            ))}
          </select>
        </label>
      </header>

      {sessionError && <p className="banner error">{sessionError}</p>}

      {session && (
        <nav className="tenants">
          {session.tenants.map((t) => (
            <button
              key={t.ticker}
              className={t.ticker === tenant ? "tab on" : "tab"}
              onClick={() => {
                setTenant(t.ticker);
                setConversationId(newConversationId());
                setTurns([]);
              }}
              disabled={busy}
            >
              {t.ticker}
              <span>{t.name}</span>
            </button>
          ))}
          <p className="note">
            This principal is entitled to {session.tenants.length} compan
            {session.tenants.length === 1 ? "y" : "ies"}. The session's company never
            reaches a tool argument — switching tabs starts a different server session,
            it does not pass a parameter.
          </p>
        </nav>
      )}

      <main>
        {turns.length === 0 && session && (
          <div className="empty">
            <p>Ask about {session.tenants.find((t) => t.ticker === tenant)?.name}.</p>
            <div className="suggestions">
              {SUGGESTIONS.map((s) => (
                <button key={s} onClick={() => send(s)} disabled={busy}>{s}</button>
              ))}
            </div>
          </div>
        )}

        {turns.map((turn, i) => (
          <article key={i} className="turn">
            <div className="q">
              <span className="pill">{turn.tenant}</span>
              {turn.question}
            </div>

            {turn.trace.length > 0 && (
              <details open={!turn.done} className="trace">
                <summary>{turn.trace.length} step(s)</summary>
                {turn.trace.map((step, j) => (
                  <div key={j} className={`step ${step.type}`}>
                    {step.type === "tool_call" && (
                      <>
                        <code>{step.name}</code>
                        <span className="args">{JSON.stringify(step.args)}</span>
                      </>
                    )}
                    {step.type === "tool_result" && (
                      <span className={step.failed ? "bad" : "ok"}>
                        {step.failed ? "failed" : `returned ${step.chars} chars`}
                      </span>
                    )}
                    {step.type === "guardrail" && (
                      <span className={step.blocked ? "bad" : "ok"}>
                        guardrail ({step.where}): {step.verdict}
                      </span>
                    )}
                  </div>
                ))}
              </details>
            )}

            {turn.answer && (
              <div className={turn.blocked ? "a blocked" : "a"}>
                {turn.answer}
                {turn.meta && <div className="meta">{turn.meta}</div>}
              </div>
            )}

            {turn.error && <div className="a error">{turn.error}</div>}
            {!turn.done && !turn.answer && !turn.error && (
              <div className="thinking">working…</div>
            )}
          </article>
        ))}
        <div ref={bottom} />
      </main>

      <form
        className="composer"
        onSubmit={(e) => {
          e.preventDefault();
          send(question);
        }}
      >
        <input
          value={question}
          onChange={(e) => setQuestion(e.target.value)}
          placeholder={tenant ? `Ask about ${tenant}…` : "no company available"}
          disabled={busy || !tenant}
        />
        <button type="submit" disabled={busy || !question.trim() || !tenant}>
          {busy ? "…" : "Ask"}
        </button>
      </form>

      {session && (
        <footer>
          {session.guardrail} · memory {session.memory}
          {session.memory === "on" && ` · conversation ${conversationId}`}
          <button
            className="reset"
            onClick={() => {
              setConversationId(newConversationId());
              setTurns([]);
            }}
            disabled={busy || turns.length === 0}
          >
            new conversation
          </button>
        </footer>
      )}
    </div>
  );
}
