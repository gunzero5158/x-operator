"""任务队列（design-v1.1 §8.2）：核心页。逐条卡片，可编辑文案、换素材、批准/跳过/拉黑/删除。

顶部按状态、发送账号和帖子类型筛选；列表批量操作区统一选择记录并执行转移、清理等操作。

自动刷新只在「条目集合变了」时才重绘，避免把用户正在编辑的文案冲掉。
已发送条目显示 X 上的链接与「回查核实」结果（发送接口返回成功 ≠ 一定真的发出去了）。
"""
from __future__ import annotations

from .batch_bar import BatchBar
from ..core.error_types import ERROR_LABELS, SESSION_ERROR, UNKNOWN_SEND, error_filter, error_type
from .filter_url import bind_filter_url, update_filter_keys
from .pagination import pagination
from .i18n import Labels, t as _tr

from nicegui import run, ui

from ..core import media, textlimit, queue_actions
from ..core.compliance import ComplianceGuard, SKIP_REASON_LABEL
from ..core.langdetect import lang_name as source_lang_name
from ..db.database import get_conn, utcnow_iso
from .layout import page_title, detail_text, preview_text
from .layout import (QUEUE_STATUS_LABEL, confirm, fmt_time, fmt_views, hint, llm_wait, notify_long, run_job,
                     shell, source_label, tag, tag_legend, tweet_link)
from .media_widget import MediaField, media_badge, media_strip
from .pickers import pick_material_dialog

ORIGIN_LABEL = {"ai_match": "AI 匹配素材", "manual": "手动选素材", "ai_write": "AI 撰写", "scheduled": "定时发帖计划"}
VERIFY_LABEL = {"ok": ("已回查：X 上能查到 ✅", "text-green-600"),
                "missing": ("⚠ 发送接口返回成功，但回查时在 X 上查不到——可能被限制/静默丢弃，请点链接确认", "text-red-600"),
                "unknown": ("未能回查（网络/权限问题），请点链接确认", "text-gray-500")}


_LIMIT = 25


# 各状态按「这个状态自己的时间」倒序：待审核看创建时间，已批准 / 发送中 / 失败 / 已跳过 / 已过期看决定时间，已发送看发送时间
_ORDER_BY = {
    "pending": "rq.created_at DESC, rq.id DESC",
    "sent": "COALESCE(rq.sent_at, rq.decided_at, rq.created_at) DESC, rq.id DESC",
}
_ORDER_DEFAULT = "COALESCE(rq.decided_at, rq.created_at) DESC, rq.id DESC"


# 状态筛选里的「未发送的全部」：还有可能发出去的几种状态放在一起看，账号失效时一次筛全
UNSENT = "unsent"
UNSENT_STATUSES = ("pending", "approved", "failed")
UNSENT_LABEL = "未发送的全部（待审核 + 待发送 + 失败）"
# 能批量转给别的账号的状态（发送中 / 已发送的不能动）
TRANSFERABLE = ("pending", "approved", "failed", "skipped", "expired")
ALL_ACCOUNTS = 0
ACTION_TYPE_LABELS = {"all": "全部类型", "reply": "回复", "post": "发帖"}
BATCH_LABELS = {"restore": "捞回待审核", "approve": "批准", "skip": "跳过", "revert": "撤回到待审核",
                "recheck": "重新判断", "force": "突破规则并放回待审核", "transfer": "转给其他账号", "verify": "重新回查"}
BATCH_DETAILS = {
    "restore": "放回待审核、重试次数清零，保留失败原因；已回复过的条目不会重复恢复。批准后才会重新发送。",
    "approve": "使用当前编辑框中的文案，检查空白和账号长度上限。批准后将进入正常发送队列，分发器可能自动发送。",
    "skip": "将选中的待审核任务标记为已跳过。未保存的文案修改不会写入；之后可重新判断。",
    "revert": "仅撤回尚未开始发送的任务。已经发送或发送中的任务会保留。",
    "recheck": "重新检查黑名单、去重、作者冷却与时效；通过的放回待审核，过期的移入已过期，其余保留并显示原因。",
    "force": "保留文案和附件，绕过黑名单、作者冷却与时效，仍需审核批准。去重、账号状态和发送额度限制仍保留。",
    "verify": "逐条查询 X 上的发送结果，会产生读取请求；无法查询的条目会保留供重试。",
}
ACC_STATUS_LABEL = {"active": "", "paused": "已暂停", "auth_error": "凭据失效"}
DELETED_LABEL = "已删除"


def _where(status: str, account_id: int = ALL_ACCOUNTS, action_type: str = "all", error_kind: str = "all") -> tuple[str, list]:
    if status == UNSENT:
        sql, args = f"rq.status IN ({','.join('?' * len(UNSENT_STATUSES))})", list(UNSENT_STATUSES)
    else:
        sql, args = "rq.status=?", [status]
    if account_id:
        sql += " AND rq.account_id=?"; args.append(int(account_id))
    if action_type not in ACTION_TYPE_LABELS:
        raise ValueError("Invalid action type")
    if action_type != "all":
        sql += " AND rq.action_type=?"; args.append(action_type)
    extra, values = error_filter(error_kind, "rq.error_msg")
    sql += " AND " + extra
    args.extend(values)
    return sql, args


def _load(status: str, account_id: int = ALL_ACCOUNTS, action_type: str = "all", offset: int = 0, limit: int | None = None, error_kind: str = "all"):
    order = _ORDER_BY.get(status, _ORDER_DEFAULT)
    where, args = _where(status, account_id, action_type, error_kind)
    with get_conn() as conn:
        items = conn.execute(
            "SELECT rq.*, a.handle AS acc_handle, a.deleted_at AS acc_deleted, tt.author_handle, tt.author_id, tt.text AS tgt_text, "
            "tt.text_zh, tt.tweet_id AS tgt_tweet_id, tt.lang AS tgt_lang, tt.view_count AS tgt_views, "
            "tt.llm_relevance_score AS tgt_score, tt.tweet_created_at AS tgt_created_at, tt.source AS tgt_source, "
            "tt.source_rule_id AS tgt_rule_id, sr.min_llm_score AS rule_min, sr.name AS rule_name, sr.source_kind AS rule_kind, "
            "wu.handle AS watched_handle, "
            "(SELECT other.id FROM review_queue other WHERE other.target_tweet_id=rq.target_tweet_id AND other.id<>rq.id "
            "AND other.status IN ('pending','approved','sending','sent') "
            "ORDER BY CASE WHEN other.status='sent' THEN 1 ELSE 0 END, other.id DESC LIMIT 1) AS related_queue_id "
            f"FROM (SELECT * FROM review_queue rq WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?) rq "
            "JOIN accounts a ON a.id=rq.account_id "
            "LEFT JOIN target_tweets tt ON tt.id=rq.target_tweet_id "
            "LEFT JOIN search_rules sr ON sr.id=tt.source_rule_id AND tt.source='search' "
            "LEFT JOIN watched_users wu ON wu.id=tt.source_rule_id AND tt.source='monitor' "
            f"ORDER BY {order}", [*args, _LIMIT if limit is None else limit, max(0, offset)]).fetchall()
    return items


def _counts(account_id: int = ALL_ACCOUNTS, action_type: str = "all", error_kind: str = "all") -> dict[str, int]:
    extra, args = error_filter(error_kind)
    clauses = [extra]
    if account_id:
        clauses.append("account_id=?"); args.append(account_id)
    if action_type != "all":
        clauses.append("action_type=?"); args.append(action_type)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    with get_conn() as conn:
        rows = conn.execute("SELECT status, COUNT(*) AS c FROM review_queue" + where + " GROUP BY status", args).fetchall()
    out = {r["status"]: r["c"] for r in rows}
    out[UNSENT] = sum(out.get(k, 0) for k in UNSENT_STATUSES)
    return out


