import { useState } from "react";
import { api } from "../api.js";

export default function Account({ user, onLogout }) {
  // 注意：hooks 必须在「未登录」提前 return 之前调用，否则违反 hooks 规则
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [confirm, setConfirm] = useState("");
  const [error, setError] = useState("");
  const [done, setDone] = useState("");
  const [busy, setBusy] = useState(false);

  if (!user) {
    return (
      <div className="account">
        <h1 className="page-title">账号中心</h1>
        <p className="page-sub">查看登录账号信息、角色和权限。</p>
        <div className="empty-state">
          <span className="empty-icon">🔑</span>
          <h2>还没有登录</h2>
          <p>用账号和密码登录后，可以在这里查看账号信息、修改密码。</p>
          <a className="btn btn-primary" href="#/login">
            去登录
          </a>
        </div>
      </div>
    );
  }

  // 后端只返回布尔值 has_password，前端据此在两种表单间切换：
  // 还没有本地密码 → 「设置本地密码」（不要当前密码）；
  // 已经有本地密码 → 「修改密码」（必须验当前密码）。
  const hasPassword = !!user.has_password;

  const handleChangePassword = async (event) => {
    event.preventDefault();
    if (busy) return;
    setError("");
    setDone("");
    setBusy(true);
    try {
      await api.changePassword({
        current_password: current,
        new_password: next,
        confirm_new_password: confirm,
      });
      setDone("密码已修改，新密码立即生效，旧密码同时失效。");
      setCurrent("");
      setNext("");
      setConfirm("");
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  };

  // 首次设置本地密码：只对还没有本地密码的账号（如老的 GitHub 账号）显示，
  // 因此不需要当前密码。成功后通知 App 重新拉取 /me，has_password 变为 true，
  // 表单会自动切换成正常的「修改密码」。
  const handleSetPassword = async (event) => {
    event.preventDefault();
    if (busy) return;
    setError("");
    setDone("");
    setBusy(true);
    try {
      await api.setPassword({
        new_password: next,
        confirm_new_password: confirm,
      });
      setDone("本地密码已设置，现在可以直接用「账号 + 密码」登录了。");
      setNext("");
      setConfirm("");
      window.dispatchEvent(new Event("auth:changed"));
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  };

  // 两种表单共用的「新密码 / 确认新密码」两个输入框（字段与校验完全一致）
  const newPasswordFields = (
    <>
      <label className="login-field">
        <span className="login-field-label">新密码（至少 8 位）</span>
        <input
          type="password"
          value={next}
          onChange={(e) => setNext(e.target.value)}
          autoComplete="new-password"
          minLength={8}
          required
          disabled={busy}
        />
      </label>
      <label className="login-field">
        <span className="login-field-label">确认新密码</span>
        <input
          type="password"
          value={confirm}
          onChange={(e) => setConfirm(e.target.value)}
          autoComplete="new-password"
          minLength={8}
          required
          disabled={busy}
        />
      </label>
    </>
  );

  return (
    <div className="account">
      <h1 className="page-title">账号中心</h1>
      <p className="page-sub">当前登录的账号信息。</p>

      <div className="account-card">
        {user.avatar_url ? (
          <img
            src={user.avatar_url}
            alt=""
            width="72"
            height="72"
            className="account-avatar"
          />
        ) : (
          <span className="avatar avatar-placeholder account-avatar" aria-hidden="true">
            {(user.name || user.username || "我").slice(0, 1)}
          </span>
        )}
        <div className="account-info">
          <div className="account-name">{user.name || user.username}</div>
          <div className="account-username">@{user.username}</div>
          <div className="account-role">
            {user.is_admin ? (
              <span className="role-badge">管理员</span>
            ) : (
              <span className="badge badge-reader">读者</span>
            )}
            <span className="muted">
              {" "}· 本地密码：{hasPassword ? "已设置" : "尚未设置"}
              {user.email ? ` · ${user.email}` : ""}
            </span>
          </div>
          {!user.is_admin && (
            <p className="account-no-admin">暂无管理权限，只能浏览内容。</p>
          )}
        </div>
      </div>

      <div className="account-actions">
        {user.is_admin && (
          <a className="btn btn-primary" href="#/admin">
            ⚙️ 进入管理后台
          </a>
        )}
        <button className="btn" onClick={onLogout}>
          退出登录
        </button>
      </div>

      {hasPassword ? (
        <section className="account-section">
          <h2 className="account-section-title">修改密码</h2>
          <p className="account-section-sub">
            修改后旧密码立即失效，当前浏览器会自动保持登录。
          </p>
          <form className="account-form" onSubmit={handleChangePassword}>
            <label className="login-field">
              <span className="login-field-label">当前密码</span>
              <input
                type="password"
                value={current}
                onChange={(e) => setCurrent(e.target.value)}
                autoComplete="current-password"
                required
                disabled={busy}
              />
            </label>
            {newPasswordFields}

            {error && <div className="error-box">{error}</div>}
            {done && <div className="success-box">{done}</div>}

            <button type="submit" className="btn btn-primary" disabled={busy}>
              {busy ? "提交中…" : "修改密码"}
            </button>
          </form>
        </section>
      ) : (
        <section className="account-section">
          <h2 className="account-section-title">设置本地密码</h2>
          <p className="account-section-sub">
            当前账号还没有本地密码（之前是通过 GitHub 登录的）。设置之后就能直接用
            「账号 + 密码」登录本站，不再依赖 GitHub。
          </p>
          <form className="account-form" onSubmit={handleSetPassword}>
            {newPasswordFields}

            {error && <div className="error-box">{error}</div>}
            {done && <div className="success-box">{done}</div>}

            <button type="submit" className="btn btn-primary" disabled={busy}>
              {busy ? "提交中…" : "设置本地密码"}
            </button>
          </form>
        </section>
      )}

      <div className="account-note muted">
        账号使用本站自己的账号 + 密码体系，登录不依赖 GitHub 等第三方服务。
      </div>
    </div>
  );
}
