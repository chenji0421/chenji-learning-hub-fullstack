import { useEffect, useMemo, useRef, useState } from "react";
import { Icon } from "../icons.jsx";

// v1.9.0：真正的多级知识分类树（展开/折叠、计数、更多操作菜单）。
// 树节点来自 /api/admin/agent/categories/tree。

function allIds(nodes, out = []) {
  for (const n of nodes || []) {
    out.push(n.id);
    allIds(n.children, out);
  }
  return out;
}

export default function CategoryTree({
  nodes,
  selectedId = null,
  onSelect = null,
  onAction = null,
  emptyText = "还没有分类",
}) {
  const [expanded, setExpanded] = useState(() => new Set(allIds(nodes)));
  const [menuId, setMenuId] = useState(null);
  const menuRef = useRef(null);

  // 新分类出现时默认展开（不打断用户已折叠的节点）
  useEffect(() => {
    setExpanded((prev) => {
      const next = new Set(prev);
      for (const id of allIds(nodes)) next.add(id);
      return next;
    });
  }, [nodes]);

  useEffect(() => {
    if (menuId === null) return undefined;
    const onDoc = (e) => {
      if (menuRef.current && !menuRef.current.contains(e.target)) setMenuId(null);
    };
    document.addEventListener("mousedown", onDoc);
    return () => document.removeEventListener("mousedown", onDoc);
  }, [menuId]);

  const rows = useMemo(() => {
    const out = [];
    const walk = (list, depth) => {
      for (const node of list || []) {
        out.push({ node, depth });
        if (node.children?.length && expanded.has(node.id)) {
          walk(node.children, depth + 1);
        }
      }
    };
    walk(nodes, 0);
    return out;
  }, [nodes, expanded]);

  if (!nodes || nodes.length === 0) {
    return <p className="empty-inline">{emptyText}</p>;
  }

  const toggle = (id) => {
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  return (
    <ul className="cat-tree" role="tree">
      {rows.map(({ node, depth }) => {
        const hasChildren = !!(node.children && node.children.length);
        const open = expanded.has(node.id);
        return (
          <li key={node.id} className="cat-tree-row" role="treeitem" aria-expanded={hasChildren ? open : undefined}>
            <div
              className={`cat-tree-item${selectedId === node.id ? " active" : ""}`}
              style={{ paddingLeft: `${8 + depth * 16}px` }}
            >
              <button
                type="button"
                className={`cat-tree-caret${hasChildren ? "" : " is-leaf"}`}
                onClick={() => hasChildren && toggle(node.id)}
                aria-label={open ? "折叠" : "展开"}
                tabIndex={hasChildren ? 0 : -1}
              >
                {hasChildren ? (open ? "▾" : "▸") : "·"}
              </button>
              <button
                type="button"
                className="cat-tree-name"
                onClick={() => onSelect && onSelect(node)}
                title={node.path?.join(" / ") || node.name}
              >
                <span className="cat-tree-label">{node.name}</span>
                {node.locked && <span className="cat-lock" title="人工锁定">🔒</span>}
                {node.aliases?.length > 0 && (
                  <span className="cat-alias" title={`别名：${node.aliases.join("、")}`}>
                    ≈
                  </span>
                )}
              </button>
              <span className="cat-count" title="该分类直接资料数">
                {node.document_count ?? 0}
                {node.total_document_count > (node.document_count ?? 0) && (
                  <em title="含子分类的资料总数">共{node.total_document_count}</em>
                )}
              </span>
              {onAction && (
                <span className="cat-more" ref={menuId === node.id ? menuRef : null}>
                  <button
                    type="button"
                    className="icon-btn"
                    aria-label="更多操作"
                    onClick={() => setMenuId(menuId === node.id ? null : node.id)}
                  >
                    ⋯
                  </button>
                  {menuId === node.id && (
                    <span className="cat-menu" role="menu">
                      <button type="button" onClick={() => { setMenuId(null); onAction("rename", node); }}>
                        <Icon name="edit" size={12} /> 重命名
                      </button>
                      <button type="button" onClick={() => { setMenuId(null); onAction("move", node); }}>
                        移到其他分类
                      </button>
                      <button type="button" onClick={() => { setMenuId(null); onAction("merge", node); }}>
                        合并到其他分类
                      </button>
                      <button type="button" onClick={() => { setMenuId(null); onAction("lock", node); }}>
                        {node.locked ? "解锁（允许 AI 调整）" : "锁定（保护人工分类）"}
                      </button>
                      <button type="button" className="danger" onClick={() => { setMenuId(null); onAction("delete", node); }}>
                        <Icon name="close" size={12} /> 删除分类
                      </button>
                    </span>
                  )}
                </span>
              )}
            </div>
          </li>
        );
      })}
    </ul>
  );
}
