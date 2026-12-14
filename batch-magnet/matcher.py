"""Pure filtering and ranking helpers for batch-magnet."""
from __future__ import annotations

import re
from dataclasses import dataclass

MB = 1024 * 1024

RESOLUTION_PATTERNS: dict[str, re.Pattern[str]] = {
    '4K': re.compile(r'(?<![0-9a-z])(4k|2160p|uhd)(?![0-9a-z])', re.IGNORECASE),
    '1080P': re.compile(r'(?<![0-9a-z])(1080p|fhd)(?![0-9a-z])', re.IGNORECASE),
    '720P': re.compile(r'(?<![0-9a-z])(720p|hd)(?![0-9a-z])', re.IGNORECASE),
}


def normalize_list(values) -> list[str]:
    if not values:
        return []
    out: list[str] = []
    for raw in values:
        for part in str(raw).replace('，', ',').split(','):
            item = part.strip()
            if item and item not in out:
                out.append(item)
    return out


@dataclass(frozen=True)
class FilterRules:
    resolutions: tuple[str, ...]
    required_keywords: tuple[str, ...]
    any_keywords: tuple[str, ...]
    excluded_keywords: tuple[str, ...]
    min_size_bytes: int
    max_size_bytes: int
    min_seeders: int

    @classmethod
    def from_settings(cls, values: dict) -> 'FilterRules':
        resolutions = tuple(item.upper() for item in normalize_list(values.get('resolutions')))
        required = tuple(item.casefold() for item in normalize_list(values.get('required_keywords')))
        any_kw = tuple(item.casefold() for item in normalize_list(values.get('any_keywords')))
        excluded = tuple(item.casefold() for item in normalize_list(values.get('excluded_keywords')))
        min_mb = max(0, int(values.get('min_size_mb') or 0))
        max_mb = max(0, int(values.get('max_size_mb') or 0))
        min_seeders = max(0, int(values.get('min_seeders') or 0))
        return cls(
            resolutions=resolutions,
            required_keywords=required,
            any_keywords=any_kw,
            excluded_keywords=excluded,
            min_size_bytes=min_mb * MB,
            max_size_bytes=max_mb * MB,
            min_seeders=min_seeders,
        )


def is_solo_work(actors: list[str]) -> bool:
    cleaned = {a.strip() for a in (actors or []) if a and a.strip()}
    return len(cleaned) == 1


def title_excluded(title: str, rules: FilterRules) -> bool:
    if not title or not rules.excluded_keywords:
        return False
    lowered = title.casefold()
    return any(kw in lowered for kw in rules.excluded_keywords)


def detect_resolution(title: str) -> str:
    for label, pattern in RESOLUTION_PATTERNS.items():
        if pattern.search(title or ''):
            return label
    return ''


def match_resolution_rank(title: str, rules: FilterRules) -> tuple[int, str] | None:
    """Return (rank, label) where higher rank is better, or None if rejected."""
    detected = detect_resolution(title)
    if not rules.resolutions:
        return (0, detected or '-')
    lowered = (title or '').casefold()
    total = len(rules.resolutions)
    for idx, wanted in enumerate(rules.resolutions):
        pattern = RESOLUTION_PATTERNS.get(wanted)
        if pattern is not None:
            matched = bool(pattern.search(title or ''))
        else:
            matched = wanted.casefold() in lowered
        if matched:
            return (total - idx, wanted)
    return None


def select_best_torrent(candidates, rules: FilterRules):
    """Pick the best SearchResult matching rules, returning (candidate, resolution) or (None, '')."""
    best = None
    best_res = ''
    best_key = None

    for item in candidates or []:
        url = (getattr(item, 'download_url', None) or '').strip()
        if not url:
            continue
        title = getattr(item, 'title', '') or ''
        lowered = title.casefold()

        if rules.excluded_keywords and any(kw in lowered for kw in rules.excluded_keywords):
            continue
        if rules.required_keywords and not all(kw in lowered for kw in rules.required_keywords):
            continue
        if rules.any_keywords and not any(kw in lowered for kw in rules.any_keywords):
            continue

        size = int(getattr(item, 'size', 0) or 0)
        if rules.min_size_bytes and size < rules.min_size_bytes:
            continue
        if rules.max_size_bytes and size > rules.max_size_bytes:
            continue

        seeders = int(getattr(item, 'seeders', 0) or 0)
        if rules.min_seeders and seeders < rules.min_seeders:
            continue

        res_match = match_resolution_rank(title, rules)
        if res_match is None:
            continue
        rank, res_label = res_match

        score = (rank, seeders, size)
        if best_key is None or score > best_key:
            best = item
            best_res = res_label
            best_key = score

    return best, best_res


def diagnose_rejections(candidates, rules: FilterRules) -> str:
    """Explain why candidates failed the current FilterRules."""
    items = list(candidates or [])
    if not items:
        return '索引器无检索结果'
    counts: dict[str, int] = {}

    def bump(reason: str) -> None:
        counts[reason] = counts.get(reason, 0) + 1

    for item in items:
        url = (getattr(item, 'download_url', None) or '').strip()
        if not url:
            bump('无下载链接')
            continue
        title = getattr(item, 'title', '') or ''
        lowered = title.casefold()
        if rules.excluded_keywords and any(kw in lowered for kw in rules.excluded_keywords):
            bump('含排除词')
            continue
        if rules.required_keywords and not all(kw in lowered for kw in rules.required_keywords):
            bump('缺必含词')
            continue
        if rules.any_keywords and not any(kw in lowered for kw in rules.any_keywords):
            bump('缺任一词')
            continue
        size = int(getattr(item, 'size', 0) or 0)
        if rules.min_size_bytes and size < rules.min_size_bytes:
            bump('体积过小')
            continue
        if rules.max_size_bytes and size > rules.max_size_bytes:
            bump('体积过大')
            continue
        seeders = int(getattr(item, 'seeders', 0) or 0)
        if rules.min_seeders and seeders < rules.min_seeders:
            bump('做种不足')
            continue
        if match_resolution_rank(title, rules) is None:
            bump('画质不符')
            continue
        bump('其他原因')

    detail = '、'.join(f'{k} {v}' for k, v in counts.items())
    return f'共 {len(items)} 条未通过：{detail}'
