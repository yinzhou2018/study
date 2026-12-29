"""MCP 工具经 ToolGateway 执行的分流测试：白名单、免音区校验、原有规则不受影响"""

import unittest

from mcp_manager import MCPManager
from tool_gateway import ToolGateway
from toolset_manager import ToolsetManager


class FakeMCPManager(MCPManager):
  """模拟MCP管理器，仅记录调用"""

  def __init__(self):
    self.calls = []

  def call_tool_by_name(self, tool_name, arguments):
    self.calls.append((tool_name, arguments))
    return {"status": "success", "message": "mcp结果", "data": "mcp结果"}


def _build_gateway(mcp_manager):
  """构造已激活 mcp:demo 工具集的网关"""
  ts = ToolsetManager()
  ts.register_external_toolsets({
      "mcp:demo": {"name": "MCP·demo", "description": "[MCP/stdio] demo",
                   "tools": None}
  })
  ts.set_toolset_provider(lambda tid: [{
      "type": "function",
      "function": {
          "name": "mcp__demo__echo",
          "description": "回显",
          "parameters": {"type": "object", "properties": {}}
      }
  }])
  ts.load_toolsets(["mcp:demo"])
  return ToolGateway(ts, mcp_manager=mcp_manager)


class TestMcpGateway(unittest.TestCase):

  def test_mcp_tool_executed_via_manager(self):
    fake = FakeMCPManager()
    gateway = _build_gateway(fake)
    result = gateway.execute("mcp__demo__echo", {"text": "hi"})
    self.assertEqual(result["status"], "success")
    self.assertEqual(fake.calls, [("mcp__demo__echo", {"text": "hi"})])

  def test_mcp_tool_free_of_zone_permission(self):
    """MCP工具不受音区权限约束：非主驾音区也可调用"""
    fake = FakeMCPManager()
    gateway = _build_gateway(fake)
    result = gateway.execute("mcp__demo__echo", {}, requesting_zone="rear_right")
    self.assertEqual(result["status"], "success")

  def test_mcp_tool_requires_whitelist(self):
    """未激活的MCP工具集内的工具不通过白名单"""
    fake = FakeMCPManager()
    gateway = _build_gateway(fake)
    result = gateway.execute("mcp__other__echo", {}, requesting_zone="front_left")
    self.assertEqual(result["status"], "failed")
    self.assertIn("白名单", result["message"])
    self.assertEqual(fake.calls, [])

  def test_mcp_disabled_returns_failed(self):
    fake = FakeMCPManager()
    gateway = _build_gateway(fake)
    gateway.mcp_manager = None
    result = gateway.execute("mcp__demo__echo", {}, requesting_zone="front_left")
    self.assertEqual(result["status"], "failed")
    self.assertEqual(result["message"], "MCP能力未启用")

  def test_driver_only_tools_still_zone_restricted(self):
    """车载工具的音区权限规则不受MCP分流影响"""
    fake = FakeMCPManager()
    gateway = _build_gateway(fake)
    result = gateway.execute("ctrl_door_lock", {"status": "lock"},
                             requesting_zone="rear_left")
    self.assertEqual(result["status"], "failed")
    self.assertEqual(fake.calls, [])


if __name__ == "__main__":
  unittest.main()
