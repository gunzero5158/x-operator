"""LLMClient：OpenAI 兼容网关调用（design-v1.1 §6.0/§7.7）+ 离线启发式兜底。

关键设计（为「立即可测」服务）：
- 未配置 base_url/api_key 时，进入 heuristic 模式：用关键词规则给出相关性/匹配结果，
  让整条流水线在完全离线、零成本下也能演示。配置了网关后自动切换为真实 LLM。
- chat_json 做 JSON 抽取容错：截取首个 { 到末个 }，失败重试 1 次，仍失败抛 LLMFormatError。
- 每次调用写 action_log(api_kind='llm')，供仪表盘统计。
"""
from __future__ import annotations

import json
import logging
import re
import time

import httpx

from .. import config
from ..core.langdetect import material_lang_tiers, rule_langs_normalized
from ..db.database import get_conn, utcnow_iso
from . import prompts

log = logging.getLogger("x_operator.llm")


class LLMError(Exception):
    pass


class LLMFormatError(LLMError):
    pass


class LLMTruncatedError(LLMFormatError):
    """Provider stopped at the output limit."""


class LLMTimeoutError(LLMError):
    """模型在「返回超时」内没有给出结果。不重试：不同模型生成速度差别很大，该调的是设置里的超时，不是多等几轮。"""
    pass


# 「返回超时」：等模型生成的上限秒数。设置 → LLM 可调（llm_timeout_sec），默认 60；生成素材这种一次要写好几条的场景按 2 倍算
DEFAULT_TIMEOUT_SEC = 60
TIMEOUT_MIN_SEC, TIMEOUT_MAX_SEC = 10, 600


def timeout_seconds() -> int:
    """当前生效的返回超时（秒）：读设置，没填或填错就用默认，并夹在允许范围内。"""
    v = config.get_int("llm_timeout_sec", DEFAULT_TIMEOUT_SEC) or DEFAULT_TIMEOUT_SEC
    return max(TIMEOUT_MIN_SEC, min(TIMEOUT_MAX_SEC, v))


def timeout_for(scene: str) -> int:
    """某个场景实际会等多久：ping 固定 20 秒，生成素材按 2 倍，其余按设置。UI 的等待框用它算进度。"""
    if scene == "ping":
        return 20
    base = timeout_seconds()
    return base * 2 if scene == "material_gen" else base


# ====================================================================================
# 场景 → 用哪档模型。这是**唯一**的登记表：chat_json 只认这里登记过的场景，没登记的直接报错，
# 所以以后加任何新的 LLM 功能都必须先在这里补一行（设置 → LLM 页和 README 的对照表都从这里渲染）。
# 原则：量大、判断简单的用轻量模型；要写东西、要做取舍的用强模型。
# ====================================================================================
SCENE_TIERS: dict[str, tuple[str, str]] = {
    "ping":         ("light",  "设置页「保存并测试连接」"),
    "relevance":    ("light",  "搜索规则：给每条抓到的推文打相关性分（量大、判断简单）"),
    "match":        ("strong", "匹配素材库：从候选素材里择优；开了「允许润色」时还要改写"),
    "write":        ("strong", "AI 按要求创作回复"),
    "rule_gen":     ("strong", "AI 生成搜索规则（关键词、语义条件、语言）"),
    "material_gen": ("strong", "AI 生成素材"),
    "post_rewrite": ("strong", "定时发帖：在素材基础上改写出新变体（避开 X 的重复判定）"),
    "post_write":   ("strong", "定时发帖：AI 按主题要求现写一条推文"),
    "shorten":      ("strong", "推文超过免费账号长度上限时缩写（要保住意思和必带的链接/@）"),
}
# 报错时用的短名（「AI 撰写回复超时」比整段登记说明读得顺）
SCENE_SHORT: dict[str, str] = {
    "ping": "测试连接", "relevance": "相关性打分", "match": "匹配素材", "write": "AI 撰写回复",
    "rule_gen": "AI 生成搜索规则", "material_gen": "AI 生成素材", "post_rewrite": "AI 改写变体",
    "post_write": "AI 按主题创作推文", "shorten": "AI 缩写",
}
TIER_LABEL = {"light": "轻量模型", "strong": "强模型"}
TIER_SETTING_KEY = {"light": "llm_model_light", "strong": "llm_model_strong"}
TIER_DEFAULT_MODEL = {"light": "gpt-4o-mini", "strong": "gpt-4o"}


