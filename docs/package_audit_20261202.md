# mapgis2shp 当前源码审计与测试（2026-12-02）

## 结论

当前源码的功能回归、静态检查、隔离构建、发行内容边界和 wheel 安装均通过。**但发布门禁尚未完全通过**：当前 Twine/packaging 校验链拒绝 Hatchling 生成的 Metadata-Version 2.5，且 33 个可选原生/外部集成测试仍为跳过。不能把本报告解读为所有 MapGIS 原生验收或发布准备均已完成。

## 验证结果

| 项目 | 结果 | 说明 |
|---|---|---|
| 全量 pytest | **587 passed, 33 skipped** | 当前 `src`；719 条警告，主要为已知的 PyProj/GDAL/Writer 警告 |
| Ruff | 通过 | 全项目 |
| pip check | 通过 | No broken requirements found |
| 隔离构建 | 通过 | `python -m build` 自动建立 Hatchling 环境；wheel + sdist 成功 |
| 发行内容检查 | 通过 | wheel 321 项；sdist 410 项；无禁止的原始 NGAC/native 内容、缓存或实验目录 |
| wheel 隔离安装 | 通过 | 新 venv 安装当前 wheel，导入 `pymapgis 2.7.3` |
| 安装后 Reader/Writer | **3 passed** | 安装 wheel 后运行文本池偏移、无效索引和连续往返测试 |
| 安装后 CLI | 通过 | `pymapgis --help` 正常；补足源码环境中未安装命令导致的跳过项 |
| K45 Reader 实数据 | 通过 | 6 个 WT；`000268 -> annotation_text='65'`，原 `CHFCED` 保留 |
| 四图幅 AOI 实数据 | 通过功能 QA | 右下断层数字 50、76 恢复；GeoPDF 全矢量；出版级全图碰撞仍未通过 |

## 构建阻断与兼容性

直接无隔离构建首次失败，因为当前环境没有 `hatchling.build`。标准 `python -m build` 隔离构建随后成功，因此这不是源码构建缺陷，但干净环境需要正常取得构建依赖。

生成的 wheel 使用 `Metadata-Version: 2.5`。当前 `twine 6.2.0 + packaging 25.0` 报告：

```text
InvalidDistribution: Invalid distribution metadata: '2.5' is not a valid metadata version
```

PyPI 查询显示已有 `packaging 26.4`，但安装该外部新版本的操作未获权限，因此没有声称新版校验已经通过。发布前必须在受控的更新工具链中重新运行 `twine check`，或明确约束到能生成受支持元数据的 Hatchling 版本；不能忽略此错误直接上传。

本次构建沿用项目版本 2.7.3，而变更仍位于 Unreleased。若准备新发布，应先完成版本和发布说明管理，避免把新内容误当作既有 2.7.3 工件。

## 33 个跳过项的覆盖边界

跳过项集中于：

- 未随清洁发行包提供的原始 JWD、原生 SHP 和 USGS/MapGIS 对照文件；
- 可选 `geosciml4china`；
- 被明确排除的可选 rendering/semantics 扩展；
- 源码环境中未安装 `pymapgis` 命令导致的 1 个 CLI 跳过（已由 wheel 安装后的 CLI 检查补足）。

K45 和四图幅实数据验证补充了部分 Reader/AOI 证据，但没有覆盖所有跳过项，尤其不能替代 USGS 原生 Writer 对照和 MapGIS 原生视觉验收。

## 近期修复专项判断

- WT 文本池按每条 93 字节记录的 uint16 长度/偏移读取，K45 实测支持该结构。
- `CHFCED` 与 `annotation_text` 分离，避免覆盖原属性。
- 无效文本池索引抛出 `MapGISError`，没有静默拼接错误注释。
- `annotation_text_pool` 作为 Reader 瞬态列，连续 Reader→Writer→Reader 不再产生 `annotation_text_poo` 字段漂移。
- Writer 仍未实现完整的原生文本池编辑/重建；`GeoDataFrame.attrs` 在外部操作后的保留情况也应继续扩展测试。

## 发行工件（仅用于审计）

```text
mapgis2shp-2.7.3-py3-none-any.whl
bytes: 12105167
sha256: cbeb8f8c02e4e5713fdd539b6154ff7f33c1b3c3f18f8b8710734df9d35e9e66

mapgis2shp-2.7.3.tar.gz
bytes: 15482712
sha256: 789b2cb9b6ed1dc0d800ba81162971b6930888d0499ffe6e7ee70449208f0907
```

工件位于 `outputs/mapgis2shp_audit_20261202/dist/`。未上传 PyPI、未推送 GitHub、未写回 NAS。旧 dist/NAS 备份不应视为包含当前修复。
