"""MCP HTTP 传输的 OAuth 认证（纯标准库 + requests）。

实现 MCP 规范的授权流程：元数据发现（resource/AS metadata 回退链）→
RFC 7591 动态客户端注册 → OAuth 2.1 Authorization Code + PKCE →
token 持久化与静默刷新。仅 HTTP 类型服务器需要认证。
"""

import base64
import hashlib
import json
import os
import re
import secrets
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlencode, urlparse

import requests

# token 存储目录（模块级常量，便于测试 monkeypatch）
MCP_TOKENS_DIR = os.path.expanduser("~/.cockpit_agent/mcp_tokens")

# 浏览器回调等待超时（秒）
CALLBACK_TIMEOUT = 300

# token 提前过期余量（秒），避免临界过期
TOKEN_EXPIRY_MARGIN = 30


class AuthError(Exception):
  """OAuth 流程执行失败"""


class AuthRequiredError(Exception):
  """缺少有效 token，需要交互式授权"""


# ===== PKCE =====

def create_pkce_pair():
  """生成 PKCE code_verifier 与 S256 code_challenge"""
  verifier = secrets.token_urlsafe(64)
  digest = hashlib.sha256(verifier.encode("ascii")).digest()
  challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
  return verifier, challenge


# ===== token 存储 =====

class TokenStore:
  """按服务器名持久化 token，文件权限 600"""

  def __init__(self, tokens_dir=None):
    self.tokens_dir = tokens_dir or MCP_TOKENS_DIR

  def _path(self, server_name: str) -> str:
    return os.path.join(self.tokens_dir, f"{server_name}.json")

  def load(self, server_name: str) -> dict | None:
    try:
      with open(self._path(server_name), "r", encoding="utf-8") as f:
        return json.load(f)
    except (OSError, ValueError):
      return None

  def save(self, server_name: str, data: dict):
    os.makedirs(self.tokens_dir, exist_ok=True)
    with open(self._path(server_name), "w", encoding="utf-8") as f:
      json.dump(data, f, ensure_ascii=False, indent=2)
    os.chmod(self._path(server_name), 0o600)

  def clear(self, server_name: str):
    try:
      os.remove(self._path(server_name))
    except OSError:
      pass


def _build_saved_token(token_resp: dict, client_id, as_metadata: dict,
                       resource, old_refresh=None) -> dict:
  """将 token 响应转换为持久化结构；新响应无 refresh_token 时沿用旧值"""
  return {
      "access_token": token_resp.get("access_token"),
      "refresh_token": token_resp.get("refresh_token") or old_refresh,
      "expires_at": time.time() + int(token_resp.get("expires_in") or 3600) - TOKEN_EXPIRY_MARGIN,
      "token_type": token_resp.get("token_type", "Bearer"),
      "client_id": client_id,
      "as_metadata": as_metadata,
      "resource": resource,
  }


# ===== 元数据发现 =====

def _fetch_json(url: str, timeout: int = 10) -> dict | None:
  """GET 并解析 JSON，任何失败返回 None（发现阶段需容忍探测失败）"""
  try:
    resp = requests.get(url, timeout=timeout)
    if resp.status_code != 200:
      return None
    return resp.json()
  except Exception:
    return None


def _wellknown_urls(server_url: str, wellknown_name: str) -> list:
  """生成 RFC 8414 风格的 well-known 探测地址（带路径优先，回退根路径）"""
  parsed = urlparse(server_url)
  origin = f"{parsed.scheme}://{parsed.netloc}"
  path = parsed.path.rstrip("/")
  urls = []
  if path:
    urls.append(f"{origin}/.well-known/{wellknown_name}{path}")
  urls.append(f"{origin}/.well-known/{wellknown_name}")
  return urls


def discover_auth_metadata(server_url: str, www_authenticate: str | None = None):
  """发现授权元数据，返回 (resource_metadata, as_metadata)，找不到的项为 None。

  回退链：401 WWW-Authenticate 指向的 resource metadata → 探测 resource
  metadata well-known → 从其 authorization_servers 取 AS metadata →
  直接探测 AS metadata well-known。
  """
  resource_md = None
  if www_authenticate:
    match = re.search(r'resource_metadata\s*=\s*"([^"]+)"', www_authenticate)
    if match:
      resource_md = _fetch_json(match.group(1))
  if resource_md is None:
    for url in _wellknown_urls(server_url, "oauth-protected-resource"):
      resource_md = _fetch_json(url)
      if resource_md is not None:
        break

  as_md = None
  issuers = (resource_md or {}).get("authorization_servers") or []
  for issuer in issuers:
    for url in _wellknown_urls(issuer, "oauth-authorization-server"):
      as_md = _fetch_json(url)
      if as_md is not None:
        break
    if as_md is not None:
      break
  if as_md is None:
    for url in _wellknown_urls(server_url, "oauth-authorization-server"):
      as_md = _fetch_json(url)
      if as_md is not None:
        break
  return resource_md, as_md


