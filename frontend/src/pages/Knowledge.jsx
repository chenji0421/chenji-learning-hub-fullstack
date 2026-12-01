import { useCallback, useEffect, useMemo, useState } from "react";
import { api } from "../api.js";
import { Icon } from "../icons.jsx";
import renderMarkdown from "../markdown.jsx";

const EMPTY = {
  title: "",
  summary: "",
  folder: "",
  tagsInput: "",
  content: "",
  library_file_id: "",
  is_public: false,
};

function sourceLabel(note) {
  if (note.source === "article") return "旧文章";
  if (note.source === "note_item") return "PDF 笔记";
  if (note.source === "ai") return "AI 整理";
  return "笔记";
}

export default function Knowledge({ user }) {
  const isAdmin = !!(user && user.is_admin);
  const [notes, setNotes] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [q, setQ] = useState("");
  const [folder, setFolder] = useState("");
  const [tag, setTag] = useState("");
  const [creating, setCreating] = useState(false);
  const [form, setForm] = useState(EMPTY);
  const [saving, setSaving] = useState(false);
  const [libFiles, setLibFiles] = useState([]);

  useEffect(() => {
    if (!isAdmin) return;
    api
      .listLibraryFiles({})
      .then((f) => setLibFiles((Array.isArray(f) ? f : []).filter((x) => x.kind === "file")))
      .catch(() => setLibFiles([]));
  }, [isAdmin]);

  const load = useCallback(() => {
    setLoading(true);
    api
      .listKnowledge({ q, folder, tag })
      .then((data) => {
        setNotes(Array.isArray(data) ? data : []);
        setError("");
      })
      .catch((e) => setError(e.message))
      .finally(() => setLoading(false));
  }, [q, folder, tag]);

  useEffect(() => {
    const id = setTimeout(load, q ? 250 : 0);
    return () => clearTimeout(id);
  }, [load, q]);

  const folders = useMemo(
    () => Array.from(new Set(notes.map((n) => n.folder).filter(Boolean))),
    [notes]
  );

  const save = async () => {
    if (!form.title.trim()) {
      setError("标题不能为空");
      return;
    }
    setSaving(true);
    try {
      const note = await api.createKnowledge({
        title: form.title.trim(),
        summary: form.summary,
        folder: form.folder,
        tags: form.tagsInput.split(",").map((s) => s.trim()).filter(Boolean),
        content: form.content,
        is_public: form.is_public,
        library_file_id: form.library_file_id ? Number(form.library_file_id) : null,
      });
      setCreating(false);
      setForm(EMPTY);
      window.location.hash = `#/knowledge/${note.id}`;
    } catch (e) {
      setError(e.message);
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="knowledge-page">
      <div className="page-head">
        <div>
          <h1>知识笔记</h1>
          <p className="page-sub">Markdown 笔记，支持公式、代码高亮与资料关联。</p>
        </div>
        {isAdmin && (
          <div className="page-actions">
            <button type="button" className="btn btn-primary" onClick={() => setCreating(true)}>
              <Icon name="plus" size={16} />新建笔记
            </button>
          </div>
        )}
      </div>

      {error && <div className="notice notice-error">{error}</div>}

      <div className="knowledge-toolbar">
        <div className="search-box">
          <Icon name="search" size={16} />
          <input value={q} onChange={(e) => setQ(e.target.value)} placeholder="全文搜索标题 / 摘要 / 正文" />
        </div>
        {folders.length > 0 && (
          <select value={folder} onChange={(e) => setFolder(e.target.value)} className="select-sm">
            <option value="">全部分类</option>
            {folders.map((f) => (
              <option key={f} value={f}>{f}</option>
            ))}
          </select>
        )}
        <div className="search-box tag-search">
          <Icon name="star" size={16} />
          <input value={tag} onChange={(e) => setTag(e.target.value)} placeholder="标签" />
        </div>
        <span className="library-count">{notes.length} 篇</span>
      </div>

      {loading ? (
        <p className="empty-inline">加载中…</p>
      ) : notes.length === 0 ? (
        <div className="library-empty">
          <Icon name="notes" size={40} />
          <p>还没有知识笔记。</p>
          {isAdmin && (
            <button type="button" className="btn btn-sm" onClick={() => setCreating(true)}>
              写下第一篇
            </button>
          )}
        </div>
      ) : (
        <div className="knowledge-grid">
          {notes.map((n) => (
            <a className="knowledge-card" href={`#/knowledge/${n.id}`} key={n.id}>
              <div className="knowledge-card-head">
                <h3>{n.title}</h3>
                <span className={`pill ${n.is_public ? "pill-public" : "pill-private"}`}>
                  {n.is_public ? "公开" : "私人"}
                </span>
              </div>
              <p className="knowledge-card-summary">{n.summary || "（无摘要）"}</p>
              <div className="knowledge-card-meta">
                <span>{sourceLabel(n)}</span>
                {n.folder && <span>{n.folder}</span>}
                <span>{new Date(n.updated_at).toLocaleDateString("zh-CN")}</span>
              </div>
              {n.tags?.length > 0 && (
                <div className="tag-row">
                  {n.tags.slice(0, 4).map((t) => (
                    <span className="tag" key={t}>{t}</span>
                  ))}
                </div>
              )}
            </a>
          ))}
        </div>
      )}

      {creating && (
        <div className="modal-backdrop" onClick={() => setCreating(false)}>
          <div className="modal modal-wide" onClick={(e) => e.stopPropagation()}>
            <div className="modal-head">
              <h3>新建知识笔记</h3>
              <button type="button" className="icon-btn" onClick={() => setCreating(false)} aria-label="关闭">
                <Icon name="close" size={18} />
              </button>
            </div>
            <div className="modal-body">
              <div className="he-two">
                <label className="he-field"><span>标题</span><input value={form.title} onChange={(e) => setForm({ ...form, title: e.target.value })} autoFocus /></label>
                <label className="he-field"><span>分类 / 文件夹</span><input value={form.folder} onChange={(e) => setForm({ ...form, folder: e.target.value })} /></label>
              </div>
              <label className="he-field"><span>摘要</span><input value={form.summary} onChange={(e) => setForm({ ...form, summary: e.target.value })} /></label>
              <label className="he-field"><span>标签（逗号分隔）</span><input value={form.tagsInput} onChange={(e) => setForm({ ...form, tagsInput: e.target.value })} /></label>
              <label className="he-field">
                <span>关联资料库文件（可选）</span>
                <select value={form.library_file_id} onChange={(e) => setForm({ ...form, library_file_id: e.target.value })}>
                  <option value="">不关联</option>
                  {libFiles.map((f) => (
                    <option key={f.id} value={f.id}>{f.original_name}</option>
                  ))}
                </select>
              </label>
              <label className="he-field"><span>正文（Markdown / LaTeX / 代码）</span><textarea rows={10} value={form.content} onChange={(e) => setForm({ ...form, content: e.target.value })} /></label>
              <label className="he-check"><input type="checkbox" checked={form.is_public} onChange={(e) => setForm({ ...form, is_public: e.target.checked })} />公开（访客可见）</label>
              {form.content && (
                <details className="md-preview-box">
                  <summary>实时预览</summary>
                  <div className="md-body">{renderMarkdown(form.content)}</div>
                </details>
              )}
            </div>
            <div className="modal-foot">
              <button type="button" className="btn" onClick={() => setCreating(false)}>取消</button>
              <button type="button" className="btn btn-primary" onClick={save} disabled={saving}>
                {saving ? "保存中…" : "创建"}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
