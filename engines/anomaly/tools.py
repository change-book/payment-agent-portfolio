"""交易异常排查 Copilot 的工具层：只提供事实，不做排查结论。

设计原则（沿用 travel-agent / payment-agent 验证过的架构）：
- 工具负责「查事实」：响应码含义、报文字段、通道状态、历史案例、对账流水
- 决策交给 Agent：根因排序、排查路径、处置建议
- 换 LLM 或改排查策略，工具层不用动

业务知识来源：ISO 8583 DE39 通用响应码 + 传统 POS 收单的排障经验。
响应码/通道事件/案例均为**演示数据**，结构参考真实收单参数；
生产环境必须换成机构实际错误码表和流水系统，README 会明确标注。

坑（提前写在这里，别等踩了才记）：
1. PAN 绝不能出现在输出里。检查脱敏时不能只看 DE2，DE35 二磁道也可能带明文。
2. 商户号 DE42 是 15 位、终端号 DE41 是 8 位——脱敏检测若用 \\d{15,19}
   一刀切会把合法字段误判成卡号泄露。卡号是 16-19 位且要排除已知字段。
3. DE4 金额单位是分（n12），不是元。排查时写错会放大 100 倍。
4. BIN 判定只是粗粒度规则（62=银联、4=Visa、51-55=MasterCard），
   真实 BIN 表由卡组织下发，作品集里按"辅助线索"用，不能当铁证。
"""

from __future__ import annotations

from typing import Any

