// Example Next.js App Router route using claude-relay.
//
// 1. Copy clients/ts/claudeRelay.ts into your app (e.g. src/lib/claudeRelay.ts).
// 2. Set CLAUDE_RELAY_URL + CLAUDE_RELAY_KEY in your env (server-side only —
//    do NOT prefix with NEXT_PUBLIC_).
// 3. Drop this in app/api/ask/route.ts.

import { complete } from "@/lib/claudeRelay";

export async function POST(req: Request) {
  const { question } = await req.json();
  const answer = await complete({
    system: "Answer in one clear sentence.",
    prompt: String(question ?? ""),
  });
  if (answer == null) {
    return Response.json({ error: "relay unavailable" }, { status: 502 });
  }
  return Response.json({ answer });
}
