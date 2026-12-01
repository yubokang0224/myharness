# 模块三：采购执行、外协申请、收货到货率与财务发票中心

调用前请遵守 `common.md` 的 `/mes-api` 规范。

## 1. 请购单、外协申请、机加计划与加急单

| 接口路径 | 方法 | 用途与常用筛选参数 |
| --- | --- | --- |
| `/mes-api/ProcurementRequestDetail/GetListPaged` | GET | 采购请购单明细分页查询（`page`, `limit`, `ProjectCode`, `MaterialCode`, `MaterialName`）。 |
| `/mes-api/AssistRequestDetail/GetListPaged` | GET | 外协申请明细分页查询（`page`, `limit`, `ProjectCode`, `MaterialCode`）。 |
| `/mes-api/MachiningRequestDetail/GetList` | GET | 机加计划申请明细查询（仅用于带明确 `ProjectCode` 或 `MaterialCode` 过滤的小范围查询）。 |
| `/mes-api/UrgencyBills/GetListPaged` | GET | 物料加急申请单分页查询（`page`, `limit`, `ProjectCode`, `MaterialCode`）。 |

## 2. 采购订单、关闭单、采购收货、退货与到货率

| 接口路径 | 方法 | 用途与常用筛选参数 |
| --- | --- | --- |
| `/mes-api/PODetail/GetListPaged` | GET | 采购订单与明细分页查询（`page`, `limit`, `ProjectCode`, `PONo`, `PODetailNo`, `MaterialCode`, `Buyer`）。 |
| `/mes-api/ClosingRecordDetail/GetListPaged` | GET | 采购单关闭记录明细分页查询。 |
| `/mes-api/PurchaseReceiptDetail/GetListPaged` | GET | 采购收货入库单明细分页查询（`page`, `limit`, `ProjectCode`, `MaterialCode`, `PONo`）。 |
| `/mes-api/ReceiptDetail/GetListPaged` | GET | 物料收货回执明细分页查询（`page`, `limit`, `ProjectCode`, `MaterialCode`）。 |
| `/mes-api/ReceivingDetailOfUrgencyBill/GetListPaged` | GET | 加急单收货明细分页查询。 |
| `/mes-api/RefundingDetail/GetListPaged` | GET | 采购退货单明细分页查询。 |
| `/mes-api/MaterialArrivalRate/GetListPaged` | GET | 物料到货率统计分页查询（支持 `ProjectCode`）。 |
| `/mes-api/MaterialArrivalRate/GetArrivalRateStatisticsCharts` | POST | 物料到货率趋势图表数据。 |
| `/mes-api/PlanArrivalRate/GetListPaged` | GET | 计划到货率统计分页查询（支持 `ProjectCode`）。 |
| `/mes-api/ArrivalRateStatistics/GetListPaged` | GET | 到货率与延期率综合统计分页查询（支持 `ProjectCode`）。 |
| `/mes-api/AIPhotoFeedback/GetListPaged` | GET | 送货单 AI 拍照识别反馈记录分页查询。 |

## 3. 财务发票中心（进销项与报销发票台账）

| 接口路径 | 方法 | 用途与常用筛选参数 |
| --- | --- | --- |
| `/mes-api/InvoiceMain/GetListPaged` | GET | 发票主表台账分页查询。常用 `params`：`page`, `limit`, `InvoiceNo`（发票号码）, `InvoiceCode`（发票代码）, `SellerName`（销方名称/供应商）, `BuyerName`（购方名称）, `InvoiceType`（发票类型）, `ReimburseUserName`（报销人）, `ReimburseOrderNo`（报销单号）, `InvoiceStatus`, `InvoiceBeginDate`, `InvoiceEndDate`, `IsOwn=false`（查全部可见发票务必传 `false`）。 |
| `/mes-api/InvoiceMain/Get` | GET | 按 `id` 查询单张发票主表详情。 |
| `/mes-api/InvoiceGoods/GetListPaged` | GET | 发票货物/应税劳务商品明细分页查询（`page`, `limit`）。 |
| `/mes-api/InvoiceFile/GetListPaged` | GET | 发票关联电子文件记录分页查询。 |