# ----------------------------------------------------------------------
# ISO 8583 DE39 响应码库（通用码 + 银联常用扩展码）
# category 是排查归因的锚点，评估集会核对根因分类是否落在这个类别里。
# ----------------------------------------------------------------------
RESPONSE_CODES: dict[str, dict[str, Any]] = {
    "00": {
        "meaning": "交易成功",
        "category": "success",
        "causes": ["无异常"],
        "actions": ["确认商户是否收到成功回执", "核对清算文件"],
        "retry": False,
    },
    "01": {
        "meaning": "请联系发卡行",
        "category": "issuer",
        "causes": ["发卡行要求持卡人确认交易", "发卡行风控策略拦截"],
        "actions": ["提示持卡人联系发卡行", "保留 TRACE 供发卡行查询"],
        "retry": False,
    },
    "02": {
        "meaning": "发卡行特殊条件（疑似盗卡）",
        "category": "card",
        "causes": ["发卡行判定卡片存在盗刷风险", "卡片被标记为重点关注"],
        "actions": ["不得引导重试", "请持卡人联系发卡行解锁", "留存终端号与商户号"],
        "retry": False,
    },
    "03": {
        "meaning": "无效商户",
        "category": "acquirer",
        "causes": ["商户号未在收单机构登记", "商户状态已注销或冻结", "MCC 与商户经营范围不符"],
        "actions": ["核对 DE42 商户号", "联系收单机构确认商户状态"],
        "retry": False,
    },
    "05": {
        "meaning": "不予受理（发卡行拒绝）",
        "category": "issuer",
        "causes": ["发卡行拒绝该卡交易", "卡片未开通相应交易功能", "外卡未在发卡行开通境内交易"],
        "actions": ["建议持卡人联系发卡行", "外卡场景确认是否开通跨境交易"],
        "retry": False,
    },
    "12": {
        "meaning": "无效交易",
        "category": "format",
        "causes": ["处理码与 MTI 不匹配", "交易类型不被收单机构支持"],
        "actions": ["核对 DE0 MTI 与 DE3 处理码", "确认机构支持的交易类型"],
        "retry": False,
    },
    "13": {
        "meaning": "无效金额",
        "category": "format",
        "causes": ["DE4 金额格式错误或为 0", "金额超出机构允许范围", "金额与币种、MCC 组合不合法"],
        "actions": ["核对 DE4 是否为 12 位数字且单位为分", "核对 DE49 币种"],
        "retry": False,
    },
    "14": {
        "meaning": "无效卡号",
        "category": "card",
        "causes": ["卡号长度或校验位错误", "卡 BIN 与声明卡组织不符", "卡片已销户"],
        "actions": ["核对 DE2 卡号与卡组织", "检查是否路由到错误收单通道"],
        "retry": False,
    },
    "15": {
        "meaning": "无此发卡行",
        "category": "network",
        "causes": ["DE33 发卡机构代码不存在", "发卡行未在交换网络注册"],
        "actions": ["核对 DE33 机构代码", "确认交换网络是否支持该发卡行"],
        "retry": False,
    },
    "21": {
        "meaning": "无此卡号（银联）",
        "category": "card",
        "causes": ["卡片不存在或已注销", "卡号被发卡行风控屏蔽"],
        "actions": ["请持卡人核对卡号", "联系发卡行确认卡片状态"],
        "retry": False,
    },
    "30": {
        "meaning": "格式错误",
        "category": "format",
        "causes": ["报文缺少必需字段", "字段长度或格式不符合机构规范"],
        "actions": ["按机构报文规范逐字段核对", "重点检查 DE2/DE3/DE4/DE11"],
        "retry": False,
    },
    "33": {
        "meaning": "过期卡",
        "category": "card",
        "causes": ["卡片已过有效期", "磁道有效期字段读取错误"],
        "actions": ["提示持卡人换卡", "IC 卡场景检查 DE55 有效期读取"],
        "retry": False,
    },
    "40": {
        "meaning": "请求的功能不支持",
        "category": "acquirer",
        "causes": ["收单机构不支持该交易类型", "机构未开通对应功能"],
        "actions": ["核对 MTI 与机构开通功能清单", "改用机构支持的交易类型"],
        "retry": False,
    },
    "51": {
        "meaning": "余额不足",
        "category": "issuer",
        "causes": ["持卡人账户可用余额不足", "在途预授权占用了额度", "外币交易额度不足"],
        "actions": ["提示持卡人充值或换卡", "核对是否有未完成的预授权", "避免连续重试触发风控"],
        "retry": False,
    },
    "54": {
        "meaning": "超出取款次数限制",
        "category": "issuer",
        "causes": ["发卡行当日交易次数超限"],
        "actions": ["提示持卡人次日再试", "核对同卡当日交易流水"],
        "retry": False,
    },
    "55": {
        "meaning": "密码错误",
        "category": "card",
        "causes": ["持卡人输入密码错误", "IC 卡降级为磁条交易后密码校验失败", "密码键盘加密密钥不同步"],
        "actions": ["提示持卡人重新输入", "检查是否发生降级交易", "核对终端密钥状态"],
        "retry": True,
    },
    "57": {
        "meaning": "不允许此卡交易",
        "category": "issuer",
        "causes": ["卡片被限制在特定商户或地区使用", "发卡行风控拦截"],
        "actions": ["联系发卡行确认限制规则", "不要反复重试"],
        "retry": False,
    },
    "58": {
        "meaning": "不允许此终端交易",
        "category": "acquirer",
        "causes": ["终端号未在机构报备", "终端被列入黑名单", "终端 MCC 与交易不匹配"],
        "actions": ["核对 DE41 终端号", "联系收单机构确认终端状态"],
        "retry": False,
    },
    "61": {
        "meaning": "超出取款金额限制",
        "category": "issuer",
        "causes": ["超过发卡行单笔或单日限额", "超过卡组织限额"],
        "actions": ["提示持卡人分笔交易或调整额度", "核对交易金额与币种"],
        "retry": False,
    },
    "62": {
        "meaning": "受限制的卡",
        "category": "card",
        "causes": ["卡片被发卡行限制", "卡组织黑名单命中"],
        "actions": ["联系发卡行", "留存卡 BIN 与终端号供机构排查"],
        "retry": False,
    },
    "75": {
        "meaning": "密码错误次数超限",
        "category": "card",
        "causes": ["连续输错密码达到发卡行上限", "卡片被临时锁定"],
        "actions": ["停止重试", "提示持卡人联系发卡行解锁"],
        "retry": False,
    },
    "77": {
        "meaning": "POS 未登记",
        "category": "acquirer",
        "causes": ["终端未完成装机报备", "终端号与商户号绑定关系错误"],
        "actions": ["核对 DE41/DE42 绑定关系", "联系收单机构完成报备"],
        "retry": False,
    },
    "79": {
        "meaning": "数据格式错误",
        "category": "format",
        "causes": ["字段长度超限", "自定义域格式不符机构规范", "位图与字段实际内容不一致"],
        "actions": ["按机构规范逐字段核对", "检查位图是否与实际字段匹配"],
        "retry": False,
    },
    "80": {
        "meaning": "交易时间超时",
        "category": "network",
        "causes": ["发卡行或交换网络响应超时", "通道网络中断", "请求已送达但回执丢失（单边账风险）"],
        "actions": ["用 DE11 TRACE 查流水确认是否扣款", "确认扣款后发起冲正或直接退货", "检查通道状态"],
        "retry": True,
    },
    "90": {
        "meaning": "其他错误",
        "category": "network",
        "causes": ["交换网络未明确归类", "机构返回码映射缺失"],
        "actions": ["按 TRACE 查原始流水", "联系收单机构提供原始响应"],
        "retry": False,
    },
    "91": {
        "meaning": "发卡行或交换中心故障",
        "category": "network",
        "causes": ["交换中心故障", "发卡行主机不可用", "通道批量异常"],
        "actions": ["查询通道状态", "确认故障范围后切换通道", "故障恢复后按 TRACE 补查"],
        "retry": True,
    },
    "92": {
        "meaning": "交易功能未开通",
        "category": "acquirer",
        "causes": ["商户未开通该交易类型", "机构未开通对应卡组织"],
        "actions": ["核对商户开通清单", "确认卡组织支持范围"],
        "retry": False,
    },
    "94": {
        "meaning": "重复交易",
        "category": "acquirer",
        "causes": ["终端重复提交同一笔交易", "TRACE 号重复", "重传机制触发重复"],
        "actions": ["用 DE11 TRACE 查重", "确认原交易状态后撤销重复交易"],
        "retry": False,
    },
    "95": {
        "meaning": "对账不平",
        "category": "network",
        "causes": ["清算文件与流水不一致", "单边账未冲正", "跨日交易记账时间差"],
        "actions": ["逐笔核对流水与清算文件", "定位单边账并发起冲正或退货"],
        "retry": False,
    },
    "96": {
        "meaning": "系统故障",
        "category": "network",
        "causes": ["收单机构系统故障", "交换网络异常", "本方系统处理异常"],
        "actions": ["查通道状态与维护窗口", "保留报文与 TRACE 报机构排查"],
        "retry": True,
    },
}

