"""Web 控制台单元测试：本机临时端口起真实 HTTP 服务器，LLM 全部本地注入，不发外部请求"""
import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import web_console
from cockpit_agent import CockpitAgent
from llm_client import MockLLMClient
from web_console import WebConsoleHandler, WebSessionStore, serve_web  # noqa: F401


def _fake_llm_factory():
  return MockLLMClient()


def _make_server(store):
  """在临时端口启动 ThreadingHTTPServer，返回 (server, base_url)"""
  WebConsoleHandler.store = store
  server = ThreadingHTTPServer(("127.0.0.1", 0), WebConsoleHandler)
  thread = threading.Thread(target=server.serve_forever, daemon=True)
  thread.start()
  return server, f"http://127.0.0.1:{server.server_address[1]}"


class WebConsoleTestBase(unittest.TestCase):

  @classmethod
  def setUpClass(cls):
    cls.update_pref_calls = []
    orig = web_console.update_pref

    def fake_update(key, value):
      cls.update_pref_calls.append((key, value))

    web_console.update_pref = fake_update
    cls._orig_update_pref = orig
    cls.server, cls.base = _make_server(
        WebSessionStore(llm_factory=_fake_llm_factory))

  @classmethod
  def tearDownClass(cls):
    web_console.update_pref = cls._orig_update_pref
    cls.server.shutdown()
    cls.server.server_close()

  def request(self, path, body=None, session="s-test"):
    """发起本机 HTTP 请求，返回 (status, dict或str)"""
    url = self.base + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=(
        "POST" if body is not None else "GET"))
    req.add_header("X-Session-Id", session)
    if data:
      req.add_header("Content-Type", "application/json")
    try:
      with urllib.request.urlopen(req, timeout=5) as resp:
        return resp.status, self._parse(resp)
    except urllib.error.HTTPError as e:
      return e.code, self._parse(e)

  @staticmethod
  def _parse(resp):
    raw = resp.read().decode("utf-8")
    if "json" in resp.headers.get("Content-Type", ""):
      return json.loads(raw)
    return raw


class StateAndPageTest(WebConsoleTestBase):

  def test_index_page_served(self):
    status, html = self.request("/")
    self.assertEqual(status, 200)
    self.assertIn("智能座舱助手", html)

  def test_state_contains_constants(self):
    status, state = self.request("/api/state")
    self.assertEqual(status, 200)
    self.assertEqual(state["zones"],
                     ["front_left", "front_right", "rear_left", "rear_right"])
    self.assertIn(state["provider"], state["providers"])
    self.assertIn(state["effort"], state["efforts"])
    self.assertIsInstance(state["skills"], list)

  def test_unknown_route_404(self):
    status, body = self.request("/api/nope", body={})
    self.assertEqual(status, 404)
    self.assertIn("未知路径", body["error"])

  def test_empty_chat_text_400(self):
    status, body = self.request("/api/chat", body={"text": "  "})
    self.assertEqual(status, 400)
    self.assertIn("不能为空", body["error"])


class ChatStreamTest(WebConsoleTestBase):

  def _read_sse(self, path, body, session="s-test"):
    """发起 chat 请求并解析 SSE 事件流，返回 (status, [(event, data)])"""
    status, raw = self.request(path, body=body, session=session)
    events = []
    for block in raw.split("\n\n"):
      event, data = "message", ""
      for line in block.split("\n"):
        if line.startswith("event: "):
          event = line[7:].strip()
        elif line.startswith("data: "):
          data += line[6:]
      if data:
        events.append((event, json.loads(data)))
    return status, events

  def test_chat_streams_done_event(self):
    status, events = self._read_sse("/api/chat", {"text": "你好"})
    self.assertEqual(status, 200)
    kinds = [e for e, _ in events]
    self.assertIn("done", kinds)
    self.assertIn("content", kinds)
    reply = events[-1][1]["reply"]
    self.assertEqual(reply, "好的，已处理。")
    # content 增量拼接应等于最终回复
    content = "".join(d["text"] for e, d in events if e == "content")
    self.assertEqual(content, reply)

  def test_chat_tool_events(self):
    status, events = self._read_sse("/api/chat", {"text": "有点闷"})
    self.assertEqual(status, 200)
    kinds = [e for e, _ in events]
    self.assertIn("tool_call", kinds)
    self.assertIn("tool_result", kinds)
    first_call = next(d for e, d in events if e == "tool_call")
    self.assertEqual(first_call["name"], "load_toolsets")

  def test_chat_uses_zone_from_body(self):
    sid = "s-zone-chat"
    _, events = self._read_sse(
        "/api/chat", {"text": "你好", "zone": "rear_left"}, session=sid)
    self.assertEqual(events[-1][0], "done")
    agent = WebConsoleHandler.store.get_or_create(sid)
    # 音区标签随用户消息进入历史
    self.assertIn("[zone=rear_left", agent.messages[1]["content"])


