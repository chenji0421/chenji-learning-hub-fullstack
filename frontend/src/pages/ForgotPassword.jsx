import { useEffect, useState } from "react";
import { api } from "../api.js";

// 忘记密码：验证码只会发送到该账号「已验证绑定」的手机号或 QQ 邮箱。
// 未登录用户不能临时指定别的手机/邮箱作为接收地址；服务端以数据库里的绑定为准。
export default function ForgotPassword() {
  const [channel, setChannel] = useState("email");
  const [username, setUsername] = useState("");
  const [contact, setContact] = useState("");
  const [code, setCode] = useState("");
  const [challengeToken, setChallengeToken] = useState("");
  const [next, setNext] = useState("");
  const [confirm, setConfirm] = useState("");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [loading, setLoading] = useState(false);
  const [sending, setSending] = useState(false);
  const [cooldown, setCooldown] = useState(0);
  const [done, setDone] = useState(false);
  const [availability, setAvailability] = useState({ sms_enabled: false, email_enabled: false });

  // 探测哪些找回方式已开通（只读，不发送任何验证码）
  useEffect(() => {
    let alive = true;
    api
      .securityAvailability()
      .then((data) => {
        if (!alive) return;
        const nextAvail = {
          sms_enabled: Boolean(data?.sms_enabled),
          email_enabled: Boolean(data?.email_enabled),
        };
        setAvailability(nextAvail);
        // 默认选中一个已开通的渠道；都未开通时保留默认值并提示
        if (!nextAvail.email_enabled && nextAvail.sms_enabled) setChannel("sms");
      })
      .catch(() => {});
    return () => {
      alive = false;
    };
  }, []);

  // 60 秒重发倒计时
  useEffect(() => {
    if (cooldown <= 0) return undefined;
    const timer = setTimeout(() => setCooldown((n) => n - 1), 1000);
    return () => clearTimeout(timer);
  }, [cooldown]);

  const channelEnabled =
    channel === "email" ? availability.email_enabled : availability.sms_enabled;

  const handleSend = async () => {
    if (sending) return;
    setError("");
    setNotice("");
    if (!username.trim()) {
      setError("请先填写本站账号");
      return;
    }
    setSending(true);
    try {
      const data = await api.sendPasswordRecovery({
        username: username.trim(),
        channel,
      });
      setChallengeToken(data?.challenge_token || "");
      setNotice(
        `如果该账号已绑定${channel === "email" ? "QQ 邮箱" : "手机号"}，验证码已发送到绑定地址，请 5 分钟内填写。`
      );
      setCooldown(60);
    } catch (e) {
      setError(e.message);
    } finally {
      setSending(false);
    }
  };

  const handleSubmit = async (event) => {
    event.preventDefault();
    if (loading) return;
    setError("");
    setLoading(true);
    try {
      await api.confirmPasswordRecovery({
        username: username.trim(),
        channel,
        contact: contact.trim(),
        code: code.trim(),
        challenge_token: challengeToken,
        new_password: next,
        confirm_new_password: confirm,
      });
      setDone(true);
      setCode("");
      setNext("");
      setConfirm("");
    } catch (e) {
      setError(e.message);
    } finally {
      setLoading(false);
    }
  };

  if (done) {
    return (
      <div className="login-page">
        <div className="login">
          <span className="login-logo">🔓</span>
          <h1>密码已重置</h1>
          <div className="success-box">
            新密码已经生效，之前所有登录会话已全部失效。请用新密码重新登录。
          </div>
          <p className="login-forgot">
            <a href="#/login">去登录</a>
          </p>
        </div>
      </div>
    );
  }

  return (
    <div className="login-page">
      <div className="login">
        <span className="login-logo">🔑</span>
        <h1>找回密码</h1>
        <p>
          验证码只会发送到该账号已验证绑定的手机号或 QQ 邮箱。还没绑定的话，请先用密码登录后在「账号」页绑定。
        </p>

        <div className="login-tabs">
          <button
            type="button"
            className={channel === "sms" ? "active" : ""}
            onClick={() => setChannel("sms")}
            disabled={!availability.sms_enabled}
            title={availability.sms_enabled ? "" : "短信服务暂不可用"}
          >
            手机短信
          </button>
          <button
            type="button"
            className={channel === "email" ? "active" : ""}
            onClick={() => setChannel("email")}
            disabled={!availability.email_enabled}
            title={availability.email_enabled ? "" : "邮件服务暂不可用"}
          >
            QQ 邮箱
          </button>
        </div>

        {!availability.sms_enabled && !availability.email_enabled && (
          <div className="error-box">
            手机找回与邮箱找回暂时都不可用，请稍后再试，或联系管理员。
          </div>
        )}

        <form className="login-form" onSubmit={handleSubmit}>
          <label className="login-field">
            <span className="login-field-label">账号</span>
            <input
              type="text"
              name="username"
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              autoComplete="username"
              placeholder="请输入本站账号"
              required
              autoFocus
              disabled={loading}
            />
          </label>

          <label className="login-field">
            <span className="login-field-label">
              {channel === "email" ? "已绑定的 QQ 邮箱" : "已绑定的手机号"}
            </span>
            <input
              type={channel === "email" ? "email" : "tel"}
              name="contact"
              value={contact}
              onChange={(e) => setContact(e.target.value)}
              placeholder={channel === "email" ? "123456789@qq.com" : "13800138000"}
              autoComplete={channel === "email" ? "email" : "tel"}
              required
              disabled={loading}
            />
          </label>

          <label className="login-field">
            <span className="login-field-label">验证码</span>
            <div className="code-row">
              <input
                type="text"
                name="code"
                inputMode="numeric"
                value={code}
                onChange={(e) => setCode(e.target.value)}
                autoComplete="one-time-code"
                maxLength={8}
                required
                disabled={loading}
              />
              <button
                type="button"
                className="btn btn-sm"
                onClick={handleSend}
                disabled={sending || cooldown > 0 || !channelEnabled || loading}
              >
                {sending
                  ? "发送中…"
                  : cooldown > 0
                    ? `${cooldown} 秒后重发`
                    : "发送验证码"}
              </button>
            </div>
          </label>

          <label className="login-field">
            <span className="login-field-label">新密码（至少 8 位）</span>
            <input
              type="password"
              name="new_password"
              value={next}
              onChange={(e) => setNext(e.target.value)}
              autoComplete="new-password"
              minLength={8}
              required
              disabled={loading}
            />
          </label>

          <label className="login-field">
            <span className="login-field-label">确认新密码</span>
            <input
              type="password"
              name="confirm_new_password"
              value={confirm}
              onChange={(e) => setConfirm(e.target.value)}
              autoComplete="new-password"
              minLength={8}
              required
              disabled={loading}
            />
          </label>

          {notice && <div className="success-box">{notice}</div>}
          {error && <div className="error-box">{error}</div>}

          <button type="submit" className="btn btn-primary" disabled={loading}>
            {loading ? "提交中…" : "重置密码"}
          </button>
        </form>

        <p className="login-forgot">
          <a href="#/login">返回登录</a>
        </p>
      </div>
    </div>
  );
}