def _account_filter_options(status: str, action_type: str = "all", error_kind: str = "all") -> dict:
    """账号筛选下拉：{0: 全部账号, id: @handle · 凭据失效（当前状态下 N 条）}。停用 / 失效的账号也列出来，正是要清理它们；
    已删除的账号只在当前状态下还有它的记录时列出。"""
    with get_conn() as conn:
        accs = conn.execute("SELECT id, handle, status, deleted_at FROM accounts ORDER BY (deleted_at IS NOT NULL), (status='active'), is_primary DESC, id").fetchall()
        where, args = _where(status, action_type=action_type, error_kind=error_kind)
        cnt = {r["account_id"]: r["c"] for r in conn.execute(
            f"SELECT rq.account_id, COUNT(*) AS c FROM review_queue rq WHERE {where} GROUP BY rq.account_id", args)}
    opts = {ALL_ACCOUNTS: _tr('全部账号')}
    for a in accs:
        if a["deleted_at"] and not cnt.get(a["id"]):
            continue
        st = DELETED_LABEL if a["deleted_at"] else ACC_STATUS_LABEL.get(a["status"], a["status"])
        opts[a["id"]] = f"@{a['handle']}" + (f" · {st}" if st else "") + f"（{cnt.get(a['id'], 0)}）"
    return opts


def _matching_ids(status: str, account_id: int = ALL_ACCOUNTS, action_type: str = "all") -> list[int]:
    """当前筛选下的全部条目 id（不受分页限制）。"""
    where, args = _where(status, account_id, action_type)
    with get_conn() as conn:
        return [r["id"] for r in conn.execute(f"SELECT rq.id FROM review_queue rq WHERE {where} ORDER BY rq.id", args).fetchall()]


def transfer_items(item_ids: list[int], target_ids: list[int], expected_records: dict | None = None) -> dict:
    """把条目批量转给其他账号：选多个目标账号就按顺序平均分。只转 TRANSFERABLE 状态的（发送中 / 已发送跳过）；
    目标账号必须是启用中的。待发送的条目如果超出新账号的长度上限（免费账号 280 单位），退回待审核让人删减，不然发送时必失败。
    返回 {moved, per_account: {handle: n}, back_to_pending, not_movable, error}。"""
    res = {"moved": 0, "per_account": {}, "back_to_pending": 0, "not_movable": 0, "error": "", "moved_ids": []}
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        accs = {a["id"]: a for a in conn.execute("SELECT * FROM accounts WHERE status='active' AND deleted_at IS NULL").fetchall()}
        targets = [accs[i] for i in dict.fromkeys(int(t) for t in target_ids) if i in accs]
        if not targets:
            res["error"] = _tr('没有选启用中的目标账号')
            conn.rollback()
            return res
        items = conn.execute(f"SELECT id, status, account_id, final_text FROM review_queue WHERE id IN ({','.join('?' * len(item_ids))}) ORDER BY id",
                             list(item_ids)).fetchall() if item_ids else []
        res["not_movable"] += len(set(item_ids)) - len(items)
        k = 0
        for it in items:
            expected = (expected_records or {}).get(it["id"])
            if expected_records is not None and (expected is None or any(it[k] != expected[k] for k in ("status", "account_id"))):
                res["not_movable"] += 1
                continue
            if it["status"] not in TRANSFERABLE:
                res["not_movable"] += 1
                continue
            acc = targets[k % len(targets)]
            k += 1
            if it["status"] == "approved" and textlimit.over_by(it["final_text"] or "", acc):
                cur = conn.execute("UPDATE review_queue SET account_id=?, status='pending', decided_at=NULL WHERE id=? AND status='approved'",
                                   (acc["id"], it["id"]))
                res["back_to_pending"] += cur.rowcount
            else:
                cur = conn.execute("UPDATE review_queue SET account_id=? WHERE id=? AND status=?", (acc["id"], it["id"], it["status"]))
            if cur.rowcount:
                res["moved"] += 1
                res["moved_ids"].append(it["id"])
                res["per_account"][acc["handle"]] = res["per_account"].get(acc["handle"], 0) + 1
            else:
                res["not_movable"] += 1   # 刚好被分发器拿去发了
        conn.commit()
    return res


def _approve(item_id: int, text: str, refresh):
    if not (text or "").strip():
        ui.notify(_tr('文案不能为空'), type="negative"); return
    with get_conn() as conn:
        acc = conn.execute("SELECT a.* FROM accounts a JOIN review_queue rq ON rq.account_id=a.id WHERE rq.id=?", (item_id,)).fetchone()
    if acc is not None and textlimit.over_by(text, acc):
        ui.notify(textlimit.over_message(text, acc) + _tr('。请删减，或点「AI 缩写」，或换一个 Premium 账号发'), type="negative", multi_line=True, close_button=True, timeout=12000); return
    with get_conn() as conn:
        conn.execute("UPDATE review_queue SET final_text=?, status='approved', decided_at=? WHERE id=? AND status='pending'",
                     (text.strip(), utcnow_iso(), item_id))
        conn.commit()
    ui.notify(_tr('已批准，等待分发发送（可点右上「触发发送」立即尝试）'), type="positive")
    refresh()


def _skip(item_id: int, refresh, reason: str = "manual_skip"):
    with get_conn() as conn:
        conn.execute("UPDATE review_queue SET status='skipped', skip_reason=?, decided_at=? WHERE id=?",
                     (reason, utcnow_iso(), item_id))
        conn.commit()
    ui.notify(_tr('已跳过'), type="info")
    refresh()


def _skip_blacklist(item_id: int, author_id: str, author_handle: str, refresh):
    with get_conn() as conn:
        if author_id:
            conn.execute("INSERT INTO blacklist(x_user_id, handle, reason, created_at) VALUES (?,?,?,?) "
                         "ON CONFLICT(x_user_id) DO NOTHING",
                         (author_id, author_handle or "", _tr('审核时手动拉黑'), utcnow_iso()))
        conn.execute("UPDATE review_queue SET status='skipped', skip_reason='blacklist', decided_at=? WHERE id=?",
                     (utcnow_iso(), item_id))
        conn.commit()
    ui.notify(_tr('已跳过并拉黑 @{p0}', p0=author_handle), type="warning")
    refresh()


def _revert_to_pending(item_id: int, refresh):
    with get_conn() as conn:
        cur = conn.execute("UPDATE review_queue SET status='pending', decided_at=NULL WHERE id=? AND status='approved'",
                           (item_id,))
        conn.commit()
    ui.notify(_tr('已撤回到待审核') if cur.rowcount else _tr('该条目已开始发送，无法撤回'), type="info" if cur.rowcount else "warning")
    refresh()


def _set_account(item_id: int, account_id: int) -> bool:
    """待审核条目临时改用别的账号发。"""
    with get_conn() as conn:
        cur = conn.execute("UPDATE review_queue SET account_id=? WHERE id=? AND status='pending'", (account_id, item_id))
        conn.commit()
    return cur.rowcount > 0


def _active_account_options() -> dict:
    with get_conn() as conn:
        rows = conn.execute("SELECT id, handle, is_primary, is_premium FROM accounts WHERE status='active' ORDER BY is_primary DESC, id").fetchall()
    return {a["id"]: f"@{a['handle']}" + (_tr('（主号）') if a["is_primary"] else "") + (_tr('（会员）') if a["is_premium"] else "") for a in rows}


