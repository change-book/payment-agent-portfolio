"""支付路由 Agent 的工具层：只提供事实，不做决策。

设计原则（和 travel-agent 一脉相承）：
- 工具负责「查事实」：通道能力、MCC 费率、ISO 8583 字段、候选路由
- 决策交给 Agent：选哪个通道、为什么、有什么风险
- 换 LLM 不影响工具层；路由策略的权重集中在 STRATEGIES / FAILURE_PENALTY，Agent 层不用动

业务知识来源：传统 POS 收单的通行规则。费率/限额是**演示用的模拟数据**，
真实生产必须接收单机构的实际协议——README 里会明确标注，避免作品集被追问时露怯。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

# ----------------------------------------------------------------------
# 收单通道库（模拟数据，业务字段结构参考真实收单机构接入参数）
# ----------------------------------------------------------------------
CHANNELS: dict[str, dict[str, Any]] = {
    "unionpay": {
        "name": "银联商务",
        "acquirer": "银联商务股份有限公司",
        "rate": 0.0055,  # 标准类 0.55%
        "card_schemes": ["UnionPay", "Visa", "MasterCard", "JCB"],
        "mcc_blacklist": [],
        "single_limit": 50000,  # 单笔上限（元）
        "daily_limit": 200000,
        "status": "normal",
        "success_rate": 0.998,
        "settlement": "T+1",
        "supports_capped": True,
        "note": "覆盖最广、稳定性高，外卡需走外卡标识；适合大额和标准类商户",
    },
    "allinpay": {
        "name": "通联支付",
        "acquirer": "通联支付网络服务股份有限公司",
        "rate": 0.0050,
        "card_schemes": ["UnionPay", "Visa", "MasterCard"],
        "mcc_blacklist": ["8099"],  # 不支持公益类
        "single_limit": 30000,
        "daily_limit": 100000,
        "status": "normal",
        "success_rate": 0.995,
        "settlement": "T+1",
        "supports_capped": False,
        "note": "费率较低，不支持公益类；封顶类走此通道按标准费率计",
    },
    "lakala": {
        "name": "拉卡拉",
        "acquirer": "拉卡拉支付股份有限公司",
        "rate": 0.0058,
        "card_schemes": ["UnionPay"],
        "mcc_blacklist": [],
        "single_limit": 20000,
        "daily_limit": 80000,
        "status": "normal",
        "success_rate": 0.997,
        "settlement": "T+1",
        "supports_capped": True,
        "note": "仅支持银联卡，小微商户友好；单笔限额较低",
    },
    "kuaiqian": {
        "name": "快钱",
        "acquirer": "快钱支付清算信息有限公司",
        "rate": 0.0052,
        "card_schemes": ["UnionPay", "Visa", "MasterCard", "JCB", "Amex"],
        "mcc_blacklist": ["8099", "7013"],
        "single_limit": 80000,
        "daily_limit": 300000,
        "status": "normal",
        # 演示数据：费率居中、成功率介于通联与银联之间，
        # 让 balanced 能选出与 cost_first / success_first 不同的通道（评估集 P12-P14）。
        "success_rate": 0.9975,
        "settlement": "T+1",
        "supports_capped": False,
        "note": "支持 Amex，单笔额度高；不支持房产类和公益类",
    },
    "ryx": {
        "name": "瑞银信",
        "acquirer": "瑞银信支付技术有限公司",
        "rate": 0.0048,
        "card_schemes": ["UnionPay"],
        "mcc_blacklist": [],
        "single_limit": 10000,
        "daily_limit": 50000,
        "status": "maintenance",  # 演示：维护中，应被排除
        "success_rate": 0.980,
        "settlement": "T+1",
        "supports_capped": True,
        "note": "费率最低但单笔仅 1 万；当前维护中，不可选",
    },
    "unionpay_intl": {
        "name": "银联国际",
        "acquirer": "银联国际有限公司",
        "rate": 0.0080,
        "card_schemes": ["Visa", "MasterCard", "JCB", "Amex"],
        "mcc_blacklist": [],
        "single_limit": 100000,
        "daily_limit": 500000,
        "status": "normal",
        "success_rate": 0.996,
        "settlement": "T+2",
        "supports_capped": False,
        "note": "外卡专用通道，费率高但覆盖全（含 Amex），结算 T+2",
    },
}

# ----------------------------------------------------------------------
# MCC 费率档（真实收单的三档定价 + 封顶类，这是支付业务的核心知识）
# ----------------------------------------------------------------------
MCC_TABLE: dict[str, dict[str, Any]] = {
    "5812": {"name": "餐饮", "category": "standard", "cap": None},
    "5311": {"name": "百货", "category": "standard", "cap": None},
    "5999": {"name": "其他零售", "category": "standard", "cap": None},
    "5411": {"name": "超市", "category": "discount", "cap": None},
    "5541": {"name": "加油站", "category": "discount", "cap": None},
    "7013": {"name": "房地产", "category": "capped", "cap": 80.0},  # 单笔封顶 80 元
    "5511": {"name": "汽车销售", "category": "capped", "cap": 80.0},
    "8099": {"name": "公益", "category": "exempt", "cap": 0.0},  # 0 费率
}

CATEGORY_RATE = {
    "standard": 1.0,   # 按通道标准费率
    "discount": 0.69,  # 优惠类约 0.38%（0.55% × 0.69）
    "capped": 1.0,     # 按标准费率算，但受 cap 限制
    "exempt": 0.0,     # 减免类 0 费率
}

# 路由策略：工具负责按策略算「排序事实」，最终选谁仍由 Agent 输出结论。
STRATEGIES = ("cost_first", "success_first", "balanced")
# 失败一次折算成本（元）：重试、客诉、通道切换、拒付预留。
# 演示值，生产应按商户客单价和历史拒付率标定。
FAILURE_PENALTY = 300.0

# ISO 8583 字段定义（MTI + DE 位图，体现报文层专业度）
MTI_BY_TXN = {
    "purchase": "0200",     # 消费请求
    "preauth": "0100",      # 预授权请求
    "refund": "0220",       # 退货请求
    "reversal": "0400",     # 冲正请求
}

PROCESSING_CODE = {
    "purchase": "000000",
    "preauth": "003800",
    "refund": "200000",
    "reversal": "020000",
}

FIELD_DEFS: dict[int, dict[str, str]] = {
    2: {"name": "主账号 PAN", "format": "n..19", "len": "LLVAR"},
    3: {"name": "处理码", "format": "n6", "len": "FIXED6"},
    4: {"name": "交易金额", "format": "n12", "len": "FIXED12"},
    11: {"name": "系统跟踪号", "format": "n6", "len": "FIXED6"},
    12: {"name": "本地交易时间", "format": "n6", "len": "FIXED6"},
    13: {"name": "本地交易日期", "format": "n4", "len": "FIXED4"},
    18: {"name": "商户类别码 MCC", "format": "n4", "len": "FIXED4"},
    22: {"name": "输入方式", "format": "n3", "len": "FIXED3"},
    25: {"name": "POS 条件码", "format": "n4", "len": "FIXED4"},
    35: {"name": "二磁道数据", "format": "z..37", "len": "LLVAR"},
    41: {"name": "终端号", "format": "ans8", "len": "FIXED8"},
    42: {"name": "商户号", "format": "ans15", "len": "FIXED15"},
    43: {"name": "商户名称", "format": "ans..40", "len": "LLVAR"},
    49: {"name": "交易币种", "format": "n3", "len": "FIXED3"},
    60: {"name": "自定义域（渠道标识）", "format": "ans...111", "len": "LLLVAR"},
    64: {"name": "MAC", "format": "b64", "len": "BINARY64"},
}


# ----------------------------------------------------------------------
# 工具函数：只查事实，不做决策
# ----------------------------------------------------------------------
def list_channels() -> dict[str, Any]:
    """列出所有收单通道的概要（费率、卡组织、限额、状态）。"""
    return {
        "channels": [
            {
                "id": cid,
                "name": ch["name"],
                "rate": ch["rate"],
                "card_schemes": ch["card_schemes"],
                "single_limit": ch["single_limit"],
                "status": ch["status"],
                "success_rate": ch["success_rate"],
                "settlement": ch["settlement"],
            }
            for cid, ch in CHANNELS.items()
        ]
    }


def get_channel_detail(channel_id: str) -> dict[str, Any]:
    """查单个通道的完整能力参数。"""
    ch = CHANNELS.get(channel_id)
    if not ch:
        return {"error": f"未知通道 {channel_id}，可用：{', '.join(CHANNELS)}"}
    return {"channel_id": channel_id, **ch}


def get_mcc_rate(mcc: str) -> dict[str, Any]:
    """查 MCC 费率档。三档定价：标准/优惠/减免，另有封顶类。"""
    info = MCC_TABLE.get(mcc)
    if not info:
        return {"error": f"MCC {mcc} 不在演示数据里，可选：{', '.join(MCC_TABLE)}"}
    return {
        "mcc": mcc,
        **info,
        "rate_factor": CATEGORY_RATE[info["category"]],
    }


def check_channel_support(
    channel_id: str,
    card_scheme: str,
    mcc: str,
    amount: float,
    daily_used: float = 0,
) -> dict[str, Any]:
    """硬校验：单通道是否支持这笔交易。返回逐项判定与驳回原因。

    坑：daily_limit 原先定义了却从未参与校验——单笔合规但日累计超限的
    商户会被错误放行，这是真实收单最常见的风控维度之一。
    真实业务里日限额是「该商户在该通道当日累计」，各通道已用额不同；
    这里简化成单一 daily_used 对全部通道比对自己限额（更保守），
    作品集够用，接真实接口时换成按通道的 dict 即可，schema 不变。
    """
    ch = CHANNELS.get(channel_id)
    if not ch:
        return {"supported": False, "reasons": [f"未知通道 {channel_id}"]}

    reasons: list[str] = []
    if ch["status"] != "normal":
        reasons.append(f"通道状态 {ch['status']}，不可交易")
    if card_scheme not in ch["card_schemes"]:
        reasons.append(f"不支持卡组织 {card_scheme}（支持：{', '.join(ch['card_schemes'])}）")
    if mcc in ch["mcc_blacklist"]:
        reasons.append(f"MCC {mcc} 在黑名单")
    if amount > ch["single_limit"]:
        reasons.append(f"金额 ¥{amount} 超单笔限额 ¥{ch['single_limit']}")
    total = daily_used + amount
    if total > ch["daily_limit"]:
        reasons.append(
            f"日累计 ¥{daily_used:,.0f} + 本笔 ¥{amount:,.0f} = ¥{total:,.0f} "
            f"超单日限额 ¥{ch['daily_limit']:,.0f}"
        )

    mcc_info = MCC_TABLE.get(mcc, {})
    if mcc_info.get("category") == "capped" and not ch["supports_capped"]:
        reasons.append("封顶类商户该通道不支持封顶计费，手续费会显著偏高")

    return {
        "channel_id": channel_id,
        "supported": not reasons,
        "reasons": reasons,
    }


def calculate_fee(channel_id: str, mcc: str, amount: float) -> dict[str, Any]:
    """计算手续费。优惠类打折，封顶类取 min(比例费用, 封顶)，减免类为 0。"""
    ch = CHANNELS.get(channel_id)
    mcc_info = MCC_TABLE.get(mcc)
    if not ch or not mcc_info:
        return {"error": "通道或 MCC 不存在"}

    factor = CATEGORY_RATE[mcc_info["category"]]
    raw_fee = round(amount * ch["rate"] * factor, 2)
    cap = mcc_info.get("cap")
    final = 0.0 if factor == 0 else (min(raw_fee, cap) if cap else raw_fee)
    return {
        "channel_id": channel_id,
        "mcc": mcc,
        "mcc_category": mcc_info["category"],
        "amount": amount,
        "channel_rate": ch["rate"],
        "rate_factor": factor,
        "fee_before_cap": raw_fee,
        "cap": cap,
        "fee": final,
    }


def find_candidates(
    card_scheme: str,
    mcc: str,
    amount: float,
    daily_used: float = 0,
    strategy: str = "balanced",
) -> dict[str, Any]:
    """筛出所有可用通道，按指定策略排序；工具只算排序事实，不做最终决策。

    daily_used 参与筛选：单笔 ¥2 万合规，但当日已走 ¥19 万时，
    日限额 20 万的通道必须被剔除——否则路由结论在真实收单里会直接失败。

    strategy 三种：
    - cost_first：手续费升序，同价看成功率
    - success_first：成功率降序，同成功率看手续费
    - balanced：期望成本 = 手续费 + FAILURE_PENALTY × (1 - 成功率)，升序
    """
    if strategy not in STRATEGIES:
        return {"error": f"未知路由策略 {strategy}，可选：{', '.join(STRATEGIES)}"}

    candidates: list[dict[str, Any]] = []
    for cid, ch in CHANNELS.items():
        support = check_channel_support(cid, card_scheme, mcc, amount, daily_used)
        if not support["supported"]:
            continue
        fee_info = calculate_fee(cid, mcc, amount)
        candidates.append(
            {
                "channel_id": cid,
                "name": ch["name"],
                "fee": fee_info["fee"],
                "success_rate": ch["success_rate"],
                "expected_cost": round(
                    fee_info["fee"] + FAILURE_PENALTY * (1 - ch["success_rate"]), 2
                ),
                "settlement": ch["settlement"],
                "note": ch["note"],
            }
        )

    if strategy == "cost_first":
        candidates.sort(key=lambda x: (x["fee"], -x["success_rate"]))
    elif strategy == "success_first":
        candidates.sort(key=lambda x: (-x["success_rate"], x["fee"]))
    else:
        candidates.sort(
            key=lambda x: (x["expected_cost"], -x["success_rate"], x["fee"])
        )

    return {
        "card_scheme": card_scheme,
        "mcc": mcc,
        "amount": amount,
        "daily_used": daily_used,
        "strategy": strategy,
        "failure_penalty": FAILURE_PENALTY,
        "candidates": candidates,
        "count": len(candidates),
    }


def build_iso8583(
    txn_type: str,
    amount: float,
    mcc: str,
    card_no: str,
    channel_id: str,
    merchant_id: str = "821000012345678",
    terminal_id: str = "T8800123",
) -> dict[str, Any]:
    """构造 ISO 8583 请求报文（字段级），返回位图和字段明细。

    坑1：卡号必须脱敏，只留前6后4——作品集里明文 PAN 是合规红线。
    坑2：金额字段是 n12，单位为分，不是元。写错会放大 100 倍。
    坑3：位图第 1 位为 1 表示有扩展位图，本实现只用 DE2-64，不触发扩展。
    """
    mti = MTI_BY_TXN.get(txn_type)
    if not mti:
        return {"error": f"未知交易类型 {txn_type}，可选：{', '.join(MTI_BY_TXN)}"}
    if channel_id not in CHANNELS:
        return {"error": f"未知通道 {channel_id}"}

    now = datetime.now()
    pan_clean = "".join(c for c in card_no if c.isdigit())
    if len(pan_clean) < 10:
        return {"error": "卡号长度不足，无法脱敏"}
    masked = pan_clean[:6] + "*" * (len(pan_clean) - 10) + pan_clean[-4:]

    # 金额转分，左补零到 12 位
    amount_cents = int(round(amount * 100))
    amount_field = f"{amount_cents:012d}"

    fields: dict[int, str] = {
        2: masked,
        3: PROCESSING_CODE[txn_type],
        4: amount_field,
        11: f"{int(now.timestamp()) % 1000000:06d}",  # 系统跟踪号
        12: now.strftime("%H%M%S"),
        13: now.strftime("%m%d"),
        18: mcc,
        22: "022",  # 芯片读取
        25: "0000",  # POS 条件码
        # 坑：二磁道格式 PAN=YYMM+服务码+自定义域+? 。自定义域若写成纯数字，
        # 会连出 15 位数字串，被脱敏检查误判成完整卡号泄露。用 * 遮蔽。
        35: f"{masked}={now.strftime('%y%m')}111{'*' * 11}?",
        41: terminal_id,
        42: merchant_id,
        43: "DEMO MERCHANT",
        49: "156",  # CNY
        60: channel_id.upper().ljust(11, " ")[:11],  # 自定义域放通道标识
    }

    # 构造 64 位主位图：第 n 位为 1 表示 DE n 存在（DE1 是扩展位图标志）
    bitmap_bits = ["0"] * 64
    for de in fields:
        if 2 <= de <= 64:
            bitmap_bits[de - 1] = "1"
    bitmap_hex = "".join(f"{int(''.join(bitmap_bits[i:i + 4]), 2):X}" for i in range(0, 64, 4))

    field_detail = [
        {
            "de": de,
            "name": FIELD_DEFS[de]["name"],
            "format": FIELD_DEFS[de]["format"],
            "value": value,
        }
        for de, value in sorted(fields.items())
    ]
    return {
        "mti": mti,
        "bitmap_hex": bitmap_hex,
        "fields": field_detail,
        "field_count": len(fields),
        "note": "卡号与磁道已脱敏；金额字段单位为分；位图为主位图 64 位",
    }


# ----------------------------------------------------------------------
# Function Calling schema（OpenAI 兼容格式）
# ----------------------------------------------------------------------
TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_channels",
            "description": "列出所有收单通道的费率、支持卡组织、单笔限额、状态和成功率。路由决策的第一步。",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_channel_detail",
            "description": "查某个收单通道的完整参数，包括 MCC 黑名单、是否支持封顶计费、结算周期。",
            "parameters": {
                "type": "object",
                "properties": {
                    "channel_id": {"type": "string", "description": "通道 ID，如 unionpay"}
                },
                "required": ["channel_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_mcc_rate",
            "description": "查 MCC 费率档：标准/优惠/减免/封顶，以及费率系数。",
            "parameters": {
                "type": "object",
                "properties": {
                    "mcc": {"type": "string", "description": "4 位商户类别码，如 5812"}
                },
                "required": ["mcc"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_channel_support",
            "description": "硬校验某通道是否支持这笔交易，返回逐项驳回原因。选通道前必须校验。",
            "parameters": {
                "type": "object",
                "properties": {
                    "channel_id": {"type": "string", "description": "通道 ID"},
                    "card_scheme": {"type": "string", "description": "卡组织：UnionPay/Visa/MasterCard/JCB/Amex"},
                    "mcc": {"type": "string", "description": "4 位 MCC"},
                    "amount": {"type": "number", "description": "交易金额（元）"},
                    "daily_used": {"type": "number", "description": "该通道当日已累计交易额（元），不传则按 0 处理；单笔合规但日累计超限会被驳回"},
                },
                "required": ["channel_id", "card_scheme", "mcc", "amount"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "calculate_fee",
            "description": "计算某通道这笔交易的手续费，含优惠类折扣和封顶类封顶。",
            "parameters": {
                "type": "object",
                "properties": {
                    "channel_id": {"type": "string", "description": "通道 ID"},
                    "mcc": {"type": "string", "description": "4 位 MCC"},
                    "amount": {"type": "number", "description": "交易金额（元）"},
                },
                "required": ["channel_id", "mcc", "amount"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "find_candidates",
            "description": "一次性筛出所有可用通道及手续费，按指定策略排序，并给出期望成本（手续费+失败惩罚×失败率）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "card_scheme": {"type": "string", "description": "卡组织"},
                    "mcc": {"type": "string", "description": "4 位 MCC"},
                    "amount": {"type": "number", "description": "交易金额（元）"},
                    "daily_used": {"type": "number", "description": "当日已累计交易额（元），不传则按 0 处理；会参与单日限额校验"},
                    "strategy": {"type": "string", "enum": list(STRATEGIES), "description": "路由策略：cost_first 手续费优先 / success_first 成功率优先 / balanced 期望成本优先；默认 balanced"},
                },
                "required": ["card_scheme", "mcc", "amount"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "build_iso8583",
            "description": "构造 ISO 8583 请求报文，返回 MTI、位图和字段明细。卡号自动脱敏。",
            "parameters": {
                "type": "object",
                "properties": {
                    "txn_type": {"type": "string", "description": "交易类型：purchase/preauth/refund/reversal"},
                    "amount": {"type": "number", "description": "交易金额（元）"},
                    "mcc": {"type": "string", "description": "4 位 MCC"},
                    "card_no": {"type": "string", "description": "卡号，工具内部自动脱敏"},
                    "channel_id": {"type": "string", "description": "选定的通道 ID"},
                },
                "required": ["txn_type", "amount", "mcc", "card_no", "channel_id"],
            },
        },
    },
]

TOOL_DISPATCH: dict[str, Any] = {
    "list_channels": list_channels,
    "get_channel_detail": get_channel_detail,
    "get_mcc_rate": get_mcc_rate,
    "check_channel_support": check_channel_support,
    "calculate_fee": calculate_fee,
    "find_candidates": find_candidates,
    "build_iso8583": build_iso8583,
}


def call_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    """统一工具入口：异常回喂给模型，不吞掉。"""
    fn = TOOL_DISPATCH.get(name)
    if not fn:
        return {"error": f"未知工具 {name}"}
    try:
        return fn(**args)
    except Exception as exc:  # 工具异常要回喂给模型让它自己纠正
        return {"error": f"{type(exc).__name__}: {exc}"}