CATEGORY_CN: dict[str, str] = {
    "success": "交易成功",
    "issuer": "发卡行侧",
    "acquirer": "收单侧",
    "network": "交换/通道侧",
    "format": "报文格式",
    "card": "卡片状态",
}

# MTI 与处理码前缀映射（排查 MTI 与 DE3 是否自洽）
MTI_TYPES: dict[str, str] = {
    "0100": "预授权请求",
    "0110": "预授权响应",
    "0200": "消费请求",
    "0210": "消费响应",
    "0220": "退货请求",
    "0230": "退货响应",
    "0400": "冲正请求",
    "0410": "冲正响应",
    "0800": "网络管理请求",
    "0810": "网络管理响应",
}
PROCESSING_PREFIX: dict[str, str] = {
    "00": "消费",
    "02": "冲正",
    "03": "预授权",
    "20": "退货",
}
MTI_EXPECTED_PREFIX: dict[str, str] = {
    "0100": "03",
    "0200": "00",
    "0220": "20",
    "0400": "02",
}

# 输入方式 DE22（POS 输入码，真实收单常见取值）
INPUT_MODES: dict[str, str] = {
    "000": "未知",
    "012": "非接触式读取",
    "021": "芯片读取 + 密码",
    "022": "芯片读取",
    "051": "手工输入卡号（高风险）",
    "052": "手工输入卡号 + 密码（高风险）",
    "071": "磁条读取",
    "072": "磁条读取 + 密码",
}

CURRENCIES: dict[str, str] = {"156": "CNY", "840": "USD", "978": "EUR", "392": "JPY"}

FIELD_DEFS: dict[str, dict[str, str]] = {
    "0": {"name": "MTI 消息类型", "format": "n4"},
    "2": {"name": "主账号 PAN", "format": "n..19"},
    "3": {"name": "处理码", "format": "n6"},
    "4": {"name": "交易金额（分）", "format": "n12"},
    "7": {"name": "交易日期时间", "format": "n10 MMDDhhmmss 中的 MMDDhhmm"},
    "11": {"name": "系统跟踪号 TRACE", "format": "n6"},
    "12": {"name": "本地交易时间", "format": "n6"},
    "13": {"name": "本地交易日期", "format": "n4"},
    "18": {"name": "商户类别码 MCC", "format": "n4"},
    "22": {"name": "输入方式", "format": "n3"},
    "25": {"name": "服务点条件码", "format": "n4"},
    "32": {"name": "收单机构代码", "format": "n..11"},
    "33": {"name": "发卡机构代码", "format": "n..11"},
    "35": {"name": "二磁道数据", "format": "z..37"},
    "38": {"name": "授权号", "format": "ans6"},
    "39": {"name": "响应码", "format": "an2"},
    "41": {"name": "终端号", "format": "ans8"},
    "42": {"name": "商户号", "format": "ans15"},
    "49": {"name": "交易币种", "format": "n3"},
    "52": {"name": "PIN 数据", "format": "b16"},
    "55": {"name": "IC 卡数据域", "format": "ans...999"},
    "60": {"name": "自定义域", "format": "ans...111"},
    "64": {"name": "MAC", "format": "b64"},
}

