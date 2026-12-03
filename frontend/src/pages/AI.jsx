import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api.js";
import { Icon } from "../icons.jsx";
import renderMarkdown from "../markdown.jsx";

// v1.8.0 知识 Agent：上传即自动整理，全库检索问答（不再要求手动选文件）。
const JOB_LABEL = {
  queued: "排队中",
  processing: "处理中",
  completed: "已完成",
  partial: "部分完成",
  failed: "失败",
  paused: "已暂停",
  cancelled: "已取消",
};
const STAGE_LABEL = {
  parse: "解析",
  index: "建索引",
  classify: "分类",
  summarize: "摘要",
  relate: "关联",
  done: "完成",
};
const PARSE_LABEL = {
  ok: "已索引",
  partial: "部分解析",
  unsupported: "未全文索引",
  failed: "解析失败",
};
const ACCEPT = ".pdf,.doc,.docx,.ppt,.pptx,.xls,.xlsx,.md,.markdown,.txt,.png,.jpg,.jpeg,.gif,.webp,.bmp,.epub,.zip,.rar,.7z,.tar,.gz,.tgz";

export default function AI({ user }) {
  const isAdmin = !!(user && user.is_admin);
  const [status, setStatus] = useState(null);
  const [settings, setSettings] = useState(null);
  const [conversations, setConversations] = useState([]);
  const [convId, setConvId] = useState(null);
  const [messages, setMessages] = useState([]);
  const [input, setInput] = useState("");
  const [thinking, setThinking] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [jobs, setJobs] = useState([]);
  const [documents, setDocuments] = useState([]);
  const [categories, setCategories] = useState([]);
  const [lastMeta, setLastMeta] = useState(null);
  const [citationView, setCitationView] = useState(null);
  const [uploading, setUploading] = useState(null);
  const [dragOver, setDragOver] = useState(false);
  const [pendingUploads, setPendingUploads] = useState([]);
  const abortRef = useRef(null);
  const scrollRef = useRef(null);
  const fileInputRef = useRef(null);
  const thinkingInit = useRef(false);
  const pollRef = useRef(null);

  const loadStatus = useCallback(() => {
    api.agentStatus().then((s) => {
      setStatus(s);
      if (!thinkingInit.current) {
        setThinking(!!s.default_thinking);
        thinkingInit.current = true;
      }
    }).catch(() => setStatus(null));
  }, []);
  const loadSettings = useCallback(() => {
    api.agentSettings().then(setSettings).catch(() => {});
  }, []);
  const loadConversations = useCallback(() => {
    api.listAiConversations().then((c) => setConversations(Array.isArray(c) ? c : [])).catch(() => {});
  }, []);
  const loadQueue = useCallback(() => {
    api.agentJobs(null, 20).then((j) => setJobs(Array.isArray(j) ? j : [])).catch(() => {});
    api.agentDocuments(null, 8).then((d) => setDocuments(Array.isArray(d) ? d : [])).catch(() => {});
    api.agentCategories().then((c) => setCategories(Array.isArray(c) ? c : [])).catch(() => {});
  }, []);
  const refreshAll = useCallback(() => {
    loadStatus();
    loadQueue();
  }, [loadStatus, loadQueue]);

  useEffect(() => {
    if (!isAdmin) return;
    refreshAll();
    loadSettings();
    loadConversations();
    pollRef.current = setInterval(() => {
      loadStatus();
      loadQueue();
    }, 6000);
    return () => {
      if (pollRef.current) clearInterval(pollRef.current);
    };
  }, [isAdmin, refreshAll, loadSettings, loadConversations, loadQueue]);

  useEffect(() => {
    if (scrollRef.current) scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
  }, [messages, busy]);

  // 打开历史对话：从最近的 AgentRun 恢复来源引用与工具记录
  const openConversation = async (id) => {
    setConvId(id);
    setError("");
    setNotice("");
    setLastMeta(null);
    try {
      const m = await api.listAiMessages(id);
      setMessages(Array.isArray(m) ? m : []);
      const runs = await api.agentRuns(50).catch(() => []);
      const run = (runs || []).find((r) => r.conversation_id === id && r.citations);
      if (run) {
        const tools = await api.agentRunTools(run.id).catch(() => []);
        setLastMeta({ citations: run.citations || [], toolCalls: tools || [], usage: null });
      }
    } catch (e) {
      setError(e.message);
    }
  };

  const newConversation = () => {
    setConvId(null);
    setMessages([]);
    setInput("");
    setError("");
    setNotice("");
    setLastMeta(null);
    setCitationView(null);
  };

  const rename = async (c) => {
    const title = window.prompt("重命名对话", c.title);
    if (!title) return;
    try {
      await api.renameAiConversation(c.id, title);
      loadConversations();
    } catch (e) {
      setError(e.message);
    }
  };
  const removeConv = async (c) => {
    if (!window.confirm(`删除对话「${c.title}」？`)) return;
    try {
      await api.deleteAiConversation(c.id);
      if (convId === c.id) newConversation();
      loadConversations();
    } catch (e) {
      setError(e.message);
    }
  };

  const ask = async () => {
    if (!input.trim() || busy) return;
    if (!status?.ai_configured) {
      setError("AI 未配置，请先在服务器设置 DEEPSEEK_API_KEY 并开启 AI_ENABLED。");
      return;
    }
    const text = input.trim();
    setInput("");
    setError("");
    setNotice("");
    setLastMeta(null);
    setMessages((m) => [...m, { id: `tmp-${Date.now()}`, role: "user", content: text }]);
    setBusy(true);
    const controller = new AbortController();
    abortRef.current = controller;
    try {
      const res = await api.agentAsk(
        { question: text, conversation_id: convId, thinking },
        controller.signal
      );
      setConvId(res.conversation_id);
      setMessages((m) => [
        ...m,
        { id: res.message_id, role: "assistant", content: res.answer },
      ]);
      setLastMeta({
        citations: res.citations || [],
        toolCalls: res.tool_calls || [],
        usage: res.usage,
        steps: res.steps,
        stopReason: res.stop_reason,
      });
      loadConversations();
      loadStatus();
    } catch (e) {
      if (e.name !== "AbortError") setError(e.message || "提问失败");
      else setNotice("已取消本次提问。");
    } finally {
      setBusy(false);
      abortRef.current = null;
    }
  };

  const stop = () => {
    if (abortRef.current) abortRef.current.abort();
  };

  const uploadFiles = async (fileList) => {
    const list = Array.from(fileList || []);
    if (!list.length) return;
    setError("");
    setNotice("");
    const started = [];
    setUploading({ done: 0, total: list.length, current: "" });
    for (const f of list) {
      setUploading((s) => (s ? { ...s, current: f.name } : s));
      try {
        const rec = await api.uploadLibraryFile({}, f);
        started.push({ id: rec.id, name: rec.original_name });
      } catch (e) {
        setError(`${f.name}：${e.message}`);
      }
      setUploading((s) => (s ? { ...s, done: s.done + 1 } : s));
    }
    setUploading(null);
    loadQueue();
    loadStatus();
    if (started.length && !settings?.auto_ingest_enabled) {
      setPendingUploads((p) => [...p, ...started]);
      setNotice(
        `已上传 ${started.length} 份资料。自动整理未开启，可点击下方按钮立即整理。`
      );
    } else if (started.length) {
      setNotice(`已上传 ${started.length} 份资料，已自动加入整理队列。`);
    }
  };

  // Ctrl+V 粘贴剪贴板截图：image/* 转成 File，走与「选择文件」完全相同的
  // 上传 → 解析 → OCR → 分类 → 摘要 → 索引链路；纯文本粘贴不拦截。
  const handlePaste = (e) => {
    const clipboard = e.clipboardData;
    if (!clipboard) return;
    const files = [];
    for (const item of Array.from(clipboard.items || [])) {
      if (item.kind !== "file" || !item.type || !item.type.startsWith("image/")) continue;
      const blob = item.getAsFile();
      if (!blob) continue;
      const subtype = (item.type.split("/")[1] || "png").replace("jpeg", "jpg");
      const stamp = new Date()
        .toISOString()
        .replace(/[-:]/g, "")
        .replace("T", "-")
        .slice(0, 15);
      const fallback = `粘贴截图-${stamp}-${files.length + 1}.${subtype}`;
      files.push(
        blob.name && !/^image\.(png|jpe?g|webp)$/i.test(blob.name)
          ? blob
          : new File([blob], fallback, { type: item.type || "image/png" })
      );
    }
    if (!files.length) return;
    e.preventDefault();
    setNotice(`从剪贴板检测到 ${files.length} 张截图，正在上传…`);
    uploadFiles(files);
  };

  const ingestPending = async () => {
    setError("");
    try {
      for (const f of pendingUploads) await api.agentIngestFile(f.id);
      setNotice(`已把 ${pendingUploads.length} 份资料加入整理队列。`);
      setPendingUploads([]);
      refreshAll();
    } catch (e) {
      setError(e.message);
    }
  };

  const toggleAuto = async () => {
    const next = !settings?.auto_ingest_enabled;
    if (
      next &&
      !window.confirm(
        "开启自动整理后，符合授权范围的资料文字会自动发送到 DeepSeek API 进行整理并产生少量费用。\n" +
          "私人敏感文件可在「资料库」中对单个文件或文件夹禁止 AI 处理。\n\n确认开启？"
      )
    ) {
      return;
    }
    try {
      const s = await api.agentUpdateSettings({ auto_ingest_enabled: next });
      setSettings((prev) => ({ ...prev, ...s }));
      setNotice(next ? "已开启自动整理。" : "已关闭自动整理。");
      loadStatus();
    } catch (e) {
      setError(e.message);
    }
  };

  const previewIngestAll = async () => {
    setError("");
    try {
      const p = await api.agentIngestPreview();
      const msg =
        `将处理 ${p.pending_files} 份待整理资料（授权范围共 ${p.eligible_files} 份）。\n` +
        `已处理跳过 ${p.already_processed} 份；文件级排除 ${p.excluded_by_file} 份；文件夹排除 ${p.excluded_by_folder} 份。\n` +
        `同时为 ${p.pending_legacy || 0} 份历史文章 / 知识笔记建立索引（已索引 ${p.legacy_indexed || 0} 份）。\n\n` +
        "处理会把资料文字发送到 DeepSeek API 并产生少量费用。确认开始？";
      if (!window.confirm(msg)) return;
      const r = await api.agentIngestAll({ confirm: true, include_legacy_notes: true });
      setNotice(
        `已加入队列：资料 ${r.enqueued} 份，历史笔记 ${r.legacy_enqueued || 0} 份（跳过 ${r.skipped} 份）。`
      );
      refreshAll();
    } catch (e) {
      setError(e.message);
    }
  };

  const jobAction = async (job, action) => {
    try {
      if (action === "retry") await api.agentRetryJob(job.id);
      if (action === "pause") await api.agentPauseJob(job.id);
      if (action === "cancel") {
        if (!window.confirm("取消该整理任务？（已解析的内容保留）")) return;
        await api.agentCancelJob(job.id);
      }
      refreshAll();
    } catch (e) {
      setError(e.message);
    }
  };

  const toggleCategoryLock = async (cat) => {
    try {
      await api.agentUpdateCategory(cat.id, { locked: !cat.locked });
      loadQueue();
    } catch (e) {
      setError(e.message);
    }
  };

  const renameCategory = async (cat) => {
    const name = window.prompt("重命名该分类（只改名称，不改归属）", cat.name || "");
    if (!name || !name.trim() || name.trim() === cat.name) return;
    try {
      await api.agentUpdateCategory(cat.id, { name: name.trim() });
      loadQueue();
    } catch (e) {
      setError(e.message);
    }
  };

  const removeCategory = async (cat) => {
    if (!window.confirm(`删除分类「${cat.path.join(" / ")}」？其中资料会变为未分类，原始文件与笔记不受影响。`)) {
      return;
    }
    try {
      await api.agentDeleteCategory(cat.id);
      loadQueue();
    } catch (e) {
      setError(e.message);
    }
  };

  const reprocessDoc = async (doc) => {
    if (!doc.library_file_id) return;
    if (
      !window.confirm(
        `重新整理「${doc.title || doc.original_name}」？会重新解析并调用 AI，可能产生少量费用；不会覆盖人工笔记。`
      )
    ) {
      return;
    }
    try {
      await api.agentReprocessFile(doc.library_file_id);
      setNotice("已重新加入整理队列。");
      refreshAll();
    } catch (e) {
      setError(e.message);
    }
  };

  const viewCitation = async (c) => {
    if (!c.document_id) return;
    try {
      const data = await api.agentDocumentChunks(c.document_id, 0, 100);
      const chunk =
        (data.chunks || []).find((x) => x.chunk_id === c.chunk_id) ||
        (data.chunks || []).find((x) => c.page == null || x.page === c.page) ||
        (data.chunks || [])[0];
      setCitationView({
        title: data.title || c.title,
        page: chunk?.page,
        section: chunk?.section,
        text: chunk?.text || "（未找到原文片段）",
      });
    } catch (e) {
      setError(e.message);
    }
  };

  if (!isAdmin) {
    return (
      <div className="ai-page">
        <div className="page-head"><h1>知识 Agent</h1></div>
        <div className="notice">知识 Agent 仅对管理员开放。请用管理员账号登录后使用。</div>
      </div>
    );
  }

  const configured = !!status?.ai_configured;
  const autoOn = !!(settings?.auto_ingest_enabled ?? status?.auto_ingest_enabled);
  const semantic = status?.semantic;
  const counts = status?.job_counts || {};
  const activeJobs = jobs.filter((j) =>
    ["queued", "processing", "paused", "failed"].includes(j.status)
  );
  const lastAssistantIdx = (() => {
    for (let i = messages.length - 1; i >= 0; i -= 1) {
      if (messages[i].role === "assistant") return i;
    }
    return -1;
  })();

  return (
    <div className="ai-page" onPaste={handlePaste}>
      <div className="page-head">
        <div>
          <h1>知识 Agent</h1>
          <p className="page-sub">
            上传资料后自动解析、分类、摘要并建立索引；直接用自然语言向整个知识库提问。
          </p>
        </div>
        <div className="page-actions">
          {status && (
            <span className={`pill ${configured ? "pill-public" : "pill-private"}`}>
              {configured ? `已连接 · ${status.model}` : "AI 未配置"}
            </span>
          )}
          <span className={`pill ${autoOn ? "pill-public" : ""}`}>
            自动整理 {autoOn ? "已开启" : "未开启"}
          </span>
          {semantic && (
            <span className="pill" title={semantic.reason || ""}>
              语义向量 {semantic.available ? "可用" : "未启用"}
            </span>
          )}
          {status?.limits && (
            <span className="pill" title="图片 / 扫描版 PDF 的本地识别状态">
              本地 OCR {status.limits.ocr_enabled ? "已开启" : "未开启"}
            </span>
          )}
          {semantic?.available && (
            <button
              type="button"
              className="btn btn-sm"
              onClick={async () => {
                setError("");
                try {
                  const r = await api.agentReindex();
                  setNotice(
                    `语义索引重建完成：${r.reindexed} 份，剩余待建 ${r.remaining_stale} 份。`
                  );
                  loadStatus();
                } catch (e) {
                  setError(e.message || "重建语义索引失败");
                }
              }}
            >
              重建语义索引
            </button>
          )}
        </div>
      </div>

      {!configured && status && (
        <div className="notice">
          AI 暂未配置：请在服务器环境变量设置 <code>DEEPSEEK_API_KEY</code> 并令{" "}
          <code>AI_ENABLED=true</code>。未配置时上传 / 存储 / 全文检索仍可用，AI 整理会暂停等待。
        </div>
      )}
      {semantic && !semantic.available && (
        <div className="notice notice-muted">
          语义检索：{semantic.reason}。当前使用「全文检索 + AI 查询扩展」，不伪造向量索引。
        </div>
      )}
      {status?.stale_index_documents > 0 && (
        <div className="notice notice-muted">
          有 {status.stale_index_documents} 份资料的索引版本较旧，可对相应资料点「重新整理」重建索引。
        </div>
      )}
      {error && <div className="notice notice-error">{error}</div>}
      {notice && <div className="notice">{notice}</div>}

      <div className="agent-top">
        <section className="agent-panel">
          <div className="agent-panel-head">
            <h2>上传资料</h2>
            <label className="agent-toggle" title="开启后新上传资料自动整理">
              <input type="checkbox" checked={autoOn} onChange={toggleAuto} />
              自动整理
            </label>
          </div>
          <div
            className={`agent-drop${dragOver ? " drag-over" : ""}`}
            onDragOver={(e) => {
              e.preventDefault();
              setDragOver(true);
            }}
            onDragLeave={() => setDragOver(false)}
            onDrop={(e) => {
              e.preventDefault();
              setDragOver(false);
              uploadFiles(e.dataTransfer.files);
            }}
            onClick={() => fileInputRef.current && fileInputRef.current.click()}
            role="button"
            tabIndex={0}
            onKeyDown={(e) => {
              if (e.key === "Enter" || e.key === " ") fileInputRef.current?.click();
            }}
          >
            <Icon name="upload" size={22} />
            <div>
              <strong>拖拽 / 点击选择，或 Ctrl+V 粘贴截图</strong>
              <span className="muted">
                PDF / JPG / PNG / WebP / Word / PPT / Excel / Markdown / TXT / EPUB / 压缩包
              </span>
            </div>
            <input
              ref={fileInputRef}
              type="file"
              multiple
              accept={ACCEPT}
              hidden
              onChange={(e) => {
                uploadFiles(e.target.files);
                e.target.value = "";
              }}
            />
          </div>
          {uploading && (
            <div className="agent-uploading">
              正在上传 {uploading.done}/{uploading.total}：{uploading.current}
            </div>
          )}
          {pendingUploads.length > 0 && (
            <div className="agent-pending">
              <span>{pendingUploads.length} 份资料待整理（仅存储，未发送 AI）</span>
              <button type="button" className="btn btn-sm btn-primary" onClick={ingestPending}>
                <Icon name="ai" size={14} />立即整理
              </button>
            </div>
          )}
          <div className="agent-panel-actions">
            <button type="button" className="btn btn-sm" onClick={previewIngestAll}>
              <Icon name="refresh" size={14} />整理现有资料
            </button>
            <span className="muted">
              已索引 {status?.document_count ?? 0} 份 · 分块 {status?.chunk_count ?? 0} · 分类{" "}
              {status?.category_count ?? 0}
            </span>
          </div>
        </section>

        <section className="agent-panel">
          <div className="agent-panel-head">
            <h2>处理队列</h2>
            <span className="muted">
              排队 {counts.queued || 0} · 处理中 {counts.processing || 0} · 失败{" "}
              {counts.failed || 0} · 暂停 {counts.paused || 0}
            </span>
          </div>
          {activeJobs.length === 0 ? (
            <p className="empty-inline">队列空闲。上传资料后会自动整理。</p>
          ) : (
            <ul className="agent-jobs">
              {activeJobs.map((j) => (
                <li key={j.id} className="agent-job">
                  <div className="agent-job-main">
                    <span className="agent-job-name" title={j.file_name}>
                      {j.file_name || `任务 #${j.id}`}
                    </span>
                    <span className={`agent-badge agent-badge-${j.status}`}>
                      {JOB_LABEL[j.status] || j.status}
                    </span>
                    <span className="muted">
                      {STAGE_LABEL[j.stage] || j.stage}
                      {j.attempts ? ` · 第 ${j.attempts} 次` : ""}
                    </span>
                  </div>
                  {j.error && <div className="agent-job-error">{j.error}</div>}
                  <div className="agent-job-actions">
                    {(j.status === "failed" || j.status === "paused") && (
                      <button type="button" className="btn btn-sm" onClick={() => jobAction(j, "retry")}>
                        <Icon name="refresh" size={13} />重试
                      </button>
                    )}
                    {(j.status === "queued" || j.status === "processing") && (
                      <button type="button" className="btn btn-sm" onClick={() => jobAction(j, "pause")}>
                        <Icon name="stop" size={13} />暂停
                      </button>
                    )}
                    <button type="button" className="btn btn-sm" onClick={() => jobAction(j, "cancel")}>
                      <Icon name="close" size={13} />取消
                    </button>
                  </div>
                </li>
              ))}
            </ul>
          )}
        </section>

        <section className="agent-panel">
          <div className="agent-panel-head">
            <h2>最近整理</h2>
            {categories.length > 0 && (
              <details className="agent-categories">
                <summary>分类（{categories.length}）</summary>
                <div className="agent-cat-list">
                  {categories.map((c) => (
                    <span className={`tag${c.locked ? " tag-locked" : ""}`} key={c.id}>
                      <button
                        type="button"
                        className="linklike"
                        onClick={() => toggleCategoryLock(c)}
                        title={c.locked ? "已锁定（点击解锁）" : "点击锁定，阻止自动重分类"}
                      >
                        {c.path.join(" / ")} · {c.document_count}
                        {c.locked ? " 🔒" : ""}
                      </button>
                      <button
                        type="button"
                        className="icon-btn"
                        title="重命名分类"
                        onClick={() => renameCategory(c)}
                      >
                        <Icon name="edit" size={11} />
                      </button>
                      <button
                        type="button"
                        className="tag-x"
                        title="删除分类（资料变为未分类）"
                        onClick={() => removeCategory(c)}
                      >
                        <Icon name="close" size={11} />
                      </button>
                    </span>
                  ))}
                </div>
              </details>
            )}
          </div>
          {documents.length === 0 ? (
            <p className="empty-inline">还没有已整理的资料。</p>
          ) : (
            <ul className="agent-docs">
              {documents.map((d) => (
                <li key={d.id} className="agent-doc">
                  <div className="agent-doc-title">
                    {d.ai_note_id ? (
                      <a href={`#/knowledge/${d.ai_note_id}`}>{d.title || d.original_name}</a>
                    ) : (
                      <span>{d.title || d.original_name}</span>
                    )}
                    <span className={`agent-badge agent-parse-${d.parse_status}`}>
                      {PARSE_LABEL[d.parse_status] || d.parse_status}
                    </span>
                  </div>
                  <div className="muted agent-doc-meta">
                    {d.page_count ? `${d.page_count} 页 · ` : ""}
                    {d.char_count ? `${d.char_count} 字 · ` : ""}
                    {d.embedding_status === "ok" ? "语义索引已建" : "全文索引"}
                    {d.parse_note ? ` · ${d.parse_note}` : ""}
                  </div>
                  {d.library_file_id && (
                    <div className="agent-job-actions">
                      <button
                        type="button"
                        className="btn btn-sm"
                        onClick={() => reprocessDoc(d)}
                      >
                        <Icon name="refresh" size={13} />重新整理
                      </button>
                    </div>
                  )}
                </li>
              ))}
            </ul>
          )}
        </section>
      </div>

      <div className="ai-layout">
        <aside className="ai-side">
          <button type="button" className="btn btn-primary ai-new" onClick={newConversation}>
            <Icon name="plus" size={16} />新建对话
          </button>
          <div className="ai-conv-list">
            {conversations.length === 0 ? (
              <p className="empty-inline">还没有对话。</p>
            ) : (
              conversations.map((c) => (
                <div className={`ai-conv${convId === c.id ? " active" : ""}`} key={c.id}>
                  <button type="button" className="ai-conv-title" onClick={() => openConversation(c.id)} title={c.title}>
                    {c.title}
                  </button>
                  <button type="button" className="icon-btn" onClick={() => rename(c)} aria-label="重命名">
                    <Icon name="edit" size={14} />
                  </button>
                  <button type="button" className="icon-btn" onClick={() => removeConv(c)} aria-label="删除">
                    <Icon name="trash" size={14} />
                  </button>
                </div>
              ))
            )}
          </div>
          {status && (
            <div className="ai-usage">
              <div>今日用量（含自动整理）</div>
              <div className="ai-usage-num">
                {(status.usage_today?.tokens || 0).toLocaleString()} /{" "}
                {(status.limits?.daily_token_limit || 0).toLocaleString()} tokens
              </div>
              <div className="ai-usage-num">
                估算 ${Number(status.usage_today?.cost || 0).toFixed(4)} / 预算 $
                {status.limits?.daily_budget_usd}
              </div>
              <div className="ai-usage-note">
                按官方 {status.model} 单价估算，仅供参考，非真实账单。Agent 单次最多调用{" "}
                {status.limits?.max_tool_calls} 次工具。
              </div>
            </div>
          )}
        </aside>

        <section className="ai-main">
          <div className="ai-messages" ref={scrollRef}>
            {messages.length === 0 && !busy && (
              <div className="ai-welcome">
                <Icon name="ai" size={36} />
                <h2>向你的整个知识库提问</h2>
                <p>
                  不需要选择文件。Agent 会在已授权的知识库中自主检索、读取原文并给出带来源的回答；
                  找不到证据时会明确说明。
                </p>
              </div>
            )}
            {messages.map((m, idx) => (
              <div className={`ai-msg ai-msg-${m.role}`} key={m.id}>
                <div className="ai-msg-role">{m.role === "user" ? "我" : "Agent"}</div>
                <div className="ai-msg-body">
                  {m.role === "assistant" ? renderMarkdown(m.content) : <p>{m.content}</p>}
                  {m.role === "assistant" && idx === lastAssistantIdx && lastMeta && (
                    <div className="agent-meta">
                      {lastMeta.citations?.length > 0 && (
                        <div className="agent-cites">
                          <span className="muted">来源：</span>
                          {lastMeta.citations.map((c, i) => (
                            <button
                              type="button"
                              key={`${c.document_id}-${c.chunk_id}-${i}`}
                              className="agent-cite"
                              onClick={() => viewCitation(c)}
                              title="查看原文片段"
                            >
                              {c.title}
                              {c.page ? `（第 ${c.page} 页）` : c.section ? `（${c.section}）` : ""}
                            </button>
                          ))}
                        </div>
                      )}
                      {lastMeta.toolCalls?.length > 0 && (
                        <details className="agent-tools">
                          <summary>工具执行记录（{lastMeta.toolCalls.length} 步）</summary>
                          <ol>
                            {lastMeta.toolCalls.map((t, i) => (
                              <li key={i} className={t.ok ? "" : "tool-failed"}>
                                <code>{t.tool}</code>
                                <span className="muted"> {t.duration_ms}ms</span>
                                {t.args && Object.keys(t.args).length > 0 && (
                                  <span className="muted"> · {JSON.stringify(t.args)}</span>
                                )}
                                {t.result_summary && (
                                  <pre className="agent-tool-result">{t.result_summary}</pre>
                                )}
                              </li>
                            ))}
                          </ol>
                        </details>
                      )}
                      {lastMeta.usage && (
                        <div className="agent-usage-line muted">
                          本次 {lastMeta.steps ?? lastMeta.toolCalls?.length ?? 0} 步 ·{" "}
                          {lastMeta.usage.total_tokens || 0} tokens · 估算 $
                          {Number(lastMeta.usage.estimated_cost || 0).toFixed(5)}
                          {lastMeta.stopReason === "limit" ? " · 已达工具调用上限" : ""}
                        </div>
                      )}
                    </div>
                  )}
                </div>
              </div>
            ))}
            {busy && (
              <div className="ai-msg ai-msg-assistant">
                <div className="ai-msg-role">Agent</div>
                <div className="ai-msg-body">
                  <p className="muted">正在检索知识库并生成回答…（可点击取消）</p>
                </div>
              </div>
            )}
            {citationView && (
              <div className="citation-view">
                <div className="citation-view-head">
                  <strong>{citationView.title}</strong>
                  <span className="muted">
                    {citationView.page ? `第 ${citationView.page} 页` : citationView.section || ""}
                  </span>
                  <button type="button" className="icon-btn" onClick={() => setCitationView(null)} aria-label="关闭">
                    <Icon name="close" size={14} />
                  </button>
                </div>
                <pre className="citation-view-text">{citationView.text}</pre>
              </div>
            )}
          </div>

          <div className="ai-composer">
            <div className="ai-composer-tools">
              <label className="ai-thinking" title="深度思考会明显增加耗时与 token 用量">
                <input
                  type="checkbox"
                  checked={thinking}
                  onChange={(e) => setThinking(e.target.checked)}
                  disabled={busy}
                />
                深度思考
              </label>
              <span className="ai-composer-hint">
                问题与检索到的资料片段会发送给 DeepSeek。Agent 只读分析，不修改或公开资料。
              </span>
            </div>
            <div className="ai-input-row">
              <textarea
                rows={3}
                value={input}
                onChange={(e) => setInput(e.target.value)}
                placeholder={configured ? "向整个知识库提问，Enter 发送，Shift+Enter 换行" : "AI 未配置"}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && !e.shiftKey) {
                    e.preventDefault();
                    ask();
                  }
                }}
                disabled={!configured || busy}
              />
              {busy ? (
                <button type="button" className="btn btn-danger ai-send" onClick={stop}>
                  <Icon name="stop" size={16} />取消
                </button>
              ) : (
                <button
                  type="button"
                  className="btn btn-primary ai-send"
                  onClick={ask}
                  disabled={!configured || !input.trim()}
                >
                  <Icon name="send" size={16} />提问
                </button>
              )}
            </div>
          </div>
        </section>
      </div>
    </div>
  );
}
