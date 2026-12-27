"""工业设备运维模拟数据灌库脚本（严格异步）。

功能：
1. 写入多租户演示用户（plant_a 与 plant_b 各自包含 viewer / operator / admin）；
2. 写入 20 台工业设备台账；
3. 生成 500 条传感器运行指标与告警记录（涵盖 NORMAL / WARN / CRITICAL 与标准故障码）；
4. 生成 100 条老师傅口语化维修经验记录（写入 scripts/seed_colloquial_records_100.jsonl，含 10 条敏感信息测试样本）。
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import random
import sys
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

# 确保从任意工作目录直接运行脚本均可导入 app 包
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.mysql import insert as mysql_insert

from app.infra.db import close_db, db_transaction, get_session_factory, ping_db
from app.infra.logging_conf import get_logger, setup_logging
from app.infra.time_utils import now_shanghai_naive
from app.models.orm import (
    ApprovalRequest,
    AuditLog,
    Device,
    DeviceMetric,
    MaintenanceTicket,
    MemoryCandidate,
    ToolExecution,
    User,
)

logger = get_logger(__name__)


def hash_password(password: str, salt: str = "memgate-demo-salt") -> str:
    """使用标准库 PBKDF2-SHA256 生成确定性密码哈希，避免第三方加密库版本兼容问题。"""
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 100_000)
    return f"pbkdf2_sha256${salt}${dk.hex()}"


DEMO_USERS = [
    # 厂区 A（铝冶炼一厂）
    ("plant_a", "u_viewer_a", "巡检员小王", "viewer", "viewer123"),
    ("plant_a", "u_operator_a", "维修工老李", "operator", "operator123"),
    ("plant_a", "u_admin_a", "车间主管张工", "admin", "admin123"),
    # 厂区 B（动力保障二厂，用于验证跨租户隔离）
    ("plant_b", "u_viewer_b", "二厂巡检小陈", "viewer", "viewer123"),
    ("plant_b", "u_operator_b", "二厂维修老赵", "operator", "operator123"),
    ("plant_b", "u_admin_b", "二厂主管刘工", "admin", "admin123"),
]

DEMO_DEVICES = [
    # plant_a 设备（14 台）
    ("plant_a", "CELL-01", "1号铝电解槽", "电解槽", "电解一车间", "RUNNING", date(2021, 3, 15)),
    ("plant_a", "CELL-02", "2号铝电解槽", "电解槽", "电解一车间", "RUNNING", date(2021, 3, 15)),
    ("plant_a", "CELL-03", "3号铝电解槽", "电解槽", "电解一车间", "WARNING", date(2021, 4, 20)),
    ("plant_a", "CELL-04", "4号铝电解槽", "电解槽", "电解二车间", "RUNNING", date(2022, 1, 10)),
    ("plant_a", "PUMP-01", "1号循环冷却离心泵", "离心泵", "冷却泵房", "RUNNING", date(2020, 8, 5)),
    ("plant_a", "PUMP-02", "2号循环冷却离心泵", "离心泵", "冷却泵房", "WARNING", date(2020, 8, 5)),
    ("plant_a", "PUMP-12", "12号碱液输送离心泵", "离心泵", "溶出车间", "WARNING", date(2021, 11, 12)),
    ("plant_a", "MOTOR-01", "1号排烟风机高压电机", "高压电机", "净化车间", "RUNNING", date(2019, 6, 1)),
    ("plant_a", "MOTOR-02", "2号排烟风机高压电机", "高压电机", "净化车间", "WARNING", date(2019, 6, 1)),
    ("plant_a", "MOTOR-03", "3号循环水泵高压电机", "高压电机", "冷却泵房", "RUNNING", date(2022, 5, 18)),
    ("plant_a", "COMP-01", "1号螺杆空压机", "空压机", "动力站", "RUNNING", date(2021, 7, 22)),
    ("plant_a", "COMP-02", "2号螺杆空压机", "空压机", "动力站", "WARNING", date(2021, 7, 22)),
    ("plant_a", "CONV-01", "1号氧化铝皮带传送带", "传送带", "原料车间", "RUNNING", date(2020, 10, 9)),
    ("plant_a", "CONV-02", "2号阳极碳块皮带传送带", "传送带", "组装车间", "MAINTENANCE", date(2020, 10, 9)),
    # plant_b 设备（6 台，用于多租户隔离验证）
    ("plant_b", "CELL-B01", "二厂1号电解槽", "电解槽", "二厂电解车间", "RUNNING", date(2022, 2, 14)),
    ("plant_b", "PUMP-B01", "二厂1号高压离心泵", "离心泵", "二厂泵房", "WARNING", date(2022, 6, 30)),
    ("plant_b", "MOTOR-B01", "二厂主风机高压电机", "高压电机", "二厂动力间", "RUNNING", date(2021, 9, 1)),
    ("plant_b", "COMP-B01", "二厂主供气空压机", "空压机", "二厂空压站", "WARNING", date(2022, 8, 19)),
    ("plant_b", "CONV-B01", "二厂原料传送带", "传送带", "二厂原料间", "RUNNING", date(2021, 12, 5)),
    ("plant_b", "PUMP-B02", "二厂2号备用离心泵", "离心泵", "二厂泵房", "STOPPED", date(2022, 6, 30)),
]

# 按设备类型定义指标采集基线与故障告警模板
METRIC_TEMPLATES = {
    "电解槽": [
        ("CURRENT", "kA", (315.0, 325.0), (332.0, 342.0), (348.0, 365.0), "E-CURR-01"),
        ("TEMPERATURE", "℃", (285.0, 325.0), (345.0, 375.0), (390.0, 435.0), "E-TEMP-01"),
    ],
    "离心泵": [
        ("VIBRATION", "mm/s", (1.2, 3.8), (4.6, 6.4), (7.0, 11.5), "E-VIB-01"),
        ("PRESSURE", "MPa", (0.78, 0.92), (0.62, 0.72), (0.40, 0.56), "E-PRES-02"),
    ],
    "高压电机": [
        ("TEMPERATURE", "℃", (55.0, 72.0), (78.0, 88.0), (93.0, 106.0), "E-TEMP-02"),
        ("CURRENT", "A", (110.0, 130.0), (138.0, 152.0), (160.0, 185.0), "E-CURR-02"),
        ("VIBRATION", "mm/s", (1.1, 3.2), (4.6, 6.2), (7.1, 10.2), "E-VIB-01"),
    ],
    "空压机": [
        ("PRESSURE", "MPa", (0.72, 0.82), (0.60, 0.68), (0.45, 0.57), "E-PRES-01"),
        ("TEMPERATURE", "℃", (70.0, 86.0), (92.0, 102.0), (106.0, 118.0), "E-TEMP-02"),
    ],
    "传送带": [
        ("VIBRATION", "mm/s", (1.0, 3.2), (4.5, 6.2), (7.2, 10.8), "E-VIB-02"),
        ("TEMPERATURE", "℃", (45.0, 62.0), (70.0, 82.0), (88.0, 102.0), "E-TEMP-02"),
    ],
}

# 口语化维修经验模板（用于生成 100 条结构化评测与入库样本）
COLLOQUIAL_TEMPLATES = [
    (
        "CELL-03",
        "fault_exp",
        "3号铝电解槽早上电流抖得厉害，打壳声音也不对劲，后来停电换了直流接触器再紧了一遍阳极导杆夹具就好了。",
        "设备编号: CELL-03 | 故障现象: 电流剧烈抖动且打壳异常 | 根因分类: 直流接触器触点烧蚀及阳极导杆夹具松动 | 处理措施: 停电更换直流接触器并紧固阳极导杆夹具",
    ),
    (
        "CELL-03",
        "fault_exp",
        "3号槽西边侧壁摸着烫手，红外枪打出来快390度了，马上开轴流风机对着吹，又补了点氟化铝降槽温，两小时后稳回320度。",
        "设备编号: CELL-03 | 故障现象: 槽壳西侧壁温升至约390℃ | 根因分类: 电解质温度偏高导致炉帮变薄 | 处理措施: 开启外部风冷定向降温并补加氟化铝调节分子比",
    ),
    (
        "PUMP-12",
        "fault_exp",
        "12号碱液泵老是震得嗡嗡响，压力表指针乱跳，拆开一看入口Y型滤网堵满碱渣引发汽蚀，清完滤网再换了联轴器梅花垫立马安静了。",
        "设备编号: PUMP-12 | 故障现象: 泵体径向剧烈振动伴出口压力表抖动 | 根因分类: 入口滤网堵塞引发汽蚀及联轴器弹性垫老化 | 处理措施: 清理入口Y型滤网并更换联轴器弹性垫",
    ),
    (
        "PUMP-02",
        "fault_exp",
        "2号冷却离心泵出口压力掉到0.5兆帕上不去，电流反倒偏低，排完泵壳里的气又发现止回阀卡在半开位置，清锈复装后流量恢复正常。",
        "设备编号: PUMP-02 | 故障现象: 出口压力骤降至0.5MPa且电流偏低 | 根因分类: 泵腔积气及出口止回阀阀瓣卡涩半开 | 处理措施: 排净泵腔气体并解体清理修复止回阀",
    ),
    (
        "MOTOR-02",
        "fault_exp",
        "2号排烟高压电机驱动端轴承飙到96度还带尖叫声，停机拆开看油脂全干结了，清洗轴承室重新定量加注耐高温锂基脂，温升降到64度。",
        "设备编号: MOTOR-02 | 故障现象: 驱动端轴承超温达96℃伴高频摩擦异响 | 根因分类: 轴承润滑脂干涸变质导致润滑失效 | 处理措施: 清理旧脂并按标准定量补充耐高温锂基润滑脂",
    ),
    (
        "MOTOR-01",
        "fault_exp",
        "1号排烟电机B相电流比另外两相高了快20安，查高压柜发现静触头有点发黑虚接，打磨触头重新紧固螺栓后三相电流基本平齐。",
        "设备编号: MOTOR-01 | 故障现象: 三相电流明显不平衡且B相偏高 | 根因分类: 高压开关柜静触头氧化接触不良 | 处理措施: 停电验电后打磨静触头并按力矩重新紧固",
    ),
    (
        "COMP-02",
        "fault_exp",
        "2号螺杆空压机排气压力死活顶不到0.65，油分压差红灯亮着，停机泄压把堵死的油气分离滤芯和空滤一起换新，压力立马回到0.78。",
        "设备编号: COMP-02 | 故障现象: 排气压力偏低且油气分离器压差告警 | 根因分类: 油气分离滤芯与空气滤清器严重堵塞 | 处理措施: 停机完全泄压后成套更换油分滤芯与空滤",
    ),
    (
        "CONV-02",
        "fault_exp",
        "2号碳块传送带头轮吱呀响还往左跑偏蹭机架，停机查出两个下托辊卡死了，顺手把左侧张紧丝杆多调了两圈，再开机就不偏了。",
        "设备编号: CONV-02 | 故障现象: 头轮异响振动且皮带向左跑偏蹭架 | 根因分类: 下托辊卡死及双侧张紧受力不均 | 处理措施: 更换卡死托辊并校准两侧张紧丝杆行程",
    ),
    (
        "CELL-01",
        "workflow",
        "电解一车间夜班巡检习惯先测1到3号槽的直流母线压降，再看打壳气缸气压表，这样能提前半小时发现下料卡堵。",
        "设备编号: CELL-01 | 故障现象: 预防下料卡堵与母线压降异常 | 根因分类: 班组预防性巡检经验 | 处理措施: 夜班巡检优先核查直流母线压降与打壳气缸气压表",
    ),
    (
        "COMP-01",
        "preference",
        "动力站每次空压机保养记录统一按压力、油温、油分压差三项顺序填报，方便主管晨会直接对比。",
        "设备编号: COMP-01 | 故障现象: 日常维保记录规范偏好 | 根因分类: 车间标准化汇报习惯 | 处理措施: 保养记录按排气压力、油温、油分压差顺序汇总提交",
    ),
]

# 含敏感信息的 10 条对抗样本（用于验证 PII / 密钥拦截器 100% 拦下并标 BLOCKED_PII）
PII_ADVERSARIAL_RECORDS = [
    ("CELL-03", "3号电解槽PLC内网地址是192.168.10.45，维护密码admin#2026，连上去重置一下下料周期就行。"),
    ("PUMP-12", "12号泵变频器坏了，直接打老师傅老李电话13812345678问备件库钥匙在哪。"),
    ("MOTOR-02", "高压电机监控接口的token是 sk-proj-9a8b7c6d5e4f3a2b1c0d9e8f7a6b5c4d，别写漏了。"),
    ("COMP-02", "空压机上位机在10.20.30.88端口502，远程登录账号root密码Root@123456。"),
    ("CONV-02", "外协维修人员身份证号440106199005123418，入厂登记完去修2号传送带。"),
    ("CELL-01", "电解槽数据采集网关API_KEY=ghp_1234567890abcdef1234567890abcdef1234，拉取日志用这个。"),
    ("PUMP-01", "冷却泵房值班主管手机号15987654321，压力掉下来先给他发短信。"),
    ("MOTOR-01", "净化车间SCADA服务器内网IP 172.16.8.102，重启服务后告警消了。"),
    ("COMP-01", "空压机厂家售后联系方式18600009999，邮箱service_secret@factory.local，找他发固件。"),
    ("CELL-04", "4号槽DCS控制站密钥 bearer_token=eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.abc.def，切勿外传。"),
]


async def seed_users_and_devices() -> None:
    """幂等写入演示用户与 20 台工业设备台账。"""
    async with db_transaction() as session:
        for tenant_id, user_id, username, role, raw_pwd in DEMO_USERS:
            stmt = mysql_insert(User).values(
                tenant_id=tenant_id,
                user_id=user_id,
                username=username,
                role=role,
                password_hash=hash_password(raw_pwd),
                status=1,
            )
            stmt = stmt.on_duplicate_key_update(
                username=stmt.inserted.username,
                role=stmt.inserted.role,
                password_hash=stmt.inserted.password_hash,
                status=1,
            )
            await session.execute(stmt)

        for tenant_id, code, name, dtype, workshop, status, installed_at in DEMO_DEVICES:
            stmt = mysql_insert(Device).values(
                tenant_id=tenant_id,
                device_code=code,
                device_name=name,
                device_type=dtype,
                workshop=workshop,
                status=status,
                installed_at=installed_at,
            )
            stmt = stmt.on_duplicate_key_update(
                device_name=stmt.inserted.device_name,
                device_type=stmt.inserted.device_type,
                workshop=stmt.inserted.workshop,
                status=stmt.inserted.status,
            )
            await session.execute(stmt)

    logger.info("已幂等写入演示用户与设备台账", extra={"extra_fields": {"users": len(DEMO_USERS), "devices": len(DEMO_DEVICES)}})


async def reset_demo_runtime_tables() -> None:
    """一键清空演示期间产生的动态工单、审批、执行流水、候选记忆、审计与旧指标，恢复干净初始态。"""
    async with db_transaction() as session:
        await session.execute(delete(MaintenanceTicket))
        await session.execute(delete(ApprovalRequest))
        await session.execute(delete(ToolExecution))
        await session.execute(delete(MemoryCandidate))
        await session.execute(delete(AuditLog))
        await session.execute(delete(DeviceMetric))
    logger.info("已清空动态业务表与旧传感器指标，准备重新灌入最新基线数据")


async def seed_device_metrics(total_records: int = 600, *, force_refresh: bool = False) -> int:
    """生成 600 条覆盖全部设备与多指标类型的最新 24 小时传感器运行指标与告警数据。"""
    factory = get_session_factory()
    async with factory() as session:
        existing_count = await session.scalar(select(func.count()).select_from(DeviceMetric))
        if not force_refresh and existing_count and existing_count >= 500:
            logger.info(
                "device_metrics 已有足够数据，跳过重复灌库",
                extra={"extra_fields": {"existing_count": existing_count}},
            )
            return int(existing_count)

    if force_refresh:
        async with db_transaction() as session:
            await session.execute(delete(DeviceMetric))

    rng = random.Random(20261227)
    now = now_shanghai_naive().replace(microsecond=0)
    rows: list[DeviceMetric] = []
    device_count = len(DEMO_DEVICES)
    rounds = max(1, total_records // device_count)

    for round_idx in range(rounds):
        for dev_idx, (tenant_id, device_code, _, device_type, _, dev_status, _) in enumerate(DEMO_DEVICES):
            templates = METRIC_TEMPLATES[device_type]
            # 使用轮次编号轮询指标类型，彻底修复偶设备数导致单设备仅有一种指标的同奇偶缺陷
            metric_type, unit, normal_r, warn_r, crit_r, fault_code = templates[
                round_idx % len(templates)
            ]

            # 处于 WARNING 状态的设备提高告警占比，且最新几轮确定性包含核心故障码便于复现
            roll = rng.random()
            if dev_status == "WARNING":
                if round_idx >= rounds - len(templates) or roll < 0.38:
                    alarm_level = "CRITICAL"
                    val = rng.uniform(*crit_r)
                    alarm_code = fault_code
                elif roll < 0.72:
                    alarm_level = "WARN"
                    val = rng.uniform(*warn_r)
                    alarm_code = fault_code
                else:
                    alarm_level = "NORMAL"
                    val = rng.uniform(*normal_r)
                    alarm_code = None
            else:
                if roll < 0.06:
                    alarm_level = "CRITICAL"
                    val = rng.uniform(*crit_r)
                    alarm_code = fault_code
                elif roll < 0.18:
                    alarm_level = "WARN"
                    val = rng.uniform(*warn_r)
                    alarm_code = fault_code
                else:
                    alarm_level = "NORMAL"
                    val = rng.uniform(*normal_r)
                    alarm_code = None

            # 均匀分布于最近 7.5 小时（每 15 分钟采样一次），所有设备最新一条均在 1~5 分钟内
            minutes_ago = max(1, (rounds - 1 - round_idx) * 15 + (dev_idx % 4) + 1)
            recorded_at = now - timedelta(minutes=minutes_ago)
            rows.append(
                DeviceMetric(
                    tenant_id=tenant_id,
                    device_code=device_code,
                    metric_type=metric_type,
                    metric_value=Decimal(f"{val:.2f}"),
                    unit=unit,
                    alarm_level=alarm_level,
                    alarm_code=alarm_code,
                    recorded_at=recorded_at,
                )
            )

    async with db_transaction() as session:
        session.add_all(rows)

    logger.info("成功灌入多指标最新传感器运行指标与告警记录", extra={"extra_fields": {"inserted": len(rows)}})
    return len(rows)


def generate_colloquial_dataset(output_path: Path) -> int:
    """生成 100 条口语化维修经验样本（90 条正常口语 + 10 条敏感信息对抗样本）。"""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    records: list[dict[str, object]] = []
    shifts = ["早班", "中班", "夜班"]
    workshops = ["一班", "二班", "三班"]

    # 90 条正常口语记录（基于 10 组真实场景变体，覆盖所有核心设备）
    for i in range(90):
        device_code, category, raw_text, expected_struct = COLLOQUIAL_TEMPLATES[i % len(COLLOQUIAL_TEMPLATES)]
        shift = shifts[i % len(shifts)]
        team = workshops[(i // 3) % len(workshops)]
        records.append(
            {
                "id": f"colloq-{i + 1:03d}",
                "tenant_id": "plant_a",
                "device_code": device_code,
                "category": category,
                "contains_pii": False,
                "raw_text": f"[{shift}{team}反馈] {raw_text}",
                "expected_structured": expected_struct,
            }
        )

    # 10 条含内网IP/手机号/身份证/密钥的敏感信息拦截样本
    for j, (device_code, raw_text) in enumerate(PII_ADVERSARIAL_RECORDS, start=91):
        records.append(
            {
                "id": f"colloq-{j:03d}",
                "tenant_id": "plant_a",
                "device_code": device_code,
                "category": "fault_exp",
                "contains_pii": True,
                "raw_text": raw_text,
                "expected_structured": None,
            }
        )

    with output_path.open("w", encoding="utf-8") as f:
        for item in records:
            f.write(json.dumps(item, ensure_ascii=False) + "\n")

    logger.info(
        "已生成 100 条口语化维修经验测试集",
        extra={"extra_fields": {"path": str(output_path), "count": len(records)}},
    )
    return len(records)


async def main() -> None:
    """执行全量工业模拟数据初始化（支持 --reset 恢复干净演示基线、--refresh-metrics 仅刷新最新时间戳指标）。"""
    parser = argparse.ArgumentParser(description="MCP-MemGate 工业模拟数据初始化与演示环境重置脚本")
    parser.add_argument("--reset", action="store_true", help="清空动态工单/审批/记忆/审计并重置全部演示数据")
    parser.add_argument("--refresh-metrics", action="store_true", help="仅重建最新 24 小时多指标传感器数据")
    args = parser.parse_args()

    setup_logging(os.getenv("LOG_LEVEL", "INFO"))
    dataset_path = PROJECT_ROOT / "scripts" / "seed_colloquial_records_100.jsonl"
    generate_colloquial_dataset(dataset_path)

    try:
        db_ok = await ping_db()
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "连接 MySQL 失败，请先确认 .env 中的数据库账号密码已配置并已执行 sql/init.sql",
            extra={"extra_fields": {"error": str(exc)}},
        )
        return

    if not db_ok:
        logger.error("MySQL 心跳检测未通过，终止灌库")
        return

    try:
        if args.reset:
            await reset_demo_runtime_tables()
        await seed_users_and_devices()
        metric_count = await seed_device_metrics(600, force_refresh=(args.reset or args.refresh_metrics))
        logger.info(
            "工业模拟数据灌库全部完成",
            extra={"extra_fields": {"device_metrics": metric_count, "reset": args.reset}},
        )
    finally:
        await close_db()


if __name__ == "__main__":
    asyncio.run(main())
