"""Async WebDAV source reader (compatible with OpenList, AList, and CD2 WebDAV)."""
from email.utils import parsedate_to_datetime
from pathlib import PurePosixPath
from urllib.parse import quote, unquote, urlsplit
import xml.etree.ElementTree as ET

import httpx

from .config import clean_relative
from .files import Entry, MAX_FOLDER_ITEMS, SKIP_DIRS

_DAV_NS = '{DAV:}'
_PROPFIND_BODY = (
    b'<?xml version="1.0" encoding="utf-8"?>'
    b'<d:propfind xmlns:d="DAV:">'
    b'<d:prop>'
    b'<d:resourcetype/>'
    b'<d:getcontentlength/>'
    b'<d:getlastmodified/>'
    b'<d:getetag/>'
    b'</d:prop>'
    b'</d:propfind>'
)


def validate_webdav_url(url: str) -> str:
    value = str(url or '').strip().rstrip('/')
    parsed = urlsplit(value)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.query or parsed.fragment:
        raise ValueError('WebDAV 地址须为完整的 http:// 或 https:// 地址，例如 http://openlist:5244/dav')
    parsed.port
    return value


def _normalize_remote_path(root: str, relative: str = '') -> str:
    base = str(PurePosixPath(root or '/'))
    if relative:
        clean_relative(relative)
        combined = str(PurePosixPath(base) / relative)
    else:
        combined = base
    return '/' + combined.lstrip('/')


def _parse_mtime_ns(raw: str | None) -> int:
    if not raw:
        return 0
    try:
        dt = parsedate_to_datetime(raw.strip())
        return int(dt.timestamp() * 1_000_000_000)
    except (TypeError, ValueError, OverflowError):
        return 0


def _decode_href_path(href: str) -> str:
    path = urlsplit(href).path if '://' in href else href
    return '/' + unquote(path).strip('/')


def parse_propfind(xml_bytes: bytes, request_url_path: str, relative: str, extensions: set[str] | dict[str, str]):
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise ValueError(f'WebDAV 响应解析失败：{exc}') from exc

    base_path = '/' + unquote(request_url_path).strip('/')
    folders, entries, examined = [], [], 0
    for response in root.findall(f'{_DAV_NS}response'):
        href_el = response.find(f'{_DAV_NS}href')
        if href_el is None or not href_el.text:
            continue
        item_path = _decode_href_path(href_el.text)
        if item_path == base_path:
            continue
        if base_path != '/' and not item_path.startswith(base_path + '/'):
            continue
        child_part = item_path[len(base_path):].lstrip('/') if base_path != '/' else item_path.lstrip('/')
        if not child_part or '/' in child_part:
            continue

        examined += 1
        if examined > MAX_FOLDER_ITEMS:
            raise ValueError('单个目录超过 100000 项，请拆分目录映射')
        if child_part.startswith('.') or child_part in SKIP_DIRS:
            continue

        prop = None
        for propstat in response.findall(f'{_DAV_NS}propstat'):
            status_el = propstat.find(f'{_DAV_NS}status')
            if status_el is not None and ' 200 ' in (status_el.text or ''):
                prop = propstat.find(f'{_DAV_NS}prop')
                break
        if prop is None:
            prop = response.find(f'{_DAV_NS}propstat/{_DAV_NS}prop')
        if prop is None:
            continue

        resourcetype = prop.find(f'{_DAV_NS}resourcetype')
        is_dir = resourcetype is not None and resourcetype.find(f'{_DAV_NS}collection') is not None
        rel_name = '/'.join(filter(None, (relative, child_part)))
        clean_relative(rel_name)

        if is_dir:
            folders.append(rel_name)
        elif PurePosixPath(child_part).suffix.casefold() in extensions:
            size_el = prop.find(f'{_DAV_NS}getcontentlength')
            mtime_el = prop.find(f'{_DAV_NS}getlastmodified')
            try:
                size = int((size_el.text or '0').strip()) if size_el is not None else 0
            except ValueError:
                size = 0
            modified = _parse_mtime_ns(mtime_el.text if mtime_el is not None else None)
            entries.append(Entry(rel_name, size, modified))

    return sorted(folders), sorted(entries, key=lambda e: e.relative), examined


