# 模块九：人事考勤打卡、排班班次、请假加班与外包人力管理

调用前请遵守 `common.md` 的 `/mes-api` 规范。查询全员或部门考勤/请假/加班时务必传 `OnlyOneself=false`；严禁调用同步考勤组或自动生成排班等写操作。

## 1. 员工考勤打卡、迟到早退统计与单日缺卡记录

| 接口路径 | 方法 | 用途与常用筛选参数 |
| --- | --- | --- |
| `/mes-api/EmpAttendanceRecords/GetListPaged` | GET | **员工考勤打卡及迟到/早退/旷工统计主力接口**。查询全员时**必传 `OnlyOneself=false`**。按打卡结果精准筛选必传 `TimeResult`：迟到传 `TimeResult=Late`、早退传 `TimeResult=Early`、旷工传 `TimeResult=Absenteeism`、外勤传 `TimeResult=Off-site`、正常传 `TimeResult=Normal`；按日期区间传 `WorkDateTimeStart=YYYY-MM-DD` 与 `WorkDateTimeEnd=YYYY-MM-DD`；若需区分上下班，**`CheckType` 只能传英文 `OnDuty` 或 `OffDuty`（严禁传中文“上班”或“下班”，查迟到时可直接省略 `CheckType`）**；其余可选参数：`EmpName`、`EmpID`、`DeptId`、`WorkDate`、`page=1`、`limit=50`。**注意：统计迟到/早退人员时必须直接带上 `TimeResult=Late`（或 `Early`），一跳即可返回全部迟到记录，严禁不带 `TimeResult` 拉取全量打卡流水！** |
| `/mes-api/EmpAttendanceRecords/GetAbnormalListPaged` | GET | **单日未打卡（缺卡）人员查询接口**（不是查迟到！）。**必填单日参数 `WorkDate=YYYY-MM-DD`**（源码未做空值保护，不传 `WorkDate` 会直接报 500 错误），并传 `OnlyOneself=false`。统计某时间段迟到或早退请一律使用上方的 `GetListPaged` + `TimeResult=Late/Early`！ |
| `/mes-api/AttendanceCardReplacementRecords/GetListPaged` | GET | 员工考勤补卡申请记录分页查询（`page`, `limit`）。 |

## 2. 员工请假记录与加班记录

| 接口路径 | 方法 | 用途与常用筛选参数 |
| --- | --- | --- |
| `/mes-api/EmpLeaveRecord/GetListPaged` | GET | 员工请假主表分页查询。常用 `params`：`page`, `limit`, `EmpName`（员工姓名）, `EmpID`, `DeptId`, `WorkDate`, `StartTimeStart`, `StartTimeEnd`, `EndTimeStart`, `EndTimeEnd`, `OnlyOneself=false`。 |
| `/mes-api/EmpLeaveRecordDetail/GetListPaged` | GET | 员工请假每日拆分明细分页查询。 |
| `/mes-api/AfterOvertimeRecords/GetListPaged` | GET | 员工加班审批记录分页查询。常用 `params`：`page`, `limit`, `EmpName`, `EmpID`, `DeptId`, `Title`, `ApprovalNo`, `StartTimeStart`, `StartTimeEnd`, `OnlyOneself=false`。 |
| `/mes-api/InvalidWorkingHours/GetListPaged` | GET | 无效工时记录分页查询。 |

## 3. 员工排班表、考勤班次与考勤组

| 接口路径 | 方法 | 用途与常用筛选参数 |
| --- | --- | --- |
| `/mes-api/EmployeeSchedules/GetListPaged` | GET | 员工排班计划分页查询（`page`, `limit`，严禁调用 `GenerateSchedules`）。 |
| `/mes-api/AttendanceClasses/GetListPaged` | GET | 考勤班次时间规则字典分页查询。 |
| `/mes-api/AttendanceGroup/GetListPaged` | GET | 考勤组配置分页查询（严禁调用 `SyncAttendanceGroup*`）。 |
| `/mes-api/AttendanceGroupUser/GetListPaged` | GET | 考勤组关联人员名单分页查询。 |

## 4. 外包人员档案与外包考勤工时核对

| 接口路径 | 方法 | 用途与常用筛选参数 |
| --- | --- | --- |
| `/mes-api/OutsourcedPersonnel/GetListPaged` | GET | 外包/劳务人员主档案分页查询（`page`, `limit`）。 |
| `/mes-api/OutsourcedRecord/GetListPaged` | GET | 外包人员考勤与驻项记录分页查询。常用 `params`：`page`, `limit`, `Name`（外包人员姓名）, `ProjectCode`（关联项目编码）, `FunctionName`（工种职能）, `BelongingCompanyName`（所属劳务公司）, `RecordTimeStart`, `RecordTimeEnd`。 |
| `/mes-api/OutsourcedRecord/GetListPagedDiffRecord` | GET | 外包考勤与报工工时差异异常核对分页查询。 |
