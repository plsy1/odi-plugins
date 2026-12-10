"""SDK1 batch-magnet plugin: collect works, filter best torrents, resolve magnets."""
from __future__ import annotations

import asyncio
import hashlib
from uuid import uuid4

from fastapi import status
from pydantic import BaseModel, ConfigDict, Field
from kanojo_sdk import ActorWork, BasePlugin, ValidationError, WorkRef

from .matcher import FilterRules, is_solo_work, select_best_torrent, title_excluded

PAGE_SIZE = 30
LIBRARY_BATCH_SIZE = 200


class CollectInput(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    target: str = Field(min_length=1, max_length=200)
    solo_only: bool = True
    skip_in_library: bool = True
    max_pages: int = Field(default=10, ge=1, le=100)


class CollectWorksInput(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    work_ids: list[str] = Field(min_length=1, max_length=500)
    skip_in_library: bool = True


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
            cleaned = value.model_copy(update={'target': target})
            digest = hashlib.sha256(f'{target}:{cleaned.solo_only}:{cleaned.skip_in_library}:{cleaned.max_pages}'.encode()).hexdigest()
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
            digest = hashlib.sha256(f"{','.join(ids)}:{cleaned.skip_in_library}".encode()).hexdigest()
            return await ctx.tasks.submit('collect_works', cleaned.model_dump(), dedupe_key='collect_works:' + digest)

        @ctx.router.get('/results')
        async def list_results(cursor: str | None = None):
            current = await ctx.store.get('state', 'run')
            if not current:
                return dict(items=[], next_cursor=None, has_more=False)
            page = await ctx.store.scan('run:' + current['id'], cursor=cursor, limit=PAGE_SIZE)
            return dict(
                items=[dict(entry.value, id=entry.key) for entry in page.items],
                next_cursor=page.next_cursor,
                has_more=page.has_more,
            )

        @ctx.router.post('/export')
        async def export_magnets():
            current = await ctx.store.get('state', 'run')
            if not current:
                return dict(copy_text='', count=0, message='当前没有可复制的结果')
            magnets: list[str] = []
            cursor = None
            while True:
                page = await ctx.store.scan('run:' + current['id'], cursor=cursor, limit=200)
                for entry in page.items:
                    magnet = (entry.value.get('magnet') or '').strip()
                    if magnet:
                        magnets.append(magnet)
                if not page.has_more:
                    break
                cursor = page.next_cursor
            if not magnets:
                return dict(copy_text='', count=0, message='当前结果中没有可用磁力链接')
            return dict(
                copy_text='\n'.join(magnets),
                count=len(magnets),
                message=f'已复制 {len(magnets)} 条磁力链接，可直接粘贴到网盘离线链接任务',
            )

        @ctx.router.post('/clear')
        async def clear_results():
            current = await ctx.store.get('state', 'run')
            if current:
                await self._clear_namespace('run:' + current['id'])
                await ctx.store.delete('state', 'run')
            return dict(message='已清空筛选结果')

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
        async with self._lock:
            snapshot = await self.ctx.settings.get()
            rules = FilterRules.from_settings(snapshot.values)
            delay_sec = max(0, int(snapshot.values.get('request_delay_ms') or 0)) / 1000.0

            await task.progress(0.02, f'正在拉取 {req.target} 的条目列表…')
            seen_ids: set[str] = set()
            works = []
            for page in range(1, req.max_pages + 1):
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
                    min(0.15, 0.02 + 0.13 * page / req.max_pages),
                    f'已拉取第 {page} 页，累计 {len(works)} 条',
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
                label=req.target,
                total_works=len(works),
                filtered=filtered,
                rules=rules,
                delay_sec=delay_sec,
                skip_in_library=req.skip_in_library,
                skipped_non_solo=skipped_non_solo,
                skipped_excluded=skipped_excluded,
            )

    async def collect_works(self, task, payload):
        req = CollectWorksInput.model_validate(payload)
        async with self._lock:
            snapshot = await self.ctx.settings.get()
            rules = FilterRules.from_settings(snapshot.values)
            delay_sec = max(0, int(snapshot.values.get('request_delay_ms') or 0)) / 1000.0
            works = [ActorWork(work_id=wid) for wid in req.work_ids]
            return await self._search_and_store(
                task,
                label=f'手动/多选 ({len(works)} 条)',
                total_works=len(works),
                filtered=works,
                rules=rules,
                delay_sec=delay_sec,
                skip_in_library=req.skip_in_library,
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
        skipped_non_solo: int,
        skipped_excluded: int,
    ):
        in_library_ids: set[str] = set()
        if skip_in_library and filtered:
            await task.progress(0.18, f'正在核对媒体库已有条目（共 {len(filtered)} 条）…')
            for idx in range(0, len(filtered), LIBRARY_BATCH_SIZE):
                task.check_cancelled()
                chunk = filtered[idx:idx + LIBRARY_BATCH_SIZE]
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

        targets = [w for w in filtered if w.work_id.upper() not in in_library_ids]
        skipped_library = len(filtered) - len(targets)

        run_id = uuid4().hex
        namespace = 'run:' + run_id
        matched_count = 0
        unmatched_count = 0
        failed_resolve_count = 0

        total = len(targets)
        for index, work in enumerate(targets, start=1):
            task.check_cancelled()
            wid = work.work_id.upper()
            pct = 0.20 + (0.78 * index / max(1, total))
            await task.progress(
                pct,
                f'正在检索 {wid}（{index}/{total}，已匹配 {matched_count}）',
            )
            try:
                search_page = await self.ctx.search.search(wid)
                candidates = list(search_page.items) if hasattr(search_page, 'items') else list(search_page or [])
            except Exception as exc:
                self.ctx.log.warning('检索失败', work_id=wid, error=str(exc))
                candidates = []

            best, res_label = select_best_torrent(candidates, rules)
            if best is None:
                unmatched_count += 1
            else:
                raw_url = (best.download_url or '').strip()
                magnet = raw_url if raw_url.startswith('magnet:?') else ''
                if not magnet and raw_url:
                    try:
                        magnet = await self.ctx.search.resolve_magnet(raw_url)
                    except Exception as exc:
                        self.ctx.log.warning('磁力解析失败', work_id=wid, error=str(exc))
                        magnet = ''

                if magnet:
                    matched_count += 1
                    key = f'{index:05d}:{wid}'
                    await self.ctx.store.put(namespace, key, {
                        'work_id': wid,
                        'release_date': work.release_date or '',
                        'resolution': res_label,
                        'size': int(best.size or 0),
                        'seeders': int(best.seeders or 0),
                        'torrent_title': best.title,
                        'indexer': best.indexer or '',
                        'magnet': magnet,
                        'status': '已匹配',
                    })
                else:
                    failed_resolve_count += 1

            if delay_sec > 0 and index < total:
                await asyncio.sleep(delay_sec)

        previous = await self.ctx.store.get('state', 'run')
        await self.ctx.store.put('state', 'run', {
            'id': run_id,
            'target': label,
            'matched': matched_count,
            'total_checked': total,
        })
        if previous and previous.get('id') and previous['id'] != run_id:
            await self._clear_namespace('run:' + previous['id'])

        summary = (
            f'完成 {label}：共 {total_works} 条，'
            f'过滤非独立 {skipped_non_solo}、排除词 {skipped_excluded}、已在库 {skipped_library}，'
            f'检索 {total} 条，匹配 {matched_count} 条'
        )
        if unmatched_count:
            summary += f'，无符合规则 {unmatched_count} 条'
        if failed_resolve_count:
            summary += f'，解析失败 {failed_resolve_count} 条'

        await task.progress(1.0, summary)
        return {
            'target': label,
            'total': total_works,
            'checked': total,
            'matched': matched_count,
            'skipped_non_solo': skipped_non_solo,
            'skipped_excluded': skipped_excluded,
            'skipped_library': skipped_library,
            'unmatched': unmatched_count,
            'failed_resolve': failed_resolve_count,
            'message': summary,
        }