# ----------------------------------------------------------------------
# 通道状态（演示数据：结构参考真实通道运维参数）
# ----------------------------------------------------------------------
CHANNEL_STATUS: dict[str, dict[str, Any]] = {
    "unionpay": {
        "name": "银联商务",
        "status": "normal",
        "current_load": 0.42,
        "maintenance_window": "无",
        "recent_events": [
            {"time": "2026-12-05 02:10", "desc": "例行批处理，响应延迟上升 200ms，已恢复"},
        ],
        "note": "覆盖广、稳定性高；大促期间需关注负载",
    },
    "allinpay": {
        "name": "通联支付",
        "status": "degraded",
        "current_load": 0.88,
        "maintenance_window": "2026-12-08 01:00-03:00",
        "recent_events": [
            {"time": "2026-12-07 14:32", "desc": "发卡行回执超时率升至 3.2%，正在处理"},
            {"time": "2026-12-07 11:05", "desc": "外卡交易通道限流"},
        ],
        "note": "当前降级：超时类错误优先怀疑此通道",
    },
    "lakala": {
        "name": "拉卡拉",
        "status": "normal",
        "current_load": 0.35,
        "maintenance_window": "无",
        "recent_events": [],
        "note": "仅银联卡，状态正常",
    },
    "kuaiqian": {
        "name": "快钱",
        "status": "maintenance",
        "current_load": 0.0,
        "maintenance_window": "2026-12-07 22:00 - 2026-12-08 06:00",
        "recent_events": [
            {"time": "2026-12-07 22:00", "desc": "系统升级，暂停对外服务"},
        ],
        "note": "维护中：96/91 类错误命中此通道时基本可定位",
    },
    "unionpay_intl": {
        "name": "银联国际",
        "status": "normal",
        "current_load": 0.51,
        "maintenance_window": "无",
        "recent_events": [
            {"time": "2026-12-06 09:20", "desc": "Visa 外卡路由策略调整，成功率回升"},
        ],
        "note": "外卡专用通道",
    },
}

# ----------------------------------------------------------------------
# 历史排查案例库（演示数据，症状写真实排查时会用的关键词）
# ----------------------------------------------------------------------
CASES: list[dict[str, Any]] = [
    {
        "case_id": "C-2025-0115",
        "code": "55",
        "symptom": "IC 卡插卡交易报密码错，终端日志显示降级为磁条",
        "root_cause": "卡片降级交易被发卡行拒绝",
        "conclusion": "终端读卡失败后自动降级，发卡行对降级交易的密码校验更严；更换终端重试后成功",
        "action": "检查终端 IC 卡读卡器，禁用非必要降级",
        "tags": ["密码错", "降级", "磁条", "IC卡"],
    },
    {
        "case_id": "C-2025-0409",
        "code": "80",
        "symptom": "商户反馈交易超时但持卡人收到扣款短信",
        "root_cause": "请求已送达发卡行，回执在网络侧丢失，形成单边账",
        "conclusion": "按 TRACE 查流水确认已扣款，发起冲正后资金原路退回",
        "action": "超时交易必须先查流水再决定冲正，禁止直接重试",
        "tags": ["超时", "单边账", "扣款", "冲正", "TRACE"],
    },
    {
        "case_id": "C-2025-0621",
        "code": "14",
        "symptom": "外卡报无效卡号，报文里卡号 622202 开头却声明 Visa",
        "root_cause": "卡 BIN 与声明卡组织不符，交易被路由到错误收单通道",
        "conclusion": "62 开头的 BIN 属银联段，19 位也不符合 Visa 常见长度；修正卡组织后交易通过",
        "action": "排查无效卡号先看 BIN 与卡组织是否自洽，再看卡号长度和校验位",
        "tags": ["无效卡号", "BIN", "卡组织", "外卡", "路由"],
    },
    {
        "case_id": "C-2025-0912",
        "code": "77",
        "symptom": "新装机 POS 首笔交易即失败",
        "root_cause": "终端号未在收单机构完成装机报备",
        "conclusion": "DE41 终端号在机构侧无登记记录，补报备后恢复",
        "action": "新装机首笔失败优先核对终端-商户绑定关系",
        "tags": ["POS未登记", "终端", "装机", "报备"],
    },
    {
        "case_id": "C-2025-1103",
        "code": "94",
        "symptom": "同一笔消费商户收到两笔成功回执",
        "root_cause": "终端网络抖动触发自动重传，TRACE 号未递增",
        "conclusion": "两笔流水 TRACE 相同，判定为重复提交，撤销后一笔",
        "action": "检查终端 TRACE 生成逻辑，重传必须复用原 TRACE 而非新开交易",
        "tags": ["重复交易", "TRACE", "重传", "抖动"],
    },
    {
        "case_id": "C-2026-0108",
        "code": "96",
        "symptom": "某时段交易大面积失败，多个商户同时反馈",
        "root_cause": "收单机构系统升级，处于维护窗口",
        "conclusion": "通道状态显示 maintenance，确认维护公告后切备用通道",
        "action": "批量失败先查通道状态，不要逐笔排查",
        "tags": ["系统故障", "维护", "批量失败", "通道"],
    },
    {
        "case_id": "C-2026-0302",
        "code": "51",
        "symptom": "同一张卡连续两笔小额消费均报余额不足，卡内确有余额",
        "root_cause": "前一笔预授权未完成，占用了可用额度",
        "conclusion": "查发卡行确认预授权占用，解除后交易通过",
        "action": "余额不足但卡内余额充足时，先查在途预授权",
        "tags": ["余额不足", "预授权", "额度", "占用"],
    },
    {
        "case_id": "C-2026-0511",
        "code": "13",
        "symptom": "退款交易报错，报文 DE4 金额为 100",
        "root_cause": "DE4 单位是分，100 表示 1 元，与退款申请金额 100 元不符",
        "conclusion": "金额字段单位搞错导致金额不合法，改为 10000 后通过",
        "action": "排查金额问题先确认 DE4 是否按分填写（n12 左补零）",
        "tags": ["无效金额", "DE4", "分", "退款", "单位"],
    },
    {
        "case_id": "C-2026-0704",
        "code": "05",
        "symptom": "境内商户刷境外发行卡片被拒",
        "root_cause": "发卡行未开通该卡的境内交易功能",
        "conclusion": "联系发卡行开通后恢复；非本方系统问题",
        "action": "外卡 05 优先请持卡人联系发卡行",
        "tags": ["不予受理", "外卡", "发卡行", "跨境"],
    },
    {
        "case_id": "C-2026-0820",
        "code": "79",
        "symptom": "新接入机构首笔交易报格式错误",
        "root_cause": "自定义域 DE60 长度超出机构规范",
        "conclusion": "按机构报文规范截断 DE60 后通过",
        "action": "格式错误按机构规范逐字段核对，重点看自定义域",
        "tags": ["格式错误", "DE60", "自定义域", "长度"],
    },
]


