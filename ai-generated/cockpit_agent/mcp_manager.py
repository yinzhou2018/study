"""MCP 客户端管理：接入外部 MCP Server，把其工具暴露为动态工具集。

- stdio 传输：换行分隔 JSON-RPC 2.0 子进程
- http 传输：Streamable HTTP + OAuth Bearer 认证（mcp_auth）
- 工具命名：mcp__<server>__<tool>，工具集ID：mcp:<server>
- 懒连接：首次 load_toolsets 激活时才建连并拉取 tools/list
"""

import json
import os
import subprocess
import threading

import requests

from mcp_auth import AuthRequiredError, TokenStore, ensure_token

# 用户级 MCP 服务器配置文件
DEFAULT_MCP_CONFIG_PATH = os.path.expanduser("~/.cockpit_agent/mcp_config.json")

MCP_PROTOCOL_VERSION = "2025-06-18"
MCP_REQUEST_TIMEOUT = 30
MCP_TOOL_PREFIX = "mcp__"
MCP_TOOLSET_PREFIX = "mcp:"


class MCPError(Exception):
  """MCP 通信或协议错误"""


def parse_mcp_tool_name(tool_name: str):
  """解析 mcp__<server>__<tool>，非法格式返回 (None, None)"""
  if not tool_name.startswith(MCP_TOOL_PREFIX):
    return None, None
  server, sep, tool = tool_name[len(MCP_TOOL_PREFIX):].partition("__")
  if not sep or not server or not tool:
    return None, None
  return server, tool


class MCPStdioClient:
  """stdio 传输的 MCP 客户端：JSON-RPC 2.0 按行读写子进程 stdin/stdout"""

  def __init__(self, command: str, args: list, env: dict | None = None):
    self.command = command
    self.args = args
    self.env_extra = env or {}
    self._proc = None
    self._next_id = 0
    self._lock = threading.Lock()

  def _ensure_started(self):
    """懒启动子进程并完成 initialize 握手"""
    if self._proc and self._proc.poll() is None:
      return
    env = {**os.environ, **self.env_extra}
    self._proc = subprocess.Popen(
        [self.command, *self.args],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, text=True, env=env,
    )

  def _send(self, payload: dict):
    self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
    self._proc.stdin.flush()

  def _recv(self, request_id) -> dict:
    """按行读取直到拿到匹配 id 的响应，忽略通知类消息"""
    while True:
      line = self._proc.stdout.readline()
      if not line:
        raise MCPError("MCP服务器进程意外退出")
      try:
        data = json.loads(line)
      except ValueError:
        continue
      if isinstance(data, dict) and data.get("id") == request_id:
        return data

  def _request(self, method: str, params: dict | None) -> dict:
    with self._lock:
      self._ensure_started()
      self._next_id += 1
      request_id = self._next_id
      self._send({"jsonrpc": "2.0", "id": request_id,
                  "method": method, "params": params or {}})
      data = self._recv(request_id)
    if "error" in data:
      raise MCPError(f"MCP请求失败: {data['error']}")
    return data.get("result") or {}

  def initialize(self):
    """协议握手：initialize + initialized 通知"""
    result = self._request("initialize", {
        "protocolVersion": MCP_PROTOCOL_VERSION,
        "capabilities": {},
        "clientInfo": {"name": "cockpit_agent", "version": "0.1.0"},
    })
    if not result:
      raise MCPError("initialize握手失败")
    with self._lock:
      self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

  def list_tools(self) -> list:
    """拉取服务器工具列表，协议字段为 tools[{name,description,inputSchema}]"""
    self._ensure_started()
    if self._next_id == 0:
      self.initialize()
    result = self._request("tools/list", {})
    return result.get("tools") or []

  def call_tool(self, name: str, arguments: dict) -> dict:
    """调用服务器工具，返回 tools/call 结果（含 content/isError）"""
    self._ensure_started()
    if self._next_id == 0:
      self.initialize()
    return self._request("tools/call", {"name": name, "arguments": arguments})

  def close(self):
    """终止子进程并关闭管道"""
    if self._proc:
      if self._proc.poll() is None:
        self._proc.terminate()
        try:
          self._proc.wait(timeout=5)
        except Exception:
          self._proc.kill()
      for pipe in (self._proc.stdin, self._proc.stdout):
        try:
          pipe.close()
        except Exception:
          pass


