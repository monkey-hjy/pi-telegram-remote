// 轻量 Pi 桥接扩展：不拦截任何工具，仅转发公开思考摘要并发出 RPC 就绪信号。
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

import { PublicSummary } from "./public-summary.ts";

export default function (pi: ExtensionAPI) {
  const summary = new PublicSummary();
  pi.on("turn_start", () => {
    summary.reset();
  });
  pi.on("agent_end", () => {
    summary.reset();
  });
  pi.on("provider_stream_event", (event, ctx) => {
    if (ctx.mode !== "rpc") return;
    const visible = summary.accept(event.data);
    if (visible) ctx.ui.setStatus("PI_REMOTE_PUBLIC_SUMMARY_V1", visible);
  });
  pi.on("session_start", async (_event, ctx) => {
    if (ctx.mode !== "rpc") return;
    ctx.ui.notify("PI_REMOTE_READY_V3", "info");
  });
}
