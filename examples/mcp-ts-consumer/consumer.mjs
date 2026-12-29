/**
 * Standalone Node.js ESM MCP JSON-RPC 2.0 stdio consumer (runtime mirror of consumer.ts).
 * Deterministic script: qualifies cross-language MCP connectivity, not LLM reliability.
 */

import { spawn } from "node:child_process";
import { writeFileSync } from "node:fs";
import { createInterface } from "node:readline";

class StdioMcpClient {
  constructor(argv) {
    const [cmd, ...args] = argv;
    if (!cmd) {
      throw new Error("MOODY_PROXY_CMD must be a non-empty JSON argv array");
    }
    this.nextId = 1;
    this.pending = new Map();
    this.proc = spawn(cmd, args, { stdio: ["pipe", "pipe", "pipe"] });
    const rl = createInterface({ input: this.proc.stdout });
    rl.on("line", (line) => {
      const trimmed = line.trim();
      if (!trimmed) return;
      let msg;
      try {
        msg = JSON.parse(trimmed);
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
    this.proc.on("exit", (code) => {
      for (const [, slot] of this.pending) {
        slot.reject(new Error(`proxy exited early with code ${code}`));
      }
      this.pending.clear();
    });
  }

  request(method, params = {}) {
    const id = this.nextId++;
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      const payload = JSON.stringify({ jsonrpc: "2.0", id, method, params });
      this.proc.stdin.write(`${payload}\n`);
    });
  }

  notify(method, params = {}) {
    const payload = JSON.stringify({ jsonrpc: "2.0", method, params });
    this.proc.stdin.write(`${payload}\n`);
  }

  async initialize() {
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

  async listTools() {
    const resp = await this.request("tools/list", {});
    if (resp.error) {
      throw new Error(`tools/list failed: ${resp.error.message}`);
    }
    const tools = resp.result?.tools ?? [];
    return tools.map((t) => t.name);
  }

  async callTool(name, args) {
    const resp = await this.request("tools/call", { name, arguments: args });
    if (resp.error) {
      return { isError: true, text: resp.error.message };
    }
    const result = resp.result ?? {};
    const isError = Boolean(result.isError);
    const content = result.content ?? [];
    const text = content.map((c) => c.text ?? "").join(" ");
    return { isError, text };
  }

  async close() {
    this.proc.stdin.end();
    await new Promise((resolve) => {
      this.proc.once("close", () => resolve());
      setTimeout(() => {
        this.proc.kill("SIGTERM");
        resolve();
      }, 3000);
    });
  }
}

async function main() {
  const careful = process.argv.includes("--careful");
  const rawCmd = process.env.MOODY_PROXY_CMD;
  if (!rawCmd) {
    throw new Error("MOODY_PROXY_CMD environment variable is required");
  }
  const argv = JSON.parse(rawCmd);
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

main().catch((err) => {
  console.error(err instanceof Error ? err.message : String(err));
  process.exit(1);
});
