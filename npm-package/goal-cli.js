"use strict";

const { setTimeout: delay } = require("node:timers/promises");
const { randomUUID } = require("node:crypto");

const OPTIONS = {
  create: new Set(["objective", "criterion", "chat"]),
  list: new Set(["query", "status", "limit", "cursor"]),
  status: new Set(["goal"]),
  resume: new Set(["goal", "provider", "model"]),
  pause: new Set(["goal"]),
  wait: new Set(["goal", "timeout", "interval"]),
  activity: new Set(["goal", "cursor", "limit"]),
  steer: new Set(["goal", "message", "receipt", "chat", "run"]),
  direction: new Set(["goal", "receipt"]),
};
const STATUSES = new Set(["active", "paused", "completed"]);
const UUID = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
const HELP = [
  "Manage Goals on a running AuroraCoder gateway.",
  "",
  "aurora-coder goal create --objective TEXT [--criterion TEXT ...] [--chat UUID]",
  "aurora-coder goal list [--query TEXT] [--status STATUS] [--limit N] [--cursor TOKEN]",
  "aurora-coder goal status --goal GOAL_ID",
  "aurora-coder goal resume --goal GOAL_ID [--provider PROVIDER] [--model MODEL]",
  "aurora-coder goal pause --goal GOAL_ID",
  "aurora-coder goal wait --goal GOAL_ID [--timeout SECONDS] [--interval MILLISECONDS]",
  "aurora-coder goal activity --goal GOAL_ID [--cursor TOKEN] [--limit N]",
  "aurora-coder goal steer --goal GOAL_ID --message TEXT",
  "aurora-coder goal direction --goal GOAL_ID --receipt RECEIPT_ID",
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
    if (!flag.startsWith("--") || !value || value.startsWith("--") || (key !== "criterion" && Object.hasOwn(values, key)) ||
        (key !== "gateway" && !OPTIONS[command].has(key))) {
      throw new Error("Invalid Goal option. See aurora-coder goal --help.");
    }
    if (key === "criterion") (values.criterion ??= []).push(value.trim());
    else values[key] = value;
  }
  if (command !== "list" && command !== "create" && !/^[A-Za-z0-9_-]{1,100}$/.test(values.goal || "")) {
    throw new Error("Provide the exact --goal ID.");
  }
  if (values.status && !STATUSES.has(values.status)) throw new Error("Invalid Goal status.");
  if (command === "create") {
    values.objective = (values.objective || "").trim();
    values.criterion = [...new Set(values.criterion || [])];
    if (!values.objective || Array.from(values.objective).length > 3000 || values.criterion.length > 20 ||
        values.criterion.some(item => !item || Array.from(item).length > 500)) {
      throw new Error("Give a Goal objective of up to 3000 characters and at most 20 nonempty criteria.");
    }
    if (values.chat && !UUID.test(values.chat)) throw new Error("Use a UUID for the Goal creation address.");
    if (values.chat) values.chat = values.chat.toLowerCase();
  }
  if ((values.receipt || command === "direction") && !UUID.test(values.receipt || "")) {
    throw new Error("Provide a valid --receipt UUID.");
  }
  if (command === "steer" && (!values.message?.trim() || ((values.receipt || values.chat || values.run) &&
      !(UUID.test(values.receipt || "") && UUID.test(values.run || "") && /^[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}$/.test(values.chat || ""))))) {
    throw new Error("Steer requires --message. To retry, also provide the original --receipt, --chat, and --run.");
  }
  if (values.receipt) values.receipt = values.receipt.toLowerCase();
  if (values.run) values.run = values.run.toLowerCase();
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
  const suppliedToken = env.AURORACODER_ACCESS_TOKEN;
  const password = env.AURORACODER_ACCESS_PASSWORD;
  if ((suppliedToken || password) && base.protocol === "http:" &&
      !["localhost", "127.0.0.1", "[::1]"].includes(base.hostname)) {
    throw new Error("A gateway with credentials requires HTTPS or a local HTTP address.");
  }
  let token = suppliedToken;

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

  async function login(timeout) {
    if (token || !password) return;
    const result = await request("auth/login", { method: "POST", body: { password }, timeout });
    if (typeof result.token !== "string" || !result.token) throw new Error("AuroraCoder did not return an access token.");
    token = result.token;
  }

  async function readDuringWait(path, { timeout }) {
    const deadline = performance.now() + timeout;
    const remaining = () => Math.max(1, Math.ceil(deadline - performance.now()));
    await login(remaining());
    try {
      return await request(path, { timeout: remaining() });
    } catch (error) {
      if (error.status !== 401 || suppliedToken || !password) throw error;
      token = undefined;
      await login(remaining());
      return request(path, { timeout: remaining() });
    }
  }

  return { request, login, readDuringWait };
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

