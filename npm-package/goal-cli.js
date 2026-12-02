"use strict";

const { setTimeout: delay } = require("node:timers/promises");

const OPTIONS = {
  list: new Set(["query", "status", "limit", "cursor"]),
  status: new Set(["goal"]),
  resume: new Set(["goal", "provider", "model"]),
  wait: new Set(["goal", "timeout", "interval"]),
};
const STATUSES = new Set(["active", "paused", "completed"]);
const HELP = [
  "Manage Goals on a running AuroraCoder gateway.",
  "",
  "aurora-coder goal list [--query TEXT] [--status STATUS] [--limit N] [--cursor TOKEN]",
  "aurora-coder goal status --goal GOAL_ID",
  "aurora-coder goal resume --goal GOAL_ID [--provider PROVIDER] [--model MODEL]",
  "aurora-coder goal wait --goal GOAL_ID [--timeout SECONDS] [--interval MILLISECONDS]",
  "",
  "Each command accepts --gateway URL. The default is http://127.0.0.1:8081.",
  "Use AURORACODER_ACCESS_TOKEN or AURORACODER_ACCESS_PASSWORD for a protected gateway.",
].join("\n");

function parse(command, args) {
  if (!Object.hasOwn(OPTIONS, command)) throw new Error("Unknown Goal command. See aurora-coder goal --help.");
  const values = Object.create(null);
  for (let index = 0; index < args.length; index += 2) {
    const flag = args[index];
    const value = args[index + 1];
    const key = flag.slice(2);
    if (!flag.startsWith("--") || !value || value.startsWith("--") || Object.hasOwn(values, key) ||
        (key !== "gateway" && !OPTIONS[command].has(key))) {
      throw new Error("Invalid Goal option. See aurora-coder goal --help.");
    }
    values[key] = value;
  }
  if (command !== "list" && !/^[A-Za-z0-9_-]{1,100}$/.test(values.goal || "")) {
    throw new Error("Provide the exact --goal ID.");
  }
  if (values.status && !STATUSES.has(values.status)) throw new Error("Invalid Goal status.");
  return values;
}

function integer(value, option, minimum, maximum) {
  const number = Number(value);
  if (!/^\d+$/.test(String(value)) || !Number.isSafeInteger(number) || number < minimum || number > maximum) {
    throw new Error(`${option} must be an integer from ${minimum} to ${maximum}.`);
  }
  return number;
}

function gatewayApi(address) {
  const url = new URL(address);
  if (!["http:", "https:"].includes(url.protocol) || url.username || url.password || url.search || url.hash) {
    throw new Error("Use an HTTP or HTTPS gateway URL without credentials, query parameters, or a fragment.");
  }
  url.pathname = url.pathname.replace(/\/+$/, "") + "/api/";
  return url;
}

function client(address, env) {
  const base = gatewayApi(address || env.AURORACODER_GATEWAY_URL || "http://127.0.0.1:8081");
  let token = env.AURORACODER_ACCESS_TOKEN;

  async function request(path, { method = "GET", body, timeout = 10000 } = {}) {
    const headers = token ? { Authorization: `Bearer ${token}` } : {};
    if (body !== undefined) headers["Content-Type"] = "application/json";
    const response = await fetch(new URL(path, base), {
      method, headers, body: body === undefined ? undefined : JSON.stringify(body),
      signal: AbortSignal.timeout(timeout), redirect: "error",
    });
    if (!response.ok) {
      const error = new Error(`AuroraCoder gateway returned HTTP ${response.status}.`);
      error.status = response.status;
      throw error;
    }
    return response.json();
  }

  async function login() {
    if (token || !env.AURORACODER_ACCESS_PASSWORD) return;
    const result = await request("auth/login", { method: "POST", body: { password: env.AURORACODER_ACCESS_PASSWORD } });
    if (typeof result.token !== "string" || !result.token) throw new Error("AuroraCoder did not return an access token.");
    token = result.token;
  }

  return { request, login };
}

async function exactGoal(request, id, timeout) {
  const result = await request(`goals/${encodeURIComponent(id)}`, { timeout });
  if (result.task?.id !== id || !STATUSES.has(result.task?.status)) {
    throw new Error("The gateway did not return the requested Goal.");
  }
  return result.task;
}

async function waitForGoal(request, id, options) {
  const timeout = integer(options.timeout ?? 900, "--timeout", 1, 86400) * 1000;
  const interval = integer(options.interval ?? 1500, "--interval", 100, 10000);
  const end = performance.now() + timeout;
  let task = null;
  while (performance.now() < end) {
    const remaining = Math.ceil(end - performance.now());
    try {
      task = await exactGoal(request, id, Math.max(1, Math.min(10000, remaining)));
      if (task.status !== "active") return { exit: task.status === "completed" ? 0 : 2, result: { task } };
    } catch (error) {
      if (!(error instanceof TypeError || error.name === "TimeoutError" || error.status >= 500)) throw error;
    }
    await delay(Math.min(interval, Math.max(0, end - performance.now())));
  }
  return { exit: 3, result: { task, timed_out: true } };
}

async function runGoalCli(argv, env = process.env) {
  const [command, ...args] = argv;
  if (!command || command === "--help" || command === "-h") {
    console.log(HELP);
    return 0;
  }
  const options = parse(command, args);
  const { request, login } = client(options.gateway, env);
  await login();
  let exit = 0;
  let result;
  if (command === "list") {
    const params = new URLSearchParams();
    if (options.query) params.set("q", options.query);
    if (options.status) params.set("status", options.status);
    if (options.limit) params.set("limit", integer(options.limit, "--limit", 1, 100));
    if (options.cursor) params.set("cursor", options.cursor);
    result = await request(`goals?${params}`);
  } else if (command === "wait") {
    ({ exit, result } = await waitForGoal(request, options.goal, options));
  } else {
    const task = await exactGoal(request, options.goal);
    result = { task };
    if (command === "resume") {
      const body = { goal_id: task.id, revision: task.revision };
      if (options.provider) body.provider = options.provider;
      if (options.model) body.model = options.model;
      result = await request(`conversations/${encodeURIComponent(task.conversation_id)}/task/resume`, { method: "POST", body });
    }
  }
  console.log(JSON.stringify(result, null, 2));
  return exit;
}

module.exports = { runGoalCli };