def model_for(scene: str) -> str:
    """按登记表取该场景当前应使用的模型名。未登记的场景抛 LLMError。"""
    if scene not in SCENE_TIERS:
        raise LLMError(f"LLM 场景「{scene}」没有在 SCENE_TIERS 登记（x_operator/llm/client.py），"
                       "请先登记它该用轻量模型还是强模型")
    tier = SCENE_TIERS[scene][0]
    return config.get(TIER_SETTING_KEY[tier]) or TIER_DEFAULT_MODEL[tier]


# 命中即视为正例线索的关键词（启发式兜底用；通用的「本人在抱怨 / 在找替代 / 在求推荐」表达，不绑定任何行业）
_POSITIVE_HINTS = ["高い", "コスト", "料金", "安く", "厳しい", "代替", "おすすめ", "困って", "探して",
                   "顶不住", "太贵", "成本", "便宜", "求推荐", "有没有", "替代",
                   "expensive", "cheaper", "bill", "cost", "afford", "anyone", "recommend", "looking for", "alternative"]
# 命中即判为噪声（降分）
_NEGATIVE_HINTS = ["ニュース", "求人", "募集", "tutorial", "guide", "リリース", "#pr",
                   "イベント", "开课", "教程", "招聘", "新闻", "发布", "news", "hiring", "job"]


def _coerce_conf(v, default: float = 0.6) -> float:
    """模型给的 confidence 可能是 "0.8"、"80%"、8（十分制）之类；统一成 0~1。"""
    try:
        if isinstance(v, str):
            v = v.strip().rstrip("%")
            f = float(v)
            if "%" in str(v) or f > 1:
                f = f / 100 if f > 10 else f / 10
        else:
            f = float(v)
            if f > 1:
                f = f / 100 if f > 10 else f / 10
    except (TypeError, ValueError):
        return default
    return min(max(f, 0.0), 1.0)


