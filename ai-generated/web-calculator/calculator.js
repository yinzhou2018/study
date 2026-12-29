/**
 * Web 计算器 —— 显式状态机实现，无依赖。
 *（ZYLAB-12 增强：计算历史 / 内存键 / 千分位显示 / 撤销 / 无障碍）
 *
 * 状态说明：
 * - currentInput   当前正在输入的操作数（字符串，纯数字，逗号仅在显示层添加）
 * - firstOperand   已输入的第一个操作数（number）
 * - operator       待执行的运算符（'+' | '−' | '×' | '÷' | null）
 * - waitingOperand true 表示刚输入过运算符，下一个数字开始新操作数
 * - justEvaluated  true 表示刚按过 = ，用于决定后续按键延续还是重开算式
 * - error          出错状态（除零等），锁定输入直到 AC 或数字键
 *
 * 增强状态：
 * - memory / memoryActive  计算器内存（localStorage 持久化）
 * - history                计算历史 [{expr, result}]（localStorage 持久化）
 * - undoStack              状态快照栈，供撤销（Ctrl+Z / 界面按钮）
 */

const displayEl = document.getElementById('display');
const expressionEl = document.getElementById('expression');
const memoryFlagEl = document.getElementById('memory-flag');
const historyListEl = document.getElementById('history-list');
const historyEmptyEl = document.getElementById('history-empty');
const undoBtnEl = document.getElementById('undo-btn');
const clearHistoryBtnEl = document.getElementById('clear-history-btn');
const liveRegionEl = document.getElementById('live-region');

const STORAGE_KEYS = { history: 'web-calc-history', memory: 'web-calc-memory' };
const HISTORY_LIMIT = 20; // 保留最近 20 条历史
const UNDO_LIMIT = 50;    // 撤销栈深度

/** 运算符实现；÷0 / NaN / Infinity 统一由 evaluate 归入错误。 */
const OPERATIONS = {
  '+': (a, b) => a + b,
  '−': (a, b) => a - b,
  '×': (a, b) => a * b,
  '÷': (a, b) => (b === 0 ? NaN : a / b),
};

let currentInput = '0';
let firstOperand = null;
let operator = null;
let waitingOperand = false;
let justEvaluated = false;
let error = false;

let memory = 0;
let memoryActive = false;
let history = [];
let undoStack = [];

// ---------- localStorage（file:// 下个别浏览器可能禁用，全部降级为不持久化） ----------

function storageGet(key) {
  try {
    return window.localStorage.getItem(key);
  } catch (e) {
    return null;
  }
}

function storageSet(key, value) {
  try {
    window.localStorage.setItem(key, value);
  } catch (e) {
    /* 忽略：无痕模式 / file:// 受限时不持久化 */
  }
}

function loadPersisted() {
  try {
    const raw = storageGet(STORAGE_KEYS.history);
    const parsed = raw ? JSON.parse(raw) : [];
    if (Array.isArray(parsed)) {
      history = parsed
        .filter((e) => e && typeof e.expr === 'string' && typeof e.result === 'number')
        .slice(0, HISTORY_LIMIT);
    }
  } catch (e) {
    history = [];
  }
  try {
    const raw = storageGet(STORAGE_KEYS.memory);
    if (raw) {
      const m = JSON.parse(raw);
      if (m && typeof m.value === 'number' && Number.isFinite(m.value)) {
        memory = m.value;
        memoryActive = Boolean(m.active);
      }
    }
  } catch (e) {
    /* 保持默认 */
  }
}

function persistHistory() {
  storageSet(STORAGE_KEYS.history, JSON.stringify(history));
}

function persistMemory() {
  storageSet(STORAGE_KEYS.memory, JSON.stringify({ value: memory, active: memoryActive }));
}

// ---------- 显示格式化 ----------

/** 消除浮点误差，如 0.1+0.2 → 0.3；大数保留指数记法。 */
function normalize(num) {
  if (!Number.isFinite(num)) return NaN;
  return parseFloat(num.toPrecision(12));
}

