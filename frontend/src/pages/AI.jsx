import { useCallback, useEffect, useRef, useState } from "react";
import { api, streamAiChat } from "../api.js";
import { Icon } from "../icons.jsx";
import renderMarkdown from "../markdown.jsx";

const MODES = [
  { key: "chat", label: "自由问答" },
  { key: "summarize", label: "资料摘要" },
  { key: "keypoints", label: "核心知识点" },
  { key: "outline", label: "复习提纲" },
  { key: "questions", label: "生成练习题" },
  { key: "tags", label: "推荐标签" },
];
const AI_EXT = new Set(["pdf", "md", "markdown", "txt"]);

export default function AI({ user }) {
  const isAdmin = !!(user && user.is_admin);
  const [status, setStatus] = useState(null);
  const [conversations, setConversations] = useState([]);
  const [convId, setConvId] = useState(null);
  const [messages, setMessages] = useState([]);
  const [input, setInput] = useState("");
  const [mode, setMode] = useState("chat");
  const [libraryFiles, setLibraryFiles] = useState([]);
  const [selectedFiles, setSelectedFiles] = useState([]);
  const [showFiles, setShowFiles] = useState(false);
  const [thinking, setThinking] = useState(false);
  const [streaming, setStreaming] = useState({ active: false, text: "", reasoning: "" });
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const abortRef = useRef(null);
  const scrollRef = useRef(null);
  const thinkingInit = useRef(false);

  const loadStatus = useCallback(() => {
    api.aiStatus().then(setStatus).catch(() => setStatus(null));
  }, []);
  const loadConversations = useCallback(() => {
    api.listAiConversations().then((c) => setConversations(Array.isArray(c) ? c : [])).catch(() => {});
  }, []);

  useEffect(() => {
    if (!isAdmin) return;
    loadStatus();
    loadConversations();
    api
      .listLibraryFiles({})
      .then((f) => setLibraryFiles((Array.isArray(f) ? f : []).filter((x) => x.kind === "file")))
      .catch(() => {});
  }, [isAdmin, loadStatus, loadConversations]);

  useEffect(() => {
    if (scrollRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
    }
  }, [messages, streaming.text]);

  // 只在首次拿到状态时按后端默认值初始化「深度思考」开关，之后尊重用户选择
  useEffect(() => {
    if (status && !thinkingInit.current) {
      setThinking(!!status.default_thinking);
      thinkingInit.current = true;
    }
  }, [status]);

  const openConversation = async (id) => {
    setConvId(id);
    setError("");
    try {
      const m = await api.listAiMessages(id);
      setMessages(Array.isArray(m) ? m : []);
    } catch (e) {
      setError(e.message);
    }
  };

  const newConversation = () => {
    setConvId(null);
    setMessages([]);
    setSelectedFiles([]);
    setInput("");
    setError("");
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

  const toggleFile = (id) => {
    setSelectedFiles((prev) =>
      prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]
    );
  };

  const stop = () => {
    if (abortRef.current) abortRef.current.abort();
  };

  const send = async () => {
    if (!input.trim() || streaming.active) return;
    if (!status?.configured) {
      setError("AI 未配置，请先设置 DEEPSEEK_API_KEY 并开启 AI_ENABLED。");
      return;
    }
    setNotice("");
    setError("");
    if (
      selectedFiles.length > 0 &&
      !window.confirm(
        `将把选中的 ${selectedFiles.length} 个资料文件的内容发送给 DeepSeek 外部服务用于分析。\n文件内容会被视为不可信数据，AI 只做只读分析。确认继续？`
      )
    ) {
      return;
    }
    const text = input.trim();
    setInput("");
    let cid = convId;
    try {
      if (!cid) {
        const conv = await api.createAiConversation(text.slice(0, 40));
        cid = conv.id;
        setConvId(cid);
        loadConversations();
      }
    } catch (e) {
      setError(e.message);
      return;
    }

    setMessages((m) => [...m, { id: `tmp-${Date.now()}`, role: "user", content: text }]);
    setStreaming({ active: true, text: "", reasoning: "" });
    const controller = new AbortController();
    abortRef.current = controller;
    let received = false;

    try {
      await streamAiChat(
        { conversation_id: cid, message: text, file_ids: selectedFiles, mode, thinking },
        {
          signal: controller.signal,
          onEvent: (ev) => {
            if (ev.type === "delta") {
              received = true;
              setStreaming((s) => ({ ...s, text: s.text + ev.text }));
            } else if (ev.type === "reasoning") {
              setStreaming((s) => ({ ...s, reasoning: s.reasoning + ev.text }));
            } else if (ev.type === "error") {
              setError(ev.message || "AI 生成失败");
            }
          },
        }
      );
    } catch (e) {
      if (e.name !== "AbortError") setError(e.message || "AI 生成失败");
    } finally {
      setStreaming({ active: false, text: "", reasoning: "" });
      abortRef.current = null;
      // 稍等后端把（可能的）部分回答落库，再刷新消息与用量
      setTimeout(async () => {
        try {
          const m = await api.listAiMessages(cid);
          setMessages(Array.isArray(m) ? m : []);
        } catch (e) {
          /* ignore */
        }
        loadStatus();
        loadConversations();
      }, 350);
    }
  };

  const saveLast = async () => {
    const assistant = [...messages].reverse().find((m) => m.role === "assistant");
    if (!assistant) {
      setError("还没有可保存的 AI 回答。");
      return;
    }
    const title = window.prompt("保存为知识笔记，标题：", assistant.content.slice(0, 20) || "AI 整理笔记");
    if (title === null) return;
    try {
      await api.saveAiNote({
        message_id: assistant.id,
        title: title || "AI 整理笔记",
        folder: "AI 整理",
      });
      setNotice("已保存为私人知识笔记，可在「知识笔记」中查看。");
    } catch (e) {
      setError(e.message);
    }
  };

  if (!isAdmin) {
    return (
      <div className="ai-page">
        <div className="page-head"><h1>AI 学习助手</h1></div>
        <div className="notice">AI 学习助手仅对管理员开放。请用管理员账号登录后使用。</div>
      </div>
    );
  }

  const selectedFileObjs = libraryFiles.filter((f) => selectedFiles.includes(f.id));
  const configured = !!status?.configured;

  return (
    <div className="ai-page">
      <div className="page-head">
        <div>
          <h1>AI 学习助手</h1>
          <p className="page-sub">基于 DeepSeek，可读取你主动选择的资料，辅助整理与复习。</p>
        </div>
        <div className="page-actions">
          {status && (
            <span className={`pill ${configured ? "pill-public" : "pill-private"}`}>
              {configured ? `已连接 · ${status.model}` : "未配置"}
            </span>
          )}
        </div>
      </div>

      {!configured && status && (
        <div className="notice">
          AI 暂未配置。请在服务器环境变量中设置 <code>DEEPSEEK_API_KEY</code> 并令{" "}
          <code>AI_ENABLED=true</code>（详见 .env.example），其余功能仍可正常使用。
        </div>
      )}
      {error && <div className="notice notice-error">{error}</div>}
      {notice && <div className="notice">{notice}</div>}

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
              <div>今日用量</div>
              <div className="ai-usage-num">
                {status.used_today_tokens.toLocaleString()} / {status.daily_token_limit.toLocaleString()} tokens
              </div>
              <div className="ai-usage-num">
                估算 ${status.used_today_cost.toFixed(4)} / 预算 ${status.daily_budget_usd}
              </div>
              <div className="ai-usage-note">
                按官方 {status.model} 单价估算：缓存命中 ${status.price_cache_hit_per_m}/M、
                未命中 ${status.price_cache_miss_per_m}/M、输出 ${status.price_output_per_m}/M；
                高峰时段（UTC 周一至周五 01-04 / 06-10）×2。仅供参考，非真实账单。
              </div>
              {status.known_model === false && (
                <div className="ai-usage-note">当前模型名为自定义值，费用按 deepseek-flash 估算。</div>
              )}
            </div>
          )}
        </aside>

        <section className="ai-main">
          <div className="ai-messages" ref={scrollRef}>
            {messages.length === 0 && !streaming.active && (
              <div className="ai-welcome">
                <Icon name="ai" size={36} />
                <h2>开始一次学习对话</h2>
                <p>可以直接提问，也可以在下方选择资料库文件作为上下文，让 AI 帮你摘要、整理知识点或出题。</p>
              </div>
            )}
            {messages.map((m) => (
              <div className={`ai-msg ai-msg-${m.role}`} key={m.id}>
                <div className="ai-msg-role">{m.role === "user" ? "我" : "AI"}</div>
                <div className="ai-msg-body">
                  {m.role === "assistant" ? renderMarkdown(m.content) : <p>{m.content}</p>}
                </div>
              </div>
            ))}
            {streaming.active && (
              <div className="ai-msg ai-msg-assistant">
                <div className="ai-msg-role">AI</div>
                <div className="ai-msg-body">
                  {streaming.reasoning && <details className="ai-reasoning"><summary>思考过程</summary><p>{streaming.reasoning}</p></details>}
                  {streaming.text ? renderMarkdown(streaming.text) : <p className="muted">正在生成…</p>}
                </div>
              </div>
            )}
          </div>

          <div className="ai-composer">
            <div className="ai-composer-tools">
              <select value={mode} onChange={(e) => setMode(e.target.value)} className="select-sm">
                {MODES.map((m) => (
                  <option key={m.key} value={m.key}>{m.label}</option>
                ))}
              </select>
              <label className="ai-thinking" title="深度思考会明显增加耗时与 token 用量">
                <input
                  type="checkbox"
                  checked={thinking}
                  onChange={(e) => setThinking(e.target.checked)}
                  disabled={streaming.active}
                />
                深度思考
              </label>
              <button type="button" className="btn btn-sm" onClick={() => setShowFiles((v) => !v)}>
                <Icon name="folder" size={15} />
                资料 {selectedFiles.length ? `(${selectedFiles.length})` : ""}
              </button>
              <button type="button" className="btn btn-sm" onClick={saveLast} title="把最后一条 AI 回答保存为私人笔记">
                <Icon name="save" size={15} />保存为笔记
              </button>
              <span className="ai-composer-hint">资料仅在你主动选择后才会发送给外部 AI</span>
            </div>

            {showFiles && (
              <div className="ai-file-picker">
                {libraryFiles.length === 0 ? (
                  <p className="empty-inline">资料库还没有文件。</p>
                ) : (
                  libraryFiles.map((f) => {
                    const supported = AI_EXT.has(f.ext);
                    return (
                      <label className={`ai-file-item${supported ? "" : " disabled"}`} key={f.id} title={supported ? "" : "该格式暂不支持 AI 解析"}>
                        <input
                          type="checkbox"
                          disabled={!supported}
                          checked={selectedFiles.includes(f.id)}
                          onChange={() => toggleFile(f.id)}
                        />
                        <Icon name="file" size={15} />
                        <span>{f.original_name}</span>
                      </label>
                    );
                  })
                )}
              </div>
            )}

            {selectedFileObjs.length > 0 && (
              <div className="ai-selected-files">
                {selectedFileObjs.map((f) => (
                  <span className="tag" key={f.id}>
                    {f.original_name}
                    <button type="button" className="tag-x" onClick={() => toggleFile(f.id)} aria-label="移除">
                      <Icon name="close" size={12} />
                    </button>
                  </span>
                ))}
              </div>
            )}

            <div className="ai-input-row">
              <textarea
                rows={3}
                value={input}
                onChange={(e) => setInput(e.target.value)}
                placeholder={configured ? "输入问题，Enter 发送，Shift+Enter 换行" : "AI 未配置"}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && !e.shiftKey) {
                    e.preventDefault();
                    send();
                  }
                }}
                disabled={!configured || streaming.active}
              />
              {streaming.active ? (
                <button type="button" className="btn btn-danger ai-send" onClick={stop}>
                  <Icon name="stop" size={16} />停止
                </button>
              ) : (
                <button type="button" className="btn btn-primary ai-send" onClick={send} disabled={!configured || !input.trim()}>
                  <Icon name="send" size={16} />发送
                </button>
              )}
            </div>
          </div>
        </section>
      </div>
    </div>
  );
}
