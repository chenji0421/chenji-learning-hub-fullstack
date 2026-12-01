# AI live smoke test

手动触发的真实 DeepSeek 冒烟测试，用于验证生产接入后的 AI 链路。对应工作流
`.github/workflows/ai-live-test.yml`，**只在手动输入 `confirm=yes` 时运行**。

- 真实上游调用上限 **6 次**（实际约 5 次），只消耗极少额度。
- 全部在**临时 SQLite + 临时数据目录**中运行，使用自造 Markdown / PDF 虚拟资料，
  不接触生产数据库、日志或真实私人文件。
- API Key 只从环境变量 `DEEPSEEK_API_KEY` 读取，脚本、数据库和日志都不包含它。

覆盖内容：流式对话、多轮对话、PDF 摘要、Markdown 知识点提取、停止生成（上游连接随
生成器关闭释放）、保存为私人笔记、用量与费用估算记录、每日 token/预算限额、未登录
访客越权访问拒绝、AI 只读不改文件、Key 泄漏检查、费用分档与高峰计价。

本地无真实 Key 时可用 `_mako_tests/preflight_ai_live.py` 以伪造上游预演全流程。