# ----------------------------------------------------------------------
# 工具函数：只查事实，不下排查结论
# ----------------------------------------------------------------------
def lookup_response_code(code: str) -> dict[str, Any]:
    """查 DE39 响应码：含义、归因类别、常见原因、建议动作、是否可重试。"""
    key = str(code).strip().zfill(2)
    info = RESPONSE_CODES.get(key)
    if not info:
        return {
            "error": f"未知响应码 {code}",
            "hint": "可用码：" + ", ".join(sorted(RESPONSE_CODES)),
        }
    return {
        "code": key,
        "meaning": info["meaning"],
        "category": info["category"],
        "category_cn": CATEGORY_CN[info["category"]],
        "causes": info["causes"],
        "actions": info["actions"],
        "retry_allowed": info["retry"],
    }


def mask_pan(pan: str) -> str:
    """卡号脱敏：只留前 6 后 4。作品集里明文 PAN 是合规红线。

    坑：排查场景拿到的常常**已经是脱敏卡号**。若先过滤非数字再重新脱敏，
    `622202******0123` 会被压成 10 位数字，输出 `6222020123`——星号丢失，
    还会让下游的长度校验误判。已脱敏的值必须原样保留。
    """
    if "*" in pan:
        return pan
    digits = "".join(c for c in pan if c.isdigit())
    if len(digits) < 10:
        return "*" * len(digits)
    return digits[:6] + "*" * (len(digits) - 10) + digits[-4:]


def detect_bin_scheme(pan: str) -> str:
    """粗粒度 BIN 判定：仅作辅助线索，真实 BIN 表由卡组织下发。"""
    digits = "".join(c for c in pan if c.isdigit())
    if not digits:
        return "Unknown"
    if digits.startswith("62"):
        return "UnionPay"
    if digits.startswith("4"):
        return "Visa"
    if digits[:2] in {"51", "52", "53", "54", "55"}:
        return "MasterCard"
    if digits[:2] in {"34", "37"}:
        return "Amex"
    if "3528" <= digits[:4] <= "3589":
        return "JCB"
    return "Unknown"


PAN_LENGTHS: dict[str, set[int]] = {
    "UnionPay": {16, 17, 18, 19},
    "Visa": {13, 16, 19},
    "MasterCard": {16},
    "Amex": {15},
    "JCB": {16, 17, 18, 19},
}


