# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

个人及进阶加密货币量化交易者（Windows 10/11 桌面端原生 PyQt6 应用使用者），在日常多任务与盯盘环境中持续监控云端 7×24 量化策略、Telegram 信号跟单执行状态、实盘/模拟盘持仓与风控安全，并按需进行图表分析、复盘回测与 AI 分级辅助决策。

## Product Purpose

「CoinPilot AI · 币航」是一款桌面控制台与自托管 FastAPI + TimescaleDB 云端量化后端协同运行的智能化自主量化交易平台。其核心目标是在保证实盘/模拟盘严格隔离、订单精度校验、幂等对账与全局一键急停底线的前提下，让用户在一套高信噪比、低认知负担的桌面工作台中高效掌控云端策略运行、TG 信号跟单、风险敞口与交易决策。

## Positioning

将「本地低延迟 PyQt6 原生交易工作台 + 28px 迷你盯盘窗」与「云端 7×24 直连 OKX 量化/TG 跟单执行引擎 + 三档权限（Plan / Co-pilot / Autonomous）AI 协作」深度融合：所有下单、撤单、持仓查询与自动执行经由云端加密托管，本地免代理且不保存交易所密钥，同时在桌面端提供瞬时可达的全局一键急停与对账能力。

## Operating Context

- **运行形态**：Windows 10/11 原生 PyQt6 桌面客户端（Python 3.13、Qt 6 高 DPI `PassThrough`），无浏览器壳；配合自托管 FastAPI + TimescaleDB 云端后端运行。
- **高频主工作流**：量化总控与 TG 信号跟单监控（查看云端连接与 OKX 密钥状态、管理跟单频道与预算/杠杆规则、追踪跟单持仓与事件流水、核查风控策略与执行审计日志、必要时触发「一键急停」或「急停并全平」）。
- **关联工作流**：主工作台（可停靠/浮动多面板：多图 K 线、自选列表、委托下单、账户与交易信息、AI 对话）、交易复盘与策略回测、系统设置（常规与网络、图表、工作区布局、云端执行环境、云端后端、AI 服务、软件更新）、28 逻辑像素迷你悬浮盯盘窗。
- **操作节奏**：高频快速扫视状态（正常 / 仅平仓 / 异常停机 / 实盘 vs 模拟盘环境区分）与低频高风险动作（切换环境、修改密钥、编辑跟单频道、一键急停并全平）并存。

## Capabilities and Constraints

- **技术架构约束**：保持 PyQt6 原生桌面架构（QWidget / QDockWidget / QProxyStyle / QSS / QPainter 自绘图表与迷你窗），全面重做全局样式体系与全部主界面（工作台、量化、复盘、设置、弹窗）。
- **安全与隔离底线**：
  - 实盘（`live`）、OKX 模拟盘（`demo`）等作用域数据与状态严格隔离，环境切换必须清晰可辨，防止误操作实盘。
  - 全局一键急停（Kill Switch）与急停全平入口必须始终清晰可达、状态显著。
  - 保留既有合约精度校验、幂等对账、止损保护及三级 AI 权限模式（`plan` / `copilot` / `autonomous`）。
- **工程与兼容约束**：
  - 保留 `coinpilot_ai/ui/theme.py` 的主题注册表机制（兼容 `okx_dark` 与 `enterprise_light` 主题 ID、29 个必需语义颜色令牌及 `events.changed` 广播）以及 `coinpilot_ai/ui/separators.py` 的 `PanelStyle` 全局布局度量测试契约。
  - 保留 Qt 6 高 DPI `PassThrough` 策略、28 逻辑像素迷你窗高度、窗口关闭仅隐藏后台运行、自定义无边框标题栏拖动/缩放行为。
  - 不修改版本号，不破坏既有未提交业务逻辑与自动化测试。

## Brand Commitments

- **品牌名称**：CoinPilot AI · 币航
- **现有品牌资产**：保留现有应用 Logo 图标（`coinpilot_ai/assets/app_icon/app.ico`、`project.png`）与离线 Lucide SVG 图标体系（`coinpilot_ai/assets/lucide/`），以及本地内嵌 `Inter Variable` 字体许可。
- **必须保留的核心业务入口与术语**：全局「急停 / 一键急停 / 急停并全平」、顶部主导航涵盖「工作台 / 量化 / 复盘 / 视图 / 设置」、OKX 模拟盘（demo）/ 实盘（live）环境切换、AI 三级权限（Plan / Co-pilot / Autonomous）。

## Evidence on Hand

- 现有 UI 代码与主题底座：`coinpilot_ai/ui/`（`theme.py`, `separators.py`, `typography.py`, `icons.py`, `common.py`）
- 现有桌面界面模块：`coinpilot_ai/workbench/`（`window.py`, `titlebar.py`, `quant_panel.py`, `settings.py`, `dock.py`, `ai_chat.py`, `ai_cells.py`, `watchlist.py`, `signal_dialog.py`, `position_sync_dialog.py`）、`coinpilot_ai/trading/panel.py`、`coinpilot_ai/review/page.py`、`coinpilot_ai/research/strategy_panel.py`、`coinpilot_ai/charts/`、`coinpilot_ai/desktop/`
- 离线验收与测试套件：`tests/ui/`、`tests/workbench/`、`scripts/qa/verify_ui.py`、`scripts/qa/verify_workbench.py`、`scripts/qa/verify_ai_chat.py`
- 用户提供的现状截图（作为反面参考）：当前量化总控台（TG 信号跟单）与设置（云端执行环境）两张界面截图。

## Product Principles

1. **状态一目了然，高危不可误触**：模拟盘与实盘环境、云端/TG 连通性、策略运行态与急停态必须在 1 秒内被扫视识别，破坏性操作与常规操作层次分明。
2. **高密度不等于拥挤**：量化数据表、追踪持仓与配置表单追求清晰的层次、对齐与扫描效率，消除多余边框套边框、重复标签和空洞死灰区域。
3. **原生桌面质感优先**：充分尊重 Windows 10/11 高 DPI 原生桌面操作习惯（可停靠工作区、清晰分隔、即时响应、精准聚焦与快捷键），拒绝粗糙默认控件拼凑感。
4. **全站统一视觉语法**：工作台、量化总控、复盘回测、设置与独立弹窗共享同一套设计令牌、卡片/表格/表单/徽章/按钮语言，不出现局部割裂。
5. **清晰克制的操作反馈**：空状态具有引导性，加载/连接/同步状态清晰明确，不堆砌无意义的装饰性特效或低对比度文字。

## Accessibility & Inclusion

- 面向长时间盯盘的桌面场景，保持高对比度文本可读性、清晰的键盘焦点环与表头/数字等宽对齐（`tnum`）。
- 涨跌与危险状态不仅依赖单一颜色，同时结合符号（`+`/`-`）、文案标签或图标区分。
