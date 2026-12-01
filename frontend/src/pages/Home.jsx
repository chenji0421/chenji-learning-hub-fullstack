import { useEffect, useState } from "react";
import { api } from "../api.js";
import { changelog } from "../data/changelog.js";
import { SITE_INFO } from "../data/site.js";
import renderMarkdown from "../markdown.jsx";
import { Icon } from "../icons.jsx";

// 默认首页模块（后台未配置时使用；后台可改标题 / 显隐 / 排序）
const DEFAULT_MODULES = [
  { key: "about", title: "关于我", visible: true, order: 1 },
  { key: "stats", title: "站点状态", visible: true, order: 2 },
  { key: "recent_notes", title: "最近笔记", visible: true, order: 3 },
  { key: "recent_updates", title: "最近更新", visible: true, order: 4 },
  { key: "links", title: "链接", visible: true, order: 5 },
];

function computeUptime(launchedAt, now) {
  const start = new Date(launchedAt);
  if (Number.isNaN(start.getTime())) return null;
  const totalSec = Math.floor(Math.max(0, now.getTime() - start.getTime()) / 1000);
  const d = Math.floor(totalSec / 86400);
  const h = Math.floor((totalSec % 86400) / 3600);
  const m = Math.floor((totalSec % 3600) / 60);
  return `${d} 天 ${h} 小时 ${m} 分`;
}

function normalizeModules(raw) {
  const list = Array.isArray(raw) && raw.length ? raw : DEFAULT_MODULES;
  return [...list]
    .filter((m) => m && m.key)
    .sort((a, b) => (a.order ?? 99) - (b.order ?? 99))
    .filter((m) => m.visible !== false);
}

