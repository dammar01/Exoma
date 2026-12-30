// Native omp host extension for Exoma. Managed by Exoma; do not edit by hand.
// Unlike the skill files, this extension is the enforcement boundary: omp's tool_call
// event can block a model-issued native tool call before execution.
import { spawnSync } from "node:child_process";

const PYTHON = {{PYTHON_JSON}};
const HOOK = {{HOOK_JSON}};

function call(event, payload) {
  try {
    const run = spawnSync(PYTHON, [HOOK, event], {
      input: JSON.stringify(payload), encoding: "utf8", timeout: 30000, windowsHide: true,
    });
    if (run.status !== 0 || !run.stdout) return {};
    const parsed = JSON.parse(run.stdout);
    return parsed && typeof parsed === "object" ? parsed : {};
  } catch {
    // A broken extension cannot safely invent a refusal; omp remains usable and the
    // contract tells the operator that native enforcement is unavailable.
    return {};
  }
}

function sessionId(ctx) {
  try { return ctx.sessionManager?.getSessionId?.(); } catch { return undefined; }
}

function cwd(ctx) {
  return ctx.cwd || process.cwd();
}

export default function exoma(pi) {
  pi.setLabel("Exoma host gates");
  const inputSessions = new Set();

  pi.on("session_start", (_event, ctx) => {
    const sid = sessionId(ctx);
    if (!sid || process.env.WORKFLOW_AGENT_ROLE === "second_agent") return;
    inputSessions.delete(sid);
    call("SessionStart", { session_id: sid, cwd: cwd(ctx) });
  });

  pi.on("input", (event, ctx) => {
    if (process.env.WORKFLOW_AGENT_ROLE === "second_agent") return;
    const sid = sessionId(ctx);
    if (!sid || !event || typeof event.text !== "string") return;
    call("UserPromptSubmit", { session_id: sid, cwd: cwd(ctx), prompt: event.text });
    inputSessions.add(sid);
  });

  pi.on("before_agent_start", (event, ctx) => {
    if (process.env.WORKFLOW_AGENT_ROLE === "second_agent") return;
    const sid = sessionId(ctx);
    if (!sid) return;
    const payload = { session_id: sid, cwd: cwd(ctx) };
    // Print can skip input. A null skill still starts a turn; expanded text is never consent.
    if (event.reason === "prompt" && !inputSessions.delete(sid) && (ctx.mode === "print" || ctx.mode === "json")) {
      const prompt = event.prompt ?? "";
      const skill = /^\s*\/skill:exoma-([a-z][a-z0-9-]*)(?=\s|$)/i.exec(prompt)
        ?? /^\[IMPORTANT: User invoked the "exoma-([a-z][a-z0-9-]*)" skill;/.exec(prompt);
      payload.print_skill = skill ? skill[1].toLowerCase() : null;
    }
    const result = call("System", payload);
    if (!result.context) return;
    const base = typeof event.systemPrompt === "string" ? event.systemPrompt : "";
    return { systemPrompt: base ? base + "\n\n" + result.context : result.context };
  });

  pi.on("tool_call", (event, ctx) => {
    if (process.env.WORKFLOW_AGENT_ROLE === "second_agent") return;
    const sid = sessionId(ctx);
    if (!sid || !event || typeof event.toolName !== "string") return;
    const result = call("PreToolUse", {
      session_id: sid,
      cwd: cwd(ctx),
      tool_name: event.toolName,
      tool_input: event.input && typeof event.input === "object" ? event.input : {},
    });
    if (result.deny) return { block: true, reason: String(result.deny) };
    if (result.warn) return { additionalContext: String(result.warn) };
  });
}
