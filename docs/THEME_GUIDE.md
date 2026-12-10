# ZJU 学习规划看板 · 外部 CSS 主题编写指南

看板采用 **「1 个配色主题 × 1 个排版风格」** 分离架构，内置与外部主题完全平级单选、自由组合。

所有自定义主题均为 **纯 CSS 文件**，禁止执行脚本或替换 HTML 结构，因此版本升级不会破坏既有主题，也不会影响学习数据。

---

## 目录与识别规则

在你的工作目录 `data/themes/` 下有两个子目录：

- `data/themes/colors/*.css` —— 外部 **配色主题**
- `data/themes/layouts/*.css` —— 外部 **排版风格**

使用方式（二选一）：

1. **直接放进文件夹**：把写好的 `.css` 放进上述对应目录，打开看板左侧「外观主题」弹窗会自动刷新识别，无需重启程序。
2. **弹窗内导入**：点开「外观主题」，点击「导入配色 .css」或「导入排版 .css」选择文件，系统会自动校验并保存到对应目录。

---

## 文件头部元信息注释

建议在 `.css` 文件前 50 行以注释声明以下元信息（均可选，未填时自动使用文件名）：

```css
/* @name 雨后茶室 */
/* @base light */
/* @desc 淡茶绿与暖米纸底色，适合长时间阅读错题 */
/* @author 你的名字 */
/* @swatches #f5f6f1 #e8ece2 #3a6b58 #8c6a43 */
```

- `@name`：展示在主题卡片上的中文/英文名称（建议不超过 12 字）。
- `@base`：仅对配色生效，填 `light`（默认）或 `dark`，决定滚动条与基础暗亮适配及外观弹窗底层跟随。
- `@desc`：一句话简介（最多 100 字）。
- `@author`：作者署名（最多 40 字）。
- `@swatches`：最多 4 个 `#RGB` 或 `#RRGGBB` 十六进制色值，用于生成主题卡小色块预览。

---

## 配色主题 CSS 变量清单

编写配色主题时，把变量写在 `:root { ... }` 中，并同步声明 `color-scheme: light;` 或 `color-scheme: dark;`。推荐保持低饱和、层次克制与高文字可读性。

| 变量名 | 用途 |
| --- | --- |
| `--bg` | 页面主画布背景 |
| `--surface` | 卡片、弹窗、任务板等主面板背景 |
| `--surface-2` | 次级表面（筛选胶囊底、表格表头、悬停辅助底） |
| `--surface-hover` | 列表项或按钮悬停背景 |
| `--sidebar` | 左侧导航栏背景（建议与 `--bg` 同色系轻微明暗区分） |
| `--text` | 主标题与正文文字 |
| `--text-2` | 次要说明文字、按钮默认文字 |
| `--text-3` | 辅助信息、弱化标签文字 |
| `--placeholder` | 输入框占位提示文字 |
| `--control-border` | 输入框、下拉框、按钮外边框 |
| `--control-border-hover` | 表单控件悬停边框 |
| `--border` | 卡片与区块分隔线 |
| `--border-soft` | 任务行与模块内部细分隔线 |
| `--accent` | 全局主强调色（激活导航条、主按钮、首张专注卡顶线） |
| `--accent-fg` | 主按钮 `--accent` 背景上的文字颜色 |
| `--accent-soft` | 极浅主强调底色（推荐 10%~16% 透明） |
| `--calc` / `--calc-soft` | 第一类学科/高亮标记色及其浅底色 |
| `--python` / `--python-soft` | 第二类学科/完成进度标记色及其浅底色 |
| `--warn` / `--warn-soft` | 「重要」标签与提醒状态色及其浅底色 |
| `--ok` / `--ok-soft` | 正确、已完成、达标状态色及其浅底色 |
| `--danger` / `--danger-soft` | 「紧急」标签、到期错题、错步提示色及其浅底色 |
| `--radius` / `--radius-sm` | 大卡片圆角 / 小控件圆角（可选） |
| `--font` / `--mono` | 正文字体栈 / 等宽数字与代码字体栈（可选） |

