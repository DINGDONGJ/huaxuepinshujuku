# 危险化学品 MSDS 查询与法规匹配系统

## 项目简介

这是一个以 Flask 为核心的危险化学品查询系统，包含以下几类能力：

- 化学品基础信息和 MSDS 16 章查询
- 中文名、英文名、CAS 号、别名搜索和自动补全
- 基于 MSDS 内容的法规推荐
- 多化学品共存风险分析
- 可选的 AI 相容性分析
- 未命中精确或模糊数据库结果时自动回退到本地语义搜索
- 可选的 MSDS 爬取和入库

这份 README 按仓库当前代码和数据状态整理，不以旧文档描述为准。

## 当前仓库状态

以下内容已按仓库实际文件复核：

- Web 服务入口：`new_db/app.py`
- 前端页面：`new_db/templates/index.html`
- 数据库结构：`database_backup_clean_utf8.sql` 中的表结构
- 数据库完整备份：`database_backup_clean_utf8.sql`
- 爬虫脚本：`new_db/scrape_to_json.py`
- 语义索引构建：`new_db/build_semantic_index.py`
- 法规映射配置：`new_db/regulation_mapping.json`
- 法规内容索引器：`new_db/regulation_library.py`
- AI 相容性分析：`new_db/ai_analyzer.py`

当前数据资产规模：

- `new_db/msds_json`：2609 个 JSON 文件
- `database_backup_clean_utf8.sql`：2609 条化学品、2609 条 MSDS 文档、41736 条 MSDS 章节
- `new_db/条例`：法规原件和配对 Markdown，支持任意层级的子目录
- `new_db/协议pdf`：3 个协议/声明 PDF

说明：

- 自动语义回退在普通搜索未命中时触发。首次触发会加载本地模型。

## 功能概览

### 1. Web 查询

`new_db/app.py` 提供以下主要接口：

- `/api/search`：单化学品搜索
- `/api/autocomplete`：搜索建议
- `/api/list`：分页列表
- `/api/regulations/<chemical_id>`：法规匹配
- `/api/regulation-files`：PDF、DOC、DOCX 文件库分页查询，支持 `page`、`per_page`、`format` 和 `keyword`
- `/api/search-multiple`：多化学品信息查询
- `/api/compatibility-check`：规则型相容性分析
- `/api/compatibility-ai`：AI 相容性分析
- `/api/import`：导入 JSON
- `/api/delete`：删除化学品

`/api/search` 对多个模糊候选返回 `ambiguous` 和候选列表，需用化学品 ID 确认；未找到数据库匹配时会自动尝试语义搜索，也可通过 `use_semantic: false` 禁用。

导入和删除接口需设置 `ADMIN_API_KEY`，请求头使用 `X-Admin-Key`。未设置时写接口返回 `503`，页面在首次管理操作时提示输入密钥。

### 2. 法规匹配

服务递归扫描 `new_db/条例` 中的 PDF、DOC 和 DOCX。文件复制完成后，后台自动识别新增、替换和删除的文件，并更新本地索引。

法规查询依据 MSDS 引用、名录列入状态、CAS、化学品名称和危险类别匹配标题及正文。页面按匹配度平铺文件，同名文件按完整相对路径区分。首页“文件库”提供分页、文件名搜索及格式筛选。PDF 直接预览，Word 在 Windows 上由 WPS 临时转换为 PDF，下载提供原件。

### 3. 语义搜索

普通查询未匹配数据库记录时自动尝试本地语义搜索。首次回退会加载模型，搜索依赖和本地模型文件需要事先准备：

- 引擎文件：`new_db/semantic_search_engine.py`
- 构建脚本：`new_db/build_semantic_index.py`
- 依赖：`sentence-transformers`、`scikit-learn`

语义回退只影响未命中的查询。安装 `new_db/requirements.txt` 不会安装语义搜索依赖。

### 4. 爬虫与入库

`new_db/scrape_to_json.py` 支持两种模式：

- 只抓取并保存为 JSON
- 抓取后直接导入 MySQL

依赖 `beautifulsoup4` 和 `playwright`，并需要额外安装 Chromium 驱动。

## 目录结构

```text
.
├─ README.md
├─ 运行指南.md
├─ docs/
│  └─ 优化建议.md
├─ database_backup_clean_utf8.sql
└─ new_db/
   ├─ app.py
   ├─ scrape_to_json.py
   ├─ ai_analyzer.py
   ├─ semantic_search_engine.py
   ├─ build_semantic_index.py
   ├─ regulation_mapping.json
   ├─ regulation_library.py
   ├─ 条例/
   ├─ msds_json/
   ├─ templates/
   └─ 协议pdf/
```

## 已知注意事项

以下是当前代码状态下接手时应先知道的事项：

- `new_db/app.py` 和 `new_db/build_semantic_index.py` 中的数据库配置目前是硬编码的。
- 当前工作区可直接导入的备份文件是 `database_backup_clean_utf8.sql`。
- `new_db/requirements.txt` 只覆盖 Web 基础依赖，不包含爬虫和语义搜索的全部依赖。
- 仓库里存在历史脚本和重复目录，建议优先以 `new_db/app.py`、`database_backup_clean_utf8.sql` 和本 README/运行指南为准。

## 如何运行

请直接看根目录文档：

- [运行指南.md](./运行指南.md)

这份文档按当前仓库状态写了完整启动流程，包括：

- Python 和 MySQL 准备
- 数据库导入
- Web 启动
- 语义搜索启用
- 爬虫依赖安装
- 常见问题处理

补充文档：

- [docs/优化建议.md](./docs/优化建议.md)

## 推荐接手顺序

如果你是刚接手这个项目，建议按下面顺序进入：

1. 先读 `new_db/app.py`，理解实际 API 和系统边界。
2. 再看 `new_db/init_simple_db.sql` 和 `database_backup_clean_utf8.sql`，确认数据模型和样本规模。
3. 按 [运行指南.md](./运行指南.md) 把项目先跑起来。
4. 最后再看 `new_db/scrape_to_json.py`、`new_db/semantic_search_engine.py` 和 `new_db/ai_analyzer.py` 这些可选模块。
