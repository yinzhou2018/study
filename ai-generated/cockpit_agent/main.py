import argparse
import sys

from cockpit_agent import CockpitAgent
from llm_client import OpenAICompatibleLLM
from llm_config import (DEFAULT_EFFORT, DEFAULT_PROVIDER_ID, EFFORT_MODES,
                        PROVIDERS, get_provider)
from prefs import load_prefs, resolve_pref


def run_interactive(agent):
  from cli_repl import CockpitRePL
  repl = CockpitRePL(agent)
  repl.run()


def main():
  parser = argparse.ArgumentParser(description="智能座舱车载助手")
  parser.add_argument("-i", "--interactive", action="store_true",
                      help="启动交互式对话模式")
  parser.add_argument("--effort", choices=EFFORT_MODES, default=None,
                      help="设置思考深度模式 (缺省读取上次选择,初始为 high)")
  parser.add_argument("--provider", default=None,
                      choices=list(PROVIDERS.keys()),
                      help="选择 LLM 供应商 (缺省读取上次选择)")
  parser.add_argument("--web", action="store_true",
                      help="以 Web 控制台模式运行（HTTP + SSE 流式对话）")
  parser.add_argument("--web-host", default="127.0.0.1",
                      help="Web 控制台监听地址 (默认 127.0.0.1)")
  parser.add_argument("--web-port", type=int, default=8080,
                      help="Web 控制台监听端口 (默认 8080)")
  parser.add_argument("--a2a", action="store_true",
                      help="以 A2A gRPC 服务器模式运行，接收外部 Agent 请求")
  parser.add_argument("--a2a-host", default="0.0.0.0",
                      help="A2A 服务器监听地址 (默认 0.0.0.0)")
  parser.add_argument("--a2a-port", type=int, default=50051,
                      help="A2A 服务器监听端口 (默认 50051)")
  args = parser.parse_args()

  # 优先级:命令行显式参数 > 持久化偏好 > 代码默认值
  prefs = load_prefs()
  provider = resolve_pref(args.provider, prefs, "provider",
                          set(PROVIDERS.keys()), DEFAULT_PROVIDER_ID)
  effort = resolve_pref(args.effort, prefs, "effort",
                       set(EFFORT_MODES), DEFAULT_EFFORT)

  profile = get_provider(provider)

  # A2A 服务器模式：每个对话上下文内部创建独立 agent，主线程不创建
  if args.a2a:
    from a2a_server import serve
    serve(
        host=args.a2a_host,
        port=args.a2a_port,
        llm_client=OpenAICompatibleLLM(
            base_url=profile["base_url"],
            api_key=profile["api_key"],
            model=profile["model"],
            provider_id=provider,
        ),
    )
    return

  # Web 控制台模式：每个浏览器会话经工厂创建独立 LLM 客户端，
  # 使 provider 运行期切换互不影响其它会话
  if args.web:
    from web_console import serve_web

    def llm_factory():
      return OpenAICompatibleLLM(
          base_url=profile["base_url"],
          api_key=profile["api_key"],
          model=profile["model"],
          provider_id=provider,
      )

    serve_web(
        host=args.web_host,
        port=args.web_port,
        llm_factory=llm_factory,
    )
    return

  agent = CockpitAgent(
      llm_client=OpenAICompatibleLLM(
          base_url=profile["base_url"],
          api_key=profile["api_key"],
          model=profile["model"],
          provider_id=provider,
      ),
      provider_id=provider,
  )
  agent.effort = effort

  if args.interactive:
    run_interactive(agent)
    return

  print("=" * 50)
  print("  智能座舱车载助手 Agent 演示")
  print("  特性：固定System Prompt | 工具集批量加载 | LRU淘汰 | 安全校验")
  print("=" * 50)

  # ===== 演示多轮对话 =====
  demo_queries = [
      "有点闷",
      "再放点轻音乐",
      "有点冷，把温度调高一点",
      "还能跑多远"
  ]

  for i, query in enumerate(demo_queries, 1):
    print(f"\n{'='*50}")
    print(f"用户第{i}轮: {query}")
    reply = agent.chat(query, verbose=True)
    print(f"\n助手最终回复: {reply}")

  # ===== 查看对话历史（自动保留最近 MAX_USER_TURNS 轮）=====
  print("\n" + "=" * 50)
  print("对话历史（仅保留最近20轮用户对话）")
  print(f"当前消息总数: {len(agent.messages)}")
  for i, msg in enumerate(agent.messages):
    role = msg["role"]
    content = str(msg["content"])[:80] + "..." if len(str(msg["content"])) > 80 else str(msg["content"])
    print(f"  [{role}] {content}")

  print("\n演示结束。可修改main.py中的query测试更多场景。")


if __name__ == "__main__":
  main()
