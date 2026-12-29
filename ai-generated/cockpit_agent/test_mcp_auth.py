"""mcp_auth 单元测试：PKCE、token存储、元数据发现、注册、静默刷新"""

import base64
import hashlib
import os
import tempfile
import time
import unittest
from unittest import mock

import mcp_auth
from mcp_auth import (AuthError, AuthRequiredError, TokenStore,
                      _build_saved_token, _resolve_client, _wellknown_urls,
                      build_authorization_url, create_pkce_pair,
                      discover_auth_metadata, dynamic_register, ensure_token)


class FakeResponse:
  """模拟 requests.Response"""

  def __init__(self, status_code=200, json_data=None, headers=None, text=""):
    self.status_code = status_code
    self._json = json_data if json_data is not None else {}
    self.headers = headers or {}
    self.text = text

  def json(self):
    return self._json


class TestPKCE(unittest.TestCase):

  def test_challenge_matches_verifier(self):
    verifier, challenge = create_pkce_pair()
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    expected = base64.urlsafe_b64encode(digest).decode().rstrip("=")
    self.assertEqual(challenge, expected)

  def test_verifier_random(self):
    self.assertNotEqual(create_pkce_pair()[0], create_pkce_pair()[0])


class TestTokenStore(unittest.TestCase):

  def setUp(self):
    self.tmpdir = tempfile.mkdtemp()
    self.store = TokenStore(self.tmpdir)

  def test_save_load_roundtrip(self):
    self.store.save("demo", {"access_token": "tok", "expires_at": 1})
    self.assertEqual(self.store.load("demo")["access_token"], "tok")

  def test_save_sets_permission_600(self):
    self.store.save("demo", {"access_token": "tok"})
    mode = os.stat(self.store._path("demo")).st_mode & 0o777
    self.assertEqual(mode, 0o600)

  def test_load_missing_returns_none(self):
    self.assertIsNone(self.store.load("not_exists"))

  def test_clear_removes_file(self):
    self.store.save("demo", {"access_token": "tok"})
    self.store.clear("demo")
    self.assertIsNone(self.store.load("demo"))


class TestWellknownUrls(unittest.TestCase):

  def test_with_path_prefers_path_variant(self):
    urls = _wellknown_urls("https://mcp.example.com/sub/mcp", "oauth-foo")
    self.assertEqual(urls, [
        "https://mcp.example.com/.well-known/oauth-foo/sub/mcp",
        "https://mcp.example.com/.well-known/oauth-foo",
    ])

  def test_root_url_single_candidate(self):
    urls = _wellknown_urls("https://mcp.example.com", "oauth-bar")
    self.assertEqual(urls, ["https://mcp.example.com/.well-known/oauth-bar"])


class TestDiscoverAuthMetadata(unittest.TestCase):

  def test_via_www_authenticate_chain(self):
    """401 → resource metadata → authorization_servers → AS metadata"""
    resource_md = {"resource": "https://mcp.example.com/",
                   "authorization_servers": ["https://auth.example.com"]}
    as_md = {"authorization_endpoint": "https://auth.example.com/authorize",
             "token_endpoint": "https://auth.example.com/token"}

    def fake_get(url, timeout=None):
      if url == "https://mcp.example.com/mcp":
        return FakeResponse(401, headers={
            "WWW-Authenticate": 'Bearer resource_metadata="https://mcp.example.com/.well-known/oauth-protected-resource/mcp"'})
      if url == "https://mcp.example.com/.well-known/oauth-protected-resource/mcp":
        return FakeResponse(200, resource_md)
      if url == "https://auth.example.com/.well-known/oauth-authorization-server":
        return FakeResponse(200, as_md)
      return FakeResponse(404)

    with mock.patch.object(mcp_auth.requests, "get", side_effect=fake_get):
      r_md, a_md = discover_auth_metadata("https://mcp.example.com/mcp")
    self.assertEqual(r_md["resource"], "https://mcp.example.com/")
    self.assertEqual(a_md["token_endpoint"], "https://auth.example.com/token")

  def test_fallback_direct_as_metadata(self):
    """旧版服务器：无 resource metadata，直接探测 AS metadata"""
    as_md = {"authorization_endpoint": "https://mcp.example.com/authorize",
             "token_endpoint": "https://mcp.example.com/token"}

    def fake_get(url, timeout=None):
      if url == "https://mcp.example.com/.well-known/oauth-protected-resource":
        return FakeResponse(404)
      if url == "https://mcp.example.com/.well-known/oauth-authorization-server":
        return FakeResponse(200, as_md)
      return FakeResponse(404)

    with mock.patch.object(mcp_auth.requests, "get", side_effect=fake_get):
      r_md, a_md = discover_auth_metadata("https://mcp.example.com/mcp")
    self.assertIsNone(r_md)
    self.assertEqual(a_md["token_endpoint"], "https://mcp.example.com/token")

  def test_no_metadata_returns_none_pair(self):
    with mock.patch.object(mcp_auth.requests, "get",
                           return_value=FakeResponse(404)):
      r_md, a_md = discover_auth_metadata("https://mcp.example.com/mcp")
    self.assertIsNone(r_md)
    self.assertIsNone(a_md)


