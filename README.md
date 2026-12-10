# odi-plugins

[opendata-insight](https://github.com/plsy1/opendata-insight) 的官方插件仓库。

## 使用

在应用的 **设置 → 插件** 中，把插件仓库地址填为：

```
plsy1/odi-plugins
```

保存并刷新后即可在列表中安装插件。

## 插件列表

| 插件 | 说明 |
|---|---|
| [cloud-strm](cloud-strm/) | 本地挂载 / WebDAV 目录生成 STRM，支持路径映射、配套文件与 Emby 刷新（需宿主 >=1.2.2） |
| [junk-cleaner](junk-cleaner/) | SDK1 后台扫描、分页确认与清理，独立关键词（需宿主 >=1.2.1） |
| [batch-magnet](batch-magnet/) | 按目标分页筛选独立条目最佳资源并解析磁力，支持批量推送与一键复制（需宿主 >=1.2.5） |

垃圾文件清理 2.0.0 使用 SDK1，需要宿主 1.2.1 或更新版本。路径和关键词在插件的「清理设置」中独立保存，与 qBittorrent 的下载过滤互不影响。扫描与删除都有后台进度和取消功能，候选文件按页展示，勾选确认后才会删除。详情见 [垃圾文件清理](junk-cleaner/README.md)。

SDK1 的固定版本安装包和索引条目由 `tools/package_sdk.py` 生成，发布到 Release 后再加入 `index.v2.json`。

## 目录结构

```
odi-plugins/
├── index.v2.json     # SDK1 插件索引（应用读取这个文件）
├── tools/            # 打包与索引生成工具
└── <插件id>/
    ├── plugin.json   # SDK1 插件清单（api_version: 1）
    └── main.py       # 插件入口
```

插件开发规范见主仓库的 [PLUGINS.md](https://github.com/plsy1/opendata-insight/blob/main/PLUGINS.md)。

SDK1 插件用固定版本 ZIP、SHA-256 和 `index.v2.json` 发行。发布步骤和本地安装说明见 [云盘 STRM](cloud-strm/README.md)。
