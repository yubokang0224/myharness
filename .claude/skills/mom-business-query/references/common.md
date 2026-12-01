# 制造业务通用请求与返回规范

## 1. 请求格式规范

- **统一路径前缀**：`/mes-api/<控制器路由>/<动作名>`
- **自动角色鉴权**：**无需**在 `headers` 中传 `Authorization`，网关自动根据当前数字员工身份登录制造执行系统并附加有效角色令牌与 `Accept-Login-Type: PC`。

## 2. 全模块“查询全公司权限范围”关键布尔参数提示

部分查询接口默认带有“仅查当前登录账号本人”的布尔开关，数字员工按授权范围查询业务数据时请显式传 `false`：

| 模块与接口 | 需显式传 `false` 的参数 |
| --- | --- |
| 项目查询（`ProjectInfo/*`） | `Oneself: false` |
| 考勤打卡（`EmpAttendanceRecords/*`） | `OnlyOneself: false` |
| 员工请假（`EmpLeaveRecord/*`） | `OnlyOneself: false` |
| 加班记录（`AfterOvertimeRecords/*`） | `OnlyOneself: false` |
| 财务发票（`InvoiceMain/*`） | `IsOwn: false` |
| 质量检验（`QualityInspectionRecord/*`） | `IsMySelf: false` |
| 质检待入库（`QualityPendingStorage/*`） | `OnlyMine: false` |

## 3. 常见返回数据结构

1. **标准分页结构**（绝大多数 `GetListPaged`）：
   ```json
   {
     "total": 516,
     "data": [ ... ]
   }
   ```
2. **标准业务包裹结构**（部分详情、看板、统计接口）：
   ```json
   {
     "httpStatusCode": 200,
     "isSuccess": true,
     "backResult": { ... },
     "errorMessage": null
   }
   ```

## 4. 只读红线

默认 `page=1`、`limit=20`（语音场景建议 `limit=10`），上限不超过 `limit=100`。严禁调用任何包含新增、修改、删除、审批、纠正、同步、重算、导入、推送、开工完工流转副作用的路由。
