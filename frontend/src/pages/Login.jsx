import { useState } from "react";
import { api } from "../api.js";

export default function Login() {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);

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
      </div>
    </div>
  );
}
