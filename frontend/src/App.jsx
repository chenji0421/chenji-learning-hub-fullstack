import { useEffect, useState } from "react";
import { api } from "./api.js";
import { Icon } from "./icons.jsx";
import Home from "./pages/Home.jsx";
import ArticleDetail from "./pages/ArticleDetail.jsx";
import Plans from "./pages/Plans.jsx";
import Changelog from "./pages/Changelog.jsx";
import Account from "./pages/Account.jsx";
import Login from "./pages/Login.jsx";
import ForgotPassword from "./pages/ForgotPassword.jsx";
import Admin from "./pages/Admin.jsx";
import Library from "./pages/Library.jsx";
import Knowledge from "./pages/Knowledge.jsx";
import KnowledgeDetail from "./pages/KnowledgeDetail.jsx";
import AI from "./pages/AI.jsx";

const THEME_KEY = "chl_theme";
const COLLAPSE_KEY = "chl_sidebar_collapsed";

// 极简 hash 路由：不引入 react-router，保持依赖最小
function parseHash() {
  const hash = window.location.hash.replace(/^#\/?/, "");
  return hash.split("?")[0];
}

// 主导航（v1.7.0 精简为四个模块）
const MAIN_NAV = [
  { key: "", label: "首页", icon: "home" },
  { key: "library", label: "资料库", icon: "library" },
  { key: "knowledge", label: "知识库", icon: "notes" },
  { key: "ai", label: "知识 Agent", icon: "ai" },
];

export default function App() {
  const [route, setRoute] = useState(parseHash());
  const [user, setUser] = useState(null);
  const [authReady, setAuthReady] = useState(false);
  const [mobileOpen, setMobileOpen] = useState(false);
  const [theme, setTheme] = useState(() => {
    const saved = localStorage.getItem(THEME_KEY);
    if (saved) return saved;
    return window.matchMedia?.("(prefers-color-scheme: dark)").matches
      ? "dark"
      : "light";
  });
  const [collapsed, setCollapsed] = useState(
    () => localStorage.getItem(COLLAPSE_KEY) === "1"
  );

  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    localStorage.setItem(THEME_KEY, theme);
  }, [theme]);

  const toggleTheme = () => setTheme((t) => (t === "dark" ? "light" : "dark"));
  const toggleCollapsed = () =>
    setCollapsed((c) => {
      const next = !c;
      localStorage.setItem(COLLAPSE_KEY, next ? "1" : "0");
      return next;
    });

  useEffect(() => {
    const onHashChange = () => {
      setRoute(parseHash());
      setMobileOpen(false);
    };
    window.addEventListener("hashchange", onHashChange);
    return () => window.removeEventListener("hashchange", onHashChange);
  }, []);

  useEffect(() => {
    const loadUser = () => {
      api
        .me()
        .then(setUser)
        .catch(() => setUser(null))
        .finally(() => setAuthReady(true));
    };
    loadUser();
    const onAuth = () => loadUser();
    window.addEventListener("auth:changed", onAuth);
    return () => window.removeEventListener("auth:changed", onAuth);
  }, []);

  const handleLogout = async () => {
    try {
      await api.logout();
    } catch (e) {
      // 后端登出是幂等的，网络失败也照常当作已退出
    }
    setUser(null);
    window.dispatchEvent(new Event("auth:changed"));
    window.location.hash = "#/";
  };

  let page;
  if (route.startsWith("knowledge/")) {
    page = <KnowledgeDetail id={route.split("/")[1]} user={user} />;
  } else if (route === "knowledge" || route === "notes" || route === "articles") {
    // 文章与学习笔记已整合为统一知识笔记；旧链接仍可访问
    page = <Knowledge user={user} />;
  } else if (route.startsWith("articles/")) {
    // 旧文章详情链接兼容（articles 表归档保留）
    page = <ArticleDetail id={route.split("/")[1]} />;
  } else if (route === "library") {
    page = <Library user={user} />;
  } else if (route === "ai") {
    page = <AI user={user} />;
  } else if (route === "about") {
    page = <Home user={user} />;
  } else if (route === "plans" || route.startsWith("plans/")) {
    // 计划已移出主导航，历史数据安全归档；旧深链仍可只读查看
    page = <Plans user={user} hashPath={route} />;
  } else if (route === "changelog") {
    page = <Changelog />;
  } else if (route === "account") {
    page = <Account user={user} onLogout={handleLogout} />;
  } else if (route === "login") {
    page = <Login />;
  } else if (route === "forgot") {
    page = <ForgotPassword />;
  } else if (route === "admin") {
    page = <Admin user={user} authReady={authReady} />;
  } else {
    page = <Home user={user} />;
  }

  const isActive = (key) => {
    if (key === "") return route === "" || route === "home" || route === "about";
    if (key === "knowledge")
      return ["knowledge", "articles", "notes"].some(
        (k) => route === k || route.startsWith(k + "/")
      );
    if (key === "library") return route === "library";
    if (key === "ai") return route === "ai";
    if (key === "changelog") return route === "changelog";
    if (key === "account") return route === "account";
    if (key === "admin") return route === "admin";
    if (key === "login") return route === "login";
    return false;
  };

  const bottomItems = [
    { key: "changelog", label: "更新日志", icon: "changelog" },
    { key: "account", label: "个人账户", icon: "account" },
    ...(user && user.is_admin
      ? [{ key: "admin", label: "管理后台", icon: "admin" }]
      : []),
    ...(user ? [] : [{ key: "login", label: "登录", icon: "login" }]),
  ];

  const navLink = (item) => (
    <a
      key={item.key}
      href={`#/${item.key}`}
      className={isActive(item.key) ? "active" : ""}
      title={item.label}
    >
      <span className="nav-icon">
        <Icon name={item.icon} size={19} />
      </span>
      <span className="nav-text">{item.label}</span>
    </a>
  );

  return (
    <div className="app-shell">
      {mobileOpen && (
        <button
          type="button"
          className="sidebar-scrim"
          aria-label="关闭菜单"
          onClick={() => setMobileOpen(false)}
        />
      )}
      <aside
        className={`sidebar${collapsed ? " collapsed" : ""}${
          mobileOpen ? " mobile-open" : ""
        }`}
      >
        <div className="sidebar-head">
          <a href="#/" className="logo" title="沉积 Learning Hub">
            <span className="logo-mark">沉</span>
            <span className="logo-text">
              <span className="logo-title">沉积</span>
              <span className="logo-sub">Knowledge Hub</span>
            </span>
          </a>
          <button
            type="button"
            className="sidebar-toggle"
            onClick={toggleCollapsed}
            title={collapsed ? "展开侧边栏" : "收起侧边栏"}
            aria-label={collapsed ? "展开侧边栏" : "收起侧边栏"}
          >
            <Icon name={collapsed ? "chevron" : "arrowLeft"} size={16} />
          </button>
        </div>

        <nav className="sidebar-nav">
          <div className="sidebar-nav-label">工作区</div>
          {MAIN_NAV.map(navLink)}
          <div className="sidebar-nav-label">设置</div>
          {bottomItems.map(navLink)}
        </nav>

        <div className="sidebar-foot">
          <div className="sidebar-user">
            {user ? (
              <>
                {user.avatar_url ? (
                  <img
                    src={user.avatar_url}
                    alt=""
                    width="34"
                    height="34"
                    className="avatar"
                    title={user.username}
                  />
                ) : (
                  <span className="avatar avatar-placeholder" aria-hidden="true">
                    {(user.name || user.username || "我").slice(0, 1)}
                  </span>
                )}
                <div className="sidebar-user-info">
                  <span className="sidebar-user-name" title={user.username}>
                    {user.username}
                  </span>
                  <span className="sidebar-user-role">
                    {user.is_admin ? "管理员" : "读者"}
                  </span>
                </div>
                <button
                  type="button"
                  className="nav-logout"
                  onClick={handleLogout}
                  title="退出登录"
                >
                  退出
                </button>
              </>
            ) : (
              <>
                <span className="avatar avatar-placeholder" aria-hidden="true">
                  <Icon name="account" size={18} />
                </span>
                <div className="sidebar-user-info">
                  <span className="sidebar-user-name">未登录</span>
                  <span className="sidebar-user-role">登录后管理资料</span>
                </div>
                <a href="#/login" className="nav-logout" title="去登录">
                  登录
                </a>
              </>
            )}
          </div>
          <div className="sidebar-tools">
            <div className="site-footer">FastAPI + React · chenji0421</div>
          </div>
        </div>
      </aside>

      <main className="main-area">
        <div className="topbar">
          <div className="topbar-brand">
            <button
              type="button"
              className="icon-btn topbar-menu"
              onClick={() => setMobileOpen((v) => !v)}
              aria-label="菜单"
            >
              <Icon name="menu" size={20} />
            </button>
            <a href="#/" className="topbar-logo">
              沉积 Learning Hub
            </a>
          </div>
          <div className="topbar-right">
            {user && (
              <a className="topbar-user" href="#/account" title={user.username}>
                {user.avatar_url ? (
                  <img
                    src={user.avatar_url}
                    alt=""
                    width="24"
                    height="24"
                    className="avatar"
                  />
                ) : (
                  <span className="avatar avatar-placeholder" aria-hidden="true">
                    {(user.name || user.username || "我").slice(0, 1)}
                  </span>
                )}
                <span className="topbar-username">
                  {user.username}
                  {user.is_admin ? " · 管理员" : ""}
                </span>
              </a>
            )}
            <button
              type="button"
              className="icon-btn topbar-theme"
              onClick={toggleTheme}
              title={theme === "dark" ? "切换到浅色模式" : "切换到深色模式"}
              aria-label={theme === "dark" ? "切换到浅色模式" : "切换到深色模式"}
            >
              <Icon name={theme === "dark" ? "sun" : "moon"} size={18} />
            </button>
          </div>
        </div>

        <div className="page-content">{page}</div>
      </main>
    </div>
  );
}
