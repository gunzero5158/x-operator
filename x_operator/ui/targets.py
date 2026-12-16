"""抓取记录：监控/搜索抓回来的每一条推文都在这里——打分、被过滤的原因、处理状态一目了然。

这一页回答「跑了监控/搜索之后到底抓到了什么、为什么没进任务队列」。
支持 URL 参数直达：/targets?source=search&rule=3&status=filtered
可对未匹配/已过滤的推文手动「重新匹配」，也可删除、拉黑作者、批量清理。
"""
from __future__ import annotations

from .batch_bar import BatchBar
from .pagination import pagination
from .i18n import Labels, t as _tr

from nicegui import run, ui

import json

from ..adapters.base import MEDIA_KIND_LABEL
from ..core.langdetect import lang_name
from ..core.matcher import BatchMatchResult, load_source_cfg
from ..db.database import get_conn, utcnow_iso
from .layout import page_title, detail_text, preview_text
from .layout import (TARGET_STATUS_LABEL, QUEUE_STATUS_LABEL, confirm, fmt_time, fmt_views, notify_long, tag, tag_legend,
                     run_job_with_progress, shell, source_label, tweet_link)
from .pickers import ai_write_dialog, pick_material_dialog

_LIMIT = 25


def _load(status: str, source: str, rule_id: int = 0, offset: int = 0, limit: int | None = None):
    q = ("SELECT tt.*, sr.name AS rule_name, sr.min_llm_score AS rule_min, sr.source_kind AS rule_kind, wu.handle AS watched_handle, "
         "linked.id AS queue_id, linked.status AS queue_status, "
         "(SELECT COUNT(*) FROM review_queue rq WHERE rq.target_tweet_id=tt.id AND rq.status='expired') AS expired_queue_count "
         "FROM target_tweets tt "
         "LEFT JOIN review_queue linked ON linked.id=(SELECT rq.id FROM review_queue rq WHERE rq.target_tweet_id=tt.id "
         "ORDER BY CASE WHEN rq.status IN ('pending','approved','sending') THEN 0 WHEN rq.status='sent' THEN 1 "
         "WHEN rq.status IN ('failed','skipped') THEN 2 ELSE 3 END, rq.id DESC LIMIT 1) "
         "LEFT JOIN search_rules sr ON sr.id=tt.source_rule_id AND tt.source='search' "
         "LEFT JOIN watched_users wu ON wu.id=tt.source_rule_id AND tt.source='monitor' WHERE 1=1")
    args: list = []
    if status != "all":
        q += " AND tt.process_status=?"; args.append(status)
    if source != "all":
        q += " AND tt.source=?"; args.append(source)
    if rule_id:
        q += " AND tt.source='search' AND tt.source_rule_id=?"; args.append(rule_id)
    q += " ORDER BY tt.fetched_at DESC, tt.id DESC LIMIT ? OFFSET ?"
    args.extend([_LIMIT if limit is None else limit, max(0, offset)])
    with get_conn() as conn:
        return conn.execute(q, args).fetchall()


def _selection_records(status: str, source: str, rule_id: int = 0):
    sql = "SELECT id, process_status, source, source_rule_id FROM target_tweets WHERE 1=1"
    args = []
    if status != "all":
        sql += " AND process_status=?"; args.append(status)
    if source != "all":
        sql += " AND source=?"; args.append(source)
    if rule_id:
        sql += " AND source='search' AND source_rule_id=?"; args.append(rule_id)
    with get_conn() as conn:
        return {r["id"]: (r["process_status"], r["source"], r["source_rule_id"]) for r in conn.execute(sql, args)}


def _counts(source: str = "all", rule_id: int = 0) -> dict[str, int]:
    q = "SELECT process_status, COUNT(*) AS c FROM target_tweets WHERE 1=1"
    args: list = []
    if source != "all":
        q += " AND source=?"; args.append(source)
    if rule_id:
        q += " AND source='search' AND source_rule_id=?"; args.append(rule_id)
    q += " GROUP BY process_status"
    with get_conn() as conn:
        rows = conn.execute(q, args).fetchall()
    return {r["process_status"]: r["c"] for r in rows}


