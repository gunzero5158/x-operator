"""SearchJob（design-v1.1 §7.4 / v1.0 §8.2）：语义搜索两级漏斗。

粗筛（关键词 query 抓取，自动带上规则选的语言）→ 去掉已抓过的、语言不符的、预检拦下的（这些不花 LLM）
→ 精筛（LLM 相关性打分，>= 规则达标分者）→ MatchEngine。
run_once(rule_ids=[...]) 只跑指定规则（规则卡片上的「运行此规则」）；不传则跑全部启用的规则。没有只看不存的预览模式。

每一条被挡下的推文都会写进 target_tweets，llm_relevance_reason 里写明「为什么」——
「抓取记录」页原样展示，用户不用猜过滤条件。
"""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import NamedTuple

from ..adapters import factory
from ..adapters.base import AuthExpired, RateLimited, TweetData, XClientError
from ..db.database import get_conn, to_iso, utcnow_iso
from ..llm.client import LLMClient, LLMError, LLMTruncatedError, model_for, timeout_for
from . import budget
from .langdetect import LANG_LABEL  # noqa: F401  规则页等处仍从 search 取
from .langdetect import lang_allowed, lang_name, rule_langs_normalized, x_search_code
from .matcher import MatchEngine
from .search_lifecycle import active_rule, check_rule, SearchCancelled
from .monitor import (FILTER_REASONS, REASSESSABLE, _log_read, _row_int,
                      precheck, read_auth_error, read_is_billed, store_target)
from .readpool import ReadPool


# X 官方「最近搜索」只能查 7 天；规则里填得再大也只能抓到这么多
OFFICIAL_SEARCH_MAX_HOURS = 168
# 观看量门槛开着时，为凑够「每次抓取条数」最多翻页扫描多少条：条数 × 倍数，封顶 SCAN_CAP，且不超过当日剩余读额度
SCAN_FACTOR = 10
SCAN_CAP = 500


def rule_langs(rule: sqlite3.Row | dict) -> list[str]:
    """规则的语言列表（存储为逗号分隔，如 'ja,zh-Hant'）。旧数据里的 zh 展开成简繁两个。"""
    return rule_langs_normalized(x.strip() for x in (rule["lang"] or "").split(",") if x.strip())


def langs_label(langs: list[str]) -> str:
    return " / ".join(lang_name(x) for x in langs) if langs else "不限"


_CJK_RE = re.compile(r"[぀-ヿ㐀-鿿가-힯]")


def _term(t: str) -> str:
    """单个关键词：含中日韩文字或空格的加引号做整词匹配；已经带引号/是操作符的原样。"""
    t = t.strip()
    if not t or t.startswith('"') or t.startswith("-") or ":" in t:
        return t
    if " " in t or _CJK_RE.search(t):
        return f'"{t}"'
    return t


def normalize_keywords(raw: str) -> str:
    """把「逗号分隔 = 任一命中」翻译成 X 语法。

    规则：用户写 `adult,nsfw,AI美女` 这种逗号列表（中英文逗号、顿号都行），且没有自己写 OR，
    就转成 `adult OR nsfw OR "AI美女"`；已经用了 OR / 括号 / 操作符的高级写法原样保留。"""
    q = (raw or "").strip()
    if not q:
        return q
    parts = [p for p in re.split(r"[,，、\n]+", q) if p.strip()]
    if len(parts) <= 1 or " OR " in q or "(" in q:
        return q
    return " OR ".join(_term(p) for p in parts)


SOURCE_KIND_LABEL = {
    "search": "关键词搜索",
    "feed_for_you": "账号推荐流（For You）",
    "feed_following": "账号关注流（Following）",
}


def _rule_get(rule, key: str, default):
    try:
        v = rule[key]
    except (IndexError, KeyError):
        return default
    return default if v is None else v


def rule_source_kind(rule) -> str:
    k = (_rule_get(rule, "source_kind", "search") or "search").strip()
    return k if k in SOURCE_KIND_LABEL else "search"


def is_feed_rule(rule) -> bool:
    return rule_source_kind(rule) != "search"


