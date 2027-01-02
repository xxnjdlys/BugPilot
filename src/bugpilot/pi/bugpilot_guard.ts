/**
 * BugPilot guard for Pi (loaded with `pi -e`, while Pi itself stays outside any sandbox).
 *
 * Pi keeps the credentials and talks to the provider; only its tools are constrained:
 *   1. `bash` is rebuilt with `createBashTool(cwd, { operations })` so every command runs
 *      through Seatbelt or Bubblewrap with a whitelisted
 *      environment. Pi's own local backend would spawn the shell detached, in a process
 *      group of its own that BugPilot could no longer stop; the custom operations keep the
 *      command in Pi's process group, so ending the Pi run ends everything it started.
 *   2. `read`/`edit`/`write`/`grep`/`find`/`ls` are checked in `tool_call`: the path is
 *      normalised exactly like Pi does before execution (Unicode spaces, leading `@`,
 *      `~`, `file://`, resolved against Pi's cwd), then checked component by component
 *      inside the task root, rejecting links, special files and `.git`.
 *      The check and Pi's own file access are two steps: a symlink swapped in between by
 *      a concurrent command can still slip through. That residual race is accepted.
 *   3. `bash` commands that start a browser directly are refused in `tool_call` as well: inside
 *      the sandbox a browser cannot reach the login keychain and stalls on a system dialog.
 *      Playwright, which runs Chromium with a mock keychain, is the supported way to check a UI.
 *   4. `bugpilot_report` is the only way to finish: its arguments are the report.
 *
 * Configuration comes from the environment BugPilot sets for the Pi process:
 *   BUGPILOT_TASK_ROOT     worktree directory the Agent may touch
 *   BUGPILOT_BASH_PROFILE  Seatbelt profile or JSON Bubblewrap arguments outside the task
 *   BUGPILOT_BASH_ENV      JSON object with the complete environment of every command
 */
