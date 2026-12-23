const { spawn } = require("node:child_process");

const REQUEST_TIMEOUT_MS = 30_000;
const RESOLVE_QUERY = "Google Gen AI Python SDK google-genai Function Calling documentation";
const DOCS_QUERY =
  "Python google-genai SDK Function Calling: function declarations and calls, extracting response.candidates[0].content.parts, and preserving thought signatures across function-call turns.";

const isWindows = process.platform === "win32";
const command = isWindows ? process.env.ComSpec || "cmd.exe" : "npx";
const args = isWindows
  ? ["/d", "/s", "/c", "npx -y @upstash/context7-mcp"]
  : ["-y", "@upstash/context7-mcp"];

const server = spawn(command, args, {
  stdio: ["pipe", "pipe", "pipe"],
  windowsHide: true,
});

let stdoutBuffer = "";
let stderrBuffer = "";
let nextId = 0;
const pending = new Map();

server.stdout.setEncoding("utf8");
server.stdout.on("data", (chunk) => {
  stdoutBuffer += chunk;
  let newlineIndex;
  while ((newlineIndex = stdoutBuffer.indexOf("\n")) !== -1) {
    const line = stdoutBuffer.slice(0, newlineIndex).trim();
    stdoutBuffer = stdoutBuffer.slice(newlineIndex + 1);
    if (!line) continue;

    let message;
    try {
      message = JSON.parse(line);
    } catch {
      continue;
    }

    if (!pending.has(message.id)) continue;
    const { resolve, reject, timer } = pending.get(message.id);
    clearTimeout(timer);
    pending.delete(message.id);
    if (message.error) {
      reject(new Error(message.error.message || JSON.stringify(message.error)));
    } else {
      resolve(message.result);
    }
  }
});

server.stderr.setEncoding("utf8");
server.stderr.on("data", (chunk) => {
  stderrBuffer = `${stderrBuffer}${chunk}`.slice(-4_000);
});

server.on("error", (error) => {
  for (const request of pending.values()) {
    clearTimeout(request.timer);
    request.reject(error);
  }
  pending.clear();
});

server.on("exit", (code, signal) => {
  for (const request of pending.values()) {
    clearTimeout(request.timer);
    request.reject(
      new Error(
        `Context7 server exited before responding (code=${code}, signal=${signal}).${stderrBuffer ? `\n${stderrBuffer}` : ""}`,
      ),
    );
  }
  pending.clear();
});

function sendRequest(method, params) {
  const id = ++nextId;
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      pending.delete(id);
      reject(
        new Error(
          `Timed out waiting for ${method}.${stderrBuffer ? `\n${stderrBuffer}` : ""}`,
        ),
      );
    }, REQUEST_TIMEOUT_MS);

    pending.set(id, { resolve, reject, timer });
    server.stdin.write(
      `${JSON.stringify({ jsonrpc: "2.0", id, method, params })}\n`,
      (error) => {
        if (!error) return;
        clearTimeout(timer);
        pending.delete(id);
        reject(error);
      },
    );
  });
}

function sendNotification(method, params) {
  server.stdin.write(`${JSON.stringify({ jsonrpc: "2.0", method, params })}\n`);
}

function getText(result) {
  const contentText = (result?.content || [])
    .filter((item) => item.type === "text" && typeof item.text === "string")
    .map((item) => item.text);
  const structuredText = result?.structuredContent
    ? [JSON.stringify(result.structuredContent)]
    : [];
  return [...contentText, ...structuredText].join("\n");
}

function extractLibraryId(result) {
  const text = getText(result);
  const labeled = text.match(
    /(?:Context7-compatible library ID|library(?:\s|_)?id)\s*[:=]\s*(\/[A-Za-z0-9._~/-]+)/i,
  );
  if (labeled) return labeled[1].replace(/[),.;]+$/, "");

  const candidates = [...text.matchAll(/\/[A-Za-z0-9._~-]+(?:\/[A-Za-z0-9._~-]+)+/g)]
    .map((match) => match[0].replace(/[),.;]+$/, ""));
  return candidates.find((id) => /google|genai/i.test(id)) || candidates[0] || null;
}

async function callTool(name, argsObject) {
  const result = await sendRequest("tools/call", {
    name,
    arguments: argsObject,
  });
  if (result?.isError) {
    throw new Error(`${name} failed: ${getText(result) || "tool returned isError"}`);
  }
  return result;
}

async function main() {
  const initialized = await sendRequest("initialize", {
    protocolVersion: "2024-11-05",
    capabilities: {},
    clientInfo: { name: "context7-smoke-test", version: "1.0.0" },
  });
  sendNotification("notifications/initialized", {});

  const listed = await sendRequest("tools/list", {});
  const toolNames = (listed?.tools || []).map((tool) => tool.name);
  if (!toolNames.includes("resolve-library-id") || !toolNames.includes("query-docs")) {
    throw new Error(
      `Context7 connected but required tools are missing. Exposed tools: ${toolNames.join(", ") || "none"}`,
    );
  }

  const resolution = await callTool("resolve-library-id", {
    libraryName: "google-genai Python SDK",
    query: RESOLVE_QUERY,
  });
  const libraryId = extractLibraryId(resolution);
  if (!libraryId) {
    throw new Error(`Context7 returned no recognizable library ID. Response: ${getText(resolution)}`);
  }

  const docs = await callTool("query-docs", {
    libraryId,
    query: DOCS_QUERY,
  });
  const docsText = getText(docs);
  if (!docsText.trim()) {
    throw new Error(`Context7 query-docs returned no text for ${libraryId}.`);
  }

  console.log(`Context7 MCP: connected (${initialized?.protocolVersion || "protocol negotiated"})`);
  console.log(`Resolved Google Gen AI SDK library ID: ${libraryId}`);
  console.log(`Function Calling documentation retrieved (${docsText.length} characters).`);
  console.log(`Documentation excerpt: ${docsText.replace(/\s+/g, " ").slice(0, 500)}`);
}

main()
  .catch((error) => {
    console.error(`Context7 smoke test failed: ${error.message}`);
    process.exitCode = 1;
  })
  .finally(() => {
    server.stdin.end();
    const shutdownTimer = setTimeout(() => server.kill(), 1_000);
    shutdownTimer.unref();
  });
