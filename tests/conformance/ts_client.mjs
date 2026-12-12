// Drive a umcp fixture server with the official MCP TypeScript SDK.
//
// Usage:
//   node ts_client.mjs stdio <revision> <server-python> <sync|async>
//   node ts_client.mjs http  <revision> <url>
//
// Set NODE_PATH to a node_modules directory containing @modelcontextprotocol/sdk.
// Prints one JSON object with the observed results; exits non-zero on failure.

import { createRequire } from "node:module";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const require = createRequire(join(process.env.NODE_PATH || process.cwd(), "noop.js"));
const sdk = (path) => import(require.resolve(`@modelcontextprotocol/sdk/${path}`));
const { Client } = await sdk("client/index.js");
const { StdioClientTransport } = await sdk("client/stdio.js");
const { StreamableHTTPClientTransport } = await sdk("client/streamableHttp.js");
const { ElicitRequestSchema, ToolListChangedNotificationSchema } = await sdk("types.js");

const ORDER = ["2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"];
const atLeast = (version, minimum) => ORDER.indexOf(version) >= ORDER.indexOf(minimum);
const fixture = join(dirname(fileURLToPath(import.meta.url)), "fixture_server.py");

const [transportName, revision, target, mode] = process.argv.slice(2);
const transport = transportName === "stdio"
  ? new StdioClientTransport({ command: target, args: [fixture, mode], stderr: "ignore" })
  : new StreamableHTTPClientTransport(new URL(target), {
      reconnectionOptions: { initialReconnectionDelay: 50, maxReconnectionDelay: 500, reconnectionDelayGrowFactor: 1.5, maxRetries: 5 },
    });

// The SDK always proposes its newest revision; pin the one under test.
const send = transport.send.bind(transport);
transport.send = (message, options) => {
  if (message.method === "initialize") message.params.protocolVersion = revision;
  return send(message, options);
};

const failures = [];
const observed = {};
const check = (condition, label) => { if (!condition) failures.push(label); };

let listChanged = 0;
const client = new Client({ name: "umcp-conformance", version: "1.0.0" }, { capabilities: { elicitation: { form: {} } } });
client.setNotificationHandler(ToolListChangedNotificationSchema, () => { listChanged += 1; });
const elicited = [];
client.setRequestHandler(ElicitRequestSchema, async (request) => {
  elicited.push({ message: request.params.message, mode: request.params.mode ?? null });
  return { action: "accept", content: { name: "Ada", ok: true } };
});
const waitFor = async (predicate, ms = 5000) => {
  const deadline = Date.now() + ms;
  while (!predicate() && Date.now() < deadline) await new Promise((r) => setTimeout(r, 25));
  return predicate();
};
const rpcCode = async (promise) => {
  try { await promise; return null; } catch (error) { return error.code ?? String(error); }
};

try {
  await client.connect(transport);
  observed.protocolVersion = transport.protocolVersion ?? null; // HTTP only
  if (transportName === "http") check(observed.protocolVersion === revision, "negotiated revision");
  check(client.getServerVersion()?.name !== undefined, "serverInfo");

  const tools = Object.fromEntries((await client.listTools()).tools.map((tool) => [tool.name, tool]));
  check(["add", "fail", "announce", "linked"].every((name) => name in tools), "tools/list");
  check(tools.linked.title === "Linked report", "tool title");
  check(tools.add.outputSchema?.type === "object", "outputSchema is an object");

  const added = await client.callTool({ name: "add", arguments: { a: 2, b: 3 } });
  observed.add = { text: added.content[0].text, structured: added.structuredContent };
  check(added.content[0].text === "5" && added.structuredContent?.result === 5, "tools/call result");

  for (const [name, args] of [["add", { a: 1 }], ["fail", {}]]) {
    if (atLeast(revision, "2025-11-25")) {
      const result = await client.callTool({ name, arguments: args });
      observed[`${name}-error`] = { isError: result.isError, text: result.content[0].text };
      check(result.isError === true, `${name} failure as isError`);
    } else {
      const code = await rpcCode(client.callTool({ name, arguments: args }));
      observed[`${name}-error`] = { code };
      check(code === -32602, `${name} failure before 2025-11-25`);
    }
  }
  observed["unknown-tool"] = await rpcCode(client.callTool({ name: "missing", arguments: {} }));
  check(observed["unknown-tool"] === -32602, "unknown tool code");

  const linked = await client.callTool({ name: "linked", arguments: {} });
  observed.linked = linked.content.map((item) => item.type);
  check(linked.content[1].type === (atLeast(revision, "2025-06-18") ? "resource_link" : "text"), "resource link by revision");

  const prompt = await client.getPrompt({ name: "greet", arguments: { name: "Ada" } });
  check(prompt.messages[0].content.text.includes("Hello, Ada"), "prompts/get");
  const report = (await client.listResources()).resources.find((resource) => resource.name === "report");
  check((await client.readResource({ uri: report.uri })).contents[0].text === "all good", "resources/read");
  await client.ping();

  if (transportName === "http") {
    // The GET stream opens asynchronously after initialize.
    await new Promise((r) => setTimeout(r, 300));
  }
  await client.callTool({ name: "announce", arguments: {} });
  check(await waitFor(() => listChanged >= 1), "server notification delivered");

  const confirmed = (await client.callTool({ name: "confirm", arguments: {} })).content[0].text;
  observed.elicitation = { result: confirmed, requests: elicited };
  if (atLeast(revision, "2025-06-18")) {
    const answer = JSON.parse(confirmed);
    check(answer.action === "accept" && answer.content.name === "Ada" && answer.content.ok === true, "form elicitation round trip");
    check(elicited.length === 1 && elicited[0].message === "Please confirm", "elicitation request");
  } else {
    check(confirmed === "unsupported" && elicited.length === 0, "no elicitation before 2025-06-18");
  }

  if (transportName === "http") {
    // The server closes the GET stream and notifies while it is down; the SDK
    // reconnects with Last-Event-ID and must receive the missed event by replay.
    const before = listChanged;
    const dropped = await client.callTool({ name: "drop_stream", arguments: {} });
    check(dropped.content[0].text === "dropped", "drop_stream");
    observed.resumed = await waitFor(() => listChanged > before);
    check(observed.resumed, "missed event replayed after reconnection");
  }
} catch (error) {
  failures.push(`exception: ${error?.stack ?? error}`);
} finally {
  observed.failures = failures;
  await client.close().catch(() => {});
}
console.log(JSON.stringify(observed));
process.exit(failures.length ? 1 : 0);
