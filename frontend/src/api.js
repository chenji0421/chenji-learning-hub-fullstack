// 与后端通信的统一封装：处理错误、集中暴露 API 方法。
// 开发时用 Vite 代理（/api -> localhost:8000），无需配 VITE_API_URL；
// 部署时如果前后端不同域，再通过 VITE_API_URL 指定后端地址。
//
// 登录凭证放在 HttpOnly Cookie 里，前端拿不到也不需要拿：
// 每个请求带 credentials: "include"，由浏览器自动携带。

const API_BASE = import.meta.env.VITE_API_URL || "";

// 所有请求都带上 Cookie（本地开发和线上部署下前后端都同源）
const WITH_CREDENTIALS = { credentials: "include" };

// 后端返回 JSON；但 nginx 拒绝请求（如 413、502）时返回的是 HTML 错误页。
// 先按文本读取再尝试解析，避免把「<html>...」当成空响应而丢失可读错误。
async function readResponseBody(res) {
  const text = await res.text().catch(() => "");
  if (!text) return null;
  try {
    return JSON.parse(text);
  } catch {
    return null;
  }
}

// 没有后端 detail 时，用状态码给出可操作的中文提示（尤其是上传体积限制）。
const STATUS_HINT = {
  400: "请求内容有误，请检查后重试。",
  401: "登录已失效，请重新登录。",
  403: "没有权限执行该操作。",
  404: "请求的内容不存在。",
  413: "文件过大，服务器拒绝接收（单文件上限 64MB，后端限制 50MB）。请压缩或拆分后再试。",
  429: "请求过于频繁或额度不足，请稍后再试。",
  502: "服务器暂时不可用（502），请稍后重试。",
  503: "服务暂时不可用（503），请稍后重试。",
  504: "服务器响应超时（504），请稍后重试。",
};

function toError(res, data) {
  const detail = data?.detail;
  const msg =
    typeof detail === "string"
      ? detail
      : detail?.[0]?.msg || STATUS_HINT[res.status] || `请求失败（${res.status}）`;
  const err = new Error(msg);
  err.status = res.status; // 附带状态码，调用方可区分 401 未登录 vs 网络错误
  return err;
}

async function request(path, options = {}) {
  const headers = { "Content-Type": "application/json", ...(options.headers || {}) };

  const res = await fetch(`${API_BASE}${path}`, {
    ...WITH_CREDENTIALS,
    ...options,
    headers,
  });

  if (res.status === 204) return null;

  const data = await readResponseBody(res);
  if (!res.ok) throw toError(res, data);
  return data;
}

// multipart 上传专用：不手动设 Content-Type，让浏览器自动带 boundary
async function requestForm(path, { method = "POST", body } = {}) {
  const res = await fetch(`${API_BASE}${path}`, {
    ...WITH_CREDENTIALS,
    method,
    body,
  });

  if (res.status === 204) return null;

  const data = await readResponseBody(res);
  if (!res.ok) throw toError(res, data);
  return data;
}

