# 模块一：项目管理、计划看板、任务里程碑与现场装配问题

调用前请遵守 `common.md` 的 `/mes-api` 规范。

## 1. 项目基础信息、完成率与线体

| 接口路径 | 方法 | 用途与常用筛选参数 |
| --- | --- | --- |
| `/mes-api/ProjectInfo/GetListPaged` | GET | 项目主表分页查询。参数：`page`, `limit`, `ProjectCode`, `ProjectName`, `ProjectManager`, `DeptName`, `Keyword`, `Status`, `Oneself=false`。 |
| `/mes-api/ProjectInfo/PostListPaged` | POST | 支持多状态/多部门数组条件的项目分页查询（请求体传 `Oneself: false`）。 |
| `/mes-api/ProjectInfo/Get` | GET | 按 `id` 查询单个项目详情。 |
| `/mes-api/ProjectInfo/GetProjectNum` | GET | 项目数量统计汇总。 |
| `/mes-api/ProjectInfo/GetReportPagedList` | GET | 面向报表的项目汇总分页列表。 |
| `/mes-api/ProjectCompletionRate/GetListPaged` | GET | 项目整体完成率视图分页查询（支持 `ProjectCode`）。 |
| `/mes-api/ProjectLineBody/GetListPaged` | GET | 项目线体/工位配置分页查询（支持 `ProjectCode`）。 |

## 2. 项目计划、周期节点与项目看板

| 接口路径 | 方法 | 用途与常用筛选参数 |
| --- | --- | --- |
| `/mes-api/ProjectPlanLookBoard/GetLookBoardCycleStageList` | POST | 项目看板各阶段节点进度、责任部门、计划/实际日期与逾期天数（请求体传 `ProjectID`）。 |
| `/mes-api/ProjectPlanLookBoard/GetLookBoardEntityByProjectId` | POST | 项目看板当日人力概览卡片（请求体传 `ProjectID`）。 |
| `/mes-api/ProjectPlanLookBoard/GetLookBoardRightTreetList` | POST | 项目装配与物料齐套概览树（请求体传 `ProjectCode`）。 |
| `/mes-api/ProjectPlan/GetListPaged` | GET | 项目计划分页明细（支持 `ProjectCode`）。 |
| `/mes-api/ProjectPlanNode/GetListPaged` | GET | 项目计划节点标准配置查询。 |
| `/mes-api/ProjectCycle/GetListPaged` | GET | 项目周期阶段记录分页查询（支持 `ProjectCode`）。 |

## 3. 项目任务、里程碑、任务物料与返工明细

| 接口路径 | 方法 | 用途与常用筛选参数 |
| --- | --- | --- |
| `/mes-api/ProjectTask/GetListPaged` | GET | 项目具体任务主表分页查询（`page`, `limit`, `ProjectCode`, `ProjectName`）。 |
| `/mes-api/ProjectTask/GetPageList` | POST | 项目任务多条件组合分页查询。 |
| `/mes-api/ProjectTask/GetEntity` | GET | 按 `id` 获取任务详情。 |
| `/mes-api/ProjectTaskDetail/GetListPaged` | GET | 任务明细分页查询（支持 `ProjectCode`）。 |
| `/mes-api/ProjectTaskMaterialDetails/GetListPaged` | GET | 项目任务关联物料及剩余数量明细（`ProjectCode`, `MaterialCode`, `MaterialName`）。 |
| `/mes-api/ProjectTaskReWorkMaterialDetails/GetListPaged` | GET | 项目任务返工物料明细分页查询（支持 `ProjectCode`）。 |
| `/mes-api/TaskMileage/GetListPaged` | GET | 任务里程碑分页列表。 |
| `/mes-api/TaskDetails/GetTaskCompletionRateDetails` | POST | 任务完成率明细统计。 |
| `/mes-api/TaskDetails/GetTaskWorkHours` | POST | 任务工时汇总统计。 |
| `/mes-api/TaskStateHistory/GetListPaged` | GET | 项目任务状态变更历史记录。 |

## 4. 项目成本、采购周期、长交期大件与装配问题

| 接口路径 | 方法 | 用途与常用筛选参数 |
| --- | --- | --- |
| `/mes-api/ProjectCost/GetListPaged` | GET | 项目成本核算分页查询（支持 `ProjectCode`）。 |
| `/mes-api/PMCostRule/GetListPaged` | GET | 项目成本规则配置查询。 |
| `/mes-api/ProjectProcurementCycle/GetListPaged` | GET | 项目采购周期配置与记录查询（支持 `ProjectCode`）。 |
| `/mes-api/ProjectMaterialLongTimeLarge/GetListPaged` | GET | 项目长交期大件清单分页查询（支持 `ProjectCode`）。 |
| `/mes-api/ProjectMaterialLongTimeLarge/GetListOverduePagedAsync` | GET | 已逾期的长交期大件分页预警查询。 |
| `/mes-api/DestuffingIssues/GetMultilistPaged` | GET | 装配/拆箱问题清单分页查询（参数：`page`, `limit`, `ProjectCode`）。 |
| `/mes-api/DestuffingIssueAnalysis/GetListPaged` | GET | 装配问题原因分析记录分页查询。 |
| `/mes-api/DestuffingIssueSolve/GetListPaged` | GET | 装配问题处理解决记录分页查询。 |
