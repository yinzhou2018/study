# Web 计算器

纯前端实现的基础计算器（ZYLAB-11），无依赖、无构建，直接打开 `index.html` 即可使用。

## 功能

- 四则运算（加、减、乘、除）
- 小数、正负号（±）、百分比（%）
- 清屏（AC）与退格（DEL）
- 键盘输入：`0-9 . + - * /`、`Enter`（=）、`Backspace`（DEL）、`Esc`（AC）、`%`
- 除零等非法输入显示 `Error`，按 AC 或数字键恢复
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
- `style.css`：CSS Grid 四列按键布局 + `clamp()` 自适应字号，触控目标 ≥ 44px。
- 连按运算符做替换；`=` 后按数字开新算式、按运算符以结果延续。
