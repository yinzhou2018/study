/**
 * Web 计算器 —— 显式状态机实现，无依赖。
 *
 * 状态说明：
 * - currentInput   当前正在输入的操作数（字符串）
 * - firstOperand   已输入的第一个操作数（number）
 * - operator       待执行的运算符（'+' | '−' | '×' | '÷' | null）
 * - waitingOperand true 表示刚输入过运算符，下一个数字开始新操作数
 * - justEvaluated  true 表示刚按过 = ，用于决定后续按键延续还是重开算式
 * - error          出错状态（除零等），锁定输入直到 AC 或数字键
 */

const displayEl = document.getElementById('display');
const expressionEl = document.getElementById('expression');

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

/** 消除浮点误差，如 0.1+0.2 → 0.3；大数保留指数记法。 */
function normalize(num) {
  if (!Number.isFinite(num)) return NaN;
  return parseFloat(num.toPrecision(12));
}

/** 显示格式化：去掉多余的小数点/尾零，控制超长数字。 */
function formatForDisplay(str) {
  if (str === 'Error') return str;
  let s = str;
  if (s.length > 14 && !s.includes('e')) {
    const num = Number(s);
    if (Number.isFinite(num)) s = num.toExponential(6);
  }
  return s;
}

function render() {
  const text = formatForDisplay(currentInput);
  displayEl.textContent = text;
  displayEl.classList.toggle('is-error', error);

  if (error) {
    expressionEl.textContent = '';
  } else if (operator !== null && firstOperand !== null) {
    expressionEl.textContent = `${firstOperand} ${operator}`;
  } else {
    expressionEl.textContent = '';
  }
}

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
    return;
  }
  const b = waitingOperand ? firstOperand : Number(currentInput);
  const result = evaluate(firstOperand, operator, b);
  if (result === null) {
    setError();
    return;
  }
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

/** 统一入口：屏幕按键与键盘共用。 */
function handleAction(action, payload) {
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
  }
}

// 屏幕按键
document.querySelector('.keys').addEventListener('click', (event) => {
  const key = event.target.closest('button.key');
  if (!key) return;

  if (key.dataset.digit) {
    handleAction('digit', key.dataset.digit);
  } else if (key.dataset.operator) {
    handleAction('operator', key.dataset.operator);
  } else if (key.dataset.action) {
    handleAction(key.dataset.action);
  }
});

// 键盘输入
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

render();