def _account_limits() -> dict:
    with get_conn() as conn:
        return {a["id"]: textlimit.limit_for(a) for a in conn.execute("SELECT id, is_premium FROM accounts").fetchall()}


def _shorten(jobs, item_id: int, text: str, account_id: int) -> tuple[str, str]:
    """任务队列里手动点「AI 缩写」。返回 (新正文, 说明)；失败时新正文为空。"""
    from ..core.matcher import extract_must_include
    with get_conn() as conn:
        acc = conn.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
        lang = (conn.execute("SELECT tt.lang FROM review_queue rq LEFT JOIN target_tweets tt ON tt.id=rq.target_tweet_id WHERE rq.id=?",
                             (item_id,)).fetchone() or {"lang": ""})["lang"] or ""
    new, note = textlimit.fit(text, acc, jobs.llm, extract_must_include(text), lang)
    if new == text:
        return "", note or _tr('正文没有超出上限，不需要缩写')
    with get_conn() as conn:
        conn.execute("UPDATE review_queue SET final_text=? WHERE id=? AND status='pending'", (new, item_id)); conn.commit()
    return new, note


def _swap_material(item_id: int, material_id: int, text: str) -> None:
    with get_conn() as conn:
        mat = conn.execute("SELECT media_files FROM materials WHERE id=?", (material_id,)).fetchone()
        conn.execute("UPDATE review_queue SET material_id=?, final_text=?, final_media_files=?, origin='manual', llm_reason='人工换用素材' "
                     "WHERE id=? AND status='pending'", (material_id, text, mat["media_files"] if mat else "[]", item_id))
        conn.commit()


def _set_media(item_id: int, files: list[str]) -> bool:
    """待审核条目改附件。"""
    with get_conn() as conn:
        cur = conn.execute("UPDATE review_queue SET final_media_files=? WHERE id=? AND status='pending'",
                           (media.dump_files(files), item_id))
        conn.commit()
    return cur.rowcount > 0


def _delete(item_id: int, expected_status: str | tuple[str, ...] | None = None,
            expected_account_id: int | None = None) -> bool:
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT target_tweet_id, status, account_id FROM review_queue WHERE id=?", (item_id,)).fetchone()
        allowed = (expected_status,) if isinstance(expected_status, str) else expected_status
        if (row is None or row["status"] == "sending" or (allowed and row["status"] not in allowed)
                or (expected_account_id is not None and row["account_id"] != expected_account_id)):
            conn.rollback()
            return False
        conn.execute("DELETE FROM review_queue WHERE id=?", (item_id,))
        if row and row["target_tweet_id"] and row["status"] not in ("sent",):
            conn.execute("UPDATE target_tweets SET process_status='no_match', "
                         "llm_relevance_reason='任务队列条目已被手动删除，可重新选素材 / AI 撰写' "
                         "WHERE id=? AND process_status IN ('queued','expired') "
                         "AND NOT EXISTS (SELECT 1 FROM review_queue q WHERE q.target_tweet_id=target_tweets.id "
                         "AND q.status IN ('pending','approved','sending','sent'))",
                         (row["target_tweet_id"],))
        conn.commit()
    return True


def _delete_all(status: str, account_id: int = ALL_ACCOUNTS, action_type: str = "all") -> int:
    ids = _matching_ids(status, account_id, action_type)
    return sum(_delete(i, status if status != UNSENT else UNSENT_STATUSES, account_id or None) for i in ids)


def _delete_selected(records: dict[int, tuple[str, int]]) -> tuple[int, int]:
    """Preserve moved/changed tasks and all sending tasks, even after confirmation."""
    done = sum(_delete(item_id, status, account_id) for item_id, (status, account_id) in records.items())
    return done, len(records) - done


