"""支付路由 Agent 的大脑。

两种模式（沿用 travel-agent 验证过的架构）：
  api  ：LLM 自己决定调哪些工具，按费率/限额/卡组织做路由决策。
  mock ：规则版先看事实再决策，作为评估基线。

支付场景特有的合规闸门：
  1. 没调 find_candidates 不许输出「推荐通道 + 费率」——否则数字是模型编的。
  2. 没调 build_iso8583 不许声称「已生成报文」。
  金融场景里编一个费率或报文字段，比旅游场景编个景点严重得多。
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from .tools import (
    MCC_TABLE,
    TOOL_SCHEMAS,
    build_iso8583,
    call_tool,
    calculate_fee,
    check_channel_support,
    find_candidates,
    get_mcc_rate,
)

# 输出「路由结论」前必须调过的工具。这是硬闸门，不靠 prompt 自觉。
REQUIRED_TOOLS = {"find_candidates", "calculate_fee", "build_iso8583"}

SYSTEM_PROMPT = """你是一个资深的支付收单路由专家，熟悉 ISO 8583 报文与多收单机构接入。

工作流程（严格按顺序）：
1. 调用 get_mcc_rate 确认商户类别费率档；调用 find_candidates 并把用户指定的 strategy 原样传入，拿到按该策略排序的候选与期望成本。
2. 分析候选：先过合规（状态正常/支持卡组织/不超单笔限额/不超单日累计/MCC 不黑名单），再按用户策略取舍：cost_first 看手续费最低、success_first 看成功率最高、balanced 看期望成本最低。find_candidates 返回的候选已按日累计过滤并按策略排好序，被驳回的通道要写明原因（单笔合规但日累计超限也是驳回）。
3. 注意封顶类商户（房产/汽车）：必须选 supports_capped 的通道，否则手续费会爆。
4. 调用 calculate_fee 精确核算选定通道的手续费。
5. 调用 build_iso8583 构造请求报文（工具会自动脱敏卡号）。
6. 输出 Markdown 报告。

输出格式（严格按此结构）：
## 交易摘要
## 路由决策  （表格：候选通道 | 手续费 | 状态 | 驳回/入选原因）
## 推荐结论  （主通道 + 备选通道 + 理由 + 手续费）
## ISO 8583 请求报文  （MTI、位图、关键字段表）
## 风险提示

