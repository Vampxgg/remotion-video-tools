"""Map the growing rendered list to logical pages, independent of the DOM batch size."""

import re
import time
from collections import OrderedDict
from copy import deepcopy
from itertools import product, zip_longest
from math import ceil

from utils.logger import setup_module_logger
from utils.settings import BossOcrSettings, settings

from .mapping import UnconfirmedFilter, check_fields, flat_job, query
from .schema import CaptureRejected, Halt, key

DETAIL_CAP = 4
INDUSTRY_CAP = 3
logger = setup_module_logger(__name__, "boss_ocr/worker.log")


def industry_batches(filters: dict[str, str]) -> list[dict[str, str]]:
    if not filters.get("industry"):
        return [filters]
    codes = list(dict.fromkeys(filters["industry"].split(",")))
    return [
        dict(filters, industry=",".join(codes[i : i + INDUSTRY_CAP]))
        for i in range(0, len(codes), INDUSTRY_CAP)
    ]


class Cache:
    def __init__(self, limit, ttl=300):
        self.limit = limit
        self.ttl = ttl
        self.items = OrderedDict()

    def get(self, k):
        if k in self.items:
            expiry, value = self.items[k]
            if expiry > time.monotonic():
                return deepcopy(value)
            del self.items[k]
        return None

    def put(self, k, value):
        self.items[k] = (time.monotonic() + self.ttl, deepcopy(value))
        self.items.move_to_end(k)
        if len(self.items) > self.limit:
            self.items.popitem(last=False)


def window(session, args, offset, limit, previous, budget, *, include_visible=False):
    cards = {}
    for _ in range(36):
        budget.remaining()
        prior = list(cards)
        data = session.search(dict(args, advance=prior) if prior else args, budget)
        if data.get("page") not in (None, 1) or bool(data["cards"]) == bool(
            data["empty"]
        ):
            raise Halt("列表为空但未确认无结果，或物理页码异常")
        cards = {}
        for card in data["cards"]:
            if not key(card.get("url")) or not card.get("title"):
                raise Halt("列表存在身份不明的岗位")
            cards.setdefault(card["url"], card)
        urls = list(cards)
        if urls[: len(prior)] != prior:
            raise Halt("追加时列表顺序变化")
        ended = data["more"] is False or data["empty"]
        if len(urls) == len(prior) and not ended:
            raise Halt("无法确认列表增长或结束")
        end = offset + limit
        if ended or len(urls) > end or (len(urls) == end and data["more"] is True):
            n = min(offset, len(previous))
            if urls[:n] != previous[:n]:
                raise Halt("历史列表前缀变化，请核对原页进度")
            selected = [
                cards[u] for u in urls[offset : None if include_visible else end]
            ]
            return selected, urls[:end], len(urls) > end or not ended
    raise Halt("超出列表加载预算，未推进页码")