/** 千分位分组：仅整数部分加逗号，负号 / 小数 / 指数记法均正确处理。纯显示层，不改输入数据。 */
function formatThousands(str) {
  if (/[eE]/.test(str)) return str; // 指数记法不做千分位
  const parts = str.split('.');
  let int = parts[0];
  const neg = int.startsWith('-');
  if (neg) int = int.slice(1);
  int = int.replace(/\B(?=(\d{3})+(?!\d))/g, ',');
  return (neg ? '-' : '') + int + (parts.length > 1 ? '.' + parts[1] : '');
}

/** 显示格式化：去掉多余的小数点/尾零，控制超长数字，再叠加千分位。 */
function formatForDisplay(str) {
  if (str === 'Error') return str;
  let s = str;
  if (s.length > 14 && !s.includes('e')) {
    const num = Number(s);
    if (Number.isFinite(num)) s = num.toExponential(6);
  }
  return formatThousands(s);
}

// ---------- 无障碍播报 ----------

/** 对读屏播报非结果类状态变化（内存操作、撤销、回填）。结果本身由 display 的 aria-live 播报。 */
function announce(message) {
  liveRegionEl.textContent = '';
  requestAnimationFrame(() => {
    liveRegionEl.textContent = message;
  });
}

// ---------- 撤销（状态快照栈） ----------

function snapshot() {
  return JSON.stringify([
    currentInput,
    firstOperand,
    operator,
    waitingOperand,
    justEvaluated,
    error,
  ]);
}

function restoreSnapshot(json) {
  const s = JSON.parse(json);
  currentInput = s[0];
  firstOperand = s[1];
  operator = s[2];
  waitingOperand = s[3];
  justEvaluated = s[4];
  error = s[5];
}

function undo() {
  if (!undoStack.length) return;
  restoreSnapshot(undoStack.pop());
  announce('已撤销上一步');
  render();
}

// ---------- 渲染 ----------

function render() {
  const text = formatForDisplay(currentInput);
  displayEl.textContent = text;
  displayEl.classList.toggle('is-error', error);

  if (error) {
    expressionEl.textContent = '';
  } else if (operator !== null && firstOperand !== null) {
    expressionEl.textContent = `${formatThousands(String(firstOperand))} ${operator}`;
  } else {
    expressionEl.textContent = '';
  }

  memoryFlagEl.classList.toggle('is-visible', memoryActive);
  undoBtnEl.disabled = undoStack.length === 0;
  memoryRecallEnabled();
}

function memoryRecallEnabled() {
  const mrBtn = document.querySelector('[data-action="memory-recall"]');
  if (mrBtn) mrBtn.disabled = !memoryActive;
}

// ---------- 计算历史 ----------

function pushHistory(expr, result) {
  history.unshift({ expr, result });
  if (history.length > HISTORY_LIMIT) history.length = HISTORY_LIMIT;
  persistHistory();
  renderHistory();
}

function renderHistory() {
  historyListEl.textContent = '';
  historyEmptyEl.hidden = history.length > 0;
  historyListEl.hidden = history.length === 0;
  clearHistoryBtnEl.disabled = history.length === 0;

  history.forEach((entry, index) => {
    const li = document.createElement('li');
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'history-item';
    btn.dataset.index = String(index);
    const resultText = formatThousands(String(entry.result));
    btn.setAttribute('aria-label', `回填：${entry.expr} = ${resultText}`);

    const exprSpan = document.createElement('span');
    exprSpan.className = 'history-expr';
    exprSpan.textContent = entry.expr;
    const resultSpan = document.createElement('span');
    resultSpan.className = 'history-result';
    resultSpan.textContent = `= ${resultText}`;

    btn.append(exprSpan, resultSpan);
    li.appendChild(btn);
    historyListEl.appendChild(li);
  });
}

/** 点击历史条目：把该结果回填为当前输入（等同于手动输入这串数字）。 */
function recallHistory(index) {
  const entry = history[Number(index)];
  if (!entry) return;
  if (error) reset();
  currentInput = String(entry.result);
  waitingOperand = false;
  justEvaluated = false;
  error = false;
  announce(`已回填 ${formatForDisplay(currentInput)}`);
  render();
}

function clearHistory() {
  history = [];
  persistHistory();
  renderHistory();
  announce('历史已清空');
}

// ---------- 内存键 ----------

