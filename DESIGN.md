---
name: CoinPilot AI · 币航
description: Obsidian Chronograph desktop design system for CoinPilot AI PyQt6 quant trading workbench
colors:
  obsidian-canvas: "#0B0D11"
  satin-surface: "#12151C"
  graphite-raised: "#1A1F29"
  graphite-hover: "#232A38"
  cobalt-selected: "#1B3563"
  recessed-field: "#0D1016"
  hairline-border: "#232936"
  strong-border: "#353F52"
  platinum-ink: "#F3F5F8"
  silver-ink: "#C5CCD9"
  muted-slate: "#7F8A9E"
  cobalt-accent: "#3B82F6"
  accent-ink: "#FFFFFF"
  focus-blue: "#60A5FA"
  jade-positive: "#10B981"
  ruby-danger: "#EF4444"
  amber-warning: "#F59E0B"
  porcelain-canvas: "#F4F6F9"
  porcelain-surface: "#FFFFFF"
  porcelain-ink: "#0F172A"
typography:
  page-title:
    fontFamily: "'HarmonyOS Sans SC', 'Inter Variable', 'Microsoft YaHei UI'"
    fontSize: "20px"
    fontWeight: 600
    lineHeight: 1.25
  section-title:
    fontFamily: "'HarmonyOS Sans SC', 'Inter Variable', 'Microsoft YaHei UI'"
    fontSize: "14px"
    fontWeight: 600
    lineHeight: 1.35
  body:
    fontFamily: "'HarmonyOS Sans SC', 'Inter Variable', 'Microsoft YaHei UI'"
    fontSize: "13px"
    fontWeight: 400
    lineHeight: 1.45
  table-data:
    fontFamily: "'HarmonyOS Sans SC', 'Inter Variable', 'Microsoft YaHei UI'"
    fontSize: "13px"
    fontWeight: 400
    fontFeature: "tnum"
  table-header:
    fontFamily: "'HarmonyOS Sans SC', 'Inter Variable', 'Microsoft YaHei UI'"
    fontSize: "11.5px"
    fontWeight: 600
  badge:
    fontFamily: "'HarmonyOS Sans SC', 'Inter Variable', 'Microsoft YaHei UI'"
    fontSize: "11px"
    fontWeight: 600
rounded:
  control: "6px"
  card: "10px"
  pill: "10px"
spacing:
  xs: "4px"
  sm: "8px"
  md: "16px"
components:
  button-primary:
    backgroundColor: "{colors.cobalt-accent}"
    textColor: "{colors.accent-ink}"
    rounded: "{rounded.control}"
    padding: "6px 12px"
  button-default:
    backgroundColor: "{colors.graphite-raised}"
    textColor: "{colors.silver-ink}"
    rounded: "{rounded.control}"
    padding: "6px 12px"
  button-danger:
    backgroundColor: "{colors.ruby-danger}"
    textColor: "{colors.accent-ink}"
    rounded: "{rounded.control}"
    padding: "6px 12px"
  input-field:
    backgroundColor: "{colors.recessed-field}"
    textColor: "{colors.platinum-ink}"
    rounded: "{rounded.control}"
    padding: "6px 10px"
  surface-card:
    backgroundColor: "{colors.satin-surface}"
    textColor: "{colors.silver-ink}"
    rounded: "{rounded.card}"
    padding: "16px"
  status-badge:
    backgroundColor: "{colors.graphite-raised}"
    textColor: "{colors.platinum-ink}"
    rounded: "{rounded.pill}"
    padding: "2px 10px"
---

# Design System: CoinPilot AI · 币航

## Overview

**Creative North Star: "Obsidian Chronograph（曜石精密表盘）"**

CoinPilot AI 的桌面界面以高精度计时表盘为视觉北极星：摒弃传统加密货币终端发闷发灰的暗蓝泥浊感与层层叠叠的旧式 Qt 边框，以纯正曜石炭黑画布、清晰阶梯化的缎面石墨层级、1px 发丝线边界与宝石级语义状态胶囊，构建一套冷静、锐利、一眼辨识状态的现代 Windows 原生桌面控制台。

设计严格服务于高频操作（Operate Mode）：模拟盘（DEMO）与实盘（LIVE）、云端/OKX/TG 健康态、策略运行态与全局一键急停在 0.5 秒内即可被扫视识别；高危破坏性操作被明确隔离在独立危险区中，绝不与常规按钮混排。

**Key Characteristics:**
- 纯正曜石炭黑（`#0B0D11`）与缎面石墨（`#12151C` / `#1A1F29`）四级海拔分层，配合陶瓷白（`#F4F6F9` / `#FFFFFF`）浅色主题。
- 1px 发丝分隔线取代旧式 `QGroupBox` 缺口套框与厚重标签页边框。
- 语义状态胶囊（`DEMO` 琥珀、`LIVE` 警示红、`运行中/已连` 翠绿）贯穿标题栏、遥测条与卡片头部。
- 全表开启 `tnum` 等宽数字与 36px 呼吸行高，空数据区域提供带行动引导的现代空状态卡片。