class Collector:
    def __init__(self, session, interval=None):
        self.session = session
        self.interval = (
            BossOcrSettings().BOSS_OCR_DETAIL_INTERVAL_SECONDS
            if interval is None
            else interval
        )
        self.next_detail = 0
        self.rows = Cache(64)
        self.prefixes = Cache(32)
        self.pages = Cache(16, 120)

    def collect(
        self,
        budget,
        keywords,
        city_codes,
        max_pages,
        max_items_per_query,
        include_raw,
        include_description,
        start_page,
        page_size,
        filters,
        boss_seen: list[str] | None = None,
    ):
        combos = list(product(keywords, city_codes))
        if include_description and len(combos) > DETAIL_CAP:
            raise Halt("详情单轮最多 4 个组合，请拆分请求", "invalid_parameter")
        requested = page_size or settings.BOSS_ZHIPIN_DIRECT_PAGE_SIZE
        limit = min(max_items_per_query or max_pages * requested, max_pages * requested)
        warnings = []
        if include_description and limit * len(combos) > DETAIL_CAP:
            warnings.append("详情单轮最多核验 4 个候选，已按组合分配，请分批采集")
        # Validate every query before navigating.
        batches = industry_batches(filters)
        searches = [
            [query(word, city, batch) for batch in batches] for word, city in combos
        ]
        if len(batches) > 1:
            warnings.append(
                f"公司行业每次最多选择 3 项，已分 {len(batches)} 组查询并按岗位去重"
            )
            logger.info(
                "operation_id=%s industry_batches=%s detail_cap=%s",
                budget.operation_id,
                [b["industry"] for b in batches],
                DETAIL_CAP,
            )
        if boss_seen is not None:
            if (
                len(combos) != 1
                or len(batches) != 1
                or not include_description
                or max_pages != 1
            ):
                raise Halt("动态续采仅支持单个搜索范围", "invalid_parameter")
            return self._rolling(
                searches[0][0],
                filters,
                combos[0],
                start_page,
                min(limit, DETAIL_CAP),
                set(boss_seen),
                include_raw,
                budget,
            )
        jobs = []
        pages = 0
        more = False
        widths = []
        checked = False
        for i, ((word, code), args) in enumerate(zip(combos, searches)):
            count = limit
            if include_description:
                base, extra = divmod(DETAIL_CAP, len(combos))
                count = min(limit, base + (i < extra))
            # A short last page must not skip candidates on the following call.
            width = min(requested, count)
            if count % width:
                pages_needed = ceil(count / width)
                width = count // pages_needed
                if count != width * pages_needed:
                    count = width * pages_needed
                    warnings.append("本轮保留整页，余量请从下一页继续")
            widths.append(width)
            scope = (tuple(part["url"] for part in args), include_description, width)
            cache_key = (scope, start_page, count, include_raw)
            result = self.pages.get(cache_key)
            if result is None:
                if not checked:
                    self.session.verify(budget)
                    checked = True
                result = self._one(
                    args,
                    filters,
                    word,
                    code,
                    scope,
                    start_page,
                    count,
                    include_raw,
                    budget,
                )
                self.pages.put(cache_key, result)
            rows, done, has_more, notes = result
            jobs.extend(rows)
            pages += done
            more |= has_more
            warnings.extend(notes)
        budget.remaining()
        return {
            "jobs": jobs,
            "warnings": list(dict.fromkeys(warnings)),
            "summary": {
                "keywords": keywords,
                "city_codes": city_codes,
                "max_pages": max_pages,
                "max_items_per_query": max_items_per_query,
                "include_raw": include_raw,
                "include_description": include_description,
                "combinations": len(combos),
                "pages_fetched": pages,
                "total_jobs": len(jobs),
                "mode": "ocr",
                "page_size": widths[0] if len(set(widths)) == 1 else None,
                "start_page": start_page,
                "next_page": start_page + pages if len(combos) == 1 else None,
                "has_more": more,
                "total_count": None,
                "res_count": None,
            },
        }

    def _rolling(self, args, filters, combo, page, width, seen, raw, budget):
        # One stable pass over the current ordering. Never derive offsets from returned jobs.
        self.session.verify(budget)
        prior = []
        pending_tail = False
        selected = []
        for _ in range(8):
            budget.remaining()
            try:
                data = self.session.search(
                    dict(args, advance=prior) if prior else args, budget
                )
            except Halt as exc:
                if (
                    exc.code != "boss_page_invalid"
                    or budget.diagnostic.get("page_state") != "growth_unconfirmed"
                    or not prior
                    or not selected
                    or width <= 1
                ):
                    raise
                # Keep one slot open until the tail can be verified. Detail capture
                # rechecks each candidate against the live page before it can be saved.
                selected = selected[: width - 1]
                pending_tail = True
                break
            cards = data["cards"]
            if data.get("page") not in (None, 1) or bool(cards) == bool(data["empty"]):
                raise Halt("无法确认列表或空结果")
            links = list(
                dict.fromkeys(
                    c["url"] for c in cards if key(c.get("url")) and c.get("title")
                )
            )
            if prior and (
                links[: len(prior)] != prior
                or len(links) == len(prior)
                and data["more"] is not False
            ):
                raise Halt("列表追加时顺序或边界不稳定")
            selected = []
            unique = set(seen)
            for index, card in enumerate(cards[:48]):
                jid = key(card.get("url"))
                if jid and jid in unique:
                    continue
                if jid:
                    unique.add(jid)
                selected.append((index, jid, card))
            ended = data["empty"] or data["more"] is False
            capped = len(cards) >= 48 and (len(cards) > 48 or not ended)
            if (
                ended
                or capped
                or len(selected) > width
                or (len(selected) == width and data["more"] is True)
                or any(not v[1] for v in selected)
            ):
                break
            if not links:
                raise Halt("无法确认列表增长或结束")
            prior = links
        else:
            raise Halt("列表追加超过本次核验预算")
        jobs, notes, slots, positions = [], [], [], []
        if pending_tail:
            notes.append("列表末尾尚未确认，仅保存已核验岗位")
        mismatches = 0
        for index, jid, card in selected[:width]:
            positions.append(index)
            slots.append(jid)
            if not jid:
                notes.append(f"位置 {index + 1} 身份未确定")
                continue
            try:
                check_fields(card, args["city"], filters, allow_missing=True)
                row = self._verified_row(None, card, args, filters, budget)
                if row is None:
                    raise CaptureRejected("OCR 核验未通过")
                jobs.append(flat_job(row, *combo, page, raw))
                mismatches = 0
            except (UnconfirmedFilter, CaptureRejected) as exc:
                if str(exc) in {"列表与详情 ID 不匹配", "详情与候选岗位不一致"}:
                    mismatches += 1
                    if mismatches >= 3:
                        raise Halt("多个岗位身份核验失败", "paused") from exc
                else:
                    mismatches = 0
                notes.append(f"位置 {index + 1} {exc}")
                logger.warning(
                    "operation_id=%s job=%s candidate=%s rejected=%s",
                    budget.operation_id,
                    jid,
                    index + 1,
                    exc,
                )
            except Halt as exc:
                if exc.code != "boss_page_invalid":
                    raise
                slots[-1] = None
                notes.append(str(exc))
                break
        bounded = capped and len(selected) <= width
        complete = not pending_tail and None not in slots and (bool(jobs) or not slots)
        more = (
            (len(selected) > width or not ended) if complete and not bounded else None
        )
        return {
            "jobs": jobs,
            "warnings": notes,
            "summary": {
                "combinations": 1,
                "mode": "ocr",
                "start_page": page,
                "page_size": width,
                "total_jobs": len(jobs),
                "pages_fetched": int(complete),
                "has_more": more,
                "next_page": page + 1 if complete else None,
                "boss_batch": {
                    "version": 1,
                    "complete": complete,
                    "slots": slots,
                    "positions": positions,
                    "bounded": bounded,
                    "page": page,
                    "scanned": min(48, len(cards)),
                },
            },
        }

    def _merged_window(self, searches, scope, offset, count, budget):
        # A single cursor indexes the union. No group can contribute more than
        # offset+count distinct rows to this prefix, even when other groups overlap.
        end = offset + count
        streams = []
        more = False
        for args in searches:
            cards, _, remaining = window(self.session, args, 0, end, [], budget)
            streams.append(cards)
            more |= remaining
            logger.info(
                "operation_id=%s group=%s/%s candidates=%s more=%s",
                budget.operation_id,
                len(streams),
                len(searches),
                len(cards),
                remaining,
            )
        merged = {}
        for row in zip_longest(*streams):
            for group, card in enumerate(row):
                if card is not None:
                    merged.setdefault(key(card["url"]), (group, card))
        previous = self.prefixes.get(scope) or []
        prefix = list(merged)[:end]
        n = min(offset, len(previous))
        if prefix[:n] != previous[:n]:
            raise Halt("行业分组的历史列表前缀变化，请核对原页进度")
        self.prefixes.put(scope, prefix)
        selected = list(merged.values())[offset:end]
        # The last search is still open. Finish its details first, then reopen
        # each other contributing list once. Its rankings can change, so look
        # up the original IDs without substituting jobs at the same positions.
        for_group = {}
        for position, (group, card) in enumerate(selected):
            for_group.setdefault(group, []).append((position, card))

        def ordered():
            for group in sorted(for_group, reverse=True):
                present = None
                if scope[1] and group != len(searches) - 1:
                    original = streams[group]
                    again, _, _ = window(
                        self.session,
                        searches[group],
                        0,
                        len(original),
                        [],
                        budget,
                        include_visible=True,
                    )
                    present = {key(c["url"]) for c in again}
                for position, card in for_group[group]:
                    if present is not None and key(card["url"]) not in present:
                        yield position, searches[group], None
                        continue
                    yield position, searches[group], card

        return ordered(), len(selected), more or len(merged) > end

    def _one(self, searches, filters, word, code, scope, page, count, raw, budget):
        _, detail, width = scope
        offset = (page - 1) * width
        previous = self.prefixes.get(scope) or []
        if len(searches) > 1:
            candidates, size, more = self._merged_window(
                searches, scope, offset, count, budget
            )
        else:
            cards, prefix, more = window(
                self.session, searches[0], offset, count, previous, budget
            )
            self.prefixes.put(scope, prefix)
            candidates = ((i, searches[0], card) for i, card in enumerate(cards))
            size = len(cards)
        jobs = []
        notes = []
        if page > 1 and not previous:
            notes.append("无同页宽历史快照，按当前列表定位，可能重叠或遗漏")
        for i, args, card in candidates:
            try:
                if card is None:
                    budget.stage = "search.revisit"
                    raise CaptureRejected("返回原行业分组时未找到原岗位 ID")
                check_fields(card, args["city"], filters, allow_missing=detail)
                if detail:
                    row = self._verified_row(scope, card, args, filters, budget)
                    if row is None:
                        notes.append(f"候选 {offset + i + 1} 未通过 OCR 核验，已排除")
                        continue
                else:
                    row = card.copy()
                    if re.search(r"[\ue000-\uf8ff]", row.get("salary") or ""):
                        row["salary"] = None
                        notes.append("列表薪资包含不可读字形，已留空")
            except (UnconfirmedFilter, CaptureRejected) as exc:
                logger.warning(
                    "operation_id=%s stage=%s candidate=%d rejected=%s reason=%s",
                    budget.operation_id,
                    budget.stage,
                    offset + i + 1,
                    type(exc).__name__,
                    exc,
                )
                notes.append(f"候选 {offset + i + 1} {exc}，已排除")
                continue
            jobs.append((i, flat_job(row, word, code, page + i // width, raw)))
        if size and not jobs:
            raise Halt(
                "本窗口无通过核验的岗位，不能判定为尾页。" + "；".join(notes[-2:])
            )
        return [job for _, job in sorted(jobs)], max(1, ceil(size / width)), more, notes

    def _verified_row(self, scope, card, args, filters, budget):
        k = (
            scope,
            card["url"],
            card.get("title"),
            card.get("company"),
            card.get("salary"),
        )
        row = self.rows.get(k) if scope is not None else None
        if row is None:
            budget.wait(self.next_detail - time.monotonic())
            self.next_detail = time.monotonic() + self.interval
            row, issues = self.session.detail(args, card, budget)
            if issues:
                return None
            check_fields(row, args["city"], filters)
            if scope is not None:
                self.rows.put(k, row)
        return row
