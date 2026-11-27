/**
 * API client.
 *
 * `ask` streams. EventSource cannot be used because it only issues GET requests and
 * cannot set headers, and the question belongs in a body — so the stream is read off
 * a normal fetch and the SSE framing is parsed here. It is about twenty lines and it
 * keeps the API honest (POST for something that spends money, headers for identity).
 */

const BASE = import.meta.env.VITE_API_BASE ?? "http://localhost:8000";

export type Tenant = { ticker: string; name: string };

export type SessionInfo = {
  principal: string;
  tenants: Tenant[];
  model: string;
  region: string;
  guardrail: string;
};

export type StreamEvent =
  | { kind: "tool_call"; name: string; args: Record<string, unknown> }
  | { kind: "tool_result"; name: string; failed: boolean; chars: number; preview: string }
  | {
      kind: "guardrail";
      where: "input" | "output";
      verdict: string;
      blocked: boolean;
      scores?: Record<string, number>;
    }
  | {
      kind: "answer";
      text: string;
      blocked: boolean;
      turns: number;
      input_tokens: number;
      output_tokens: number;
      output_guard: string;
    }
  | { kind: "error"; message: string };

export async function getSession(principal: string): Promise<SessionInfo> {
  const res = await fetch(`${BASE}/api/session`, {
    headers: { "X-Principal": principal },
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({ detail: res.statusText }));
    throw new Error(body.detail ?? `HTTP ${res.status}`);
  }
  return res.json();
}

export async function ask(
  principal: string,
  tenant: string,
  question: string,
  onEvent: (e: StreamEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const res = await fetch(`${BASE}/api/ask`, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Principal": principal },
    body: JSON.stringify({ tenant, question }),
    signal,
  });

  if (!res.ok) {
    const body = await res.json().catch(() => ({ detail: res.statusText }));
    // A 403 here is the entitlement check doing its job, so show it as an answer
    // rather than as a crash.
    onEvent({ kind: "error", message: body.detail ?? `HTTP ${res.status}` });
    return;
  }
  if (!res.body) {
    onEvent({ kind: "error", message: "the response carried no stream" });
    return;
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";

  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });

    // SSE frames are separated by a blank line. A frame can arrive split across
    // chunks, so anything after the last separator stays in the buffer.
    const frames = buffer.split("\n\n");
    buffer = frames.pop() ?? "";

    for (const frame of frames) {
      let name = "message";
      const data: string[] = [];
      for (const line of frame.split("\n")) {
        if (line.startsWith("event:")) name = line.slice(6).trim();
        else if (line.startsWith("data:")) data.push(line.slice(5).trim());
      }
      if (!data.length) continue;
      try {
        onEvent({ kind: name, ...JSON.parse(data.join("\n")) } as StreamEvent);
      } catch {
        onEvent({ kind: "error", message: `unreadable event: ${data.join("")}` });
      }
    }
  }
}
