import { useEffect, useState } from "react";
import { api } from "../api.js";

export default function Login() {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  // GitHub 备用入口是否可用；用不了就隐藏，不影响账号登录
  const [githubEnabled, setGithubEnabled] = useState(false);
  const [githubLoading, setGithubLoading] = useState(false);

  // 页面加载只探测「GitHub 备用入口是否可用」，不生成 OAuth state、不跳转。
  // 真正开始 OAuth 要等用户点击按钮，避免渲染 / 重渲染反复覆盖正在进行的 state。
  useEffect(() => {
    api
      .githubStatus()
      .then((data) => setGithubEnabled(Boolean(data?.enabled)))
      .catch(() => setGithubEnabled(false));
  }, []);

  // 用户点击「使用 GitHub 登录」时才真正发起：拿到带一次性 state 的授权地址再跳转
  const handleGithubLogin = async () => {
    if (githubLoading) return;
    setError("");
    setGithubLoading(true);
    try {
      const url = await api.githubLoginUrl();
      if (url) {
        window.location.href = url; // 跳去 GitHub 授权；回调由后端校验 state 后写 Cookie 再跳回
      } else {
        setGithubEnabled(false);
        setGithubLoading(false);
      }
    } catch (e) {
      setError(e.message || "无法开始 GitHub 登录");
      setGithubLoading(false);
    }
  };

  const handleSubmit = async (event) => {
    event.preventDefault(); // 表单提交，回车即可登录
    if (loading) return;
    setError("");
    setLoading(true);
    try {
      const user = await api.login(username.trim(), password);
      window.dispatchEvent(new Event("auth:changed"));
      window.location.hash = user?.is_admin ? "#/admin" : "#/account";
    } catch (e) {
      setError(e.message);
      setPassword(""); // 失败后清掉密码，避免误重复提交
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="login-page">
      <div className="login">
        <span className="login-logo">📚</span>
        <h1>登录 沉积 Learning Hub</h1>
        <p>用账号和密码登录。访客无需登录即可查看文章和计划。</p>

        <form className="login-form" onSubmit={handleSubmit}>
          <label className="login-field">
            <span className="login-field-label">账号</span>
            <input
              type="text"
              name="username"
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              autoComplete="username"
              placeholder="请输入账号"
              required
              autoFocus
              disabled={loading}
            />
          </label>

          <label className="login-field">
            <span className="login-field-label">密码</span>
            <input
              type="password"
              name="password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              autoComplete="current-password"
              placeholder="请输入密码"
              required
              disabled={loading}
            />
          </label>

          {error && <div className="error-box">{error}</div>}

          <button type="submit" className="btn btn-primary" disabled={loading}>
            {loading ? "登录中…" : "登录"}
          </button>
        </form>

        <p className="login-forgot">
          <a href="#/forgot">忘记密码？用手机或邮箱验证码找回</a>
        </p>

        <ul className="login-feature-list">
          <li>✅ 登录后可进入管理后台写文章</li>
          <li>✅ 可维护每天的计划</li>
          <li>✅ 非管理员仅可浏览，不能修改</li>
        </ul>

        {githubEnabled && (
          <div className="login-alt">
            <span className="muted">
              账号登录不依赖 GitHub，国内网络下更稳定。以下入口仅作备用。
            </span>
            <button
              type="button"
              className="btn btn-sm"
              onClick={handleGithubLogin}
              disabled={githubLoading}
            >
              {githubLoading ? "正在跳转…" : "使用 GitHub 登录（备用）"}
            </button>
          </div>
        )}
      </div>
    </div>
  );
}
