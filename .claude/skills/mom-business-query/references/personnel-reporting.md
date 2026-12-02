# 模块八：项目人力、产能统计、任务报工与人员项目台账

调用前请遵守 `common.md` 的 `/mes-api` 规范。
**重要性能护栏**：统计「某时间段人员投入最多 / 人天工时最多的前 N 个项目」时，**必须优先调用下方的服务端聚合统计接口**（如 `PersonnelDistribution/GetProjectPersonneDistributionStatisticsList`），**严禁在明细分页接口上连续翻页超过 2 页拉取上千条原始记录自己去重计数**！

## 1. 项目人力汇总、车间现场人力与能力对比

| 接口路径 | 方法 | 用途与常用筛选参数 |
| --- | --- | --- |
| `/mes-api/PersonnelDistribution/GetProjectPersonneDistributionStatisticsList` | POST | **【统计各项目投入人数/人天/工时排行的首选聚合接口 · 0.2秒级】** 请求体 `json` 传 `{"BeginTimeStart": "YYYY-MM-DD", "BeginTimeEnd": "YYYY-MM-DD"}`（可选 `DepartmentId`、`ProjectID`、`Type`：1内部/2外包）。直接返回按项目聚合好的并行数组：`projectList`（项目编码数组）、`userList`（对应项目去重总人数数组）、`dayList`（总人天数组）、`hourList`（总工时数组）。如需补全项目中文名，拿到前几名 `ProjectCode` 后再调一次 `/mes-api/ProjectInfo/GetListPaged?Oneself=false&page=1&limit=50` 匹配即可！ |
| `/mes-api/ProjectManpowerSummary/GetListPaged` | GET | 项目人力历史汇总分页查询（`page`, `limit`, `ProjectCode`）。 |
| `/mes-api/ProjectManpowerSummary/GetEntityByProjectId` | GET | 按 `projectId` 查询项目人力汇总详情。 |
| `/mes-api/ProjectManpowerSummary/GetManpowerDistribution` | GET | 人力分布汇总查询。 |
| `/mes-api/ProjectManpowerDetail/GetListPaged` | GET | 项目人力投入明细分页查询（支持 `ProjectCode`）。 |
| `/mes-api/ProjectManpower/GetListPaged` | GET | 项目人力统计视图分页查询（支持 `ProjectCode`）。 |
| `/mes-api/SceneManpower/GetListPaged` | GET | 生产现场人力分布视图分页查询。 |
| `/mes-api/PersonnelDistribution/GetListPaged` | GET | 数据中心人员分布明细分页查询（支持 `BeginTimeStart`, `BeginTimeEnd`, `EmpName`, `ProjectID`；仅用于查明细，统计排行请用上方的 `GetProjectPersonneDistributionStatisticsList`）。 |
| `/mes-api/PersonnelContrast/GetList` | GET | 员工技能/能力对比查询。 |

## 2. 数据中心 · 人员项目台账（跨月/跨日人员驻项矩阵）

| 接口路径 | 方法 | 用途与常用筛选参数 |
| --- | --- | --- |
| `/mes-api/PersonnelProjectLedger/GetDepartments` | GET | 获取人员项目台账可查询部门列表。 |
| `/mes-api/PersonnelProjectLedger/GetMonthlySummary` | POST | 按月份查询人员项目投入月度汇总。**请求体 `json` 必传起止日期**：`{"StartDate": "YYYY-MM-DD", "EndDate": "YYYY-MM-DD", "Page": 1, "PageSize": 50}`（可选 `DepartmentIds: []`）。 |
| `/mes-api/PersonnelProjectLedger/GetDailyMatrix` | POST | 查询人员每日所在项目矩阵明细（请求体格式同上，必传 `StartDate` 与 `EndDate`）。 |
| `/mes-api/PersonnelProjectLedger/GetProjectSummary` | POST | 按项目汇总投入参与人数（`participants`）与人天（`personDays`）统计。**请求体 `json` 必传起止日期与非空子级部门整数数组**：`{"StartDate": "YYYY-MM-DD", "EndDate": "YYYY-MM-DD", "DepartmentIds": [子级部门ID整数], "ByMonth": false, "Page": 1, "PageSize": 50}`（注意：`GetDepartments` 返回树顶层 `disabled: true` 的是公司节点不可选，必须提取其 `children` 中的子级部门 `id` 转为整数传入 `DepartmentIds`；若无需限定部门做全公司快速项目人数排行，直接用上方第 1 节的 `PersonnelDistribution/GetProjectPersonneDistributionStatisticsList` 更快！）。 |
| `/mes-api/PersonnelProjectLedger/GetProjectPeople` | POST | 查询指定项目的参与人员与天数明细（请求体必传 `StartDate`, `EndDate`, `ProjectCode` 或 `ProjectKey`）。 |

## 3. 项目产能与产能汇报统计

| 接口路径 | 方法 | 用途与常用筛选参数 |
| --- | --- | --- |
| `/mes-api/ProjectCapacity/GetListPaged` | GET | 项目产能记录分页查询（`page`, `limit`, `ProjectCode`）。 |
| `/mes-api/ProjectCapacity/GetProjectCapacityChart` | POST | 项目产能趋势图表数据。 |
| `/mes-api/CapacityReportStatistics/GetListPaged` | GET | 项目产能汇报统计分页查询（支持 `ProjectCode`）。 |
| `/mes-api/CapacityReportStatistics/GetCapacityStatisticsChart` | GET | 产能统计图表查询。 |

## 4. 任务报工、报工统计、异常工时与月度未报工

| 接口路径 | 方法 | 用途与常用筛选参数 |
| --- | --- | --- |
| `/mes-api/TaskReporting/GetPagedList` | GET | **【查某员工或某项目任务报工明细首选】** 常用 `params`：`page`, `limit`（`<= 100`）, **`TeamEmpName`**（填报员工准确姓名；**注意：该接口不识别 `EmpName` 或 `userId` 参数，必须传 `TeamEmpName`！**）, `DutyName`（负责人姓名）, **`ReportBeginTime`**（填报开始日期 `YYYY-MM-DD`）, **`ReportEndTime`**（填报结束日期 `YYYY-MM-DD`）, `ProjectCode`（项目编码）。查询员工报工前若姓名可能含同音字，请先调用 `employee_contact_lookup` 取得准确姓名再传入 `TeamEmpName`。 |
| `/mes-api/TaskReporting/GetListPaged` | GET | 原始报工记录分页查询。 |
| `/mes-api/ReportingStatistics/GetListPaged` | GET | 每日报工汇总统计分页查询。 |
| `/mes-api/ReportingStatisticsDepStaff/GetListPaged` | GET | 部门人员每日报工统计分页查询。 |
| `/mes-api/TaskReportStatistics/GetListPaged` | GET | 项目任务报工统计分页查询（支持 `ProjectCode`）。 |
| `/mes-api/TaskReportProduceStatistics/GetListPaged` | GET | 生产任务报工统计分页查询（支持 `ProjectCode`）。 |
| `/mes-api/TaskReportEvaluate/GetListPaged` | GET | 任务报工评分评价分页查询（支持 `ProjectCode`）。 |
| `/mes-api/TaskReportError/GetListPaged` | GET | 报工工时异常记录分页查询（支持 `ProjectCode`）。 |
| `/mes-api/MonthlyUnreportedReport/GetListPaged` | GET | 月度未报工统计报告查询。 |