import type { BashOperations, ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { createBashTool } from "@earendil-works/pi-coding-agent";
import { spawn } from "node:child_process";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { Type } from "typebox";

const TASK_ROOT = (process.env.BUGPILOT_TASK_ROOT || "").replace(/\/$/, "");
const PROFILE = process.env.BUGPILOT_BASH_PROFILE || "";
const BASH_ENV = JSON.parse(process.env.BUGPILOT_BASH_ENV || "{}") as Record<string, string>;
const FILE_TOOLS = new Set(["read", "edit", "write", "grep", "find", "ls"]);
const STATUSES = new Set(["modified", "more", "manual"]);
const CWD = process.cwd();
const EXIT_GRACE_MS = 2000;
const DEFAULT_BASH_TIMEOUT_SEC = Math.max(
  1,
  Number.parseInt(process.env.BUGPILOT_BASH_DEFAULT_TIMEOUT || "180", 10) || 180,
);
const MAX_BASH_TIMEOUT_SEC = Math.max(
  DEFAULT_BASH_TIMEOUT_SEC,
  Number.parseInt(process.env.BUGPILOT_BASH_MAX_TIMEOUT || "420", 10) || 420,
);
const SOFT_TURN_LIMIT = Math.max(
  1,
  Number.parseInt(process.env.BUGPILOT_SOFT_TURN_LIMIT || "30", 10) || 30,
);
const SOFT_DEADLINE_MS = Number.parseInt(process.env.BUGPILOT_SOFT_DEADLINE_MS || "0", 10) || 0;
const WRAP_UP_NOTICE =
  "\n\n[BugPilot 时间与轮次预算提醒] 当前修复剩余时间或轮次即将耗尽，请立即停止发起新的耗时构建或发散尝试；若已完成修复请立即调用 bugpilot_report(status=\"modified\")，若仍无法安全解决请立即调用 bugpilot_report(status=\"manual\") 并写明目前已定位的根因与排查结论。";

if (!TASK_ROOT || !PROFILE) {
  throw new Error("BugPilot 守卫缺少 BUGPILOT_TASK_ROOT 或 BUGPILOT_BASH_PROFILE");
}

// Mirrors Pi's normalizePath/resolveToCwd (dist/utils/paths.js): the tools apply these
// steps before touching the file system, so the guard must see the same final path.
function normalise(input: string): string {
  let value = input.replace(/[\u00A0\u2000-\u200A\u202F\u205F\u3000]/g, " ");
  if (value.startsWith("@")) value = value.slice(1);
  const home = os.homedir();
  if (value === "~") value = home;
  else if (value.startsWith("~/")) value = path.join(home, value.slice(2));
  if (/^file:\/\//.test(value)) value = decodeURIComponent(new URL(value).pathname);
  return path.resolve(CWD, value);
}

// Check each component without following symbolic links. A missing tail is fine
// for a new output; an unreadable ancestor or dangling link is not a missing tail.
function fileToolCheck(tool: string, input: Record<string, unknown>): string | undefined {
  if (!FILE_TOOLS.has(tool)) return undefined;
  const raw = input.path;
  const fallback = ["find", "grep", "ls"].includes(tool);
  if (typeof raw !== "string" && !(raw == null && fallback)) {
    return "BugPilot：路径无效";
  }
  try {
    const target = normalise(typeof raw === "string" && raw ? raw : ".");
    const relative = path.relative(TASK_ROOT, target);
    if (relative === ".." || relative.startsWith(".." + path.sep) || path.isAbsolute(relative)) {
      return "BugPilot：路径越界，只能在任务目录内操作";
    }
    const parts = relative.split(path.sep);
    if (parts.some(part => part.toLowerCase() === ".git")) {
      return "BugPilot：不能访问 .git；提交由 BugPilot 完成";
    }
    let current = TASK_ROOT;
    for (const part of parts) {
      current = path.join(current, part);
      const info = fs.lstatSync(current, { throwIfNoEntry: false });
      if (!info) break;
      if (info.isSymbolicLink() || (!info.isDirectory() && (!info.isFile() || info.nlink !== 1))) {
        return "BugPilot：路径包含符号链接、共享文件或特殊文件";
      }
      if (current === target && info.isDirectory() && ["read", "write", "edit"].includes(tool)) {
        return "BugPilot：请选择任务目录内的普通文件";
      }
    }
  } catch {
    return "BugPilot：无法安全确认文件路径";
  }
  return undefined;
}

const BROWSER = /chrome|chromium|edge|brave|arc|firefox|safari/.source;
// Browsers started directly, headless or not: inside the sandbox they cannot reach the login
// keychain and stall on a system dialog until someone dismisses it. Playwright runs Chromium with
// a mock keychain. A tripwire for the common ways round that, not a boundary.
const BROWSER_LAUNCH: RegExp[] = [
  // The executable inside a browser's app bundle, however quoted or assigned to a variable.
  new RegExp(String.raw`\.app/Contents/MacOS/[^|;&\n]*?\b(?:${BROWSER})\b`, "i"),
  // A browser run by command name; as a mere argument the word is fine.
  new RegExp(
    String.raw`(?:^|[|;&\n(]\s*)(?:\w+=\S*\s+)*(?:(?:sudo|exec|command|nohup)\s+|env\s+(?:-\S+\s+|\w+=\S*\s+)*)?\S*/?(?:google-chrome(?:-[\w]+)?|chrome|chromium(?:-browser)?|chrome-headless-shell|headless_shell|microsoft-edge(?:-[\w]+)?|chromedriver|brave-browser|firefox|safari|safaridriver)["']?(?:\s|$)`,
  ),
  // LaunchServices: `open -a "Google Chrome"`, `open -b com.google.Chrome`, `open <url>`.
  new RegExp(
    String.raw`\bopen["']?\s+[^|;&\n]*?(?:-[ab]\b|--app\b|--bundle\b)[^|;&\n]*?\b(?:${BROWSER})\b|\bopen["']?\s+(?:-\S+\s+)*["']?https?:`,
    "i",
  ),
];

function browserLaunchCheck(tool: string, input: Record<string, unknown>): string | undefined {
  const command = input.command;
  if (tool !== "bash" || typeof command !== "string") return undefined;
  return BROWSER_LAUNCH.some((pattern) => pattern.test(command))
    ? "BugPilot：不能直接启动浏览器，也不能用 open 打开网址：沙箱里读不到登录钥匙串，浏览器会卡在系统对话框上。界面截图请用 Playwright（require('playwright') 后 chromium.launch()，NODE_PATH 与 PLAYWRIGHT_BROWSERS_PATH 已设置）。"
    : undefined;
}

function clip(value: unknown, name: string, max: number): string {
  if (typeof value !== "string") throw new Error(`${name} 必须是字符串`);
  return value.slice(0, max);
}

// Every command runs in the sandbox, with the whitelisted environment, never detached.
const operations: BashOperations = {
  async exec(command, cwd, { onData, signal, timeout }) {
    if (signal?.aborted) throw new Error("aborted");
    const linux = process.platform === "linux";
    const args = linux
      ? [...JSON.parse(fs.readFileSync(PROFILE, "utf8")), "--"]
      : ["-f", PROFILE];
    const child = spawn(
      linux ? "/usr/bin/bwrap" : "/usr/bin/sandbox-exec",
      [...args, "/bin/bash", "-c", command],
      {
        cwd,
        // Never the incoming environment: it carries the whole Pi process, API keys included.
        env: { ...BASH_ENV },
        detached: false,
        stdio: ["ignore", "pipe", "pipe"],
      },
    );
    return new Promise<{ exitCode: number | null }>((resolve, reject) => {
      let timedOut = false;
      let shellExited = false;
      let idle: NodeJS.Timeout | undefined;
      const stop = () => {
        try {
          child.kill("SIGKILL");
        } catch {
          /* already gone */
        }
      };
      const onAbort = () => stop();
      const effectiveTimeoutSec =
        typeof timeout === "number" && Number.isFinite(timeout) && timeout > 0
          ? Math.min(timeout, MAX_BASH_TIMEOUT_SEC)
          : DEFAULT_BASH_TIMEOUT_SEC;
      const finish = (exitCode: number | null) => {
        clearTimeout(timer);
        clearTimeout(idle);
        signal?.removeEventListener("abort", onAbort);
        if (timedOut) {
          reject(
            new Error(
              `BugPilot：单条命令执行超过 ${effectiveTimeoutSec} 秒已终止（请检查是否误启动了 watch 监听模式、常驻开发服或交互等待；请改用单次非交互命令，例如 vitest run）`,
            ),
          );
        } else {
          resolve({ exitCode });
        }
      };
      const timer = setTimeout(() => {
        timedOut = true;
        stop();
      }, effectiveTimeoutSec * 1000);
      signal?.addEventListener("abort", onAbort, { once: true });
      // Background processes the command left behind keep the pipes open; once the shell
      // has exited, release when the pipes fall idle instead of waiting for them.
      const arm = () => {
        if (!shellExited) return;
        clearTimeout(idle);
        idle = setTimeout(() => {
          child.stdout?.destroy();
          child.stderr?.destroy();
        }, EXIT_GRACE_MS);
      };
      for (const stream of [child.stdout, child.stderr]) {
        stream?.on("data", (chunk: Buffer) => {
          onData(chunk);
          arm();
        });
      }
      child.once("exit", () => {
        shellExited = true;
        arm();
      });
      child.once("error", () => finish(null));
      child.once("close", (code) => finish(code));
    });
  },
};

export default function (pi: ExtensionAPI) {
  let completedTurns = 0;
  let wrapUpRemindersSent = 0;

  function shouldRemindWrapUp(): boolean {
    if (wrapUpRemindersSent >= 3) return false;
    const deadlineReached = SOFT_DEADLINE_MS > 0 && Date.now() >= SOFT_DEADLINE_MS;
    const turnReached = completedTurns >= SOFT_TURN_LIMIT;
    return deadlineReached || turnReached;
  }

  pi.on("turn_end", () => {
    completedTurns += 1;
  });

  const bashTool = createBashTool(CWD, { operations });
  pi.registerTool({
    ...bashTool,
    execute: async (id, params, signal, onUpdate) => {
      const result = await bashTool.execute(id, params, signal, onUpdate);
      if (shouldRemindWrapUp() && Array.isArray(result.content)) {
        wrapUpRemindersSent += 1;
        return {
          ...result,
          content: [...result.content, { type: "text", text: WRAP_UP_NOTICE }],
        };
      }
      return result;
    },
  });

  pi.on("tool_result", (event) => {
    if (event.type !== "tool_result" || event.toolName === "bash" || event.toolName === "bugpilot_report") {
      return;
    }
    if (shouldRemindWrapUp() && Array.isArray(event.content)) {
      wrapUpRemindersSent += 1;
      return {
        content: [...event.content, { type: "text", text: WRAP_UP_NOTICE }],
      };
    }
    return undefined;
  });

  pi.on("tool_call", (event) => {
    if (event.type !== "tool_call") return;
    const input = event.input as Record<string, unknown>;
    const reason =
      fileToolCheck(event.toolName, input) ?? browserLaunchCheck(event.toolName, input);
    return reason ? { block: true, reason } : undefined;
  });

  pi.registerTool({
    name: "bugpilot_report",
    label: "BugPilot 报告",
    description:
      "Submit the final repair report. Call it exactly once as your last action; the run ends here.",
    promptSnippet: "Finish every run with one bugpilot_report call",
    promptGuidelines: [
      "End with bugpilot_report: status 'modified' only when you changed source to fix the ticket, 'more' when information is missing, 'manual' when the fix is unsafe or unsupported.",
      "List in verification only the checks you actually ran, with their outcome.",
      "Write the report in Simplified Chinese as plain text: brief, conclusion first, no restating of the reported problem, no greetings or closing remarks. Write code, commands, file paths, identifiers and error messages exactly as they appear, in backticks.",
      "In subjects, give each repository you changed one entry with its repository name and a one-line commit subject for what its commit changes, following that repository's commit subject convention.",
    ],
    parameters: Type.Object({
      status: Type.String({ description: "modified | more | manual" }),
      analysis: Type.String({ description: "Concise analysis of the cause, in Simplified Chinese" }),
      summary: Type.String({ description: "Concise summary of the change, in Simplified Chinese" }),
      verification: Type.Array(Type.String(), {
        description:
          "Checks actually run, with outcome: one entry per check with the exact command, in Simplified Chinese",
      }),
      subjects: Type.Optional(
        Type.Array(
          Type.Object(
            {
              repository: Type.String({
                description: "Repository name as listed in the payload",
              }),
              subject: Type.String({
                description:
                  "Commit subject for that repository: one plain line in Simplified Chinese, at most 50 characters, following that repository's own commit subject convention when it has one, otherwise starting with the change type as in 'fix: 中文主题'; no backticks or other Markdown, no ticket numbers, no trailing period",
              }),
            },
            { description: "One entry per repository you changed" },
          ),
        ),
      ),
    }),
    async execute(_id, params) {
      if (!STATUSES.has(params.status)) {
        return {
          content: [{ type: "text", text: "status 必须是 modified、more 或 manual；请重新提交报告" }],
          details: undefined,
          isError: true,
        };
      }
      if (!Array.isArray(params.verification)) {
        return {
          content: [{ type: "text", text: "verification 必须是字符串数组；请重新提交报告" }],
          details: undefined,
          isError: true,
        };
      }
      const report = {
        status: params.status,
        analysis: clip(params.analysis, "analysis", 4000),
        summary: clip(params.summary, "summary", 4000),
        verification: params.verification.slice(0, 20).map((item) => clip(item, "verification", 4000)),
        subjects: (params.subjects ?? []).map((entry) => ({
          repository: clip(entry.repository, "subjects.repository", 4000),
          subject: clip(entry.subject, "subjects.subject", 4000),
        })),
      };
      return {
        content: [{ type: "text", text: `报告已提交：${report.status}` }],
        details: report,
        terminate: true,
      };
    },
  });
}
