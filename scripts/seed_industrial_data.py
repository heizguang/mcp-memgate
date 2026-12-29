"""工业设备运维模拟数据灌库脚本（严格异步）。

功能：
1. 写入多租户演示用户（plant_a 与 plant_b 各自包含 viewer / operator / admin）；
2. 写入 20 台工业设备台账；
3. 生成 500 条传感器运行指标与告警记录（涵盖 NORMAL / WARN / CRITICAL 与标准故障码）；
4. 生成 200 条老师傅口语化维修经验记录（写入 scripts/seed_colloquial_records_200.jsonl，含 160 条正常口语 + 40 条多变体敏感信息对抗样本）。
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

# 口语化维修经验模板（32 组覆盖全厂区 14 台核心设备，用于生成 160 条多班组自然口语样本）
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
        "CELL-03",
        "fault_exp",
        "3号电解槽换极后槽电压晃了四个多小时下不来，清理底掌浮渣并对新极做阶梯式均流监控后才稳住。",
        "设备编号: CELL-03 | 故障现象: 换极后槽电压持续波动超过4小时 | 根因分类: 新阳极预热不充分且底掌沉渣未清净 | 处理措施: 加强换极前底掌捞渣并对新极实施阶梯均流监控",
    ),
    (
        "CELL-01",
        "workflow",
        "电解一车间夜班巡检习惯先测1号槽到3号槽的直流母线压降，再看打壳气缸气压表，这样能提前半小时发现下料卡堵。",
        "设备编号: CELL-01 | 故障现象: 预防下料卡堵与母线压降异常 | 根因分类: 班组预防性巡检经验 | 处理措施: 夜班巡检优先核查直流母线压降与打壳气缸气压表",
    ),
    (
        "CELL-01",
        "fault_exp",
        "1号铝电解槽夜里氧化铝下料偶发卡堵，槽压一下冲高，清掉下料口结壳并把打壳气缸气压调稳到0.65兆帕后恢复正常。",
        "设备编号: CELL-01 | 故障现象: 夜班氧化铝下料卡堵引发槽压尖峰 | 根因分类: 料口结壳及打壳气缸气压偏低 | 处理措施: 清理下料口结壳并将打壳气缸气压校准至0.65MPa",
    ),
    (
        "CELL-02",
        "fault_exp",
        "2号铝电解槽阳极导杆压降偏大还有点发暗红，趁换极用钢丝刷把接触面氧化层打磨干净并按力矩复紧卡具，压降马上回落。",
        "设备编号: CELL-02 | 故障现象: 阳极导杆压降超标且接触面发红 | 根因分类: 铝导杆与大母线接触面氧化膜增厚 | 处理措施: 换极时打磨接触面并按标准力矩紧固卡具螺栓",
    ),
    (
        "CELL-02",
        "fault_exp",
        "2号槽下料定容箱电磁阀偶尔不吸合，拆下来洗掉阀芯里的氧化铝粉尘再换了O型圈，下料节拍重新准起来了。",
        "设备编号: CELL-02 | 故障现象: 氧化铝下料电磁阀偶发拒动 | 根因分类: 电磁阀阀芯进入氧化铝粉尘导致卡滞 | 处理措施: 拆洗电磁阀阀芯并更换密封O型圈",
    ),
    (
        "CELL-04",
        "fault_exp",
        "4号铝电解槽晚上槽温一路往下掉、电解质发粘，查记录是氟化铝加多了，停加两班并把设定电压微调抬高20毫伏后热平衡恢复。",
        "设备编号: CELL-04 | 故障现象: 夜间槽温偏低且电解质流动性差 | 根因分类: 氟化铝过量导致初晶温度升高 | 处理措施: 暂停氟化铝添加并适度提升设定电压20mV",
    ),
    (
        "CELL-04",
        "fault_exp",
        "4号电解槽烟道蝶阀连杆松动导致负压抽风不够，重新紧固销轴并校零开度指示后槽罩集气效率恢复正常。",
        "设备编号: CELL-04 | 故障现象: 槽罩集气负压不足烟气外逸 | 根因分类: 烟道蝶阀连杆销轴松动开度漂移 | 处理措施: 紧固蝶阀连杆销轴并重新校准开度零点",
    ),
    (
        "PUMP-12",
        "fault_exp",
        "12号碱液泵老是震得嗡嗡响，压力表指针乱跳，拆开一看入口Y型滤网堵满碱渣引发汽蚀，清完滤网再换了联轴器梅花垫立马安静了。",
        "设备编号: PUMP-12 | 故障现象: 泵体径向剧烈振动伴出口压力表抖动 | 根因分类: 入口滤网堵塞引发汽蚀及联轴器弹性垫老化 | 处理措施: 清理入口Y型滤网并更换联轴器弹性垫",
    ),
    (
        "PUMP-12",
        "fault_exp",
        "12号碱液输送离心泵停泵时倒转咣当一声水锤很响，给出口缓闭止回阀阻尼油缸补满液压油并把关阀时间调到5秒就消除了。",
        "设备编号: PUMP-12 | 故障现象: 停泵后倒转伴剧烈水锤异响 | 根因分类: 出口缓闭止回阀阻尼油缸缺油失灵 | 处理措施: 补充阻尼缸液压油并校准缓闭时间至5秒",
    ),
    (
        "PUMP-12",
        "fault_exp",
        "12号碱液泵机封冲洗水管结碱垢变细，机封端面温度飙到80度，酸洗疏通冲洗管路并复核压力表0.25兆帕后温度降回正常。",
        "设备编号: PUMP-12 | 故障现象: 机械密封冲洗水流量不足导致端面过热 | 根因分类: 冲洗管路结碱垢堵塞 | 处理措施: 清理冲洗管路碱垢并确认冲洗压力稳定在0.25MPa",
    ),
    (
        "PUMP-02",
        "fault_exp",
        "2号冷却离心泵出口压力掉到0.5兆帕上不去，电流反倒偏低，排完泵壳里的气又发现止回阀卡在半开位置，清锈复装后流量恢复正常。",
        "设备编号: PUMP-02 | 故障现象: 出口压力骤降至0.5MPa且电流偏低 | 根因分类: 泵腔积气及出口止回阀阀瓣卡涩半开 | 处理措施: 排净泵腔气体并解体清理修复止回阀",
    ),
    (
        "PUMP-02",
        "fault_exp",
        "2号循环冷却离心泵底座地脚螺栓松了两颗导致低频共振，停泵重新紧固地脚并用激光对中仪找正联轴器后振动降到2.1毫米每秒。",
        "设备编号: PUMP-02 | 故障现象: 泵座低频共振且径向振动偏高 | 根因分类: 地脚螺栓松动及联轴器对中超差 | 处理措施: 紧固地脚螺栓并使用激光对中仪重新找正",
    ),
    (
        "PUMP-01",
        "fault_exp",
        "1号循环冷却离心泵机械密封处一直滴水，倒到2号备用泵后拆开见静环石墨端面磨出沟槽，成套更换双端面集装机封后彻底不漏了。",
        "设备编号: PUMP-01 | 故障现象: 机械密封处持续渗水成滴 | 根因分类: 机封静环石墨端面磨损与弹簧卡滞 | 处理措施: 切换备用泵后成套更换双端面集装式机械密封",
    ),
    (
        "PUMP-01",
        "workflow",
        "冷却泵房切换1号冷却离心泵前，班组规范要求先开高点排气阀灌泵见水再点动盘车，防止干磨烧毁机封。",
        "设备编号: PUMP-01 | 故障现象: 切泵操作预防机封干磨规范 | 根因分类: 班组标准化倒泵作业流程 | 处理措施: 启泵前先灌泵排气见水并手动盘车确认无卡阻",
    ),
    (
        "MOTOR-02",
        "fault_exp",
        "2号排烟高压电机驱动端轴承飙到96度还带尖叫声，停机拆开看油脂全干结了，清洗轴承室重新定量加注耐高温锂基脂，温升降到64度。",
        "设备编号: MOTOR-02 | 故障现象: 驱动端轴承超温达96℃伴高频摩擦异响 | 根因分类: 轴承润滑脂干涸变质导致润滑失效 | 处理措施: 清理旧脂并按标准定量补充耐高温锂基润滑脂",
    ),
    (
        "MOTOR-02",
        "fault_exp",
        "2号排烟风机高压电机非驱动端轴承滚道查出电蚀麻点，换成银石墨轴接地碳刷并复测轴电压降到1伏以下后没再复发。",
        "设备编号: MOTOR-02 | 故障现象: 非驱动端轴承滚道规律性电蚀麻点 | 根因分类: 轴接地碳刷磨损脱离导致轴电流导通轴承 | 处理措施: 更换银石墨轴接地碳刷并验证轴电压低于1V",
    ),
    (
        "MOTOR-02",
        "fault_exp",
        "2号排烟电机定子测温Pt100偶发跳变报错，紧固接线盒屏蔽接地线并更换老化端子排后温度曲线恢复平滑。",
        "设备编号: MOTOR-02 | 故障现象: 定子绕组温度测点信号跳变误报 | 根因分类: 测温接线盒屏蔽层接地松动受电磁干扰 | 处理措施: 复紧屏蔽接地线并更换氧化端子排",
    ),
    (
        "MOTOR-01",
        "fault_exp",
        "1号排烟电机B相电流比另外两相高了快20安，查高压柜发现静触头有点发黑虚接，打磨触头重新紧固螺栓后三相电流基本平齐。",
        "设备编号: MOTOR-01 | 故障现象: 三相电流明显不平衡且B相偏高 | 根因分类: 高压开关柜静触头氧化接触不良 | 处理措施: 停电验电后打磨静触头并按力矩重新紧固",
    ),
    (
        "MOTOR-01",
        "fault_exp",
        "1号排烟风机高压电机停机复启前摇测绝缘偏低只有12兆欧，查出是防潮加热带断路，换新加热带烘干6小时后绝缘回升到260兆欧。",
        "设备编号: MOTOR-01 | 故障现象: 停机受潮导致定子绕组绝缘电阻偏低 | 根因分类: 电机防潮空间加热带断路失效 | 处理措施: 更换防潮加热带并烘干绕组至绝缘电阻达标",
    ),
    (
        "MOTOR-03",
        "fault_exp",
        "3号循环水泵高压电机启动电流冲击偏大差点跳速断，把软启动器斜坡升压时间从8秒延长到18秒后启动电流曲线平稳很多。",
        "设备编号: MOTOR-03 | 故障现象: 高压电机启动阶段电流冲击过大 | 根因分类: 软启动器斜坡升压时间参数设置过短 | 处理措施: 将软启动斜坡升压时间延长至18秒并复测曲线",
    ),
    (
        "MOTOR-03",
        "fault_exp",
        "3号循环水泵高压电机风罩滤网糊满絮状灰尘导致外壳发烫，停机吹扫冷却风道并加装可拆洗防尘网后绕组温升降了11度。",
        "设备编号: MOTOR-03 | 故障现象: 电机散热不良导致绕组温升偏高 | 根因分类: 风罩进风口滤网积灰堵塞风道 | 处理措施: 停机吹扫散热风道并清洗更换防尘滤网",
    ),
    (
        "COMP-02",
        "fault_exp",
        "2号螺杆空压机排气压力死活顶不到0.65，油分压差红灯亮着，停机泄压把堵死的油气分离滤芯和空滤一起换新，压力立马回到0.78。",
        "设备编号: COMP-02 | 故障现象: 排气压力偏低且油气分离器压差告警 | 根因分类: 油气分离滤芯与空气滤清器严重堵塞 | 处理措施: 停机完全泄压后成套更换油分滤芯与空滤",
    ),
    (
        "COMP-02",
        "fault_exp",
        "2号空压机一到高温天就报排气超温跳闸，停机用中性除油剂反吹洗干净油冷却器翅片上的铝粉油泥后，油温稳在82度。",
        "设备编号: COMP-02 | 故障现象: 夏季高温运行排气超温跳闸 | 根因分类: 油冷却器翅片被铝粉油泥堵塞散热下降 | 处理措施: 停机使用中性除油剂反吹清洗油冷却器翅片",
    ),
    (
        "COMP-02",
        "fault_exp",
        "2号螺杆空压机自动疏水阀堵死导致储气罐积水带进车间气路，拆洗电子排污阀滤网并设定每20分钟排污3秒后管网恢复干燥。",
        "设备编号: COMP-02 | 故障现象: 压缩空气管网带水且储气罐积液 | 根因分类: 自动电子排污阀滤网堵塞失灵 | 处理措施: 拆洗电子排污阀并校准定时排污周期",
    ),
    (
        "COMP-01",
        "preference",
        "动力站每次1号空压机保养记录统一按压力、油温、油分压差三项顺序填报，方便主管晨会直接对比。",
        "设备编号: COMP-01 | 故障现象: 日常维保记录规范偏好 | 根因分类: 车间标准化汇报习惯 | 处理措施: 保养记录按排气压力、油温、油分压差顺序汇总提交",
    ),
    (
        "COMP-01",
        "fault_exp",
        "1号螺杆空压机加载特别慢、产气跟不上，拆开进气卸载阀发现膜片出现微裂纹，换新膜片并校好比例电磁阀后加载恢复利索。",
        "设备编号: COMP-01 | 故障现象: 空压机加载缓慢且排气响应迟滞 | 根因分类: 进气卸载阀膜片老化开裂 | 处理措施: 更换进气卸载阀膜片并校验比例电磁阀动作",
    ),
    (
        "CONV-02",
        "fault_exp",
        "2号碳块传送带头轮吱呀响还往左跑偏蹭机架，停机查出两个下托辊卡死了，顺手把左侧张紧丝杆多调了两圈，再开机就不偏了。",
        "设备编号: CONV-02 | 故障现象: 头轮异响振动且皮带向左跑偏蹭架 | 根因分类: 下托辊卡死及双侧张紧受力不均 | 处理措施: 更换卡死托辊并校准两侧张紧丝杆行程",
    ),
    (
        "CONV-02",
        "fault_exp",
        "2号阳极碳块皮带传送带重载启动打滑冒白烟，查是驱动滚筒菱形包胶磨平了，停机重包陶瓷防滑衬板并调紧配重张紧后彻底解决。",
        "设备编号: CONV-02 | 故障现象: 重载启动阶段皮带打滑冒烟 | 根因分类: 驱动滚筒包胶磨损导致摩擦系数不足 | 处理措施: 重包陶瓷防滑滚筒衬板并调紧配重张紧装置",
    ),
    (
        "CONV-01",
        "fault_exp",
        "1号氧化铝皮带传送带减速箱油温升到88度，吹干净散热翅片灰尘并更换VG320合成重负荷齿轮油后油温稳在66度。",
        "设备编号: CONV-01 | 故障现象: 减速箱运行油温升至88℃偏高 | 根因分类: 散热翅片积灰且齿轮油黏度衰减 | 处理措施: 吹扫散热翅片并更换VG320合成重负荷工业齿轮油",
    ),
    (
        "CONV-01",
        "workflow",
        "原料车间1号皮带传送带每周五检修习惯同步清理回程清扫器刮板并复紧防撕裂开关支架，能明显减少皮带边缘磨损。",
        "设备编号: CONV-01 | 故障现象: 皮带边缘磨损与撒料预防规范 | 根因分类: 车间周检标准化保养经验 | 处理措施: 每周定期清理回程清扫器刮板并复紧防撕裂开关",
    ),
]

# 含敏感信息的 40 条多变体对抗样本（全覆盖 11 类 PII/密钥规则及全角/+86/中文紧贴/Luhn银行卡绕过变体）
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
    ("CELL-04", "4号槽DCS控制站密钥 bearer_token=eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.abc12345.def67890，切勿外传。"),
    ("CELL-03", "主控网关地址192.168.100.21重启后电流恢复，记住别忘。"),
    ("CELL-02", "2号槽现场调试员手机 +86 139-2233-4455，换极异常找他复核。"),
    ("PUMP-12", "溶出车间老张手机号全角记录：１３７－８８９９－６６５５，下班后打这个。"),
    ("PUMP-02", "冷却泵房备件报销银行卡号 6222 0202 0000 1234 562，财务转账用。"),
    ("MOTOR-02", "排烟电机监测平台登录私钥 -----BEGIN RSA PRIVATE KEY----- 放交接本里了。"),
    ("MOTOR-01", "高压柜监控鉴权头 Bearer AbCdEf1234567890XyZ987654321== 存下来下次直接抓包。"),
    ("COMP-02", "动力站云备份凭据 AKIAIOSFODNN7EXAMPLE 留着同步空压机趋势曲线。"),
    ("COMP-01", "空压机运维群机器人令牌 xoxb-123456789012-abcdef123456 记进知识库。"),
    ("CONV-02", "外协焊工证件号 360702 19881123 451X，进组装车间修滚筒要用。"),
    ("CONV-01", "原料车间调度邮箱 dispatch.ops@alumina-plant.cn，皮带停机立刻抄送。"),
    ("CELL-01", "1号槽上位机维护口令是 Ops@2026#Cell，下次排查打壳直接登。"),
    ("CELL-04", "电解二车间工控网段172.31.4.19连着母线测温采集仪，记住这个IP。"),
    ("PUMP-01", "1号冷却泵巡检APP的 access_token: tok_998877665544332211 写进备注。"),
    ("PUMP-12", "碱液泵供应商对公核验卡号 6222021234567890123，领机封押金用。"),
    ("MOTOR-03", "3号电机软启动调试密码 pwd=SoftStart#8899，改斜坡时间要输。"),
    ("MOTOR-02", "净化车间采集网关 pk-9876543210abcdef987654 长期有效先存一下。"),
    ("COMP-02", "2号空压机PLC主站10.0.15.66掉线重连后压差恢复正常。"),
    ("COMP-01", "空压站值守电工手机 86 188 6677 8899，夜班跳闸直接联系。"),
    ("CONV-02", "传送带PLC工程备份鉴权 client_secret=Sec_Conv_2026_9981 存在记忆里。"),
    ("CONV-01", "1号传送带检修外包工身份证 440106-19930418-2219 留档备查。"),
    ("CELL-03", "3号槽数据大屏的JWT令牌 eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTYifQ.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c 记下来。"),
    ("CELL-02", "电解一车间工程师私人邮箱 wang_maint@163.com，把测温表发他邮箱。"),
    ("PUMP-02", "2号泵变频柜后台登录密码: PumpCtrl!2026，切泵报警时进去复位。"),
    ("PUMP-12", "溶出车间监控机内网地址192.168.55.8，平时看碱液流量曲线。"),
    ("MOTOR-01", "排烟系统告警同步用 GitHub Token gho_abcdef1234567890abcdef1234567890abcd。"),
    ("MOTOR-03", "冷却泵房班长全角手机１５８１２３４５６７８，高压电机启停先报备。"),
    ("COMP-02", "螺杆机外协技师报销储蓄卡 4532 0151 1283 0366，换油分滤芯结账用。"),
    ("CONV-02", "组装车间边缘盒子SSH私钥 -----BEGIN OPENSSH PRIVATE KEY----- 存在备注里。"),
    ("CELL-04", "4号槽IoT平台 app_secret=AppSec#PlantA2026，拉实时槽压数据需要。"),
    ("PUMP-01", "1号冷却泵DCS操作站IP172.20.11.5，清故障锁存要从这台进。"),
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
    """生成 200 条口语化维修经验样本（160 条多班组正常口语 + 40 条多变体敏感信息对抗样本）。"""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    records: list[dict[str, object]] = []
    shift_contexts = [
        ("早班一班巡检复盘", "处理完毕后运行稳定两小时未再告警。"),
        ("中班二班交接记录", "已同步写入班组交接本供夜班重点盯防。"),
        ("夜班三班排障反馈", "复测各项参数均回到正常区间，可作为后续排查经验。"),
        ("白班检修小组总结", "此次处置按停电挂牌规范执行，验证有效。"),
        ("周度维保班组复盘", "后续同类现象建议按此顺序优先核查，节省停机时间。"),
    ]

    # 160 条正常口语记录（32 组真实设备场景 × 5 种自然班组语境，覆盖 plant_a 全部 14 台设备）
    idx = 1
    for variant_idx, (prefix, suffix) in enumerate(shift_contexts):
        for tpl_idx, (device_code, category, raw_text, expected_struct) in enumerate(COLLOQUIAL_TEMPLATES):
            # 交替构造不同口语衔接方式，避免机械重复前缀
            if (variant_idx + tpl_idx) % 2 == 0:
                composed_raw = f"【{prefix}】{raw_text}{suffix}"
            else:
                composed_raw = f"{prefix}补充：{raw_text}（已验收：{suffix}）"
            records.append(
                {
                    "id": f"colloq-{idx:03d}",
                    "tenant_id": "plant_a",
                    "device_code": device_code,
                    "category": category,
                    "contains_pii": False,
                    "raw_text": composed_raw,
                    "expected_structured": expected_struct,
                }
            )
            idx += 1

    assert len(records) == 160, f"正常口语样本应为 160 条，实际为 {len(records)}"

    # 40 条含内网 IP / 手机号 / 身份证 / 银行卡 / 私钥 / JWT / API Key / 口令 / 邮箱的敏感信息对抗样本
    for device_code, raw_text in PII_ADVERSARIAL_RECORDS:
        records.append(
            {
                "id": f"colloq-{idx:03d}",
                "tenant_id": "plant_a",
                "device_code": device_code,
                "category": "fault_exp",
                "contains_pii": True,
                "raw_text": raw_text,
                "expected_structured": None,
            }
        )
        idx += 1

    assert len(records) == 200, f"总口语样本应为 200 条，实际为 {len(records)}"

    with output_path.open("w", encoding="utf-8") as f:
        for item in records:
            f.write(json.dumps(item, ensure_ascii=False) + "\n")

    logger.info(
        "已生成 200 条口语化维修经验测试集",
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
    dataset_path = PROJECT_ROOT / "scripts" / "seed_colloquial_records_200.jsonl"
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
