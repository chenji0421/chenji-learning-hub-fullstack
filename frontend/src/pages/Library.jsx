import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api } from "../api.js";
import { Icon } from "../icons.jsx";

const TEXT_EXT = new Set(["md", "markdown", "txt"]);
const IMAGE_EXT = new Set(["png", "jpg", "jpeg", "gif", "webp", "bmp"]);

function humanSize(n) {
  if (!n) return "0 B";
  const units = ["B", "KB", "MB", "GB"];
  let v = n;
  let i = 0;
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024;
    i++;
  }
  return `${v.toFixed(v >= 10 || i === 0 ? 0 : 1)} ${units[i]}`;
}

function fileIconName(f) {
  if (f.kind === "link") return "link";
  if (IMAGE_EXT.has(f.ext)) return "image";
  return "file";
}

export default function Library({ user }) {
  const isAdmin = !!(user && user.is_admin);
  const [folders, setFolders] = useState([]);
  const [files, setFiles] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [q, setQ] = useState("");
  const [tag, setTag] = useState("");
  // view: all | inbox | favorite | trash | folder:<id>
  const [view, setView] = useState("all");
  const [preview, setPreview] = useState(null);
  const [previewText, setPreviewText] = useState("");
  const [editing, setEditing] = useState(null);
  const [linkForm, setLinkForm] = useState(null);
  const [textForm, setTextForm] = useState(null);
  const [folderForm, setFolderForm] = useState(null);
  const [folderMenu, setFolderMenu] = useState(null);
  const [folderDialog, setFolderDialog] = useState(null);
  const [folderDialogValue, setFolderDialogValue] = useState("");
  const [folderExpanded, setFolderExpanded] = useState(new Set());
  const [busy, setBusy] = useState(false);
  const fileInput = useRef(null);

  const loadFolders = useCallback(() => {
    if (!isAdmin) return;
    api.listLibraryFolders().then(setFolders).catch(() => setFolders([]));
  }, [isAdmin]);

  // 新的文件夹默认展开，用户手动折叠过的保持折叠
  useEffect(() => {
    setFolderExpanded((prev) => {
      const next = new Set(prev);
      for (const f of folders) next.add(f.id);
      return next;
    });
  }, [folders]);

  const folderPath = useCallback(
    (id) => {
      const path = [];
      const seen = new Set();
      let cur = folders.find((f) => f.id === id);
      while (cur && !seen.has(cur.id)) {
        seen.add(cur.id);
        path.unshift(cur.name);
        cur = folders.find((f) => f.id === cur.parent_id);
      }
      return path;
    },
    [folders]
  );

  const folderRows = useMemo(() => {
    const byParent = new Map();
    for (const f of folders) {
      const key = f.parent_id ?? null;
      if (!byParent.has(key)) byParent.set(key, []);
      byParent.get(key).push(f);
    }
    const rows = [];
    const walk = (parentId, depth) => {
      for (const f of byParent.get(parentId) || []) {
        const children = byParent.get(f.id) || [];
        rows.push({ folder: f, depth, hasChildren: children.length > 0 });
        if (children.length && folderExpanded.has(f.id)) walk(f.id, depth + 1);
      }
    };
    walk(null, 0);
    return rows;
  }, [folders, folderExpanded]);

  const params = useMemo(() => {
    const p = { q, tag };
    if (view === "inbox") p.inbox = true;
    else if (view === "favorite") p.favorite = true;
    else if (view === "trash") p.trash = true;
    else if (view.startsWith("folder:")) p.folder_id = Number(view.split(":")[1]);
    return p;
  }, [view, q, tag]);

  const loadFiles = useCallback(() => {
    setLoading(true);
    api
      .listLibraryFiles(params)
      .then((data) => {
        setFiles(Array.isArray(data) ? data : []);
        setError("");
      })
      .catch((e) => setError(e.message))
      .finally(() => setLoading(false));
  }, [params]);

  useEffect(() => {
    loadFolders();
  }, [loadFolders]);
  useEffect(() => {
    const id = setTimeout(loadFiles, q ? 250 : 0);
    return () => clearTimeout(id);
  }, [loadFiles, q]);

  const folderName = (id) => folders.find((f) => f.id === id)?.name || "";

  const upload = async (fileList) => {
    if (!isAdmin || !fileList?.length) return;
    setBusy(true);
    const folderId = view.startsWith("folder:") ? Number(view.split(":")[1]) : "";
    let ok = 0;
    for (const file of Array.from(fileList)) {
      try {
        await api.uploadLibraryFile({ folder_id: folderId, tags: tag, note: "" }, file);
        ok++;
      } catch (e) {
        setError(`${file.name}：${e.message}`);
      }
    }
    setBusy(false);
    if (fileInput.current) fileInput.current.value = "";
    if (ok) loadFiles();
  };

  const toggleFavorite = async (f) => {
    try {
      await api.updateLibraryFile(f.id, { is_favorite: !f.is_favorite });
      loadFiles();
    } catch (e) {
      setError(e.message);
    }
  };

  const moveToTrash = async (f) => {
    try {
      await api.trashLibraryFile(f.id);
      loadFiles();
    } catch (e) {
      setError(e.message);
    }
  };
  const restore = async (f) => {
    try {
      await api.restoreLibraryFile(f.id);
      loadFiles();
    } catch (e) {
      setError(e.message);
    }
  };
  const removeForever = async (f) => {
    if (!window.confirm(`彻底删除「${f.original_name}」？此操作不可恢复。`)) return;
    try {
      await api.deleteLibraryFilePermanently(f.id);
      loadFiles();
    } catch (e) {
      setError(e.message);
    }
  };

  const openPreview = async (f) => {
    if (f.kind === "link") {
      window.open(f.link_url, "_blank", "noopener,noreferrer");
      return;
    }
    setPreview(f);
    setPreviewText("");
    if (TEXT_EXT.has(f.ext)) {
      try {
        const res = await fetch(api.libraryPreviewUrl(f.id), { credentials: "include" });
        setPreviewText(await res.text());
      } catch (e) {
        setPreviewText("文本预览加载失败，请下载查看。");
      }
    }
  };

  const saveEdit = async () => {
    try {
      await api.updateLibraryFile(editing.id, {
        original_name: editing.original_name,
        folder_id: editing.folder_id ? Number(editing.folder_id) : null,
        tags: (editing.tags || []).filter(Boolean),
        note: editing.note || "",
        is_public: !!editing.is_public,
        is_favorite: !!editing.is_favorite,
        ai_excluded: !!editing.ai_excluded,
      });
      setEditing(null);
      loadFiles();
    } catch (e) {
      setError(e.message);
    }
  };

  const createLink = async () => {
    try {
      await api.createLibraryLink({
        original_name: linkForm.original_name,
        link_url: linkForm.link_url,
        folder_id: view.startsWith("folder:") ? Number(view.split(":")[1]) : null,
        tags: (linkForm.tags || "").split(",").map((s) => s.trim()).filter(Boolean),
        note: linkForm.note || "",
        is_public: !!linkForm.is_public,
      });
      setLinkForm(null);
      loadFiles();
    } catch (e) {
      setError(e.message);
    }
  };

  const createText = async () => {
    try {
      await api.createLibraryText({
        title: textForm.title || "粘贴文本",
        content: textForm.content,
        folder_id: view.startsWith("folder:") ? Number(view.split(":")[1]) : null,
        tags: (textForm.tags || "").split(",").map((s) => s.trim()).filter(Boolean),
        is_public: !!textForm.is_public,
      });
      setTextForm(null);
      loadFiles();
    } catch (e) {
      setError(e.message);
    }
  };

  const createFolder = async () => {
    try {
      await api.createLibraryFolder({
        name: folderForm.name,
        ai_disabled: !!folderForm.ai_disabled,
        parent_id: folderForm.parent_id || null,
      });
      setFolderForm(null);
      loadFolders();
    } catch (e) {
      setError(e.message);
    }
  };
  const deleteFolder = async (folder) => {
    if (!window.confirm(`删除文件夹「${folder.name}」？其中的文件会移到收集箱，不会被删除。`)) return;
    try {
      await api.deleteLibraryFolder(folder.id);
      if (view === `folder:${folder.id}`) setView("all");
      loadFolders();
      loadFiles();
    } catch (e) {
      setError(e.message);
    }
  };

  const toggleFolderAi = async (folder) => {
    try {
      await api.updateLibraryFolder(folder.id, { ai_disabled: !folder.ai_disabled });
      loadFolders();
      loadFiles();
    } catch (e) {
      setError(e.message);
    }
  };

  const submitFolderDialog = async () => {
    if (!folderDialog) return;
    try {
      if (folderDialog.mode === "rename") {
        const name = folderDialogValue.trim();
        if (!name || name === folderDialog.folder.name) {
          setFolderDialog(null);
          return;
        }
        await api.updateLibraryFolder(folderDialog.folder.id, { name });
      } else if (folderDialog.mode === "move") {
        await api.updateLibraryFolder(folderDialog.folder.id, {
          parent_id: folderDialogValue === "" ? null : Number(folderDialogValue),
        });
      }
      setFolderDialog(null);
      loadFolders();
    } catch (e) {
      setError(e.message);
    }
  };

  const folderMoveOptions = folderDialog
    ? folders.filter((f) => {
        let cur = f;
        const seen = new Set();
        while (cur) {
          if (cur.id === folderDialog.folder.id) return false;
          if (seen.has(cur.id)) break;
          seen.add(cur.id);
          cur = folders.find((x) => x.id === cur.parent_id);
        }
        return true;
      })
    : [];

  const navItem = (key, label, icon) => (
    <button
      type="button"
      className={`library-nav-item${view === key ? " active" : ""}`}
      onClick={() => setView(key)}
    >
      <Icon name={icon} size={17} />
      <span>{label}</span>
    </button>
  );

  return (
    <div className="library-page">
      <div className="page-head">
        <div>
          <h1>资料库</h1>
          <p className="page-sub">保存学习资料与个人文件，默认仅自己可见。</p>
        </div>
        {isAdmin && (
          <div className="page-actions">
            <input
              ref={fileInput}
              type="file"
              multiple
              hidden
              onChange={(e) => upload(e.target.files)}
            />
            <button
              type="button"
              className="btn btn-primary"
              onClick={() => fileInput.current?.click()}
              disabled={busy}
            >
              <Icon name="upload" size={16} />
              {busy ? "上传中…" : "上传文件"}
            </button>
            <button type="button" className="btn btn-sm" onClick={() => setLinkForm({ original_name: "", link_url: "", tags: "", note: "", is_public: false })}>
              <Icon name="link" size={16} />添加链接
            </button>
            <button type="button" className="btn btn-sm" onClick={() => setTextForm({ title: "", content: "", tags: "", is_public: false })}>
              <Icon name="notes" size={16} />粘贴文字
            </button>
            <button type="button" className="btn btn-sm" onClick={() => setFolderForm({ name: "", ai_disabled: false, parent_id: null })}>
              <Icon name="folderPlus" size={16} />新建文件夹
            </button>
          </div>
        )}
      </div>

      {error && <div className="notice notice-error">{error}</div>}

      <div className="library-layout">
        <aside className="library-side">
          {navItem("all", "全部资料", "library")}
          {isAdmin && navItem("inbox", "收集箱", "inbox")}
          {isAdmin && navItem("favorite", "收藏", "star")}
          {isAdmin && navItem("trash", "回收站", "trash")}
          {isAdmin && view.startsWith("folder:") && (
            <div className="cat-breadcrumb library-breadcrumb">
              {folderPath(Number(view.split(":")[1])).map((p, i) => (
                <span key={i}>
                  {i > 0 && <em>/</em>}
                  {p}
                </span>
              ))}
            </div>
          )}
          {isAdmin && folders.length > 0 && <div className="library-side-label">文件夹</div>}
          {isAdmin &&
            folderRows.map(({ folder: f, depth, hasChildren }) => (
              <div
                className={`library-folder-row${view === `folder:${f.id}` ? " active" : ""}`}
                key={f.id}
                style={{ paddingLeft: `${depth * 14}px` }}
              >
                <button
                  type="button"
                  className={`cat-tree-caret${hasChildren ? "" : " is-leaf"}`}
                  aria-label={folderExpanded.has(f.id) ? "折叠" : "展开"}
                  onClick={() =>
                    setFolderExpanded((prev) => {
                      const next = new Set(prev);
                      if (next.has(f.id)) next.delete(f.id);
                      else next.add(f.id);
                      return next;
                    })
                  }
                  tabIndex={hasChildren ? 0 : -1}
                >
                  {hasChildren ? (folderExpanded.has(f.id) ? "▾" : "▸") : "·"}
                </button>
                <button type="button" className="library-nav-item" onClick={() => setView(`folder:${f.id}`)}>
                  <Icon name="folder" size={17} />
                  <span className="library-folder-name" title={folderPath(f.id).join(" / ")}>
                    {f.name}
                  </span>
                  {typeof f.file_count === "number" && f.file_count > 0 && (
                    <span className="cat-count">{f.file_count}</span>
                  )}
                </button>
                {f.ai_disabled && <span className="cat-lock" title="该文件夹禁止 AI 处理">AI×</span>}
                <span className="cat-more">
                  <button
                    type="button"
                    className="icon-btn"
                    aria-label="文件夹操作"
                    onClick={() => setFolderMenu(folderMenu === f.id ? null : f.id)}
                  >
                    ⋯
                  </button>
                  {folderMenu === f.id && (
                    <span className="cat-menu" role="menu">
                      <button
                        type="button"
                        onClick={() => {
                          setFolderMenu(null);
                          setFolderForm({ name: "", ai_disabled: false, parent_id: f.id });
                        }}
                      >
                        新建子文件夹
                      </button>
                      <button
                        type="button"
                        onClick={() => {
                          setFolderMenu(null);
                          setFolderDialog({ mode: "rename", folder: f });
                          setFolderDialogValue(f.name);
                        }}
                      >
                        重命名
                      </button>
                      <button
                        type="button"
                        onClick={() => {
                          setFolderMenu(null);
                          setFolderDialog({ mode: "move", folder: f });
                          setFolderDialogValue(f.parent_id ? String(f.parent_id) : "");
                        }}
                      >
                        移动文件夹
                      </button>
                      <button type="button" onClick={() => { setFolderMenu(null); toggleFolderAi(f); }}>
                        {f.ai_disabled ? "允许 AI 处理" : "禁止 AI 处理"}
                      </button>
                      <button
                        type="button"
                        className="danger"
                        onClick={() => { setFolderMenu(null); deleteFolder(f); }}
                      >
                        删除文件夹
                      </button>
                    </span>
                  )}
                </span>
              </div>
            ))}
        </aside>

        <section className="library-main">
          <div className="library-toolbar">
            <div className="search-box">
              <Icon name="search" size={16} />
              <input value={q} onChange={(e) => setQ(e.target.value)} placeholder="搜索文件名 / 备注" />
            </div>
            <div className="search-box tag-search">
              <Icon name="star" size={16} />
              <input value={tag} onChange={(e) => setTag(e.target.value)} placeholder="标签过滤" />
            </div>
            <span className="library-count">{files.length} 项</span>
          </div>

          {loading ? (
            <p className="empty-inline">加载中…</p>
          ) : files.length === 0 ? (
            <div className="library-empty">
              <Icon name="folder" size={40} />
              <p>{view === "trash" ? "回收站是空的。" : "这里还没有资料。"}</p>
              {isAdmin && view !== "trash" && (
                <button type="button" className="btn btn-sm" onClick={() => fileInput.current?.click()}>
                  上传第一个文件
                </button>
              )}
            </div>
          ) : (
            <ul className="library-list">
              {files.map((f) => (
                <li className="library-item" key={f.id}>
                  <span className="library-item-icon">
                    <Icon name={fileIconName(f)} size={22} />
                  </span>
                  <div className="library-item-main">
                    <div className="library-item-name">
                      {f.kind === "link" ? (
                        <a href={f.link_url} target="_blank" rel="noopener noreferrer">
                          {f.original_name}
                        </a>
                      ) : (
                        <button type="button" className="linklike" onClick={() => openPreview(f)}>
                          {f.original_name}
                        </button>
                      )}
                      {f.is_favorite && <Icon name="star" size={14} className="fav-on" />}
                      {f.is_public && <span className="pill pill-public">公开</span>}
                      {f.ai_excluded && (
                        <span className="pill" title="仅存储，不索引，不发送外部 AI">未纳入 AI</span>
                      )}
                    </div>
                    <div className="library-item-meta">
                      {f.kind === "file" ? `${f.ext?.toUpperCase() || "文件"} · ${humanSize(f.size)}` : "链接"}
                      {f.folder_id && folderName(f.folder_id) ? ` · ${folderName(f.folder_id)}` : ""}
                      {f.tags?.length ? ` · ${f.tags.join(" / ")}` : ""}
                      {f.note ? ` · ${f.note}` : ""}
                    </div>
                  </div>
                  <div className="library-item-actions">
                    {f.kind === "file" && (
                      <>
                        <button type="button" className="icon-btn" title="预览" onClick={() => openPreview(f)}>
                          <Icon name="eye" size={16} />
                        </button>
                        <a className="icon-btn" title="下载" href={api.libraryDownloadUrl(f.id)}>
                          <Icon name="download" size={16} />
                        </a>
                      </>
                    )}
                    {isAdmin && view !== "trash" && (
                      <>
                        <button type="button" className="icon-btn" title="收藏" onClick={() => toggleFavorite(f)}>
                          <Icon name="star" size={16} />
                        </button>
                        <button type="button" className="icon-btn" title="编辑" onClick={() => setEditing({ ...f, tags: [...(f.tags || [])] })}>
                          <Icon name="edit" size={16} />
                        </button>
                        <button type="button" className="icon-btn" title="移入回收站" onClick={() => moveToTrash(f)}>
                          <Icon name="trash" size={16} />
                        </button>
                      </>
                    )}
                    {isAdmin && view === "trash" && (
                      <>
                        <button type="button" className="icon-btn" title="恢复" onClick={() => restore(f)}>
                          <Icon name="restore" size={16} />
                        </button>
                        <button type="button" className="icon-btn danger" title="彻底删除" onClick={() => removeForever(f)}>
                          <Icon name="trash" size={16} />
                        </button>
                      </>
                    )}
                  </div>
                </li>
              ))}
            </ul>
          )}
        </section>
      </div>

      {/* 预览弹窗 */}
      {preview && (
        <div className="modal-backdrop" onClick={() => setPreview(null)}>
          <div className="modal modal-wide" onClick={(e) => e.stopPropagation()}>
            <div className="modal-head">
              <h3>{preview.original_name}</h3>
              <button type="button" className="icon-btn" onClick={() => setPreview(null)} aria-label="关闭">
                <Icon name="close" size={18} />
              </button>
            </div>
            <div className="modal-body library-preview-body">
              {preview.ext === "pdf" && (
                <iframe className="preview-frame" src={api.libraryPreviewUrl(preview.id)} title={preview.original_name} />
              )}
              {IMAGE_EXT.has(preview.ext) && (
                <img className="preview-image" src={api.libraryPreviewUrl(preview.id)} alt={preview.original_name} />
              )}
              {TEXT_EXT.has(preview.ext) && <pre className="preview-text">{previewText || "加载中…"}</pre>}
              {!["pdf"].includes(preview.ext) && !IMAGE_EXT.has(preview.ext) && !TEXT_EXT.has(preview.ext) && (
                <p className="empty-inline">该格式暂不支持在线预览。</p>
              )}
            </div>
            <div className="modal-foot">
              <a className="btn btn-sm" href={api.libraryDownloadUrl(preview.id)}>
                <Icon name="download" size={15} />下载
              </a>
            </div>
          </div>
        </div>
      )}

      {/* 编辑弹窗 */}
      {editing && (
        <div className="modal-backdrop" onClick={() => setEditing(null)}>
          <div className="modal" onClick={(e) => e.stopPropagation()}>
            <div className="modal-head">
              <h3>编辑资料</h3>
              <button type="button" className="icon-btn" onClick={() => setEditing(null)} aria-label="关闭">
                <Icon name="close" size={18} />
              </button>
            </div>
            <div className="modal-body">
              <label className="he-field">
                <span>名称</span>
                <input value={editing.original_name} onChange={(e) => setEditing({ ...editing, original_name: e.target.value })} />
              </label>
              <label className="he-field">
                <span>文件夹</span>
                <select value={editing.folder_id || ""} onChange={(e) => setEditing({ ...editing, folder_id: e.target.value })}>
                  <option value="">收集箱</option>
                  {folders.map((f) => (
                    <option key={f.id} value={f.id}>{f.name}</option>
                  ))}
                </select>
              </label>
              <label className="he-field">
                <span>标签（逗号分隔）</span>
                <input
                  value={(editing.tags || []).join(", ")}
                  onChange={(e) => setEditing({ ...editing, tags: e.target.value.split(",").map((s) => s.trim()) })}
                />
              </label>
              <label className="he-field">
                <span>备注</span>
                <textarea rows={2} value={editing.note || ""} onChange={(e) => setEditing({ ...editing, note: e.target.value })} />
              </label>
              <label className="he-check">
                <input type="checkbox" checked={!!editing.is_favorite} onChange={(e) => setEditing({ ...editing, is_favorite: e.target.checked })} />
                收藏
              </label>
              <label className="he-check">
                <input type="checkbox" checked={!!editing.is_public} onChange={(e) => setEditing({ ...editing, is_public: e.target.checked })} />
                公开（访客可见）
              </label>
              <label className="he-check">
                <input type="checkbox" checked={!!editing.ai_excluded} onChange={(e) => setEditing({ ...editing, ai_excluded: e.target.checked })} />
                禁止 AI 处理（仅存储，不索引、不发送外部模型）
              </label>
            </div>
            <div className="modal-foot">
              <button type="button" className="btn" onClick={() => setEditing(null)}>取消</button>
              <button type="button" className="btn btn-primary" onClick={saveEdit}>保存</button>
            </div>
          </div>
        </div>
      )}

      {/* 新建链接 */}
      {linkForm && (
        <div className="modal-backdrop" onClick={() => setLinkForm(null)}>
          <div className="modal" onClick={(e) => e.stopPropagation()}>
            <div className="modal-head">
              <h3>添加网络资源</h3>
              <button type="button" className="icon-btn" onClick={() => setLinkForm(null)} aria-label="关闭">
                <Icon name="close" size={18} />
              </button>
            </div>
            <div className="modal-body">
              <label className="he-field"><span>名称</span><input value={linkForm.original_name} onChange={(e) => setLinkForm({ ...linkForm, original_name: e.target.value })} /></label>
              <label className="he-field"><span>链接</span><input value={linkForm.link_url} onChange={(e) => setLinkForm({ ...linkForm, link_url: e.target.value })} placeholder="https://…" /></label>
              <label className="he-field"><span>标签（逗号分隔）</span><input value={linkForm.tags} onChange={(e) => setLinkForm({ ...linkForm, tags: e.target.value })} /></label>
              <label className="he-check"><input type="checkbox" checked={linkForm.is_public} onChange={(e) => setLinkForm({ ...linkForm, is_public: e.target.checked })} />公开（访客可见）</label>
            </div>
            <div className="modal-foot">
              <button type="button" className="btn" onClick={() => setLinkForm(null)}>取消</button>
              <button type="button" className="btn btn-primary" onClick={createLink}>保存</button>
            </div>
          </div>
        </div>
      )}

      {/* 粘贴文字 */}
      {textForm && (
        <div className="modal-backdrop" onClick={() => setTextForm(null)}>
          <div className="modal" onClick={(e) => e.stopPropagation()}>
            <div className="modal-head">
              <h3>粘贴文字</h3>
              <button type="button" className="icon-btn" onClick={() => setTextForm(null)} aria-label="关闭">
                <Icon name="close" size={18} />
              </button>
            </div>
            <div className="modal-body">
              <label className="he-field"><span>标题</span><input value={textForm.title} onChange={(e) => setTextForm({ ...textForm, title: e.target.value })} placeholder="例如：Arduino 资料摘录" /></label>
              <label className="he-field"><span>内容</span><textarea rows={10} value={textForm.content} onChange={(e) => setTextForm({ ...textForm, content: e.target.value })} placeholder="把网页、笔记或任意文本粘贴到这里……" /></label>
              <label className="he-field"><span>标签（逗号分隔）</span><input value={textForm.tags} onChange={(e) => setTextForm({ ...textForm, tags: e.target.value })} /></label>
              <label className="he-check"><input type="checkbox" checked={textForm.is_public} onChange={(e) => setTextForm({ ...textForm, is_public: e.target.checked })} />公开（访客可见）</label>
              <p className="muted" style={{ marginTop: 8 }}>保存为 .txt 资料，和上传文件一样可被自动整理与知识库检索。</p>
            </div>
            <div className="modal-foot">
              <button type="button" className="btn" onClick={() => setTextForm(null)}>取消</button>
              <button type="button" className="btn btn-primary" onClick={createText} disabled={!textForm.content.trim()}>保存</button>
            </div>
          </div>
        </div>
      )}

      {/* 新建文件夹 */}
      {folderForm && (
        <div className="modal-backdrop" onClick={() => setFolderForm(null)}>
          <div className="modal" onClick={(e) => e.stopPropagation()}>
            <div className="modal-head">
              <h3>{folderForm.parent_id ? "新建子文件夹" : "新建文件夹"}</h3>
              <button type="button" className="icon-btn" onClick={() => setFolderForm(null)} aria-label="关闭">
                <Icon name="close" size={18} />
              </button>
            </div>
            <div className="modal-body">
              <label className="he-field"><span>文件夹名称</span><input value={folderForm.name} onChange={(e) => setFolderForm({ ...folderForm, name: e.target.value })} autoFocus /></label>
              <label className="he-field">
                <span>父文件夹</span>
                <select
                  value={folderForm.parent_id || ""}
                  onChange={(e) => setFolderForm({ ...folderForm, parent_id: e.target.value ? Number(e.target.value) : null })}
                >
                  <option value="">顶层</option>
                  {folders.map((f) => (
                    <option key={f.id} value={f.id}>{folderPath(f.id).join(" / ")}</option>
                  ))}
                </select>
              </label>
              <label className="he-check">
                <input type="checkbox" checked={!!folderForm.ai_disabled} onChange={(e) => setFolderForm({ ...folderForm, ai_disabled: e.target.checked })} />
                禁止 AI 处理此文件夹（私人敏感资料仅存储）
              </label>
            </div>
            <div className="modal-foot">
              <button type="button" className="btn" onClick={() => setFolderForm(null)}>取消</button>
              <button type="button" className="btn btn-primary" onClick={createFolder} disabled={!folderForm.name.trim()}>创建</button>
            </div>
          </div>
        </div>
      )}

      {/* 重命名 / 移动文件夹 */}
      {folderDialog && (
        <div className="modal-backdrop" onClick={() => setFolderDialog(null)}>
          <div className="modal" onClick={(e) => e.stopPropagation()}>
            <div className="modal-head">
              <h3>{folderDialog.mode === "rename" ? "重命名文件夹" : "移动文件夹"}：{folderDialog.folder.name}</h3>
              <button type="button" className="icon-btn" onClick={() => setFolderDialog(null)} aria-label="关闭">
                <Icon name="close" size={18} />
              </button>
            </div>
            <div className="modal-body">
              {folderDialog.mode === "rename" ? (
                <label className="he-field">
                  <span>新名称</span>
                  <input
                    value={folderDialogValue}
                    onChange={(e) => setFolderDialogValue(e.target.value)}
                    autoFocus
                  />
                </label>
              ) : (
                <label className="he-field">
                  <span>移到哪个文件夹下</span>
                  <select value={folderDialogValue} onChange={(e) => setFolderDialogValue(e.target.value)}>
                    <option value="">顶层</option>
                    {folderMoveOptions.map((f) => (
                      <option key={f.id} value={f.id}>{folderPath(f.id).join(" / ")}</option>
                    ))}
                  </select>
                </label>
              )}
              <p className="muted">只调整文件夹层级 / 名称，不移动或删除其中的文件。</p>
            </div>
            <div className="modal-foot">
              <button type="button" className="btn" onClick={() => setFolderDialog(null)}>取消</button>
              <button type="button" className="btn btn-primary" onClick={submitFolderDialog}>确认</button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