### 配色主题示例 (`data/themes/colors/bamboo-tea.css`)

```css
/* @name 竹影茶青 */
/* @base light */
/* @desc 柔和青茶灰底配松石青主色，轻量淡雅 */
/* @author ZJU Study Planner */
/* @swatches #f5f7f3 #e9eee5 #32645a #7f6246 */

:root {
  color-scheme: light;
  --bg: #f5f7f3;
  --surface: #fcfdf9;
  --surface-2: #edf2e9;
  --surface-hover: #e3eadf;
  --sidebar: #e9eee5;
  --text: #1f2a24;
  --text-2: #4b5a52;
  --text-3: #6c7c73;
  --placeholder: #8a9990;
  --control-border: #ccd6c8;
  --control-border-hover: #9eb09b;
  --border: #dce4d8;
  --border-soft: #eaece4;
  --accent: #32645a;
  --accent-fg: #f8fbf9;
  --accent-soft: rgba(50, 100, 90, 0.12);
  --calc: #32645a;
  --calc-soft: rgba(50, 100, 90, 0.11);
  --python: #546e7a;
  --python-soft: rgba(84, 110, 122, 0.11);
  --warn: #8c6a3e;
  --warn-soft: rgba(140, 106, 62, 0.12);
  --ok: #386e56;
  --ok-soft: rgba(56, 110, 86, 0.12);
  --danger: #a54f4b;
  --danger-soft: rgba(165, 79, 75, 0.12);
}
```

---

## 排版风格常用选择器清单

编写排版风格时，请优先使用 `var(--surface)`、`var(--border)`、`var(--text)` 等 CSS 变量，不要写死明暗色，以便与所有配色自由搭配。

常用结构选择器：

- 整体骨架：`.sidebar`、`.main`、`.top-row`、`.top-title h1`、`.top-meta`
- 周计划主页：`.today-grid`、`.today-card`、`.today-card-main`、`.today-card-actions`、`.week-surface`、`.canvas-head`、`.quick-task`
- 任务列表：`.row-list`、`.task-row`、`.row-title`、`.row-sub`、`.row-actions`
- 通用容器与表格：`.tile`、`.surface`、`.clean-table`、`.btn`、`.btn-primary`
- 各页面根节点：`#tab-weekly`、`#tab-exam`、`#tab-snap`、`#tab-curves`、`#tab-gpa`

注意事项：

- 不要修改 `#appearanceDialog` 的可见性、背景、文字或 `z-index`，以免主题写坏后无法切回默认。
- 不要用 `display: none` 隐藏 `[role="status"]` 或核心提交/保存按钮。

### 排版风格示例 (`data/themes/layouts/journal-serif.css`)

```css
/* @name 书卷衬线手账 */
/* @desc 标题使用温和衬线字体，增大阅读留白与细线分隔 */
/* @author ZJU Study Planner */

.main {
  max-width: 1000px;
  padding: 34px 44px 52px;
}

.top-title h1,
.today-card h2,
.tile-head h2 {
  font-family: "Songti SC", "SimSun", "Noto Serif SC", Georgia, serif;
}

.today-card,
.week-surface,
.tile {
  border-radius: 6px;
  box-shadow: none;
}

.task-row {
  padding: 12px 8px;
}
```

---

## 安全限制与急救复位

- **安全限制**：单文件体积上限 `128 KB`；仅允许 UTF-8 纯 CSS，后端与浏览器均拒绝 `<script>`、`</style>`、`javascript:`、`expression()` 及远程 `@import`。
- **备份保护**：`data/themes/` 在本地升级与「清理缓存」中永久保留；导出「ZIP 完整备份」会自动打包所有自定义主题（轻量的 JSON 备份不包含 CSS 文本，恢复 JSON 备份时也会保留你本机现有的主题文件）。
- **急救复位**：如果外部 CSS 导致字体、背景或布局错乱，在「外观主题」弹窗顶部点「恢复默认」，或在浏览器直接打开 `http://127.0.0.1:8765/?theme=default` 即可一键重置回默认外观。