class TestDynamicRegister(unittest.TestCase):

  def test_register_success(self):
    as_md = {"registration_endpoint": "https://auth.example.com/register"}

    def fake_post(url, json=None, timeout=None):
      self.assertEqual(json["grant_types"], ["authorization_code", "refresh_token"])
      return FakeResponse(201, {"client_id": "cid-123"})

    with mock.patch.object(mcp_auth.requests, "post", side_effect=fake_post):
      result = dynamic_register(as_md, ["http://127.0.0.1:1/callback"])
    self.assertEqual(result["client_id"], "cid-123")

  def test_no_registration_endpoint_returns_none(self):
    self.assertIsNone(dynamic_register({}, ["http://x/callback"]))

  def test_register_failure_returns_none(self):
    as_md = {"registration_endpoint": "https://auth.example.com/register"}
    with mock.patch.object(mcp_auth.requests, "post",
                           return_value=FakeResponse(400)):
      self.assertIsNone(dynamic_register(as_md, ["http://x/callback"]))


class TestResolveClient(unittest.TestCase):

  def test_dcr_preferred_over_configured(self):
    as_md = {"registration_endpoint": "https://auth.example.com/register"}
    with mock.patch.object(mcp_auth, "dynamic_register",
                           return_value={"client_id": "dcr-id"}):
      client_id = _resolve_client(as_md, "http://x/callback", "cfg-id")
    self.assertEqual(client_id, "dcr-id")

  def test_fallback_to_configured(self):
    with mock.patch.object(mcp_auth, "dynamic_register", return_value=None):
      client_id = _resolve_client({}, "http://x/callback", "cfg-id")
    self.assertEqual(client_id, "cfg-id")


class TestBuildAuthorizationUrl(unittest.TestCase):

  def test_contains_pkce_and_optional_params(self):
    url = build_authorization_url(
        "https://auth.example.com/authorize", "cid", "http://127.0.0.1:9/callback",
        "challenge", "read write", "state123", resource="https://mcp.example.com/")
    self.assertIn("response_type=code", url)
    self.assertIn("client_id=cid", url)
    self.assertIn("code_challenge_method=S256", url)
    self.assertIn("scope=read+write", url)
    self.assertIn("state=state123", url)
    self.assertIn("resource=", url)

  def test_omits_empty_scope_and_resource(self):
    url = build_authorization_url("https://a/authorize", "cid", "http://x/c",
                                  "challenge", "", "s")
    self.assertNotIn("scope=", url)
    self.assertNotIn("resource=", url)


class TestBuildSavedToken(unittest.TestCase):

  def test_expiry_margin_applied(self):
    before = time.time()
    data = _build_saved_token({"access_token": "t", "expires_in": 3600},
                              client_id="cid", as_metadata={}, resource="r")
    self.assertAlmostEqual(data["expires_at"], before + 3600 - 30, delta=2)

  def test_old_refresh_kept_when_missing(self):
    data = _build_saved_token({"access_token": "t", "expires_in": 60},
                              client_id="cid", as_metadata={}, resource=None,
                              old_refresh="old-rt")
    self.assertEqual(data["refresh_token"], "old-rt")


class TestEnsureToken(unittest.TestCase):

  def setUp(self):
    self.tmpdir = tempfile.mkdtemp()
    self.store = TokenStore(self.tmpdir)

  def test_valid_cache_returns_without_network(self):
    """缓存token有效时直接返回，不发起任何网络请求"""
    self.store.save("demo", {"access_token": "tok", "expires_at": time.time() + 1000})
    with mock.patch.object(mcp_auth.requests, "get",
                           side_effect=AssertionError("不应发起网络请求")):
      self.assertEqual(ensure_token("demo", tokens_dir=self.tmpdir), "tok")

  def test_expired_token_refreshed(self):
    self.store.save("demo", {
        "access_token": "expired", "refresh_token": "rt", "client_id": "cid",
        "expires_at": time.time() - 100,
        "as_metadata": {"token_endpoint": "https://auth.example.com/token"},
    })
    with mock.patch.object(mcp_auth.requests, "post",
                           return_value=FakeResponse(200, {
                               "access_token": "fresh", "expires_in": 3600,
                               "refresh_token": "rt2"})):
      token = ensure_token("demo", tokens_dir=self.tmpdir)
    self.assertEqual(token, "fresh")
    self.assertEqual(self.store.load("demo")["refresh_token"], "rt2")

  def test_refresh_failure_raises_auth_required(self):
    self.store.save("demo", {
        "access_token": "expired", "refresh_token": "rt", "client_id": "cid",
        "expires_at": time.time() - 100,
        "as_metadata": {"token_endpoint": "https://auth.example.com/token"},
    })
    with mock.patch.object(mcp_auth.requests, "post",
                           side_effect=AuthError("refresh失败")):
      with self.assertRaises(AuthRequiredError):
        ensure_token("demo", tokens_dir=self.tmpdir)

  def test_no_token_raises_auth_required(self):
    with self.assertRaises(AuthRequiredError):
      ensure_token("demo", tokens_dir=self.tmpdir)


if __name__ == "__main__":
  unittest.main()
