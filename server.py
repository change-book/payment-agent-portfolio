"""支付 Agent 作品集 · 统一 Web 入口（标准库实现，单端口）。

设计约束（来自发布环境）：
- 只监听 PORT 环境变量，绑定 0.0.0.0，单端口对外。
- 只上传本目录，所以两个引擎自包含在 engines/ 下，不依赖外部项目。
- 强制 mock 模式：作品集是零成本展示，绝不触发真实 LLM 调用。
- 展示层脱敏：任何进报告/轨迹的明文 PAN 一律打码后再返回。
"""

from __future__ import annotations

import html
import json
import os
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from engines.anomaly.agent import CopilotAgent
from engines.payment.agent import PaymentAgent
from engines.payment.tools import MCC_TABLE as PAYMENT_MCC
from engines.payment.tools import STRATEGIES

BASE_DIR = Path(__file__).resolve().parent
INDEX_HTML = BASE_DIR / "static" / "index.html"
PORT = int(os.getenv("PORT", "8765"))


# ----------------------------------------------------------------------
# 异常排查的预置场景（复刻自 anomaly-copilot/main.py，作品集自包含）
# ----------------------------------------------------------------------
def _base(**overrides: str) -> dict[str, str]:
    base = {
        "0": "0200", "2": "622202******0123", "3": "000000",
        "4": "000000100000", "7": "1207143025", "11": "123451",
        "18": "5812", "22": "022", "25": "0000",
        "32": "482100000001", "33": "102100000001", "39": "51",
        "41": "T8800123", "42": "821000012345678", "49": "156",
    }
    base.update(overrides)
    return base


SCENARIOS: dict[str, dict[str, Any]] = {
    "balance": {"desc": "51 余额不足 + 单边账", "code": "51", "scheme": "UnionPay", "channel": "unionpay", "fields": _base()},
    "bin_mismatch": {"desc": "14 银联 BIN 却声明 Visa（含明文卡号）", "code": "14", "scheme": "Visa", "channel": "unionpay_intl", "fields": _base(**{"2": "6222021234567890123", "39": "14", "11": "123454"})},
    "timeout": {"desc": "80 超时 + 通联降级 + 单边账", "code": "80", "scheme": "UnionPay", "channel": "allinpay", "fields": _base(**{"39": "80", "11": "123452", "22": "021"})},
    "pwd_error": {"desc": "55 密码错 + 手工输入卡号", "code": "55", "scheme": "UnionPay", "channel": "lakala", "fields": _base(**{"39": "55", "11": "123457", "22": "052"})},
    "maintenance": {"desc": "96 系统故障 + 快钱维护窗口", "code": "96", "scheme": "UnionPay", "channel": "kuaiqian", "fields": _base(**{"39": "96", "11": "123458"})},
    "amount_zero": {"desc": "13 无效金额（DE4=0）", "code": "13", "scheme": "UnionPay", "channel": "unionpay", "fields": _base(**{"39": "13", "4": "000000000000", "11": "123459"})},
    "duplicate": {"desc": "94 重复交易", "code": "94", "scheme": "UnionPay", "channel": "unionpay", "fields": _base(**{"39": "94", "11": "123455"})},
    "pos_unregistered": {"desc": "77 POS 未登记", "code": "77", "scheme": "UnionPay", "channel": "lakala", "fields": _base(**{"39": "77", "11": "123456"})},
}


# ----------------------------------------------------------------------
# 展示层脱敏：明文卡号不许出现在任何返回给浏览器的内容里
# ----------------------------------------------------------------------
def mask_pan(text: str) -> str:
    """16-19 位连续数字 → 前6后4。已脱敏（含 *）的跳过。"""
    def repl(m: re.Match[str]) -> str:
        digits = m.group(0)
        return digits[:6] + "*" * (len(digits) - 10) + digits[-4:]

    return re.sub(r"(?<![\d*])\d{16,19}(?![\d*])", repl, text)


# ----------------------------------------------------------------------
# Markdown 渲染（沿用 travel-agent 的极简实现，只处理本项目语法）
# ----------------------------------------------------------------------
def render_markdown(md: str) -> str:
    def inline(text: str) -> str:
        escaped = html.escape(text.strip())
        escaped = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", escaped)
        return re.sub(r"`(.+?)`", r"<code>\1</code>", escaped)

    lines = md.splitlines()
    out: list[str] = []
    table_rows: list[list[str]] = []
    list_open = False
    ordered_open = False

    def flush_table() -> None:
        if not table_rows:
            return
        header = table_rows[0]
        body = table_rows[2:] if len(table_rows) > 1 else []
        th = "".join(f"<th>{inline(c)}</th>" for c in header)
        trs = "".join(
            "<tr>" + "".join(f"<td>{inline(c)}</td>" for c in row) + "</tr>"
            for row in body
        )
        out.append(f"<div class='table-wrap'><table><thead><tr>{th}</tr></thead><tbody>{trs}</tbody></table></div>")
        table_rows.clear()

    for raw in lines:
        line = raw.rstrip()
        is_ul = line.startswith("- ")
        is_ol = bool(re.match(r"^\d+\.\s", line))
        if (not is_ul and list_open) or (not is_ol and ordered_open):
            if list_open:
                out.append("</ul>")
                list_open = False
            if ordered_open:
                out.append("</ol>")
                ordered_open = False
        if line.startswith("|") and line.endswith("|"):
            table_rows.append([c.strip() for c in line.strip().strip("|").split("|")])
            continue
        if table_rows:
            flush_table()
        if is_ul:
            if not list_open:
                out.append("<ul>")
                list_open = True
            out.append(f"<li>{inline(line[2:])}</li>")
        elif is_ol:
            if not ordered_open:
                out.append("<ol>")
                ordered_open = True
            out.append(f"<li>{inline(re.sub(r'^\d+\.\s', '', line))}</li>")
        elif line.startswith("### "):
            out.append(f"<h3>{inline(line[4:])}</h3>")
        elif line.startswith("## "):
            out.append(f"<h2>{inline(line[3:])}</h2>")
        elif line.startswith("# "):
            out.append(f"<h1>{inline(line[2:])}</h1>")
        elif line.startswith("> "):
            out.append(f"<blockquote>{inline(line[2:])}</blockquote>")
        elif not line.strip():
            continue
        else:
            out.append(f"<p>{inline(line)}</p>")
    if list_open:
        out.append("</ul>")
    if ordered_open:
        out.append("</ol>")
    flush_table()
    return "\n".join(out)


