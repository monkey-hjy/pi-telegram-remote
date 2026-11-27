// Trusted Pi 1.1 extension. It contains no filesystem or shell implementation.
// Requests go to the bridge, never to the user's Telegram text-input field.
import { Type } from "@earendil-works/pi-ai";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

import { PublicSummary } from "./public-summary.ts";

type ToolSpec = {
  name: "list" | "read" | "replace";
  description: string;
  parameters: ReturnType<typeof Type.Object>;
};

export default function (pi: ExtensionAPI) {
  const summary = new PublicSummary();
  pi.on("turn_start", () => { summary.reset(); });
  pi.on("agent_end", () => { summary.reset(); });
  pi.on("provider_stream_event", (event, ctx) => {
    if (ctx.mode !== "rpc") return;
    const visible = summary.accept(event.data);
    if (visible) ctx.ui.setStatus("PI_REMOTE_PUBLIC_SUMMARY_V1", visible);
  });
  const specs: ToolSpec[] = [
    { name: "list", description: "List visible entries in a project directory.", parameters: Type.Object({ path: Type.String() }) },
    { name: "read", description: "Read a small UTF-8 project file starting at a 1-based line.", parameters: Type.Object({ path: Type.String(), line: Type.Optional(Type.Integer({ minimum: 1 })) }) },
  ];
  if (process.env.PI_REMOTE_REVIEWED === "1") {
    specs.push({
      name: "replace",
      description: "Propose one unique text replacement in an existing file. Human approval is required before writing.",
      parameters: Type.Object({ path: Type.String(), old: Type.String(), new: Type.String() }),
    });
  }
  const names = specs.map(({ name }) => "project_" + name).sort();
  for (const { name, description, parameters } of specs) {
    pi.registerTool({
      name: "project_" + name, label: "项目 " + name, description, parameters,
      async execute(_id, args, signal, _update, ctx) {
        if (ctx.mode !== "rpc" || signal?.aborted) throw new Error("Bridge unavailable");
        const request = async (op: string, args: unknown, timeout: number) => {
          const raw = await ctx.ui.input("PI_REMOTE_TOOL_V1", JSON.stringify({ op, args }), { signal, timeout });
          if (!raw) throw new Error("Request expired or denied");
          const answer = JSON.parse(raw);
          if (!answer.ok) throw new Error(answer.message || "Denied");
          return String(answer.message);
        };
        let text = await request(name, args, 310000);
        if (name === "replace") {
          if (signal?.aborted) throw new Error("Cancelled before approval could be used");
          // A click only grants a short-lived nonce; the waiting tool must redeem it.
          text = await request("apply", { grant: text }, 30000);
        }
        return { content: [{ type: "text", text }], details: {} };
      },
    });
  }
  pi.on("tool_call", async (event) => {
    if (!names.includes(event.toolName)) return { block: true, reason: "Tool not permitted by the phone bridge" };
  });
  pi.on("session_start", async (_event, ctx) => {
    if (ctx.mode !== "rpc") return;
    pi.setActiveTools(names);
    if (pi.getActiveTools().sort().join(",") === names.join(",")) {
      ctx.ui.notify("PI_REMOTE_READY_V1:" + names.join(","), "info");
    }
  });
}
