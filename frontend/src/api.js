// 与后端通信的统一封装：处理错误、集中暴露 API 方法。
// 开发时用 Vite 代理（/api -> localhost:8000），无需配 VITE_API_URL；
// 部署时如果前后端不同域，再通过 VITE_API_URL 指定后端地址。
//
// 登录凭证放在 HttpOnly Cookie 里，前端拿不到也不需要拿：
// 每个请求带 credentials: "include"，由浏览器自动携带。

const API_BASE = import.meta.env.VITE_API_URL || "";

// 所有请求都带上 Cookie（本地开发和线上部署下前后端都同源）
const WITH_CREDENTIALS = { credentials: "include" };

function toError(res, data) {
  const detail = data?.detail;
  const msg =
    typeof detail === "string" ? detail : detail?.[0]?.msg || `请求失败（${res.status}）`;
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

  const data = await res.json().catch(() => null);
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

  const data = await res.json().catch(() => null);
  if (!res.ok) throw toError(res, data);
  return data;
}

export const api = {
  // 健康检查
  health: () => request("/api/health"),

  // 认证（本站账号 + 密码为主；GitHub 仅作迁移期备用入口）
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
  // 首次设置本地密码：只对还没有本地密码的账号（例如老的 GitHub 账号）可用，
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
  // GitHub 备用入口是否可用：页面加载只查这个，不生成 OAuth state
  githubStatus: () => request("/api/auth/github/status"),
  // 用户点击时才调用：生成一次性 state 并拿到授权地址，由浏览器跳转过去
  githubLoginUrl: async () => {
    const data = await request("/api/auth/github/start");
    return data.authorize_url;
  },
  me: () => request("/api/auth/me"),
  logout: () => request("/api/auth/logout", { method: "POST" }),

  // 文章（访客只读 published；写操作在 /api/admin/articles，需管理员）
  listArticles: () => request("/api/articles"),
  getArticle: (id) => request(`/api/articles/${id}`),
  createArticle: (payload) =>
    request("/api/admin/articles", { method: "POST", body: JSON.stringify(payload) }),
  updateArticle: (id, payload) =>
    request(`/api/admin/articles/${id}`, { method: "PUT", body: JSON.stringify(payload) }),
  deleteArticle: (id) => request(`/api/admin/articles/${id}`, { method: "DELETE" }),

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
  // 分区管理（管理员）
  createNoteSection: (payload) =>
    request("/api/admin/notes/sections", { method: "POST", body: JSON.stringify(payload) }),
  updateNoteSection: (id, payload) =>
    request(`/api/admin/notes/sections/${id}`, { method: "PUT", body: JSON.stringify(payload) }),
  deleteNoteSection: (id) =>
    request(`/api/admin/notes/sections/${id}`, { method: "DELETE" }),
  // 笔记管理（管理员）
  createNoteItem: (payload) =>
    request("/api/admin/notes/items", { method: "POST", body: JSON.stringify(payload) }),
  updateNoteItem: (id, payload) =>
    request(`/api/admin/notes/items/${id}`, { method: "PUT", body: JSON.stringify(payload) }),
  deleteNoteItem: (id) =>
    request(`/api/admin/notes/items/${id}`, { method: "DELETE" }),
  // PDF 上传：创建笔记 + 上传文件一步完成
  uploadNoteItem: (fields, file) => {
    const fd = new FormData();
    for (const [k, v] of Object.entries(fields)) fd.append(k, v);
    if (file) fd.append("file", file);
    return requestForm("/api/admin/notes/items/upload", { method: "POST", body: fd });
  },
  // 给已存在的笔记绑定 / 替换 PDF
  uploadNoteFile: (id, file) => {
    const fd = new FormData();
    fd.append("file", file);
    return requestForm(`/api/admin/notes/items/${id}/upload`, { method: "POST", body: fd });
  },

  // 关于我（访客只读；编辑 / 恢复默认在 /api/admin/about-profile，需管理员）
  getAboutProfile: () => request("/api/about-profile"),
  getAdminAboutProfile: () => request("/api/admin/about-profile"),
  updateAboutProfile: (payload) =>
    request("/api/admin/about-profile", { method: "PUT", body: JSON.stringify(payload) }),
  resetAboutProfile: () =>
    request("/api/admin/about-profile/reset", { method: "POST" }),
};
