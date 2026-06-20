// claude-relay client — relay-client v1
// Drop into a saas app to use Claude as an LLM via the home-server relay (runs on
// the Claude Code subscription, no Anthropic API billing).
//
// SERVER-SIDE ONLY. Reads CLAUDE_RELAY_URL + CLAUDE_RELAY_KEY from env — never
// expose CLAUDE_RELAY_KEY to the browser (no NEXT_PUBLIC_ prefix).

export interface CompleteOpts {
  prompt: string;
  system?: string;
  model?: "opus" | "sonnet" | "haiku";
  outputFormat?: "text" | "json";
  timeoutMs?: number;
}

export function relayEnabled(): boolean {
  return !!(process.env.CLAUDE_RELAY_URL && process.env.CLAUDE_RELAY_KEY);
}

/**
 * Returns Claude's text (text mode) or the parsed object (json mode), or null on
 * any failure (unconfigured / unreachable / error) so callers degrade gracefully.
 */
export async function complete(opts: CompleteOpts): Promise<string | Record<string, unknown> | null> {
  const base = process.env.CLAUDE_RELAY_URL;
  const key = process.env.CLAUDE_RELAY_KEY;
  if (!base || !key) return null;
  try {
    const res = await fetch(`${base.replace(/\/$/, "")}/v1/complete`, {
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
    if (!res.ok) {
      console.error("claude-relay", res.status, (await res.text()).slice(0, 200));
      return null;
    }
    const data = await res.json();
    return opts.outputFormat === "json" ? (data.result ?? data) : (data.text ?? null);
  } catch (err) {
    console.error("claude-relay error", err);
    return null;
  }
}
