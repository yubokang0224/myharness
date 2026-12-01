---
name: employee-notify
description: 向公司员工发送企业邮件或钉钉单聊提醒，自动从制造执行系统在职档案查找收件人邮箱与钉钉状态（支持语音同音字纠错与重名消歧），并执行先生成草稿确认、下一轮确认后发出的受控发送流程。用于用户下达“给某人发邮件、发钉钉、发消息提醒、通知某人并抄送某人”等指令。
---

# 员工邮件与钉钉受控通知

通过内置工具 `employee_contact_lookup` 与 `employee_notify` 完成收件人通讯录检索、消歧与两阶段确认发送，无需向用户索要员工邮箱地址、手机号或钉钉账号。

## 1. 检索与消歧收件人（必选前置步骤）

发送任何通知前，先调用 `employee_contact_lookup` 查找主收件人（如有抄送人，同样先检索抄送人）：

- `query`：传入用户给出的员工姓名或工号（工具内置无声调拼音同音匹配，可自动兼容语音识别同音错字）。
- `department`：当用户提及部门、班组或岗位（如“采购部”“电气”“装配”）时一并传入，用于辅助消歧。

按返回 `status` 处理：
1. `not_found`：如实说明在职员工档案中未找到匹配人员，请用户核对姓名或工号。
2. `ambiguous_matches`：存在重名或同音候选人时，列出各候选人的姓名、工号与部门请用户指定，**严禁擅自盲选收件人**。
3. `unique_match`：使用唯一定位候选人的 `emp_id` 进入草稿准备阶段；若 `match_mode` 为 `"homophone"`（同音字纠错），在向用户确认草稿时一并说明校正后的准确姓名。

## 2. 校验渠道与生成待确认草稿（`action="prepare"`）

根据用户指令与候选人通讯就绪状态确定 `channel`：
- 用户明确要求发钉钉：`channel="dingtalk"`（需候选人 `dingtalk_ready=true`）。
- 用户明确要求发邮件：`channel="email"`（需候选人 `email_ready=true`；若为 `false`，说明该员工档案未登记邮箱，如 `dingtalk_ready=true` 可询问是否改发钉钉提醒）。
- 用户要求邮件与钉钉同时通知：`channel="both"`。
- 用户仅说“通知/提醒某人”而未指定渠道：若 `dingtalk_ready=true` 优先选用 `"dingtalk"`，否则若 `email_ready=true` 选用 `"email"`。

整理通知内容后调用 `employee_notify`：
- `action`: `"prepare"`
- `channel`: `"dingtalk"` | `"email"` | `"both"`
- `recipient_emp_ids`: 主收件人 `emp_id` 字符串列表（来自 `employee_contact_lookup` 返回值，严禁猜测或传姓名）
- `cc_emp_ids`: 可选，邮件抄送人 `emp_id` 字符串列表
- `title`: 简明提炼的通知标题或邮件主题
- `content`: 忠实反映用户提醒事项的正文内容（若结合了前序查询到的真实业务单据，如实填入单号与关键明细）

## 3. 人工确认与跨轮次正式发送（`action="send"`）

1. `prepare` 成功后会返回 `draft_id`（此时消息尚未发出）。向用户清晰说明**收件人姓名与部门（含抄送人）、发送渠道、标题与正文内容**，询问是否确认发送。
2. **严禁在调用 `prepare` 的同一轮对话中直接调用 `send`**（底层设有跨轮次请求安全锁，同轮调用会被直接拦截）。
3. 当用户在下一轮明确表示同意（如“确认”“发送吧”“可以”“没问题”）时，调用 `employee_notify` 传入 `action="send"` 与上一轮返回的 `draft_id` 执行正式发送，并如实反馈发送结果。
4. 若用户要求修改标题、正文、渠道或更换收件人，按修改后的参数重新调用 `action="prepare"` 生成新草稿并再次请用户确认。