class GuardAndControlTest(WebConsoleTestBase):

  def test_busy_chat_returns_409(self):
    store = WebConsoleHandler.store
    sid = "s-busy"
    self.assertTrue(store.try_acquire(sid))
    try:
      status, body = self.request("/api/chat", body={"text": "你好"},
                                  session=sid)
      self.assertEqual(status, 409)
      self.assertIn("处理中", body["error"])
    finally:
      store.release(sid)

  def test_stop_interrupts(self):
    store = WebConsoleHandler.store
    sid = "s-stop"
    agent = store.get_or_create(sid)
    self.request("/api/stop", body={}, session=sid)
    self.assertTrue(agent._interrupted)

  def test_clear_resets_history(self):
    store = WebConsoleHandler.store
    sid = "s-clear"
    self.request("/api/chat", body={"text": "你好"}, session=sid)
    old = store.get_or_create(sid)
    self.assertGreater(len(old.messages), 1)
    self.request("/api/clear", body={}, session=sid)
    # reset 后 get_or_create 重建全新 agent
    fresh = store.get_or_create(sid)
    self.assertIsNot(fresh, old)
    self.assertEqual(len(fresh.messages), 1)

  def test_config_switches_effort_and_persists(self):
    sid = "s-config"
    self.update_pref_calls.clear()
    status, state = self.request(
        "/api/config", body={"effort": "low"}, session=sid)
    self.assertEqual(status, 200)
    self.assertEqual(state["effort"], "low")
    self.assertIn(("effort", "low"), self.update_pref_calls)

  def test_config_invalid_provider_400(self):
    status, body = self.request(
        "/api/config", body={"provider": "no-such"}, session="s-cfg2")
    self.assertEqual(status, 400)
    self.assertIn("未知的供应商", body["error"])

  def test_config_switches_zone(self):
    sid = "s-zone"
    status, state = self.request(
        "/api/config", body={"zone": "rear_right"}, session=sid)
    self.assertEqual(status, 200)
    self.assertEqual(state["zone"], "rear_right")
    self.assertEqual(WebConsoleHandler.store.get_zone(sid), "rear_right")

  def test_reload_skills(self):
    status, state = self.request("/api/reload", body={}, session="s-reload")
    self.assertEqual(status, 200)
    self.assertIn("skills", state)


class InterruptStreamTest(unittest.TestCase):
  """流式期间打断：FakeLLM 在生成中触发 agent.interrupt()"""

  def test_chat_interrupted_event(self):
    agent_holder = {}

    class InterruptLLM(MockLLMClient):

      def chat_stream(self, messages, tools, **kwargs):
        agent_holder["agent"].interrupt()  # 首个事件前就打断
        yield from super().chat_stream(messages, tools, **kwargs)

    store = WebSessionStore(llm_factory=InterruptLLM)
    agent_holder["agent"] = store.get_or_create("s-int")
    WebConsoleHandler.store = store
    server, base = _make_server(store)

    def cleanup():
      server.shutdown()
      server.server_close()

    self.addCleanup(cleanup)

    req = urllib.request.Request(base + "/api/chat", method="POST",
                                 data=json.dumps({"text": "你好"}).encode())
    req.add_header("X-Session-Id", "s-int")
    with urllib.request.urlopen(req, timeout=5) as resp:
      raw = resp.read().decode("utf-8")
    self.assertIn("event: interrupted", raw)
    # busy 守卫已释放，可再次请求
    self.assertTrue(store.try_acquire("s-int"))
    store.release("s-int")


if __name__ == "__main__":
  unittest.main()