def _rule_options() -> dict:
    with get_conn() as conn:
        rows = conn.execute("SELECT id, name FROM search_rules ORDER BY id").fetchall()
    opts = {0: _tr('全部规则')}
    for r in rows:
        opts[r["id"]] = _tr('规则「{p0}」', p0=r['name'])
    return opts


def _delete(tid: int) -> str:
    with get_conn() as conn:
        ref = conn.execute("SELECT COUNT(*) AS c FROM review_queue WHERE target_tweet_id=?", (tid,)).fetchone()["c"]
        if ref:
            return _tr('该推文已进入任务队列，请先在「任务队列」里删除对应条目')
        conn.execute("DELETE FROM target_tweets WHERE id=?", (tid,))
        conn.commit()
    return ""


def _delete_bulk(statuses: list[str]) -> tuple[int, int]:
    """删除指定状态的抓取记录（跳过被任务队列引用的）。返回 (删除数, 保留数)。"""
    with get_conn() as conn:
        marks = ",".join("?" * len(statuses))
        ids = [r["id"] for r in conn.execute(
            f"SELECT id FROM target_tweets WHERE process_status IN ({marks})", statuses).fetchall()]
    done = kept = 0
    for i in ids:
        if _delete(i):
            kept += 1
        else:
            done += 1
    return done, kept


def _delete_selected(records: dict[int, tuple[str, str, int | None]]) -> tuple[int, int]:
    """Delete only the confirmed snapshot; recheck state, source and queue references atomically."""
    done = 0
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        for tid, (status, source, rule_id) in records.items():
            done += conn.execute(
                "DELETE FROM target_tweets WHERE id=? AND process_status=? AND source=? "
                "AND source_rule_id IS ? AND NOT EXISTS "
                "(SELECT 1 FROM review_queue WHERE target_tweet_id=target_tweets.id)",
                (tid, status, source, rule_id)).rowcount
        conn.commit()
    return done, len(records) - done


def _blacklist(author_id: str, handle: str) -> None:
    with get_conn() as conn:
        conn.execute("INSERT INTO blacklist(x_user_id, handle, reason, created_at) VALUES (?,?,?,?) "
                     "ON CONFLICT(x_user_id) DO NOTHING", (author_id, handle or "", _tr('抓取记录页手动拉黑'), utcnow_iso()))
        conn.commit()