async function readDirection(request, goal, receipt) {
  const direction = await request(`goals/${encodeURIComponent(goal)}/directions/${encodeURIComponent(receipt)}`);
  if (direction.goal_id !== goal || direction.receipt !== receipt) throw new Error("The gateway returned a different receipt.");
  return direction;
}

async function steerGoal(request, options) {
  const goal = options.goal;
  const receipt = options.receipt || randomUUID();
  let chat = options.chat;
  let run = options.run;
  if (!chat) {
    const task = await exactGoal(request, goal);
    if (task.status !== "active" || !UUID.test(task.active_run_id || "")) throw new Error("The Goal has no active run accepting directions.");
    chat = task.conversation_id;
    run = task.active_run_id;
  }
  const body = { goal_id: goal, expected_run_id: run, receipt, message: options.message };
  try {
    const accepted = await request(`conversations/${encodeURIComponent(chat)}/task/steering`, { method: "POST", body });
    if (accepted.receipt !== receipt) throw new Error("The gateway did not acknowledge this receipt.");
    return { goal_id: goal, receipt, accepted_conversation_id: chat, accepted_run_id: run };
  } catch (error) {
    if (error.status && error.status < 500) throw error;
    if (!options.receipt) {
      const saved = await readDirection(request, goal, receipt).catch(() => null);
      if (saved?.accepted_conversation_id === chat && saved.accepted_run_id === run) return saved;
    }
    throw new Error(`Could not confirm this direction. Retry with --goal ${goal} --receipt ${receipt} --chat ${chat} --run ${run} and the same --message.`);
  }
}

async function runGoalCli(argv, env = process.env) {
  const [command, ...args] = argv;
  if (!command || command === "--help" || command === "-h") {
    console.log(HELP);
    return 0;
  }
  const options = parse(command, args);
  const { request, login, readDuringWait } = client(options.gateway, env);
  if (command !== "wait") await login();
  let exit = 0;
  let result;
  if (command === "create") {
    const chat = options.chat || randomUUID();
    try {
      result = await request(`conversations/${chat}/task?create_only=true`, {
        method: "PUT", body: { objective: options.objective, criteria: options.criterion },
      });
      if (!result.task?.id) throw new Error("The gateway did not confirm a Goal.");
    } catch (error) {
      if (error.status && error.status < 500) throw error;
      throw new Error(`Could not confirm the saved Goal. Retry with --chat ${chat} and the same objective and criteria.`);
    }
  } else if (command === "list") {
    const params = new URLSearchParams();
    if (options.query) params.set("q", options.query);
    if (options.status) params.set("status", options.status);
    if (options.limit) params.set("limit", integer(options.limit, "--limit", 1, 100));
    if (options.cursor) params.set("cursor", options.cursor);
    result = await request(`goals?${params}`);
  } else if (command === "wait") {
    ({ exit, result } = await waitForGoal(readDuringWait, options.goal, options));
  } else if (command === "activity") {
    const params = new URLSearchParams();
    if (options.limit) params.set("limit", integer(options.limit, "--limit", 1, 100));
    if (options.cursor) params.set("cursor", options.cursor);
    result = await request(`goals/${encodeURIComponent(options.goal)}/activity?${params}`);
  } else if (command === "steer") {
    result = await steerGoal(request, options);
  } else if (command === "direction") {
    result = await readDirection(request, options.goal, options.receipt);
  } else {
    const task = await exactGoal(request, options.goal);
    result = { task };
    if (command === "resume") {
      const body = { goal_id: task.id, revision: task.revision };
      if (options.provider) body.provider = options.provider;
      if (options.model) body.model = options.model;
      result = await request(`conversations/${encodeURIComponent(task.conversation_id)}/task/resume`, { method: "POST", body });
    } else if (command === "pause" && task.status !== "paused") {
      if (task.status !== "active") throw new Error("Only an active Goal can be paused.");
      const body = { conversation_id: task.conversation_id, revision: task.revision, expected_run_id: task.active_run_id ?? null };
      result = await request(`goals/${encodeURIComponent(task.id)}/pause`, { method: "POST", body });
      if (result.task?.id !== task.id || result.task.status !== "paused") throw new Error("The gateway did not confirm the paused Goal.");
    }
  }
  console.log(JSON.stringify(result, null, 2));
  return exit;
}

module.exports = { runGoalCli };
