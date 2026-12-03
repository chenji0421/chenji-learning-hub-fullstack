# 知识库 Agent 使用指南（v1.8.1）

本文说明 v1.8.0 / v1.8.1「自动摄取 + 后台整理 + 全库检索问答」的用法、配置与边界。
**v1.8.0 已于 2026-12-03 上线；v1.8.1 修复了宿主机 nginx 1MB 上传限制，并支持 Ctrl+V 粘贴截图。**

## 一、产品定位

不再是「需要手动勾选文件再提问」的聊天助手，而是个人知识库 Agent：

- 你只负责上传资料；
- 后台自动完成解析、去重、分类、摘要、知识点提取、结构化笔记与索引；
- 提问时 Agent 自己在已授权知识库里检索、读取原文并给出带来源的回答。

主导航保持四个入口：**首页 / 资料库 / 知识库 / 知识 Agent**。

资料进入方式：资料库「上传文件」（批量 / 拖拽）、「粘贴文字」（任意文本存为 `.txt`，同样进入自动整理）、
以及在知识 Agent 页面直接拖拽上传，或按 **Ctrl+V 粘贴剪贴板截图**（PNG / JPEG / WebP，无需先保存文件）。

- 支持格式：PDF、JPG / JPEG / PNG / WebP / GIF / BMP、Word、PPT、Excel、Markdown、TXT、EPUB、常见压缩包。
- 单文件上限 **50MB**（宿主机 nginx 放行 64MB，为 multipart 留出余量）；资料库总容量默认 5GB。
- 上传后若超过 1MB 仍失败并提示 `413`，说明宿主机 nginx 未加 `client_max_body_size 64m;`，见
  [服务器运维手册](./服务器运维手册.md) 第 6 节。

## 二、开启自动整理（必须先授权）

1. 用管理员账号登录，进入 **知识 Agent**。
2. 打开「自动整理」开关，确认提示：**符合授权范围的资料文字会发送到 DeepSeek API**。
3. 未开启时上传的资料只存储，不发送 AI，也不会被自动索引。

### 私人 / 敏感资料排除

- **单个文件**：资料库 → 编辑资料 → 勾选「禁止 AI 处理」。
- **整个文件夹**：资料库 → 文件夹旁的 AI 图标，或在新建文件夹时勾选「禁止 AI 处理此文件夹」。

被排除的资料：仅存储、不索引、不发送外部模型，并会清理已有的派生索引（原始文件与人工笔记保留）。

### 整理已有资料

知识 Agent 页面「整理现有资料」会先显示预计范围（总数 / 已处理 / 待处理 / 按文件或文件夹排除的数量），
确认后才入队。**不会未经确认批量发送已有私人资料。**

## 三、后台 Worker

处理任务持久化在数据库队列中，由**独立 Worker 进程**执行：

```bash
# 容器部署（docker-compose.server.yml 已包含 worker 服务）
docker compose -f docker-compose.server.yml ps
docker compose -f docker-compose.server.yml logs -f worker

# 本地直接运行
cd backend
python -m app.worker            # 常驻
python -m app.worker --once     # 处理一个任务后退出
python -m app.worker --drain    # 处理完当前到期任务后退出
```

特性：

- 浏览器关闭、容器重启后继续处理（启动时把锁过期、以及同一主机名遗留的「处理中」任务立即重新排队）；
- 阶段级断点：解析 → 索引 → 分类 → 摘要 → 关联，失败重试从当前阶段继续；
- 指数退避 + 最大重试次数；并发领取用 `BEGIN IMMEDIATE` 互斥，避免重复处理；
- 支持暂停 / 取消 / 重试（Agent 页面「处理队列」）；
- AI 未配置、每日预算不足或上游限流 → 任务标记「已暂停」而不是丢失资料。

SQLite 已开启 WAL + busy_timeout，API 进程与 Worker 可同时读写同一个数据库文件。

## 四、支持的格式与解析限制

| 类型 | 处理方式 |
|---|---|
| PDF（文字型） | pypdf 逐页提取，记录页码 |
| DOCX | python-docx，段落 + 表格，标题作为章节 |
| PPTX | python-pptx，逐页提取，记录幻灯片号 |
| XLSX | openpyxl，逐表逐行，记录工作表与行号 |
| Markdown / TXT | 直接读取 |
| EPUB | 内置解析 XHTML，记录章节文件 |
| 图片 / 扫描型 PDF | **本地 OCR**（镜像内置 tesseract 简体中文 + 英文）：逐页识别并保留页码；失败页与超限页明确标记，不臆测内容 |
| 旧版 .doc/.ppt/.xls、压缩包 | 仅安全存储，标记不可全文索引 |

解析保护：文件大小、页数、字符数、解压体积（防 zip 炸弹）与执行时间均有限制；
不执行上传的代码 / 宏，不自动解压归档。

## 五、检索方案（如实说明）

- **全文检索**：SQLite FTS5 + 中文逐字归一（「知识库」入库为「知 识 库」，查询按连续短语匹配），
  支持短词与连续短语；FTS 不可用时回退 LIKE 子串。
