import { useEffect, useState } from "react";
import { api } from "../api.js";
import renderMarkdown from "../markdown.jsx";
import { Icon } from "../icons.jsx";

// 首页可编辑化（v1.7.0）：复用关于我编辑接口（/api/admin/about-profile）。
// 保存后直接存数据库，刷新即持久化，不需要重新构建或部署。
const DEFAULT_MODULES = [
  { key: "about", title: "关于我", visible: true, order: 1 },
  { key: "stats", title: "站点状态", visible: true, order: 2 },
  { key: "recent_notes", title: "最近笔记", visible: true, order: 3 },
  { key: "recent_updates", title: "最近更新", visible: true, order: 4 },
  { key: "links", title: "链接", visible: true, order: 5 },
];

export default function HomeEditor({ showMsg }) {
  const [form, setForm] = useState(null);
  const [saving, setSaving] = useState(false);
  const [preview, setPreview] = useState(false);

  useEffect(() => {
    api
      .getAdminAboutProfile()
      .then((p) => {
        const modules =
          Array.isArray(p.home_modules) && p.home_modules.length
            ? p.home_modules
            : DEFAULT_MODULES;
        setForm({
          site_title: p.site_title || "",
          site_subtitle: p.site_subtitle || "",
          description: p.description || "",
          avatar_url: p.avatar_url || "",
          cover_url: p.cover_url || "",
          home_markdown: p.home_markdown || "",
          links: Array.isArray(p.links) ? p.links : [],
          quick_links: Array.isArray(p.quick_links) ? p.quick_links : [],
          home_modules: modules.map((m) => ({ ...m })),
        });
      })
      .catch((e) => showMsg(e.message, true));
  }, []);

  if (!form) return <p className="empty-inline">加载首页配置中…</p>;

  const set = (k, v) => setForm((f) => ({ ...f, [k]: v }));

  const setItem = (listKey, idx, field, value) => {
    setForm((f) => {
      const list = f[listKey].map((item, i) =>
        i === idx ? { ...item, [field]: value } : item
      );
      return { ...f, [listKey]: list };
    });
  };
  const addItem = (listKey) =>
    setForm((f) => ({ ...f, [listKey]: [...f[listKey], { label: "", url: "" }] }));
  const removeItem = (listKey, idx) =>
    setForm((f) => ({ ...f, [listKey]: f[listKey].filter((_, i) => i !== idx) }));

  const save = async () => {
    setSaving(true);
    try {
      const payload = {
        site_title: form.site_title,
        site_subtitle: form.site_subtitle,
        description: form.description,
        avatar_url: form.avatar_url,
        cover_url: form.cover_url,
        home_markdown: form.home_markdown,
        links: form.links.filter((l) => l.label || l.url),
        quick_links: form.quick_links.filter((l) => l.label || l.url),
        home_modules: form.home_modules.map((m, i) => ({ ...m, order: Number(m.order) || i + 1 })),
      };
      await api.updateAboutProfile(payload);
      showMsg("首页已保存");
    } catch (e) {
      showMsg(e.message, true);
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="wb-grid">
      <section className="wb-card">
        <div className="he-head">
          <h2>首页编辑</h2>
          <div className="he-head-actions">
            <button type="button" className="btn btn-sm" onClick={() => setPreview((v) => !v)}>
              <Icon name="eye" size={15} />
              {preview ? "编辑" : "预览"}
            </button>
            <a className="btn btn-sm" href="#/" target="_blank" rel="noopener noreferrer">
              <Icon name="external" size={15} />
              打开前台
            </a>
            <button type="button" className="btn btn-primary btn-sm" onClick={save} disabled={saving}>
              <Icon name="save" size={15} />
              {saving ? "保存中…" : "保存"}
            </button>
          </div>
        </div>

        {preview ? (
          <div className="he-preview">
            <h1>{form.site_title}</h1>
            <p className="muted">{form.site_subtitle}</p>
            <p>{form.description}</p>
            <div className="he-preview-body">{renderMarkdown(form.home_markdown)}</div>
          </div>
        ) : (
          <div className="he-form">
            <label className="he-field">
              <span>站点标题</span>
              <input value={form.site_title} onChange={(e) => set("site_title", e.target.value)} />
            </label>
            <label className="he-field">
              <span>副标题</span>
              <input value={form.site_subtitle} onChange={(e) => set("site_subtitle", e.target.value)} />
            </label>
            <label className="he-field">
              <span>个人介绍</span>
              <textarea rows={3} value={form.description} onChange={(e) => set("description", e.target.value)} />
            </label>
            <div className="he-two">
              <label className="he-field">
                <span>头像地址</span>
                <input value={form.avatar_url} onChange={(e) => set("avatar_url", e.target.value)} placeholder="https://…" />
              </label>
              <label className="he-field">
                <span>封面地址</span>
                <input value={form.cover_url} onChange={(e) => set("cover_url", e.target.value)} placeholder="https://…" />
              </label>
            </div>
            <label className="he-field">
              <span>首页正文（Markdown，支持公式 / 代码）</span>
              <textarea rows={7} value={form.home_markdown} onChange={(e) => set("home_markdown", e.target.value)} />
            </label>

            <div className="he-subhead">快捷入口</div>
            {form.quick_links.map((l, i) => (
              <div className="he-list-row" key={`q${i}`}>
                <input value={l.label || ""} placeholder="名称" onChange={(e) => setItem("quick_links", i, "label", e.target.value)} />
                <input value={l.url || ""} placeholder="#/knowledge 或 https://…" onChange={(e) => setItem("quick_links", i, "url", e.target.value)} />
                <button type="button" className="icon-btn" onClick={() => removeItem("quick_links", i)} aria-label="删除">
                  <Icon name="trash" size={16} />
                </button>
              </div>
            ))}
            <button type="button" className="btn btn-sm" onClick={() => addItem("quick_links")}>
              <Icon name="plus" size={15} />添加快捷入口
            </button>

            <div className="he-subhead">个人链接</div>
            {form.links.map((l, i) => (
              <div className="he-list-row" key={`l${i}`}>
                <input value={l.label || ""} placeholder="名称" onChange={(e) => setItem("links", i, "label", e.target.value)} />
                <input value={l.url || ""} placeholder="https://…" onChange={(e) => setItem("links", i, "url", e.target.value)} />
                <button type="button" className="icon-btn" onClick={() => removeItem("links", i)} aria-label="删除">
                  <Icon name="trash" size={16} />
                </button>
              </div>
            ))}
            <button type="button" className="btn btn-sm" onClick={() => addItem("links")}>
              <Icon name="plus" size={15} />添加链接
            </button>

            <div className="he-subhead">模块显示 / 排序</div>
            {form.home_modules.map((m, i) => (
              <div className="he-module-row" key={m.key || i}>
                <label className="he-check">
                  <input
                    type="checkbox"
                    checked={m.visible !== false}
                    onChange={(e) =>
                      setForm((f) => ({
                        ...f,
                        home_modules: f.home_modules.map((x, j) =>
                          j === i ? { ...x, visible: e.target.checked } : x
                        ),
                      }))
                    }
                  />
                  显示
                </label>
                <input
                  value={m.title || ""}
                  placeholder="模块标题"
                  onChange={(e) =>
                    setForm((f) => ({
                      ...f,
                      home_modules: f.home_modules.map((x, j) =>
                        j === i ? { ...x, title: e.target.value } : x
                      ),
                    }))
                  }
                />
                <span className="he-module-key">{m.key}</span>
                <input
                  type="number"
                  className="he-order"
                  value={m.order ?? i + 1}
                  onChange={(e) =>
                    setForm((f) => ({
                      ...f,
                      home_modules: f.home_modules.map((x, j) =>
                        j === i ? { ...x, order: Number(e.target.value) } : x
                      ),
                    }))
                  }
                />
              </div>
            ))}
          </div>
        )}
      </section>
    </div>
  );
}