def effective_query(rule: sqlite3.Row | dict, *, access_type: str = "official") -> str:
    """按抓取通道拼查询。官方 API 支持多语言组合；Cookie 搜索只推送单个语言条件，
    因为网页搜索不能可靠处理语言 OR 分组。保留手写条件，默认排除转推。"""
    if is_feed_rule(rule):
        return f"（{SOURCE_KIND_LABEL[rule_source_kind(rule)]}：不用关键词，读时间线后按语义条件和观看量筛）"
    q = normalize_keywords(rule["keyword_query"])
    langs = rule_langs(rule)
    if " OR " in q and not q.startswith("("):
        q = f"({q})"
    if langs and "lang:" not in q.lower():
        codes = list(dict.fromkeys(x_search_code(x) for x in langs))   # 简繁都选时只写一个 lang:zh
        if access_type == "official":
            q += " (" + " OR ".join(f"lang:{x}" for x in codes) + ")"
        elif len(codes) == 1:
            q += f" lang:{codes[0]}"
    if "is:retweet" not in q:
        q += " -is:retweet"
    return q


def views_range_text(min_views: int, max_views: int) -> str:
    """观看量区间的中文写法：≥ 1000 / ≤ 5万 / 1000~5万 / 不限。"""
    from ..ui.layout import fmt_views   # 延迟导入：只借用数字格式化
    if min_views and max_views:
        return f"{fmt_views(min_views)}~{fmt_views(max_views)}"
    if min_views:
        return f"≥ {fmt_views(min_views)}"
    if max_views:
        return f"≤ {fmt_views(max_views)}"
    return "不限"


def coerce_score(v) -> int:
    """LLM 返回的分数可能是 8、8.0、"8"、"8/10"、"八"……只认得出数字的，认不出记 0，钳到 0-10。"""
    if isinstance(v, bool):
        return 0
    if isinstance(v, (int, float)):
        n = int(round(v))
    else:
        m = re.search(r"\d+(?:\.\d+)?", str(v or ""))
        n = int(round(float(m.group(0)))) if m else 0
    return max(0, min(10, n))


@dataclass
class SearchStats:
    rules_run: int = 0
    tweets_fetched: int = 0
    queued: int = 0
    no_match: int = 0
    filtered: int = 0
    errors: int = 0
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.errors == 0 and not (self.rules_run == 0 and self.notes)

    def as_msg(self) -> str:
        head = (f"搜索完成：运行 {self.rules_run} 条规则，拉取 {self.tweets_fetched} 条，"
                f"进任务队列 {self.queued}，达标但没配到素材 {self.no_match}，未达标/被过滤 {self.filtered}，错误 {self.errors}")
        if self.notes:
            head += "。\n" + "\n".join(self.notes[:12])
        return head


class ScoredCandidate(NamedTuple):
    tweet: TweetData
    score: int
    reason: str
    prefiltered: str | None = None   # 不为空 = 没送去打分就被挡下了（语言不符 / 预检），值是中文原因


