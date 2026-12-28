---
name: BugPilot
description: 自托管多项目 Bug 管理：提报 · Agent 修复 · 复测
colors:
  paper: "#FFF8E7"
  card: "#FFFFFF"
  ink: "#111111"
  ink-soft: "#3D3D3D"
  dim: "#6B6B6B"
  hairline: "#E5DFD2"
  rail: "#111111"
  rail-ink: "#FFF8E7"
  rail-dim: "#A8A29A"
  lamp-yellow: "#FFD60A"
  paper-yellow: "#FFF3C4"
  lamp-orange: "#FF9F1C"
  lamp-pink: "#FF5D8F"
  lamp-cyan: "#4CC9F0"
  blue-soft: "#E1F0FA"
  ok-lime: "#C6F432"
  danger-red: "#C42B33"
  danger-hover: "#A8232B"
  amber-ink: "#8A5400"
  blue-ink: "#1D5F8A"
typography:
  display:
    fontFamily: "'Noto Sans SC Black', 'PingFang SC', 'Microsoft YaHei', sans-serif"
    fontSize: "30px"
    fontWeight: 800
    lineHeight: 1.25
    letterSpacing: "-0.01em"
  headline:
    fontFamily: "'Noto Sans SC Black', 'PingFang SC', 'Microsoft YaHei', sans-serif"
    fontSize: "20px"
    fontWeight: 800
    lineHeight: 1.3
  body:
    fontFamily: "'PingFang SC', 'Hiragino Sans GB', 'Microsoft YaHei UI', 'Noto Sans SC', sans-serif"
    fontSize: "15px"
    fontWeight: 400
    lineHeight: 1.6
  label:
    fontFamily: "'PingFang SC', 'Hiragino Sans GB', 'Microsoft YaHei UI', sans-serif"
    fontSize: "11px"
    fontWeight: 700
    letterSpacing: "0.08em"
  label-mono:
    fontFamily: "'SF Mono', Menlo, Consolas, 'Liberation Mono', monospace"
    fontSize: "13px"
rounded:
  sm: "4px"
  md: "6px"
spacing:
  xs: "4px"
  sm: "8px"
  md: "12px"
  lg: "16px"
  xl: "24px"
  xxl: "32px"
components:
  button-primary:
    backgroundColor: "{colors.ink}"
    textColor: "{colors.rail-ink}"
    rounded: "{rounded.sm}"
    padding: "0 14px"
    height: "36px"
  button-secondary:
    backgroundColor: "{colors.card}"
    textColor: "{colors.ink}"
    rounded: "{rounded.sm}"
    padding: "0 14px"
    height: "36px"
  button-danger:
    backgroundColor: "{colors.danger-red}"
    textColor: "#FFFFFF"
    rounded: "{rounded.sm}"
    padding: "0 14px"
    height: "36px"
  input:
    backgroundColor: "{colors.card}"
    textColor: "{colors.ink}"
    rounded: "{rounded.sm}"
    height: "40px"
  panel:
    backgroundColor: "{colors.card}"
    textColor: "{colors.ink}"
    rounded: "{rounded.md}"
  nav-active:
    backgroundColor: "{colors.lamp-yellow}"
    textColor: "{colors.ink}"
---

# Design System: BugPilot（新粗野主义）

## Overview
**Creative North Star: "贴在米白纸面上的一组白卡"**
界面是一组贴在米白纸面（#FFF8E7）上的白卡：3px 全黑描边、零模糊硬阴影、高饱和状态色块，展示文字全部用超重黑体。它拒绝「灰色后台加 KPI 卡片」，拒绝深色仪表盘，也拒绝拟物翻牌风格；去掉颜色后仍要认得出——黑描边硬阴影的白卡加彩色方块灯。

