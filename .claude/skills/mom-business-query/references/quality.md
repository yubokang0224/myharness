# 模块七：质量检验记录、质检单、质检待入库与合格率统计

调用前请遵守 `common.md` 的 `/mes-api` 规范。严禁调用质检判定写入、质量整改提交或导入接口。

## 1. 来料与过程质量检验记录

| 接口路径 | 方法 | 用途与常用筛选参数 |
| --- | --- | --- |
| `/mes-api/QualityInspectionRecord/GetListPaged` | GET | 质量检验记录分页查询。常用 `params`：`page`, `limit`, `ProjectCode`（项目编码）, `ProjectName`, `MaterialCode`, `MaterialName`, `Specification`, `Brand`, `Provider`（供应商）, `ContractNo`, `IsQualified`（是否合格：`true`/`false`）, `NonConformityType`（不合格类型）, `QualityStatus`, `CreateTimeStart`, `CreateTimeEnd`, `IsMySelf=false`。 |
| `/mes-api/QualityInspectionRecord/Get` | GET | 按 `id` 获取单条质量检验记录详情。 |
| `/mes-api/QualityInspectionRecord/CorrectionDetail` | GET | 按质检记录 `id` 查看质量不合格整改/纠正详情（严禁调用写接口 `Correct`）。 |
| `/mes-api/QualityInspectionRecord/GetStatisticsByMonth` | GET | 按月度统计质量检验批次与合格率。 |
| `/mes-api/QualityInspectionRecord/GetLatestQualityInspectionData` | POST | 批量查询物料最新质检结果。 |

## 2. 质检单主从表、质检待入库与项目质检任务

| 接口路径 | 方法 | 用途与常用筛选参数 |
| --- | --- | --- |
| `/mes-api/MaterialCheckMain/GetListPaged` | GET | 质检单主表分页查询（常用 `params`：`page`, `limit`, `CheckNo`, `CheckType`, `Status`）。 |
| `/mes-api/MaterialCheckDetail/GetListPaged` | GET | 质检单明细表分页查询（`page`, `limit`）。 |
| `/mes-api/QualityPendingStorage/GetListPaged` | GET | 质检待入库物料记录分页查询（常用 `params`：`page`, `limit`, `ContractNo`, `MaterialCode`, `MaterialName`, `Specification`, `CreaterName`, `CreateTimeStart`, `CreateTimeEnd`, `OnlyMine=false`）。 |
| `/mes-api/QualifiedTask/GetListPaged` | GET | 项目质检合格任务分页查询。 |
| `/mes-api/TaskInspect/GetListPaged` | GET | 项目任务检验记录分页查询（支持 `ProjectCode`）。 |