class LLMClient:
    def __init__(self):
        pass

    @property
    def configured(self) -> bool:
        return bool(config.get("llm_base_url") and config.get("llm_api_key"))

    # ---------------- 真实网关调用 ----------------
    def chat_json(self, scene: str, messages: list[dict], required_keys: list[str],
                  temperature: float = 0.2, timeout_sec: int | None = None, max_tokens: int = 4096) -> dict:
        """scene 必须是 SCENE_TIERS 里登记过的场景名，用哪个模型由登记表决定。
        timeout_sec 不传就用设置里的「返回超时」（timeout_for(scene)）。"""
        model = model_for(scene)
        what = SCENE_SHORT.get(scene, scene)
        base_url = (config.get("llm_base_url") or "").rstrip("/")
        api_key = config.get("llm_api_key") or ""
        if not base_url or not api_key:
            raise LLMError("LLM 网关未配置")
        if timeout_sec is None:
            timeout_sec = timeout_for(scene)

        url = base_url + "/chat/completions"
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        payload = {"model": model, "messages": list(messages), "temperature": temperature,
                   "max_tokens": max_tokens, "response_format": {"type": "json_object"}}

        started = time.monotonic()
        last_err = ""
        corrected = False      # 已追加过一次「请只输出 JSON」的纠正
        downgraded = False     # 已去掉 response_format 重发过
        for _ in range(4):     # 最多：首发 + 降级重发 + 纠正重发 + 一次网络重试
            try:
                try:
                    with httpx.Client(timeout=timeout_sec) as cli:
                        resp = cli.post(url, headers=headers, json=payload)
                except httpx.ConnectTimeout:
                    # 连都没连上就超时：是网络 / 地址问题，不是模型慢
                    last_err = (f"连接 LLM 网关 {base_url} 超时（{timeout_sec} 秒内没连上）。"
                                "请检查 base_url 是否写对、代理 / 网络是否通。")
                    self._log(scene, False, {}, started, error=last_err)
                    raise LLMError(last_err)
                except httpx.TimeoutException:
                    # 连上了但模型迟迟不回：这就是「返回超时」。不重试——该调的是超时或换模型
                    waited = int(time.monotonic() - started)
                    last_err = (f"{what}超时：模型 {model} 在 {timeout_sec} 秒内没有返回结果（已等 {waited} 秒），"
                                f"这次{what}没有生成。不同模型的生成速度差别很大，慢的模型或拥堵的网关会等更久。"
                                "可以：① 到「设置 → LLM」把「返回超时」调大；② 换一个更快的模型；③ 稍后再试。")
                    self._log(scene, False, {}, started, error=last_err)
                    raise LLMTimeoutError(last_err)
                except httpx.ConnectError as e:
                    last_err = (f"连不上 LLM 网关 {base_url}（{e}）。请检查 base_url 是否写对（要带 /v1 之类的路径前缀）、"
                                "代理 / 网络是否通、网关是否在线。")
                    self._log(scene, False, {}, started, error=last_err)
                    raise LLMError(last_err)
                if resp.status_code == 400 and "response_format" in payload and not downgraded:
                    payload.pop("response_format", None)  # 网关不支持则降级重发
                    downgraded = True
                    continue
                if resp.status_code >= 400:
                    last_err = f"LLM 网关返回 {resp.status_code}：{resp.text[:200]}" + _status_hint(resp.status_code, model)
                    break
                data = resp.json()
                choice = data["choices"][0]
                content = choice["message"]["content"]
                usage = data.get("usage", {}) or {}
                obj = _extract_json(content)
                if obj is None or not all(k in obj for k in required_keys):
                    # 先分辨两种「不是格式问题」的情况，纠正重试对它们没用
                    if choice.get("finish_reason") == "length":
                        last_err = ("LLM 输出被截断（超过了输出长度上限），JSON 不完整。"
                                    "请减少「生成条数」或缩短要求；也可能是网关限制了单次输出长度。")
                        self._log(scene, False, usage, started, error=last_err)
                        raise LLMTruncatedError(last_err)
                    if obj is None and _looks_like_refusal(content):
                        last_err = ("模型拒绝了这个请求，没有按要求输出，它的原话：「" + _snippet(content) + "」。"
                                    "这通常是模型的内容策略在起作用（主题涉及成人/擦边/敏感内容时尤其常见），不是程序故障。"
                                    "可以：① 到「设置 → LLM」换一个内容限制更宽松的模型；② 把主题和风格的措辞改得含蓄一些再试。")
                        self._log(scene, False, usage, started, error=last_err)
                        raise LLMFormatError(last_err)
                    if not corrected:
                        # 把模型的回答和纠正要求一起发回去（必须写进 payload，否则重发的还是原话）
                        payload["messages"] = list(payload["messages"]) + [
                            {"role": "assistant", "content": str(content)},
                            {"role": "user", "content": "你上一次的输出不是合法 JSON 或缺少必需字段。"
                                                        "请只输出符合要求格式的 JSON，不要包含任何解释、markdown 代码块或多余文字。"},
                        ]
                        corrected = True
                        continue
                    last_err = ("LLM 两次都没按要求输出 JSON。它最后回的是：「" + _snippet(content) + "」。"
                                "如果这段话像是在拒绝或解释，多半是模型的内容策略在拦，可换模型或改措辞；"
                                "如果是乱码/半截 JSON，可能是网关不稳定，稍后再试。")
                    self._log(scene, False, usage, started, error=last_err)
                    raise LLMFormatError(last_err)
                self._log(scene, True, usage, started)
                return obj
            except httpx.HTTPError as e:
                # 连上后传输中断（ReadError / RemoteProtocolError 等）：再试一次
                last_err = f"和 LLM 网关的连接中断（{type(e).__name__}: {e}），可能是网关不稳定或代理断了"
            except (KeyError, IndexError, TypeError, json.JSONDecodeError) as e:
                last_err = (f"LLM 网关的回复不是 OpenAI 兼容格式（{type(e).__name__}: {e}）。"
                            "请确认 base_url 指向的是 chat/completions 兼容接口，而不是网页或别的 API。")
        self._log(scene, False, {}, started, error=last_err)
        raise LLMError(f"{what}失败：{last_err}")

    def _log(self, scene: str, success: bool, usage: dict, started: float, error: str = "") -> None:
        try:
            with get_conn() as conn:
                conn.execute(
                    "INSERT INTO action_log(api_kind, endpoint, tokens_in, tokens_out, duration_ms, success, error, created_at) "
                    "VALUES ('llm', ?, ?, ?, ?, ?, ?, ?)",
                    (f"llm.{scene}", usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0),
                     int((time.monotonic() - started) * 1000), 1 if success else 0, error or None, utcnow_iso()),
                )
                conn.commit()
        except Exception:
            log.warning("LLM 用量记录写入失败（仪表盘的用量统计会缺这一条）", exc_info=True)

    def ping(self) -> str:
        self.chat_json("ping", [{"role": "user", "content": "只回复 JSON：{\"ok\":true}"}],
                       required_keys=["ok"], timeout_sec=20)
        return "连接成功"

    # ---------------- 启发式兜底（离线可测） ----------------
    def score_relevance_heuristic(self, tweets: list[dict]) -> list[dict]:
        """无 LLM 时的粗打分。思路是「宽进」：推文已经被关键词搜索命中，默认 7 分保留；
        只有明显是新闻/招聘/广告（3 分）或没有上下文、看不出意思（2 分）才压到达标线下。"""
        results = []
        for t in tweets:
            raw = t.get("text") or ""
            text = raw.lower()
            core = _strip_noise(raw)
            if len(core) < 12:
                score, reason = 2, f"去掉链接/@/#/表情后只剩 {len(core)} 个字，看不出上下文"
            elif any(h.lower() in text for h in _NEGATIVE_HINTS):
                score, reason = 3, "命中新闻/招聘/营销/教程类关键词，疑似非本人诉求"
            elif any(h.lower() in text for h in _POSITIVE_HINTS):
                score, reason = 8, "命中抱怨/求推荐/找替代类关键词，疑似作者本人在表达需求"
            else:
                score, reason = 7, "关键词已命中且有完整上下文，默认保留，交给人工审核判断"
            results.append({"tweet_id": t["tweet_id"], "score": score,
                            "reason": reason})
        return results

    def match_heuristic(self, tweet_text: str, tweet_lang: str, candidates: list[dict]) -> dict:
        # 选与推文同语言的第一条候选；没有则跳过（真实 LLM 会做语义匹配）
        same_codes = material_lang_tiers(tweet_lang)[0]
        same_lang = [c for c in candidates if c.get("lang") in same_codes]
        pick = (same_lang or candidates)
        if not pick:
            return {"skip": True, "material_id": None, "reply_text": "", "confidence": 0.0,
                    "reason": "没有可用的回复素材"}
        chosen = pick[0]
        return {"skip": False, "material_id": chosen["material_id"], "reply_text": chosen["text"],
                "confidence": 0.72, "reason": "启发式：选用同语言候选素材（配置 LLM 后将做语义择优）"}

    # ---------------- 对上层的统一入口 ----------------
    @staticmethod
    def relevance_messages(semantic_criteria: str, tweets: list[dict], with_media: bool = False) -> list[dict]:
        """with_media=True 且有推文带附件时，把预览图作为图片段一起送（需要打分模型支持图片输入）。"""
        has_media = with_media and any(t.get("media") for t in tweets)
        if not has_media:
            return [
                {"role": "system", "content": prompts.RELEVANCE_SYSTEM},
                {"role": "user", "content": prompts.relevance_user(semantic_criteria, tweets)},
            ]
        return [
            {"role": "system", "content": prompts.RELEVANCE_SYSTEM + prompts.RELEVANCE_MEDIA_NOTE},
            {"role": "user", "content": prompts.relevance_user_with_media(semantic_criteria, tweets)},
        ]

    def score_relevance(self, semantic_criteria: str, tweets: list[dict], with_media: bool = False) -> list[dict]:
        if not self.configured:
            rows = self.score_relevance_heuristic(tweets)
            for row in rows:
                row["reason"] = "未配置 LLM，关键词粗略打分：" + row["reason"]
            return rows
        messages = self.relevance_messages(semantic_criteria, tweets, with_media)
        obj = self.chat_json("relevance", messages, required_keys=["results"], temperature=0.2)
        return obj["results"]

    def match_reply(self, tweet_text: str, tweet_lang: str, candidates: list[dict],
                    allow_polish: bool = False) -> dict:
        if not self.configured:
            return self.match_heuristic(tweet_text, tweet_lang, candidates)
        messages = [
            {"role": "system", "content": prompts.match_system(allow_polish)},
            {"role": "user", "content": prompts.match_user(tweet_text, tweet_lang, candidates)},
        ]
        return self.chat_json("match", messages,
                              required_keys=["skip", "reply_text", "confidence", "reason"],
                              temperature=0.7 if allow_polish else 0.2)

    # ---------------- 需要真实 LLM 的创作类能力（无网关时抛 LLMError，UI 会提示去配置） ----------------
    def _require(self, what: str) -> None:
        if not self.configured:
            raise LLMError(f"{what}需要 LLM：请先到「设置 → LLM」填好网关 base_url 和 api_key")

    def write_reply(self, tweet_text: str, tweet_lang: str, brief: str, must_include: list[str], limit: int = 280) -> dict:
        """按创作要求为一条推文写回复。返回 {reply_text, confidence, reason}；必须包含项缺失会重试一次。limit：账号的长度上限（计数单位）。
        confidence 是模型自评的贴切度（0~1），模型没给或给错时按 0.6（拿不准）。"""
        self._require("AI 撰写回复")
        messages = [
            {"role": "system", "content": prompts.WRITE_SYSTEM},
            {"role": "user", "content": prompts.write_user(tweet_text, tweet_lang, brief, must_include) + prompts.length_line(limit)},
        ]
        for attempt in range(2):
            obj = self.chat_json("write", messages, required_keys=["reply_text", "reason"], temperature=0.8)
            text = str(obj.get("reply_text") or "")
            missing = [m for m in must_include if m and m not in text]
            if not missing:
                return {"reply_text": text, "confidence": _coerce_conf(obj.get("confidence")), "reason": str(obj.get("reason") or "")}
            messages = messages + [
                {"role": "assistant", "content": json.dumps(obj, ensure_ascii=False)},
                {"role": "user", "content": "你的回复缺少了必须原样包含的字符串：" + "、".join(missing) + "。请重写，务必包含。"},
            ]
        raise LLMFormatError("AI 两次都没把必须包含的内容写进去：" + "、".join(missing))

    def _generate_with_must(self, scene: str, messages: list[dict], must_include: list[str], what: str) -> dict:
        """写推文类：必须包含项缺了重写一次。返回 {text, reason}。"""
        for attempt in range(2):
            obj = self.chat_json(scene, messages, required_keys=["text", "reason"], temperature=0.8)
            text = str(obj.get("text") or "").strip()
            missing = [m for m in must_include if m and m not in text]
            if text and not missing:
                return {"text": text, "reason": str(obj.get("reason") or "")}
            messages = messages + [
                {"role": "assistant", "content": json.dumps(obj, ensure_ascii=False)},
                {"role": "user", "content": ("正文为空。" if not text else "缺少必须原样包含的：" + "、".join(missing) + "。") + "请重写，只输出 JSON。"},
            ]
        raise LLMFormatError(f"{what}：AI 两次都没写出合格的正文" + (f"（缺少：{'、'.join(missing)}）" if missing else ""))

    def rewrite_post(self, text: str, lang: str, recent: list[str] | None = None, limit: int = 280) -> dict:
        """定时发帖：在素材基础上改写一个新变体，保留链接/@。返回 {text, reason}。"""
        self._require("AI 改写变体")
        from ..core.matcher import extract_must_include
        messages = [{"role": "system", "content": prompts.POST_REWRITE_SYSTEM},
                    {"role": "user", "content": prompts.post_rewrite_user(text, lang, recent or []) + prompts.length_line(limit)}]
        return self._generate_with_must("post_rewrite", messages, extract_must_include(text), "AI 改写变体")

    def write_post(self, brief: str, lang: str, recent: list[str] | None = None, limit: int = 280) -> dict:
        """定时发帖：按主题要求现写一条推文。返回 {text, reason}。"""
        self._require("AI 按主题创作推文")
        from ..core.matcher import extract_must_include
        must = extract_must_include(brief)
        messages = [{"role": "system", "content": prompts.POST_WRITE_SYSTEM},
                    {"role": "user", "content": prompts.post_write_user(brief, lang, must, recent or []) + prompts.length_line(limit)}]
        return self._generate_with_must("post_write", messages, must, "AI 按主题创作推文")

    def shorten(self, text: str, lang: str, limit: int, must_include: list[str]) -> dict:
        """把超长推文缩到 limit 个计数单位以内（中日韩每字 2、链接 23），必带项原样保留。返回 {text, reason}；两次都不达标抛 LLMFormatError。"""
        self._require("AI 缩写")
        from ..core.textlimit import weighted_len
        n = weighted_len(text)
        messages = [{"role": "system", "content": prompts.SHORTEN_SYSTEM},
                    {"role": "user", "content": prompts.shorten_user(text, lang, limit, n, must_include)}]
        for attempt in range(2):
            obj = self.chat_json("shorten", messages, required_keys=["text", "reason"], temperature=0.4)
            new = str(obj.get("text") or "").strip()
            missing = [m for m in must_include if m and m not in new]
            got = weighted_len(new)
            if new and not missing and got <= limit:
                return {"text": new, "reason": str(obj.get("reason") or "")}
            problem = ("正文为空。" if not new else "") + (f"缺少必须原样保留的：{'、'.join(missing)}。" if missing else "") + \
                      (f"还是太长：{got} 单位，上限 {limit}，再删掉至少 {got - limit + 10} 个单位。" if got > limit else "")
            messages = messages + [{"role": "assistant", "content": json.dumps(obj, ensure_ascii=False)},
                                   {"role": "user", "content": problem + "请再缩，只输出 JSON。"}]
        raise LLMFormatError(f"AI 两次都没缩到 {limit} 单位以内")

    def generate_search_rule(self, description: str) -> dict:
        """自然语言描述 → {name, keywords[], semantic_criteria, langs[]}。"""
        self._require("AI 生成搜索规则")
        messages = [
            {"role": "system", "content": prompts.RULE_GEN_SYSTEM},
            {"role": "user", "content": prompts.rule_gen_user(description)},
        ]
        obj = self.chat_json("rule_gen", messages, required_keys=["name", "keywords", "semantic_criteria", "langs"],
                             temperature=0.5)
        obj["keywords"] = [str(k).strip() for k in (obj.get("keywords") or []) if str(k).strip()]
        obj["langs"] = rule_langs_normalized(str(x) for x in (obj.get("langs") or []) if str(x).strip())
        return obj

    def generate_materials(self, kind: str, lang: str, topic: str, style: str, scenario: str,
                           must_include: list[str], count: int) -> list[dict]:
        """批量生成素材 → [{text, scenario_tags}]。"""
        self._require("AI 生成素材")
        messages = [
            {"role": "system", "content": prompts.MATERIAL_GEN_SYSTEM},
            {"role": "user", "content": prompts.material_gen_user(kind, lang, topic, style, scenario, must_include, count)},
        ]
        obj = self.chat_json("material_gen", messages, required_keys=["items"], temperature=0.9)  # 超时按设置的 2 倍（timeout_for）
        items = []
        for it in obj.get("items") or []:
            text = str(it.get("text") or "").strip()
            if text:
                items.append({"text": text, "scenario_tags": str(it.get("scenario_tags") or "").strip()})
        return items


