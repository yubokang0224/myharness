# 模块十：审批流程中心与企业组织、员工、岗位、车间日历基础档案

调用前请遵守 `common.md` 的 `/mes-api` 规范。严禁调用流程执行、用户改密、假期同步或调休写入接口。

## 1. 审批流程中心（审批表单、流转节点、待办任务与抄送）

| 接口路径 | 方法 | 用途与常用筛选参数 |
| --- | --- | --- |
| `/mes-api/WorkFlowForm/GetListPaged` | GET | 审批表单主表分页查询。常用 `params`：`page`, `limit`, `FormCode`（审批单号）, `Title`（审批标题）, `SendEmpName`（发起人姓名）, `DeptName`（发起部门）, `BusinessType`（业务类型）, `Status`（审批状态）, `Result`（审批结果）, `FinishTimeStart`, `FinishTimeEnd`。 |
| `/mes-api/WorkFlowForm/GetEntity/{id}` | GET | 按表单主键 `id` 查询审批单详情。 |
| `/mes-api/WorkFlowForm/GetFormFlowList/{id}/false` | GET | 按表单 `id` 查询完整审批节点流转轨迹与审批意见。 |
| `/mes-api/WorkFlow/GetListPaged` | GET | 审批流程节点记录分页查询（`page`, `limit`, `FormID`, `Title`, `Status`, `Result`）。 |
| `/mes-api/WorkFormTask/GetListPaged` | GET | 审批表单任务分页查询（`page`, `limit`, `FormID`, `FormCode`, `BusinessType`, `Status`；严禁调用 `ExecuteTaskAsync`）。 |
| `/mes-api/WorkFlowCC/GetListPaged` | GET | 审批流程抄送记录分页查询（`page`, `limit`）。 |
| `/mes-api/DefaultApprover/GetListPaged` | GET | 各业务流程默认审批人配置分页查询。 |
| `/mes-api/BusinessType/GetListPaged` | GET | 审批业务类型字典分页查询。 |

## 2. 企业组织架构、员工档案、岗位与车间字典

| 接口路径 | 方法 | 用途与常用筛选参数 |
| --- | --- | --- |
| `/mes-api/OU/GetTreeList` | GET | 企业公司与部门组织架构树查询。 |
| `/mes-api/OU/GetListPaged` | GET | 组织部门列表分页查询（`page`, `limit`）。 |
| `/mes-api/Employee/GetListPaged` | GET | 员工通讯录与基础档案分页查询。**重要**：按人名查找员工时优先使用内置工具 `employee_contact_lookup`（内置同音字与前后鼻音纠错）；若直接调本接口按姓名或工号检索，必须传 **`Keyword`**（`EmpName` 在该接口不生效），另有 `page`, `limit`, `DepartmentID`（部门编号）, `PositionID`, `Status`（`1`=在职）。 |
| `/mes-api/EmployeeOU/GetListPaged` | GET | 员工与部门归属关联分页查询（`KeyID`, `DepartmentID`, `CompanyID`）。 |
| `/mes-api/Position/GetListPaged` | GET | 岗位/职位字典分页查询。 |
| `/mes-api/WorkshopInfo/GetListPaged` | GET | 工厂车间档案配置分页查询。 |
| `/mes-api/WorkshopArea/GetListPaged` | GET | 车间作业区域划分分页查询（支持 `ProjectCode`）。 |
| `/mes-api/DataDictionary/GetListPaged` | GET | 系统通用数据字典分页查询。 |
| `/mes-api/DataDictionary/GetDicionaryList` | GET | 按 `parentName` 查询某类数据字典枚举项列表。 |

## 3. 工作日历假期、系统通知与巡检预览

| 接口路径 | 方法 | 用途与常用筛选参数 |
| --- | --- | --- |
| `/mes-api/Holiday/GetListPaged` | GET | 系统节假日与调休工作日历分页查询（严禁调用 `RestOrShift` 或 `SyncHoliday`）。 |
| `/mes-api/Holidays/GetWorkdayNext` | GET | 按 `date` 查询下一个工作日。 |
| `/mes-api/Notice/GetListPaged` | GET | 系统业务通知消息分页查询（`page`, `limit`）。 |
| `/mes-api/DailyInspection/Preview` | GET | 系统每日运行巡检摘要预览（`days=1`）。 |
