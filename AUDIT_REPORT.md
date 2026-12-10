# README 与测试文件专项审计优化报告

## 1. 范围与原则

审计对象为 `D:/mapgis2shp-main`。本轮聚焦 README 与测试文件的数据来源、可选依赖、跳过条件和实际可移植性，不改变正常业务断言，不通过放宽测试来制造通过数。

## 2. README 优化

### 根 README

在 Development 部分明确：

- 随包五个通用 SLIB 通过 `pymapgis.testing.slib_path()` 获取，测试无需设置 `PYMAPGIS_SLIB`。
- `tests/test_usgs_conejo.py` 使用随包 E00 源数据，不依赖可选 `native/` 对照目录。
- 只有 `tests/test_six_usgs_layers.py` 需要该对照目录。
- GeoPDF 几何、矢量和 DPI 测试不依赖 GDAL；只有三个显式解析 WKT 的测试需要 `osgeo.osr`。

### tests/fixtures/README

补充 USGS 源数据测试与可选原生对照测试的边界，避免以后再次把 `native/` 缺失扩展为整个 `test_usgs_conejo.py` 模块跳过。

README 链接测试：**1 passed**。

## 3. 测试文件优化

### 3.1 移除不必要的本地 SLIB 硬编码

以下测试不再要求 `D:/SLIB/SLIB` 或显式环境变量，统一通过 `slib_path()` 使用随包通用 SLIB，并保留环境变量覆盖能力：

- `tests/test_synthetic_geology.py`
- `tests/test_semantic_geology.py`
- `tests/test_usgs_conejo.py`
- `tests/test_mixed_attitude_layer.py`
- `tests/test_six_usgs_layers.py`
- `tests/test_jwd_twelve_layers.py`

同时清理不再使用的 `os`、`Path` 和 `pytest` 导入。

### 3.2 JWD 获取方式

`tests/test_jwd_twelve_layers.py` 不再依赖固定的 `historical-release-quickstart/...` 路径，改为通过 `jwd_path()` 解析外部 JWD，并在缺失时明确跳过。`PYMAPGIS_JWD` 现在可以正确驱动该测试。

### 3.3 取消过度的 USGS 模块跳过

`tests/test_usgs_conejo.py` 的四个测试只使用随包 E00 源数据，并不使用 `native/` 对照文件。已移除对整个模块的 `native/` 存在性跳过条件。

`tests/test_six_usgs_layers.py` 确实读取原生对照文件，因此保留相应的可选数据跳过条件。

### 3.4 未修改真实 JWD 计数

初次失败是因为 `PYMAPGIS_JWD` 指向含 36 个图层的完整工作目录，而不是测试要求的原始 12 层。随后建立仓库外隔离目录，仅含经清单 SHA-256 核验的 12 个原始文件，其中两个 WP 使用哈希匹配的 `.WP~` 原始备份。

实际结果：

- 12 层 Reader 与清单哈希检查：**1 passed**。
- 默认原库渲染（含 `drawn == 5732`、`polygon_label == 713` 等现有断言）：**1 passed**。
- 严格全矢量 GeoPDF 回归：**1 passed**。

因此，`5732`、`713` 等计数对应当前默认 JWD 渲染路径，**不能误改为其他布局或其他排版配置下的计数**。

## 4. 最终验证

| 检查 | 结果 |
|---|---|
| 全量 Ruff | **PASS** |
| 无 JWD/SLIB 环境变量的源码完整测试 | **534 passed、33 skipped、0 failed** |
| 最终安装 wheel、无环境变量完整测试 | **532 passed、35 skipped、0 failed** |
| USGS/SLIB 可移植性定向测试 | **6 passed、10 skipped、0 failed** |
| 原始 JWD Reader/哈希测试 | **1 passed** |
| 原始 JWD 默认渲染 | **1 passed** |
| 原始 JWD 严格矢量 GeoPDF | **1 passed** |
| README 链接检查 | **1 passed** |
| wheel 内容检查 | **319 entries，PASS** |
| sdist 内容检查 | **400 entries，PASS** |
| Twine | **PASS** |
| 最终制品原始 JWD 哈希扫描 | **0 匹配** |

通过数的增加来自恢复本应执行的 USGS 源数据测试，不是删除断言或把跳过当成通过。

## 5. 最终发行制品

目录：`output/full_package_audit_20261122/dist_readme_final/`

- wheel：`mapgis2shp-2.7.3-py3-none-any.whl`
  - 12,082,703 bytes
  - SHA-256：`2a69630d46b929135fe57677885b8633cc7347cf1c85e2da4d35304e13949a47`
- sdist：`mapgis2shp-2.7.3.tar.gz`
  - 15,439,328 bytes
  - SHA-256：`cf355807d26863ed266999151e15d3ab78c2e8f4fe00b47cd072ead8f4775b36`

未上传或发布这些文件。

## 6. 工作区与边界

当前未提交修改共 10 个文件：

- `README.md`
- `src/pymapgis/geopdf.py`
- `tests/fixtures/README.md`
- `tests/test_geopdf.py`
- `tests/test_jwd_twelve_layers.py`
- `tests/test_mixed_attitude_layer.py`
- `tests/test_semantic_geology.py`
- `tests/test_six_usgs_layers.py`
- `tests/test_synthetic_geology.py`
- `tests/test_usgs_conejo.py`

未创建 Git 提交，未推送。原始 JWD 只在仓库外用于本地验证，没有进入源码树、wheel、sdist 或远端仓库。

真实 JWD 集成测试通过不等于完成全部 MapGIS 原生视觉验收；Writer 的原生打开、编辑、保存和重开仍需单独验证。

## 7. 证据文件

- `ruff_readme_final.log`
- `source_pytest_readme_final.log`
- `wheel_pytest_readme_final.log`
- `portability_tests.log`
- `documentation_links.log`
- `jwd_reader_hashes.log`
- `jwd_first_test_isolated.log`
- `jwd_geopdf_verified.log`
- `build_readme_final.log`
- `inspect_dist_readme_final.log`
- `twine_readme_final.log`
- `artifact_data_readme_final.json`