规则：
- 输出前必须确认 find_candidates、calculate_fee、build_iso8583 都调用过；没调就不许输出费率和报文字段。
- 手续费数字只能来自工具返回值，不许自己算、不许估算。
- 路由策略必须使用用户在输入里指定的值（cost_first / success_first / balanced），不许自行更换。
- 不要编造工具没返回的通道、费率、限额、字段值。
- 金额用 ¥；费率用百分比。
- 直接输出报告，不要写"好的""我来帮你"之类的客套话。
"""


def _safe_trace_args(args: dict[str, Any]) -> dict[str, Any]:
    """trace 落盘前脱敏敏感字段。

    坑：工具调用本身需要完整卡号（构造报文用），但 trace 会写进日志、
    Web 响应和 eval 报告——那里出现明文 PAN 就是合规事故。
    只脱敏 trace 的副本，不碰真正传给工具的 args。
    """
    safe = dict(args)
    for key in ("card_no", "card_number", "pan", "card"):
        value = safe.get(key)
        if isinstance(value, str) and "*" not in value:
            digits = "".join(c for c in value if c.isdigit())
            if len(digits) >= 10:
                safe[key] = digits[:6] + "*" * (len(digits) - 10) + digits[-4:]
    return safe


def _load_env() -> None:
    """标准库读 .env，不依赖 python-dotenv（环境里装不上）。"""
    env_path = Path(__file__).resolve().parent / ".env"
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


class PaymentAgent:
    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        max_rounds: int = 10,
        force_mock: bool = False,
    ) -> None:
        _load_env()
        self.api_key = api_key or (None if force_mock else os.getenv("OPENAI_API_KEY"))
        self.base_url = base_url or os.getenv("OPENAI_BASE_URL")
        self.model = model or os.getenv("OPENAI_MODEL", "gpt-4o-mini")
        self.max_rounds = max_rounds
        self.client = None
        self.trace: list[str] = []

        if self.api_key:
            try:
                from openai import OpenAI
            except ImportError as exc:
                raise RuntimeError(
                    "已配置 API key，但缺少 openai 包。先执行 pip install -r requirements.txt"
                ) from exc
            kwargs: dict[str, Any] = {"api_key": self.api_key}
            if self.base_url:
                kwargs["base_url"] = self.base_url
            self.client = OpenAI(**kwargs)

    @property
    def mode(self) -> str:
        return "api" if self.client else "mock"

    # ------------------------------------------------------------------
    # API 模式：Function Calling 工具循环
    # ------------------------------------------------------------------
    def _llm_plan(
        self,
        mcc: str,
        card_scheme: str,
        amount: float,
        txn_type: str,
        card_no: str,
        daily_used: float = 0,
        strategy: str = "balanced",
    ) -> str:
        assert self.client is not None
        user_input = (
            f"商户类别码 MCC：{mcc}\n卡组织：{card_scheme}\n交易金额：¥{amount}\n"
            f"交易类型：{txn_type}\n卡号：{card_no}\n当日已累计交易额：¥{daily_used}\n"
            f"路由策略：{strategy}\n\n"
            "请查工具后给出路由决策报告。"
        )
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_input},
        ]
        called_tools: set[str] = set()
        nudged = False

        for round_no in range(1, self.max_rounds + 1):
            response = self.client.chat.completions.create(
                model=self.model,
                messages=messages,
                tools=TOOL_SCHEMAS,
                tool_choice="auto",
            )
            message = response.choices[0].message

            if not message.tool_calls:
                # 硬闸门：模型想收尾，先查必需工具齐不齐。
                missing = REQUIRED_TOOLS - called_tools
                if missing and not nudged:
                    nudged = True
                    self.trace.append(f"合规校验：缺少 {', '.join(sorted(missing))}，打回补调")
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                "输出未通过合规检查，你还缺这些工具调用："
                                f"{', '.join(sorted(missing))}。\n"
                                "请先调用缺失工具，拿到真实结果后再输出。"
                                "手续费和报文字段只能来自工具，不许自己编。"
                            ),
                        }
                    )
                    continue
                final_text = message.content or "（模型没有返回内容）"
                # 幻觉检测：正文里出现 16-19 位连续数字才算可疑。
                # 坑：DE42 商户号 15 位、DE12 时间 6 位都是合法字段，
                # 用 \d{15,19} 一刀切会把正常报文误报成卡号泄露。
                body_lines = [l for l in final_text.splitlines() if not l.startswith("|")]
                body = "\n".join(body_lines)
                if re.search(r"(?<![\d*])\d{16,19}(?![\d*])", body):
                    self.trace.append("幻觉/合规提示：正文疑似出现完整卡号，请人工核对脱敏")
                return final_text

            # 坑：assistant 消息整个 append，只存 content 会丢 tool_calls 触发协议错
            messages.append(message)
            for call in message.tool_calls:
                called_tools.add(call.function.name)
                args = json.loads(call.function.arguments or "{}")
                result = call_tool(call.function.name, args)
                payload = json.dumps(result, ensure_ascii=False, default=str)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.id,
                        "content": payload,
                    }
                )
                # 坑：trace 会写进日志/Web 响应/eval 报告，明文 PAN 不能落盘。
                # 工具调用本身仍收到完整卡号，只脱敏记录用的副本。
                self.trace.append(
                    f"第{round_no}轮 · {call.function.name}({json.dumps(_safe_trace_args(args), ensure_ascii=False)})"
                )

        return "达到最大工具轮次仍未产出结论，请简化条件后重试。"

    # ------------------------------------------------------------------
    # Mock 模式：规则决策，作为评估基线
    # ------------------------------------------------------------------
    def mock_plan(
        self,
        mcc: str,
        card_scheme: str,
        amount: float,
        txn_type: str,
        card_no: str,
        daily_used: float = 0,
        strategy: str = "balanced",
    ) -> str:
        #获取行业费率
        mcc_info = get_mcc_rate(mcc)
        if "error" in mcc_info:
            return f"MCC 错误：{mcc_info['error']}"

        #筛出所有可用通道及手续费（日累计参与筛选，按策略排序）
        candidates_result = find_candidates(card_scheme, mcc, amount, daily_used, strategy)
        if "error" in candidates_result:
            return f"路由策略错误：{candidates_result['error']}"
        candidates = candidates_result["candidates"]
        mcc_name = mcc_info["name"]
        expected_by_id = {c["channel_id"]: c["expected_cost"] for c in candidates}

        lines: list[str] = []
        lines.append(f"# 支付路由报告（{mcc_name} · ¥{amount} · {card_scheme}）")
        lines.append("")
        lines.append(f"> 交易类型：{txn_type} ｜ 策略：{strategy} ｜ 模式：规则路由（mock）")
        lines.append("")

        lines.append("## 交易摘要")
        lines.append("")
        lines.append(f"- MCC：{mcc}（{mcc_name}，{mcc_info['category']} 档）")
        lines.append(f"- 卡组织：{card_scheme} ｜ 金额：¥{amount:,.2f}")
        lines.append(f"- 当日已累计：¥{daily_used:,.2f} ｜ 含本笔合计：¥{daily_used + amount:,.2f}")
        lines.append("")

        lines.append("## 路由决策")
        lines.append("")
        lines.append("| 候选通道 | 手续费 | 成功率 | 结算 | 期望成本 | 判定 |")
        lines.append("|---|---|---|---|---|---|")

        # 列出所有通道的判定，包括被驳回的（体现"为什么没选它"）
        from .tools import CHANNELS

        for cid, ch in CHANNELS.items():
            support = check_channel_support(cid, card_scheme, mcc, amount, daily_used)
            if support["supported"]:
                fee = calculate_fee(cid, mcc, amount)["fee"]
                line = (
                    f"| {ch['name']} | ¥{fee} | {ch['success_rate']:.1%} | {ch['settlement']} "
                    f"| ¥{expected_by_id.get(cid, 0):.2f} | 入选 |"
                )
            else:
                line = (
                    f"| {ch['name']} | — | {ch['success_rate']:.1%} | {ch['settlement']} "
                    f"| — | 驳回：{'；'.join(support['reasons'])} |"
                )
            lines.append(line)
        lines.append("")

        if not candidates:
            lines.append("**无可维护通道**：所有通道均被驳回，本笔交易无法路由。")
            return "\n".join(lines)

        primary = candidates[0]
        fee_detail = calculate_fee(primary["channel_id"], mcc, amount)
        backup = candidates[1] if len(candidates) > 1 else None

        lines.append("## 推荐结论")
        lines.append("")
        strategy_label = {
            "cost_first": "手续费优先",
            "success_first": "成功率优先",
            "balanced": "期望成本优先",
        }.get(strategy, strategy)
        lines.append(f"- 路由策略：**{strategy_label}（{strategy}）**，按候选表排序取第一位。")
        lines.append(
            f"- **主通道：{primary['name']}**，手续费 ¥{fee_detail['fee']}"
            f"（{fee_detail['mcc_category']} 档，费率 {fee_detail['channel_rate']:.2%}"
            + (f" × 系数 {fee_detail['rate_factor']}" if fee_detail["rate_factor"] != 1 else "")
            + (f"，封顶 ¥{fee_detail['cap']}" if fee_detail["cap"] else "")
            + f"），成功率 {primary['success_rate']:.1%}，结算 {primary['settlement']}，"
            f"期望成本 ¥{primary['expected_cost']:.2f}。"
        )
        if backup:
            lines.append(f"- **备选：{backup['name']}**，手续费 ¥{backup['fee']}，成功率 {backup['success_rate']:.1%}。")
        if mcc_info["category"] == "capped":
            capped_ok = [c for c in candidates if CHANNELS[c["channel_id"]]["supports_capped"]]
            if not capped_ok:
                lines.append("- ⚠ 封顶类商户但无支持封顶计费的可用通道，手续费按标准比例计，成本偏高。")
        lines.append("")

        msg = build_iso8583(txn_type, amount, mcc, card_no, primary["channel_id"])
        lines.append("## ISO 8583 请求报文")
        lines.append("")
        lines.append(f"- MTI：{msg['mti']} ｜ 位图：{msg['bitmap_hex']} ｜ 字段数：{msg['field_count']}")
        lines.append("")
        lines.append("| DE | 字段 | 格式 | 值 |")
        lines.append("|---|---|---|---|")
        for f in msg["fields"]:
            lines.append(f"| {f['de']} | {f['name']} | {f['format']} | {f['value']} |")
        lines.append("")

        lines.append("## 风险提示")
        lines.append("")
        lines.append(f"- {primary['note']}")
        lines.append("- 卡号与二磁道已脱敏（DE2/DE35），DE4 金额单位为分。")
        lines.append("- 费率为演示数据，生产环境必须按收单机构实际协议核对。")
        lines.append("")

        return "\n".join(lines)

    def plan(
        self,
        mcc: str,
        card_scheme: str,
        amount: float,
        txn_type: str = "purchase",
        card_no: str = "6222021234567890123",
        daily_used: float = 0,
        strategy: str = "balanced",
    ) -> str:
        if not self.client:
            return self.mock_plan(
                mcc, card_scheme, amount, txn_type, card_no, daily_used, strategy
            )
        return self._llm_plan(
            mcc, card_scheme, amount, txn_type, card_no, daily_used, strategy
        )
