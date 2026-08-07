// claude-relay client — relay-client v2
// Drop into a saas app to use Claude as an LLM via the home-server relay (runs on
// the Claude Code subscription, no Anthropic API billing).
//
// SERVER-SIDE ONLY. Reads CLAUDE_RELAY_URL + CLAUDE_RELAY_KEY from env — never
// expose CLAUDE_RELAY_KEY to the browser (no NEXT_PUBLIC_ prefix).
//
// ── WHAT CHANGED IN v2, AND WHY ──────────────────────────────────────────────
// v1's complete() returned null on EVERY failure: unconfigured, non-2xx,
// timeout, network error. That looks defensive and is actually dangerous,
// because a caller cannot tell "the relay is dead" from "the model had nothing
// to say". It cost a real outage: the relay was down for six days and every
// client reported success, because a dead relay and an empty answer were the
// same value. A batch job that counted failures counted zero, declared its queue
// stuck, and stopped — reporting ok.
//
// So v2 THROWS by default, and callers that genuinely want to degrade quietly
// opt in via completeOrNull(). Loud is the default; silence is a choice you make
// on purpose.
//
// v2 also parses json mode. v1 typed it as returning an object but passed the
// claude CLI envelope straight through, so callers got the model's raw TEXT —
// usually ```json-fenced — behind a type that promised an object. Every app
// using json mode had to rediscover that and write its own parser.

export interface CompleteOpts {
  prompt: string;
  system?: string;
  model?: "opus" | "sonnet" | "haiku";
  outputFormat?: "text" | "json";
  timeoutMs?: number;
}

/** Why a relay call failed. `kind` is what callers should branch on. */
export type RelayErrorKind =
  | "unconfigured" // CLAUDE_RELAY_URL / CLAUDE_RELAY_KEY missing
  | "http" // relay answered non-2xx (429 rate limit, 502 claude failed, ...)
  | "timeout" // client gave up first
  | "network" // DNS/socket/tunnel — request never landed
  | "empty" // 2xx with no usable text
  | "unparseable"; // json mode, and the payload was not JSON

export class RelayError extends Error {
  readonly kind: RelayErrorKind;
  readonly status?: number;
  readonly body?: string;
  constructor(kind: RelayErrorKind, message: string, status?: number, body?: string) {
    super(message);
    this.name = "RelayError";
    this.kind = kind;
    this.status = status;
    this.body = body;
  }
  /** Worth trying again: throttling, a blip, or the tunnel dropping a request. */
  get retryable(): boolean {
    if (this.kind === "timeout" || this.kind === "network") return true;
    if (this.kind === "http") return this.status === 429 || (this.status ?? 0) >= 500;
    return false;
  }
}

export function relayEnabled(): boolean {
  return !!(process.env.CLAUDE_RELAY_URL && process.env.CLAUDE_RELAY_KEY);
}

// The relay hands back the claude CLI envelope, so json mode arrives as text and
// is usually fenced. Strip the fence, then fall back to the outermost braces.
function parseJsonPayload(raw: string): Record<string, unknown> {
  const stripped = raw.trim().replace(/^```(?:json)?\s*/i, "").replace(/\s*```$/, "");
  for (const candidate of [
    stripped,
    stripped.slice(stripped.indexOf("{"), stripped.lastIndexOf("}") + 1),
    stripped.slice(stripped.indexOf("["), stripped.lastIndexOf("]") + 1),
  ]) {
    if (!candidate) continue;
    try {
      const parsed = JSON.parse(candidate);
      if (parsed && typeof parsed === "object") return parsed as Record<string, unknown>;
    } catch {
      // try the next candidate
    }
  }
  throw new RelayError("unparseable", "relay returned a non-JSON payload in json mode", undefined, raw.slice(0, 200));
}

/**
 * Claude's answer: the text (text mode) or the parsed object (json mode).
 *
 * THROWS RelayError on any failure. If you want the v1 behaviour — a null you
 * can ignore — call completeOrNull() and mean it.
 */
export async function complete(opts: CompleteOpts): Promise<string | Record<string, unknown>> {
  const base = process.env.CLAUDE_RELAY_URL;
  const key = process.env.CLAUDE_RELAY_KEY;
  if (!base || !key) {
    throw new RelayError("unconfigured", "CLAUDE_RELAY_URL / CLAUDE_RELAY_KEY are not set");
  }

  let res: Response;
  try {
    res = await fetch(`${base.replace(/\/$/, "")}/v1/complete`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${key}`,
        "ngrok-skip-browser-warning": "true",
      },
      body: JSON.stringify({
        prompt: opts.prompt,
        system: opts.system,
        model: opts.model,
        output_format: opts.outputFormat ?? "text",
      }),
      signal: AbortSignal.timeout(opts.timeoutMs ?? 170_000),
    });
  } catch (err) {
    // AbortSignal.timeout rejects with a TimeoutError; everything else here is
    // the request never landing (DNS, socket, tunnel closing the connection).
    const name = (err as Error)?.name;
    const kind: RelayErrorKind = name === "TimeoutError" || name === "AbortError" ? "timeout" : "network";
    throw new RelayError(kind, `relay ${kind}: ${(err as Error)?.message ?? String(err)}`);
  }

  if (!res.ok) {
    const body = await res.text().catch(() => "");
    throw new RelayError("http", `relay returned ${res.status}`, res.status, body.slice(0, 200));
  }

  const data = (await res.json().catch(() => null)) as { text?: string; result?: unknown } | null;
  const payload = opts.outputFormat === "json" ? (data?.result ?? data?.text) : data?.text;

  if (payload == null || (typeof payload === "string" && !payload.trim())) {
    throw new RelayError("empty", "relay returned no text");
  }
  if (opts.outputFormat !== "json") return String(payload);
  return typeof payload === "string" ? parseJsonPayload(payload) : (payload as Record<string, unknown>);
}

/**
 * v1 behaviour, kept for callers where a missing answer is genuinely fine (an
 * optional summary, a nice-to-have suggestion). Prefer complete() anywhere the
 * answer actually matters — a swallowed failure is invisible, and invisible
 * failures are the reason this function is no longer the default.
 */
export async function completeOrNull(
  opts: CompleteOpts
): Promise<string | Record<string, unknown> | null> {
  try {
    return await complete(opts);
  } catch (err) {
    console.error("claude-relay:", (err as Error).message);
    return null;
  }
}
