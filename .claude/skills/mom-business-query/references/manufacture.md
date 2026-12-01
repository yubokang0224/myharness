# 模块六：制造车间工单、机加工序需求、图纸程序与工艺参数

调用前请遵守 `common.md` 的 `/mes-api` 规范。严禁调用工单开工、暂停、完工、入库、移交等状态变更路由。

## 1. 制造工单与工序流转处理

| 接口路径 | 方法 | 用途与常用筛选参数 |
| --- | --- | --- |
| `/mes-api/WorkOrders/GetListPaged` | GET | 制造工单主表分页查询（`page`, `limit`）。 |
| `/mes-api/WorkOrders/GetMobileListPaged` | GET | 车间移动端制造工单进度分页视图。 |
| `/mes-api/WorkOrders/Get` | GET | 按 `id` 查询制造工单详情。 |
| `/mes-api/WorkOrderHandler/GetListPaged` | GET | 工序报工处理主表分页查询。 |
| `/mes-api/WorkOrderHandler/GetListPagedTreeNew` | GET | 工单工序树形流转进度分页查询。 |
| `/mes-api/WorkOrderHandlerDetails/GetListPaged` | GET | 工序加工记录明细分页查询。 |
| `/mes-api/WorkOrderAssignmentDetails/GetListPaged` | GET | 工单派工明细分页查询。 |
| `/mes-api/WorkOrderTransferDetails/GetListPaged` | GET | 工序移交明细分页查询。 |
| `/mes-api/WorkOrderMaterialRecivedDetails/GetListPaged` | GET | 工单物料接收明细分页查询。 |
| `/mes-api/WorkOrderInventoryDetails/GetListPaged` | GET | 工单完工入库明细分页查询。 |
| `/mes-api/OrderHandlerStatics/GetListPaged` | GET | 制造工序报工统计分页查询。 |
| `/mes-api/OrderHandlerStaticsGroup/GetListPaged` | GET | 制造报工班组汇总分页查询。 |

## 2. 机加/制造需求单、需求采购与费用清单

| 接口路径 | 方法 | 用途与常用筛选参数 |
| --- | --- | --- |
| `/mes-api/DemandBasicInfos/GetListPaged` | GET | 制造/机加需求基础单分页查询（`page`, `limit`）。 |
| `/mes-api/DemandMeterialInfos/GetListPaged` | GET | 制造需求原材料信息分页查询。 |
| `/mes-api/DemandPucharseOrders/GetListPaged` | GET | 制造需求关联外协/采购单分页查询。 |
| `/mes-api/DemandPucharseOrderDetails/GetListPaged` | GET | 制造需求采购单明细分页查询。 |
| `/mes-api/DemandFeeList/GetListPaged` | GET | 制造需求费用列表分页查询。 |
| `/mes-api/DemandFeeDetails/GetListPaged` | GET | 制造需求费用明细分页查询。 |
| `/mes-api/DemandStatics/GetListPaged` | GET | 制造需求处理统计分页查询。 |
| `/mes-api/DemandStaticsGroup/GetListPaged` | GET | 制造需求处理汇总分页查询。 |

## 3. 标准工序、图纸、加工程序与工艺参数（扭矩/节拍）

| 接口路径 | 方法 | 用途与常用筛选参数 |
| --- | --- | --- |
| `/mes-api/Process/GetListPaged` | GET | 标准制造工序字典分页查询。 |
| `/mes-api/ProcessbyDemand/GetListPaged` | GET | 按制造需求单查询工序路线排程。 |
| `/mes-api/ProcessOperatorList/GetListPaged` | GET | 工序操作组员名单分页查询。 |
| `/mes-api/ProcessWorkerList/GetListPaged` | GET | 工序报工组员名单分页查询。 |
| `/mes-api/FabricationType/GetListPaged` | GET | 加工类型字典查询。 |
| `/mes-api/MaterialType/GetListPaged` | GET | 原材料材质字典查询。 |
| `/mes-api/Drawpapers/GetListPaged` | GET | 制造加工图纸需求档案分页查询。 |
| `/mes-api/ProgramInfos/GetListPaged` | GET | 数控加工编程需求主表分页查询。 |
| `/mes-api/ProgramDetails/GetListPaged` | GET | 编程需求详情分页查询。 |
| `/mes-api/ScrewTorque/GetListPaged` | GET | 装配螺丝扭矩工艺数据分页查询。 |
| `/mes-api/TimingChart/Get` | GET | 按 `id` 查询产线工位时序节拍图详情。 |
