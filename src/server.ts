import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import * as z from "zod/v4";
import fs from "node:fs";
import path from "node:path";
import { spawnSync } from "node:child_process";
import { URLSearchParams } from "node:url";

const dc = require("@gurumnyang/dcinside.js");
const axios = require("axios");
const { wrapper } = require("axios-cookiejar-support");

type TrendingItem = {
  title?: string;
  url?: string;
  source?: string;
  type?: string;
  popularity?: number;
  score?: number;
  reddit_comments?: number;
  published_at?: string;
};

const server = new McpServer({ name: "dcinside-mcp", version: "1.1.0" });
const sessions = new Map<string, any>();

function dcCreateMobilePostCompat(options: any) {
  // Some versions expose posting via dc.raw.createMobilePost; prefer it when available.
  if (dc?.raw?.createMobilePost) return dc.raw.createMobilePost(options);
  return dc.createMobilePost(options);
}

function loadDotEnvFile() {
  const envPath = path.resolve(process.cwd(), ".env");
  if (!fs.existsSync(envPath)) return;
  const raw = fs.readFileSync(envPath, "utf-8");
  for (const lineRaw of raw.split(/\r?\n/)) {
    const line = lineRaw.trim();
    if (!line || line.startsWith("#") || !line.includes("=")) continue;
    const i = line.indexOf("=");
    const key = line.slice(0, i).trim().replace(/^\uFEFF/, "");
    const val = line.slice(i + 1).trim().replace(/^['"]|['"]$/g, "");
    if (key && !process.env[key]) {
      process.env[key] = val;
    }
  }
}

function getDcCreds() {
  const code = (process.env.DC_ID || process.env.DCINSIDE_ID || "").trim();
  const password = (process.env.DC_PASSWORD || process.env.DCINSIDE_PASSWORD || "").trim();
  return { code, password };
}

function extractOtpHiddenField(html: string, name: string): string {
  const r = new RegExp(`name=["']${name}["'][^>]*value=["']([^"']*)["']`, "i");
  const m = html.match(r);
  return (m?.[1] || "").trim();
}

function resolveOtpCode(explicitOtpCode?: string): string {
  const fromArg = (explicitOtpCode || "").trim();
  if (fromArg) return fromArg;

  const fromEnvCode = (process.env.DC_OTP_CODE || "").trim();
  if (fromEnvCode) return fromEnvCode;

  const secret = (process.env.DC_OTP_SECRET || "").trim();
  if (!secret) return "";
  try {
    const { authenticator } = require("otplib");
    return String(authenticator.generate(secret) || "").trim();
  } catch (_e) {
    return "";
  }
}

function isOtpPage(loginResult: any): boolean {
  const html = String(loginResult?.finalHtml || loginResult?.loginPageHtml || "").toLowerCase();
  return html.includes("otplogin") || html.includes("otp_num") || html.includes("2단계 인증");
}

async function completeOtpLogin(loginResult: any, otpCode: string) {
  const jar = loginResult?.jar;
  if (!jar) {
    return { success: false, message: "OTP login failed: missing cookie jar from first login step." };
  }

  const html = String(loginResult?.finalHtml || loginResult?.loginPageHtml || "");
  const con_key = extractOtpHiddenField(html, "con_key");
  const otp_data = extractOtpHiddenField(html, "otp_data");
  const token = extractOtpHiddenField(html, "_token");
  const otpType = extractOtpHiddenField(html, "otpType") || "otplogin";

  if (!con_key || !otp_data) {
    return { success: false, message: "OTP login failed: cannot parse OTP form fields (con_key/otp_data)." };
  }

  const client = wrapper(
    axios.create({
      withCredentials: true,
      jar,
      timeout: 30000,
      maxRedirects: 0,
      validateStatus: (s: number) => s >= 200 && s < 400,
      headers: {
        "User-Agent":
          "Mozilla/5.0 (Linux; Android 10; SM-G973N) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.77 Mobile Safari/537.36",
        Accept: "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        Origin: "https://msign.dcinside.com",
        Referer: "https://msign.dcinside.com/login",
      },
    }),
  );

  const body = new URLSearchParams({
    otp_num: otpCode,
    otpType,
    con_key,
    otp_data,
    _token: token || "",
    otpnon: "on",
  }).toString();

  const res = await client.post("https://msign.dcinside.com/login", body, {
    responseType: "text",
  });

  const location = String(res.headers?.location || "");
  const responseHtml = String(res.data || "");
  const looksSuccess =
    res.status === 302 ||
    res.status === 303 ||
    location.includes("m.dcinside.com") ||
    location.includes("gall.dcinside.com");

  if (!looksSuccess) {
    const reason =
      responseHtml.includes("인증 코드") || responseHtml.toLowerCase().includes("otp")
        ? "OTP code was rejected. Check code/secret and try again."
        : `Unexpected OTP response status=${res.status}`;
    return { success: false, message: reason, status: res.status };
  }

  return { success: true, jar };
}

async function loginWithOptionalOtp(code: string, password: string, otpCode?: string) {
  const first = await dc.mobileLogin({ code, password });
  if (first?.success && first?.jar) {
    return { success: true, jar: first.jar, via: "password_only", reason: first?.reason ?? null };
  }

  if (!isOtpPage(first)) {
    return {
      success: false,
      reason: first?.reason || "Login failed and OTP page not detected.",
      detail: first,
    };
  }

  const resolvedOtp = resolveOtpCode(otpCode);
  if (!resolvedOtp) {
    return {
      success: false,
      reason:
        "OTP required. Provide otpCode or set DC_OTP_SECRET/DC_OTP_CODE in .env",
      detail: first,
    };
  }

  const otpDone = await completeOtpLogin(first, resolvedOtp);
  if (!otpDone?.success || !otpDone?.jar) {
    return { success: false, reason: otpDone?.message || "OTP submit failed.", detail: otpDone };
  }
  return { success: true, jar: otpDone.jar, via: "otp", reason: null };
}

function ok(structuredContent: Record<string, unknown>) {
  return {
    content: [
      {
        type: "text" as const,
        text: JSON.stringify(structuredContent, null, 2),
      },
    ],
    structuredContent,
  };
}

function parseJsonl<T>(filePath: string): T[] {
  const raw = fs.readFileSync(filePath, "utf-8");
  return raw
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean)
    .map((line) => JSON.parse(line) as T);
}

function buildDigest(items: TrendingItem[], maxItems: number): string {
  const selected = items.slice(0, maxItems);
  const lines: string[] = [];

  lines.push("[Reddit 커뮤니티 일일 트렌드]");
  lines.push("");

  selected.forEach((it, idx) => {
    const rank = idx + 1;
    const pop = it.popularity ?? 0;
    const comments = it.reddit_comments ?? 0;

    lines.push(`${rank}. ${it.title ?? "(제목 없음)"}`);
    lines.push(`- 출처: ${it.source ?? "unknown"}`);
    lines.push(
      `- 인기점수: ${pop} | 댓글: ${comments} | 내부점수: ${it.score ?? 0}`,
    );
    lines.push(`- 링크: ${it.url ?? ""}`);
    if (it.published_at) {
      lines.push(`- 발행시각(UTC): ${it.published_at}`);
    }
    lines.push("");
  });

  lines.push("(자동 생성: items_trending.jsonl 기반)");
  return lines.join("\n");
}

server.registerTool(
  "dc_mobile_login",
  {
    description: "Login to DCInside mobile and store cookie jar in memory",
    inputSchema: {
      code: z.string().optional().describe("DCInside ID (optional: .env DC_ID)"),
      password: z
        .string()
        .optional()
        .describe("DCInside password (optional: .env DC_PASSWORD)"),
      otpCode: z
        .string()
        .optional()
        .describe("One-time OTP code (optional: use .env DC_OTP_SECRET/DC_OTP_CODE)"),
      sessionId: z
        .string()
        .default("default")
        .describe("In-memory session key"),
    },
  },
  async ({ code, password, otpCode, sessionId }) => {
    try {
      const envCreds = getDcCreds();
      const loginCode = (code || envCreds.code || "").trim();
      const loginPassword = (password || envCreds.password || "").trim();
      if (!loginCode || !loginPassword) {
        return ok({
          success: false,
          sessionId,
          message:
            "Missing DC credentials. Provide code/password or set DC_ID/DC_PASSWORD in .env",
        });
      }
      const login = await loginWithOptionalOtp(loginCode, loginPassword, otpCode);
      if (login?.success && login?.jar) {
        sessions.set(sessionId, login.jar);
      }
      return ok({
        success: !!login?.success,
        reason: login?.reason ?? null,
        loginMethod: login?.via || "unknown",
        sessionId,
      });
    } catch (error: any) {
      return ok({
        success: false,
        sessionId,
        message: String(error?.message ?? error),
      });
    }
  },
);

server.registerTool(
  "dc_create_post",
  {
    description: "Create DCInside mobile post using in-memory session",
    inputSchema: {
      galleryId: z.string(),
      subject: z.string(),
      content: z.string(),
      sessionId: z.string().default("default"),
      useHtml: z.boolean().default(false),
    },
  },
  async ({ galleryId, subject, content, sessionId, useHtml }) => {
    const jar = sessions.get(sessionId);
    if (!jar) {
      return ok({
        success: false,
        message: `No session found for sessionId=${sessionId}`,
      });
    }
    try {
      const res = await dcCreateMobilePostCompat({
        galleryId,
        subject,
        content,
        jar,
        extraFields: useHtml ? { use_html: "Y" } : undefined,
      });
      return ok({ ...res, sessionId });
    } catch (error: any) {
      return ok({
        success: false,
        sessionId,
        message: String(error?.message ?? error),
      });
    }
  },
);

server.registerTool(
  "dc_create_post_from_trending",
  {
    description: "Create DCInside post from items_trending.jsonl top items",
    inputSchema: {
      galleryId: z.string(),
      subject: z.string(),
      sessionId: z.string().default("default"),
      filePath: z.string().default("items_trending.jsonl"),
      maxItems: z.number().int().min(1).max(30).default(10),
    },
  },
  async ({ galleryId, subject, sessionId, filePath, maxItems }) => {
    const jar = sessions.get(sessionId);
    if (!jar) {
      return ok({
        success: false,
        message: `No session found for sessionId=${sessionId}`,
      });
    }

    const absPath = path.resolve(process.cwd(), filePath);
    if (!fs.existsSync(absPath)) {
      return ok({ success: false, message: `File not found: ${absPath}` });
    }

    const items = parseJsonl<TrendingItem>(absPath);
    if (items.length === 0) {
      return ok({ success: false, message: `No items in ${absPath}` });
    }

    const content = buildDigest(items, maxItems);

    try {
      const res = await dcCreateMobilePostCompat({
        galleryId,
        subject,
        content,
        jar,
      });
      return ok({
        ...res,
        sessionId,
        usedFile: absPath,
        usedItems: Math.min(maxItems, items.length),
      });
    } catch (error: any) {
      return ok({
        success: false,
        sessionId,
        message: String(error?.message ?? error),
      });
    }
  },
);

server.registerTool(
  "dc_create_post_from_html_file",
  {
    description: "Create DCInside post from a local HTML file",
    inputSchema: {
      galleryId: z.string(),
      subject: z.string(),
      htmlPath: z.string().default("dc_digest_output/digest_for_dc.html"),
      sessionId: z.string().default("default"),
    },
  },
  async ({ galleryId, subject, htmlPath, sessionId }) => {
    const jar = sessions.get(sessionId);
    if (!jar) {
      return ok({
        success: false,
        message: `No session found for sessionId=${sessionId}`,
      });
    }

    const absPath = path.resolve(process.cwd(), htmlPath);
    if (!fs.existsSync(absPath)) {
      return ok({ success: false, message: `HTML file not found: ${absPath}` });
    }

    const content = fs.readFileSync(absPath, "utf-8");
    if (!content.trim()) {
      return ok({
        success: false,
        message: `HTML content is empty: ${absPath}`,
      });
    }

    try {
      const res = await dcCreateMobilePostCompat({
        galleryId,
        subject,
        content,
        jar,
        extraFields: { use_html: "Y" },
      });
      return ok({
        ...res,
        sessionId,
        usedHtml: absPath,
      });
    } catch (error: any) {
      return ok({
        success: false,
        sessionId,
        message: String(error?.message ?? error),
      });
    }
  },
);

server.registerTool(
  "dc_run_reddit_pipeline_and_create_post",
  {
    description:
      "Run Python reddit digest pipeline and create post from generated digest_for_dc.html",
    inputSchema: {
      galleryId: z.string(),
      subject: z.string(),
      sessionId: z.string().default("default"),
      pythonBin: z.string().default("python"),
      pipelineScript: z.string().default("dc_reddit_digest_pipeline.py"),
      maxItems: z.number().int().min(1).max(30).default(15),
      runMainV6: z.boolean().default(true),
      inputPath: z.string().default("items_trending.jsonl"),
      outputDir: z.string().default("dc_digest_output"),
      model: z
        .string()
        .default(process.env.OPENAI_MODEL || "gpt-5.2"),
      dedupeMode: z.enum(["gpt", "heuristic", "off"]).default("gpt"),
      dedupePool: z.number().int().min(1).max(300).default(80),
      imageMode: z
        .enum(["auto", "screenshot", "preview", "summary"])
        .default("auto"),
      uploadImages: z.boolean().default(false),
      otpCode: z
        .string()
        .optional()
        .describe("One-time OTP code (optional: use .env DC_OTP_SECRET/DC_OTP_CODE)"),
    },
  },
  async ({
    galleryId,
    subject,
    sessionId,
    pythonBin,
    pipelineScript,
    maxItems,
    runMainV6,
    inputPath,
    outputDir,
    model,
    dedupeMode,
    dedupePool,
    imageMode,
    uploadImages,
    otpCode,
  }) => {
    let jar = sessions.get(sessionId);
    if (!jar) {
      const envCreds = getDcCreds();
      if (envCreds.code && envCreds.password) {
        try {
          const login = await loginWithOptionalOtp(envCreds.code, envCreds.password, otpCode);
          if (login?.success && login?.jar) {
            sessions.set(sessionId, login.jar);
            jar = login.jar;
          }
        } catch (_e) {
          // ignored, handled below
        }
      }
    }
    if (!jar) {
      return ok({
        success: false,
        message:
          `No session found for sessionId=${sessionId}. ` +
          `Run dc_mobile_login first or set DC_ID/DC_PASSWORD in .env`,
      });
    }

    const scriptAbs = path.resolve(process.cwd(), pipelineScript);
    if (!fs.existsSync(scriptAbs)) {
      return ok({
        success: false,
        message: `Pipeline script not found: ${scriptAbs}`,
      });
    }

    const args = [
      scriptAbs,
      "--input",
      inputPath,
      "--output-dir",
      outputDir,
      "--max-items",
      String(maxItems),
      "--model",
      model,
      "--dedupe-mode",
      dedupeMode,
      "--dedupe-pool",
      String(dedupePool),
      "--image-mode",
      imageMode,
    ];
    if (uploadImages) {
      args.push("--upload-images");
    }
    if (runMainV6) {
      args.push("--run-main-v6");
    }

    const proc = spawnSync(pythonBin, args, {
      cwd: process.cwd(),
      encoding: "utf-8",
    });

    if (proc.status !== 0) {
      return ok({
        success: false,
        message: "Pipeline execution failed",
        stdout: proc.stdout || "",
        stderr: proc.stderr || "",
      });
    }

    let htmlPath = path.resolve(process.cwd(), outputDir, "digest_for_dc.html");
    if (!fs.existsSync(htmlPath)) {
      htmlPath = path.resolve(process.cwd(), outputDir, "digest_all.html");
    }
    if (!fs.existsSync(htmlPath)) {
      return ok({
        success: false,
        message: `Generated HTML not found: ${htmlPath}`,
      });
    }

    const content = fs.readFileSync(htmlPath, "utf-8");
    if (!content.trim()) {
      return ok({
        success: false,
        message: `Generated HTML is empty: ${htmlPath}`,
      });
    }

    try {
      const res = await dcCreateMobilePostCompat({
        galleryId,
        subject,
        content,
        jar,
        extraFields: { use_html: "Y" },
      });
      return ok({
        ...res,
        sessionId,
        generatedHtml: htmlPath,
        pipelineStdout: proc.stdout || "",
      });
    } catch (error: any) {
      return ok({
        success: false,
        sessionId,
        message: String(error?.message ?? error),
      });
    }
  },
);

server.registerTool(
  "dc_delete_post",
  {
    description: "Delete DCInside post (guarded by confirm + dryRun)",
    inputSchema: {
      galleryId: z.string(),
      postId: z.union([z.string(), z.number()]),
      sessionId: z.string().default("default"),
      confirm: z.string().describe('Must be exactly "DELETE" to proceed'),
      dryRun: z.boolean().default(true),
    },
  },
  async ({ galleryId, postId, sessionId, confirm, dryRun }) => {
    if (confirm !== "DELETE") {
      return ok({
        success: false,
        message: 'confirm 값이 "DELETE"가 아니라서 중단했어',
      });
    }

    if (dryRun) {
      return ok({
        success: true,
        dryRun: true,
        message: "삭제 DRY-RUN 통과(실제 삭제 안 함)",
      });
    }

    const jar = sessions.get(sessionId);
    if (!jar) {
      return ok({
        success: false,
        message: `No session found for sessionId=${sessionId}`,
      });
    }

    try {
      const res = await dc.deleteMobilePost({ galleryId, postId, jar });
      return ok({ ...res, sessionId });
    } catch (error: any) {
      return ok({
        success: false,
        sessionId,
        message: String(error?.message ?? error),
      });
    }
  },
);

server.registerTool(
  "dc_logout",
  {
    description: "Drop in-memory session jar",
    inputSchema: {
      sessionId: z.string().default("default"),
    },
  },
  async ({ sessionId }) => {
    sessions.delete(sessionId);
    return ok({ success: true, sessionId });
  },
);

async function main() {
  loadDotEnvFile();
  const transport = new StdioServerTransport();
  await server.connect(transport);
}

main().catch((err) => {
  console.error(err);
});