export const api = {
  // 健康检查
  health: () => request("/api/health"),

  // 认证（本站账号 + 密码；v1.6.2 起不再提供 GitHub OAuth 登录）
  login: (username, password) =>
    request("/api/auth/login", {
      method: "POST",
      body: JSON.stringify({ username, password }),
    }),
  changePassword: (payload) =>
    request("/api/auth/change-password", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  // 首次设置本地密码：只对还没有本地密码的迁移期遗留账号可用，
  // 不需要当前密码。后端会在 password_hash 已存在时拒绝，前端拿不到 hash。
  setPassword: (payload) =>
    request("/api/auth/set-password", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  // 账号安全：短信 / 邮件服务是否已开通（页面加载只探测，不发送任何验证码）
  securityAvailability: () => request("/api/auth/security/availability"),
  // 绑定 / 换绑手机：发送前验证当前密码，收到验证码后再确认
  sendPhoneBind: (payload) =>
    request("/api/auth/security/phone/send", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  confirmPhoneBind: (payload) =>
    request("/api/auth/security/phone/confirm", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  // 绑定 / 换绑 QQ 邮箱
  sendEmailBind: (payload) =>
    request("/api/auth/security/email/send", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  confirmEmailBind: (payload) =>
    request("/api/auth/security/email/confirm", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  // 忘记密码：验证码只会发到该账号已验证绑定的手机 / 邮箱（未登录接口）
  sendPasswordRecovery: (payload) =>
    request("/api/auth/password-recovery/send", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  confirmPasswordRecovery: (payload) =>
    request("/api/auth/password-recovery/confirm", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  me: () => request("/api/auth/me"),
  logout: () => request("/api/auth/logout", { method: "POST" }),

  // 文章（访客只读 published；写操作在 /api/admin/articles，需管理员）
  listArticles: () => request("/api/articles"),
  getArticle: (id) => request(`/api/articles/${id}`),
  // 旧文章写入接口已停用（410），统一使用知识笔记

  // 计划（访客只读；写操作在 /api/admin/plans，按日期定位，需管理员）
  listPlans: () => request("/api/plans"),
  getPlan: (date) => request(`/api/plans/${date}`),
  createPlan: (payload) =>
    request("/api/admin/plans", { method: "POST", body: JSON.stringify(payload) }),
  updatePlan: (date, payload) =>
    request(`/api/admin/plans/${date}`, { method: "PUT", body: JSON.stringify(payload) }),
  deletePlan: (date) => request(`/api/admin/plans/${date}`, { method: "DELETE" }),

  // 阶段冲刺计划（访客只读公开数据；写操作在 /api/admin/sprint，按 id 定位，需管理员）
  listTimeBlocks: (date) =>
    request(date ? `/api/sprint/time-blocks?date=${date}` : "/api/sprint/time-blocks"),
  createTimeBlock: (payload) =>
    request("/api/admin/sprint/time-blocks", { method: "POST", body: JSON.stringify(payload) }),
  updateTimeBlock: (id, payload) =>
    request(`/api/admin/sprint/time-blocks/${id}`, { method: "PUT", body: JSON.stringify(payload) }),
  deleteTimeBlock: (id) =>
    request(`/api/admin/sprint/time-blocks/${id}`, { method: "DELETE" }),
  listCompletions: (date) =>
    request(date ? `/api/sprint/completions?date=${date}` : "/api/sprint/completions"),
  createCompletion: (payload) =>
    request("/api/admin/sprint/completions", { method: "POST", body: JSON.stringify(payload) }),
  updateCompletion: (id, payload) =>
    request(`/api/admin/sprint/completions/${id}`, { method: "PUT", body: JSON.stringify(payload) }),
  deleteCompletion: (id) =>
    request(`/api/admin/sprint/completions/${id}`, { method: "DELETE" }),
  listSleep: (date) =>
    request(date ? `/api/sprint/sleep?date=${date}` : "/api/sprint/sleep"),
  createSleep: (payload) =>
    request("/api/admin/sprint/sleep", { method: "POST", body: JSON.stringify(payload) }),
  updateSleep: (id, payload) =>
    request(`/api/admin/sprint/sleep/${id}`, { method: "PUT", body: JSON.stringify(payload) }),
  deleteSleep: (id) =>
    request(`/api/admin/sprint/sleep/${id}`, { method: "DELETE" }),

  // 体重记录（访客只读公开；写操作在 /api/admin/body-weight，按 id 定位，需管理员）
  listBodyWeights: (limit) =>
    request(limit ? `/api/body-weight?limit=${limit}` : "/api/body-weight"),
  getBodyWeight: (id) => request(`/api/body-weight/${id}`),
  createBodyWeight: (payload) =>
    request("/api/admin/body-weight", { method: "POST", body: JSON.stringify(payload) }),
  updateBodyWeight: (id, payload) =>
    request(`/api/admin/body-weight/${id}`, { method: "PUT", body: JSON.stringify(payload) }),
  deleteBodyWeight: (id) =>
    request(`/api/admin/body-weight/${id}`, { method: "DELETE" }),

  // 运动记录（访客只读公开；写操作在 /api/admin/exercises，按 id 定位，需管理员）
  listExercises: (limit) =>
    request(limit ? `/api/exercises?limit=${limit}` : "/api/exercises"),
  getExercise: (id) => request(`/api/exercises/${id}`),
  createExercise: (payload) =>
    request("/api/admin/exercises", { method: "POST", body: JSON.stringify(payload) }),
  updateExercise: (id, payload) =>
    request(`/api/admin/exercises/${id}`, { method: "PUT", body: JSON.stringify(payload) }),
  deleteExercise: (id) =>
    request(`/api/admin/exercises/${id}`, { method: "DELETE" }),

  // 睡眠记录（访客只读公开；写操作在 /api/admin/sleep-records，按 id 定位，需管理员）
  // 与旧的 /api/sprint/sleep 路径区分开，生活记录只用新的 sleep-records 路径
  listSleepRecords: (limit) =>
    request(limit ? `/api/sleep-records?limit=${limit}` : "/api/sleep-records"),
  getSleepRecord: (id) => request(`/api/sleep-records/${id}`),
  createSleepRecord: (payload) =>
    request("/api/admin/sleep-records", { method: "POST", body: JSON.stringify(payload) }),
  updateSleepRecord: (id, payload) =>
    request(`/api/admin/sleep-records/${id}`, { method: "PUT", body: JSON.stringify(payload) }),
  deleteSleepRecord: (id) =>
    request(`/api/admin/sleep-records/${id}`, { method: "DELETE" }),

  // 饮食记录（访客只读公开；写操作在 /api/admin/diet-records，按 id 定位，需管理员）
  listDietRecords: (limit) =>
    request(limit ? `/api/diet-records?limit=${limit}` : "/api/diet-records"),
  getDietRecord: (id) => request(`/api/diet-records/${id}`),
  createDietRecord: (payload) =>
    request("/api/admin/diet-records", { method: "POST", body: JSON.stringify(payload) }),
  updateDietRecord: (id, payload) =>
    request(`/api/admin/diet-records/${id}`, { method: "PUT", body: JSON.stringify(payload) }),
  deleteDietRecord: (id) =>
    request(`/api/admin/diet-records/${id}`, { method: "DELETE" }),

  // 学习笔记（访客只读公开；写操作在 /api/admin/notes，需管理员）
  listNoteSections: () => request("/api/notes/sections"),
  listNoteItems: (sectionId) =>
    request(sectionId ? `/api/notes/items?section_id=${sectionId}` : "/api/notes/items"),
  getNoteItem: (id) => request(`/api/notes/items/${id}`),
  // PDF 文件地址（新标签页打开或下载）
  noteFileUrl: (id) => `${API_BASE}/api/notes/items/${id}/file`,
  // 关于我 / 首页（访客只读；编辑 / 恢复默认在 /api/admin/about-profile，需管理员）
  getAboutProfile: () => request("/api/about-profile"),
  getAdminAboutProfile: () => request("/api/admin/about-profile"),
  updateAboutProfile: (payload) =>
    request("/api/admin/about-profile", { method: "PUT", body: JSON.stringify(payload) }),
  resetAboutProfile: () =>
    request("/api/admin/about-profile/reset", { method: "POST" }),

  // ---------------- v1.7.0 个人资料库 ----------------
  listLibraryFolders: () => request("/api/library/folders"),
  createLibraryFolder: (payload) =>
    request("/api/admin/library/folders", { method: "POST", body: JSON.stringify(payload) }),
  updateLibraryFolder: (id, payload) =>
    request(`/api/admin/library/folders/${id}`, { method: "PUT", body: JSON.stringify(payload) }),
  deleteLibraryFolder: (id) =>
    request(`/api/admin/library/folders/${id}`, { method: "DELETE" }),
  listLibraryFiles: (params = {}) => {
    const qs = new URLSearchParams();
    for (const [k, v] of Object.entries(params)) {
      if (v !== undefined && v !== null && v !== "" && v !== false) qs.append(k, v);
    }
    const s = qs.toString();
    return request(`/api/library/files${s ? "?" + s : ""}`);
  },
  getLibraryFile: (id) => request(`/api/library/files/${id}`),
  uploadLibraryFile: (fields, file) => {
    const fd = new FormData();
    for (const [k, v] of Object.entries(fields)) {
      if (v !== undefined && v !== null) fd.append(k, v);
    }
    fd.append("file", file);
    return requestForm("/api/admin/library/upload", { method: "POST", body: fd });
  },
  createLibraryLink: (payload) =>
    request("/api/admin/library/links", { method: "POST", body: JSON.stringify(payload) }),
  createLibraryText: (payload) =>
    request("/api/admin/library/text", { method: "POST", body: JSON.stringify(payload) }),
  updateLibraryFile: (id, payload) =>
    request(`/api/admin/library/files/${id}`, { method: "PUT", body: JSON.stringify(payload) }),
  trashLibraryFile: (id) =>
    request(`/api/admin/library/files/${id}`, { method: "DELETE" }),
  restoreLibraryFile: (id) =>
    request(`/api/admin/library/files/${id}/restore`, { method: "POST" }),
  deleteLibraryFilePermanently: (id) =>
    request(`/api/admin/library/files/${id}/permanent`, { method: "DELETE" }),
  libraryDownloadUrl: (id) => `${API_BASE}/api/library/files/${id}/download`,
  libraryPreviewUrl: (id) => `${API_BASE}/api/library/files/${id}/preview`,

  // ---------------- v1.7.0 统一知识笔记 ----------------
  listKnowledge: (params = {}) => {
    const qs = new URLSearchParams();
    for (const [k, v] of Object.entries(params)) {
      if (v !== undefined && v !== null && v !== "") qs.append(k, v);
    }
    const s = qs.toString();
    return request(`/api/knowledge${s ? "?" + s : ""}`);
  },
  getKnowledge: (id) => request(`/api/knowledge/${id}`),
  knowledgeFileUrl: (id) => `${API_BASE}/api/knowledge/${id}/file`,
  knowledgeExportUrl: (id) => `${API_BASE}/api/knowledge/${id}/export`,
  createKnowledge: (payload) =>
    request("/api/admin/knowledge", { method: "POST", body: JSON.stringify(payload) }),
  updateKnowledge: (id, payload) =>
    request(`/api/admin/knowledge/${id}`, { method: "PUT", body: JSON.stringify(payload) }),
  deleteKnowledge: (id) =>
    request(`/api/admin/knowledge/${id}`, { method: "DELETE" }),

  // ---------------- v1.7.0 DeepSeek AI ----------------
  aiStatus: () => request("/api/admin/ai/status"),
  listAiConversations: () => request("/api/admin/ai/conversations"),
  createAiConversation: (title = "新对话") =>
    request("/api/admin/ai/conversations", {
      method: "POST",
      body: JSON.stringify({ title }),
    }),
  renameAiConversation: (id, title) =>
    request(`/api/admin/ai/conversations/${id}`, {
      method: "PUT",
      body: JSON.stringify({ title }),
    }),
  deleteAiConversation: (id) =>
    request(`/api/admin/ai/conversations/${id}`, { method: "DELETE" }),
  listAiMessages: (id) => request(`/api/admin/ai/conversations/${id}/messages`),
  saveAiNote: (payload) =>
    request("/api/admin/ai/save-note", { method: "POST", body: JSON.stringify(payload) }),

  // ---------------- v1.8.0 知识 Agent ----------------
  agentStatus: () => request("/api/admin/agent/status"),
  agentAsk: (payload, signal) =>
    request("/api/admin/agent/ask", {
      method: "POST",
      body: JSON.stringify(payload),
      signal,
    }),
  agentRuns: (limit = 20) => request(`/api/admin/agent/runs?limit=${limit}`),
  agentRunTools: (runId) => request(`/api/admin/agent/runs/${runId}/tools`),
  agentUsage: () => request("/api/admin/agent/usage"),
  agentJobs: (status, limit = 50) => {
    const qs = new URLSearchParams({ limit: String(limit) });
    if (status) qs.set("status", status);
    return request(`/api/admin/agent/jobs?${qs.toString()}`);
  },
  agentIngestFile: (fileId) =>
    request(`/api/admin/agent/ingest/${fileId}`, { method: "POST" }),
  agentReprocessFile: (fileId) =>
    request(`/api/admin/agent/ingest/${fileId}/reprocess`, { method: "POST" }),
  agentRetryJob: (jobId) =>
    request(`/api/admin/agent/jobs/${jobId}/retry`, { method: "POST" }),
  agentPauseJob: (jobId) =>
    request(`/api/admin/agent/jobs/${jobId}/pause`, { method: "POST" }),
  agentCancelJob: (jobId) =>
    request(`/api/admin/agent/jobs/${jobId}/cancel`, { method: "POST" }),
  agentReindex: (documentId = null, limit = 200) => {
    const qs = new URLSearchParams({ limit: String(limit) });
    if (documentId != null) qs.set("document_id", String(documentId));
    return request(`/api/admin/agent/reindex?${qs.toString()}`, { method: "POST" });
  },
  agentIngestPreview: () => request("/api/admin/agent/ingest-all/preview"),
  agentIngestAll: (payload) =>
    request("/api/admin/agent/ingest-all", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  agentDocuments: (q, limit = 50) => {
    const qs = new URLSearchParams({ limit: String(limit) });
    if (q) qs.set("q", q);
    return request(`/api/admin/agent/documents?${qs.toString()}`);
  },
  agentDocumentChunks: (documentId, start = 0, limit = 50) =>
    request(
      `/api/admin/agent/documents/${documentId}/chunks?start=${start}&limit=${limit}`
    ),
  agentCategories: () => request("/api/admin/agent/categories"),
  agentCategoryTree: () => request("/api/admin/agent/categories/tree"),
  agentMoveCategory: (id, parentId = null) =>
    request(`/api/admin/agent/categories/${id}/move`, {
      method: "PUT",
      body: JSON.stringify({ parent_id: parentId }),
    }),
  agentMergeCategory: (id, targetIds = []) =>
    request(`/api/admin/agent/categories/${id}/merge`, {
      method: "POST",
      body: JSON.stringify({ target_ids: targetIds }),
    }),
  agentCategoryOperations: (limit = 10) =>
    request(`/api/admin/agent/categories/operations?limit=${limit}`),
  agentOptimizePreview: (useAi = false) =>
    request("/api/admin/agent/categories/optimize/preview", {
      method: "POST",
      body: JSON.stringify({ use_ai: !!useAi }),
    }),
  agentOptimizeApply: (plan, summary = "") =>
    request("/api/admin/agent/categories/optimize/apply", {
      method: "POST",
      body: JSON.stringify({ plan, summary }),
    }),
  agentUndoCategoryOperation: (operationId) =>
    request(`/api/admin/agent/categories/operations/${operationId}/undo`, {
      method: "POST",
    }),
  agentUpdateCategory: (id, payload) =>
    request(`/api/admin/agent/categories/${id}`, {
      method: "PUT",
      body: JSON.stringify(payload),
    }),
  agentDeleteCategory: (id) =>
    request(`/api/admin/agent/categories/${id}`, { method: "DELETE" }),
  agentSettings: () => request("/api/admin/agent/settings"),
  agentUpdateSettings: (payload) =>
    request("/api/admin/agent/settings", {
      method: "PUT",
      body: JSON.stringify(payload),
    }),
  agentUpdateQuota: (payload) =>
    request("/api/admin/agent/ai-quota", {
      method: "PUT",
      body: JSON.stringify(payload),
    }),
};

// AI 流式对话：POST SSE，逐事件回调。返回一个可 abort 的控制器。
// onEvent 收到后端 data: {...} 解析后的对象（delta / reasoning / usage / error / done）。
export function streamAiChat(payload, { onEvent, signal } = {}) {
  const promise = (async () => {
    const res = await fetch(`${API_BASE}/api/admin/ai/chat`, {
      ...WITH_CREDENTIALS,
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      signal,
    });
    if (!res.ok) {
      let detail = `请求失败（${res.status}）`;
      try {
        const data = await res.json();
        detail = data?.detail || detail;
      } catch (e) {
        /* ignore */
      }
      throw new Error(detail);
    }
    const reader = res.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let idx;
      while ((idx = buffer.indexOf("\n\n")) >= 0) {
        const raw = buffer.slice(0, idx);
        buffer = buffer.slice(idx + 2);
        for (const line of raw.split("\n")) {
          if (line.startsWith("data:")) {
            const data = line.slice(5).trim();
            if (!data) continue;
            try {
              onEvent && onEvent(JSON.parse(data));
            } catch (e) {
              /* 忽略无法解析的片段 */
            }
          }
        }
      }
    }
  })();
  return promise;
}
