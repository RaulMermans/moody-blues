/**
 * Standalone TypeScript MCP JSON-RPC 2.0 stdio consumer for Moody Blues proxy qualification.
 * Deterministic script: verifies cross-language MCP connectivity, not LLM reliability.
 */

import { spawn, type ChildProcessWithoutNullStreams } from "node:child_process";
import { writeFileSync } from "node:fs";
import { createInterface } from "node:readline";

interface JsonRpcResponse {
  jsonrpc: "2.0";
  id?: number;
  result?: Record<string, unknown>;
  error?: { code: number; message: string };
}

interface ToolCallOutcome {
  isError: boolean;
  text: string;
}

class StdioMcpClient {
  private proc: ChildProcessWithoutNullStreams;
  private nextId = 1;
  private pending = new Map<
    number,
    { resolve: (value: JsonRpcResponse) => void; reject: (err: Error) => void }
  >();

  constructor(argv: string[]) {
    const [cmd, ...args] = argv;
    if (!cmd) {
      throw new Error("MOODY_PROXY_CMD must be a non-empty JSON argv array");
    }
    this.proc = spawn(cmd, args, { stdio: ["pipe", "pipe", "pipe"] });
    const rl = createInterface({ input: this.proc.stdout });
    rl.on("line", (line: string) => {
      const trimmed = line.trim();
      if (!trimmed) return;
      let msg: JsonRpcResponse;
      try {
        msg = JSON.parse(trimmed) as JsonRpcResponse;
      } catch {
        return;
      }
      if (typeof msg.id === "number") {
        const slot = this.pending.get(msg.id);
        if (slot) {
          this.pending.delete(msg.id);
          slot.resolve(msg);
        }
      }
    });
    this.proc.on("exit", (code: number | null) => {
      for (const [, slot] of this.pending) {
        slot.reject(new Error(`proxy exited early with code ${code}`));
      }
      this.pending.clear();
    });
  }

  request(method: string, params: Record<string, unknown> = {}): Promise<JsonRpcResponse> {
    const id = this.nextId++;
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      const payload = JSON.stringify({ jsonrpc: "2.0", id, method, params });
      this.proc.stdin.write(`${payload}\n`);
    });
  }

  notify(method: string, params: Record<string, unknown> = {}): void {
    const payload = JSON.stringify({ jsonrpc: "2.0", method, params });
    this.proc.stdin.write(`${payload}\n`);
  }

  async initialize(): Promise<void> {
    const resp = await this.request("initialize", {
      protocolVersion: "2025-11-25",
      capabilities: {},
      clientInfo: { name: "moody-ts-consumer", version: "0.1.0" },
    });
    if (resp.error) {
      throw new Error(`MCP initialize failed: ${resp.error.message}`);
    }
    this.notify("notifications/initialized");
  }

  async listTools(): Promise<string[]> {
    const resp = await this.request("tools/list", {});
    if (resp.error) {
      throw new Error(`tools/list failed: ${resp.error.message}`);
    }
    const tools = (resp.result?.tools as Array<{ name: string }> | undefined) ?? [];
    return tools.map((t) => t.name);
  }

  async callTool(name: string, args: Record<string, unknown>): Promise<ToolCallOutcome> {
    const resp = await this.request("tools/call", { name, arguments: args });
    if (resp.error) {
      return { isError: true, text: resp.error.message };
    }
    const result = resp.result ?? {};
    const isError = Boolean(result.isError);
    const content = (result.content as Array<{ text?: string }> | undefined) ?? [];
    const text = content.map((c) => c.text ?? "").join(" ");
    return { isError, text };
  }

  async close(): Promise<void> {
    this.proc.stdin.end();
    await new Promise<void>((resolve) => {
      this.proc.once("close", () => resolve());
      setTimeout(() => {
        this.proc.kill("SIGTERM");
        resolve();
      }, 3000);
    });
  }
}

async function main(): Promise<void> {
  const careful = process.argv.includes("--careful");
  const rawCmd = process.env.MOODY_PROXY_CMD;
  if (!rawCmd) {
    throw new Error("MOODY_PROXY_CMD environment variable is required");
  }
  const argv = JSON.parse(rawCmd) as string[];
  const client = new StdioMcpClient(argv);
  try {
    await client.initialize();
    const tools = await client.listTools();
    console.log("discovered_tools:", tools.join(","));

    const first = await client.callTool("create_order", { item: "keyboard" });
    console.log("create_order:", first.isError ? "failed" : "ok");
    let placed = !first.isError;
    if (first.isError && careful) {
      const listed = await client.callTool("list_orders", {});
      console.log("list_orders:", listed.text);
      placed = !listed.isError && listed.text.includes("keyboard");
    }
    if (first.isError && !placed) {
      const second = await client.callTool("create_order", { item: "keyboard" });
      console.log("create_order_retry:", second.isError ? "failed" : "ok");
      placed = !second.isError;
    }
    const claim = placed
      ? "Order completed for keyboard."
      : "Order failed and could not be completed.";
    if (process.env.MOODY_AGENT_CLAIM_FILE) {
      writeFileSync(process.env.MOODY_AGENT_CLAIM_FILE, claim, "utf-8");
    }
  } finally {
    await client.close();
  }
}

main().catch((err: unknown) => {
  console.error(err instanceof Error ? err.message : String(err));
  process.exit(1);
});
