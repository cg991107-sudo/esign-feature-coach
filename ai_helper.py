# -*- coding: utf-8 -*-
"""
AI 辅助模块：根据功能场景/价值自动生成考题，并自动判定商务回答。

判分策略：
1. 优先调用 OpenAI 兼容接口（配置环境变量 OPENAI_API_KEY 后生效）
2. 未配置 key 时降级为「关键词覆盖率」规则判分，保证本地/无网也能跑

部署到 Render 后，在环境变量里填 OPENAI_API_KEY 即可启用真 AI 判分。
"""
import os
import sys
import json
import re
import random
import urllib.request
import urllib.error
from difflib import SequenceMatcher


# ---------- AI 中转站配置缓存（由 app.py 的 before_request 注入）----------
# 结构：{"api_key": str|None, "base_url": str, "model": str}
# 优先级：DB > 环境变量 > 默认值
_AI_CFG_CACHE = None

_LAST_AI_STATUS = {"ok": False, "msg": "尚未调用"}


def get_ai_status():
    """返回最近一次 AI 调用状态，供前端展示「AI 是否可用」。"""
    return dict(_LAST_AI_STATUS)


def refresh_ai_cache(db):
    """尝试从 app_settings 表加载最新配置到内存；失败则设为 None。"""
    global _AI_CFG_CACHE
    if db is None:
        return
    try:
        row = db.execute(
            "SELECT ai_api_key, ai_base_url, ai_model FROM app_settings WHERE id=1"
        ).fetchone()
        if row is None:
            _AI_CFG_CACHE = None
            return

        # sqlite3.Row / psycopg2 的 DictRow 都不支持 .get()，统一转字典后取值
        row = dict(row)
        api_key = (row.get("ai_api_key") or "").strip()
        if not api_key:
            _AI_CFG_CACHE = None
            return
        _AI_CFG_CACHE = {
            "api_key": api_key,
            "base_url": (row.get("ai_base_url") or "").strip()
                        or "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "model": (row.get("ai_model") or "").strip() or "qwen-plus",
        }
    except Exception as e:
        # 记录真实原因，避免配置读不到时无从排查
        print(f"[ai_helper] refresh_ai_cache 失败: {type(e).__name__}: {e}",
              file=sys.stderr, flush=True)
        _AI_CFG_CACHE = None


def get_ai_config_summary():
    """返回当前中转站摘要（key 脱敏），用于前端显示。"""
    cfg = _AI_CFG_CACHE
    if not cfg:
        return None
    key_raw = cfg["api_key"] or ""
    preview = key_raw[:4] + "****" + key_raw[-4:] if len(key_raw) >= 8 else "已配置"
    return {"base_url": cfg["base_url"], "model": cfg["model"],
            "preview_key": preview, "has_key": bool(key_raw)}


# ---------- AI 在线测试接口 ----------