function memoryAdd() {
  if (error) return; // 错误态下当前值无效
  memory = normalize(memory + Number(currentInput));
  if (Number.isNaN(memory)) return;
  memoryActive = true;
  persistMemory();
  announce(`已把 ${formatForDisplay(currentInput)} 加入内存`);
  render();
}

function memorySubtract() {
  if (error) return;
  memory = normalize(memory - Number(currentInput));
  if (Number.isNaN(memory)) return;
  memoryActive = true;
  persistMemory();
  announce(`已从内存减去 ${formatForDisplay(currentInput)}`);
  render();
}

function memoryRecall() {
  if (error || !memoryActive) return;
  currentInput = String(memory);
  waitingOperand = false;
  justEvaluated = false;
  announce(`已读取内存 ${formatForDisplay(currentInput)}`);
  render();
}

function memoryClear() {
  memory = 0;
  memoryActive = false;
  persistMemory();
  announce('内存已清空');
  render();
}

// ---------- 核心状态机
function inputDigit(digit) {
  if (error) {
    reset();
  }
  if (waitingOperand || justEvaluated) {
    // 新操作数开始；= 之后 firstOperand/operator 已在 handleEquals 清空
    currentInput = digit;
    waitingOperand = false;
    justEvaluated = false;
    render();
    return;
  }
  // 防止超长输入（含符号与小数点，最多 14 个有效字符）
  if (currentInput.replace('-', '').replace('.', '').length >= 12) return;
  currentInput = currentInput === '0' ? digit : currentInput + digit;
  render();
}

function inputDecimal() {
  if (error) {
    reset();
    currentInput = '0.';
    render();
    return;
  }
  if (waitingOperand || justEvaluated) {
    currentInput = '0.';
    waitingOperand = false;
    justEvaluated = false;
    render();
    return;
  }
  if (!currentInput.includes('.')) {
    currentInput += '.';
  }
  render();
}

function setOperator(op) {
  if (error) return; // 错误状态下运算符无效，须先 AC 或数字
  const current = Number(currentInput);

  if (operator !== null && waitingOperand) {
    operator = op; // 连按运算符：替换
    render();
    return;
  }

  if (firstOperand === null) {
    firstOperand = current;
  } else if (!justEvaluated) {
    const result = evaluate(firstOperand, operator, current);
    if (result === null) {
      setError();
      return;
    }
    firstOperand = result;
    currentInput = String(result);
  } else {
    firstOperand = current; // = 之后按运算符：以结果延续
  }

  operator = op;
  waitingOperand = true;
  justEvaluated = false;
  render();
}

/** 执行一次运算；出错返回 null。 */
function evaluate(a, op, b) {
  if (op === null || a === null) return b;
  const result = normalize(OPERATIONS[op](a, b));
  return Number.isNaN(result) ? null : result;
}

function handleEquals() {
  if (error || operator === null) {
    justEvaluated = true;
    render();
    return;
  }
  const a = firstOperand;
  const op = operator;
  const b = waitingOperand ? firstOperand : Number(currentInput);
  const result = evaluate(a, op, b);
  if (result === null) {
    setError();
    return;
  }
  pushHistory(
    `${formatThousands(String(a))} ${op} ${formatThousands(String(b))}`,
    result
  );
  currentInput = String(result);
  firstOperand = null;
  operator = null;
  waitingOperand = false;
  justEvaluated = true;
  render();
}

function toggleSign() {
  if (error) return;
  if (currentInput === '0') return;
  currentInput = currentInput.startsWith('-')
    ? currentInput.slice(1)
    : '-' + currentInput;
  render();
}

function applyPercent() {
  if (error) return;
  currentInput = String(normalize(Number(currentInput) / 100));
  if (Number.isNaN(Number(currentInput))) {
    setError();
    return;
  }
  render();
}

function deleteDigit() {
  if (error) {
    reset();
    return;
  }
  if (waitingOperand || justEvaluated) return; // 无可退格
  currentInput =
    currentInput.length <= 1 ||
    (currentInput.length === 2 && currentInput.startsWith('-'))
      ? '0'
      : currentInput.slice(0, -1);
  render();
}

function setError() {
  error = true;
  currentInput = 'Error';
  firstOperand = null;
  operator = null;
  waitingOperand = false;
  justEvaluated = false;
  render();
}

