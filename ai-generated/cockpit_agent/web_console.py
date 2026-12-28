"""Web 控制台：HTTP 服务器 + SSE 流式对话 API（纯标准库实现）。

端点：
  GET  /            返回控制台页面（web/index.html）
  GET  /api/state   返回音区/供应商/effort/已激活工具集/技能列表
  POST /api/chat    发送消息，SSE 流式返回 reasoning/content/tool_call/tool_result/done 事件
  POST /api/stop    调用 agent.interrupt() 打断当前流式输出
  POST /api/config  切换 zone/provider/effort（provider/effort 持久化偏好）
  POST /api/clear   重置会话（丢弃旧 agent，重建 System Prompt）
  POST /api/reload  重新发现技能并刷新 System Prompt

会话管理：每个浏览器会话（X-Session-Id 头）一个 CockpitAgent，
上限 50，LRU 淘汰 + busy 并发守卫（同一 session 同时仅处理一个 chat）。
"""
import json
import threading
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from cockpit_agent import CockpitAgent
from config import AUDIO_ZONES, DEFAULT_ZONE
from llm_config import EFFORT_MODES, PROVIDERS
from prefs import update_pref

MAX_SESSIONS = 50
WEB_DIR = Path(__file__).resolve().parent / "web"
SESSION_HEADER = "X-Session-Id"


class WebSessionStore:
  """浏览器会话管理：session_id → CockpitAgent，LRU 淘汰 + busy 并发守卫"""

  def __init__(self, llm_factory, skills_dir=None, max_sessions=MAX_SESSIONS):
    self.llm_factory = llm_factory
    self.skills_dir = skills_dir
    self.max_sessions = max_sessions
    self._lock = threading.Lock()
    self._agents = OrderedDict()  # session_id → CockpitAgent（LRU）
    self._zones = {}  # session_id → 当前音区
    self._busy = set()  # 正在处理 chat 的 session_id

  def get_or_create(self, session_id: str) -> CockpitAgent:
    with self._lock:
      if session_id in self._agents:
        self._agents.move_to_end(session_id)
        return self._agents[session_id]
      # LRU 淘汰最旧会话
      while len(self._agents) >= self.max_sessions:
        old = self._agents.popitem(last=False)
        self._zones.pop(old[0], None)
      agent = CockpitAgent(
          llm_client=self.llm_factory(), skills_dir=self.skills_dir)
      self._agents[session_id] = agent
      self._zones.setdefault(session_id, DEFAULT_ZONE)
      return agent

  def get_zone(self, session_id: str) -> str:
    with self._lock:
      return self._zones.get(session_id, DEFAULT_ZONE)

  def set_zone(self, session_id: str, zone: str):
    with self._lock:
      self._zones[session_id] = zone

  def reset(self, session_id: str):
    """丢弃会话 agent，下次访问重建（等效清空对话历史）"""
    with self._lock:
      self._agents.pop(session_id, None)

  def interrupt(self, session_id: str):
    """打断正在运行的 agent（best-effort，不占用 busy 守卫）"""
    with self._lock:
      agent = self._agents.get(session_id)
    if agent:
      agent.interrupt()

  def try_acquire(self, session_id: str) -> bool:
    """原子地标记会话为处理中；已 busy 返回 False"""
    with self._lock:
      if session_id in self._busy:
        return False
      self._busy.add(session_id)
      return True

  def release(self, session_id: str):
    """释放会话的 busy 标记"""
    with self._lock:
      self._busy.discard(session_id)