def parse_iso8583(fields: dict[str, Any]) -> dict[str, Any]:
    """解析 8583 关键字段，输出可读的交易画像（不判断对错，判断交给 analyze_anomaly）。

    入参是 DE 号到字段值的映射，例如 {"0": "0200", "4": "000000001000", "39": "51"}。
    字段号会自动去掉 "DE" 前缀，支持 "DE39" 和 "39" 两种写法。
    """
    normalized: dict[str, str] = {}
    for key, value in fields.items():
        de = str(key).upper().replace("DE", "").strip()
        normalized[de] = str(value)

    mti = normalized.get("0", "")
    amount_raw = normalized.get("4", "")
    amount_yuan: float | None = None
    if amount_raw.isdigit():
        amount_yuan = int(amount_raw) / 100

    pan_raw = normalized.get("2", "")
    code = normalized.get("39", "")

    profile: dict[str, Any] = {
        "field_count": len(normalized),
        "present_fields": sorted(normalized, key=lambda x: int(x) if x.isdigit() else 999),
        "mti": {"code": mti, "name": MTI_TYPES.get(mti, "未知 MTI")} if mti else None,
        "processing_code": normalized.get("3"),
        "processing_name": PROCESSING_PREFIX.get(normalized.get("3", "")[:2], "未知"),
        "amount_yuan": amount_yuan,
        "amount_raw": amount_raw or None,
        "currency": None,
        "mcc": normalized.get("18"),
        "trace": normalized.get("11"),
        "datetime": normalized.get("7"),
        "local_time": normalized.get("12"),
        "local_date": normalized.get("13"),
        "acquirer_id": normalized.get("32"),
        "issuer_id": normalized.get("33"),
        "pan_masked": mask_pan(pan_raw) if pan_raw else None,
        "input_mode": None,
        "auth_code": normalized.get("38"),
        "response_code": code or None,
        "response_meaning": RESPONSE_CODES.get(code, {}).get("meaning") if code else None,
        "terminal_id": normalized.get("41"),
        "merchant_id": normalized.get("42"),
        "has_ic_data": "55" in normalized,
        "has_pin": "52" in normalized,
        "has_mac": "64" in normalized,
    }
    currency = normalized.get("49")
    if currency:
        profile["currency"] = f"{currency} ({CURRENCIES.get(currency, '未知币种')})"
    input_mode = normalized.get("22")
    if input_mode:
        profile["input_mode"] = {
            "code": input_mode,
            "name": INPUT_MODES.get(input_mode, "未知输入方式"),
        }
    return {"profile": profile, "raw_fields": normalized}


