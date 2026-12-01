# 模块五：物料清单（BOM）、拆箱齐套与工程设计变更

调用前请遵守 `common.md` 的 `/mes-api` 规范。

## 1. 设计物料清单（BOM）与拆箱分配

| 接口路径 | 方法 | 用途与常用筛选参数 |
| --- | --- | --- |
| `/mes-api/Detail/GetListPaged` | GET | 项目设计 BOM 明细分页查询（核心表 `BOM_Detail`）。常用 `params`：`page`, `limit`, `ProjectCode`, `ProjectName`, `MaterialCode`, `MaterialName`, `Specification`, `Stuff`（材质）, `MaterialCategory`, `Brand`, `Designer`（设计人）, `ParentCode`（父级组件号）, `IsStandard`（是否标准件）, `IsUrgency`。 |
| `/mes-api/Detail/Get` | GET | 按 `id` 查询单条 BOM 明细。 |
| `/mes-api/Destuffing/GetListPaged` | GET | BOM 拆箱/齐套明细分页查询（支持 `ProjectCode`, `MaterialCode`）。 |
| `/mes-api/DestuffingReleaseHistory/GetListPaged` | GET | 拆箱下发发布历史记录分页查询（支持 `ProjectCode`）。 |
| `/mes-api/AllocationRecords/GetListPaged` | GET | BOM 物料分配记录分页查询（支持 `ProjectCode`, `MaterialCode`）。 |
| `/mes-api/BOMDistributeRecord/GetListPaged` | GET | BOM 废弃/调拨物料记录分页查询。 |

## 2. 工程设计变更单与设计变更率

| 接口路径 | 方法 | 用途与常用筛选参数 |
| --- | --- | --- |
| `/mes-api/AlterationBillHead/GetListPaged` | GET | BOM 设计变更单表头分页查询（`page`, `limit`, `ProjectCode`）。 |
| `/mes-api/AlterationBillHead/Get` | GET | 按 `id` 获取设计变更单表头详情。 |
| `/mes-api/AlterationBillDetail/GetListPaged` | GET | BOM 设计变更单明细分页查询（`HeadId`, `MaterialID`, `isReadOnly=true`）。 |
| `/mes-api/AlterationApproveRecord/GetListPaged` | GET | 设计变更审批记录分页查询。 |
| `/mes-api/AlterationAccessory/GetListPaged` | GET | 设计变更附件记录分页查询。 |
| `/mes-api/DeletedByAlteration/GetListPaged` | GET | 因设计变更删除的物料记录分页查询（支持 `ProjectCode`）。 |
| `/mes-api/NumberOfAudits/GetListPaged` | GET | BOM 审核次数统计分页查询（支持 `ProjectCode`）。 |
| `/mes-api/DesignChangeRate/GetListPaged` | GET | 项目设计变更率统计分页查询（支持 `ProjectCode`）。 |
| `/mes-api/DesignChangeRate/GetDesignChangeRateCount` | POST | 设计变更率汇总统计（严禁调用会触发实时写库重算的 `RealTimeDesignChangeRate`）。 |
