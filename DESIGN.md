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

黑描边、硬阴影和方块灯让界面在去掉颜色后仍可辨认。避免灰色 KPI 卡片、深色仪表盘和拟物翻牌。控件和断点沿用[全局样式](web/src/styles.scss)。

## Colors

黑色承载结构，高饱和色表达状态。黄灯表示等你处理，半黄表示待补充，粉灯表示需要人工，青灯表示 Agent 正在运行，白灯表示排队或关闭。用文字区分同色状态。

黑侧栏用黄块标记当前位置，键盘焦点在黑底上用黄色。危险操作和 P0 用深红，粉色留给人工确认。黄底长文用深琥珀色。保留青柠色给正面结果。

## Typography

标题、计数、编号、优先级和状态字使用展示黑体，正文使用系统字体，数字与代码使用等宽字体。自托管 Noto Sans SC Black 子集缺字时回退到苹方。随 Web 构建产物分发 [OFL 许可](web/public/licenses/LICENSE-NotoSansSC.txt)。

## Layout

宽屏并排显示主内容和辅助信息，窄屏优先保证主内容可读。手机项目页顶栏给项目名留足空间。设置分类按组换行，组内空间不足时再换行，避免横向滚动或截断标签。

## Elevation & Depth

阴影向右下方偏移。小控件、面板和登录卡依次加重。按钮悬停最多移动 1px，按下最多移动 3px，手机按下不位移，禁用态去掉阴影。

## Shapes

白卡用粗边，控件用稍细的边。板面行用黑线，文字列表用浅色分隔线。图标瓦片、状态灯和头像保持方形，避免圆形色块。

## Components

- 空态左对齐，依次给出小标题、说明和可执行的下一步。
- 手机端按钮的触达高度至少 44px。筛选器给成员名留整行，确保选项文字不被下拉箭头挡住。
- 动效遵循 `prefers-reduced-motion`。

## Do's and Don'ts

- 长文前景与背景的对比度至少为 4.5:1。
- 不用模糊阴影、发光、渐变背景或循环动画。