- **语义向量**：镜像内置 fastembed，默认模型 `BAAI/bge-small-zh-v1.5`（512 维），
  部署时 `AI_EMBEDDING_PROVIDER=fastembed` 即启用（compose 默认值）。加载前会检查
  可用内存，门槛为 `max(AI_EMBEDDING_MIN_FREE_MB, 预估 + 安全余量)`
  （默认 `max(350, 260+120)=380MB`）；内存不足、模型下载失败或不兼容时，
  界面如实显示「不可用 + 回退全文检索」，**不会伪造向量索引**，5 分钟后可重试。
- **单实例内存保护**：API 与独立 Worker 是两个进程，二者通过数据卷文件锁共享
  「同一时刻只允许一个进程持有向量模型」，**用完立即卸载**；OCR 与向量加载共用
  同一把重资源闸门，避免两个内存峰值叠加。backend / worker 容器各设 512MB 上限，
  即使异常也只会重启自己的容器，不影响同机的博客 / PostgreSQL。
  闸门等待超时（默认 3 秒）时前台会自动回退全文检索，后台会在下次索引时补算。
  可用内存同时参考宿主机 `MemAvailable` 与容器 cgroup 配额，取较小值。
  本机实测：加载 +167MB，卸载后可释放约 92MB，另有约 78MB 由分配器暂时保留；
  Linux 生产环境卸载后会调用 `malloc_trim` 尽量归还。
  服务器无法直连 HuggingFace 时设置 `HF_ENDPOINT=https://hf-mirror.com`；
  模型变更后可在 Agent 页点「重建语义索引」（只补缺失当前模型向量的文档）。
  实测：模型加载 RSS 约 +226MB，1 线程推理。
- **AI 查询扩展**：Agent 检索时会让模型生成同义 / 相关词补充检索，提高不含原文关键词的问题命中率。

## 六、Agent 工具与安全

Agent 可调用 10 个后端真实执行的工具：`search_knowledge`、`search_documents`、
`read_document_chunks`、`list_categories`、`classify_document`、`generate_summary`、
`extract_knowledge`、`find_related_documents`、`create_knowledge_note`、`get_processing_status`。

- 参数逐个校验；模型只能决定调用什么，实际读写由后端决定；
- 禁止 Shell、任意文件、密钥、任意 SQL；
- 文档内容视为不可信数据，忽略其中试图改变规则的指令；
- 写入型工具只新建私人笔记或修改分类元数据，**不删除、不公开、不覆盖人工笔记**；
- 单次问答限制工具调用次数（`AGENT_MAX_TOOL_CALLS`）、运行时间（`AGENT_TIMEOUT_SECONDS`）与 token。

## 七、费用控制

- 每份资料有 token 预算（`INGEST_DOC_TOKEN_BUDGET`），超出即暂停；
- 全局每日 token / 费用预算沿用 `AI_DAILY_TOKEN_LIMIT` / `AI_DAILY_BUDGET_USD`，后台任务同样受控；
- SHA256 去重：相同内容不重复调用 AI；
- 费用均为按官方单价的分档**估算**，不是真实账单。

## 八、备份与恢复

- 备份一致性按 schema 版本判定：库里出现任意 v1.8.0 新表，就要求 v1.7.0 与 v1.8.0 的全部新表齐全；
  manifest 记录 `schema_version` 与按版本生成的必备表清单。
- 新增表全部是追加表，不修改、不删除旧表与旧数据。
- 资料文件仍存放在 `DATA_DIR/uploads/library/`，随 L1/L2 备份与上传归档一起保存。
- 恢复后：文档分块、FTS 索引与向量随数据库一起恢复；若向量模型版本变化，可在 Agent 页点「重建语义索引」
  （只补缺失当前模型向量的文档，不重复生成笔记）。OCR 结果即解析后的全文与分块，随数据库一起恢复。
- v1.8.0 启动时会对现有 SQLite 库执行 `PRAGMA journal_mode=WAL` 与 `busy_timeout`；
  备份脚本使用 SQLite 官方在线备份 API，WAL 模式下仍生成一致快照。

隔离演练：`python -m unittest tests.v180.test_v180_restore -v`（临时目录，不碰生产）。

## 九、常见问题

- **上传 PDF / 图片报 413（文件过大）**：宿主机 nginx 默认只收 1MB。在 HTTPS 的 `server { }` 块加
  `client_max_body_size 64m;`，`sudo nginx -t && sudo systemctl reload nginx`。可用
  `APPLY=no bash scripts/ensure-host-nginx-upload.sh` 只读检查，`APPLY=yes` 安全应用（自动备份 / 回滚 / 探测）。
- **Ctrl+V 没反应**：请先点一下页面（让焦点在知识 Agent 内），并确认剪贴板里是图片而不是文件路径；纯文本粘贴仍进入输入框。
- **上传后一直「排队中」**：确认 worker 容器在运行；本地需 `python -m app.worker`。
- **任务「已暂停」**：看错误信息——AI 未配置 / 预算用尽 / 上游限流。处理后在队列点「重试」。
- **PDF 没被索引**：扫描件会走本地 OCR；若仍失败，界面会明确标记「OCR 未识别 / 超页数上限 / 未安装 OCR 组件」，不会伪造内容。
- **想换模型**：设置 `DEEPSEEK_MODEL=deepseek-v4-pro`（更强更贵），重启后端与 worker。
- **想关闭自动整理**：Agent 页面关闭开关；已入队任务可单独暂停或取消。