def analyze_anomaly(
    fields: dict[str, Any], claimed_scheme: str = "UnionPay"
) -> dict[str, Any]:
    """字段一致性检查：把支付老手排查时会先看的东西做成硬检查。

    坑：DE42 商户号 15 位、DE12 时间 6 位都是合法字段，
    脱敏检测只看 \\d{15,19} 会误报。这里只检查 DE2/DE35 两个字段，
    且排除已含 * 的脱敏值。
    """
    parsed = parse_iso8583(fields)
    raw = parsed["raw_fields"]
    checks: list[dict[str, str]] = []

    def add(name: str, status: str, detail: str) -> None:
        checks.append({"name": name, "status": status, "detail": detail})

    # 1. PAN 泄露检查：只看 DE2/DE35
    pan = raw.get("2", "")
    pan_digits = "".join(c for c in pan if c.isdigit())
    if pan_digits and "*" not in pan and 16 <= len(pan_digits) <= 19:
        add("PAN 脱敏", "FAIL", f"DE2 疑似完整卡号（{len(pan_digits)} 位），必须脱敏")
    elif pan_digits:
        add("PAN 脱敏", "PASS", f"DE2 已脱敏：{mask_pan(pan)}")
    else:
        add("PAN 脱敏", "WARN", "报文缺少 DE2，无法核对卡号")

    track2 = raw.get("35", "")
    if track2 and "*" not in track2 and len("".join(c for c in track2 if c.isdigit())) >= 16:
        add("二磁道脱敏", "FAIL", "DE35 二磁道疑似含完整卡号")
    else:
        add("二磁道脱敏", "PASS", "DE35 无明文卡号风险")

    # 2. BIN 与卡组织一致性（payment-agent 里模型自己发现的那个点，这里固化）
    if pan_digits:
        detected = detect_bin_scheme(pan_digits)
        if detected != "Unknown" and detected != claimed_scheme:
            add(
                "BIN 与卡组织",
                "FAIL",
                f"卡号 BIN 判定为 {detected}，但声明 {claimed_scheme}；可能路由到错误通道",
            )
        elif detected == "Unknown":
            add("BIN 与卡组织", "WARN", f"BIN {pan_digits[:4]} 不在演示判定表，需查卡组织 BIN 库")
        else:
            add("BIN 与卡组织", "PASS", f"BIN 与声明的 {claimed_scheme} 一致")

        allowed = PAN_LENGTHS.get(claimed_scheme)
        if "*" in pan:
            # 脱敏后中间位数被遮蔽，无法校验完整长度。不能拿脱敏串的数字位数去比，
            # 否则每一笔正常交易都会报「卡号长度错误」。这是排查工具的常见误报源。
            add("卡号长度", "PASS", f"卡号已脱敏（{mask_pan(pan)}），跳过长度校验")
        elif allowed and len(pan_digits) not in allowed:
            add(
                "卡号长度",
                "FAIL",
                f"{claimed_scheme} 卡号应为 {sorted(allowed)} 位，实际 {len(pan_digits)} 位",
            )
        else:
            add("卡号长度", "PASS", f"{len(pan_digits)} 位，符合 {claimed_scheme} 常见长度")

    # 3. MTI 与处理码自洽
    mti = raw.get("0", "")
    pc = raw.get("3", "")
    expected = MTI_EXPECTED_PREFIX.get(mti)
    if expected and pc[:2] != expected:
        add(
            "MTI 与处理码",
            "FAIL",
            f"MTI {mti}（{MTI_TYPES[mti]}）应配处理码前缀 {expected}，实际 {pc[:2]}",
        )
    elif expected:
        add("MTI 与处理码", "PASS", f"{mti} + {pc}，自洽")
    else:
        add("MTI 与处理码", "WARN", f"MTI {mti or '缺失'} 无自洽校验规则")

    # 4. 金额字段（n12，单位分）
    amount_raw = raw.get("4", "")
    if not amount_raw:
        add("金额字段", "FAIL", "缺少 DE4 交易金额")
    elif not amount_raw.isdigit() or len(amount_raw) > 12:
        add("金额字段", "FAIL", f"DE4 必须是 ≤12 位数字，实际 {amount_raw!r}")
    elif int(amount_raw) == 0:
        add("金额字段", "FAIL", "DE4 金额为 0，与 13 无效金额典型特征吻合")
    else:
        add("金额字段", "PASS", f"DE4={amount_raw}，即 ¥{int(amount_raw) / 100:,.2f}")

    # 5. 追溯字段完整性
    if not raw.get("11"):
        add("TRACE 可追溯", "FAIL", "缺少 DE11 系统跟踪号，无法查流水和冲正")
    else:
        add("TRACE 可追溯", "PASS", f"TRACE {raw['11']}")

    # 6. 输入方式风险
    input_mode = raw.get("22", "")
    if input_mode in {"051", "052"}:
        add("输入方式", "WARN", f"{input_mode} {INPUT_MODES[input_mode]}，手工输入卡号风险高")
    elif input_mode:
        add("输入方式", "PASS", f"{input_mode} {INPUT_MODES.get(input_mode, '未知')}")

    # 7. 响应码与报文类型是否自洽
    code = raw.get("39", "")
    if mti.endswith("00") and code:
        add("请求/响应匹配", "WARN", f"MTI {mti} 是请求报文，却带响应码 DE39={code}")
    elif code:
        add("请求/响应匹配", "PASS", f"响应码 {code} 与报文类型无冲突")

    fails = [c for c in checks if c["status"] == "FAIL"]
    warns = [c for c in checks if c["status"] == "WARN"]
    risk = "high" if fails else ("medium" if warns else "low")
    # 坑：WARN 不能混进 suspects。排查输入本来就是「响应码 + 请求报文字段」，
    # 「MTI 0200 却带 DE39」是常态提示，不是根因。若混进去，每份报告的第一条
    # 根因都会是这个提示，把真正的发卡行/通道原因挤到后面。
    return {
        "risk_level": risk,
        "checks": checks,
        "suspects": [c["detail"] for c in fails],
        "warnings": [c["detail"] for c in warns],
        "fail_count": len(fails),
        "warn_count": len(warns),
    }


def check_channel_status(channel_id: str) -> dict[str, Any]:
    """查通道当前状态、负载、维护窗口和最近事件。批量失败先查这里。"""
    key = str(channel_id).strip().lower()
    info = CHANNEL_STATUS.get(key)
    if not info:
        return {
            "error": f"未知通道 {channel_id}",
            "available": ", ".join(CHANNEL_STATUS),
        }
    return {"channel_id": key, **info}


def find_similar_cases(code: str, keywords: str = "") -> dict[str, Any]:
    """按响应码 + 关键词查历史案例。keywords 用逗号分隔，任一命中即可。"""
    key = str(code).strip().zfill(2)
    kws = [k.strip() for k in keywords.split(",") if k.strip()]
    matched = []
    for case in CASES:
        if case["code"] != key:
            continue
        haystack = " ".join(
            [case["symptom"], case["root_cause"], case["conclusion"], *case["tags"]]
        )
        if kws and not any(k in haystack for k in kws):
            continue
        matched.append(case)
    return {"code": key, "keywords": kws, "count": len(matched), "cases": matched}