# ===== 客户端注册与 token 端点 =====

def dynamic_register(as_metadata: dict, redirect_uris: list,
                     client_name: str = "cockpit_agent") -> dict | None:
  """RFC 7591 动态客户端注册，返回含 client_id 的 dict；不支持或失败返回 None"""
  endpoint = as_metadata.get("registration_endpoint")
  if not endpoint:
    return None
  payload = {
      "client_name": client_name,
      "redirect_uris": redirect_uris,
      "grant_types": ["authorization_code", "refresh_token"],
      "response_types": ["code"],
      "token_endpoint_auth_method": "none",
  }
  try:
    resp = requests.post(endpoint, json=payload, timeout=10)
    if resp.status_code not in (200, 201):
      return None
    data = resp.json()
  except Exception:
    return None
  return data if data.get("client_id") else None


def _token_request(endpoint: str, form: dict) -> dict:
  """POST token_endpoint，非200抛 AuthError"""
  try:
    resp = requests.post(endpoint, data=form, timeout=15)
  except Exception as e:
    raise AuthError(f"token请求失败: {e}")
  if resp.status_code != 200:
    raise AuthError(f"token请求失败: HTTP {resp.status_code} {resp.text[:200]}")
  return resp.json()


def exchange_authorization_code(as_metadata: dict, code: str, redirect_uri: str,
                                client_id, code_verifier: str, resource=None,
                                client_secret=None) -> dict:
  """授权码换取 token"""
  form = {
      "grant_type": "authorization_code",
      "code": code,
      "redirect_uri": redirect_uri,
      "client_id": client_id,
      "code_verifier": code_verifier,
  }
  if client_secret:
    form["client_secret"] = client_secret
  if resource:
    form["resource"] = resource
  return _token_request(as_metadata["token_endpoint"], form)


def refresh_access_token(as_metadata: dict, client_id, refresh_token: str,
                         resource=None, client_secret=None) -> dict:
  """静默刷新 token"""
  form = {
      "grant_type": "refresh_token",
      "refresh_token": refresh_token,
      "client_id": client_id,
  }
  if client_secret:
    form["client_secret"] = client_secret
  if resource:
    form["resource"] = resource
  return _token_request(as_metadata["token_endpoint"], form)


# ===== 浏览器交互授权 =====

class _OAuthCallbackHandler(BaseHTTPRequestHandler):
  """接收授权服务器重定向的本地回调"""

  def do_GET(self):  # noqa: N802
    if not self.path.startswith("/callback"):
      self.send_response(404)
      self.end_headers()
      return
    qs = parse_qs(urlparse(self.path).query)
    self.server.auth_code = qs.get("code", [None])[0]
    self.server.auth_error = qs.get("error", [None])[0]
    self.server.done.set()
    self.send_response(200)
    self.send_header("Content-Type", "text/html; charset=utf-8")
    self.end_headers()
    self.wfile.write("授权完成，请返回终端。".encode("utf-8"))

  def log_message(self, *args):
    pass


class _CallbackServer(HTTPServer):
  def __init__(self):
    super().__init__(("127.0.0.1", 0), _OAuthCallbackHandler)
    self.auth_code = None
    self.auth_error = None
    self.done = threading.Event()


def _manual_callback():
  """无浏览器回调时的兜底：手动粘贴完整回调URL"""
  try:
    raw = input("未收到浏览器回调，请粘贴授权完成后的完整回调URL: ").strip()
  except EOFError:
    return None, None
  qs = parse_qs(urlparse(raw).query)
  return qs.get("code", [None])[0], qs.get("error", [None])[0]


def build_authorization_url(endpoint: str, client_id, redirect_uri: str,
                            code_challenge: str, scope: str, state: str,
                            resource=None, client_secret=None) -> str:
  """构造 Authorization Code + PKCE 授权请求URL"""
  params = {
      "response_type": "code",
      "client_id": client_id,
      "redirect_uri": redirect_uri,
      "code_challenge": code_challenge,
      "code_challenge_method": "S256",
      "state": state,
  }
  if scope:
    params["scope"] = scope
  if resource:
    params["resource"] = resource
  return f"{endpoint}?{urlencode(params)}"