class MCPHttpClient:
  """Streamable HTTP 传输的 MCP 客户端，带 OAuth Bearer 认证与会话保持"""

  def __init__(self, server_name: str, url: str, tokens_dir=None,
               client_id=None, client_secret=None, scopes=None):
    self.server_name = server_name
    self.url = url
    self.client_id = client_id
    self.client_secret = client_secret
    self.scopes = scopes
    self._tokens_dir = tokens_dir
    self._token_store = TokenStore(tokens_dir)
    self._session_id = None
    self._next_id = 0

  def _headers(self, token: str | None) -> dict:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if self._session_id:
      headers["Mcp-Session-Id"] = self._session_id
    if token:
      headers["Authorization"] = f"Bearer {token}"
    return headers

  def _parse_response(self, resp) -> dict:
    """解析 JSON 或 SSE（text/event-stream）两种响应格式"""
    ctype = resp.headers.get("Content-Type", "")
    if "text/event-stream" in ctype:
      for line in resp.text.splitlines():
        if not line.startswith("data:"):
          continue
        try:
          data = json.loads(line[len("data:"):].strip())
        except ValueError:
          continue
        if isinstance(data, dict) and ("result" in data or "error" in data):
          return data
      raise MCPError("SSE响应中未找到RPC结果")
    return resp.json()

  def _request(self, method: str, params: dict | None) -> dict:
    """静默取token后发起JSON-RPC请求；401清除token要求重新授权"""
    token = ensure_token(self.server_name, tokens_dir=self._tokens_dir)
    self._next_id += 1
    payload = {
        "jsonrpc": "2.0",
        "id": self._next_id,
        "method": method,
        "params": params or {},
    }
    try:
      resp = requests.post(self.url, json=payload,
                           headers=self._headers(token), timeout=MCP_REQUEST_TIMEOUT)
    except Exception as e:
      raise MCPError(f"MCP HTTP请求失败: {e}")
    if resp.status_code == 401:
      self._token_store.clear(self.server_name)
      raise AuthRequiredError(
          f"MCP服务 {self.server_name} 认证已失效，请重新执行 /mcp login {self.server_name}")
    if resp.status_code != 200:
      raise MCPError(f"MCP HTTP请求失败: HTTP {resp.status_code}")
    session_id = resp.headers.get("Mcp-Session-Id")
    if session_id:
      self._session_id = session_id
    data = self._parse_response(resp)
    if "error" in data:
      raise MCPError(f"MCP请求失败: {data['error']}")
    return data.get("result") or {}

  def _notify(self, method: str, params: dict | None):
    """发送JSON-RPC通知（无响应体，服务器通常返回202）"""
    payload = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    try:
      requests.post(self.url, json=payload,
                    headers=self._headers(None), timeout=MCP_REQUEST_TIMEOUT)
    except Exception:
      pass

  def list_tools(self) -> list:
    """初始化握手后拉取工具列表"""
    self._request("initialize", {
        "protocolVersion": MCP_PROTOCOL_VERSION,
        "capabilities": {},
        "clientInfo": {"name": "cockpit_agent", "version": "0.1.0"},
    })
    self._notify("notifications/initialized", {})
    return self._request("tools/list", {}).get("tools") or []

  def call_tool(self, name: str, arguments: dict) -> dict:
    return self._request("tools/call", {"name": name, "arguments": arguments})

  def close(self):
    self._session_id = None