function reset() {
  currentInput = '0';
  firstOperand = null;
  operator = null;
  waitingOperand = false;
  justEvaluated = false;
  error = false;
  render();
}

// ---------- 统一入口：屏幕按键与键盘共用 ----------

/** 这些操作不进入撤销栈：撤销本身，以及纯内存记账（MR 回填输入除外，可撤销）。 */
const UNDO_EXEMPT = new Set(['undo', 'memory-add', 'memory-sub', 'memory-clear']);

function applyAction(action, payload) {
  switch (action) {
    case 'digit':
      inputDigit(payload);
      break;
    case 'decimal':
      inputDecimal();
      break;
    case 'operator':
      setOperator(payload);
      break;
    case 'equals':
      handleEquals();
      break;
    case 'clear':
      reset();
      break;
    case 'sign':
      toggleSign();
      break;
    case 'percent':
      applyPercent();
      break;
    case 'delete':
      deleteDigit();
      break;
    case 'undo':
      undo();
      break;
    case 'memory-add':
      memoryAdd();
      break;
    case 'memory-sub':
      memorySubtract();
      break;
    case 'memory-recall':
      memoryRecall();
      break;
    case 'memory-clear':
      memoryClear();
      break;
    case 'history-recall':
      recallHistory(payload);
      break;
  }
}

function handleAction(action, payload) {
  if (UNDO_EXEMPT.has(action)) {
    applyAction(action, payload);
    return;
  }
  // 快照入栈；若操作实际未改变算式状态（如错误态连按运算符），再弹出，避免空撤销
  undoStack.push(snapshot());
  if (undoStack.length > UNDO_LIMIT) undoStack.shift();
  applyAction(action, payload);
  if (undoStack.length && snapshot() === undoStack[undoStack.length - 1]) {
    undoStack.pop();
  }
}

// ---------- 事件绑定 ----------

// 屏幕按键（主键盘 + 内存键 + 撤销按钮共用 data-* 代理）
document.querySelector('.calculator').addEventListener('click', (event) => {
  const key = event.target.closest('button.key');
  if (key) {
    if (key.dataset.digit) {
      handleAction('digit', key.dataset.digit);
      return;
    }
    if (key.dataset.operator) {
      handleAction('operator', key.dataset.operator);
      return;
    }
  }
  const btn = event.target.closest('button[data-action]');
  if (btn && !btn.disabled) {
    handleAction(btn.dataset.action);
  }
});

// 历史条目：点击回填
historyListEl.addEventListener('click', (event) => {
  const btn = event.target.closest('button.history-item');
  if (!btn) return;
  handleAction('history-recall', btn.dataset.index);
});

// 清空历史（不影响算式状态，不入撤销栈）
clearHistoryBtnEl.addEventListener('click', () => {
  if (!clearHistoryBtnEl.disabled) clearHistory();
});

// 键盘输入（原有映射保持不变；新增 Ctrl/Cmd+Z 撤销）
const KEYBOARD_MAP = {
  '+': ['operator', '+'],
  '-': ['operator', '−'],
  '*': ['operator', '×'],
  'x': ['operator', '×'],
  '/': ['operator', '÷'],
  '=': ['equals'],
  'Enter': ['equals'],
  'Escape': ['clear'],
  'c': ['clear'],
  '%': ['percent'],
  'Backspace': ['delete'],
  '.': ['decimal'],
};

window.addEventListener('keydown', (event) => {
  // Ctrl/Cmd+Z 撤销（Shift 不参与；Alt 不触发）
  if ((event.ctrlKey || event.metaKey) && !event.altKey && !event.shiftKey) {
    if (event.key.toLowerCase() === 'z') {
      event.preventDefault();
      handleAction('undo');
    }
    return;
  }
  if (event.ctrlKey || event.metaKey || event.altKey) return;

  let action;
  if (/^[0-9]$/.test(event.key)) {
    action = ['digit', event.key];
  } else if (event.key in KEYBOARD_MAP) {
    action = KEYBOARD_MAP[event.key];
  } else {
    return;
  }

  event.preventDefault();
  handleAction(action[0], action[1]);
});

// ---------- 初始化 ----------

loadPersisted();
render();
renderHistory();
