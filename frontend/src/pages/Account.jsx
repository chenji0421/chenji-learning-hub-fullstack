import { useEffect, useState } from "react";
import { api } from "../api.js";

// 账号中心：账号信息、密码、手机号、QQ 邮箱绑定。
// 绑定 / 换绑都走「验证当前密码 → 发送验证码 → 输入验证码」三步，
// 只填写联系方式不算绑定，必须收到并校验验证码才算。
export default function Account({ user, onLogout }) {
  // 注意：hooks 必须在「未登录」提前 return 之前调用，否则违反 hooks 规则
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [confirm, setConfirm] = useState("");
  const [error, setError] = useState("");
  const [done, setDone] = useState("");
  const [busy, setBusy] = useState(false);

  // 短信 / 邮件服务是否可用（未开通时对应按钮明确显示「暂不可用」）
  const [availability, setAvailability] = useState({ sms_enabled: false, email_enabled: false });
  // 绑定 / 换绑面板：null 表示关闭
  const [panel, setPanel] = useState(null); // "phone" | "email"
  const [bindStep, setBindStep] = useState("enter"); // enter | verify
  const [bindValue, setBindValue] = useState("");
  const [bindPassword, setBindPassword] = useState("");
  const [bindCode, setBindCode] = useState("");
  const [existingCode, setExistingCode] = useState("");
  const [bindInfo, setBindInfo] = useState(null);
  const [bindError, setBindError] = useState("");
  const [bindBusy, setBindBusy] = useState(false);
  const [securityNotice, setSecurityNotice] = useState("");

  useEffect(() => {
    let alive = true;
    api
      .securityAvailability()
      .then((data) => {
        if (alive) {
          setAvailability({
            sms_enabled: Boolean(data?.sms_enabled),
            email_enabled: Boolean(data?.email_enabled),
          });
        }
      })
      .catch(() => {
        if (alive) setAvailability({ sms_enabled: false, email_enabled: false });
      });
    return () => {
      alive = false;
    };
  }, []);

  if (!user) {
    return (
      <div className="account">
        <h1 className="page-title">账号中心</h1>
        <p className="page-sub">查看登录账号信息、角色和权限。</p>
        <div className="empty-state">
          <span className="empty-icon">🔑</span>
          <h2>还没有登录</h2>
          <p>用账号和密码登录后，可以在这里查看账号信息、修改密码、绑定手机和邮箱。</p>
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

  // 打开绑定 / 换绑面板
  const openPanel = (channel) => {
    setPanel(channel);
    setBindStep("enter");
    setBindValue("");
    setBindPassword("");
    setBindCode("");
    setExistingCode("");
    setBindInfo(null);
    setBindError("");
    setSecurityNotice("");
  };

  const closePanel = () => {
    setPanel(null);
    setBindError("");
  };

  // 第一步：验证当前密码并发送验证码到新联系方式
  const handleBindSend = async (event) => {
    event.preventDefault();
    if (bindBusy) return;
    setBindError("");
    setBindBusy(true);
    try {
      const data =
        panel === "phone"
          ? await api.sendPhoneBind({
              current_password: bindPassword,
              phone: bindValue,
            })
          : await api.sendEmailBind({
              current_password: bindPassword,
              email: bindValue,
            });
      setBindInfo(data);
      setBindCode("");
      setExistingCode("");
      setBindStep("verify");
    } catch (e) {
      setBindError(e.message);
    } finally {
      setBindBusy(false);
    }
  };

  // 第二步：输入验证码完成绑定（换绑时还要验证原联系方式）
  const handleBindConfirm = async (event) => {
    event.preventDefault();
    if (bindBusy || !bindInfo) return;
    setBindError("");
    setBindBusy(true);
    try {
      const base = {
        code: bindCode,
        challenge_token: bindInfo.challenge_token,
        existing_code: existingCode || null,
        existing_challenge_token: bindInfo.existing_challenge_token || null,
      };
      if (panel === "phone") {
        await api.confirmPhoneBind({ ...base, phone: bindValue });
      } else {
        await api.confirmEmailBind({ ...base, email: bindValue });
      }
      setSecurityNotice(
        panel === "phone" ? "手机号已绑定成功。" : "QQ 邮箱已绑定成功。"
      );
      setPanel(null);
      // 通知 App 重新拉取 /me，账号页上的脱敏号码随之更新
      window.dispatchEvent(new Event("auth:changed"));
    } catch (e) {
      setBindError(e.message);
    } finally {
      setBindBusy(false);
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

  const phoneEnabled = availability.sms_enabled;
  const emailEnabled = availability.email_enabled;
  const channelLabel = panel === "phone" ? "手机号" : "QQ 邮箱";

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

      {/* ---------- 账号与安全 ---------- */}
      <section className="account-section">
        <h2 className="account-section-title">账号与安全</h2>
        <p className="account-section-sub">
          绑定手机号和 QQ 邮箱后，忘记密码时可以用短信或邮箱验证码找回，不再依赖 GitHub 或服务器 SSH。
        </p>

        <div className="security-list">
          <div className="security-row">
            <div>
              <div className="security-label">本站账号</div>
              <div className="security-value">@{user.username}</div>
            </div>
          </div>

          <div className="security-row">
            <div>
              <div className="security-label">登录密码</div>
              <div className="security-value">
                {hasPassword ? "已设置" : "尚未设置"}
              </div>
            </div>
            <a className="btn btn-sm" href="#account-password">
              {hasPassword ? "修改密码" : "设置密码"}
            </a>
          </div>

          <div className="security-row">
            <div>
              <div className="security-label">手机号码</div>
              <div className="security-value">
                {user.phone_bound ? user.phone_masked : "尚未绑定"}
              </div>
            </div>
            <button
              type="button"
              className="btn btn-sm"
              onClick={() => openPanel("phone")}
              disabled={!phoneEnabled || !hasPassword}
              title={
                !hasPassword
                  ? "请先设置本地登录密码"
                  : !phoneEnabled
                    ? "短信服务暂不可用"
                    : ""
              }
            >
              {!phoneEnabled
                ? "短信暂不可用"
                : user.phone_bound
                  ? "更换手机"
                  : "绑定手机"}
            </button>
          </div>

          <div className="security-row">
            <div>
              <div className="security-label">QQ 邮箱</div>
              <div className="security-value">
                {user.email_bound ? user.recovery_email_masked : "尚未绑定"}
              </div>
            </div>
            <button
              type="button"
              className="btn btn-sm"
              onClick={() => openPanel("email")}
              disabled={!emailEnabled || !hasPassword}
              title={
                !hasPassword
                  ? "请先设置本地登录密码"
                  : !emailEnabled
                    ? "邮件服务暂不可用"
                    : ""
              }
            >
              {!emailEnabled
                ? "邮箱暂不可用"
                : user.email_bound
                  ? "更换邮箱"
                  : "绑定邮箱"}
            </button>
          </div>
        </div>

        {!hasPassword && (
          <p className="account-note muted">
            先设置本地登录密码，才能绑定手机号或邮箱作为找回密码的方式。
          </p>
        )}
        {securityNotice && <div className="success-box">{securityNotice}</div>}

        {panel && (
          <div className="bind-panel">
            <div className="bind-panel-head">
              <h3>
                {user[panel === "phone" ? "phone_bound" : "email_bound"]
                  ? `更换${channelLabel}`
                  : `绑定${channelLabel}`}
              </h3>
              <button type="button" className="btn btn-sm" onClick={closePanel}>
                关闭
              </button>
            </div>

            {bindStep === "enter" ? (
              <form className="account-form" onSubmit={handleBindSend}>
                <label className="login-field">
                  <span className="login-field-label">
                    {panel === "phone" ? "手机号码（中国大陆 +86）" : "QQ 邮箱地址"}
                  </span>
                  <input
                    type={panel === "phone" ? "tel" : "email"}
                    value={bindValue}
                    onChange={(e) => setBindValue(e.target.value)}
                    placeholder={panel === "phone" ? "13800138000" : "123456789@qq.com"}
                    autoComplete={panel === "phone" ? "tel" : "email"}
                    required
                    disabled={bindBusy}
                  />
                </label>
                <label className="login-field">
                  <span className="login-field-label">当前密码（验证身份）</span>
                  <input
                    type="password"
                    value={bindPassword}
                    onChange={(e) => setBindPassword(e.target.value)}
                    autoComplete="current-password"
                    required
                    disabled={bindBusy}
                  />
                </label>

                {bindError && <div className="error-box">{bindError}</div>}

                <button type="submit" className="btn btn-primary" disabled={bindBusy}>
                  {bindBusy ? "发送中…" : "发送验证码"}
                </button>
              </form>
            ) : (
              <form className="account-form" onSubmit={handleBindConfirm}>
                <p className="bind-sent">
                  验证码已发送至 {bindInfo?.masked_target}，请在 5 分钟内完成验证。
                </p>
                {bindInfo?.requires_existing_code && (
                  <>
                    <div className="bind-warn">
                      你已绑定其他联系方式。为确认是本人操作，还向当前绑定的{" "}
                      {bindInfo.existing_masked} 发送了一条验证码，请一并填写。
                    </div>
                    <label className="login-field">
                      <span className="login-field-label">原联系方式验证码</span>
                      <input
                        type="text"
                        inputMode="numeric"
                        value={existingCode}
                        onChange={(e) => setExistingCode(e.target.value)}
                        autoComplete="one-time-code"
                        maxLength={8}
                        required
                        disabled={bindBusy}
                      />
                    </label>
                  </>
                )}
                <label className="login-field">
                  <span className="login-field-label">新{channelLabel}验证码</span>
                  <input
                    type="text"
                    inputMode="numeric"
                    value={bindCode}
                    onChange={(e) => setBindCode(e.target.value)}
                    autoComplete="one-time-code"
                    maxLength={8}
                    required
                    disabled={bindBusy}
                  />
                </label>

                {bindError && <div className="error-box">{bindError}</div>}

                <div className="bind-actions">
                  <button type="submit" className="btn btn-primary" disabled={bindBusy}>
                    {bindBusy ? "验证中…" : "确认绑定"}
                  </button>
                  <button
                    type="button"
                    className="btn"
                    onClick={() => {
                      setBindStep("enter");
                      setBindError("");
                    }}
                    disabled={bindBusy}
                  >
                    返回重新填写
                  </button>
                </div>
              </form>
            )}
          </div>
        )}
      </section>

      {/* ---------- 密码 ---------- */}
      <section className="account-section" id="account-password">
        {hasPassword ? (
          <>
            <h2 className="account-section-title">修改密码</h2>
            <p className="account-section-sub">
              修改后旧密码立即失效，所有其他已登录设备也会退出，当前浏览器会自动保持登录。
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
          </>
        ) : (
          <>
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
          </>
        )}
      </section>

      <div className="account-note muted">
        账号使用本站自己的账号 + 密码体系；手机号与 QQ 邮箱验证码只用于找回密码，
        不会出现在日志、网址或浏览器持久化存储里。
      </div>
    </div>
  );
}