## Colors

以冷峻中性的曜石黑/陶瓷白作为画布基底，将高饱和电光钴蓝严格留给主行动按钮、激活导航与焦点，将翠绿、琥珀、宝石红严格保留给真实运行与风险语义。

### Primary
- **Cobalt Accent** (`#3B82F6` 深色 / `#2563EB` 浅色): 主行动按钮（`#primary`）、标签页激活底线、复选/单选选中态及导航激活高亮。
- **Focus Blue** (`#60A5FA` 深色 / `#3B82F6` 浅色): 键盘焦点环、输入框聚焦边界与十字光标。

### Neutral (Dark · `okx_dark` / Light · `enterprise_light`)
- **Obsidian Canvas / Porcelain Canvas** (`#0B0D11` / `#F4F6F9`): 应用根背景、图表画布底色与分隔条底槽。
- **Satin Surface / Porcelain Surface** (`#12151C` / `#FFFFFF`): 卡片（`#surfaceCard`）、遥测条（`#telemetryBar`）、侧边栏、表格主体与停靠内容面。
- **Graphite Raised** (`#1A1F29` / `#F8FAFC`): 常规按钮默认面、表头（`QHeaderView`）、停靠标题栏与悬浮菜单。
- **Recessed Field** (`#0D1016` / `#FFFFFF`): 输入框、下拉框与数字步进器的内凹底槽。
- **Hairline Border / Strong Border** (`#232936` / `#353F52`，浅色 `#E2E8F0` / `#CBD5E1`): 1px 容器边框与悬停强化边界。
- **Platinum Ink / Silver Ink / Muted Slate** (`#F3F5F8` / `#C5CCD9` / `#7F8A9E`，浅色 `#0F172A` / `#334155` / `#64748B`): 主标题/激活态、正文/控件、辅助说明与表头文字。

### Semantic
- **Jade Positive** (`#10B981` / `#059669`): 运行中、启用、做多、盈利与健康连接状态。
- **Amber Warning** (`#F59E0B` / `#D97706`): 模拟盘（DEMO）环境标识、暂停与仅平仓降级态。
- **Ruby Danger** (`#EF4444` / `#DC2626`): 全局一键急停、急停并全平、实盘（LIVE）警示、做空与删除/清除密钥操作。

### Named Rules
- **The Danger Isolation Rule.** 宝石红（`#EF4444`）仅用于真实风险、实盘警示与破坏性操作；「一键急停」与「急停并全平」在量化总控台中必须收拢在独立的 `#dangerCluster` 容器内，与刷新、对账等常规操作视觉隔离。
- **The Clean Canvas Rule.** 禁止在背景或卡片层混入脏暗蓝雾气或高饱和装饰渐变；容器层次通过四级中性海拔色差与 1px 发丝线自然建立。

## Typography

**UI & Data Font:** `'HarmonyOS Sans SC', 'Inter Variable', 'Microsoft YaHei UI'`（由 `coinpilot_ai/ui/typography.py` 从应用内嵌资源加载 Regular/Medium/Bold 三字重，并启用 `PreferNoHinting` 保留圆润轮廓与 `tnum` 等宽数字）。

### Hierarchy
- **Page Title** (`20px`, DemiBold `600`, `#F3F5F8`): 设置页及独立页主标题（`QLabel#title`）。
- **Section Title** (`14px`, DemiBold `600`, `#F3F5F8`): 总控台及模块分区标题（`QLabel#sectionTitle`）。
- **Card Title** (`13px`, DemiBold `600`, `#F3F5F8`): 卡片与对话框分组标题（`QLabel#cardTitle`）。
- **Body & Controls** (`13px`, Regular `400` / Medium `500`, `#C5CCD9`): 表单标签、按钮、下拉框、导航项与正文。
- **Table Data** (`13px`, Regular `400`, `tnum` 等宽数字): 所有合约报价、张数、杠杆、均价与时间戳列。
- **Table Header & Subtitle** (`11.5px`–`12px`, Medium/DemiBold, `#7F8A9E`): 表格列头、表单说明与状态栏信息。
- **Status Badge** (`11px`, DemiBold `600`): 环境胶囊、健康遥测胶囊与计数标签。

## Layout