class WebConsoleHandler(BaseHTTPRequestHandler):
  """API 路由处理器（store 为类属性，serve_web 注入）"""

  store: WebSessionStore = None
  protocol_version = "HTTP/1.1"

  # ---------- 基础设施 ----------

  def log_message(self, *args):
    pass  # 静默访问日志

  def _session_id(self) -> str:
    sid = self.headers.get(SESSION_HEADER, "").strip()
    return sid or "default"

  def _send_json(self, obj, status=200):
    body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    self.send_response(status)
    self.send_header("Content-Type", "application/json; charset=utf-8")
    self.send_header("Content-Length", str(len(body)))
    self.end_headers()
    self.wfile.write(body)

  def _send_error_json(self, status: int, message: str):
    self._send_json({"error": message}, status=status)

  def _read_json(self) -> dict:
    length = int(self.headers.get("Content-Length") or 0)
    if length <= 0:
      return {}
    try:
      return json.loads(self.rfile.read(length).decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
      return {}

  def _send_html(self, path: Path):
    try:
      body = path.read_bytes()
    except OSError:
      self._send_error_json(404, "页面文件缺失")
      return
    self.send_response(200)
    self.send_header("Content-Type", "text/html; charset=utf-8")
    self.send_header("Content-Length", str(len(body)))
    self.end_headers()
    self.wfile.write(body)

  def _send_sse_headers(self):
    self.send_response(200)
    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
    self.send_header("Cache-Control", "no-cache")
    self.send_header("Connection", "close")
    self.end_headers()

  def _sse_event(self, event: str, data: dict):
    payload = json.dumps(data, ensure_ascii=False)
    chunk = f"event: {event}\ndata: {payload}\n\n".encode("utf-8")
    self.wfile.write(chunk)
    self.wfile.flush()

  # ---------- GET 路由 ----------

  def do_GET(self):
    path = self.path.split("?", 1)[0]
    if path == "/":
      self._send_html(WEB_DIR / "index.html")
    elif path == "/api/state":
      self._handle_state()
    else:
      self._send_error_json(404, f"未知路径: {path}")

  # ---------- POST 路由 ----------

  def do_POST(self):
    path = self.path.split("?", 1)[0]
    sid = self._session_id()
    body = self._read_json()

    if path == "/api/chat":
      self._handle_chat(sid, body)
    elif path == "/api/stop":
      self.store.interrupt(sid)
      self._send_json({"ok": True})
    elif path == "/api/config":
      self._handle_config(sid, body)
    elif path == "/api/clear":
      self.store.reset(sid)
      self._send_json({"ok": True})
    elif path == "/api/reload":
      agent = self.store.get_or_create(sid)
      agent.reload_skills()
      self._send_json(self._build_state(sid, agent))
    else:
      self._send_error_json(404, f"未知路径: {path}")

  # ---------- 业务处理 ----------

  def _handle_state(self):
    sid = self._session_id()
    agent = self.store.get_or_create(sid)
    self._send_json(self._build_state(sid, agent))

  def _build_state(self, sid: str, agent: CockpitAgent) -> dict:
    skills = [
        {"name": name, "description": skill["description"]}
        for name, skill in agent.skill_manager._skills.items()
    ]
    return {
        "zones": list(AUDIO_ZONES),
        "providers": list(PROVIDERS.keys()),
        "efforts": list(EFFORT_MODES),
        "zone": self.store.get_zone(sid),
        "provider": agent.provider_id,
        "effort": agent.effort,
        "active_toolsets": agent.toolset_manager.get_active_toolset_ids(),
        "skills": skills,
    }

  def _handle_config(self, sid: str, body: dict):
    """切换 zone/provider/effort；provider/effort 持久化偏好"""
    agent = self.store.get_or_create(sid)

    zone = body.get("zone")
    if zone in AUDIO_ZONES:
      self.store.set_zone(sid, zone)

    provider = body.get("provider")
    if provider and provider != agent.provider_id:
      try:
        agent.set_provider(provider)
        update_pref("provider", provider)
      except ValueError as e:
        self._send_error_json(400, str(e))
        return

    effort = body.get("effort")
    if effort in EFFORT_MODES:
      agent.effort = effort
      update_pref("effort", effort)

    self._send_json(self._build_state(sid, agent))

  def _handle_chat(self, sid: str, body: dict):
    """SSE 流式对话：busy 守卫 → chat_stream 回调映射为 SSE 事件"""
    text = str(body.get("text") or "").strip()
    if not text:
      self._send_error_json(400, "消息内容不能为空")
      return
    if not self.store.try_acquire(sid):
      self._send_error_json(409, "会话正在处理中，请稍候")
      return

    agent = self.store.get_or_create(sid)
    zone = body.get("zone") if body.get("zone") in AUDIO_ZONES \
        else self.store.get_zone(sid)
    try:
      self._send_sse_headers()
      self._stream_chat(agent, text, zone)
    finally:
      self.store.release(sid)

  def _stream_chat(self, agent: CockpitAgent, text: str, zone: str):
    callbacks = {
        "on_reasoning": lambda t: self._sse_event("reasoning", {"text": t}),
        "on_content": lambda t: self._sse_event("content", {"text": t}),
        "on_tool_call": lambda n, a: self._sse_event(
            "tool_call", {"name": n, "arguments": a}),
        "on_tool_result": lambda n, r: self._sse_event(
            "tool_result", {"name": n, "result": r}),
        "on_done": lambda r: self._sse_event("done", {"reply": r}),
    }
    try:
      agent.chat_stream(text, zone_id=zone, **callbacks)
    except InterruptedError:
      self._sse_event("interrupted", {"message": "已打断当前输出。"})
    except BrokenPipeError:
      raise  # 客户端断开，直接结束
    except Exception as e:
      self._sse_event("error", {"message": f"执行失败：{e}"})


def serve_web(
    host: str = "127.0.0.1",
    port: int = 8080,
    llm_factory=None,
    skills_dir=None,
):
  """启动 Web 控制台服务器（同步，block）。

  llm_factory: 无参工厂函数，每个会话创建独立 LLM 客户端，
  使 provider 运行期切换互不影响其它会话。
  """
  WebConsoleHandler.store = WebSessionStore(
      llm_factory=llm_factory, skills_dir=skills_dir)
  server = ThreadingHTTPServer((host, port), WebConsoleHandler)
  print(f"✓ Web 控制台启动: http://{host}:{port}")
  print(f"  Max concurrent sessions: {MAX_SESSIONS}")
  print("  Press Ctrl+C to stop")
  try:
    server.serve_forever()
  except KeyboardInterrupt:
    pass
  finally:
    server.server_close()
