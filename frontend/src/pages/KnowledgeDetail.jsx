import { useEffect, useState } from "react";
import { api } from "../api.js";
import { Icon } from "../icons.jsx";
import renderMarkdown from "../markdown.jsx";

export default function KnowledgeDetail({ id, user }) {
  const isAdmin = !!(user && user.is_admin);
  const [note, setNote] = useState(null);
  const [error, setError] = useState("");
  const [editing, setEditing] = useState(false);
  const [form, setForm] = useState(null);
  const [saving, setSaving] = useState(false);
  const [libFiles, setLibFiles] = useState([]);

  useEffect(() => {
    if (!isAdmin) return;
    api
      .listLibraryFiles({})
      .then((f) => setLibFiles((Array.isArray(f) ? f : []).filter((x) => x.kind === "file")))
      .catch(() => setLibFiles([]));
  }, [isAdmin]);

  useEffect(() => {
    api
      .getKnowledge(id)
      .then((n) => {
        setNote(n);
        setError("");
      })
      .catch((e) => setError(e.message));
  }, [id]);

  const startEdit = () => {
    setForm({
      title: note.title,
      summary: note.summary || "",
      folder: note.folder || "",
      tagsInput: (note.tags || []).join(", "),
      content: note.content || "",
      library_file_id: note.library_file_id || "",
      is_public: !!note.is_public,
    });
    setEditing(true);
  };

  const save = async () => {
    setSaving(true);
    try {
      const updated = await api.updateKnowledge(note.id, {
        title: form.title,
        summary: form.summary,
        folder: form.folder,
        tags: form.tagsInput.split(",").map((s) => s.trim()).filter(Boolean),
        content: form.content,
        is_public: form.is_public,
        library_file_id: form.library_file_id ? Number(form.library_file_id) : null,
      });
      setNote(updated);
      setEditing(false);
    } catch (e) {
      setError(e.message);
    } finally {
      setSaving(false);
    }
  };

  const remove = async () => {
    if (!window.confirm("删除这篇笔记？原始资料文件不受影响。")) return;
    try {
      await api.deleteKnowledge(note.id);
      window.location.hash = "#/knowledge";
    } catch (e) {
      setError(e.message);
    }
  };

  if (error) {
    return (
      <div className="knowledge-detail">
        <a className="back-link" href="#/knowledge"><Icon name="arrowLeft" size={16} />返回笔记列表</a>
        <div className="notice notice-error">{error}</div>
      </div>
    );
  }
  if (!note) return <p className="empty-inline">加载中…</p>;

  return (
    <div className="knowledge-detail">
      <div className="detail-head">
        <a className="back-link" href="#/knowledge"><Icon name="arrowLeft" size={16} />知识笔记</a>
        <div className="detail-actions">
          <a className="btn btn-sm" href={api.knowledgeExportUrl(note.id)}>
            <Icon name="download" size={15} />导出 Markdown
          </a>
          {isAdmin && !editing && (
            <>
              <button type="button" className="btn btn-sm" onClick={startEdit}><Icon name="edit" size={15} />编辑</button>
              <button type="button" className="btn btn-sm danger" onClick={remove}><Icon name="trash" size={15} />删除</button>
            </>
          )}
        </div>
      </div>

      {editing ? (
        <div className="wb-card">
          <div className="he-two">
            <label className="he-field"><span>标题</span><input value={form.title} onChange={(e) => setForm({ ...form, title: e.target.value })} /></label>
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
          <label className="he-field"><span>正文（Markdown / LaTeX / 代码）</span><textarea rows={18} value={form.content} onChange={(e) => setForm({ ...form, content: e.target.value })} /></label>
          <label className="he-check"><input type="checkbox" checked={form.is_public} onChange={(e) => setForm({ ...form, is_public: e.target.checked })} />公开（访客可见）</label>
          <details className="md-preview-box" open>
            <summary>实时预览</summary>
            <div className="md-body">{renderMarkdown(form.content)}</div>
          </details>
          <div className="detail-actions" style={{ marginTop: 12 }}>
            <button type="button" className="btn" onClick={() => setEditing(false)}>取消</button>
            <button type="button" className="btn btn-primary" onClick={save} disabled={saving}>{saving ? "保存中…" : "保存"}</button>
          </div>
        </div>
      ) : (
        <article className="md-article">
          <h1>{note.title}</h1>
          <div className="knowledge-card-meta detail-meta">
            <span className={`pill ${note.is_public ? "pill-public" : "pill-private"}`}>{note.is_public ? "公开" : "私人"}</span>
            {note.folder && <span>{note.folder}</span>}
            <span>更新于 {new Date(note.updated_at).toLocaleDateString("zh-CN")}</span>
          </div>
          {note.summary && <p className="detail-summary">{note.summary}</p>}
          {note.tags?.length > 0 && (
            <div className="tag-row">
              {note.tags.map((t) => <span className="tag" key={t}>{t}</span>)}
            </div>
          )}
          {(note.file_name || note.library_file_id || note.file_path) && (
            <div className="attachment-card">
              <Icon name="file" size={18} />
              <span>{note.file_name || "附件"}</span>
              <a className="btn btn-sm" href={api.knowledgeFileUrl(note.id)}>
                <Icon name="download" size={15} />打开 / 下载
              </a>
            </div>
          )}
          <div className="md-body">{renderMarkdown(note.content)}</div>
        </article>
      )}
    </div>
  );
}