- **Shared Layout Metrics:** 由 `coinpilot_ai/ui/theme.py` 定义 `SPACING_XS = 4`、`SPACING_SM = 8`、`SPACING_MD = 16`，经 `PanelStyle(QProxyStyle)` 全局注入（普通页面/嵌入页默认边距 8px，独立 `QDialog` 边距 16px，布局间距 8px，分隔条/停靠缝 4px）。
- **Comfortable Form Measure:** 设置页与风控策略表单内容区统一限制最大宽度 `860px`–`880px`，避免在 1440px+ 宽屏上出现超长横贯输入框。
- **Table Density:** 全局表格行高 `TABLE_ROW_HEIGHT = 36` 逻辑像素，无竖向网格线，仅保留柔和水平行分隔线；空持仓区自动切换至引导型空状态卡片。
- **High-DPI & Fixed Chrome:** 保留 Qt 6 `PassThrough` 高 DPI 策略与逻辑像素度量；顶部无边框标题栏高 `50px`，停靠面板标题栏高 `32px`，桌面迷你悬浮窗保持 `28px`。

## Elevation & Depth

采用扁平海拔分层（Tonal Layering），不使用厚重投影或发光外晕：
- **Level 0 · Canvas** (`#0B0D11` / `#F4F6F9`): 应用底板与图表区。
- **Level 1 · Surface** (`#12151C` / `#FFFFFF`): 标题栏、侧边导航、卡片、遥测条与数据表格。
- **Level 2 · Raised** (`#1A1F29` / `#F8FAFC`): 常规按钮、表头、停靠标题栏与弹出菜单。
- **Level 3 · Interactive / Recessed** (`#232A38` 悬停、`#1B3563` 选中、`#0D1016` 输入槽)。

## Shapes

- **Control Radius (`6px`):** 按钮、输入框、下拉框、导航分段项与菜单项。
- **Card & Container Radius (`10px`):** 卡片容器（`#surfaceCard`）、遥测条（`#telemetryBar`）、表格外框、设置侧栏、AI 对话气泡与空状态卡片。
- **Pill Radius (`10px`, 固定紧凑高 `22`–`26px`):** 语义状态胶囊（`#statusBadge`）。
- **No Side Accent Bars:** 圆角框内禁止使用单侧竖条装饰，选中态统一采用完整细边框 + 柔和语义底色 tint。

## Components

- **Primary Button (`QPushButton#primary`):** 电光钴蓝实底 + 纯白加粗字与白色图标，每组操作栏至多保留 1 个主行动按钮。
- **Default Button (`QPushButton`):** 石墨抬升底 + 1px 发丝边，悬停提亮至 `surface_hover` 与 `border_strong`。
- **Danger Buttons (`variant="danger"` / `variant="danger-outline"`):** 实心宝石红用于「急停并全平」及已激活急停态；红框微红底用于未激活急停、删除频道/策略及清除密钥。
- **Surface Card (`surface_card()` / `QFrame#surfaceCard`):** 10px 圆角卡片，内含标题/副标题/可选右侧状态胶囊 + 1px 水平发丝分隔线 + 内容区，全面替代传统 `QGroupBox` 缺口框。
- **Telemetry Bar (`QFrame#telemetryBar`):** 量化总控台标志性顶部条，左置「标题 + DEMO/LIVE 胶囊 + 环境切换 + 云端/OKX/TG 健康胶囊」，右置「常规同步 + 独立红色危险区」。
- **Frameless Segmented Titlebar (`WorkbenchTitleBar`):** 左侧品牌与分段胶囊导航组（无残留焦点框），中部紧凑环境胶囊，右侧急停按钮与 Windows 原生窗口控制按钮。
- **Settings Navigation Rail (`#settingsSidebar` / `#settingsNavigation`):** 204px 宽，7 个分类各配专属 Lucide 图标，选中项采用柔和钴蓝微底与纯白加粗文案。

## Do's and Don'ts

### Do:
- **Do** 优先复用 `coinpilot_ai/ui/common.py` 中的 `surface_card()`、`status_badge()`、`set_badge_tone()`、`divider()`、`empty_state()` 与 `button(..., variant=...)`。
- **Do** 在 `coinpilot_ai/ui/theme.py` 中集中维护全部主题颜色令牌与 QSS，所有新增页面保持对 `okx_dark` 和 `enterprise_light` 双主题自动适配。
- **Do** 为所有表格及数值区域保留 `tnum` 等宽数字，并通过 `QTableWidgetItem.setForeground()` 为关键环境/状态列提供语义着色。
- **Do** 在表单密集页限制舒适最大宽度（`860px`–`880px`），并在空提示条时自动收起以免留下空白行。

### Don't:
- **Don't** 在页面中硬编码十六进制色值或重复拼写内联 `setStyleSheet()`，也不要在 `QTableWidget::item` 中写死 `color` 覆盖单元格语义着色。
- **Don't** 使用老式 `QGroupBox` 缺口边框或层层嵌套带边框的 `QTabWidget::pane`。
- **Don't** 将「一键急停 / 急停并全平 / 删除 / 清除密钥」与普通按钮用同一种视觉权重混排。
- **Don't** 在圆角卡片或列表项左侧添加单侧竖条装饰。
