# Web 计算器

纯前端实现的基础计算器（ZYLAB-11，ZYLAB-12 增强），无依赖、无构建，直接打开 `index.html` 即可使用。

## 功能

- 四则运算（加、减、乘、除）
- 小数、正负号（±）、百分比（%）
- 清屏（AC）与退格（DEL）
- **计算历史**：面板保留最近 20 条，点击条目回填结果；localStorage 持久化，刷新不丢
- **内存键**：M+ / M− / MR / MC，内存值持久化；内存非零时显示区显示 `M` 指示
- **千分位显示**：整数部分千分位分组（`1234567` → `1,234,567`），仅在显示层格式化，不影响输入逻辑
- **撤销**：`Ctrl+Z`（Mac 为 `Cmd+Z`）或历史面板「撤销」按钮，基于状态快照栈（深度 50）
- **无障碍**：结果区 `aria-live="polite"`，内存/撤销/回填操作通过读屏专用区域播报，按钮均带 aria-label
- 键盘输入：`0-9 . + - * /`、`Enter`（=）、`Backspace`（DEL）、`Esc`（AC）、`%`、`Ctrl/Cmd+Z`（撤销）
- 除零等非法输入显示 `Error`，按 AC 或数字键恢复；错误态下 M+/M−/MR 无效、MC 有效、撤销可恢复到出错前
- `toPrecision(12)` 消除浮点显示误差（如 `0.1 + 0.2 = 0.3`）
- 响应式深色 UI，移动端可用

## 使用

```bash
# 直接用浏览器打开
open index.html

# 或起一个静态服务
python3 -m http.server -d . 8000
# 访问 http://localhost:8000
```

## 实现说明

- `calculator.js`：显式状态机（`firstOperand / operator / currentInput / waitingOperand`），
  屏幕按键与键盘共用同一 `handleAction` 入口；不使用 `eval`。
- ZYLAB-12 增强未改动两操作数状态机模型：历史/内存/撤销均为旁路状态；
  千分位仅存在于 `formatForDisplay` 渲染层，`currentInput` 始终保持纯数字字符串。
- localStorage 读写均 try/catch 包裹：`file://` 受限或无痕模式下自动降级为不持久化。
- 撤销快照在 `handleAction` 入口入栈，操作后状态无变化则弹出，避免空撤销；
  撤销本身与内存记账（M+/M−/MC）不进栈。
- `style.css`：CSS Grid 四列按键布局 + `clamp()` 自适应字号，触控目标 ≥ 44px。
- 连按运算符做替换；`=` 后按数字开新算式、按运算符以结果延续。