def parse_single_propfind(xml_bytes: bytes, relative: str) -> Entry:
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise ValueError(f'WebDAV 响应解析失败：{exc}') from exc
    for response in root.findall(f'{_DAV_NS}response'):
        prop = response.find(f'{_DAV_NS}propstat/{_DAV_NS}prop')
        if prop is None:
            continue
        resourcetype = prop.find(f'{_DAV_NS}resourcetype')
        if resourcetype is not None and resourcetype.find(f'{_DAV_NS}collection') is not None:
            raise ValueError('源文件不是普通文件')
        size_el = prop.find(f'{_DAV_NS}getcontentlength')
        mtime_el = prop.find(f'{_DAV_NS}getlastmodified')
        try:
            size = int((size_el.text or '0').strip()) if size_el is not None else 0
        except ValueError:
            size = 0
        modified = _parse_mtime_ns(mtime_el.text if mtime_el is not None else None)
        return Entry(clean_relative(relative), size, modified)
    raise ValueError(f'WebDAV 文件不存在：{relative}')


class WebDAVSource:
    def __init__(self, base_url: str, username: str = '', password: str = '', *, timeout: float = 30.0):
        self.base_url = validate_webdav_url(base_url)
        self._base_path = urlsplit(self.base_url).path.rstrip('/')
        self._auth = (username, password) if username or password else None
        self._timeout = timeout
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self):
        self._client = httpx.AsyncClient(
            auth=self._auth,
            timeout=self._timeout,
            follow_redirects=True,
        )
        return self

    async def __aexit__(self, *args):
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _build_url(self, root_path: str, relative: str = '', *, is_dir: bool = False) -> tuple[str, str]:
        remote = _normalize_remote_path(root_path, relative)
        encoded = quote(remote, safe='/')
        url_path = self._base_path + (encoded if encoded != '/' else '/')
        if is_dir and not url_path.endswith('/'):
            url_path += '/'
        parsed = urlsplit(self.base_url)
        full_url = f'{parsed.scheme}://{parsed.netloc}{url_path}'
        return full_url, url_path

    async def list_folder(self, root_path: str, relative: str, extensions):
        url, url_path = self._build_url(root_path, relative, is_dir=True)
        response = await self._client.request(
            'PROPFIND',
            url,
            headers={'Depth': '1', 'Content-Type': 'application/xml; charset=utf-8'},
            content=_PROPFIND_BODY,
        )
        if response.status_code in (401, 403):
            raise ValueError('WebDAV 认证失败，请检查用户名和密码')
        if response.status_code == 404:
            raise ValueError(f'WebDAV 目录不存在：{_normalize_remote_path(root_path, relative)}')
        if response.status_code not in (200, 207):
            raise ValueError(f'WebDAV 目录读取失败（HTTP {response.status_code}）')
        return parse_propfind(response.content, url_path, relative, extensions)

    async def stat_file(self, root_path: str, relative: str) -> Entry:
        url, _ = self._build_url(root_path, relative, is_dir=False)
        response = await self._client.request(
            'PROPFIND',
            url,
            headers={'Depth': '0', 'Content-Type': 'application/xml; charset=utf-8'},
            content=_PROPFIND_BODY,
        )
        if response.status_code in (401, 403):
            raise ValueError('WebDAV 认证失败，请检查用户名和密码')
        if response.status_code == 404:
            raise ValueError(f'WebDAV 文件不存在：{relative}')
        if response.status_code not in (200, 207):
            raise ValueError(f'WebDAV 文件检查失败（HTTP {response.status_code}）')
        return parse_single_propfind(response.content, relative)

    async def read_metadata(self, root_path: str, relative: str, maximum: int) -> bytes:
        url, _ = self._build_url(root_path, relative, is_dir=False)
        chunks = []
        total = 0
        async with self._client.stream('GET', url) as response:
            if response.status_code in (401, 403):
                raise ValueError('WebDAV 认证失败，请检查用户名和密码')
            if response.status_code == 404:
                raise ValueError(f'WebDAV 配套文件不存在：{relative}')
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                total += len(chunk)
                if total > maximum:
                    raise ValueError('元数据文件超出大小限制')
                chunks.append(chunk)
        return b''.join(chunks)
