// Trusted Pi 1.1 extension. It contains no filesystem or shell implementation.
// Requests go to the bridge, never to the user's Telegram text-input field.
import { Type } from "@earendil-works/pi-ai";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

import { PublicSummary } from "./public-summary.ts";

type ToolSpec = {
  name: "list" | "read" | "replace" | "fs";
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
    { name: "list", description: "List a directory. Relative paths use the active workspace; absolute paths outside it require permission.", parameters: Type.Object({ path: Type.String() }) },
    { name: "read", description: "Read a UTF-8 file, including an absolute path outside the workspace after permission. Large .log files show a bounded tail.", parameters: Type.Object({ path: Type.String(), line: Type.Optional(Type.Integer({ minimum: 1 })) }) },
    { name: "fs", description: "Manage files with workspace-relative or absolute paths. create never overwrites; write updates text or creates it; mkdir creates a directory; trash is reversible. move renames or moves a file or directory to an exact destination path (including the new name); it never overwrites. For binary read/create/write (up to 16 KiB) use encoding=base64. The bridge checks both paths and prompts only for missing permissions. Never emulate these with a shell.",
      parameters: Type.Object({ action: Type.Union([Type.Literal("list"), Type.Literal("read"), Type.Literal("create"), Type.Literal("write"), Type.Literal("mkdir"), Type.Literal("trash"), Type.Literal("move")]), path: Type.String(), reason: Type.String(), destination: Type.Optional(Type.String()), encoding: Type.Optional(Type.Union([Type.Literal("utf-8"), Type.Literal("base64")])), content: Type.Optional(Type.String()), line: Type.Optional(Type.Integer({minimum:1})) }) },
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
        const proposal = name === "replace" ? "replace" : "fs";
        const params = name === "fs" || name === "replace" ? args : { ...args, action: name };
        const grant = await request(proposal, params, 310000);
        if (signal?.aborted) throw new Error("Cancelled before grant redemption");
        const text = await request("apply", { grant }, 30000);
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
      ctx.ui.notify("PI_REMOTE_READY_V2:" + names.join(","), "info");
    }
  });
}