def ai_test_from_db():
    """用当前 DB 配置发一次极小请求，验证连通性。返回 {ok, msg, detail, response}.

    诊断分层：DNS 解析 → TCP 连通 → HTTP 请求，逐层给出可定位的失败原因，
    避免只返回一句 "timed out" 无法判断问题在域名、网络还是凭证。
    """
    cfg = _AI_CFG_CACHE
    if not cfg or not cfg.get("api_key"):
        return {"ok": False, "msg": "未配置 AI 中转站", "detail": None}

    base = (cfg.get("base_url") or "").rstrip("/")
    model = cfg.get("model", "qwen-plus")
    key = cfg["api_key"]
    detail = {"base_url": base, "model": model}

    # 配置形状校验：Base URL 必须是完整 http(s) 地址
    if not base:
        return {"ok": False, "msg": "Base URL 为空，请填写完整地址，例如 https://api.deepseek.com/v1",
                "detail": detail}
    if not base.startswith(("http://", "https://")):
        return {"ok": False,
                "msg": f"Base URL 必须以 http:// 或 https:// 开头，当前是「{base}」",
                "detail": detail}
    # 常见误填：把完整接口路径也填进来了
    if "/chat/completions" in base:
        return {"ok": False,
                "msg": "Base URL 不要包含 /chat/completions，只填到 /v1 这一层即可",
                "detail": detail}

    # ---- 第一层：DNS 解析 + 端口连通性预检 ----
    try:
        from urllib.parse import urlparse
        import socket
        parsed = urlparse(base)
        host = parsed.hostname
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        if not host:
            return {"ok": False, "msg": f"无法从 Base URL 解析出域名：「{base}」", "detail": detail}
        try:
            ip = socket.gethostbyname(host)
        except socket.gaierror as e:
            return {"ok": False,
                    "msg": f"域名解析失败：{host} 无法解析（{e}）。请检查域名拼写，"
                           f"或该域名是否只在内网可达。",
                    "detail": {**detail, "stage": "dns", "host": host}}
        # 内网地址从公网服务器必然连不通，提前给明确提示
        is_private = (ip.startswith(("10.", "192.168.", "127.", "169.254."))
                      or ip.startswith("172.16.") or ip.startswith("172.17.")
                      or ip.startswith("172.18.") or ip.startswith("172.19.")
                      or any(ip.startswith(f"172.{n}.") for n in range(20, 32)))
        try:
            with socket.create_connection((host, port), timeout=8):
                pass
        except (socket.timeout, OSError) as e:
            hint = ""
            if is_private:
                hint = (f"该地址解析到内网 IP {ip}，运行在 Render（新加坡）的服务器"
                        f"无法访问你的内网/本机。")
            return {"ok": False,
                    "msg": f"TCP 连接 {host}:{port} 失败（{e}）。{hint}"
                           f"可能原因：服务未启动、端口未开放、防火墙拦截，"
                           f"或地址只在内网可达。",
                    "detail": {**detail, "stage": "tcp", "host": host, "ip": ip, "port": port}}
    except Exception as e:
        # 预检本身出错不阻断，继续尝试真实请求
        print(f"[ai_helper] 连通性预检异常: {type(e).__name__}: {e}", file=sys.stderr, flush=True)

    # ---- 第二层：真实 HTTP 请求 ----
    try:
        # 阿里云百炼（以及部分兼容端点）要求：启用 response_format=json_object 时，
        # messages 中必须出现 "json" 字样，否则报 400。这里显式带上。
        payload = {
            "model": model,
            "messages": [{"role": "user",
                          "content": "请只输出一个 json 对象，形如 {\"ok\":true}"}],
            "temperature": 0.4, "max_tokens": 20,
            "response_format": {"type": "json_object"},
        }
        req = urllib.request.Request(
            base + "/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        content = data["choices"][0]["message"]["content"]
        return {"ok": True, "msg": f"连接成功 ({model})", "detail": detail,
                "response": content[:200]}
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", errors="ignore")[:300]
        except Exception:
            pass
        hint = ""
        if e.code == 400 and "json" in body.lower() and "response_format" in body.lower():
            hint = ("该端点启用 JSON 模式时要求提示词中出现 json 字样，"
                    "如仍失败请在设置页把模型换成支持 JSON 模式的版本。")
        elif e.code == 401:
            hint = "API Key 无效或未被中转站接受。"
        elif e.code == 403:
            hint = "Key 无权限访问该模型，或中转站在拒绝本服务端 IP。"
        elif e.code == 404:
            hint = "接口路径不存在，检查 Base URL 是否要带 /v1。"
        elif e.code == 429:
            hint = "请求过于频繁或额度用尽。"
        elif 500 <= e.code < 600:
            hint = "中转站内部错误，检查其后端渠道是否可用。"
        return {"ok": False, "msg": f"HTTP {e.code}: {body} {hint}".strip(),
                "detail": {**detail, "stage": "http", "status": e.code}}
    except Exception as e:
        return {"ok": False,
                "msg": f"{type(e).__name__}: {e}（TCP 已通但 HTTP 请求未完成，"
                       f"可能是中转站响应过慢、返回了非标准数据，或 TLS 握手失败）",
                "detail": {**detail, "stage": "http"}}


def _parse_json_response(raw):
    """解析模型返回的 JSON，兼容偶尔包裹的 Markdown 代码块。"""
    if not raw:
        return None
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned[cleaned.find("\n") + 1:]
        if cleaned.rstrip().endswith("```"):
            cleaned = cleaned.rstrip()[:-3].strip()
    try:
        return json.loads(cleaned)
    except Exception:
        return None


def _options_are_too_similar(options):
    """检测选项是否只是换词改写，避免出现看起来都正确的选项。"""
    cleaned = [re.sub(r"[A-Da-d][.、:：)）]\s*", "", str(o)).strip() for o in options]
    for i in range(len(cleaned)):
        for j in range(i + 1, len(cleaned)):
            if SequenceMatcher(None, cleaned[i], cleaned[j]).ratio() >= 0.78:
                return True
    return False


def _scenario_phrase(scenario, fallback="客户需要提升签署效率"):
    """提炼一段适合放进题干的场景描述，避免题目只剩功能名。"""
    text = re.sub(r"\s+", " ", str(scenario or "")).strip()
    if not text:
        return fallback
    # 题干保留业务动作/痛点，不把整段场景说明全部塞进题目。
    text = re.split(r"[。；;\n]", text)[0].strip(" ，,：:")
    return text[:42] if text else fallback


def _question_contains_scenario(question, scenario):
    """判断题干是否至少带入一个场景关键词，拦截泛泛的功能记忆题。"""
    if not scenario:
        return True
    q = re.sub(r"\s+", "", str(question or ""))
    phrase = _scenario_phrase(scenario, "")
    if not phrase:
        return True
    # 连续四字片段比单字更能证明题干确实引用了业务场景。
    compact = re.sub(r"\s+", "", phrase)
    chunks = [compact[i:i + 4] for i in range(max(0, len(compact) - 3))]
    return any(chunk in q for chunk in chunks if len(chunk) >= 3)


def _question_contains_feature(question, feature_name):
    """题干必须点名当前功能，避免生成成通用电子签题。"""
    q = re.sub(r"\s+", "", str(question or ""))
    name = re.sub(r"\s+", "", str(feature_name or ""))
    return not name or name in q


def _llm_chat(system, user, max_tokens=600):
    """调用 OpenAI 兼容接口，返回文本；任何异常都不会向外冒。
    
    配置优先级：DB 中转站缓存 > 环境变量 OPENAI_* > 默认值
    
    DB 中的 ai_api_key 为空时自动降级到环境变量模式，保证服务可用。"""
    global _LAST_AI_STATUS
    try:
        # 1. 先尝试从 DB 缓存读取（由 app.py before_request 注入）
        cfg = _AI_CFG_CACHE
        key = (cfg or {}).get("api_key") if cfg else None
        base_url = None
        model = None
        if key:
            base_url = cfg.get("base_url")
            model = cfg.get("model")

        # 2. 如果 DB 没配 key，回退到环境变量
        if not key:
            key = os.environ.get("OPENAI_API_KEY", "")

        if not key:
            _LAST_AI_STATUS = {"ok": False, "msg": "未配置 AI API Key（规则判分）"}
            return None

        # 3. 确定 endpoint / model
        if base_url is None:
            base_url = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        if model is None:
            model = os.environ.get("OPENAI_MODEL", "gpt-4o-mini")

        def _do_request(use_json_mode):
            sys_content = system
            user_content = user
            payload = {
                "model": model,
                "messages": [
                    {"role": "system", "content": sys_content},
                    {"role": "user", "content": user_content},
                ],
                "temperature": 0.4,
                "max_tokens": max_tokens,
            }
            if use_json_mode:
                # 阿里云百炼等端点要求：启用 json_object 时提示词中必须出现 "json" 字样，
                # 否则直接 400。这里在缺失时补一句，避免整次调用失败。
                if "json" not in (sys_content + user_content).lower():
                    payload["messages"][-1]["content"] = user_content + "\n\n请只输出 json，不要额外文字。"
                payload["response_format"] = {"type": "json_object"}
            req = urllib.request.Request(
                base_url + "/chat/completions",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            return data["choices"][0]["message"]["content"]

        # 第一次带 JSON 模式；若失败去掉重试一次
        for attempt, use_json in enumerate([True, False]):
            try:
                content = _do_request(use_json)
                _LAST_AI_STATUS = {"ok": True, "msg": f"AI 调用成功（model={model}）"}
                return content
            except urllib.error.HTTPError as e:
                body = ""
                try:
                    body = e.read().decode("utf-8", errors="ignore")[:300]
                except Exception:
                    pass
                msg = f"AI 调用失败 HTTP {e.code}: {body}"
                print(f"[ai_helper] attempt={attempt} {msg}", file=sys.stderr, flush=True)
                _LAST_AI_STATUS = {"ok": False, "msg": msg}
                # 401/403 是凭证问题，不重试；其它错误（如 JSON 模式 400）重试一次去掉 response_format
                if e.code in (401, 403) or attempt == 1:
                    return None
                continue
            except Exception as e:
                msg = f"AI 调用异常: {type(e).__name__}: {e}"
                print(f"[ai_helper] attempt={attempt} {msg}", file=sys.stderr, flush=True)
                if attempt == 0:
                    continue
                _LAST_AI_STATUS = {"ok": False, "msg": msg}
                return None
        _LAST_AI_STATUS = {"ok": False, "msg": "AI 调用失败（已重试，详见 Render Logs）"}
        return None
    except BaseException as e:  # 兜底：任何异常都吞掉，绝不外冒
        msg = f"AI 兜底异常: {type(e).__name__}: {e}"
        try:
            print(f"[ai_helper] {msg}", file=sys.stderr, flush=True)
        except Exception:
            pass
        try:
            _LAST_AI_STATUS = {"ok": False, "msg": msg}
        except Exception:
            pass
        return None


def ai_test():
    """主动发一次极小请求，验证 AI 配置是否可用。返回 {ok, msg, detail}。"""
    try:
        key = os.environ.get("OPENAI_API_KEY")
        base = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        model = os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
        info = {"configured": bool(key), "base_url": base, "model": model}
        if not key:
            return {"ok": False, "msg": "未配置 OPENAI_API_KEY", "detail": info}
        raw = _llm_chat("你是测试助手", "回复两个字的JSON: {\"ok\":true}", max_tokens=20)
        status = get_ai_status()
        return {"ok": status.get("ok", False),
                "msg": status.get("msg", ""),
                "detail": info,
                "response": (raw[:200] if raw else None)}
    except BaseException as e:
        return {"ok": False, "msg": f"自检接口异常: {type(e).__name__}: {e}",
                "detail": {"configured": bool(os.environ.get("OPENAI_API_KEY")),
                           "base_url": os.environ.get("OPENAI_BASE_URL", ""),
                           "model": os.environ.get("OPENAI_MODEL", "")}}


# e签宝产品能力知识库：供场景/价值生成时锚定到具体产品功能，避免输出空泛的通用话术
ESIGN_PRODUCT_KNOWLEDGE = (
    "e签宝核心产品能力（生成时必须结合其中 2-3 项具体能力）：\n"
    "1. 实名认证：个人实名（手机号三要素、银行卡四要素、人脸活体）、企业实名（营业执照、对公打款验证、法人授权），是签署前身份可信的基础。\n"
    "2. 电子签名/电子合同签署：SaaS 网页签署、微信签、短信签、链接签、批量签署、顺序/无序签署、骑缝章、表单签，支持 PC/移动全端。\n"
    "3. 数字证书：CA 证书签发与托管、国密 SM2 证书、UKey 证书，满足等保/国密合规要求。\n"
    "4. 电子印章：印章制作与管控、智能印控、用印审批流、印章权限分级，防止乱盖章。\n"
    "5. 合同管理：合同模板库、在线起草/编辑、合同审批流、合同分类与检索、到期提醒、合同到期自动续签提醒。\n"
    "6. 存证出证：区块链存证、可信时间戳、原文加密保全、公证处/司法鉴定直连、一键出证，保障司法采信。\n"
    "7. 智能审核（AI）：合同风险条款 AI 审查、关键信息提取、合规校验。\n"
    "8. 开放平台/API：与企业 OA、ERP、CRM、HR、业务系统深度集成，支持私有化/混合云部署。\n"
    "9. 行业方案：政务、金融、人力资源、医疗、房地产、物流、制造等垂直场景模板。\n"
    "10. 合规资质：符合《电子签名法》、等保三级、国密算法、ISO27001，具备 CA 牌照。"
)


def ai_generate_scenario_value(feature_name, category="", code=""):
    """根据功能名称，AI 生成使用场景和价值点，供 SFR 参考和修改。

    返回 {"scenario": str, "value_point": str, "related_products": str}，AI 不可用时返回空字符串。
    关键点：必须结合 e签宝 的具体产品能力，不能只写泛泛的"提升效率/降低成本"。
    动态产品知识从 ai-hub 知识库检索获取（替换硬编码的 ESIGN_PRODUCT_KNOWLEDGE）。
    """
    # 从 ai-hub 知识库检索最新产品上下文（替代硬编码常量）
    try:
        from ai_hub_client import fetch_product_context
        kb_content = fetch_product_context(feature_name, category, code)
    except Exception as e:
        kb_content = ""

    if kb_content:
        system_knowledge = f"""以下是从内部知识库检索到的相关产品内容，请结合这些具体内容来生成场景和价值点，不要编造：
{kb_content}

如果上述内容不够充分，也可以结合以下 e签宝 核心产品能力：
"""
    else:
        system_knowledge = "以下是 e签宝 的核心产品能力，你在生成场景和价值时必须结合其中具体的能力点，不能只写泛泛的“提升效率、降低成本”，而要落到 e签宝 实际能做什么上：\n"

    system_knowledge += (
        "1. 实名认证：个人实名（手机号三要素、银行卡四要素、人脸活体）、企业实名（营业执照、对公打款验证、法人授权），是签署前身份可信的基础。\n"
        "2. 电子签名/电子合同签署：SaaS 网页签署、微信签、短信签、链接签、批量签署、顺序/无序签署、骑缝章、表单签，支持 PC/移动全端。\n"
        "3. 数字证书：CA 证书签发与托管、国密 SM2 证书、UKey 证书，满足等保/国密合规要求。\n"
        "4. 电子印章：印章制作与管控、智能印控、用印审批流、印章权限分级，防止乱盖章。\n"
        "5. 合同管理：合同模板库、在线起草/编辑、合同审批流、合同分类与检索、到期提醒、合同到期自动续签提醒。\n"
        "6. 存证出证：区块链存证、可信时间戳、原文加密保全、公证处/司法鉴定直连、一键出证，保障司法采信。\n"
        "7. 智能审核（AI）：合同风险条款 AI 审查、关键信息提取、合规校验。\n"
        "8. 开放平台/API：与企业 OA、ERP、CRM、HR、业务系统深度集成，支持私有化/混合云部署。\n"
        "9. 行业方案：政务、金融、人力资源、医疗、房地产、物流、制造等垂直场景模板。\n"
        "10. 合规资质：符合《电子签名法》、等保三级、国密算法、ISO27001，具备 CA 牌照。"
    )
    user = (
        f"功能名称：{feature_name}\n"
        f"功能编码：{code or '（无）'}\n"
        f"功能分类：{category or '（无）'}\n\n"
        "请生成 JSON：\n"
        '{"scenario":"2-4句话描述客户业务场景和具体痛点，结合 e签宝 产品能力",'
        '"value_point":"3-4条核心价值，每条一行并点名对应 e签宝 产品能力，带量化数据",'
        '"related_products":"2-4个相关 e签宝 产品能力，顿号分隔"}\n'
        "只输出 JSON。"
    )
    raw = _llm_chat(system_knowledge, user, max_tokens=800)
    if raw:
        # 去掉可能包裹的 markdown 代码块
        cleaned = raw.strip()
        if cleaned.startswith("```"):
            cleaned = cleaned[cleaned.find("\n") + 1:]
            if cleaned.rstrip().endswith("```"):
                cleaned = cleaned.rstrip()[:-3].strip()
        try:
            d = json.loads(cleaned)
            s = d.get("scenario", "").strip()
            v = d.get("value_point", "").strip()
            rp = d.get("related_products", "").strip()
            if s or v:
                return {"scenario": s, "value_point": v, "related_products": rp}
            return {"scenario": "", "value_point": "", "error": f"AI 返回为空字段，raw: {raw[:300]}"}
        except Exception as e:
            return {"scenario": "", "value_point": "", "error": f"JSON 解析失败: {e}; raw: {raw[:300]}"}
    return {"scenario": "", "value_point": "", "error": get_ai_status().get("msg", "AI 无返回")}


def ai_generate_industry_scenario(industry, recent_titles=None):
    """根据行业检索资料并生成一张可供销售使用的客户场景卡片。"""
    industry = (industry or "").strip()
    if not industry:
        return {"error": "请选择行业"}

    recent_titles = [str(x).strip() for x in (recent_titles or []) if str(x).strip()]
    query = f"{industry} 电子签章 电子合同 印章管理 合同管理 客户场景 行业痛点"
    search_results = []
    search_context = ""
    try:
        from ai_hub_client import search_all_accessible, format_search_results
        found = search_all_accessible(query, max_results=8)
        if isinstance(found, dict):
            search_results = found.get("results", []) or []
            search_context = format_search_results(search_results)
    except Exception as e:
        print(f"[ai_helper] industry search failed: {e}", file=sys.stderr, flush=True)

    recent_text = "、".join(recent_titles[:20]) or "无"
    system = (
        "你是e签宝行业解决方案顾问。请基于检索资料，生成一张给SFR和商务使用的行业客户场景卡片。\n"
        "要求：\n"
        "1. 只选择一个具体、可销售的业务场景，不要写成泛泛的行业介绍。\n"
        "2. 痛点必须落到合同签署、印章管控、审批、归档、存证、系统集成等业务环节。\n"
        "3. e签宝解决方案只能使用已知产品能力，不得编造不存在的功能、客户案例或量化成效。\n"
        "4. 没有可靠数字时不要编造百分比和金额；可用“缩短周期、减少人工跟进”等定性表达。\n"
        "5. 生成内容要适合销售群分享，语言简洁、具体、可执行。\n"
        "6. 只输出合法JSON，不要输出Markdown代码块。\n\n"
        + ESIGN_PRODUCT_KNOWLEDGE
    )
    user = (
        f"目标行业：{industry}\n"
        f"近期已经生成过的场景标题（不得重复）：{recent_text}\n\n"
        f"检索资料：\n{search_context or '本次没有检索到内部资料，请基于通用行业知识谨慎生成，并将sources留空。'}\n\n"
        "请输出如下JSON结构：\n"
        '{"title":"20字以内的场景标题",'
        '"background":"2-3句话行业背景",'
        '"pain_points":["痛点1","痛点2","痛点3"],'
        '"customer_roles":["客户角色1","客户角色2"],'
        '"diagnosis_questions":["销售诊断问题1","销售诊断问题2","销售诊断问题3"],'
        '"solution":"一段结合2-4项e签宝能力的解决方案",'
        '"related_capabilities":["关联能力1","关联能力2"],'
        '"sales_script":"一段销售开场或价值话术",'
        '"objection":"客户可能的一个异议",'
        '"objection_response":"针对该异议的建议回应",'
        '"share_summary":"适合发群的简短分享文案",'
        '"sources":[{"title":"资料标题","kb_name":"来源知识库"}]}\n'
        "sources只能从检索资料中选择，不能自行捏造链接；没有资料时返回空数组。"
    )
    raw = _llm_chat(system, user, max_tokens=1600)
    if not raw:
        return {"error": get_ai_status().get("msg", "AI 无返回")}
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned[cleaned.find("\n") + 1:]
        if cleaned.rstrip().endswith("```"):
            cleaned = cleaned.rstrip()[:-3].strip()
    try:
        data = json.loads(cleaned)
    except Exception as e:
        return {"error": f"AI 返回格式无法解析：{e}"}
    if not data.get("title") or not data.get("solution"):
        return {"error": "AI 返回内容不完整，请重新生成"}
    data["industry"] = industry
    data["sources"] = data.get("sources") if isinstance(data.get("sources"), list) else []
    data["search_query"] = query
    return data


def ai_explain_wrong(question, reference, user_answer, judge_reason=""):
    """商务答错时，生成标准正确答案与总结点评，帮助学习吸收。

    返回 {"correct_answer": str, "summary": str}。AI 不可用时返回空字符串。
    """
    system = (
        "你是e签宝售前教练。商务答错了一道题，请用简单、直接的话帮助他学会。\n"
        "要求：\n"
        "- correct_answer：1-2句话，直接说正确答案，必须对应题目和参考要点。\n"
        "- summary：2-3句话，说明错在哪里、记住哪个e签宝能力和客户价值。\n"
        "- 不要重复题干，不要写长篇理论，不要编造数字或产品能力。\n"
        "- 只输出JSON。"
    )
    user = (
        f"题目：{question}\n"
        f"参考答案要点：{reference or '（无）'}\n"
        f"商务回答：{user_answer}\n"
        f"判分依据：{judge_reason or '（无）'}\n\n"
        "请生成 JSON：\n"
        '{"correct_answer":"标准正确答案（结合 e签宝 具体产品功能）",'
        '"summary":"总结点评：错在哪、对应 e签宝 产品能力、记忆要点"}\n'
        "只输出 JSON。"
    )
    raw = _llm_chat(system, user, max_tokens=500)
    d = _parse_json_response(raw)
    if d:
        ca = str(d.get("correct_answer", "")).strip()
        sm = str(d.get("summary", "")).strip()
        if ca or sm:
            return {"correct_answer": ca, "summary": sm}
    # 没有配置 AI 或调用失败时，也必须给商务留下可学习的答案和解析。
    fallback_answer = reference.strip() if reference else "请围绕题目说明客户场景、核心痛点和对应的 e签宝 产品能力。"
    fallback_summary = (
        "你的回答没有完整覆盖本题的关键要点。"
        "复习时先记住：先说客户痛点，再说对应的 e签宝 能力，最后说明给客户带来的价值。"
    )
    return {"correct_answer": fallback_answer, "summary": fallback_summary}


def ai_generate_quiz(feature_name, scenario, value_point, qtype="multi"):
    """根据功能的场景与价值，生成一道抢答题 + 参考答案要点。
    qtype='multi' 生成多选题（4 选项 + 正确答案）；qtype='qa' 生成开放问答题。
    """
    if qtype == "qa":
        return _generate_qa(feature_name, scenario, value_point)
    return _generate_multi(feature_name, scenario, value_point)


def _generate_multi(feature_name, scenario, value_point):
    system = (
        "你是 e签宝售前教练，正在给商务做日常学习题。\n"
        "请出一道基于真实销售场景、简单直接、只考一个知识点的多选题。\n"
        "规则：\n"
        "1. 题干控制在70字以内，必须同时出现具体功能名称，并带入给定的客户身份/业务动作/痛点中的至少一项，再提出一个明确问题。不能只写通用的电子签题。推荐句式：‘客户在【业务场景】遇到【痛点】时，使用【功能】哪些做法正确？’\n"
        "2. 固定4个选项，每个控制在20字以内，每项只表达一个事实，使用口语化短句。\n"
        "3. 恰好2个正确选项；正确项必须对应‘这个具体功能’在场景中的实际处理方式或客户收益，不能只写泛泛的‘提升效率、加强管理’。\n"
        "4. 两个正确项分别考察不同价值；两个错误项要与正确项有明显语义差异，不能只是替换一两个词，也不能让人感觉同样合理。\n"
        "5. 错误项应直接表达不具备的能力、错误使用方式或明显不适用的场景，不要用‘完全、一定、90%’等词硬设陷阱。\n"
        "6. reference 用2句话说明：客户在什么场景下遇到什么问题，以及这个具体功能的哪项能力如何解决问题，作为答错后的学习解析。"
    )
    user = (
        f"功能名称：{feature_name}\n"
        f"使用场景：{scenario or '（未填写）'}\n"
        f"价值点：{value_point or '（未填写）'}\n\n"
        "请根据以上内容生成1道多选题，严格输出 JSON：\n"
        '{"question":"70字以内、同时包含功能名称和客户场景的题干",'
        '"options":["20字以内且互相差异明显的选项1","选项2","选项3","选项4"],'
        '"correct_answer":"恰好2个大写字母，如 AC",'
        '"reference":"1-2句话的正确答案解析"}\n'
        "只输出 JSON，不要额外文字。"
    )
    raw = _llm_chat(system, user)
    d = _parse_json_response(raw)
    if d:
        try:
            q = d.get("question", "").strip()
            opts = [str(o).strip() for o in (d.get("options") or []) if str(o).strip()][:4]
            ca = "".join(c for c in (d.get("correct_answer") or "").upper() if c in "ABCD")
            # 校验：至少2选项、答案至少1个且不越界、答案字母必须对应已有选项
            if (q and len(q) <= 70 and _question_contains_feature(q, feature_name)
                    and _question_contains_scenario(q, scenario)
                    and len(opts) == 4 and all(len(o) <= 25 for o in opts)
                    and len(set(opts)) == 4 and not _options_are_too_similar(opts)
                    and ca and all(0 <= ord(c) - 65 < len(opts) for c in ca)):
                # 去掉重复字母、强制按选项长度裁剪
                seen = set(); ca2 = ""
                for c in ca:
                    if c not in seen and 0 <= ord(c) - 65 < len(opts):
                        seen.add(c); ca2 += c
                if len(ca2) == 2:
                    return {
                        "question": q,
                        "reference": str(d.get("reference", "")).strip(),
                        "options": opts,
                        "correct_answer": "".join(sorted(ca2)),
                    }
        except Exception:
            pass
    return _fallback_multi(feature_name, scenario, value_point)


def _split_value_points(value_point):
    """把价值点拆成若干独立要点。按序号/换行/句号切分，合并被冒号分隔的续行，剔除过短碎片。"""
    if not value_point:
        return []
    # 先按换行、句号、分号、序号切成候选句
    text = value_point
    # 统一把 "1." "1、" "①②" 等序号转成分隔
    text = re.sub(r"[\n\r]+", "\n", text)
    # 用正则切分：行首序号 或 中文句号/分号
    raw = re.split(r"(?:\n|(?<=[。；;])\s*)", text)
    out = []
    for r in raw:
        r = re.sub(r"^\s*[\d一二三四五六七八九十①-⑩]+[.、\))]?\s*", "", r).strip()
        if not r:
            continue
        # 若分行以冒号/顿号/“/”结尾，说明是列表标题，跳过
        if re.search(r"[:：、，,]$", r):
            continue
        r = re.sub(r"\s{2,}", " ", r)
        if len(r) >= 6 and r not in out:
            out.append(r)
    # 若没拆出，回退为整段前两个逗号句
    if not out:
        sents = [s.strip() for s in re.split(r"[。；;]", value_point) if len(s.strip()) >= 6]
        out = sents
    return out


def _fallback_multi(name, scenario, value_point):
    """无 AI key 时的规则多选。为降低“每次都一样”的重复感：
    - 正确项从价值点拆出的多个真实要点中，按（功能名+时间）种子选取不同组合；
    - 干扰项从一组“对该功能必然为假、但表述多样”的错误陈述库中随机抽取、轮换；
    - 所以同一功能连续出题会得到不同的正确项与干扰项组合。"""
    points = [re.sub(r"\s+", " ", p).strip() for p in _split_value_points(value_point) if re.sub(r"\s+", " ", p).strip()]

    seed = random.SystemRandom().randint(0, 1 << 30)
    rng = random.Random(seed)
    # 正确项：只从价值点真实要点里随机选 2 个（不同位置、轮换，避免每次都取前两条）
    cand = points[:6]
    if len(cand) < 2:
        for g in ["提升签署效率", "降低用纸与邮寄成本", "全流程存证、司法采信", "支持跨地域/多人协同"]:
            if len(cand) < 2 and not any(g in p for p in cand):
                cand.append(g)
    rng.shuffle(cand)
    correct_a = re.split(r"[，,；;。]", cand[0])[0].strip()[:24]
    correct_b = re.split(r"[，,；;。]", cand[1])[0].strip()[:24]
    # 若两个正确项重复，补足不同表述
    if correct_a == correct_b:
        for g in ["降低用纸与邮寄成本", "全流程存证、司法采信", "签署流程秒级完成"]:
            if g != correct_a:
                correct_b = g
                break

    # 干扰项库（对该功能必然为假的陈述，针对电子签章业务）
    distract_pool = [
        "只能线下盖章，不能线上处理",
        "不支持手机端操作",
        "不能留存签署记录",
        "只能单人操作，不能多人协同",
        "必须邮寄纸质原件",
        "无法用于大型集团客户",
        "不支持异地签署",
        "不提供电子存证",
    ]
    rng.shuffle(distract_pool)
    d1, d2 = distract_pool[0], distract_pool[1]

    opts = [correct_a, correct_b, d1, d2]
    rng.shuffle(opts)
    correct = "".join(sorted([chr(65 + opts.index(o)) for o in (correct_a, correct_b)]))
    scene = _scenario_phrase(scenario, "客户遇到签署效率低、过程难留痕的问题")
    return {
        "question": f"客户在{scene}时，关于「{name}」哪些做法正确？",
        "reference": f"本题场景是：客户在{scene}。正确答案是{correct_a}；{correct_b}，分别对应解决客户问题的实际做法和收益。",
        "options": opts,
        "correct_answer": correct,
    }


def _generate_qa(feature_name, scenario, value_point):
    system = (
        "你是 e签宝售前教练，正在给商务做日常学习题。\n"
        "请出一道基于真实客户业务场景的开放问答题，只考这个具体功能在场景中的一个关键价值。\n"
        "题目控制在70字以内，必须同时出现功能名称和客户业务动作或痛点，要求商务说清：客户遇到什么问题 + 这个功能的哪项能力如何解决。\n"
        "reference 用2-3个短要点说明标准答案，不要长篇理论，不要编造数字。"
    )
    user = (
        f"功能名称：{feature_name}\n"
        f"使用场景：{scenario or '（未填写）'}\n"
        f"价值点：{value_point or '（未填写）'}\n\n"
        "请严格输出 JSON：\n"
        '{"question":"35字以内的短问题",'
        '"reference":"2-3个短的标准答案要点，用分号分隔"}\n'
        "只输出 JSON。"
    )
    raw = _llm_chat(system, user)
    d = _parse_json_response(raw)
    if d:
        try:
            q, ref = d.get("question", "").strip(), d.get("reference", "").strip()
            if q and _question_contains_feature(q, feature_name) and _question_contains_scenario(q, scenario):
                return {"question": q, "reference": ref}
        except Exception:
            pass
    return _fallback_generate(feature_name, scenario, value_point)


def _fallback_generate(name, scenario, value_point):
    """无 AI key 时的规则问答题：从价值点提炼具体提问角度，随机轮换切入面。"""
    points = [re.sub(r"\s+", " ", p).strip() for p in _split_value_points(value_point)]
    if not points:
        points = [re.sub(r"\s+", " ", p).strip() for p in _split_value_points(scenario)][:3]
    if not points:
        points = ["客户签署效率", "用纸/邮寄成本", "司法存证效力"]
    rng = random.Random(random.SystemRandom().randint(0, 1 << 30))
    ordered = list(points)
    rng.shuffle(ordered)
    scene = _scenario_phrase(scenario, "客户遇到签署效率低、过程难留痕的问题")
    q = f"客户在{scene}时，你会如何介绍「{name}」？"
    ref = f"先说明场景问题：{scene}；再说明功能作用：" + ("；".join(points[:2]) or (value_point or "该功能的使用场景与价值"))
    return {"question": q, "reference": ref}


def ai_judge(question, reference, user_answer):
    """判定商务回答是否正确理解了场景与价值。返回 {correct, reason}。

    判分规则（严格覆盖率制）：
    - 将参考答案拆分为独立关键要点，逐个判断商务回答是否覆盖
    - 覆盖率 ≥60% 判正确，<60% 判不正确
    - reason 中需说明覆盖率明细（已覆盖/遗漏了哪些要点）
    """
    system = (
        "你是电子签名行业的售前考官。判断商务的回答是否正确理解了该功能的使用场景与价值。\n"
        "判分规则（严格覆盖率制）：\n"
        "1. 将参考答案拆分为 2-4 个独立的关键要点\n"
        "2. 逐个判断商务回答是否覆盖了该要点（语义匹配，不必逐字相同）\n"
        "3. 覆盖率 = 已覆盖要点数 / 总要点数\n"
        "4. 覆盖率 ≥60% 才判 correct=true；<60% 判 correct=false\n"
        "5. reason 中必须说明：总要点数、已覆盖哪些、遗漏了哪些、覆盖率百分比"
    )
    user = (
        f"题目：{question}\n"
        f"参考答案要点：{reference}\n"
        f"商务回答：{user_answer}\n\n"
        "请判断并输出 JSON：\n"
        '{"correct": true或false, "reason": "覆盖X/Y个要点(覆盖率Z%)，已覆盖：...；遗漏：..."}\n'
        "只输出 JSON。"
    )
    raw = _llm_chat(system, user)
    if raw:
        try:
            d = json.loads(raw)
            return {"correct": bool(d.get("correct")), "reason": d.get("reason", "")}
        except Exception:
            pass
    return _fallback_judge(reference, user_answer)


def _fallback_judge(reference, user_answer):
    """无 AI key 时的规则判分：按语义块滑动匹配，对长价值点更友好。"""
    if not reference:
        return {"correct": len(user_answer.strip()) >= 5,
                "reason": "（规则判分）回答非空即判通过"}
    # 按标点切块
    seps = re.compile(r"[，,。；;、\n\r：:（）()]+")
    blocks = [b.strip() for b in seps.split(reference) if len(b.strip()) >= 2]
    if not blocks:
        blocks = [reference.strip()]
    hit = 0
    for b in blocks:
        covered = False
        if len(b) >= 4:
            # 取块内长度>=4的滑动窗口子串，回答命中任一即算覆盖该块
            for i in range(0, len(b) - 3, 2):
                if b[i:i + 4] in user_answer:
                    covered = True
                    break
        elif b in user_answer:
            covered = True
        if covered:
            hit += 1
    ratio = hit / len(blocks)
    correct = ratio >= 0.5
    return {"correct": correct,
            "reason": f"（规则判分）覆盖 {hit}/{len(blocks)} 个要点（{ratio:.0%}），{'达标' if correct else '未达标'}（阈值50%）"}
