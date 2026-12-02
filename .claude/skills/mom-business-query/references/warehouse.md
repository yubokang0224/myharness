# 模块四：仓储库存、出入库、车间领料与入库反馈管理

调用前请遵守 `common.md` 的 `/mes-api` 规范。严禁调用扫码入库、物料匹配写库、反馈提交/处理/删除或批量同步路由。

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

## 3. 入库反馈（拍照入库问题台账）与入库成功率统计

制造执行系统「入库反馈」菜单（路由 `/AIPhotoFeedback`）记录现场送货单拍照识别、物料匹配分配、质检及入库全链路中提报的异常问题与根因处理情况，并配套入库成功率统计接口。严禁调用 `Insert`、`UpdateById`、`Delete`、`DeleteBatch` 等写删接口。

### 3.1 只读查询与统计接口清单

| 接口路径 | 方法 | 用途与筛选参数说明 |
| --- | --- | --- |
| `/mes-api/AIPhotoFeedback/GetListPaged` | GET | **入库反馈问题台账分页查询**。支持 `params`：`page`（默认 `1`）、`limit`（建议 `10`～`20`）、`sortField`（默认 `Id`）、`sortType`（默认 `desc`）、`companyCode`（公司代码，不传查全集团）、`createrName`（提报人姓名，模糊匹配；若人名来自语音请先调用 `employee_contact_lookup` 校验姓名）、`feedbackType`（问题类型）、`pipelineStage`（问题环节）、`severity`（严重度）、`status`（处理状态）、`rootCause`（根因分类）、`photoTaskId`（关联拍照任务编号）、`agentStatus`（自动诊断状态）、`createTimeStart` 与 `createTimeEnd`（提报起止时间，格式 `YYYY-MM-DD HH:mm:ss`）。<br>**时间筛选必读规则**：后端仅在 `createTimeStart` 与 `createTimeEnd` **同时传入**时才启用时间过滤，且右边界为 `< createTimeEnd`；查单日（如 `2026-12-02`）必须成对传 `createTimeStart=2026-12-02 00:00:00` 与 `createTimeEnd=2026-12-02 23:59:59`，单传其中一个参数不会生效。 |
| `/mes-api/AIPhotoFeedback/Get` | GET | **按主键查询单条入库反馈详情**。参数：`id`（反馈记录 `id`）。返回核心业务字段及关联送货单页面物料快照（`snapshotSummary` 含涉及合同号、异常未匹配行及样例匹配行）、操作轨迹与诊断摘要。 |
| `/mes-api/AIPhoto/GetFeedbackImages` | GET | **查询单条入库反馈关联的送货单拍照原图列表**。参数：`feedbackId`（反馈记录 `id`）。 |
| `/mes-api/Warehousing/StockInStatsByCompany` | GET | **入库成功率趋势与各公司汇总统计**（与入库统计日报/周报同一计算口径）。参数：`startDate`（`YYYY-MM-DD`，必填）、`endDate`（`YYYY-MM-DD`，必填）、`companyCode`（可选 `czhsjm` / `whhsjm`）、`summaryOnly`（传 `true` 返回汇总结构：`stockInOrderCompanySummary` 各公司汇总、`stockInOrderDaily` 按日趋势、`stockInOrderWeekly` 按周趋势）。每项统计包含：`totalOrders`（总单数）、`successOrders`（成功入库单数）、`functionNormalOrders`（核实功能正常单数）、`failedOrders`（失败单数）、`successRate` / `successRateText`（入库成功率）及 `failureTypes`（失败问题类型占比）。 |

### 3.2 入库反馈返回核心字段说明

`AIPhotoFeedback/GetListPaged` 返回 `{"total": 总条数, "data": [...]}`，单条记录主要字段：
- `id`：反馈记录编号；`photoTaskId`：关联拍照任务编号；`companyCode`：所属公司代码；
- `feedbackType`：问题类型编码；`pipelineStage`：问题环节编码；`severity`：严重度编码；
- `status`：处理状态编码；`rootCause`：根因分类编码（未定责时为 `null`）；
- `description`：提报人填写的问题现象描述；`handleRemark`：处理结果备注；`handleTime`：处理完成时间；
- `createrName`：提报人姓名；`createTime`：提报时间；`modifierName` / `modifyTime`：最后更新人与时间；
- `totalRowCount` / `matchedRowCount` / `unmatchedRowCount`：当次送货单总行数、已匹配行数、未匹配行数；
- `ocrType`：文字识别引擎类型；`hasAnalyzeError` / `analyzeError`：是否存在分析报错及报错文本；
- `snapshotSummary`：自动提取的送货单快照摘要，含 `rowCount`（快照行数）、`contractNos`（涉及采购合同号列表）及 `abnormalRows`（未匹配或分配异常物料行明细）。

### 3.3 入库反馈标准枚举字典（筛选传参与结果翻译对照表）

1. **`companyCode`（所属公司代码）**：
   - `czhsjm`：常州华数锦明智能装备技术研究院有限公司（常州）
   - `whhsjm`：湖北华锦智能自动化装备有限公司（武汉 / 湖北华锦）
   - 不传该参数：默认汇总查询全部公司记录
2. **`feedbackType`（问题类型）**：
   - `1`：识别不准
   - `2`：匹配/分配不准
   - `3`：无法入库
   - `4`：页面异常
   - `9`：其他
3. **`pipelineStage`（问题所在链路环节）**：
   - `1`：拍照上传
   - `2`：OCR识别
   - `3`：模型匹配
   - `4`：人工修改
   - `5`：质检
   - `6`：入库
   - `9`：其他
4. **`severity`（严重度）**：
   - `1`：一般
   - `2`：严重
   - `3`：阻断
5. **`status`（处理状态）**：
   - `0`：待处理
   - `1`：处理中
   - `2`：已处理
6. **`rootCause`（根因分类）**：
   - `1`：OCR识别错误
   - `2`：物料匹配错误
   - `3`：分配逻辑错误
   - `4`：基础数据缺失
   - `5`：数据未同步
   - `6`：页面Bug
   - `7`：用户操作问题
   - `8`：无法复现
   - `9`：功能正常
7. **`agentStatus`（自动诊断状态）**：
   - `0`：未分析
   - `1`：分析中
   - `2`：已完成
   - `3`：分析失败