**Key Characteristics:**
- 白卡 + 3px 黑描边 + 3/5/7px 硬阴影；黑侧栏用黄块标当前页
- 方块灯语：黄=等你处理、半黄=待补充、粉=需要人工、青=Agent 在跑、白描边=排队/关闭
- 展示字为自托管 Noto Sans SC Black 子集（OFL，仅 647 字符，许可 `web/public/licenses/LICENSE-NotoSansSC.txt` 随 Web 构建产物分发）
- 状态变化时行闪黄 900ms，状态字逐字「盖章」落下（220ms/字、字间 70ms）
- 动效只表达状态变化，遵循 prefers-reduced-motion，不用发光与循环动画

## Colors
高饱和信号色压在近白的纸面上，黑是唯一的结构色。
### Primary
- **Ink Black** (#111111): 全部文字、描边、硬阴影、侧栏、主按钮底。
- **Lamp Yellow** (#FFD60A): 「等你处理」——待复测、已修改的灯与强调块、当前页块、图标瓦片、邀请码块、选中文本。
### Secondary
- **Lamp Orange** (#FF9F1C): P1 高优先级小牌底色（黑字，高对比）。
- **Lamp Pink** (#FF5D8F): 「需要人工」——待人工确认与运行中断的灯。
- **Lamp Cyan** (#4CC9F0): 「Agent 在跑」——修复中的灯、登录页「修复」步骤灯。
- **Ok Lime** (#C6F432): 保留的正面结果色（badge-positive 底）。
### Neutral
- **Paper** (#FFF8E7): 页面底色，主按钮文字色。
- **Card** (#FFFFFF): 所有白卡、控件、徽章底。
- **Paper Yellow** (#FFF3C4): 输入悬停、提示条底。
- **Hairline** (#E5DFD2): 卡内列表软分隔线、禁用按钮底。
- **Dim** (#6B6B6B) / **Ink Soft** (#3D3D3D): 辅助文字。
- **Danger Red** (#C42B33): 危险按钮底与 P0 紧急优先级小牌底（白字，对比 5.6:1）、错误文字、人工语义文字；悬停 #A8232B。
- **Blue Soft** (#E1F0FA): P2 普通优先级小牌底色（黑字）。
- **Amber Ink** (#8A5400): 黄底上的长文与已修改/待复测计数；**Blue Ink** (#1D5F8A): 保留的链接类文字色。
- **Rail Dim** (#A8A29A): 黑侧栏上的辅助文字。

## Typography
**Display / Headline:** Noto Sans SC Black（自托管子集，OFL 许可），缺失字符回退苹方——只用于标题、计数、编号、优先级、状态字等展示声部；正文一律不用。
**Body:** 系统苹方栈，15px/1.6；数字与代码用 SF Mono 栈，tabular-nums。
### Hierarchy
- **Display** (800, 30px/1.25, -0.01em): 页面 h1；手机 26px。
- **Headline** (800, 20px/1.3): 面板 h2；h3 700 16px。
- **Body** (400, 15px/1.6): 正文与控件；标签 700。
- **Label** (700, 11px, 0.08em): 表头、眉标（section-caption）。
- **Count** (800, 22–40px): 流转计数、面包屑数字牌、404（clamp(96px, 12vw, 132px)）。

## Layout
- 外壳 grid：236px 黑侧栏 + minmax(0,1fr) 主区；≤1050px 侧栏 200px；≤720px 侧栏收成固定抽屉（min(84vw,320px)）+ 半透明黑 scrim。
- 顶栏 sticky 56px，米白底 3px 黑下边；页面 padding 24px + clamp(18px,3.3vw,48px)，底部 64px。
- 内容列：工作台 minmax(0,1fr)+minmax(240px,300px)；详情 minmax(0,1fr)+minmax(285px,0.59fr)；≤1060px 单列。
- 间距节奏 4/8/12/16/24/32；卡内 20px（inset）。

## Elevation & Depth
阴影全部零模糊、纯黑、右下偏移，只有大小之分。
### Shadow Vocabulary
- **sh-s** (3px 3px 0 #111): 按钮、小徽章、图标瓦片、提示条、截图卡。
- **sh-m** (5px 5px 0 #111): 白卡面板、toast。
- **sh-l** (7px 7px 0 #111): 登录卡、需要更重的浮起。
- **2px 2px 0 #111**: 徽章、流转块、按钮悬停时（位移 1px 后）。
无模糊阴影之外不存在高斯投影或渐变遮罩；悬停 = translate(1px,1px) + 阴影缩到 2px，按下 = translate(3px,3px) + 阴影归零（手机上按下不位移）。

## Shapes
- 圆角只有两档：4px（按钮、输入、灯、头像）与 6px（白卡、提示条、详情卡）；徽章/优先级/灯用 2–3px 小圆角。
- 描边即形状：卡 3px、控件与徽章 2px、卡内列表分隔线 1.5px（板面行用 #111 硬线，文字列表用 #E5DFD2 软线）。
- 图标瓦片、状态灯、头像都是方块（border-radius ≤4px），全站没有圆形色块。

## Components
**Buttons** — 2px 黑边白底硬阴影；主按钮黑底米白字；危险按钮深红底白字；禁用实底浅灰无阴影不位移；最小 44px 触达高度只在手机断点出现。
**Inputs** — 2px 黑边白底 4px 圆角，悬停转纸黄；aria-invalid 转深红边；select 自带黑描边箭头；checkbox/radio 用 accent-color #111。问题列表筛选下拉栏在 ≤620px 手机端为 2 列（状态 + 优先级）且「成员」占满第二行（`grid-column: 1 / -1`），收紧下拉框左右内边距并维持 14px 字号，避免文字被箭头截断。
**Badges（状态灯）** — 白底 2px 黑边 2px 硬阴影小牌，左侧 10px 方块灯按状态填色：pending 白、fixing 青、modified/retest 黄、more 半黄、manual/negative 粉、closed 白；文字保持黑。
**Priority chip** — 黑体 P0–P3 小牌（2px 黑边）：P0 深红底白字（#C42B33）、P1 亮橙底黑字（#FF9F1C）、P2 浅蓝底黑字（#E1F0FA）、P3 暖灰底柔黑字（#E5DFD2 / #3D3D3D）。
**Panels** — 3px 黑边白卡 6px 圆角 5px 硬阴影，panel-head 下边 2px 黑线；空态左对齐（黑体小标题 + 说明 + 按钮）。
**Navigation** — 黑侧栏白字，悬停转黄字；当前页黄底黑字加粗；键盘焦点环在黑底上转黄。
**Tabs** — 3px 黑底边的页签条，当前页黄底黑字带边框，圆角只在顶部。
**设置中心导航** — `/settings` 左侧 196px 分类列，分「个人」「管理员」两组；当前分类黄底黑字加 2px 黑边，悬停纸黄底，内容列最宽 880px。≤720px 分类按组换行：每组眉标与分类同行，整组放不下才换到下一行，组内放不下再换行，不滚动、不截断标签。
**扫描倒计时** — 位于工作台与项目内各页的顶栏标语左侧，白底标签和黑底数字共用 2px 黑框；数字用分格琥珀字，不播放翻牌动画。手机端只在工作台显示，沿用「下次扫描」短标签，项目内各页的顶栏留给项目名。
**Stamp motion** — 状态徽章文字逐字以 steps(2) 从 -10px 落下（220ms，字间 70ms），同刻所在行/头部闪黄 900ms。

## Do's and Don'ts
### Do:
- Do 用 #111 做所有描边与阴影，白卡一律 3px 边 + 5px 影。
- Do 用方块灯颜色表达状态语义（黄=等你处理、粉=人工、青=运行、白=排队/关闭）。
- Do 让展示性文字走 'Noto Sans SC Black'，正文走系统苹方栈。
- Do 状态变化时闪黄 900ms + 盖章逐字落下，动效只服务状态变化。
### Don't:
- Don't 使用模糊阴影、发光、渐变背景或循环动画。
- Don't 在正文里使用展示黑体；不让状态色承担 4.5:1 以下的长文对比。
- Don't 把侧栏或危险按钮做成粉色系（粉色仅用于人工确认状态灯，危险按钮与 P0 固定深红 #C42B33）。
- Don't 让按钮悬停位移超过 1px、按下位移超过 3px，或忘记禁用态去阴影。