# ===== 流程编排 =====

def _discover_and_probe(server_url: str):
  """请求服务器以捕获 401 WWW-Authenticate，并完成元数据发现"""
  www_auth = None
  try:
    probe = requests.get(server_url, timeout=10)
    if probe.status_code == 401:
      www_auth = probe.headers.get("WWW-Authenticate")
  except Exception:
    pass
  return discover_auth_metadata(server_url, www_auth)


def _resolve_client(as_metadata: dict, redirect_uri: str,
                    configured_client_id=None) -> str | None:
  """双策略解析 client_id：优先动态注册，回退配置预注册"""
  if as_metadata.get("registration_endpoint"):
    registered = dynamic_register(as_metadata, [redirect_uri])
    if registered:
      return registered["client_id"]
  return configured_client_id or None


def authorize(server_name: str, server_url: str, client_id=None,
              client_secret=None, scopes=None, tokens_dir=None) -> dict:
  """完整交互式授权：发现→注册→PKCE授权码→换取token→持久化。

  仅由 REPL /mcp login 调用；返回持久化的 token 数据。
  """
  resource_md, as_md = _discover_and_probe(server_url)
  if not as_md or not as_md.get("authorization_endpoint"):
    raise AuthError("无法发现授权服务器元数据，该服务器可能不支持OAuth")

  server = _CallbackServer()
  redirect_uri = f"http://127.0.0.1:{server.server_address[1]}/callback"
  resolved_client_id = _resolve_client(as_md, redirect_uri, client_id)
  if not resolved_client_id:
    raise AuthError("动态客户端注册失败且未配置预注册 client_id")

  scope = scopes or " ".join(as_md.get("scopes_supported") or [])
  verifier, challenge = create_pkce_pair()
  state = secrets.token_urlsafe(16)
  auth_url = build_authorization_url(
      as_md["authorization_endpoint"], resolved_client_id, redirect_uri,
      challenge, scope, state,
      resource=(resource_md or {}).get("resource"),
      client_secret=client_secret,
  )

  thread = threading.Thread(target=server.serve_forever, daemon=True)
  thread.start()
  print(f"等待浏览器授权完成（回调地址: {redirect_uri}，超时{CALLBACK_TIMEOUT}秒）...")
  webbrowser.open(auth_url)
  server.done.wait(CALLBACK_TIMEOUT)
  server.shutdown()
  server.server_close()

  code, error = server.auth_code, server.auth_error
  if not code and not error:
    code, error = _manual_callback()
  if error:
    raise AuthError(f"授权被拒绝: {error}")
  if not code:
    raise AuthError("未获取到授权码")

  resource = (resource_md or {}).get("resource") or server_url
  token_resp = exchange_authorization_code(
      as_md, code, redirect_uri, resolved_client_id, verifier,
      resource=resource, client_secret=client_secret,
  )
  saved = _build_saved_token(token_resp, client_id=resolved_client_id,
                             as_metadata=as_md, resource=resource)
  TokenStore(tokens_dir).save(server_name, saved)
  return saved


def ensure_token(server_name: str, tokens_dir=None) -> str:
  """静默获取有效 access_token：缓存命中直接返回，过期则刷新。

  无 token 或刷新失败抛 AuthRequiredError，由上层转为 auth_required 结果。
  """
  store = TokenStore(tokens_dir)
  saved = store.load(server_name)
  if saved and saved.get("access_token") \
      and saved.get("expires_at", 0) > time.time() + TOKEN_EXPIRY_MARGIN:
    return saved["access_token"]

  if saved and saved.get("refresh_token"):
    try:
      token_resp = refresh_access_token(
          saved.get("as_metadata") or {}, saved.get("client_id"),
          saved["refresh_token"], resource=saved.get("resource"),
      )
    except AuthError:
      token_resp = None
    if token_resp and token_resp.get("access_token"):
      data = _build_saved_token(
          token_resp, client_id=saved.get("client_id"),
          as_metadata=saved.get("as_metadata") or {},
          resource=saved.get("resource"), old_refresh=saved.get("refresh_token"),
      )
      store.save(server_name, data)
      return data["access_token"]

  raise AuthRequiredError(
      f"MCP服务 {server_name} 需要认证，请先执行 /mcp login {server_name}")
