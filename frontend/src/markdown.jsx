// 轻量 Markdown 渲染（v1.7.0）：支持标题、列表、引用、代码块（highlight.js 高亮）、
// 图片、链接、加粗 / 斜体 / 行内代码，以及 KaTeX 数学公式（$...$ / $$...$$）。
//
// XSS 安全：
// - 普通文本全部走 React 元素渲染，不插入原始 HTML；
// - 代码高亮由 highlight.js 生成（已转义），公式由 KaTeX 生成（已转义输入），
//   两者通过 dangerouslySetInnerHTML 注入的都是安全转义后的 HTML；
// - 链接统一 target=_blank rel=noopener noreferrer，且拒绝 javascript: 等危险协议。
import hljs from "highlight.js/lib/common";
import katex from "katex";

const SAFE_URL = /^(https?:|mailto:|#|\/|\.\/|\.\.\/)/i;

function safeHref(url) {
  const value = String(url || "").trim();
  return SAFE_URL.test(value) ? value : "#";
}

function renderMath(expr, display) {
  try {
    return katex.renderToString(expr, {
      displayMode: display,
      throwOnError: false,
      output: "html",
    });
  } catch (e) {
    return "";
  }
}

function MathNode({ expr, display }) {
  return (
    <span
      className={display ? "md-math md-math-block" : "md-math"}
      dangerouslySetInnerHTML={{ __html: renderMath(expr, display) }}
    />
  );
}

// 行内语法：行内代码、图片、公式、加粗、斜体、链接（按优先级排列）
const INLINE_RE =
  /(`[^`]+`|!\[([^\]]*)\]\(([^)]+)\)|\$[^$\n]+\$|\*\*[^*]+\*\*|\*[^*]+\*|\[([^\]]+)\]\(([^)]+)\))/;

function parseInline(text, keyOffset = 0) {
  const source = String(text || "");
  const m = source.match(INLINE_RE);
  if (!m) return [source];
  const idx = m.index;
  const parts = [];
  if (idx > 0) parts.push(source.slice(0, idx));
  const token = m[0];
  const k = keyOffset;
  if (token.startsWith("`")) {
    parts.push(<code key={k}>{token.slice(1, -1)}</code>);
  } else if (token.startsWith("![")) {
    parts.push(
      <img
        key={k}
        className="md-image"
        src={safeHref(m[3])}
        alt={m[2] || ""}
        loading="lazy"
      />
    );
  } else if (token.startsWith("$")) {
    parts.push(<MathNode key={k} expr={token.slice(1, -1)} display={false} />);
  } else if (token.startsWith("**")) {
    parts.push(
      <strong key={k}>{parseInline(token.slice(2, -2), k + 100)}</strong>
    );
  } else if (token.startsWith("*")) {
    parts.push(<em key={k}>{parseInline(token.slice(1, -1), k + 100)}</em>);
  } else {
    parts.push(
      <a key={k} href={safeHref(m[5])} target="_blank" rel="noopener noreferrer">
        {m[4]}
      </a>
    );
  }
  parts.push(
    ...parseInline(source.slice(idx + token.length), k + 1)
  );
  return parts;
}

function highlightCode(code, lang) {
  try {
    if (lang && hljs.getLanguage(lang)) {
      return hljs.highlight(code, { language: lang, ignoreIllegals: true }).value;
    }
    return hljs.highlightAuto(code).value;
  } catch (e) {
    return code.replace(/[&<>]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c]));
  }
}

function renderBlocks(text) {
  const lines = String(text || "").split("\n");
  const blocks = [];
  let i = 0;
  let inCode = false;
  let codeLang = "";
  let codeBuf = [];
  let inMath = false;
  let mathBuf = [];

  const push = (node) => blocks.push(node);

  while (i < lines.length) {
    const line = lines[i];
    const trimmed = line.trim();

    if (inCode) {
      if (trimmed.startsWith("```")) {
        const code = codeBuf.join("\n");
        push(
          <pre key={blocks.length} className="md-code">
            <code
              className={`hljs${codeLang ? " language-" + codeLang : ""}`}
              dangerouslySetInnerHTML={{ __html: highlightCode(code, codeLang) }}
            />
          </pre>
        );
        codeBuf = [];
        codeLang = "";
        inCode = false;
      } else {
        codeBuf.push(line);
      }
      i++;
      continue;
    }

    if (inMath) {
      if (trimmed === "$$") {
        push(<MathNode key={blocks.length} expr={mathBuf.join("\n")} display />);
        mathBuf = [];
        inMath = false;
      } else {
        mathBuf.push(line);
      }
      i++;
      continue;
    }

    // 代码块开始：```lang
    if (trimmed.startsWith("```")) {
      inCode = true;
      codeLang = trimmed.slice(3).trim().split(/\s+/)[0] || "";
      i++;
      continue;
    }

    // 独立公式块：$$ ... $$
    if (trimmed === "$$") {
      inMath = true;
      i++;
      continue;
    }

    if (!trimmed) {
      i++;
      continue;
    }

    // 分割线
    if (/^(-{3,}|\*{3,})$/.test(trimmed)) {
      push(<hr key={blocks.length} />);
      i++;
      continue;
    }

    // 标题 #~######
    const heading = trimmed.match(/^(#{1,6})\s+(.+)$/);
    if (heading) {
      const level = heading[1].length;
      const Tag = level === 1 ? "h2" : level === 2 ? "h3" : "h4";
      push(<Tag key={blocks.length}>{parseInline(heading[2])}</Tag>);
      i++;
      continue;
    }

    // 无序列表
    if (/^[-*]\s+/.test(trimmed)) {
      const items = [];
      while (i < lines.length && /^[-*]\s+/.test(lines[i].trim())) {
        items.push(
          <li key={items.length}>{parseInline(lines[i].trim().replace(/^[-*]\s+/, ""))}</li>
        );
        i++;
      }
      push(<ul key={blocks.length}>{items}</ul>);
      continue;
    }

    // 有序列表
    if (/^\d+\.\s/.test(trimmed)) {
      const items = [];
      while (i < lines.length && /^\d+\.\s/.test(lines[i].trim())) {
        items.push(
          <li key={items.length}>
            {parseInline(lines[i].trim().replace(/^\d+\.\s/, ""))}
          </li>
        );
        i++;
      }
      push(<ol key={blocks.length}>{items}</ol>);
      continue;
    }

    // 引用（合并连续行）
    if (trimmed.startsWith(">")) {
      const buf = [];
      while (i < lines.length && lines[i].trim().startsWith(">")) {
        buf.push(lines[i].trim().replace(/^>\s?/, ""));
        i++;
      }
      push(<blockquote key={blocks.length}>{parseInline(buf.join(" "))}</blockquote>);
      continue;
    }

    push(<p key={blocks.length}>{parseInline(trimmed)}</p>);
    i++;
  }

  // 未闭合的代码块 / 公式也渲染，避免内容丢失
  if (inCode) {
    push(
      <pre key={blocks.length} className="md-code">
        <code
          className="hljs"
          dangerouslySetInnerHTML={{ __html: highlightCode(codeBuf.join("\n"), codeLang) }}
        />
      </pre>
    );
  }
  if (inMath) {
    push(<MathNode key={blocks.length} expr={mathBuf.join("\n")} display />);
  }
  return blocks;
}

export default function renderMarkdown(text) {
  return renderBlocks(text);
}