def register(jobs) -> None:
    @ui.page("/queue")
    def queue_page(status: str = "pending", account: int = ALL_ACCOUNTS, action_type: str = "all", error_kind: str = "all"):
        if error_kind not in ERROR_LABELS:
            error_kind = "all"
        with shell("/queue"):
            if status not in QUEUE_STATUS_LABEL and status != UNSENT:
                status = "pending"
            if action_type not in ACTION_TYPE_LABELS:
                action_type = "all"
            if account not in _account_filter_options(status, action_type):
                account = ALL_ACCOUNTS
            with ui.row().classes("xo-page-heading w-full"):
                page_title(_tr('任务队列'), _tr('审核文案，安排每一次发布'))
                with ui.row().classes("xo-toolbar w-full items-center gap-2"):
                    status_sel = ui.select(_status_options(account, action_type), value=status).props("dense outlined")
                    acc_filter = ui.select(_account_filter_options(status, action_type), value=account, label=_tr('发送账号')) \
                        .props("dense outlined").classes("min-w-40") \
                        .tooltip(_tr('只看某个账号的条目；账号凭据失效时选它，再批量转给其他账号或批量删除'))
                    type_filter = ui.select({k: _tr(v) for k, v in ACTION_TYPE_LABELS.items()}, value=action_type,
                                            label=_tr('帖子类型')).props("dense outlined").classes("min-w-32").mark("queue-type-filter")
                    error_select = ui.select({k: _tr(v) for k, v in ERROR_LABELS.items()}, value=error_kind,
                                             label=_tr("错误类型")).props("dense outlined").mark("queue-error-filter")
                    ui.button(_tr('触发发送'), icon="send",
                              on_click=lambda: run_job(jobs.dispatcher.tick, _tr('发送'), render)).props("outline")
            acc_hint = ui.label("").classes("text-sm text-orange-600")

            hint(_tr('流程：待审核 → 批准 → 待发送 → 分发器按账号活跃时段/间隔自动发出（或点「触发发送」立即尝试）→ 已发送（自动回查 X 上是否真的存在）。')
                     , after_row=True)
            with ui.expansion(_tr('审核与标签说明'), icon="help_outline").classes("xo-help w-full text-sm"):
                tag_legend(["account", "reply", "post", "source", "ai", "warn", "media", "metric"])
                ui.markdown(
                    _tr('- **统计口径**：这里按发布任务计数（回复和主帖），抓取记录按原推文计数。同一推文重新生成草稿时，旧任务仍保留，数量可能不同。\n- **已过期**：这条回复草稿已超时，不代表原推文失效；即使已有新草稿或已发送任务，旧的过期任务也会保留在这里。\n- **回复 / 发帖**：回复 = 回在别人推文下面；发帖 = 自己账号发主贴（来自定时发帖计划）。\n- **来源**：AI 匹配素材 / 手动选素材 / AI 撰写 / 定时发帖计划——这条文案是怎么来的。\n- **📎 附件**：发送时会随正文一起上传的配图 / 视频。\n- **含链接**：正文里有 http 链接。只是提醒，不是这条的实际扣费：官方 API 通道发含链接的推文按 X 的定价约 $0.20/条（小号 Cookie 通道免费）；而且在别人帖子下带外链容易被折叠或限流，回复类建议只 @ 不带链接。\n- **自动翻译，请重点检查**：文案是机器翻译过来的，发之前多看一眼。\n- **时效至**：待审核、待发送和已跳过的回复超过这个时间会自动标「已过期」（设置 → 合规参数「回复条目时效」）。\n- **过期后处理**：勾选条目可批量删除或突破规则放回待审核；单条可确认原文和附件后突破规则立即发送。')
                ).classes("text-xs text-gray-600")
            body = ui.column().classes("w-full gap-3")
            # dirty：正在改文案的条目 id；busy：有弹窗开着。两者任一非空时自动刷新只更新计数、不重绘卡片，
            # 免得把用户改到一半的文案或开着的弹窗冲掉
            state = {"sig": None, "dirty": set(), "busy": 0, "selected": set(), "visible": {}, "deleting": False, "updating_filters": False, "processing": False, "items": {}, "editors": {}, "selection_records": {}}
            state.update(page=0, size=_LIMIT, selecting=False, drafts={}, draft_records={}, batch_action=None)
            paused_hint = ui.label("").classes("text-xs text-orange-500")

            def signature(items) -> tuple:
                return tuple((it["id"], it["status"], it["verify_status"]) for it in items)

            def acc_id() -> int:
                return int(acc_filter.value or 0)

            def render(force: bool = True):
                if body.is_deleted or body.client.is_deleted:
                    return
                # Do not even query/rebuild the list while a user is operating it.
                if not force and (state["dirty"] or state["busy"] or state["selected"]):
                    return
                counts = _counts(acc_id(), type_filter.value, error_select.value)
                total = counts.get(status_sel.value, 0)
                scope_statuses = UNSENT_STATUSES if status_sel.value == UNSENT else (status_sel.value,)
                available_statuses = {s for s in scope_statuses if counts.get(s, 0)}
                state["page"] = min(state["page"], max(0, (total - 1) // state['size']))
                items = _load(status_sel.value, acc_id(), type_filter.value, state["page"] * state['size'], state['size'], error_kind=error_select.value)
                sig = (total, signature(items))
                if not force:
                    if sig == state["sig"]:
                        return
                paused_hint.text = ""
                state["sig"] = sig
                for item_id, editor in state["editors"].items():
                    if item_id in state["dirty"] and not editor.is_deleted:
                        state["drafts"][item_id] = editor.value
                        state['draft_records'].setdefault(item_id, dict(state['items'][item_id]))
                    else:
                        state["drafts"].pop(item_id, None)
                        state['draft_records'].pop(item_id, None)
                if state['dirty']:
                    with get_conn() as conn:
                        pending_ids = {r[0] for r in conn.execute(
                            f"SELECT id FROM review_queue WHERE status='pending' AND id IN ({','.join('?' * len(state['dirty']))})",
                            list(state['dirty']))}
                    for item_id in state['dirty'] - pending_ids:
                        state['drafts'].pop(item_id, None)
                        state['draft_records'].pop(item_id, None)
                    state['dirty'].intersection_update(pending_ids)
                drafts = state["drafts"]
                state["editors"].clear()
                state["items"] = {it["id"]: dict(it) for it in items}
                # Option/count updates are not user filter changes.
                state["updating_filters"] = True
                try:
                    status_sel.set_options(_status_options(acc_id(), type_filter.value, error_select.value), value=status_sel.value)
                    acc_filter.set_options(_account_filter_options(status_sel.value, type_filter.value, error_select.value), value=acc_id())
                    update_filter_keys(status_sel)
                    update_filter_keys(acc_filter)
                finally:
                    state["updating_filters"] = False
                sync_toolbar()
                body.clear()
                state["visible"] = {it["id"]: (it["status"], it["account_id"]) for it in items if it["status"] != "sending"}
                state["selection_records"] = {i: r for i, r in state["selection_records"].items() if i in state["selected"]}
                with body:
                    def change_page(page):
                        state['page'] = max(0, page)
                        render()

                    def change_size(size):
                        state.update(page=0, size=size)
                        render()

                    def pager(position):
                        pagination(state['page'], state['size'], total, change_page, change_size,
                                   marker='queue-' + position)

                    pager('top')
                    if not items:
                        ui.label(_tr('此状态下暂无条目 🎉') if not acc_id() else _tr('这个账号在此状态下没有条目')).classes("text-gray-400")
                        pager('bottom')
                        return
                    checkboxes = []
                    def select_all(value, page_only=False):
                        source = state['items'] if page_only else filtered_records() if value else {}
                        records = {i: dict(state['draft_records'].get(i, state["items"].get(i, r))) for i, r in source.items()
                                   if r["status"] != "sending"} if value else {}
                        state["selection_records"] = records
                        state["selected"] = set(records)
                        state["selecting"] = True
                        try:
                            for checkbox in checkboxes:
                                checkbox.set_value(value)
                        finally:
                            state["selecting"] = False
                        bar.update(len(state["selected"]))

                    available = {key: _tr(label) for key, label in BATCH_LABELS.items()
                                 if available_statuses & queue_actions.ACTION_STATUSES[key]}
                    if state["visible"]:
                        available["delete"] = _tr('批量删除')

                    async def execute_batch(action):
                        if action == "delete":
                            await delete_selected()
                        else:
                            await process_selected(action)

                    def eligible(action):
                        if state["deleting"] or state["processing"]:
                            return False
                        if action == "delete":
                            return bool(state["selected"])
                        return any(r["status"] in queue_actions.ACTION_STATUSES[action]
                                   for i, r in state["selection_records"].items() if i in state["selected"])

                    bar = BatchBar(available, lambda: select_all(True), lambda: select_all(False),
                                   execute_batch, eligible, marker="queue-batch-action", select_page=lambda: select_all(True, page_only=True))
                    bar.container.mark("queue-batch-area")
                    if state['batch_action'] in available:
                        bar.action.set_value(state['batch_action'])
                    bar.action.on_value_change(lambda e: state.update(batch_action=e.value))

                    def select_cb(item_id, checked):
                        if state["selecting"]:
                            return
                        if checked:
                            state["selected"].add(item_id)
                            state["selection_records"].setdefault(item_id, dict(state['draft_records'].get(item_id, state["items"][item_id])))
                        else:
                            state["selected"].discard(item_id)
                            state["selection_records"].pop(item_id, None)
                        bar.update(len(state["selected"]))
                    bar.update(len(state["selected"]))

                    limits = _account_limits()
                    account_options = _active_account_options() if any(it['status'] == 'pending' for it in items) else {}
                    for it in items:
                        _card(it, render, delete_cb, swap_cb, verify_cb, attach_cb, shorten_cb, state["dirty"], recheck_cb, force_cb, send_now_cb, restore_failed_cb,
                              force_send_cb, select_cb if it["status"] != "sending" else None, it["id"] in state["selected"], checkboxes, state["editors"], limits, account_options)
                        if it["status"] == "pending" and it["id"] in drafts:
                            state["editors"][it["id"]].set_value(drafts[it["id"]])
                    pager('bottom')

            async def delete_selected(records: dict | None = None):
                if state["deleting"] or state["processing"]:
                    return
                if records is None:
                    records = {i: (r["status"], r["account_id"]) for i, r in state["selection_records"].items() if i in state["selected"]}
                if not records:
                    return
                state["deleting"] = True
                state["busy"] += 1
                confirmed = False
                try:
                    title = _tr('删除选中的 {count} 条任务？', count=len(records))
                    confirmed = await confirm(title,
                        _tr('只删除确认范围内的任务，不删除素材、X 上的推文或发送账本。发送中、状态或发送账号已改变的任务会保留。未发送任务删除后，对应抓取记录在没有其他待处理或已发送任务时退回「达标但未生成回复」。此操作不可撤销。'),
                        ok_label=_tr('删除选中'))
                    if not confirmed:
                        return
                    done, kept = await run.io_bound(_delete_selected, records)
                    state["selected"].difference_update(records)
                    ui.notify(_tr('已删除 {done} 条，保留 {kept} 条', done=done, kept=kept),
                              type="warning" if kept else "positive")
                finally:
                    state["deleting"] = False
                    state["busy"] -= 1
                    if confirmed:
                        render()

            async def delete_cb(it):
                if it["status"] == "pending" or it["status"] == "approved":
                    state["busy"] += 1
                    try:
                        ok = await confirm(_tr('删除这条待处理的条目？'),
                                           _tr('对应的抓取记录会退回「达标但未生成回复」，之后可在抓取记录页重新处理。'))
                    finally:
                        state["busy"] -= 1
                    if not ok:
                        return
                deleted = _delete(it["id"], it["status"])
                ui.notify(_tr('已删除') if deleted else _tr('条目状态已改变，未删除，请刷新'), type="positive" if deleted else "warning")
                render()

            async def swap_cb(it):
                state["busy"] += 1
                try:
                    res = await pick_material_dialog(it["tgt_text"] or "", it["tgt_lang"], title=_tr('换一条素材'))
                finally:
                    state["busy"] -= 1
                if res is None:
                    return
                mid, text = res
                _swap_material(it["id"], mid, text)
                ui.notify(_tr('已换用所选素材'), type="positive")
                render()

            async def attach_cb(it):
                state["busy"] += 1
                try:
                    files = await _attach_dialog(media.parse_files(it["final_media_files"]))
                finally:
                    state["busy"] -= 1
                if files is None:
                    return
                if _set_media(it["id"], files):
                    ui.notify(_tr('附件已更新') if files else _tr('已去掉附件'), type="positive")
                else:
                    ui.notify(_tr('该条目已不是待审核状态'), type="warning")
                render()

            async def shorten_cb(it, text: str, account_id: int):
                if not jobs.llm.configured:
                    ui.notify(_tr('AI 缩写需要先到「设置 → LLM」配置网关'), type="warning"); return
                client = ui.context.client
                async with llm_wait(_tr('AI 缩写'), scene="shorten", result_link=(_tr('查看任务队列'), "/queue")) as task:
                    new, note = await run.io_bound(_shorten, jobs, it["id"], text, account_id)
                    task.finish(note, ok=bool(new))
                if not client.is_deleted:
                    with client.content:
                        notify_long(note, ok=bool(new), kind=None if new else "warning")
                        if new:
                            state["dirty"].discard(it["id"])
                            state["sig"] = None
                            render(force=False)

            async def verify_cb(it):
                ui.notify(_tr('正在到 X 上回查…'), type="info")
                st = await run.io_bound(jobs.dispatcher.verify_item, it["id"])
                notify_long(VERIFY_LABEL.get(st, (_tr('未知'), ""))[0], ok=(st == "ok"), kind=None if st == "ok" else ("negative" if st == "missing" else "warning"))
                render()

            def recheck_cb(it):
                ok, detail = jobs.guard.recheck_skipped(it["id"])
                ui.notify((_tr('已放回待审核，可在「待审核」里批准') if ok else detail),
                          type="positive" if ok else "warning", multi_line=True)
                render()

            async def restore_failed_cb(it):
                unknown = error_type(it["error_msg"]) == "unknown"
                if unknown:
                    state["busy"] += 1
                    try:
                        if not await confirm(_tr(UNKNOWN_SEND), _tr('请先到 X 核实。若已发出或无法确定，请取消，以免重复发送。'),
                                             ok_label=_tr('已确认未发出'), color="warning"):
                            return
                    finally:
                        state["busy"] -= 1
                done, detail = jobs.guard.restore_failed(it["id"], expected_account_id=it["account_id"],
                                                         confirmed_unsent=unknown)
                ui.notify(detail, type="positive" if done else "negative", multi_line=True)
                if done:
                    render()

            async def force_cb(it):
                reason = SKIP_REASON_LABEL.get(it["skip_reason"] or "", it["skip_reason"] or _tr('未记录原因'))
                state["busy"] += 1
                try:
                    ok = await confirm(_tr('强制放回待审核？'),
                                       _tr('当前拦截原因：{p0}。放行后这条会绕过作者冷却 / 黑名单 / 时效检查；批准后仍受账号状态、发送时段、发送间隔和日上限约束。请确认你清楚为什么要这么做。', p0=reason), ok_label=_tr('放行'), color="warning")
                finally:
                    state["busy"] -= 1
                if not ok:
                    return
                done, detail = jobs.guard.force_restore(it["id"], expected_status=it["status"])
                ui.notify(detail, type="positive" if done else "negative", multi_line=True)
                render()

            async def force_send_cb(it):
                state["busy"] += 1
                try:
                    with ui.dialog() as dlg, ui.card().classes("w-[680px] max-w-[95vw] max-h-[90vh] overflow-auto"):
                        ui.label(_tr('突破规则并立即发送？')).classes("text-lg font-bold")
                        ui.label(_tr('任务 #{p0} · 发送账号 @{p1}', p0=it['id'], p1=it['acc_handle']))
                        if it["tgt_tweet_id"]:
                            tweet_link(it["author_handle"], it["tgt_tweet_id"])
                        ui.label(it["final_text"] or _tr('（文案为空）')).classes("whitespace-pre-wrap break-words w-full")
                        media_strip(media.parse_files(it["final_media_files"]))
                        hint(_tr('确认即视为批准，将按以上原文案和附件发送。绕过作者冷却、黑名单、草稿时效、发送时段和间隔；同一推文去重、账号状态、日上限、长度与附件检查仍保留。暂不能发送会留在待发送，发送失败进入正常失败流程。'),
                             after_row=True)
                        with ui.row().classes("w-full justify-end gap-2"):
                            ui.button(_tr('取消'), on_click=lambda: dlg.submit(False)).props("flat")
                            ui.button(_tr('确认并发送'), icon="send", on_click=lambda: dlg.submit(True)).props("color=orange")
                    dlg.open()
                    if not await dlg:
                        return
                    ui.notify(_tr('正在发送，可继续使用其他功能…'), type="info")
                    ok, detail = await run.io_bound(jobs.dispatcher.send_now, it["id"], force_expired=True,
                                                    expected_account_id=it["account_id"])
                    notify_long(detail, ok=ok, kind=None if ok else "warning")
                except Exception as exc:
                    notify_long(_tr('发送处理异常：{p0}。请检查条目当前状态，勿重复提交。', p0=exc), ok=False)
                finally:
                    state["busy"] -= 1
                    render()

            async def send_now_cb(it):
                ui.notify(_tr('正在发送…'), type="info")
                ok, detail = await run.io_bound(jobs.dispatcher.send_now, it["id"])
                notify_long(detail, ok=ok, kind=None if ok else "warning")
                render()

            def filtered_records():
                where, args = _where(status_sel.value, acc_id(), type_filter.value, error_select.value)
                with get_conn() as conn:
                    # Only approval needs a text snapshot. Do not load attachments,
                    # errors or generation metadata for thousands of hidden cards.
                    return {it["id"]: dict(it) for it in conn.execute(
                        "SELECT rq.id,rq.status,rq.account_id,rq.action_type,"
                        "CASE WHEN rq.status='pending' THEN rq.final_text ELSE NULL END AS final_text "
                        "FROM review_queue rq WHERE " + where, args)}

            def scope_text() -> str:
                st = status_sel.value
                label = UNSENT_LABEL if st == UNSENT else QUEUE_STATUS_LABEL.get(st, st)
                who = _account_handle(acc_id())
                return (_tr('@{p0} 的', p0=who) if who else "") + f"「{label} · {_tr(ACTION_TYPE_LABELS[type_filter.value])} · {_tr(ERROR_LABELS[error_select.value])}」"

            def sync_toolbar():
                aid = acc_id()
                acc_hint.text = ""
                if aid:
                    with get_conn() as conn:
                        a = conn.execute("SELECT handle, status, deleted_at FROM accounts WHERE id=?", (aid,)).fetchone()
                    if a is not None and a["deleted_at"]:
                        acc_hint.text = _tr('@{p0} 已删除，这里只剩它的历史记录（保留着用于去重和作者冷却）。', p0=a['handle'])
                    elif a is not None and a["status"] != "active":
                        n = _counts(aid, type_filter.value).get(UNSENT, 0)
                        acc_hint.text = (_tr('@{p0} 当前「{p1}」，名下 {p2} 条未发送的条目发不出去：可在下方批量操作区转给其他账号或删除。处理全部时，状态选「未发送的全部」，再点「全选列表所有条目」。', p0=a['handle'], p1=ACC_STATUS_LABEL.get(a['status'], a['status']), p2=n))

            async def process_selected(action: str, records: dict | None = None):
                if state["processing"] or state["deleting"]:
                    return
                if records is None:
                    records = {i: dict(r) for i, r in state["selection_records"].items() if i in state["selected"]}
                if not records:
                    return
                drafts = {i: text for i, text in state["drafts"].items() if i in records}
                drafts.update({i: e.value for i, e in state["editors"].items() if i in records and not e.is_deleted})
                state["processing"] = True
                state["busy"] += 1
                client = body.client
                controls = [(e, e.enabled) for e in [status_sel, acc_filter, type_filter, error_select, *body.descendants()]
                            if hasattr(e, "set_enabled")]
                for control, _ in controls:
                    control.disable()
                executed = False
                try:
                    if action == "transfer":
                        scope = _tr('已勾选') + ' · ' + scope_text()
                        destinations = await _transfer_dialog(scope, len(records), acc_id())
                        if not destinations:
                            return
                        executed = True
                        result = await run.io_bound(transfer_items, list(records), destinations, records)
                        completed = set(result["moved_ids"])
                        text = _tr('已完成 {done} 条，未完成 {kept} 条', done=len(completed), kept=len(records)-len(completed))
                        if result["error"]:
                            text += "；" + result["error"]
                        if result["not_movable"]:
                            text += "；" + _tr('条目状态或账号已改变，请刷新后重试')
                        if result["back_to_pending"]:
                            text += "；" + _tr('其中 {count} 条超出新账号长度上限，已退回待审核。', count=result["back_to_pending"])
                    else:
                        title = _tr('对选中的 {count} 条任务执行「{action}」？', count=len(records), action=_tr(BATCH_LABELS[action]))
                        if not await confirm(title,
                                             _tr(BATCH_DETAILS[action]), ok_label=_tr('确认执行'),
                                             color="warning" if action in ("approve", "force") else "primary"):
                            return
                        executed = True
                        ui.notify(_tr('批量处理中…'), type="info")
                        result = await run.io_bound(queue_actions.apply_selected, jobs, action, records, drafts)
                        completed = result["done"]
                        text = _tr('已完成 {done} 条，未完成 {kept} 条', done=len(completed), kept=len(records)-len(completed))
                        for reason, count in result["reasons"].items():
                            text += "；" + _tr('{p0}（{p1} 条）', p0=_tr(reason), p1=count)
                        if action == "verify":
                            outcome = result["outcomes"]
                            text += "；" + _tr('回查结果：存在 {ok} 条，未找到 {missing} 条，未知 {unknown} 条',
                                               ok=outcome.get("ok", 0), missing=outcome.get("missing", 0), unknown=outcome.get("unknown", 0))
                    state["selected"].difference_update(completed)
                    state["dirty"].difference_update(completed)
                    for item_id in completed:
                        state["drafts"].pop(item_id, None)
                        state['draft_records'].pop(item_id, None)
                    if not client.is_deleted:
                        with client.content:
                            warning = len(completed) != len(records) or bool(result.get("outcomes", {}).get("missing"))
                            notify_long(text, ok=not warning, kind="warning" if warning else None)
                finally:
                    state["processing"] = False
                    state["busy"] -= 1
                    for control, enabled in controls:
                        if not control.is_deleted:
                            control.set_enabled(enabled)
                    if executed and not client.is_deleted:
                        with client.content:
                            render()

            def on_filter_change():
                if state["updating_filters"] or state["processing"]:
                    return
                state["selected"].clear()
                state["selection_records"].clear()
                state["page"] = 0
                state["dirty"].clear()
                state["drafts"].clear()
                state['draft_records'].clear()
                state['batch_action'] = None
                render()
            defaults = {"status": status, "account": account, "action_type": action_type, "error_kind": error_kind}
            bind_filter_url(status_sel, "status", defaults)
            bind_filter_url(acc_filter, "account", defaults)
            bind_filter_url(type_filter, "action_type", defaults)
            status_sel.on_value_change(on_filter_change)
            acc_filter.on_value_change(on_filter_change)
            type_filter.on_value_change(on_filter_change)
            bind_filter_url(error_select, "error_kind", defaults)
            error_select.on_value_change(on_filter_change)
            render()
            ui.timer(5.0, lambda: render(force=False))


def _status_options(account_id: int = ALL_ACCOUNTS, action_type: str = "all", error_kind: str = "all") -> dict:
    c = _counts(account_id, action_type, error_kind)
    return {k: f"{v}（{c.get(k, 0)}）" for k, v in QUEUE_STATUS_LABEL.items() if k != "sending"} | \
        ({"sending": _tr('发送中（{p0}）', p0=c['sending'])} if c.get("sending") else {}) | {UNSENT: f"{UNSENT_LABEL}（{c[UNSENT]}）"}


def _account_deleted(account_id: int) -> bool:
    with get_conn() as conn:
        row = conn.execute("SELECT deleted_at FROM accounts WHERE id=?", (int(account_id),)).fetchone()
    return bool(row and row["deleted_at"])


def _account_handle(account_id: int) -> str:
    if not account_id:
        return ""
    with get_conn() as conn:
        row = conn.execute("SELECT handle FROM accounts WHERE id=?", (int(account_id),)).fetchone()
    return row["handle"] if row else ""


async def _transfer_dialog(scope: str, n: int, source_id: int) -> list[int] | None:
    """选转给哪些账号。返回目标账号 id 列表，取消返回 None。"""
    opts = {k: v for k, v in _active_account_options().items() if k != source_id}
    with ui.dialog() as dlg, ui.card().classes("w-[560px] max-w-[95vw]"):
        ui.label(_tr('批量转给其他账号')).classes("text-lg font-bold")
        ui.label(_tr('把{p0}共 {p1} 条条目改由下面选的账号发送。', p0=scope, p1=n)).classes("text-sm")
        if not opts:
            ui.label(_tr('除了这个账号没有其他启用中的账号：先到「设置 → 账号」启用或添加一个。')).classes("text-sm text-orange-600")
        sel = ui.select(opts, value=[], multiple=True, label=_tr('转给哪些账号（选多个 = 平均分）')).classes("w-full").props("outlined use-chips")
        hint(_tr('条目状态不变：待审核的仍待审核，待发送的按新账号的活跃时段 / 发送间隔 / 日上限发出；失败的转过去后可以再点「捞回待审核」。待发送的条目超出新账号长度上限（免费账号 280 单位）会退回待审核。发送中 / 已发送的不会动。'), after_row=True)

        def ok():
            if not sel.value:
                ui.notify(_tr('先选至少一个账号'), type="warning"); return
            dlg.submit([int(x) for x in sel.value])
        with ui.row().classes("w-full justify-end gap-2"):
            ui.button(_tr('取消'), on_click=lambda: dlg.submit(None)).props("flat")
            ui.button(_tr('转移'), icon="swap_horiz", on_click=ok).props("color=primary")
    dlg.open()
    return await dlg


async def _attach_dialog(initial: list[str]):
    """改附件的弹窗。返回新列表，取消返回 None。"""
    with ui.dialog() as dlg, ui.card().classes("w-[640px] max-w-[95vw] max-h-[92vh] overflow-auto"):
        ui.label(_tr('这条的配图 / 视频')).classes("text-lg font-bold")
        mf = MediaField(initial, note=_tr('发送时用这条的发送账号上传。'))

        def ok():
            if not mf.ready():
                return
            err = media.check_set(mf.files)
            if err:
                ui.notify(err, type="negative"); return
            dlg.submit(list(mf.files))
        with ui.row().classes("w-full justify-end gap-2"):
            ui.button(_tr('取消'), on_click=lambda: dlg.submit(None)).props("flat")
            ui.button(_tr('保存附件'), icon="save", on_click=ok).props("color=primary")
    dlg.open()
    return await dlg


def _error_text(message):
    if error_type(message) == "unknown":
        return _tr('发送结果未知，请先到 X 核实后逐条恢复。')
    if (message or "").startswith(SESSION_ERROR):
        return _tr(SESSION_ERROR)
    return message


def _card(it, refresh, delete_cb, swap_cb, verify_cb, attach_cb, shorten_cb, dirty: set, recheck_cb=None, force_cb=None, send_now_cb=None,
          restore_failed_cb=None, force_send_cb=None, select_cb=None, selected=False, checkboxes=None, editors=None, limits=None, account_options=None):
    files = media.parse_files(it["final_media_files"])
    limits = _account_limits() if limits is None else limits
    cur_acc = {"id": it["account_id"]}
    with ui.card().classes("w-full"):
        with ui.row().classes("items-center gap-2 w-full"):
            if select_cb:
                checkbox = ui.checkbox(_tr('选择'), value=selected, on_change=lambda e: select_cb(it["id"], bool(e.value))) \
                    .mark(f"queue-select-{it['id']}")
                if checkboxes is not None:
                    checkboxes.append(checkbox)
            if it["status"] == "pending" and it["error_msg"]:
                ui.label(_tr('上次发送失败：{p0}（已捞回，批准前请确认问题已解决）', p0=_error_text(it['error_msg']))).classes("text-xs text-red-600 w-full")
            if it["status"] == "pending":
                opts = _active_account_options() if account_options is None else account_options
                if it["account_id"] not in opts:
                    opts = {it["account_id"]: _tr('@{p0}（未启用）', p0=it['acc_handle']), **opts}
                acc_sel = ui.select(opts, value=it["account_id"], label=_tr('发送账号')).props("dense outlined").classes("w-44") \
                    .tooltip(_tr('这条由哪个账号发出；改了就按新账号的间隔/日上限/活跃时段发'))
                def on_acc_change(e):
                    if _set_account(it["id"], int(acc_sel.value)):
                        cur_acc["id"] = int(acc_sel.value); update_len()
                        ui.notify(_tr('已改用 ') + opts.get(acc_sel.value, "") + _tr(' 发送'), type="positive")
                    else:
                        ui.notify(_tr('该条目已不是待审核状态'), type="warning")
                acc_sel.on("update:model-value", on_acc_change)
            else:
                tag(f"@{it['acc_handle']}" + (_tr('（已删除）') if it["acc_deleted"] else ""), "account",
                    _tr('发送账号') + (_tr('：这个账号已经删除，记录保留用于去重和作者冷却') if it["acc_deleted"] else ""))
            tag(_tr('回复') if it["action_type"] == "reply" else _tr('发帖'), it["action_type"] if it["action_type"] in ("reply", "post") else "reply",
                _tr('回复 = 回在别人推文下；发帖 = 自己账号发主贴'))
            origin = it["origin"] or ("scheduled" if it["scheduled_post_id"] else "ai_match")
            tag(_tr('来源：') + ORIGIN_LABEL.get(origin, origin), "ai" if origin == "ai_write" else "source", _tr('这条文案是怎么来的'))
            if it["target_tweet_id"] and it["tgt_source"]:
                tag(source_label(it["tgt_source"], it["rule_name"], it["rule_kind"], it["watched_handle"]), "source",
                    _tr('目标推文是哪条搜索规则 / 哪个监控推主抓来的（回复方式、免审核、回复账号都按它的设置）'))
            if it["is_auto_translated"]:
                tag(_tr('自动翻译'), "warn", _tr('文案是机器翻译过来的，发之前重点检查'))
            if it["force_send"]:
                tag(_tr('人工放行'), "warn", _tr('从「已跳过」或「已过期」人工放行：发送时不按作者冷却 / 黑名单 / 时效拦，也不会自动过期'))
            media_badge(files)
            if "http://" in (it["final_text"] or "") or "https://" in (it["final_text"] or ""):
                tag(_tr('含链接'), "metric").tooltip(_tr('正文里有外链。官方 API 通道发含链接推文约 $0.20/条（小号通道免费）；回复里带外链易被折叠。详见页顶「标签是什么意思」'))
            ui.label(f"#{it['id']} · {fmt_time(it['created_at'])}").classes("text-xs text-gray-400")
            if it["expires_at"] and it["status"] in ("pending", "approved", "skipped", "expired"):
                ui.label(_tr('时效至 {p0}', p0=fmt_time(it['expires_at']))).classes("text-xs text-orange-400")
            ui.space()
            ui.button(icon="delete", on_click=lambda: delete_cb(it)).props("flat dense round color=negative").tooltip(_tr('删除此条目'))

        if it["action_type"] == "reply" and it["tgt_text"]:
            with ui.column().classes("xo-source-quote w-full"):
                with ui.row().classes("items-center gap-2 w-full"):
                    ui.label(_tr('@{p0} 的推文', p0=it['author_handle'])).classes("text-xs text-gray-500")
                    # 与「抓取记录」页的卡片保持同一套小标签：相关性 / 语言 / 观看量 / 发推时间
                    if it["tgt_score"] is not None:
                        sc = it["tgt_score"]
                        thr = it["rule_min"] if it["rule_min"] is not None else 7
                        tag(_tr('相关性 {p0}/10', p0=sc) + (_tr('（达标线 {p0}）', p0=thr) if it["tgt_source"] == "search" else ""),
                            "metric_ok" if sc >= thr else "metric_bad", _tr('AI 给的相关性分；绿 = 达到规则的达标分，红 = 没达到'))
                    if it["tgt_lang"]:
                        tag(lang_name(it["tgt_lang"]), "metric", _tr('推文语言'))
                    if it["tgt_views"] is not None:
                        tag(f"👁 {fmt_views(it['tgt_views'])}", "metric", _tr('抓取时的观看量'))
                    if it["tgt_created_at"]:
                        ui.label(_tr('发推于 {p0}', p0=fmt_time(it['tgt_created_at']))).classes("text-xs text-gray-400")
                preview_text(it["tgt_text"])
                if it["text_zh"]:
                    detail_text(_tr('中文翻译'), it["text_zh"])
                tweet_link(it["author_handle"], it["tgt_tweet_id"])

        if it["llm_reason"]:
            conf = _tr('（置信度 {p0}）', p0=format(it['llm_confidence'], '.2f')) if it["llm_confidence"] is not None else ""
            with ui.expansion(_tr('生成说明 {p0}', p0=conf)).classes("w-full"):
                ui.label(it["llm_reason"])

        editable = it["status"] == "pending"
        ta = None
        if editable:
            ta = ui.textarea(label=_tr('待发布文案'), value=it["final_text"]).classes("w-full").props("outlined autogrow input-class=xo-multilingual-input")
        else:
            ui.label(_tr('发布文案')).classes('text-xs text-gray-500')
            preview_text(it["final_text"] or '')
        if editable and editors is not None:
            editors[it["id"]] = ta
        wl_label = ui.label("").classes("text-xs")

        def update_len():
            wl = textlimit.weighted_len((ta.value if editable else it["final_text"]) or "")
            lim = limits.get(cur_acc["id"], textlimit.FREE_LIMIT)
            over = wl > lim
            wl_label.text = _tr('{p0}/{p1} 单位', p0=wl, p1=lim) + (_tr('（会员账号）') if lim >= 1000 else _tr('（中日韩每字 2、链接 23；≈140 个汉字）')) + \
                            (_tr('  ⚠ 超出上限，批准前请删减或点「AI 缩写」') if over else "")
            wl_label.classes(replace="text-xs " + ("text-red-500" if over else "text-gray-400"))
            if editable and shorten_btn is not None:
                shorten_btn.set_visibility(over)
            if editable:
                if (ta.value or "") != (it["final_text"] or ""):
                    dirty.add(it["id"])
                else:
                    dirty.discard(it["id"])
        if editable:
            ta.on_value_change(lambda e: update_len())
        shorten_btn = None
        media_strip(files)
        if it["status"] == "expired" and it["related_queue_id"]:
            ui.label(_tr('这是历史过期草稿；同一原推文另有任务 #{p0} 待处理或已发送。请处理已有任务，这条旧草稿不能重复放行，可删除。', p0=it['related_queue_id'])).classes("text-sm text-orange-600")
        if it["status"] in ("skipped", "expired"):
            current = ComplianceGuard().check_hard(it)
            detail = current.detail
            if current.ok:
                detail = (_tr('当前黑名单、去重、作者冷却和草稿时效检查均通过。点击「重新判断」可放回待审核；账号状态、发送时段和日上限会在发送时另行检查。') if it["status"] == "skipped" else
                          _tr('当前硬性检查通过，但已过期记录不会自动恢复；可人工放回待审核或确认后立即发送。'))
            detail_text(_tr('当前检查结果'), detail, warning=not current.ok)

        with ui.row().classes("gap-2 items-center flex-wrap"):
            if it["status"] == "pending":
                ui.button(_tr('批准'), icon="check", on_click=lambda: _approve(it["id"], ta.value, refresh)).props("color=primary")
                ui.button(_tr('附件') if not files else _tr('附件（{p0}）', p0=len(files)), icon="attach_file", on_click=lambda: attach_cb(it)).props("outline") \
                    .tooltip(_tr('给这条加 / 换 / 去掉配图和视频'))
                shorten_btn = ui.button(_tr('AI 缩写'), icon="compress", on_click=lambda: shorten_cb(it, ta.value or "", cur_acc["id"])).props("outline color=orange") \
                    .tooltip(_tr('让 AI 把正文缩到这个账号的长度上限以内（保留链接和 @）'))
                if it["action_type"] == "reply":
                    ui.button(_tr('换素材'), icon="swap_horiz", on_click=lambda: swap_cb(it)).props("outline").tooltip(_tr('从素材库另选一条替换当前文案'))
                ui.button(_tr('跳过'), on_click=lambda: _skip(it["id"], refresh)).props("outline")
                if it["action_type"] == "reply":
                    ui.button(_tr('跳过并拉黑作者'),
                              on_click=lambda: _skip_blacklist(it["id"], it["author_id"], it["author_handle"], refresh)
                              ).props("color=negative outline")
            elif it["status"] == "approved":
                ui.label(_tr('已批准，等待分发器发送')).classes("text-sm text-gray-500")
                ui.button(_tr('立即发送'), icon="bolt", on_click=lambda: send_now_cb(it)).props("outline dense color=orange") \
                    .tooltip(_tr('不等活跃时段和发送间隔，现在就发这一条（账号日上限和合规检查照常）'))
                ui.button(_tr('撤回到待审核'), on_click=lambda: _revert_to_pending(it["id"], refresh)).props("flat")
            elif it["status"] == "skipped":
                reason = it["skip_reason"] or ""
                ui.label(_tr('已跳过 · ') + SKIP_REASON_LABEL.get(reason, reason or _tr('未记录原因'))).classes("text-sm text-gray-500")
                ui.button(_tr('重新判断'), icon="refresh", on_click=lambda: recheck_cb(it)).props("outline dense") \
                    .tooltip(_tr('按现在的情况把跳过规则再查一遍（黑名单 / 是否已回复过 / 作者冷却 / 时效）；都不成立就放回待审核'))
                ui.button(_tr('强制放回待审核'), icon="lock_open", on_click=lambda: force_cb(it)).props("outline dense color=orange") \
                    .tooltip(_tr('人工放行：不管跳过原因直接放回待审核，发送时也不再按冷却 / 黑名单 / 时效拦（已回复过的除外）'))
            elif it["status"] == "expired":
                ui.label(_tr('已过期')).classes("text-sm text-gray-500")
                ui.button(_tr('突破规则并放回待审核'), icon="lock_open", on_click=lambda: force_cb(it)).props("outline dense color=orange")
                ui.button(_tr('突破规则并发送'), icon="send", on_click=lambda: force_send_cb(it)).props("outline dense color=orange")
            elif it["status"] == "failed":
                with ui.column().classes("w-full items-start gap-3"):
                    detail = _error_text(it["error_msg"])
                    label = detail if error_type(it["error_msg"]) == "unknown" else _tr('发送失败') + (f" · {detail}" if detail else "")
                    ui.label(label).classes("text-sm text-red-600 break-words w-full")
                    ui.button(_tr('捞回待审核'), icon="restore", on_click=lambda: restore_failed_cb(it)).props("outline dense color=orange") \
                        .tooltip(_tr('放回待审核、重试次数清零，批准后按正常流程重新发；失败原因会留在条目上供参考'))
            else:
                ui.label(_tr('状态：{p0}', p0=QUEUE_STATUS_LABEL.get(it['status'], it['status']))
                         + (f" · {SKIP_REASON_LABEL.get(it['skip_reason'], it['skip_reason'])}" if it["skip_reason"] else "")
                         + (_tr(' · 错误：{p0}', p0=it['error_msg']) if it["error_msg"] else "")).classes("text-sm text-gray-500")
        update_len()
        if it["status"] == "sent" and it["sent_tweet_id"]:
            with ui.row().classes("gap-2 items-center flex-wrap"):
                sid = str(it["sent_tweet_id"])
                if sid.isdigit():
                    ui.link(_tr('在 X 上查看已发出的这条 ↗'), f"https://x.com/{it['acc_handle']}/status/{sid}", new_tab=True).classes("text-xs")
                else:
                    ui.label(_tr('发送 id：{p0}（旧演示数据，非真实）', p0=sid)).classes("text-xs text-gray-400")
                ui.label(fmt_time(it["sent_at"])).classes("text-xs text-gray-400")
                text, cls = VERIFY_LABEL.get(it["verify_status"] or "unknown", VERIFY_LABEL["unknown"])
                ui.label(text).classes("text-xs " + cls)
                ui.button(_tr('重新回查'), icon="fact_check", on_click=lambda: verify_cb(it)).props("flat dense")


# Resolve display labels per client; keep core dictionaries and stored values unchanged.
SKIP_REASON_LABEL = Labels(SKIP_REASON_LABEL)
QUEUE_STATUS_LABEL = Labels(QUEUE_STATUS_LABEL)
ORIGIN_LABEL = Labels(ORIGIN_LABEL)
VERIFY_LABEL = Labels(VERIFY_LABEL)
ACC_STATUS_LABEL = Labels(ACC_STATUS_LABEL)


def lang_name(code):
    return _tr(source_lang_name(code))