class SearchJob:
    def __init__(self, match_engine: MatchEngine, llm: LLMClient):
        self.match = match_engine
        self.llm = llm

    @staticmethod
    def feed_account(rule: sqlite3.Row, fallback: sqlite3.Row) -> sqlite3.Row:
        """推荐流/关注流规则读哪个账号的时间线：规则里指定的（须启用），否则用账号池这次挑出来的账号。"""
        fid = _rule_get(rule, "feed_account_id", None)
        if fid:
            with get_conn() as conn:
                row = conn.execute("SELECT * FROM accounts WHERE id=? AND status='active'", (fid,)).fetchone()
            if row is not None:
                return row
        return fallback

    def _score_batches(self, rule, payload, read_media, notes, *, strict=False):
        from ..ui.i18n import t
        from ..version import __version__
        configured = self.llm.configured
        model = model_for("relevance") if configured else t("未配置 LLM")
        scores = {}
        fallback = splits = 0
        issues = set()

        def score(batch, depth=0):
            nonlocal fallback, splits
            check_rule(rule["id"])
            problem = "IncompleteResults"
            try:
                rows = self.llm.score_relevance(rule["semantic_criteria"], batch, with_media=read_media)
            except LLMError as exc:
                if isinstance(exc, LLMTruncatedError):
                    if len(batch) > 1 and depth < 3:
                        splits += 1
                        mid = len(batch) // 2
                        score(batch[:mid], depth + 1)
                        score(batch[mid:], depth + 1)
                        return
                    problem = t("模型输出被截断") + " (finish_reason=length)"
                else:
                    status = re.search(r"网关返回 (\d{3})", str(exc))
                    problem = f"HTTP {status[1]}" if status else type(exc).__name__
                rows = []
            valid = {str(r.get("tweet_id", "")).strip(): r for r in rows if isinstance(r, dict)
                     and re.search(r"\d", str(r.get("score", "")))} if isinstance(rows, list) else {}
            missing = []
            for item in batch:
                key = item["tweet_id"]
                if key in valid:
                    scores[key] = valid[key]
                else:
                    missing.append(item)
            if strict and not self.llm.configured:
                raise LLMError(t("未配置 LLM"))
            if missing:
                if strict:
                    raise LLMError(problem)
                issues.add(problem)
                fallback += len(missing)
                for row in self.llm.score_relevance_heuristic(missing):
                    row["reason"] = t("LLM 打分失败（{error}），改用关键词粗略打分：{reason}",
                                      error=problem, reason=row["reason"])
                    scores[row["tweet_id"]] = row

        for start in range(0, len(payload), 8):
            score(payload[start:start + 8])
        if notes is not None:
            ai = len(payload) - fallback if configured else 0
            summary = t("AI 打分成功 {ai} 条，失败后降级 {failed} 条，未配置时粗估 {offline} 条，截断拆分 {splits} 次",
                        ai=ai, failed=fallback, offline=len(payload) - ai - fallback, splits=splits)
            if issues and read_media and any(p.get("media") for p in payload):
                issues.add(t("已开启读取附图打分，请检查模型是否不支持图片。"))
            notes.insert(0, " · ".join([f"v{__version__}", rule["name"], model, summary, *sorted(issues)]))
        return scores

    def rescore(self, item):
        """Re-evaluate an existing search score without creating a reply."""
        import json
        from ..ui.i18n import t
        if not self.llm.configured:
            return False, t("未配置 LLM")
        stale = t("记录或规则已变更，请刷新。")
        with get_conn() as conn:
            rule = conn.execute("SELECT * FROM search_rules WHERE id=?", (item["source_rule_id"],)).fetchone()
        if not rule:
            return False, stale
        payload = {k: item[k] for k in ("tweet_id", "author_handle", "text")}
        read_media = bool(rule["read_media"])
        if read_media:
            payload["media"] = json.loads(item["media"] or "[]")
        try:
            row = self._score_batches(rule, [payload], read_media, None, strict=True)[item["tweet_id"]]
        except SearchCancelled:
            return False, stale
        except LLMError as exc:
            return False, f"{model_for('relevance')} · {exc}"
        score = coerce_score(row["score"])
        limit = rule["min_llm_score"]
        reason = t("AI 重新打分 {score}/10，达标分 {limit}。{reason}", score=score, limit=limit,
                   reason=row.get("reason") or "")
        with get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute("SELECT * FROM search_rules WHERE id=?", (rule["id"],)).fetchone()
            if not current or any(current[k] != rule[k] for k in ("min_llm_score", "semantic_criteria", "read_media")):
                conn.rollback()
                return False, stale
            changed = conn.execute(
                "UPDATE target_tweets SET llm_relevance_score=?, llm_relevance_reason=?, process_status=? "
                "WHERE id=? AND source='search' AND source_rule_id=? AND process_status='filtered' "
                "AND llm_relevance_score=? AND llm_relevance_reason IS ? "
                "AND NOT EXISTS (SELECT 1 FROM review_queue WHERE target_tweet_id=target_tweets.id) "
                "AND NOT EXISTS (SELECT 1 FROM interactions WHERE action='reply' AND tweet_id=target_tweets.tweet_id)",
                (score, reason, "new" if score >= limit else "filtered", item["id"], rule["id"],
                 item["llm_relevance_score"], item["llm_relevance_reason"])).rowcount
            conn.commit()
        return (True, reason) if changed else (False, stale)

    def run_rule(self, rule: sqlite3.Row, account: sqlite3.Row,
                 notes: list[str] | None = None, progress=None, *, resolved=False) -> list[ScoredCandidate]:
        """抓取 + 预过滤 + 打分。返回按推文 id 升序的候选（含被预过滤的，prefiltered 字段说明原因）。
        notes：可选，运行中的提示（比如回溯被钳到 7 天）追加到这里。
        progress(0~1, 文字)：可选，进度回调（抓取 → 0.3，打分完 → 0.6，剩下留给生成回复）。"""
        def _p(frac: float, text: str) -> None:
            if progress:
                progress(frac, text)

        check_rule(rule["id"])
        feed = is_feed_rule(rule)
        if feed and not resolved:
            account = self.feed_account(rule, account)
        client = factory.get_client(account)
        query = effective_query(rule, access_type=account["access_type"])
        lookback_h = _row_int(rule, "lookback_hours", 24)
        if not feed and account["access_type"] == "official" and lookback_h > OFFICIAL_SEARCH_MAX_HOURS:
            if notes is not None:
                notes.append(f"规则「{rule['name']}」首次回溯 {lookback_h} 小时超过官方 API 上限，按 {OFFICIAL_SEARCH_MAX_HOURS} 小时（7 天）抓")
            lookback_h = OFFICIAL_SEARCH_MAX_HOURS
        max_results = int(rule["max_results_per_run"])
        min_views = _row_int(rule, "min_views", 0)
        max_views = _row_int(rule, "max_views", 0)
        views_on = bool(min_views or max_views)
        # 没有观看量下限：有游标抓上次之后的全部；没有游标（首次/重置后）只抓最近 lookback_hours 小时。
        # 有下限：按热度排序、始终按时间窗搜（热门排序不按时间，游标没意义），已抓过的靠数据库去重。
        # 只有上限：仍按时间排、游标照用，只是一页不够会继续翻（高于上限的丢掉不入库）。
        since_id = rule["newest_id_cursor"]
        start_time = None
        if min_views:
            since_id = None
            start_time = datetime.now(timezone.utc) - timedelta(hours=lookback_h or 24)
        elif not since_id and lookback_h:
            start_time = datetime.now(timezone.utc) - timedelta(hours=lookback_h)
        scan_limit = 0
        if views_on:
            scan_limit = min(SCAN_CAP, max_results * SCAN_FACTOR)
            if read_is_billed(account):
                b = budget.current()
                if b.daily_budget > 0:
                    scan_limit = max(max_results, min(scan_limit, b.remaining))
        window = f"最近 {lookback_h} 小时" if start_time else "游标之后的新推文"
        if feed:
            # 时间线不按时间排，不用游标：按时间窗 + 数据库去重；没有观看量门槛也翻几页凑够条数
            since_id = None
            start_time = datetime.now(timezone.utc) - timedelta(hours=lookback_h or 24)
            window = f"最近 {lookback_h} 小时"
            if not scan_limit:
                scan_limit = max_results * 3
            kind_label = SOURCE_KIND_LABEL[rule_source_kind(rule)]
            _p(0.05, f"规则「{rule['name']}」：正在读取 @{account['handle']} 的{kind_label}（{window}"
                     + (f"，观看量 {views_range_text(min_views, max_views)}" if views_on else "") + f"，最多扫 {scan_limit} 条）…")
            result = client.get_home_timeline(kind="for_you" if rule_source_kind(rule) == "feed_for_you" else "following",
                                              max_results=max_results, min_views=min_views, scan_limit=scan_limit,
                                              max_age_h=lookback_h or None, max_views=max_views)
            _log_read(account["id"], client.api_kind, "home_timeline", result.reads_consumed)
            if notes is not None:
                notes.append(f"规则「{rule['name']}」：读取 @{account['handle']} 的{kind_label}"
                             f"（{'官方 API，计费' if read_is_billed(account) else '小号通道，不计费'}），扫描 {result.scanned} 条")
        else:
            _p(0.05, f"规则「{rule['name']}」：正在从 X 抓取（{window}"
                     + (f"，{'按热度排序' if min_views else '按时间排序'}找观看量 {views_range_text(min_views, max_views)} 的，"
                        f"不够就翻页，最多扫 {scan_limit} 条" if views_on else "") + "）…")
            result = client.search_recent(query, since_id=since_id,
                                          start_time=start_time, max_results=max_results,
                                          min_views=min_views, scan_limit=scan_limit, max_views=max_views)
            _log_read(account["id"], client.api_kind, "search_recent", result.reads_consumed)
        check_rule(rule["id"])
        tweets = result.tweets
        if views_on and notes is not None and result.scanned:
            dropped = []
            if result.dropped_low_views:
                dropped.append(f"低于下限 {min_views} 的 {result.dropped_low_views} 条")
            if result.dropped_high_views:
                dropped.append(f"高于上限 {max_views} 的 {result.dropped_high_views} 条")
            tip = (f"规则「{rule['name']}」：{'按热度排序' if min_views else '按时间排序'}扫描 {result.scanned} 条（{window}），"
                   f"观看量区间 {views_range_text(min_views, max_views)}，"
                   + (("、".join(dropped) + "已跳过（不入库），") if dropped else "") + f"达标 {len(tweets)} 条")
            seen = []
            if result.min_views_seen is not None and result.max_views_seen is not None:
                seen.append(f"这次扫描到的观看量在 {result.min_views_seen}~{result.max_views_seen} 之间")
            if not tweets and result.max_views_seen is not None and min_views and result.max_views_seen < min_views:
                seen.append(f"下限要调到 {result.max_views_seen} 以下才会有结果")
            if not tweets and result.min_views_seen is not None and max_views and result.min_views_seen > max_views:
                seen.append(f"上限要调到 {result.min_views_seen} 以上才会有结果")
            if seen:
                tip += "；" + "，".join(seen)
            if len(tweets) < max_results and scan_limit and result.scanned >= scan_limit:
                tip += f"；已到本次扫描上限 {scan_limit} 条，想多抓可放宽观看量区间或调大「每次抓取条数」"
            notes.append(("⚠ " if not tweets else "") + tip)
        _p(0.3, f"规则「{rule['name']}」：抓到 {len(tweets)} 条" + (f"（扫描 {result.scanned} 条）" if views_on else "") + "，正在去重和预检…")
        if start_time:
            tweets = [t for t in tweets if t.created_at >= start_time]
        if not tweets and notes is not None:
            if result.scanned and views_on:
                pass   # 上面已经写了「扫描 N 条、区间外的都跳过、观看量范围是多少」
            elif feed:
                notes.append(f"⚠ 规则「{rule['name']}」：@{account['handle']} 的时间线里最近 {lookback_h} 小时内没有可用推文"
                             f"（扫描 {result.scanned} 条，转推/回复/太旧的已跳过）。推荐流内容取决于这个号平时关注谁、点什么赞——"
                             "先用它关注几十个目标领域的账号、刷几天再来；或调大「首次回溯」")
            elif since_id:
                notes.append(f"规则「{rule['name']}」：游标之后没有新推文（想重新抓最近的，点规则卡片上的「重置游标」）")
            else:
                channel = "小号通道" if account["access_type"] != "official" else "官方 API"
                notes.append(
                    f"⚠ 规则「{rule['name']}」：X 没有返回任何推文（{channel}，首次回溯 {lookback_h} 小时）。实际查询：{query}\n"
                    "   可能原因：① 关键词太窄或写法 X 不认——把上面这条查询原样粘到 x.com 的搜索框里看有没有结果；"
                    "② 这个时间窗内确实没人发，可调大「首次回溯」；"
                    + ("③ 这个小号的搜索被 X 限制了（新号、受限号常见）——在浏览器里用它搜同样的词试试，不行就换个小号或到「设置 → 抓取」打开「官方 API 也参与抓取」。"
                       if account["access_type"] != "official" else
                       "③ 官方 API 的搜索只认它支持的操作符，带了不支持的写法会返回空或报错。"))
        if tweets:
            # 只重评其他搜索规则过滤且尚未处理过的记录
            marks = ",".join("?" * len(tweets))
            with get_conn() as conn:
                known = {r["tweet_id"] for r in conn.execute(
                    f"SELECT tweet_id FROM target_tweets WHERE tweet_id IN ({marks}) AND NOT ({REASSESSABLE})",
                    [t.tweet_id for t in tweets] + [rule["id"], rule["id"]])}
            tweets = [t for t in tweets if t.tweet_id not in known]
        if not tweets:
            if result.tweets and notes is not None:
                notes.append(f"规则「{rule['name']}」：抓到的 {len(result.tweets)} 条都是之前已经抓过的，没有新内容")
            return []

        langs = rule_langs(rule)
        max_age = None if rule["newest_id_cursor"] else lookback_h
        pre: list[ScoredCandidate] = []
        to_score: list[TweetData] = []
        for t in tweets:
            # 语言不符（X 偶尔会返回别的语言；X 搜 lang:zh 简繁都会回来，这里按本地判断的简繁再筛）—— 不花 LLM
            if not lang_allowed(t.lang, langs):
                pre.append(ScoredCandidate(t, 0, "", f"推文语言是 {lang_name(t.lang)}，不在规则选的语言（{langs_label(langs)}）内"))
                continue
            code = precheck(t, account["handle"], max_age_h=max_age)
            if code:
                pre.append(ScoredCandidate(t, 0, "", "预检拦下：" + FILTER_REASONS.get(code, code)))
                continue
            to_score.append(t)

        scored: list[ScoredCandidate] = []
        if to_score:
            check_rule(rule["id"])
            _p(0.4, f"规则「{rule['name']}」：{len(to_score)} 条送去打分（"
                    + (f"LLM，最多等 {timeout_for('relevance')} 秒" if self.llm.configured else "关键词粗估")
                    + f"），预检挡下 {len(pre)} 条…")
            read_media = bool(_rule_get(rule, "read_media", 0))
            payload = [{"tweet_id": t.tweet_id, "author_handle": t.author_handle, "text": t.text,
                        **({"media": [m.as_dict() for m in t.media]} if t.media else {})} for t in to_score]
            score_map = self._score_batches(rule, payload, read_media, notes)
            for t in to_score:
                s = score_map.get(t.tweet_id, {"score": 0, "reason": "LLM 没有返回这条的打分"})
                scored.append(ScoredCandidate(t, coerce_score(s.get("score", 0)), str(s.get("reason", "") or "")))
        check_rule(rule["id"])
        out = pre + scored
        out.sort(key=lambda c: int(c.tweet.tweet_id) if c.tweet.tweet_id.isdigit() else 0)
        _p(0.6, f"规则「{rule['name']}」：打分完成，正在生成回复草稿…")
        return out

    def run_once(self, auto: bool = False, rule_ids: list[int] | None = None, progress=None) -> SearchStats:
        """auto=True 表示后台自动轮询（读额度熔断更保守）；手动按钮触发传 False。
        rule_ids：只跑这些规则（停用的也跑——用户明确点了这一条）；None = 全部启用的规则。
        progress(0~1, 文字)：可选进度回调，UI 进度框用。"""
        stats = SearchStats()
        pool = ReadPool(auto=auto)
        account, why = pool.pick()
        if account is None:
            stats.notes.append(why)
            return stats
        with get_conn() as conn:
            if rule_ids:
                marks = ",".join("?" * len(rule_ids))
                rules = conn.execute(f"SELECT * FROM search_rules WHERE id IN ({marks})", list(rule_ids)).fetchall()
            else:
                rules = conn.execute("SELECT * FROM search_rules WHERE enabled=1").fetchall()
        if not rules:
            stats.notes.append("没有启用的搜索规则。请到「搜索规则」页新建或启用" if not rule_ids else "规则不存在（可能已被删除）")
            return stats

        llm_ok = self.llm.configured
        below = 0          # 因打分低于达标分而被挡的数量
        min_scores: list[int] = []
        total = len(rules)

        def _p(i: int, sub: float, text: str) -> None:
            if progress:
                progress((i + sub) / total, f"（{i + 1}/{total}）" + text)

        for i, rule in enumerate(rules):
            # 每条规则请求前重新从账号池挑号（分摊 15 分钟窗口限额）；挑不到就停，剩下的规则等下次
            if i:
                account, why = pool.pick()
                if account is None:
                    stats.notes.insert(0, f"⏸ 停在规则「{rule['name']}」之前：{why}。剩下 {len(rules) - i} 条规则下次运行再跑")
                    break
            token = active_rule.set(rule["id"])
            try:
                check_rule()
                stats.rules_run += 1
                min_scores.append(int(rule["min_llm_score"]))
                while True:
                    pool.wait_gap()
                    check_rule()
                    if is_feed_rule(rule):
                        account = self.feed_account(rule, account)
                    pool.note_request(account)
                    try:
                        scored = self.run_rule(rule, account, notes=stats.notes, resolved=True,
                                               progress=lambda sub, text, i=i: _p(i, sub, text))
                        break
                    except AuthExpired as e:
                        operation = "home_timeline" if is_feed_rule(rule) else "search_recent"
                        detail = read_auth_error(account, e, operation)
                        stats.errors += 1
                        stats.notes.insert(0, f"❌ {rule['name']} · {detail}")
                        _log_read(account["id"], _kind(account), operation, 0, success=False, error=detail)
                        scored = None
                        break
                    except RateLimited as e:
                        # 撞 429：暂停该号，换下一个号重试这条规则；挑不出号了就把这条规则留到下次
                        _log_read(account["id"], _kind(account), "search_recent", 0, success=False, error=str(e))
                        until = pool.mark_rate_limited(account, getattr(e, "reset_at", None))
                        stats.notes.append(f"⚠ @{account['handle']} 被 X 限流（429），该账号暂停到 {_hm(until)}，换号继续")
                        nxt, why = pool.pick()
                        if nxt is None:
                            raise XClientError(f"换不到号了：{why}。这条规则下次运行再抓") from e
                        account = nxt
                check_rule()
                if scored is None:
                    continue
                stats.tweets_fetched += len(scored)
                newest_id = None
                for k, cand in enumerate(scored):
                    check_rule()
                    _p(i, 0.6 + 0.4 * k / max(1, len(scored)), f"规则「{rule['name']}」：处理第 {k + 1}/{len(scored)} 条…")
                    t = cand.tweet
                    if t.tweet_id.isdigit() and (newest_id is None or int(t.tweet_id) > int(newest_id)):
                        newest_id = t.tweet_id
                    if cand.prefiltered:
                        store_target(t, "search", rule["id"], process_status="filtered", reason=cand.prefiltered)
                        stats.filtered += 1
                        continue
                    # 达标判断
                    if cand.score < rule["min_llm_score"]:
                        store_target(t, "search", rule["id"], process_status="filtered", score=cand.score,
                                     reason=f"相关性 {cand.score}/10，低于规则「{rule['name']}」的达标分 {rule['min_llm_score']}。"
                                            f"打分理由：{cand.reason}")
                        stats.filtered += 1
                        below += 1
                        continue
                    tid = store_target(t, "search", rule["id"], process_status="new",
                                       score=cand.score, reason=cand.reason)
                    if tid is None:
                        continue
                    with get_conn() as conn:
                        target = conn.execute("SELECT * FROM target_tweets WHERE id=?", (tid,)).fetchone()
                    check_rule()
                    outcome = self.match.run(target, account, cfg=rule)
                    if outcome.status == "queued":
                        stats.queued += 1
                    else:
                        stats.no_match += 1
                # 推进游标
                with get_conn() as conn:
                    if newest_id:
                        conn.execute("UPDATE search_rules SET newest_id_cursor=?, last_run_at=? WHERE id=?",
                                     (newest_id, utcnow_iso(), rule["id"]))
                    else:
                        conn.execute("UPDATE search_rules SET last_run_at=? WHERE id=?", (utcnow_iso(), rule["id"]))
                    conn.commit()
            except SearchCancelled:
                from ..ui.i18n import t
                stats.notes.append(t("规则「{name}」已删除，已停止本轮处理", name=rule["name"]))
            except (XClientError, ValueError) as e:
                stats.errors += 1
                stats.notes.insert(0, f"❌ 规则「{rule['name']}」出错：{e}")
                _log_read(account["id"], _kind(account), "search_recent", 0, success=False, error=str(e))
            except Exception as e:
                stats.errors += 1
                stats.notes.insert(0, f"❌ 规则「{rule['name']}」出错：{type(e).__name__}: {e}")
                _log_read(account["id"], _kind(account), "search_recent", 0, success=False, error=str(e))
            finally:
                active_rule.reset(token)

        if stats.tweets_fetched and stats.queued == 0 and stats.no_match == 0 and below:
            tip = f"这次抓到的推文全部未达标（相关性打分低于达标分 {min(min_scores)}）。"
            if not llm_ok:
                tip += "当前没配置 LLM，打分只是关键词粗估，普遍偏低——建议到「设置 → LLM」配置网关，或先把规则达标分调到 4~5。"
            else:
                tip += "可到「搜索规则」把达标分调低，或放宽语义条件。"
            stats.notes.append(tip)
        if stats.tweets_fetched:
            stats.notes.append("每条推文的打分和被过滤的原因都在「抓取记录」页")
        if pool.summary():
            stats.notes.append(pool.summary())
        if progress:
            progress(1.0, "完成")
        return stats


def _hm(dt: datetime) -> str:
    from ..ui.layout import fmt_time  # 延迟导入：按界面显示时区
    return fmt_time(to_iso(dt))


def _kind(account: sqlite3.Row) -> str:
    return "x_official" if account["access_type"] == "official" else "x_unofficial"
