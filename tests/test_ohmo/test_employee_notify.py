# -*- coding: utf-8 -*-
"""员工通讯录同音解析与单次确认一步受控通知工具单元测试。"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from openharness.tools import create_default_tool_registry
from openharness.tools.base import ToolExecutionContext
from openharness.tools import employee_notify_tool as notify_mod
from openharness.tools.employee_notify_tool import (
    EmployeeContactLookupInput,
    EmployeeContactLookupTool,
    EmployeeNotifyInput,
    EmployeeNotifyTool,
    _parse_employee_row,
)


def _seed_sample_directory() -> None:
    """注入测试用制造执行系统在职员工样本（覆盖同音字、同名不同部门、无邮箱员工与数字员工过滤）。"""
    raw_rows: list[dict[str, Any]] = [
        {
            "id": "emp-001",
            "empCode": "HS1001",
            "empName": "夏夫胜",
            "departmentName": "采购中心",
            "positionName": "采购主管",
            "email": "xiafusheng@hsjm.com",
            "mobilePhone": "13800001001",
            "status": 1,
        },
        {
            "id": "emp-002",
            "empCode": "HS1002",
            "empName": "张伟",
            "departmentName": "电气工程部",
            "positionName": "电气工程师",
            "email": "zhangwei_elec@hsjm.com",
            "mobilePhone": "13800001002",
            "status": 1,
        },
        {
            "id": "emp-003",
            "empCode": "HS1003",
            "empName": "张伟",
            "departmentName": "机械装配部",
            "positionName": "装配班长",
            "email": "",
            "mobilePhone": "13800001003",
            "status": 1,
        },
        {
            "id": "emp-ai",
            "empCode": "AI0001",
            "empName": "小明",
            "functionCode": "DigitalEmployee",
            "email": "xiaoming.ai@hj-robot.com",
            "mobilePhone": "19900002026",
            "status": 1,
        },
        {
            "id": "emp-999",
            "empCode": "HS9999",
            "empName": "已离职员工",
            "departmentName": "行政部",
            "email": "left@hsjm.com",
            "mobilePhone": "13800009999",
            "status": 0,
        },
    ]
    records = [r for row in raw_rows if (r := _parse_employee_row(row)) is not None]
    notify_mod._cached_employees = records
    notify_mod._cached_by_id = {r.emp_id: r for r in records}
    notify_mod._directory_expires_at = time.monotonic() + 600.0
    notify_mod._recent_lookup_traces.clear()
    notify_mod._recent_sent_keys.clear()


def test_tools_registered_in_default_registry() -> None:
    """确认两个新内置工具已正确挂载至默认工具注册表。"""
    reg = create_default_tool_registry()
    names = {t.name for t in reg.list_tools()}
    assert "employee_contact_lookup" in names
    assert "employee_notify" in names


def test_csharp_api_wrapped_false_success_is_rejected() -> None:
    """确认后端异常过滤器返回的 HTTP 200 + isSuccess=false 会被准确识别为失败而非误判成功。"""
    fake_200_fail = httpx.Response(
        200,
        json={"httpStatusCode": 200, "isSuccess": False, "errorMessage": "出现异常,请稍后重试"},
    )
    ok, err = notify_mod._is_csharp_api_ok(fake_200_fail)
    assert ok is False
    assert "出现异常" in err

    real_ok = httpx.Response(200, json={"success": True, "message": "邮件发送成功"})
    ok2, err2 = notify_mod._is_csharp_api_ok(real_ok)
    assert ok2 is True
    assert err2 == ""


@pytest.mark.asyncio
async def test_homophone_lookup_and_privacy_masking(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """验证语音识别同音错字自动纠错、数字员工与离职人员过滤以及隐私字段脱敏。"""
    _seed_sample_directory()
    monkeypatch.setattr(
        notify_mod,
        "_resolve_enabled_dingtalk_bot",
        lambda: {"name": "default", "client_id": "cid", "client_secret": "sec", "robot_code": "cid"},
    )
    tool = EmployeeContactLookupTool()
    ctx = ToolExecutionContext(cwd=tmp_path)

    res = await tool.execute(EmployeeContactLookupInput(query="夏夫生"), ctx)
    assert not res.is_error
    payload = json.loads(res.output)
    assert payload["status"] == "unique_match"
    assert payload["match_mode"] == "homophone"
    card = payload["candidates"][0]
    assert card["emp_id"] == "emp-001"
    assert card["emp_name"] == "夏夫胜"
    assert card["email_ready"] is True
    assert card["dingtalk_ready"] is True
    assert card["masked_email"] == "x***g@hsjm.com"
    assert "13800001001" not in res.output

    # 离职人员与数字员工虚拟档案均不应作为收件人被检索出
    res_left = await tool.execute(EmployeeContactLookupInput(query="已离职员工"), ctx)
    assert json.loads(res_left.output)["status"] == "not_found"
    res_ai = await tool.execute(EmployeeContactLookupInput(query="小明"), ctx)
    assert json.loads(res_ai.output)["status"] == "not_found"


@pytest.mark.asyncio
async def test_ambiguous_name_and_department_disambiguation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """验证同名员工返回多候选消歧，携带部门条件后唯一定位。"""
    _seed_sample_directory()
    monkeypatch.setattr(notify_mod, "_resolve_enabled_dingtalk_bot", lambda: None)
    tool = EmployeeContactLookupTool()
    ctx = ToolExecutionContext(cwd=tmp_path)

    res_amb = await tool.execute(EmployeeContactLookupInput(query="张伟"), ctx)
    data_amb = json.loads(res_amb.output)
    assert data_amb["status"] == "ambiguous_matches"
    assert len(data_amb["candidates"]) == 2

    res_elec = await tool.execute(
        EmployeeContactLookupInput(query="张伟", department="电气"), ctx
    )
    data_elec = json.loads(res_elec.output)
    assert data_elec["status"] == "unique_match"
    assert data_elec["candidates"][0]["emp_id"] == "emp-002"


@pytest.mark.asyncio
async def test_single_confirm_direct_send_and_same_turn_lookup_guard(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """验证刚检索收件人的同轮抢跑拦截、用户单次确认后一步直接发送、缺邮箱拦截及重复点击幂等保护。"""
    _seed_sample_directory()
    monkeypatch.setattr(
        notify_mod,
        "_resolve_enabled_dingtalk_bot",
        lambda: {"name": "default", "client_id": "cid", "client_secret": "sec", "robot_code": "cid"},
    )
    monkeypatch.setattr(notify_mod, "get_data_dir", lambda: tmp_path)

    sent_records: list[tuple[str, str]] = []

    async def _fake_dingtalk(recipients: list[Any], *, title: str, content: str, sender_agent: str) -> dict[str, Any]:
        sent_records.append(("dingtalk", recipients[0].emp_id))
        return {"channel": "dingtalk", "delivered_count": len(recipients)}

    async def _fake_email(
        recipients: list[Any],
        cc_recipients: list[Any],
        *,
        title: str,
        content: str,
        sender_agent: str,
        metadata: Any = None,
    ) -> dict[str, Any]:
        sent_records.append(("email", recipients[0].emp_id))
        return {"channel": "email", "to_count": len(recipients), "cc_count": len(cc_recipients)}

    monkeypatch.setattr(notify_mod, "_send_dingtalk_oto_card", _fake_dingtalk)
    monkeypatch.setattr(notify_mod, "_send_enterprise_email", _fake_email)

    lookup_tool = EmployeeContactLookupTool()
    notify_tool = EmployeeNotifyTool()
    ctx = ToolExecutionContext(cwd=tmp_path, metadata={"active_agent_name": "小明"})

    # 1. 第一轮（trace-turn-001）查收件人，若大模型未等用户确认就在同轮直接调 employee_notify，必须拦截
    current_trace = {"id": "trace-turn-001"}
    monkeypatch.setattr(notify_mod, "get_trace_id", lambda: current_trace["id"])
    await lookup_tool.execute(EmployeeContactLookupInput(query="夏夫胜"), ctx)

    res_same_turn = await notify_tool.execute(
        EmployeeNotifyInput(
            channel="email",
            recipient_emp_ids=["emp-001"],
            title="采购订单交期提醒",
            content="请跟进明日到货物料清单。",
        ),
        ctx,
    )
    assert res_same_turn.is_error
    assert "禁止在刚检索收件人的同一轮直接外发通知" in res_same_turn.output
    assert len(sent_records) == 0

    # 2. 用户确认后的下一轮（trace-turn-002）：无需草稿编号，一步直接发送成功
    current_trace["id"] = "trace-turn-002"

    # 先验证给未登记邮箱员工发邮件会友好报错
    res_no_mail = await notify_tool.execute(
        EmployeeNotifyInput(
            channel="email",
            recipient_emp_ids=["emp-003"],
            title="工单催办",
            content="请尽快确认装配进度",
        ),
        ctx,
    )
    assert res_no_mail.is_error
    assert "未登记有效邮箱" in res_no_mail.output

    # 给 emp-001 一步直发双通道成功
    res_send = await notify_tool.execute(
        EmployeeNotifyInput(
            channel="both",
            recipient_emp_ids=["emp-001"],
            cc_emp_ids=["emp-002"],
            title="采购订单交期提醒",
            content="请跟进明日到货物料清单。",
        ),
        ctx,
    )
    assert not res_send.is_error
    send_data = json.loads(res_send.output)
    assert send_data["stage"] == "sent"
    assert ("dingtalk", "emp-001") in sent_records
    assert ("email", "emp-001") in sent_records

    audit_file = tmp_path / "notifications" / "audit.jsonl"
    assert audit_file.is_file()
    audit_entry = json.loads(audit_file.read_text(encoding="utf-8").strip())
    assert audit_entry["agent_name"] == "小明"

    # 3. 短时间内相同内容重复触发保持幂等，不重复发送
    res_dup = await notify_tool.execute(
        EmployeeNotifyInput(
            channel="both",
            recipient_emp_ids=["emp-001"],
            cc_emp_ids=["emp-002"],
            title="采购订单交期提醒",
            content="请跟进明日到货物料清单。",
        ),
        ctx,
    )
    assert not res_dup.is_error
    assert json.loads(res_dup.output)["stage"] == "already_sent"
    assert len(sent_records) == 2
