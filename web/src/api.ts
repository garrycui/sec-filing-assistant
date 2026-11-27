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
  memory: "on" | "off";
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
      conversation_id: string;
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

/**
 * CloudFront's origin access control signs each request it forwards to the Lambda
 * function URL, but for POST it does not hash the body — it signs with whatever
 * `x-amz-content-sha256` the viewer supplied. Omit the header and the function URL
 * rejects the request with "the request signature we calculated does not match",
 * before any of our code runs. GET is unaffected, which is why a deployment can
 * look healthy right up until the first question is asked.
 *
 * So the browser hashes its own body. Harmless when running against a local API,
 * which ignores the header.
 */
async function bodyHash(body: string): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(body));
  return Array.from(new Uint8Array(digest))
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("");
}

export async function ask(
  principal: string,
  tenant: string,
  question: string,
  onEvent: (e: StreamEvent) => void,
  conversationId = "",
  signal?: AbortSignal,
): Promise<void> {
  const body = JSON.stringify({ tenant, question, conversation_id: conversationId });

  const res = await fetch(`${BASE}/api/ask`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-Principal": principal,
      "x-amz-content-sha256": await bodyHash(body),
    },
    body,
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