# ----------------------------------------------------------------------
# 业务处理
# ----------------------------------------------------------------------
def run_route(payload: dict[str, Any]) -> dict[str, Any]:
    mcc = str(payload.get("mcc") or "5812")
    scheme = str(payload.get("scheme") or "UnionPay")
    amount = float(payload.get("amount") or 1000)
    daily_used = float(payload.get("daily_used") or 0)
    strategy = str(payload.get("strategy") or "balanced")
    if strategy not in STRATEGIES:
        strategy = "balanced"
    # force_mock=True：作品集永远走规则模式，零成本、可复现。
    agent = PaymentAgent(force_mock=True)
    report = agent.plan(
        mcc=mcc, card_scheme=scheme, amount=amount,
        txn_type="purchase", card_no="6222021234567890123",
        daily_used=daily_used, strategy=strategy,
    )
    return {
        "html": render_markdown(mask_pan(report)),
        "strategy": strategy,
        "trace": [mask_pan(t) for t in agent.trace],
    }


def run_anomaly(payload: dict[str, Any]) -> dict[str, Any]:
    scenario_id = str(payload.get("scenario") or "balance")
    scenario = SCENARIOS.get(scenario_id, SCENARIOS["balance"])
    agent = CopilotAgent(force_mock=True)
    report = agent.plan(
        code=scenario["code"], fields=dict(scenario["fields"]),
        claimed_scheme=scenario["scheme"], channel_id=scenario["channel"],
    )
    return {
        "html": render_markdown(mask_pan(report)),
        "scenario": scenario_id,
        "trace": [mask_pan(t) for t in agent.trace],
    }


def run_compare(payload: dict[str, Any]) -> dict[str, Any]:
    """策略对比：同笔交易跑三种策略，提取主通道/手续费/期望成本。"""
    mcc = str(payload.get("mcc") or "5812")
    scheme = str(payload.get("scheme") or "Visa")
    amount = float(payload.get("amount") or 3000)
    daily_used = float(payload.get("daily_used") or 0)
    rows = []
    for strategy in STRATEGIES:
        agent = PaymentAgent(force_mock=True)
        report = agent.plan(
            mcc=mcc, card_scheme=scheme, amount=amount,
            txn_type="purchase", card_no="6222021234567890123",
            daily_used=daily_used, strategy=strategy,
        )
        primary = re.search(r"\*\*主通道：([^*，|]+)", report)
        fee = re.search(r"手续费\s*¥([\d,]+(?:\.\d+)?)", report)
        exp = re.search(r"期望成本\s*¥([\d,]+(?:\.\d+)?)", report)
        rows.append({
            "strategy": strategy,
            "primary": primary.group(1).strip() if primary else "—",
            "fee": fee.group(1) if fee else "—",
            "expected": exp.group(1) if exp else "—",
        })
    return {"rows": rows}


# ----------------------------------------------------------------------
# HTTP Handler
# ----------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "PayAgentPortfolio/1.0"

    def _send_json(self, payload: dict[str, Any], status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_text(self, path: Path, content_type: str) -> None:
        if not path.exists():
            self._send_json({"error": f"缺少文件 {path.name}"}, 404)
            return
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            self._send_text(INDEX_HTML, "text/html; charset=utf-8")
        elif path == "/api/meta":
            self._send_json({
                "mcc": [{"id": k, "name": v["name"]} for k, v in PAYMENT_MCC.items()],
                "strategies": list(STRATEGIES),
                "scenarios": [{"id": k, "desc": v["desc"]} for k, v in SCENARIOS.items()],
                "mode": "mock",
            })
        elif path == "/healthz":
            self._send_json({"ok": True, "mode": "mock"})
        else:
            self._send_json({"error": "not found"}, 404)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, json.JSONDecodeError):
            self._send_json({"error": "请求体不是合法 JSON"}, 400)
            return
        try:
            if path == "/api/route":
                self._send_json(run_route(payload))
            elif path == "/api/anomaly":
                self._send_json(run_anomaly(payload))
            elif path == "/api/compare":
                self._send_json(run_compare(payload))
            else:
                self._send_json({"error": "not found"}, 404)
        except Exception as exc:  # 异常回喂前端，便于排查
            self._send_json({"error": f"{type(exc).__name__}: {exc}"}, 500)

    def log_message(self, fmt: str, *args: Any) -> None:
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))


def main() -> None:
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"支付 Agent 作品集运行于 http://0.0.0.0:{PORT} （强制 mock 模式）")
    server.serve_forever()


if __name__ == "__main__":
    main()