_NOISE_RE = re.compile(r"https?://\S+|www\.\S+|[@#]\S+|\s+")
_EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF☀-➿️]")


def _strip_noise(text: str) -> str:
    """去掉链接、@、#话题、表情、空白后剩下的「正文」，用来判断有没有上下文。"""
    return _EMOJI_RE.sub("", _NOISE_RE.sub("", text or ""))


_REFUSAL_HINTS = [
    "i can't", "i cannot", "i'm unable", "i am unable", "can't help", "cannot help", "can't assist", "cannot assist",
    "not able to", "i won't", "against my", "content policy", "usage policy", "inappropriate", "sexual", "explicit",
    "抱歉", "很抱歉", "无法", "不能协助", "不能帮", "无法帮助", "违反", "不便", "不适合", "涉及", "敏感",
    "申し訳", "できません", "お手伝いできません",
]


def _status_hint(status: int, model: str) -> str:
    """网关 4xx/5xx 后面跟一句人话，告诉用户大概该查什么。"""
    if status in (401, 403):
        return "。多半是 api_key 不对或没权限，到「设置 → LLM」核对"
    if status == 404:
        return f"。多半是模型名「{model}」这个网关没有，或 base_url 少了 /v1 之类的路径前缀"
    if status == 429:
        return "。网关限流或额度用完了，稍等再试或去网关后台看余额"
    if status >= 500:
        return "。是网关那边出错了，稍后再试；一直这样就换个网关或模型"
    return ""


def _looks_like_refusal(text: str) -> bool:
    """模型没给 JSON 而是回了一段话：看看像不像在拒绝。"""
    low = (text or "").strip().lower()
    return bool(low) and "{" not in low[:20] and any(h in low for h in _REFUSAL_HINTS)


def _snippet(text: str, n: int = 200) -> str:
    s = " ".join((text or "").split())
    return s if len(s) <= n else s[:n] + "…"


def _extract_json(text: str) -> dict | None:
    if not text:
        return None
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
