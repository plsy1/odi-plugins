"""SDK1 batch-magnet plugin: collect works, filter best torrents, resolve magnets."""
from __future__ import annotations

import asyncio
import hashlib

from fastapi import status
from pydantic import BaseModel, ConfigDict, Field
from kanojo_sdk import ActorWork, BasePlugin, ValidationError, WorkRef

from .matcher import FilterRules, is_solo_work, select_best_torrent, title_excluded

PAGE_SIZE = 30
LIBRARY_BATCH_SIZE = 200
RESULTS_NS = 'results'


class CollectInput(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    target: str = Field(min_length=1, max_length=200)
    solo_only: bool = True
    skip_in_library: bool = True
    skip_matched: bool = True
    start_page: int = Field(default=1, ge=1, le=200)
    end_page: int = Field(default=5, ge=1, le=200)


class CollectWorksInput(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    work_ids: list[str] = Field(min_length=1, max_length=500)
    skip_in_library: bool = True
    skip_matched: bool = True


class RetryRowInput(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    id: str = Field(min_length=1, max_length=128)


class Plugin(BasePlugin):
    async def setup(self, ctx):
        self._lock = asyncio.Lock()
        ctx.tasks.register('collect', self.collect, input_schema=CollectInput, timeout=7200)
        ctx.tasks.register('collect_works', self.collect_works, input_schema=CollectWorksInput, timeout=7200)

        @ctx.router.post('/collect', status_code=status.HTTP_202_ACCEPTED)
        async def start_collect(value: CollectInput):
            target = value.target.strip()
            if not target:
                raise ValidationError('目标名称不能为空')
            if value.start_page > value.end_page:
                raise ValidationError('起始页不能大于结束页')
            cleaned = value.model_copy(update={'target': target})
            digest = hashlib.sha256(
                f'{target}:{cleaned.solo_only}:{cleaned.skip_in_library}:{cleaned.skip_matched}:{cleaned.start_page}:{cleaned.end_page}'.encode()
            ).hexdigest()
            return await ctx.tasks.submit('collect', cleaned.model_dump(), dedupe_key='collect:' + digest)

        @ctx.router.post('/collect_works', status_code=status.HTTP_202_ACCEPTED)
        async def start_collect_works(value: CollectWorksInput):
            seen: set[str] = set()
            ids: list[str] = []
            for raw in value.work_ids:
                for part in str(raw).replace('，', ',').split(','):
                    wid = part.strip().upper()
                    if wid and wid not in seen:
                        seen.add(wid)
                        ids.append(wid)
            if not ids:
                raise ValidationError('编号列表不能为空')
            cleaned = value.model_copy(update={'work_ids': ids})
            digest = hashlib.sha256(
                f"{','.join(ids)}:{cleaned.skip_in_library}:{cleaned.skip_matched}".encode()
            ).hexdigest()
            return await ctx.tasks.submit('collect_works', cleaned.model_dump(), dedupe_key='collect_works:' + digest)

        @ctx.router.post('/retry', status_code=status.HTTP_202_ACCEPTED)
        async def retry_one(value: RetryRowInput):
            wid = value.id.strip().upper()
            if not wid:
                raise ValidationError('编号不能为空')
            payload = CollectWorksInput(work_ids=[wid], skip_in_library=False, skip_matched=False)
            return await ctx.tasks.submit('collect_works', payload.model_dump(), dedupe_key='retry:' + wid)

        @ctx.router.post('/retry_failed', status_code=status.HTTP_202_ACCEPTED)
        async def retry_failed():
            failed_ids: list[str] = []
            cursor = None
            while True:
                page = await ctx.store.scan(RESULTS_NS, cursor=cursor, limit=200)
                for entry in page.items:
                    if not (entry.value.get('magnet') or '').strip():
                        wid = (entry.value.get('work_id') or entry.key).strip().upper()
                        if wid:
                            failed_ids.append(wid)
                if not page.has_more:
                    break
                cursor = page.next_cursor
            if not failed_ids:
                raise ValidationError('当前没有未匹配或失败的条目')
            payload = CollectWorksInput(work_ids=failed_ids[:500], skip_in_library=False, skip_matched=False)
            digest = hashlib.sha256(','.join(payload.work_ids).encode()).hexdigest()
            return await ctx.tasks.submit('collect_works', payload.model_dump(), dedupe_key='retry_failed:' + digest)

        @ctx.router.post('/filter/{mode}')
        async def set_filter(mode: str):
            if mode not in ('all', 'matched', 'failed'):
                raise ValidationError('无效的筛选类型')
            await ctx.store.put('state', 'view_filter', {'mode': mode})
            total, matched, failed = await self._count_results()
            labels = {
                'all': f'当前视图：全部（共 {total} 条，已匹配 {matched}，未匹配/失败 {failed}）',
                'matched': f'当前视图：仅已匹配（{matched} 条 / 共 {total} 条）',
                'failed': f'当前视图：仅未匹配/失败（{failed} 条 / 共 {total} 条）',
            }
            return dict(mode=mode, total=total, matched=matched, failed=failed, message=labels[mode])

        @ctx.router.get('/results')
        async def list_results(cursor: str | None = None):
            state = await ctx.store.get('state', 'view_filter') or {}
            mode = state.get('mode', 'all')
            if mode == 'all':
                page = await ctx.store.scan(RESULTS_NS, cursor=cursor, limit=PAGE_SIZE)
                return dict(
                    items=[dict(entry.value, id=entry.key) for entry in page.items],
                    next_cursor=page.next_cursor,
                    has_more=page.has_more,
                )
            matched_items: list[dict] = []
            scan_cursor = None
            while True:
                page = await ctx.store.scan(RESULTS_NS, cursor=scan_cursor, limit=200)
                for entry in page.items:
                    has_magnet = bool((entry.value.get('magnet') or '').strip())
                    if (mode == 'matched' and has_magnet) or (mode == 'failed' and not has_magnet):
                        matched_items.append(dict(entry.value, id=entry.key))
                if not page.has_more:
                    break
                scan_cursor = page.next_cursor
            offset = int(cursor) if (cursor and cursor.isdigit()) else 0
            chunk = matched_items[offset:offset + PAGE_SIZE]
            next_offset = offset + PAGE_SIZE
            has_more = next_offset < len(matched_items)
            return dict(
                items=chunk,
                next_cursor=str(next_offset) if has_more else None,
                has_more=has_more,
            )

        @ctx.router.post('/export')
        async def export_magnets():
            magnets: list[str] = []
            failed_count = 0
            cursor = None
            while True:
                page = await ctx.store.scan(RESULTS_NS, cursor=cursor, limit=200)
                for entry in page.items:
                    magnet = (entry.value.get('magnet') or '').strip()
                    if magnet:
                        magnets.append(magnet)
                    else:
                        failed_count += 1
                if not page.has_more:
                    break
                cursor = page.next_cursor
            if not magnets:
                return dict(copy_text='', count=0, message='当前结果中没有可用磁力链接')
            extra = f'（另有 {failed_count} 条未匹配/失败）' if failed_count else ''
            return dict(
                copy_text='\n'.join(magnets),
                count=len(magnets),
                message=f'已复制 {len(magnets)} 条磁力链接{extra}，可直接粘贴到网盘离线链接任务',
            )

        @ctx.router.post('/clear')
        async def clear_results():
            await self._clear_namespace(RESULTS_NS)
            legacy = await ctx.store.get('state', 'run')
            if legacy and legacy.get('id'):
                await self._clear_namespace('run:' + legacy['id'])
                await ctx.store.delete('state', 'run')
            return dict(message='已清空筛选结果')

    async def _count_results(self) -> tuple[int, int, int]:
        total = matched = failed = 0
        cursor = None
        while True:
            page = await self.ctx.store.scan(RESULTS_NS, cursor=cursor, limit=200)
            for entry in page.items:
                total += 1
                if (entry.value.get('magnet') or '').strip():
                    matched += 1
                else:
                    failed += 1
            if not page.has_more:
                return total, matched, failed
            cursor = page.next_cursor

    async def _clear_namespace(self, namespace: str) -> None:
        cursor = None
        while True:
            page = await self.ctx.store.scan(namespace, cursor=cursor, limit=200)
            for entry in page.items:
                await self.ctx.store.delete(namespace, entry.key)
            if not page.has_more:
                break
            cursor = page.next_cursor

    async def collect(self, task, payload):
        req = CollectInput.model_validate(payload)
        if req.start_page > req.end_page:
            raise ValidationError('起始页不能大于结束页')
        async with self._lock:
            snapshot = await self.ctx.settings.get()
            rules = FilterRules.from_settings(snapshot.values)
            delay_sec = max(0, int(snapshot.values.get('request_delay_ms') or 0)) / 1000.0

            total_pages = req.end_page - req.start_page + 1
            await task.progress(0.02, f'正在拉取 {req.target} 第 {req.start_page}~{req.end_page} 页…')
            seen_ids: set[str] = set()
            works: list[ActorWork] = []
            for offset, page in enumerate(range(req.start_page, req.end_page + 1), start=1):
                task.check_cancelled()
                batch = await self.ctx.metadata.actor_works(req.target, page=page)
                if not batch:
                    break
                added_in_page = 0
                for work in batch:
                    wid = (work.work_id or '').strip().upper()
                    if not wid or wid in seen_ids:
                        continue
                    seen_ids.add(wid)
                    works.append(work)
                    added_in_page += 1
                await task.progress(
                    min(0.15, 0.02 + 0.13 * offset / total_pages),
                    f'已拉取第 {page} 页（{offset}/{total_pages}），累计 {len(works)} 条',
                )
                if added_in_page == 0:
                    break

            filtered = []
            skipped_non_solo = 0
            skipped_excluded = 0
            for work in works:
                if req.solo_only and not is_solo_work(work.actors):
                    skipped_non_solo += 1
                    continue
                if title_excluded(work.title, rules):
                    skipped_excluded += 1
                    continue
                filtered.append(work)

            return await self._search_and_store(
                task,
                label=f'{req.target} (第 {req.start_page}~{req.end_page} 页)',
                total_works=len(works),
                filtered=filtered,
                rules=rules,
                delay_sec=delay_sec,
                skip_in_library=req.skip_in_library,
                skip_matched=req.skip_matched,
                skipped_non_solo=skipped_non_solo,
                skipped_excluded=skipped_excluded,
            )

    async def collect_works(self, task, payload):
        req = CollectWorksInput.model_validate(payload)
        async with self._lock:
            snapshot = await self.ctx.settings.get()
            rules = FilterRules.from_settings(snapshot.values)
            delay_sec = max(0, int(snapshot.values.get('request_delay_ms') or 0)) / 1000.0
            works: list[ActorWork] = []
            for wid in req.work_ids:
                existing = await self.ctx.store.get(RESULTS_NS, wid.upper())
                release_date = existing.get('release_date', '') if existing else ''
                works.append(ActorWork(work_id=wid.upper(), release_date=release_date))
            return await self._search_and_store(
                task,
                label=f'指定编号 ({len(works)} 条)',
                total_works=len(works),
                filtered=works,
                rules=rules,
                delay_sec=delay_sec,
                skip_in_library=req.skip_in_library,
                skip_matched=req.skip_matched,
                skipped_non_solo=0,
                skipped_excluded=0,
            )

    async def _search_and_store(
        self,
        task,
        *,
        label: str,
        total_works: int,
        filtered: list[ActorWork],
        rules: FilterRules,
        delay_sec: float,
        skip_in_library: bool,
        skip_matched: bool,
        skipped_non_solo: int,
        skipped_excluded: int,
    ):
        skipped_existing = 0
        pending: list[ActorWork] = []
        if skip_matched:
            for work in filtered:
                wid = work.work_id.upper()
                existing = await self.ctx.store.get(RESULTS_NS, wid)
                if existing and (existing.get('magnet') or '').strip():
                    skipped_existing += 1
                    continue
                pending.append(work)
        else:
            pending = list(filtered)

        in_library_ids: set[str] = set()
        if skip_in_library and pending:
            await task.progress(0.18, f'正在核对媒体库已有条目（共 {len(pending)} 条）…')
            for idx in range(0, len(pending), LIBRARY_BATCH_SIZE):
                task.check_cancelled()
                chunk = pending[idx:idx + LIBRARY_BATCH_SIZE]
                refs = [
                    WorkRef(
                        media_type='fc2' if w.work_id.upper().startswith('FC2') else 'jav',
                        work_id=w.work_id.upper(),
                    )
                    for w in chunk
                ]
                try:
                    matches = await self.ctx.library.lookup(refs)
                    for m in matches:
                        if m.exists:
                            in_library_ids.add(m.work_ref.work_id.upper())
                except Exception as exc:
                    self.ctx.log.warning('媒体库核对失败，将继续检索', error=str(exc))
                    break

        targets = [w for w in pending if w.work_id.upper() not in in_library_ids]
        skipped_library = len(pending) - len(targets)

        matched_count = 0
        unmatched_count = 0
        failed_resolve_count = 0
        failed_search_count = 0

        total = len(targets)
        for index, work in enumerate(targets, start=1):
            task.check_cancelled()
            wid = work.work_id.upper()
            pct = 0.20 + (0.78 * index / max(1, total))
            await task.progress(
                pct,
                f'正在检索 {wid}（{index}/{total}，已匹配 {matched_count}，未匹配/失败 {unmatched_count + failed_resolve_count + failed_search_count}）',
            )
            search_error = ''
            try:
                search_page = await self.ctx.search.search(wid)
                candidates = list(search_page.items) if hasattr(search_page, 'items') else list(search_page or [])
            except Exception as exc:
                self.ctx.log.warning('检索失败', work_id=wid, error=str(exc))
                candidates = []
                search_error = str(exc) or '索引器请求失败'

            if search_error:
                failed_search_count += 1
                await self.ctx.store.put(RESULTS_NS, wid, {
                    'work_id': wid,
                    'release_date': work.release_date or '',
                    'resolution': '-',
                    'size': 0,
                    'seeders': 0,
                    'torrent_title': '',
                    'indexer': '',
                    'magnet': '',
                    'status': '检索失败',
                    'reason': search_error[:200],
                })
            else:
                best, res_label = select_best_torrent(candidates, rules)
                if best is None:
                    unmatched_count += 1
                    reason = (
                        '索引器无检索结果'
                        if not candidates
                        else f'检索到 {len(candidates)} 条，均未通过当前规则（画质/关键词/体积/做种）'
                    )
                    await self.ctx.store.put(RESULTS_NS, wid, {
                        'work_id': wid,
                        'release_date': work.release_date or '',
                        'resolution': '-',
                        'size': 0,
                        'seeders': 0,
                        'torrent_title': '',
                        'indexer': '',
                        'magnet': '',
                        'status': '无符合规则',
                        'reason': reason,
                    })
                else:
                    raw_url = (best.download_url or '').strip()
                    magnet = raw_url if raw_url.startswith('magnet:?') else ''
                    resolve_error = ''
                    if not magnet and raw_url:
                        try:
                            magnet = await self.ctx.search.resolve_magnet(raw_url)
                        except Exception as exc:
                            self.ctx.log.warning('磁力解析失败', work_id=wid, error=str(exc))
                            resolve_error = str(exc) or '无法解析种子链接'
                            magnet = ''

                    if magnet:
                        matched_count += 1
                        await self.ctx.store.put(RESULTS_NS, wid, {
                            'work_id': wid,
                            'release_date': work.release_date or '',
                            'resolution': res_label,
                            'size': int(best.size or 0),
                            'seeders': int(best.seeders or 0),
                            'torrent_title': best.title,
                            'indexer': best.indexer or '',
                            'magnet': magnet,
                            'status': '已匹配',
                            'reason': '',
                        })
                    else:
                        failed_resolve_count += 1
                        await self.ctx.store.put(RESULTS_NS, wid, {
                            'work_id': wid,
                            'release_date': work.release_date or '',
                            'resolution': res_label,
                            'size': int(best.size or 0),
                            'seeders': int(best.seeders or 0),
                            'torrent_title': best.title,
                            'indexer': best.indexer or '',
                            'magnet': '',
                            'status': '解析失败',
                            'reason': (resolve_error or '返回磁力链接为空')[:200],
                        })

            if delay_sec > 0 and index < total:
                await asyncio.sleep(delay_sec)

        summary = (
            f'完成 {label}：共 {total_works} 条，'
            f'过滤非独立 {skipped_non_solo}、排除词 {skipped_excluded}、已匹配跳过 {skipped_existing}、已在库 {skipped_library}，'
            f'检索 {total} 条，匹配 {matched_count} 条'
        )
        if unmatched_count:
            summary += f'，无符合规则 {unmatched_count} 条'
        if failed_resolve_count:
            summary += f'，解析失败 {failed_resolve_count} 条'
        if failed_search_count:
            summary += f'，检索失败 {failed_search_count} 条'

        await task.progress(1.0, summary)
        return {
            'target': label,
            'total': total_works,
            'checked': total,
            'matched': matched_count,
            'skipped_non_solo': skipped_non_solo,
            'skipped_excluded': skipped_excluded,
            'skipped_existing': skipped_existing,
            'skipped_library': skipped_library,
            'unmatched': unmatched_count,
            'failed_resolve': failed_resolve_count,
            'failed_search': failed_search_count,
            'message': summary,
        }
