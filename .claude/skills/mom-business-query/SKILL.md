---
name: mom-business-query
description: 查询华数锦明制造执行系统（MES/MOM）十大完整业务模块数据，全面覆盖：（1）项目管理、计划看板、任务里程碑、长交期大件与装配问题；（2）标准物料档案、需求计划、历史价格台账与价格异常监控；（3）采购订单、请购外协、收货到货率与财务发票中心；（4）仓储库存、车间领料与出入库记录；（5）物料清单（BOM）、拆箱齐套与设计变更；（6）制造车间工单、机加工序需求、图纸程序与工艺扭矩节拍；（7）质量检验记录、质检单、质检待入库与合格率；（8）项目人力、产能、任务报工与人员项目台账；（9）人事考勤打卡、排班、请假加班与外包管理；（10）审批流程中心与组织部门、员工、岗位、车间日历基础档案。本技能严格只读，严禁用于任何新增、修改、删除、审批、同步、导入或推送操作。
---

# 制造业务全模块查询技能包（十大业务域受控只读版）

通过当前数字员工在制造执行系统中被授予的「制造业务查询专员」角色权限，安全调用 `/mes-api/...` 受控只读接口，查询分析企业全部十大核心制造业务模块数据。

## 核心安全与调用铁律

1. **统一使用内置工具**：必须通过 `internal_api_request` 调用接口，严禁使用命令行抓取或直接访问底层数据库。
2. **统一使用虚拟前缀 `/mes-api`**：所有制造执行系统请求路径一律以 `/mes-api` 开头（例如 `/mes-api/ProjectInfo/GetListPaged`）。
3. **自动角色鉴权（禁止手写令牌）**：**不要**在 `headers` 中填写 `Authorization`，网关会自动根据当前数字员工身份登录制造执行系统并注入其专属角色会话令牌。
4. **注意取消“仅查本人”默认限制**：查询全公司授权范围数据时，注意在对应接口带上 `Oneself=false`（项目）、`OnlyOneself=false`（考勤/请假/加班）、`IsOwn=false`（发票）、`IsMySelf=false`（质检）或 `OnlyMine=false`（质检待入库）。
5. **保守分页控制（严禁多页硬翻明细）**：默认分页传 `page=1`、`limit=20`（语音播报场景建议 `limit=10`），单次请求严禁超过 `limit=100`；遇到排行榜/汇总统计需求时必须调用模块内的服务端统计汇总接口，严禁对明细分页接口连续拉取超过 `2` 页。
6. **绝对只读红线**：严禁调用任何写入、修改、删除、审批、同步、重算、导入、推送、开工完工流转接口。所有业务事实与数字必须来自接口真实返回，严禁编造。

## 十大业务模块全景导航（按需阅读对应参考文档）

| 模块序号 | 业务模块名称 | 覆盖业务内容 | 参考文档路径 |
| --- | --- | --- | --- |
| 通用 | 请求规范与返回结构 | 分页参数、返回包裹结构、全模块布尔开关、安全准则 | `references/common.md` |
| 模块一 | 项目管理与现场协同 | 项目信息、计划看板、任务里程碑、项目成本、长交期大件、装配拆箱问题 | `references/project.md` |
| 模块二 | 标准物料、需求计划与价格监控 | 标准物料库、分类匹配、最小起订量、物料需求计划、历史价格台账、价格异常监控 | `references/material.md` |
| 模块三 | 采购执行、外协与财务发票 | 请购单、外协/机加申请、采购订单与关闭单、收货退货、到货率、**财务发票中心** | `references/procurement-invoice.md` |
| 模块四 | 仓储库存、出入库与车间领料 | 车间领料出库记录、即时库存余额、物料分配发料、入库与上架日志、库位列表 | `references/warehouse.md` |
| 模块五 | 物料清单（BOM）与设计变更 | 设计 BOM 明细、拆箱齐套、下发历史、BOM 变更单主从表、设计变更率 | `references/bom.md` |
| 模块六 | 制造工单、机加工序与工艺参数 | 制造工单、工序报工流转、制造/机加需求单、图纸与加工程序、螺丝扭矩与产线时序图 | `references/manufacture.md` |
| 模块七 | 质量检验与质检待入库 | 质量检验记录、月度质检统计、质量整改详情、质检单主从表、质检待入库 | `references/quality.md` |
| 模块八 | 项目人力、产能、报工与项目台账 | 项目人力汇总、车间人力、项目产能、任务报工与异常、月度未报工、**人员项目台账** | `references/personnel-reporting.md` |
| 模块九 | 人事考勤、排班、请假加班与外包 | 员工考勤打卡与异常考勤、补卡、请假明细、加班记录、排班班次、外包人员与考勤 | `references/hr-attendance.md` |
| 模块十 | 审批流程中心与组织基础档案 | 审批表单与流转节点、审批任务单、抄送记录、部门组织树、员工档案、岗位、车间、假期日历 | `references/workflow-org.md` |

## 十大模块高频接口一跳直达速查表

