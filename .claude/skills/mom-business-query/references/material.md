# 模块二：标准物料档案、需求计划、历史价格台账与价格异常监控

调用前请遵守 `common.md` 的 `/mes-api` 规范。

## 1. 标准物料主档案、分类、匹配与起订量

| 接口路径 | 方法 | 用途与常用筛选参数 |
| --- | --- | --- |
| `/mes-api/StandardMaterials/GetListPaged` | GET | 标准物料主档案库分页查询（`page`, `limit`, `MaterialCode`, `MaterialName`, `Specification`, `MaterialCategoryName`, `ShortName`, `Keyword`）。 |
| `/mes-api/StandardMaterials/GetMaterialCode` | GET | 按 `materialCode` 精确获取标准物料信息。 |
| `/mes-api/MaterialCategory/GetListPaged` | GET | 物料分类字典分页列表。 |
| `/mes-api/StandardMaterialMatchHead/GetListPaged` | GET | 标准物料匹配批次表头分页查询。 |
| `/mes-api/StandardMaterialMatch/GetListPaged` | GET | 标准件物料匹配明细分页查询（禁止调用写接口 `Match`）。 |
| `/mes-api/MinPurchaseQty/GetListPaged` | GET | 物料最小起订量配置分页查询（支持 `MaterialCode`）。 |
| `/mes-api/KingDeeUnit/GetListPaged` | GET | 金蝶标准计量单位字典查询。 |

## 2. 物料需求计划、需求来源与异常物料

| 接口路径 | 方法 | 用途与常用筛选参数 |
| --- | --- | --- |
| `/mes-api/RequirementsPlanning/GetListPaged` | GET | 物料需求计划原始分页列表（`page`, `limit`, `ProjectCode`, `MaterialCode`, `MaterialName`, `Specification`, `PurchasingAgent`, `ContractNo`, `IsUrgency`, `IsProcurementOverdue`）。 |
| `/mes-api/RequirementsPlanning/GetPageList` | GET | 物料需求计划到货率业务视图分页查询（参数同上）。 |
| `/mes-api/RequirementsPlanning/QueryProcurementRequirementList` | POST | 按合同号或物料编码核对采购需求（请求体含 `DeliveryNoteType`, `ContractNos` 或 `MaterialCodes`, `CompanyCode`）。 |
| `/mes-api/RequirementsPlanning/GetProjectOrderCompletionRateList` | GET | 项目订单齐套/完成率统计列表。 |
| `/mes-api/RequirementsPlanning/GetClaimerOrderCompletionRateList` | GET | 认领人/采购员订单完成率统计。 |
| `/mes-api/RequestSource/GetListPaged` | GET | 物料需求来源分页列表（支持 `ProjectCode`, `MaterialCode`）。 |
| `/mes-api/RequestSource/GetListPage` | GET | 物料需求来源业务视图分页查询。 |
| `/mes-api/RequestSource/GetAbnormalMaterialsList` | GET | 异常物料列表查询（超计划、无计划、超收、未收等）。 |
| `/mes-api/RequestSource/GetListPageByNoPlan` | GET | 无计划物料分页列表。 |
| `/mes-api/RequestSource/GetListPageByNoReceiptList` | GET | 未收货物料分页列表。 |
| `/mes-api/RequestSource/GetProjectArrivalRate` | GET | 项目物料到货率汇总。 |

## 3. 物料历史价格台账、降本率与价格异常智能监控

| 接口路径 | 方法 | 用途与常用筛选参数 |
| --- | --- | --- |
| `/mes-api/MaterialHistoricalPriceLedger/GetListPaged` | GET | 物料历史采购价格台账分页查询（`page`, `limit`, `MaterialCode`, `MaterialId`, `EffectiveDateStart`, `EffectiveDateEnd`）。 |
| `/mes-api/MaterialCostReductionRate/GetListPaged` | GET | 物料降本率统计分页列表。 |
| `/mes-api/MaterialPriceAnomaly/GetSummary` | GET | 采购价格异常检测统计概览（总检测条数、异常条数、待确认条数、正常条数等）。 |
| `/mes-api/MaterialPriceAnomaly/GetListPaged` | GET | 采购价格异常检测记录分页列表（参数：`page`, `limit`, `Keyword`, `MaterialCode`, `Specification`, `SupplierName`, `ContractNo`, `MinGrowthPct`, `DetectionResult`, `ReviewStatus`, `TriggeredAtStart`, `TriggeredAtEnd`）。 |
| `/mes-api/MaterialPriceAnomaly/Get` | GET | 按 `id` 获取单条采购价格异常检测详情。 |
| `/mes-api/MaterialPriceAnomaly/GetMaterialAnalysis` | GET | 单物料历史价格波动与异常对比分析。 |
| `/mes-api/MaterialPriceAnomaly/GetContractApproval` | GET | 采购价格异常关联合同审批单详情查询。 |
| `/mes-api/MaterialPriceAnomaly/GetMonitorConfig` | GET | 采购价格异常监控阈值配置查询（严禁调用 `Review`、`CorrectNormalResult` 等写接口）。 |