def check_reconciliation(trace_no: str, amount: float) -> dict[str, Any]:
    """模拟按 TRACE 查流水与清算文件，识别单边账/重复扣款风险。

    坑：这是**确定性演示逻辑**（按 TRACE 末位分流），不是真实流水查询。
    README 里标注清楚，避免作品集被追问时说不清数据来源。
    """
    trace = str(trace_no).strip()
    if not trace.isdigit() or len(trace) != 6:
        return {"error": "TRACE 必须是 6 位数字", "example": "123456"}
    last = int(trace[-1])
    if last <= 3:
        payment, settlement, side = "已扣款", "清算在途", True
        action = "扣款已发生但回执异常，属单边账风险；先发起冲正，禁止直接重试"
    elif last <= 6:
        payment, settlement, side = "已扣款", "已入清算文件", False
        action = "流水与清算一致，无需冲正；如商户未收到回执，补发回执即可"
    else:
        payment, settlement, side = "未扣款", "无记录", False
        action = "确认未扣款，可在排除故障后重试；重试必须复用原 TRACE 防重复"
    return {
        "trace": trace,
        "amount": amount,
        "payment_status": payment,
        "settlement_status": settlement,
        "is_side_ledger": side,
        "action": action,
        "source": "演示数据：按 TRACE 末位确定性映射，生产需接真实流水系统",
    }


# ----------------------------------------------------------------------
# Function Calling schema
# ----------------------------------------------------------------------
TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "lookup_response_code",
            "description": "查 ISO 8583 DE39 响应码的含义、归因类别、常见原因、建议动作和是否允许重试。排查第一步。",
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "2 位响应码，如 51、14、80"}
                },
                "required": ["code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "parse_iso8583",
            "description": "解析 8583 关键字段，输出交易画像（MTI、金额、TRACE、机构、卡组织、输入方式等）。不下对错判断。",
            "parameters": {
                "type": "object",
                "properties": {
                    "fields": {
                        "type": "object",
                        "description": "DE 号到字段值的映射，键可用 '39' 或 'DE39'",
                        "additionalProperties": {"type": "string"},
                    }
                },
                "required": ["fields"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "analyze_anomaly",
            "description": "字段一致性检查：PAN 脱敏、BIN 与卡组织、MTI 与处理码、金额单位、TRACE、输入方式风险。输出风险等级与疑点。",
            "parameters": {
                "type": "object",
                "properties": {
                    "fields": {
                        "type": "object",
                        "description": "DE 号到字段值的映射",
                        "additionalProperties": {"type": "string"},
                    },
                    "claimed_scheme": {
                        "type": "string",
                        "description": "声明的卡组织：UnionPay/Visa/MasterCard/JCB/Amex",
                    },
                },
                "required": ["fields"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_channel_status",
            "description": "查收单通道当前状态、负载、维护窗口和最近故障事件。批量失败或超时/系统故障类错误必查。",
            "parameters": {
                "type": "object",
                "properties": {
                    "channel_id": {
                        "type": "string",
                        "description": "通道 ID：unionpay/allinpay/lakala/kuaiqian/unionpay_intl",
                    }
                },
                "required": ["channel_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "find_similar_cases",
            "description": "按响应码和症状关键词查历史排查案例，返回根因与处置动作。",
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "响应码，如 55"},
                    "keywords": {
                        "type": "string",
                        "description": "症状关键词，逗号分隔，如 '降级,磁条,密码错'",
                    },
                },
                "required": ["code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_reconciliation",
            "description": "按 TRACE 查流水和清算文件状态，识别单边账、重复扣款风险，给出冲正建议。",
            "parameters": {
                "type": "object",
                "properties": {
                    "trace_no": {"type": "string", "description": "6 位系统跟踪号 DE11"},
                    "amount": {"type": "number", "description": "交易金额（元）"},
                },
                "required": ["trace_no", "amount"],
            },
        },
    },
]

TOOL_DISPATCH = {
    "lookup_response_code": lookup_response_code,
    "parse_iso8583": parse_iso8583,
    "analyze_anomaly": analyze_anomaly,
    "check_channel_status": check_channel_status,
    "find_similar_cases": find_similar_cases,
    "check_reconciliation": check_reconciliation,
}


def call_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    """统一工具入口：异常回喂给模型让它自己纠正，不吞掉。"""
    fn = TOOL_DISPATCH.get(name)
    if not fn:
        return {"error": f"未知工具 {name}"}
    try:
        return fn(**args)
    except Exception as exc:  # noqa: BLE001 - 回喂是刻意设计
        return {"error": f"{type(exc).__name__}: {exc}"}