export default function Home({ user }) {
  const [profile, setProfile] = useState(null);
  const [notes, setNotes] = useState(null);
  const [health, setHealth] = useState(null);
  const [loaded, setLoaded] = useState(false);
  const [now, setNow] = useState(new Date());

  useEffect(() => {
    Promise.all([
      api.getAboutProfile().catch(() => null),
      api.listKnowledge().catch(() => null),
      api.health().catch(() => null),
    ])
      .then(([p, n, h]) => {
        setProfile(p);
        setNotes(Array.isArray(n) ? n : null);
        setHealth(h);
      })
      .finally(() => setLoaded(true));
    const id = setInterval(() => setNow(new Date()), 30000);
    return () => clearInterval(id);
  }, []);

  const latestVersion = changelog[0] || null;
  const uptime = computeUptime(SITE_INFO.launchedAt, now);
  const modules = normalizeModules(profile?.home_modules);
  const quickLinks = Array.isArray(profile?.quick_links) ? profile.quick_links : [];
  const personalLinks = Array.isArray(profile?.links) ? profile.links : [];
  const recentNotes = (notes || []).slice(0, 4);

  const renderModule = (mod) => {
    if (mod.key === "about") {
      return (
        <div className="home-about-grid">
          {(profile?.hobby_cards || []).map((c, i) => (
            <div className="home-about-card" key={`h${i}`}>
              <span className="home-about-icon">
                <Icon name="star" size={18} />
              </span>
              <h3>{c.title}</h3>
              <p>{c.desc}</p>
            </div>
          ))}
          {(profile?.learning_items || []).map((c, i) => (
            <div className="home-about-card" key={`l${i}`}>
              <span className="home-about-icon">
                <Icon name="notes" size={18} />
              </span>
              <h3>{c.name}</h3>
              <p>{c.desc}</p>
            </div>
          ))}
        </div>
      );
    }
    if (mod.key === "stats") {
      return (
        <div className="stat-grid">
          <div className="stat-card">
            <span className="stat-value">
              {loaded ? (notes === null ? "—" : notes.length) : "…"}
            </span>
            <span className="stat-label">公开知识笔记</span>
          </div>
          <div className="stat-card">
            <span className="stat-value">{latestVersion ? latestVersion.version : "—"}</span>
            <span className="stat-label">当前版本</span>
          </div>
          <div className="stat-card">
            <span className="stat-value">
              {health?.status === "ok" ? "正常" : loaded ? "不可用" : "…"}
            </span>
            <span className="stat-label">后端服务</span>
          </div>
          <div className="stat-card">
            <span className="stat-value">{uptime || "—"}</span>
            <span className="stat-label">上线运行</span>
          </div>
        </div>
      );
    }
    if (mod.key === "recent_notes") {
      return (
        <div className="note-mini-list">
          {!loaded ? (
            <p className="empty-inline">加载中…</p>
          ) : recentNotes.length === 0 ? (
            <p className="empty-inline">还没有公开的知识笔记。</p>
          ) : (
            recentNotes.map((n) => (
              <a className="note-mini-card" href={`#/knowledge/${n.id}`} key={n.id}>
                <span className="note-mini-title">{n.title}</span>
                <span className="note-mini-summary">{n.summary || "—"}</span>
                <span className="note-mini-meta">
                  {new Date(n.updated_at).toLocaleDateString("zh-CN")}
                  {n.tags?.length ? ` · ${n.tags.slice(0, 2).join(" / ")}` : ""}
                </span>
              </a>
            ))
          )}
          <a className="btn btn-sm" href="#/knowledge">
            查看全部笔记
            <Icon name="chevron" size={14} />
          </a>
        </div>
      );
    }
    if (mod.key === "recent_updates") {
      return (
        <>
          <ul className="updates-list">
            {changelog.slice(0, 3).map((u) => (
              <li key={u.version}>
                <span className="updates-version">{u.version}</span>
                <span className="updates-date">{u.date}</span>
                <span className="updates-text">{u.title}</span>
              </li>
            ))}
          </ul>
          <a className="btn btn-sm" href="#/changelog">
            查看全部更新
          </a>
        </>
      );
    }
    if (mod.key === "links") {
      if (personalLinks.length === 0) {
        return <p className="empty-inline">还没有添加个人链接。</p>;
      }
      return (
        <div className="home-links">
          {personalLinks.map((l, i) => (
            <a
              className="btn btn-ghost"
              key={i}
              href={l.url || "#"}
              target={String(l.url || "").startsWith("http") ? "_blank" : undefined}
              rel="noopener noreferrer"
            >
              <Icon name="external" size={15} />
              {l.label || l.url}
            </a>
          ))}
        </div>
      );
    }
    return null;
  };

  return (
    <div className="home">
      <section
        className="home-hero"
        style={
          profile?.cover_url
            ? { backgroundImage: `linear-gradient(rgba(20,16,40,.55), rgba(20,16,40,.75)), url(${JSON.stringify(profile.cover_url)})` }
            : undefined
        }
      >
        <div className="home-hero-body">
          {profile?.avatar_url ? (
            <img className="home-avatar" src={profile.avatar_url} alt="" />
          ) : (
            <span className="home-avatar home-avatar-placeholder">
              <Icon name="account" size={30} />
            </span>
          )}
          <div className="home-hero-text">
            <h1>{profile?.site_title || "沉积 Learning Hub"}</h1>
            {profile?.site_subtitle && (
              <p className="home-subtitle">{profile.site_subtitle}</p>
            )}
            {profile?.description && (
              <p className="home-desc">{profile.description}</p>
            )}
            <div className="home-hero-actions">
              {quickLinks.map((l, i) => (
                <a className="btn btn-primary" key={i} href={l.url || "#"}>
                  {l.label || l.url}
                </a>
              ))}
              {user?.is_admin && (
                <a className="btn btn-ghost" href="#/admin">
                  <Icon name="edit" size={15} />
                  编辑首页
                </a>
              )}
              {!user && (
                <a className="btn btn-ghost" href="#/login">
                  <Icon name="login" size={15} />
                  登录
                </a>
              )}
            </div>
          </div>
        </div>
      </section>

      {profile?.home_markdown && (
        <section className="home-intro-card card">
          {renderMarkdown(profile.home_markdown)}
        </section>
      )}

      {modules.map((mod) => (
        <section className="home-module" key={mod.key}>
          <h2>{mod.title}</h2>
          {renderModule(mod)}
        </section>
      ))}

      <section className="home-module home-footnote">
        <p className="empty-inline">
          本站使用 <code>React + FastAPI + Docker</code> 构建，内容保存在服务器数据库，
          私人资料与 AI 对话仅管理员可见。
        </p>
      </section>
    </div>
  );
}