def register(jobs) -> None:
    @ui.page("/targets")
    def targets_page(status: str = "all", source: str = "all", rule: int = 0):
        if status not in TARGET_STATUS_LABEL:
            status = "all"
        if source not in ("monitor", "search"):
            source = "all"
        if rule:
            source = "search"
        with shell("/targets"):
            with ui.row().classes("xo-page-heading w-full"):
                page_title(_tr('抓取记录'), _tr('浏览发现的内容，处理未生成的回复'))
                with ui.row().classes("xo-toolbar w-full items-center gap-2"):
                    status_f = ui.select(_status_options(source, rule), value=status).props("dense outlined")
                    source_f = ui.select({"all": _tr('全部来源'), "monitor": _tr('监控推主'), "search": _tr('语义搜索')}, value=source).props("dense outlined")
                    rule_f = ui.select(_rule_options(), value=rule if rule in _rule_options() else 0).props("dense outlined")
                    ui.button(icon="refresh", on_click=lambda: render()).props("outline dense").tooltip(_tr('刷新列表与数量；在任务队列处理后可点此同步显示'))
                    ui.button(_tr('运行监控'), icon="visibility",
                              on_click=lambda: run_job_with_progress(lambda progress: jobs.monitor.run_once(progress=progress), _tr('监控'), render, task_key='monitor')).props("outline dense")
                    ui.button(_tr('运行所有搜索规则'), icon="manage_search",
                              on_click=lambda: run_job_with_progress(lambda progress: jobs.search.run_once(progress=progress), _tr('搜索'), render, task_key='search')).props("outline dense")


            with ui.expansion(_tr('状态与处理说明'), icon="help_outline").classes("xo-help w-full text-sm"):
                tag_legend(["source", "ok", "wait", "attn", "off", "metric"])
                ui.markdown(
                    _tr('- **统计口径**：这里按抓取到的原推文计数，同一推文只记一次；任务队列按发布任务计数，同一推文可有多条历史草稿，还包含定时主帖。两边数量不要求相等。\n- **已进任务队列**：已生成回复任务，可能待审核、待发送、发送失败、已跳过或已经发送；不代表还在等审核。卡片上的关联任务显示具体状态。\n- **达标但未生成回复**：相关性够了，但素材不足、AI 撰写失败或账号不可用等原因导致没有生成草稿。「自动匹配」沿用来源规则；「素材库匹配」直接从已有回复素材中选择，保留素材原文和附件。\n- **未达标 / 被过滤**：下面几种情况之一，每条卡片上都写了具体原因——\n  ① 相关性打分低于规则的达标分（没配 LLM 时只是关键词粗估，普遍偏低）；\n  ② 推文语言不在规则选的语言内；\n  ③ 预检拦下：转推 / 自己账号的推文 / 早于规则或推主的「首次回溯」时间窗 / 作者在黑名单 / 该推文已回复过 / 作者在冷却期（设置 → 合规参数「作者冷却天数」）。\n- **待匹配**：抓到了还没来得及匹配（一般几秒内会变）。\n- **回复草稿已过期**：关联回复草稿超时，且没有其他待审核、待发送、发送中或已发送任务。原推文本身并未失效。重新生成草稿后，这条原推文回到「已进任务队列」，旧草稿仍保留在任务队列的「已过期」中。\n- **筛选与刷新**：这里按来源和规则筛选，任务队列按发送账号筛选。在队列处理后，点刷新可更新这里的状态与数量。\n- **手动处理**：只生成待审核草稿。发送前仍检查黑名单、重复回复、作者冷却和时效。')
                ).classes("text-xs text-gray-600")
            body = ui.column().classes("w-full gap-2")
            selected: set[int] = set()
            visible_ids: list[int] = []
            visible_records: dict[int, tuple[str, str, int | None]] = {}
            deleting = False
            paging = dict(page=0, size=_LIMIT, action=None)

            async def delete_selected():
                nonlocal deleting
                if deleting:
                    return
                records = {tid: visible_records[tid] for tid in selected if tid in visible_records}
                if not records:
                    return
                deleting = True
                confirmed = False
                try:
                    confirmed = await confirm(_tr('删除选中的 {count} 条抓取记录？', count=len(records)),
                                         _tr('仅删除本次勾选的记录，不扩大到其他列表。已进入任务队列或状态、来源已改变的记录会保留。此操作不可撤销。'),
                                         ok_label=_tr('删除选中'))
                    if not confirmed:
                        return
                    done, kept = await run.io_bound(_delete_selected, records)
                    ui.notify(_tr('已删除 {done} 条，保留 {kept} 条', done=done, kept=kept),
                              type="warning" if kept else "positive")
                finally:
                    deleting = False
                    if confirmed:
                        render()

            async def clear(statuses: list[str]):
                records = {i: r for i, r in _selection_records("all", "all").items() if r[0] in statuses}
                if not records:
                    ui.notify(_tr('没有可清理的记录'), type="info"); return
                if await confirm(_tr('删除 {p0} 条抓取记录？', p0=len(records)),
                                 _tr('全局清理不受当前筛选和勾选影响；已进入任务队列或状态、来源已改变的记录会保留。'), ok_label=_tr('删除')):
                    done, kept = await run.io_bound(_delete_selected, records)
                    ui.notify(_tr('已删除 {done} 条，保留 {kept} 条', done=done, kept=kept), type="warning" if kept else "positive")
                    render()

            async def rescore(item):
                ok, message = await run.io_bound(jobs.search.rescore, dict(item))
                ui.notify(message, type="positive" if ok else "warning", multi_line=True)
                if ok:
                    render()

            async def rematch(tid: int, *, material_only: bool = False):
                label = _tr('素材库匹配') if material_only else _tr('自动匹配')
                def work(progress):
                    progress(0, _tr('正在从素材库选择已有回复…') if material_only else _tr('正在按来源规则自动匹配…'))
                    outcome = jobs.match.rematch(tid, material_only=material_only)
                    result = BatchMatchResult(total=1)
                    setattr(result, outcome.status, 1)
                    result.details.append(outcome.reason)
                    return result
                await run_job_with_progress(work, f"{label} #{tid}", render,
                                            (_tr('查看待审核'), "/queue?status=pending"),
                                            task_key=f"rematch:{tid}:{material_only}")

            async def rematch_selected(*, material_only: bool = False):
                ids = sorted(selected)
                if not ids:
                    ui.notify(_tr('请先勾选要自动匹配的记录'), type="info")
                    return
                expected_status = status_f.value
                label = _tr('批量素材库匹配') if material_only else _tr('批量自动匹配')
                if not await confirm(_tr('对选中的 {count} 条抓取记录执行「{action}」？', count=len(ids), action=label),
                                     _tr('仅处理本次勾选的记录，新增记录不会自动加入。'), ok_label=_tr('确认执行')):
                    return
                scope_label = TARGET_STATUS_LABEL[expected_status]
                # 两个状态列表可并行；同一列表的两种匹配方式仍互斥。
                task_key = f"batch-rematch:{expected_status}"
                await run_job_with_progress(lambda progress: jobs.match.rematch_many(
                                                ids, progress, expected_status=expected_status, material_only=material_only),
                                            _tr('{p0} · {p1}（{p2} 条）', p0=scope_label, p1=label, p2=len(ids)), render,
                                            (_tr('查看待审核'), "/queue?status=pending"), task_key=task_key)

            def delete_one(tid: int):
                err = _delete(tid)
                ui.notify(err or _tr('已删除'), type="negative" if err else "positive")
                render()

            def blacklist(author_id: str, handle: str):
                _blacklist(author_id, handle)
                ui.notify(_tr('已拉黑 @{p0}，之后不再对其回复', p0=handle), type="warning")
                render()

            async def pick(t):
                res = await pick_material_dialog(t["text"], t["lang"])
                if res is None:
                    return
                mid, text = res
                outcome = await run.io_bound(jobs.match.manual_match, t["id"], mid, text)
                notify_long((_tr('已进入待审核：') if outcome.status == "queued" else _tr('没能生成：')) + outcome.reason,
                            ok=outcome.status == "queued")
                render()

            async def write(t):
                cfg = load_source_cfg(t)
                default_brief = ""
                if cfg is not None:
                    try:
                        default_brief = cfg["ai_brief"] or ""
                    except (IndexError, KeyError):
                        default_brief = ""
                await ai_write_dialog(jobs, t["id"], t["text"], default_brief)
                render()

            def render(preserve=False):
                if body.is_deleted or body.client.is_deleted:
                    return
                body.clear()
                if not preserve:
                    selected.clear()
                    visible_records.clear()
                    paging['action'] = None
                visible_ids.clear()
                rid = int(rule_f.value or 0)
                src = source_f.value
                if rid and src != "search":
                    src = "search"; source_f.value = "search"
                rule_f.set_visibility(src in ("search", "all"))
                status_f.set_options(_status_options(src, rid), value=status_f.value)
                counts = _counts(src, rid)
                total = sum(counts.values()) if status_f.value == 'all' else counts.get(status_f.value, 0)
                paging['page'] = min(paging['page'], max(0, (total - 1) // paging['size']))
                rows = _load(status_f.value, src, rid, paging['page'] * paging['size'], paging['size'])
                with body:
                    def change_page(page):
                        paging['page'] = max(0, page)
                        render(preserve=True)

                    def change_size(size):
                        paging.update(page=0, size=size)
                        render(preserve=True)

                    def pager(position):
                        pagination(paging['page'], paging['size'], total, change_page, change_size,
                                   marker='targets-' + position)

                    pager('top')
                    visible_ids.extend(t["id"] for t in rows)
                    for t in rows:
                        if t['id'] not in selected:
                            visible_records[t['id']] = (t['process_status'], t['source'], t['source_rule_id'])
                    checkboxes = {}
                    actions = {}
                    if status_f.value in ("filtered", "no_match"):
                        actions.update(rematch=_tr('批量自动匹配'), material=_tr('批量素材库匹配'))
                    actions.update(delete=_tr('批量删除'), clear_stale=_tr('全局清理：已过滤 / 未匹配 / 已过期'),
                                   clear_all=_tr('全局清理：全部抓取记录'))

                    selecting = False

                    def set_all(value, page_only=False):
                        nonlocal selecting
                        selected.clear()
                        if value:
                            snapshot = ({i: visible_records[i] for i in visible_ids} if page_only else
                                        _selection_records(status_f.value, source_f.value, int(rule_f.value or 0)))
                            visible_records.update({i: r for i, r in snapshot.items() if i not in visible_ids})
                            selected.update(snapshot)
                        selecting = True
                        try:
                            for checkbox in checkboxes.values():
                                checkbox.set_value(value)
                        finally:
                            selecting = False
                        bar.update(len(selected))

                    async def execute_batch(action):
                        if action == "delete":
                            await delete_selected()
                        elif action in ("rematch", "material"):
                            await rematch_selected(material_only=action == "material")
                        else:
                            await clear(["filtered", "no_match", "expired"] if action == "clear_stale" else list(TARGET_STATUS_LABEL))

                    global_hint = '全局清理不受当前筛选和勾选影响；已进入任务队列或状态、来源已改变的记录会保留。'
                    bar = BatchBar(actions, lambda: set_all(True), lambda: set_all(False), execute_batch,
                                   lambda action: not deleting and (bool(selected) or action.startswith("clear_")),
                                   marker="targets-batch-action", descriptions={"clear_stale": global_hint, "clear_all": global_hint},
                                   select_page=lambda: set_all(True, page_only=True))
                    if paging['action'] in actions:
                        bar.action.set_value(paging['action'])
                    bar.action.on_value_change(lambda e: paging.update(action=e.value))
                    bar.update(len(selected))
                    if not rows:
                        c = _counts(src, rid)
                        if sum(c.values()) == 0:
                            ui.label(_tr('这个范围内还没有抓取记录。点上方「运行监控」或「运行搜索」试试；如果刚运行过却没记录，看弹出的结果说明（可能是游标之后没新推文，或账号连不上）。')).classes("text-gray-400")
                        else:
                            ui.label(_tr('这个状态下没有记录，换个状态筛选看看。')).classes("text-gray-400")
                        pager('bottom')
                        return
                    if status_f.value in ("filtered", "no_match"):
                        detail_text(_tr('批量处理说明'), _tr('「自动匹配」沿用原规则；「素材库匹配」只选已有回复素材，保留原文和附件。两者均跳过打分和预检，成功后进入待审核。'))

                    def selection_box(tid):
                        def change(e):
                            if selecting:
                                return
                            if e.value:
                                selected.add(tid)
                            else:
                                selected.discard(tid)
                            bar.update(len(selected))
                        checkboxes[tid] = ui.checkbox(_tr('选择'), value=tid in selected, on_change=change).props("dense").mark(f"target-select-{tid}")

                    for t in rows:
                        _card(t, rematch, delete_one, blacklist, pick, write, selection_box, rescore)
                    pager('bottom')

            updating_filters = False

            def filter_changed(changed):
                nonlocal updating_filters
                if updating_filters:
                    return
                updating_filters = True
                try:
                    if changed == "source" and source_f.value != "search":
                        rule_f.set_value(0)
                    elif changed == "rule" and rule_f.value:
                        source_f.set_value("search")
                finally:
                    updating_filters = False
                ui.navigate.history.replace(f"/targets?status={status_f.value}&source={source_f.value}&rule={int(rule_f.value or 0)}")
                paging['page'] = 0
                render()

            status_f.on_value_change(lambda: filter_changed("status"))
            source_f.on_value_change(lambda: filter_changed("source"))
            rule_f.on_value_change(lambda: filter_changed("rule"))
            render()


def _status_options(source: str = "all", rule_id: int = 0) -> dict:
    c = _counts(source, rule_id)
    opts = {"all": _tr('全部状态（{p0}）', p0=sum(c.values()))}
    for k, v in TARGET_STATUS_LABEL.items():
        opts[k] = f"{v}（{c.get(k, 0)}）"
    return opts


_STATUS_KIND = {"queued": "ok", "no_match": "attn", "filtered": "off", "new": "wait", "expired": "off"}
_MEDIA_ICON = {"photo": "🖼", "video": "🎬", "gif": "🎞"}


def media_tags(media_json: str | None) -> list[tuple[str, str]]:
    """抓取记录里的附件元信息 → [(标签文字, 提示)]，按类型合并计数，例：🖼 2 / 🎬 0:42。"""
    try:
        items = json.loads(media_json or "[]")
    except (TypeError, ValueError):
        return []
    out: list[tuple[str, str]] = []
    for kind in ("photo", "video", "gif"):
        hits = [m for m in items if isinstance(m, dict) and m.get("kind") == kind]
        if not hits:
            continue
        label = f"{_MEDIA_ICON[kind]} {len(hits)}" if kind != "video" else _MEDIA_ICON[kind]
        dur = hits[0].get("duration_ms") if kind == "video" else None
        if dur:
            label += f" {int(dur) // 60000}:{(int(dur) // 1000) % 60:02d}"
        tip = _tr('推文带 {p0} 个{p1}', p0=len(hits), p1=MEDIA_KIND_LABEL[kind]) + (_tr('；规则开了「读取附图打分」才会送给 AI') if kind != "video" else _tr('（AI 最多只能看封面图）'))
        out.append((label, tip))
    return out


def _card(t, rematch, delete_one, blacklist, pick, write, selection_box=None, rescore=None):
    with ui.card().classes("xo-target-card w-full"):
        with ui.row().classes("xo-record-meta items-center gap-2 w-full"):
            if selection_box is not None:
                selection_box(t["id"])
            tag(source_label(t["source"], t["rule_name"], t["rule_kind"], t["watched_handle"]), "source",
                _tr('这条推文是哪条规则 / 哪个推主抓来的'))
            tag(TARGET_STATUS_LABEL.get(t["process_status"], t["process_status"]), _STATUS_KIND.get(t["process_status"], "off"),
                _tr('处理状态（页顶「各状态是什么意思」有解释）'))
            if t["llm_relevance_score"] is not None:
                sc = t["llm_relevance_score"]
                thr = t["rule_min"] if t["rule_min"] is not None else 7
                tag(_tr('相关性 {p0}/10', p0=sc) + (_tr('（达标线 {p0}）', p0=thr) if t["source"] == "search" else ""),
                    "metric_ok" if sc >= thr else "metric_bad", _tr('AI 给的相关性分；绿 = 达到规则的达标分，红 = 没达到'))
            if t["lang"]:
                tag(lang_name(t["lang"]), "metric", _tr('推文语言'))
            if t["view_count"] is not None:
                tag(f"👁 {fmt_views(t['view_count'])}", "metric", _tr('抓取时的观看量') + (_tr('（复查时会更新）') if t["views_recheck_until"] else ""))
            if t["views_recheck_until"] and t["process_status"] == "filtered":
                tag(_tr('观看量复查中（至 {p0}）', p0=fmt_time(t['views_recheck_until'])), "warn",
                    _tr('观看量还没到这个推主设的下限：复查期内每次监控都会重新看，涨上来就自动处理'))
            for label, tip in media_tags(t["media"]):
                tag(label, "metric", tip)
            ui.label(_tr('抓取于 {p0} · 发推于 {p1}', p0=fmt_time(t['fetched_at']), p1=fmt_time(t['tweet_created_at']))).classes("text-xs text-gray-400")
            ui.space()
            ui.button(icon="delete", on_click=lambda: delete_one(t["id"])).props("flat dense round color=negative").tooltip(_tr('删除此记录'))
        ui.label(f"@{t['author_handle'] or t['author_id']}").classes("text-xs text-gray-500")
        preview_text(t["text"])
        if t["text_zh"]:
            detail_text(_tr('中文翻译'), t["text_zh"])
        if t["llm_relevance_reason"]:
            if t["process_status"] in ("filtered", "no_match", "expired"):
                detail_text(_tr('草稿过期说明') if t["process_status"] == "expired" else _tr('未进队列'), t["llm_relevance_reason"], warning=True)
            else:
                detail_text(_tr('打分理由'), t["llm_relevance_reason"])
        tweet_link(t["author_handle"], t["tweet_id"])
        with ui.row().classes("xo-actions gap-2 items-center flex-wrap"):
            if (rescore and t["source"] == "search" and t["process_status"] == "filtered"
                    and t["llm_relevance_score"] is not None and not t["queue_id"]):
                ui.button(_tr("AI 重新打分"), icon="refresh", on_click=lambda: rescore(t)).props("dense outline") \
                    .tooltip(_tr("达标后移入待匹配，不自动生成或发送回复。"))
            if t["queue_id"]:
                label = QUEUE_STATUS_LABEL.get(t["queue_status"], t["queue_status"])
                ui.link(_tr('关联任务 #{p0} · {p1} →', p0=t['queue_id'], p1=label), f"/queue?status={t['queue_status']}").classes("text-xs")
                if t["expired_queue_count"] and t["queue_status"] != "expired":
                    ui.label(_tr('另有 {p0} 条历史过期草稿', p0=t['expired_queue_count'])).classes("text-xs text-gray-500")
            if t["process_status"] in ("no_match", "filtered", "expired", "new"):
                ui.button(_tr('自动匹配'), icon="autorenew", on_click=lambda: rematch(t["id"])).props("dense outline color=primary") \
                    .tooltip(_tr('跳过打分和预检，按来源规则的回复方式自动生成一次草稿，进待审核'))
                ui.button(_tr('素材库匹配'), icon="inventory_2", on_click=lambda: rematch(t["id"], material_only=True)) \
                    .props("dense outline color=primary") \
                    .tooltip(_tr('从启用的回复素材中自动选择，保留原文和附件，不再 AI 撰写或润色；成功后进入待审核'))
            with ui.button(_tr('更多操作'), icon="more_horiz").props("flat dense"):
                with ui.menu():
                    if t["process_status"] in ("no_match", "filtered", "expired", "new"):
                        ui.menu_item(_tr('手动选素材'), on_click=lambda: pick(t))
                        ui.menu_item(_tr('AI 撰写'), on_click=lambda: write(t))
                    if t["author_id"]:
                        ui.menu_item(_tr('拉黑作者'), on_click=lambda: blacklist(t["author_id"], t["author_handle"])).classes("text-negative")


# Resolve display labels per client; keep core dictionaries and stored values unchanged.
MEDIA_KIND_LABEL = Labels(MEDIA_KIND_LABEL)
TARGET_STATUS_LABEL = Labels(TARGET_STATUS_LABEL)
QUEUE_STATUS_LABEL = Labels(QUEUE_STATUS_LABEL)