class MCPManager:
  """MCP 服务器配置加载、客户端连接管理与工具集注入"""

  def __init__(self, config_path=None, tokens_dir=None):
    self.config_path = config_path or DEFAULT_MCP_CONFIG_PATH
    self.tokens_dir = tokens_dir
    self.servers: dict = {}   # name → 服务器配置
    self._clients: dict = {}  # name → 客户端实例（懒创建）
    self._load_config()

  def _load_config(self):
    """加载用户级 mcp_config.json，文件缺失或为空时为禁用状态"""
    if not os.path.exists(self.config_path):
      return
    try:
      with open(self.config_path, "r", encoding="utf-8") as f:
        config = json.load(f)
    except (OSError, ValueError) as e:
      raise MCPError(f"MCP配置文件解析失败: {e}")
    for server in config.get("servers") or []:
      name, transport = server.get("name"), server.get("transport")
      if not name or transport not in ("stdio", "http"):
        continue
      if transport == "stdio" and not server.get("command"):
        continue
      if transport == "http" and not server.get("url"):
        continue
      self.servers[name] = server

  @property
  def enabled(self) -> bool:
    return bool(self.servers)

  def get_toolset_configs(self) -> dict:
    """生成注入 ToolsetManager 的工具集配置，tools 为 None 占位待懒加载"""
    configs = {}
    for name, cfg in self.servers.items():
      description = cfg.get("description") or f"通过MCP协议连接的外部服务器{name}提供的工具"
      configs[f"{MCP_TOOLSET_PREFIX}{name}"] = {
          "name": f"MCP·{name}",
          "description": f"[MCP/{cfg['transport']}] {description}",
          "tools": None,
      }
    return configs

  def _get_client(self, server_name: str):
    client = self._clients.get(server_name)
    if client:
      return client
    cfg = self.servers[server_name]
    if cfg["transport"] == "stdio":
      client = MCPStdioClient(cfg["command"], cfg.get("args") or [],
                              env=cfg.get("env"))
    else:
      client = MCPHttpClient(
          server_name, cfg["url"], tokens_dir=self.tokens_dir,
          client_id=cfg.get("client_id"),
          client_secret=cfg.get("client_secret"),
          scopes=cfg.get("scopes"),
      )
    self._clients[server_name] = client
    return client

  def load_server_tools(self, toolset_id: str) -> list:
    """ToolsetManager 懒加载回调：连接服务器并把MCP工具转为OpenAI格式"""
    server_name = toolset_id[len(MCP_TOOLSET_PREFIX):]
    if server_name not in self.servers:
      raise MCPError(f"未配置的MCP服务器: {server_name}")
    mcp_tools = self._get_client(server_name).list_tools()
    return [self._to_openai_tool(server_name, t) for t in mcp_tools]

  def _to_openai_tool(self, server_name: str, mcp_tool: dict) -> dict:
    """MCP工具定义 → OpenAI function 定义，工具名加 mcp__<server>__ 前缀"""
    schema = mcp_tool.get("inputSchema") or {"type": "object", "properties": {}}
    return {
        "type": "function",
        "function": {
            "name": f"{MCP_TOOL_PREFIX}{server_name}__{mcp_tool['name']}",
            "description": mcp_tool.get("description", ""),
            "parameters": schema,
        },
    }

  def _convert_call_result(self, raw: dict) -> dict:
    """tools/call 结果 → 统一工具结果，提取文本 content"""
    text_parts = [
        item.get("text", "") for item in raw.get("content") or []
        if isinstance(item, dict) and item.get("type") == "text"
    ]
    text = "\n".join(part for part in text_parts if part)
    if raw.get("isError"):
      return {"status": "failed", "message": text or "MCP工具执行失败"}
    return {"status": "success", "message": text or "执行成功", "data": text}

  def call_tool_by_name(self, tool_name: str, arguments: dict) -> dict:
    """执行 mcp__<server>__<tool> 工具调用，异常统一转为失败结果"""
    server_name, inner_name = parse_mcp_tool_name(tool_name)
    if not server_name or server_name not in self.servers:
      return {"status": "failed", "message": "未知的MCP工具"}
    try:
      raw = self._get_client(server_name).call_tool(inner_name, arguments or {})
    except AuthRequiredError as e:
      return {"status": "auth_required", "message": str(e)}
    except MCPError as e:
      return {"status": "failed", "message": f"MCP调用失败: {e}"}
    except Exception as e:
      return {"status": "failed", "message": f"MCP调用异常: {e}"}
    return self._convert_call_result(raw)

  def authorize(self, server_name: str) -> dict:
    """交互式OAuth授权（REPL /mcp login 调用），stdio类型无需认证"""
    cfg = self.servers.get(server_name)
    if not cfg:
      raise MCPError(f"未配置的MCP服务器: {server_name}")
    if cfg["transport"] != "http":
      raise MCPError("stdio类型的MCP服务器无需OAuth授权")
    from mcp_auth import authorize
    return authorize(
        server_name, cfg["url"], client_id=cfg.get("client_id"),
        client_secret=cfg.get("client_secret"), scopes=cfg.get("scopes"),
        tokens_dir=self.tokens_dir,
    )

  def get_status(self) -> list:
    """各服务器连接状态概览（REPL /mcp 展示）"""
    status = []
    for name, cfg in self.servers.items():
      connected = name in self._clients
      status.append({
          "name": name,
          "transport": cfg["transport"],
          "state": "已连接" if connected else "未连接",
          "toolset_id": f"{MCP_TOOLSET_PREFIX}{name}",
      })
    return status

  def close_all(self):
    for client in self._clients.values():
      try:
        client.close()
      except Exception:
        pass
    self._clients.clear()
