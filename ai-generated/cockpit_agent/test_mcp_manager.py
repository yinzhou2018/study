"""mcp_manager 单元测试：配置加载、工具转换、stdio/HTTP客户端、懒加载集成"""

import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

import mcp_manager
from cockpit_agent import CockpitAgent
from mcp_manager import (MCPHttpClient, MCPManager, MCPStdioClient,
                         parse_mcp_tool_name)
from mcp_auth import AuthRequiredError, TokenStore

# 内嵌的假MCP stdio服务器：按行读JSON-RPC请求并回响应
FAKE_MCP_SERVER = r"""
import json, sys
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    if "id" not in req:
        continue
    method = req.get("method")
    if method == "initialize":
        result = {"protocolVersion": "2025-06-18", "capabilities": {},
                  "serverInfo": {"name": "fake", "version": "0.0.1"}}
    elif method == "tools/list":
        result = {"tools": [{"name": "echo", "description": "回显文本",
                             "inputSchema": {"type": "object",
                                             "properties": {"text": {"type": "string"}},
                                             "required": ["text"]}}]}
    elif method == "tools/call":
        text = req["params"]["arguments"].get("text", "")
        result = {"content": [{"type": "text", "text": f"echo:{text}"}],
                  "isError": False}
    else:
        resp = {"jsonrpc": "2.0", "id": req["id"],
                "error": {"code": -32601, "message": "method not found"}}
        print(json.dumps(resp), flush=True)
        continue
    print(json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": result}), flush=True)
"""


class FakeResponse:
  """模拟 requests.Response"""

  def __init__(self, status_code=200, json_data=None, headers=None, text=""):
    self.status_code = status_code
    self._json = json_data if json_data is not None else {}
    self.headers = headers or {}
    self.text = text

  def json(self):
    return self._json


class FakeMCPClient:
  """模拟已连接的MCP客户端"""

  def __init__(self, tools=None, call_result=None, error=None):
    self.tools = tools if tools is not None else [
        {"name": "echo", "description": "回显",
         "inputSchema": {"type": "object", "properties": {}}}]
    self.call_result = call_result
    self.error = error

  def list_tools(self):
    if self.error:
      raise self.error
    return self.tools

  def call_tool(self, name, arguments):
    if self.error:
      raise self.error
    return self.call_result or {"content": [{"type": "text", "text": "ok"}]}


class TestParseMcpToolName(unittest.TestCase):

  def test_valid_name(self):
    self.assertEqual(parse_mcp_tool_name("mcp__demo__echo"), ("demo", "echo"))

  def test_invalid_names(self):
    self.assertEqual(parse_mcp_tool_name("ctrl_window"), (None, None))
    self.assertEqual(parse_mcp_tool_name("mcp__echo"), (None, None))
    self.assertEqual(parse_mcp_tool_name("mcp____echo"), (None, None))


