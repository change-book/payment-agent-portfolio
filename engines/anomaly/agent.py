"""交易异常排查 Copilot 的大脑。

两种模式（沿用前两个项目验证过的架构）：
  api  ：LLM 自己决定查哪些工具，按事实做根因排序。
  mock ：规则版先看事实再归因，作为评估基线。

排查场景特有的合规闸门：
  1. 没调 lookup_response_code 不许说「响应码含义」。
  2. 没调 parse_iso8583 不许声称「已核对报文」。
  金融排障里编一个码义或字段值，会直接把排查带偏——比旅游场景编景点严重得多。
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from .tools import (
    CATEGORY_CN,
    RESPONSE_CODES,
    TOOL_SCHEMAS,
    analyze_anomaly,
    call_tool,
    check_channel_status,
    check_reconciliation,
    find_similar_cases,
    lookup_response_code,
    parse_iso8583,
)

# 输出「根因结论」前必须调过的工具。硬闸门，不靠 prompt 自觉。
REQUIRED_TOOLS = {"lookup_response_code", "parse_iso8583"}

SYSTEM_PROMPT = """你是一名资深支付收单排障专家，熟悉 ISO 8583 报文、DE39 响应码和收单机构的排障流程。

工作流程（严格按顺序）：
1. 调 lookup_response_code 查响应码含义、归因类别、常见原因和是否允许重试。
2. 调 parse_iso8583 解析报文关键字段，拿到交易画像（MTI/金额/TRACE/机构/输入方式）。
3. 调 analyze_anomaly 做字段一致性检查。若有 FAIL，这往往是硬证据，根因排序要靠前。
4. 超时/系统故障/对账类问题，或通道处于降级/维护时，调 check_channel_status。
5. 调 find_similar_cases 查同码历史案例，借别人踩过的坑佐证。
6. 有 TRACE 就调 check_reconciliation 查流水与清算状态，识别单边账。
7. 输出 Markdown 排查报告。

输出格式（严格按此结构，便于自动评估）：
## 交易画像  （表格：项目 | 值）
## 响应码解读  （码义、归因类别、常见原因、是否可重试）
## 字段一致性检查  （表格：检查项 | 结果 | 说明）
## 根因排序  （按可能性从高到低，每条注明依据来自哪个工具）
## 排查步骤  （可执行的具体动作，按顺序编号）
## 通道与对账  （通道状态、最近事件、流水/清算状态）
## 历史案例参考  （案例号 + 根因 + 处置）
## 处置建议  （最终结论：能否重试、是否需要冲正、是否需要升级给机构）