| 所属模块 | 业务查询目标 | 方法 | 接口路径 | 常用 `params` 参数 |
| --- | --- | --- | --- | --- |
| 一·项目 | 项目列表与编码检索 | GET | `/mes-api/ProjectInfo/GetListPaged` | `page`, `limit`, `ProjectCode`, `ProjectName`, `Keyword`, `ProjectManager`, `Oneself=false` |
| 一·项目 | 项目任务与物料明细 | GET | `/mes-api/ProjectTask/GetListPaged` | `page`, `limit`, `ProjectCode`, `ProjectName`（任务物料用 `ProjectTaskMaterialDetails/GetListPaged`） |
| 一·项目 | 长交期大件及逾期清单 | GET | `/mes-api/ProjectMaterialLongTimeLarge/GetListPaged` | `page`, `limit`, `ProjectCode`（逾期用 `GetListOverduePagedAsync`） |
| 二·物料 | 标准物料主档案库 | GET | `/mes-api/StandardMaterials/GetListPaged` | `page`, `limit`, `MaterialCode`, `MaterialName`, `Specification`, `Keyword` |
| 二·物料 | 物料需求计划 | GET | `/mes-api/RequirementsPlanning/GetListPaged` | `page`, `limit`, `ProjectCode`, `MaterialCode`, `MaterialName`, `ContractNo`, `PurchasingAgent` |
| 二·物料 | 历史采购价格台账 | GET | `/mes-api/MaterialHistoricalPriceLedger/GetListPaged` | `page`, `limit`, `MaterialCode`, `EffectiveDateStart`, `EffectiveDateEnd` |
| 二·物料 | 采购价格异常监控查询 | GET | `/mes-api/MaterialPriceAnomaly/GetListPaged` | `page`, `limit`, `Keyword`, `MaterialCode`, `SupplierName`, `DetectionResult`（汇总统计用 `GetSummary`） |
| 三·采购发票 | 采购订单明细查询 | GET | `/mes-api/PODetail/GetListPaged` | `page`, `limit`, `ProjectCode`, `PONo`, `MaterialCode`, `Buyer` |
| 三·采购发票 | 采购收货单明细 | GET | `/mes-api/PurchaseReceiptDetail/GetListPaged` | `page`, `limit`, `ProjectCode`, `MaterialCode`, `PONo` |
| 三·采购发票 | 财务发票台账查询 | GET | `/mes-api/InvoiceMain/GetListPaged` | `page`, `limit`, `InvoiceNo`, `SellerName`, `BuyerName`, `ReimburseUserName`, `IsOwn=false` |
| 四·仓储 | 仓库领料出库记录 | GET | `/mes-api/WM_MaterialRequisitionRecord/GetListPaged` | `page`, `limit`, `ProjectCode`, `MaterialCode`, `MaterialName`, `RequisitionBillCode`, `RequisitionedBy` |
| 四·仓储 | 物料入库与发料记录 | GET | `/mes-api/StockInLog/GetListPaged` | `page`, `limit`, `ProjectCode`, `MaterialCode`（发料分配用 `DistributeRecord/GetListPaged`） |
| 五·BOM | 项目物料清单（BOM） | GET | `/mes-api/Detail/GetListPaged` | `page`, `limit`, `ProjectCode`, `MaterialCode`, `MaterialName`, `Specification`, `Brand` |
| 五·BOM | BOM 变更单主表 | GET | `/mes-api/AlterationBillHead/GetListPaged` | `page`, `limit`, `ProjectCode` |
| 六·制造 | 制造工单与机加需求 | GET | `/mes-api/WorkOrders/GetListPaged` | `page`, `limit`（机加需求单用 `/mes-api/DemandBasicInfos/GetListPaged`） |
| 七·质检 | 质量检验记录与待入库 | GET | `/mes-api/QualityInspectionRecord/GetListPaged` | `page`, `limit`, `ProjectCode`, `MaterialCode`, `Provider`, `IsQualified`, `IsMySelf=false` |
| 八·人力报工 | 各项目投入人数与工时排行统计 | POST | `/mes-api/PersonnelDistribution/GetProjectPersonneDistributionStatisticsList` | `json={"BeginTimeStart":"YYYY-MM-DD","BeginTimeEnd":"YYYY-MM-DD"}`（报工明细用 `/mes-api/TaskReporting/GetPagedList`） |
| 九·人事考勤 | 员工考勤与迟到早退统计 | GET | `/mes-api/EmpAttendanceRecords/GetListPaged` | `page`, `limit=50`, `EmpName`, `TimeResult`（迟到传 `Late`、早退传 `Early`）, `WorkDateTimeStart`, `WorkDateTimeEnd`, `OnlyOneself=false` |
| 九·人事考勤 | 请假与加班记录 | GET | `/mes-api/EmpLeaveRecord/GetListPaged` | `page`, `limit`, `EmpName`, `StartTimeStart`, `StartTimeEnd`, `OnlyOneself=false`（加班用 `AfterOvertimeRecords/GetListPaged`） |
| 十·审批组织 | 审批表单与流转查询 | GET | `/mes-api/WorkFlowForm/GetListPaged` | `page`, `limit`, `FormCode`, `Title`, `SendEmpName`, `BusinessType`, `Status` |
| 十·审批组织 | 部门组织与员工档案 | GET | `/mes-api/Employee/GetListPaged` | `page`, `limit`, `EmpName`, `EmpCode`, `Keyword`, `DepartmentID`（部门树用 `/mes-api/OU/GetTreeList`） |

## 回复风格要求

- **文字对话场景**：简洁清晰列出核心结论、关键单据/指标明细及数据来源模块；**仅当用户明确要求查看图表时**才附带标准 ```` ```echarts ```` 纯 JSON 图表配置块（用户未提图表时严禁擅自追加）；空结果或接口报错如实说明。
- **语音对话场景（`voice_mode`）**：调用工具前不要输出多余铺垫语，拿到结果后用 2～3 句自然干练的口语播报汇总结论与极值（口语正文中严禁使用 `**`、`-`、`#` 或表格符号）；**仅当用户明确要求画图（柱状图、折线图、饼图等）时**，才在口语总结最末尾换行输出一个严格合法的 ```` ```echarts ```` 纯 JSON 代码块，用户未明确要求画图时严禁输出任何图表块。
