# 模块四：仓储库存、出入库与车间领料管理

调用前请遵守 `common.md` 的 `/mes-api` 规范。严禁调用扫码入库、物料匹配写库或批量同步路由。

## 1. 车间领料出库与物料分配发料

| 接口路径 | 方法 | 用途与常用筛选参数 |
| --- | --- | --- |
| `/mes-api/WM_MaterialRequisitionRecord/GetListPaged` | GET | 仓库领料单出库记录分页查询。常用 `params`：`page`, `limit`, `ProjectCode`（项目编码）, `MaterialCode`, `MaterialName`, `RequisitionBillCode`（领料单号）, `RequisitionedBy`（领料人）, `WarehouseManager`（仓管员）, `Warehouse`（仓库名称）, `StorageLocation`（库位）, `RequisitionDate`。（严禁调用 `RunUpdate`） |
| `/mes-api/WM_MaterialRequisitionRecord/Get` | GET | 按 `id` 查询单条领料详情。 |
| `/mes-api/DistributeRecord/GetListPaged` | GET | 物料发料/分配记录分页列表（支持 `ProjectCode`, `MaterialCode`）。 |
| `/mes-api/DistributeRecord/GetIssuedMaterialPageList` | GET | 已发料物料分页视图。 |
| `/mes-api/DistributeRecord/GetProjectCompletionRate` | GET | 项目发料齐套完成率查询。 |

## 2. 即时库存余额、库位与入库上架日志

| 接口路径 | 方法 | 用途与常用筛选参数 |
| --- | --- | --- |
| `/mes-api/InventoryBalance/GetKingDeeInventory` | POST | 金蝶实时库存余额对照查询。 |
| `/mes-api/MaterialInventory/GetListPaged` | GET | 项目 BOM 物料库存对照分页查询（支持 `ProjectCode`, `MaterialCode`）。 |
| `/mes-api/Warehousing/GetLocationList` | GET | 仓库储位/库位字典列表查询（严禁调用 `PurchaseReceiving`, `BeStockIn`, `ImageRecognition` 等入库写接口）。 |
| `/mes-api/StockInLog/GetListPaged` | GET | 物料入库流水记录分页查询（`page`, `limit`, `ProjectCode`, `MaterialCode`）。 |
| `/mes-api/GroundLog/GetListPaged` | GET | 物料上架库位记录分页查询（`page`, `limit`, `MaterialCode`）。 |