规则：
- 输出前必须确认 lookup_response_code 和 parse_iso8583 都调用过；没调就不许下根因结论。
- 码义、原因、动作只能来自工具返回值，不许凭记忆编。
- 不要编造工具没给的授权号、冲正流水号、故障时间。
- 卡号必须脱敏，输出里不许出现完整 PAN。
- 排查类结论要区分「事实」（工具返回）和「推断」（你的判断）。
- 直接输出报告，不要写"好的""我来帮你"之类的客套话。
"""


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


class CopilotAgent:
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
        code: str,
        fields: dict[str, Any],
        claimed_scheme: str,
        channel_id: str,
    ) -> str:
        assert self.client is not None
        user_input = (
            f"DE39 响应码：{code}\n声明卡组织：{claimed_scheme}\n收单通道：{channel_id}\n"
            f"8583 字段：{json.dumps(fields, ensure_ascii=False)}\n\n"
            "请查工具后输出交易异常排查报告。"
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
                                "请先调用缺失工具，拿到真实结果后再输出根因结论。"
                                "响应码含义和报文字段只能来自工具，不许自己编。"
                            ),
                        }
                    )
                    continue
                final_text = message.content or "（模型没有返回内容）"
                # 幻觉检测：正文里出现 16-19 位连续数字才算可疑。
                # 坑：DE42 商户号 15 位、TRACE 6 位、授权号 6 位都是合法字段，
                # 用 \d{15,19} 一刀切会误报。只看非表格行。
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
                self.trace.append(
                    f"第{round_no}轮 · {call.function.name}({json.dumps(args, ensure_ascii=False)})"
                )

        return "达到最大工具轮次仍未产出结论，请简化条件后重试。"

    # ------------------------------------------------------------------
    # Mock 模式：规则归因，作为评估基线
    # ------------------------------------------------------------------
    def mock_plan(
        self,
        code: str,
        fields: dict[str, Any],
        claimed_scheme: str = "UnionPay",
        channel_id: str = "unionpay",
    ) -> str:
        # 先查事实，再下结论。trace 里留痕，方便和 api 模式对照。
        code_info = lookup_response_code(code)
        if "error" in code_info:
            return f"响应码错误：{code_info['error']}。可用码：{code_info.get('hint', '')}"

        parsed = parse_iso8583(fields)
        profile = parsed["profile"]
        anomaly = analyze_anomaly(fields, claimed_scheme)
        channel = check_channel_status(channel_id)
        cases = find_similar_cases(code)
        trace_no = profile.get("trace")
        recon = None
        if trace_no:
            candidate = check_reconciliation(trace_no, profile["amount_yuan"] or 0)
            if "error" not in candidate:
                recon = candidate
        for name, args in (
            ("lookup_response_code", {"code": code}),
            ("parse_iso8583", {"fields": fields}),
            ("analyze_anomaly", {"fields": fields, "claimed_scheme": claimed_scheme}),
            ("check_channel_status", {"channel_id": channel_id}),
            ("find_similar_cases", {"code": code}),
        ):
            self.trace.append(f"mock · {name}({json.dumps(args, ensure_ascii=False)[:120]})")
        if recon:
            self.trace.append(f"mock · check_reconciliation({{'trace_no': '{trace_no}'}})")

        lines: list[str] = []
        lines.append(f"# 交易异常排查报告（响应码 {code_info['code']} · TRACE {trace_no or '缺失'}）")
        lines.append("")
        lines.append(f"> 归因类别：{code_info['category_cn']} ｜ 模式：规则排查（mock）")
        lines.append("")

        # 1. 交易画像
        lines.append("## 交易画像")
        lines.append("")
        lines.append("| 项目 | 值 |")
        lines.append("|---|---|")
        rows = [
            ("MTI", f"{profile['mti']['code']}（{profile['mti']['name']}）" if profile["mti"] else "缺失"),
            ("处理码", f"{profile['processing_code']}（{profile['processing_name']}）" if profile["processing_code"] else "缺失"),
            ("交易金额", f"¥{profile['amount_yuan']:,.2f}" if profile["amount_yuan"] is not None else "缺失/格式错误"),
            ("交易币种", profile["currency"] or "缺失"),
            ("MCC", profile["mcc"] or "缺失"),
            ("TRACE", trace_no or "缺失"),
            ("交易日期时间", profile["datetime"] or "缺失"),
            ("卡号", profile["pan_masked"] or "缺失"),
            ("声明卡组织", claimed_scheme),
            ("输入方式", f"{profile['input_mode']['code']}（{profile['input_mode']['name']}）" if profile["input_mode"] else "缺失"),
            ("收单机构代码", profile["acquirer_id"] or "缺失"),
            ("发卡机构代码", profile["issuer_id"] or "缺失"),
            ("授权号", profile["auth_code"] or "无"),
            ("终端号", profile["terminal_id"] or "缺失"),
            ("商户号", profile["merchant_id"] or "缺失"),
        ]
        for k, v in rows:
            lines.append(f"| {k} | {v} |")
        lines.append("")

        # 2. 响应码解读
        lines.append("## 响应码解读")
        lines.append("")
        lines.append(f"- **{code_info['code']} {code_info['meaning']}**，归因类别：{code_info['category_cn']}")
        lines.append("- 常见原因：")
        for cause in code_info["causes"]:
            lines.append(f"  - {cause}")
        lines.append("- 建议动作：")
        for action in code_info["actions"]:
            lines.append(f"  - {action}")
        lines.append(f"- 是否允许直接重试：{'是' if code_info['retry_allowed'] else '否'}")
        lines.append("")

        # 3. 字段一致性检查
        lines.append("## 字段一致性检查")
        lines.append("")
        lines.append(f"风险等级：**{anomaly['risk_level']}**（FAIL {anomaly['fail_count']} 项，WARN {anomaly['warn_count']} 项）")
        lines.append("")
        lines.append("| 检查项 | 结果 | 说明 |")
        lines.append("|---|---|---|")
        for c in anomaly["checks"]:
            lines.append(f"| {c['name']} | {c['status']} | {c['detail']} |")
        lines.append("")

        # 4. 根因排序：硬证据优先，其次码义归因，再叠加通道/对账线索
        lines.append("## 根因排序")
        lines.append("")
        rank = 1
        # 脱敏类问题属于数据合规，不是这笔交易失败的直接原因。
        # 若不降权，BIN 不符（真正的失败原因）会被 PAN 明文挤到后面。
        suspects = sorted(
            anomaly["suspects"],
            key=lambda s: 1 if ("脱敏" in s or "明文" in s) else 0,
        )
        for suspect in suspects:
            tag = "数据合规" if "脱敏" in suspect else ("报文/数据问题" if "MTI" in suspect or "金额" in suspect else "卡/路由问题")
            lines.append(f"{rank}. **[{tag}]** {suspect}（依据：analyze_anomaly）")
            rank += 1

        for cause in code_info["causes"]:
            if cause == "无异常":
                continue
            lines.append(
                f"{rank}. **[{code_info['category_cn']}]** {cause}（依据：lookup_response_code）"
            )
            rank += 1

        if "error" not in channel and channel["status"] != "normal":
            if code_info["category"] in {"network", "card"} or code_info["code"] in {"80", "91", "96"}:
                lines.append(
                    f"{rank}. **[通道侧]** 通道 {channel['name']} 当前状态 {channel['status']}，"
                    f"负载 {channel['current_load']:.0%}（依据：check_channel_status）"
                )
                rank += 1
        if recon and recon.get("is_side_ledger"):
            lines.append(
                f"{rank}. **[资金风险]** TRACE {trace_no} 已扣款但清算在途，存在单边账（依据：check_reconciliation）"
            )
            rank += 1
        if rank == 1:
            lines.append("1. **无明确根因线索**：字段检查通过，按响应码归因处理。")
        lines.append("")

        # 5. 排查步骤
        lines.append("## 排查步骤")
        lines.append("")
        step = 1
        if trace_no:
            lines.append(f"{step}. 用 TRACE {trace_no} 在流水系统查原始交易，确认扣款与回执状态。")
            step += 1
        category_steps = {
            "issuer": ["联系发卡行核对卡片状态与可用额度", "核对是否存在未完成预授权占用额度", "提示持卡人换卡或开通对应交易功能"],
            "acquirer": ["核对 DE42 商户号与 DE41 终端号的登记状态", "联系收单机构确认商户功能是否开通", "核对机构侧 MCC 与终端绑定关系"],
            "network": ["查通道状态与维护窗口，确认是否批量故障", "对比同通道其他商户失败率", "确认故障范围后切备用通道并公告"],
            "format": ["按机构报文规范逐字段核对长度与格式", "重点核对 DE0 MTI、DE3 处理码、DE4 金额", "复现报文并比对机构回包"],
            "card": ["核对卡 BIN、卡组织与卡片有效期", "检查是否发生 IC 卡降级交易", "停止连续重试，联系发卡行确认卡片状态"],
            "success": ["确认商户是否正确展示成功结果", "核对清算文件"],
        }
        for action in category_steps.get(code_info["category"], []):
            lines.append(f"{step}. {action}")
            step += 1
        for warning in anomaly["warnings"]:
            if "手工输入" in warning:
                lines.append(f"{step}. 输入方式为手工输入卡号，核对是否发生 IC 卡降级并检查终端读卡器。")
                step += 1
        if recon and recon.get("is_side_ledger"):
            lines.append(f"{step}. 单边账已确认：发起冲正，不要直接重试（避免重复扣款）。")
            step += 1
        elif not code_info["retry_allowed"]:
            lines.append(f"{step}. 本码不允许盲目重试，先完成上述定位再决定后续动作。")
            step += 1
        else:
            lines.append(f"{step}. 故障排除后可按原 TRACE 重试；重试必须复用原 TRACE 防重复。")
            step += 1
        lines.append("")

        # 6. 通道与对账
        lines.append("## 通道与对账")
        lines.append("")
        if "error" in channel:
            lines.append(f"- 通道查询失败：{channel['error']}")
        else:
            lines.append(f"- 通道：**{channel['name']}**，状态 `{channel['status']}`，当前负载 {channel['current_load']:.0%}")
            lines.append(f"- 维护窗口：{channel['maintenance_window']}")
            for event in channel["recent_events"]:
                lines.append(f"- 最近事件：{event['time']} — {event['desc']}")
            if not channel["recent_events"]:
                lines.append("- 最近事件：无")
        if recon and "error" not in recon:
            lines.append(
                f"- 对账（TRACE {trace_no}）：流水 **{recon['payment_status']}**，清算 **{recon['settlement_status']}**，"
                f"单边账：{'是' if recon['is_side_ledger'] else '否'}"
            )
            lines.append(f"- 资金处置：{recon['action']}")
        lines.append("")

        # 7. 历史案例
        lines.append("## 历史案例参考")
        lines.append("")
        if cases["count"]:
            for case in cases["cases"]:
                lines.append(
                    f"- **{case['case_id']}**（{case['code']}）：{case['root_cause']}。"
                    f"处置：{case['action']}"
                )
        else:
            lines.append("- 案例库里暂无同码案例，建议按响应码归因和通道状态继续排查。")
        lines.append("")

        # 8. 处置建议
        lines.append("## 处置建议")
        lines.append("")
        if recon and recon.get("is_side_ledger"):
            lines.append("- **结论：存在单边账风险，优先冲正，禁止直接重试。**")
        elif anomaly["fail_count"]:
            lines.append("- **结论：字段一致性存在硬伤，先修正报文或数据，再重新发起交易。**")
        elif code_info["category"] == "network" and "error" not in channel and channel["status"] != "normal":
            lines.append("- **结论：大概率为通道侧问题，先切备用通道，再向收单机构报障。**")
        else:
            lines.append(f"- **结论：按 {code_info['category_cn']} 方向排查，优先执行上面的排查步骤。**")
        lines.append(f"- 重试策略：{'可在排除故障后重试' if code_info['retry_allowed'] else '不允许盲目重试'}")
        if anomaly["fail_count"]:
            lines.append("- 升级条件：字段检查 FAIL 项无法自行修正时，携带报文与 TRACE 联系收单机构。")
        lines.append("- 说明：响应码、通道事件与案例均为演示数据；生产环境须接入机构实际错误码表与流水系统。")
        lines.append("")

        return "\n".join(lines)

    def plan(
        self,
        code: str,
        fields: dict[str, Any],
        claimed_scheme: str = "UnionPay",
        channel_id: str = "unionpay",
    ) -> str:
        if not self.client:
            return self.mock_plan(code, fields, claimed_scheme, channel_id)
        return self._llm_plan(code, fields, claimed_scheme, channel_id)