class TestConfigLoading(unittest.TestCase):

  def _write_config(self, servers):
    fd, path = tempfile.mkstemp(suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
      json.dump({"servers": servers}, f)
    return path

  def test_missing_file_disabled(self):
    mgr = MCPManager(config_path="/not/exists/mcp.json")
    self.assertFalse(mgr.enabled)
    self.assertEqual(mgr.get_toolset_configs(), {})

  def test_invalid_entries_dropped(self):
    path = self._write_config([
        {"name": "good", "transport": "stdio", "command": "echo"},
        {"name": "bad_transport", "transport": "websocket", "url": "x"},
        {"name": "no_command", "transport": "stdio"},
        {"name": "no_url", "transport": "http"},
        {"name": "ok_http", "transport": "http", "url": "https://mcp.example.com"},
    ])
    try:
      mgr = MCPManager(config_path=path)
    finally:
      os.remove(path)
    self.assertEqual(set(mgr.servers.keys()), {"good", "ok_http"})

  def test_toolset_configs_placeholder(self):
    path = self._write_config(
        [{"name": "demo", "transport": "stdio", "command": "echo"}])
    try:
      mgr = MCPManager(config_path=path)
    finally:
      os.remove(path)
    configs = mgr.get_toolset_configs()
    self.assertIn("mcp:demo", configs)
    self.assertIsNone(configs["mcp:demo"]["tools"])
    self.assertIn("[MCP/stdio]", configs["mcp:demo"]["description"])


class TestToolConversion(unittest.TestCase):

  def test_to_openai_tool_prefix_and_schema(self):
    mgr = MCPManager(config_path="/not/exists")
    mcp_tool = {"name": "echo", "description": "回显",
                "inputSchema": {"type": "object", "properties": {}}}
    tool = mgr._to_openai_tool("demo", mcp_tool)
    self.assertEqual(tool["function"]["name"], "mcp__demo__echo")
    self.assertEqual(tool["type"], "function")
    self.assertEqual(tool["function"]["parameters"]["type"], "object")

  def test_missing_schema_defaults(self):
    mgr = MCPManager(config_path="/not/exists")
    tool = mgr._to_openai_tool("demo", {"name": "ping"})
    self.assertEqual(tool["function"]["parameters"],
                     {"type": "object", "properties": {}})


class TestManagerDispatch(unittest.TestCase):

  def _make_manager(self, client):
    mgr = MCPManager(config_path="/not/exists")
    mgr.servers["demo"] = {"name": "demo", "transport": "stdio", "command": "echo"}
    mgr._clients["demo"] = client
    return mgr

  def test_call_success(self):
    mgr = self._make_manager(FakeMCPClient(
        call_result={"content": [{"type": "text", "text": "echo:hi"}],
                     "isError": False}))
    result = mgr.call_tool_by_name("mcp__demo__echo", {"text": "hi"})
    self.assertEqual(result["status"], "success")
    self.assertEqual(result["data"], "echo:hi")

  def test_call_is_error(self):
    mgr = self._make_manager(FakeMCPClient(
        call_result={"content": [{"type": "text", "text": "boom"}],
                     "isError": True}))
    result = mgr.call_tool_by_name("mcp__demo__echo", {})
    self.assertEqual(result["status"], "failed")
    self.assertEqual(result["message"], "boom")

  def test_call_auth_required(self):
    mgr = self._make_manager(FakeMCPClient(
        error=AuthRequiredError("需要认证")))
    result = mgr.call_tool_by_name("mcp__demo__echo", {})
    self.assertEqual(result["status"], "auth_required")

  def test_call_unknown_server(self):
    mgr = self._make_manager(FakeMCPClient())
    result = mgr.call_tool_by_name("mcp__ghost__echo", {})
    self.assertEqual(result["status"], "failed")

  def test_load_server_tools_via_provider(self):
    mgr = self._make_manager(FakeMCPClient())
    tools = mgr.load_server_tools("mcp:demo")
    self.assertEqual(tools[0]["function"]["name"], "mcp__demo__echo")

  def test_load_server_tools_unknown_raises(self):
    mgr = self._make_manager(FakeMCPClient())
    with self.assertRaises(Exception):
      mgr.load_server_tools("mcp:ghost")


class TestStdioClient(unittest.TestCase):
  """用内嵌假服务器子进程验证 stdio JSON-RPC 全链路"""

  def _make_client(self):
    return MCPStdioClient(sys.executable, ["-c", FAKE_MCP_SERVER])

  def test_initialize_list_and_call(self):
    client = self._make_client()
    try:
      tools = client.list_tools()
      self.assertEqual(tools[0]["name"], "echo")
      result = client.call_tool("echo", {"text": "你好"})
      self.assertEqual(result["content"][0]["text"], "echo:你好")
    finally:
      client.close()

  def test_error_response_raises(self):
    client = self._make_client()
    try:
      with self.assertRaises(Exception):
        client._request("no_such_method", {})
    finally:
      client.close()


class TestHttpClient(unittest.TestCase):

  def _make_client(self, tokens_dir):
    return MCPHttpClient("weather", "https://mcp.example.com/mcp",
                         tokens_dir=tokens_dir)

  def _save_token(self, tokens_dir):
    TokenStore(tokens_dir).save("weather", {
        "access_token": "tok-1", "expires_at": time.time() + 1000,
    })

  def test_initialize_session_and_list(self):
    tmpdir = tempfile.mkdtemp()
    self._save_token(tmpdir)
    client = self._make_client(tmpdir)
    calls = []

    def fake_post(url, json=None, headers=None, timeout=None):
      calls.append({"url": url, "json": json, "headers": headers})
      method = json["method"]
      if method == "initialize":
        return FakeResponse(200, {"jsonrpc": "2.0", "id": json["id"], "result": {}},
                            {"Mcp-Session-Id": "sess-1"})
      if method == "tools/list":
        return FakeResponse(200, {"jsonrpc": "2.0", "id": json["id"], "result": {
            "tools": [{"name": "lookup", "description": "查询天气",
                       "inputSchema": {"type": "object", "properties": {}}}]}})
      raise AssertionError(f"意外方法: {method}")

    with mock.patch.object(mcp_manager.requests, "post", side_effect=fake_post):
      tools = client.list_tools()
    self.assertEqual(tools[0]["name"], "lookup")
    self.assertEqual(calls[0]["headers"].get("Authorization"), "Bearer tok-1")
    # initialize 响应中的会话ID在后续请求中携带
    self.assertEqual(calls[2]["headers"].get("Mcp-Session-Id"), "sess-1")
    # 通知类消息无 id 字段
    self.assertNotIn("id", calls[1]["json"])

  def test_401_clears_token_and_requires_auth(self):
    tmpdir = tempfile.mkdtemp()
    self._save_token(tmpdir)
    client = self._make_client(tmpdir)
    with mock.patch.object(mcp_manager.requests, "post",
                           return_value=FakeResponse(401)):
      with self.assertRaises(AuthRequiredError):
        client.list_tools()
    self.assertIsNone(TokenStore(tmpdir).load("weather"))

  def test_sse_response_parsing(self):
    tmpdir = tempfile.mkdtemp()
    self._save_token(tmpdir)
    client = self._make_client(tmpdir)

    sse_text = ('event: message\n'
                'data: {"noise": "忽略我"}\n'
                'data: {"jsonrpc": "2.0", "id": 1, "result": {"tools": []}}\n')

    def fake_post(url, json=None, headers=None, timeout=None):
      return FakeResponse(200, headers={"Content-Type": "text/event-stream"},
                          text=sse_text)

    with mock.patch.object(mcp_manager.requests, "post", side_effect=fake_post):
      tools = client.list_tools()
    self.assertEqual(tools, [])


class TestToolsetIntegration(unittest.TestCase):
  """MCP 工具集注入 ToolsetManager 后的懒加载与白名单联动"""

  def _make_manager(self):
    mgr = MCPManager(config_path="/not/exists")
    mgr.servers["demo"] = {"name": "demo", "transport": "stdio", "command": "echo"}
    mgr._clients["demo"] = FakeMCPClient()
    return mgr

  def test_lazy_load_via_load_toolsets(self):
    from toolset_manager import ToolsetManager
    ts = ToolsetManager()
    ts.register_external_toolsets(self._make_manager().get_toolset_configs())
    ts.set_toolset_provider(self._make_manager().load_server_tools)
    result = ts.load_toolsets(["mcp:demo"])
    self.assertEqual(result["status"], "success")
    names = [t["function"]["name"] for t in ts.get_current_tools()]
    self.assertIn("mcp__demo__echo", names)

  def test_provider_failure_marks_failed(self):
    from toolset_manager import ToolsetManager

    def broken_provider(toolset_id):
      raise RuntimeError("连接失败")

    ts = ToolsetManager()
    ts.register_external_toolsets(self._make_manager().get_toolset_configs())
    ts.set_toolset_provider(broken_provider)
    result = ts.load_toolsets(["mcp:demo"])
    self.assertEqual(result["status"], "partial_success")
    self.assertEqual(result["failed"][0]["reason"], "工具集加载失败")

  def test_listing_includes_mcp_toolset(self):
    from toolset_manager import ToolsetManager
    ts = ToolsetManager()
    ts.register_external_toolsets(self._make_manager().get_toolset_configs())
    listing = ts.get_toolset_listing()
    self.assertIn("mcp:demo", listing)


class TestAgentIntegration(unittest.TestCase):
  """CockpitAgent 组装 MCP 后系统提示与工具枚举联动"""

  def _write_config(self, servers):
    fd, path = tempfile.mkstemp(suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
      json.dump({"servers": servers}, f)
    return path

  def test_agent_with_mcp_config(self):
    path = self._write_config(
        [{"name": "demo", "transport": "stdio", "command": "echo"}])
    try:
      agent = CockpitAgent(mcp_config_path=path)
    finally:
      os.remove(path)
    self.assertTrue(agent.mcp_manager.enabled)
    self.assertIn("mcp:demo", agent.messages[0]["content"])
    # load_toolsets 的 enum 包含 MCP 工具集ID
    load_tool = next(t for t in agent._get_current_tools()
                     if t["function"]["name"] == "load_toolsets")
    self.assertIn("mcp:demo",
                  load_tool["function"]["parameters"]["properties"]["toolset_ids"]["items"]["enum"])

  def test_agent_without_mcp_config(self):
    agent = CockpitAgent(mcp_config_path="/not/exists/mcp.json")
    self.assertFalse(agent.mcp_manager.enabled)
    self.assertNotIn("mcp:", agent.messages[0]["content"])


if __name__ == "__main__":
  unittest.main()
