"""打印审计阻塞项（BLK）人工动作清单，不访问外网。

默认以退出码 2 标记为 BLOCKED，避免把“列出了人工事项”误认为“已经验收通过”。
操作员逐项完成并核验所有事项后，可显式传入 --acknowledge 确认；该参数不代替外部证据。
"""
from __future__ import annotations

import argparse
import re
from pathlib import Path

CHECKS = [
    ("BLK-001", "微信/支付宝/美团/饿了么真实沙箱联调", "用官方凭证跑通支付下单/回调/退款/外卖推单"),
    ("BLK-002", "密钥轮换", "轮换历史曾泄露的 AppSecret/私钥/AES/库口令，并更新生产 .env"),
    ("P0-LOG", "历史日志凭据扫描", "清理/封存历史日志；脚本扫描只报告文件与行号，不输出凭据值"),
    ("BLK-003", "生产 schema 对比", "alembic upgrade head --sql 与预生产演练在线 DDL 窗口"),
    ("BLK-004", "监控告警", "Prometheus/Grafana 接入 /api 性能与 5xx、队列积压、支付失败率"),
    ("BLK-006", "Redis 生产容量与持久化", "核验 maxmemory 已设置、maxmemory-policy=noeviction、vm.overcommit_memory=1、AOF/RDB 状态与磁盘告警；按实际主机 RAM 调整示例 512mb"),
    ("BLK-007", "人脸识别个人信息合规门禁", "如启用人脸处理，须先完成个人信息保护影响评估、显著告知、单独同意与撤回、非人脸替代方式、最短保存期限及存储/传输合规审查；否则保持 ENABLE_FACE_WELCOME=false 且 FACE_RECOGNITION_LEGAL_REVIEWED=false"),
    ("BLK-008", "InsightFace 模型商业授权与推理验收", "取得 buffalo_l 等实际部署模型/权重的书面商业许可并归档模型版本与 SHA256；完成当前 FaceAnalysis API 兼容性、真实目标硬件/摄像头推理、性能与失败回退验收；未完成前保持 FACE_MODEL_COMMERCIAL_LICENSE_CONFIRMED=false 且人脸迎宾关闭"),
    ("BLK-005", "小程序上架", "按 docs/小程序上架检查清单.md 提交审核"),
    ("P1-R2", "备份演练", "python scripts/备份恢复演练.py；隔离库加 --restore-drill"),
    ("BLK-009", "完整灾备范围与异地恢复", "数据库备份之外，须按 STORAGE_BACKEND 备份并恢复本地 uploads 或 S3/MinIO 对象；安全备份 .env、支付证书/私钥及 FACE/SECRET 加密密钥（密钥与备份分离保管）；数据库与文件备份须加密、异地/不可变保存并执行定期整库恢复演练，核验订单、支付、附件和历史加密数据可读。"),
    ("BLK-016", "MySQL/Redis 菜单代际灾难恢复一致性", "若 MySQL 从较旧备份/PITR 恢复而 Redis 保留较新 menu_version，菜单接口会因 Redis 代际高于 MySQL 持久 menu_generation 而 fail-closed 返回 503。恢复演练须明确停写窗口、备份时间点与恢复顺序；恢复后清理受影响门店的 Redis 菜单 version/bundle/schedule 键（使用经审查的精确 key 清单，勿 FLUSHDB），再由菜单读路径从 MySQL 重建代际；验证所有门店菜单可读、版本单调且跨 Worker 缓存一致。"),
    ("BLK-010", "破坏性迁移数据预检", "执行 0003_p1_hardening 与 0017_financial_ledger_idempotency 前，先在生产数据副本统计并导出将被去重删除的优惠券/财务分录；0003 会删除同一 customer_id/template_id 下除最小 id 外的券，而 0010 才移除该唯一约束，必须确认这不会吞掉合法的同模板多券；核对财务账本业务键、金额与来源，完成加密备份及可恢复性验证，由业务/财务负责人书面批准；发现重复或无法解释的差异时停止迁移并人工对账，禁止直接依赖迁移脚本自动 DELETE"),
    ("BLK-011", "MySQL 在线 DDL 与锁表演练", "针对 0002、0007 等 ALTER TABLE ADD/DROP COLUMN/INDEX 操作，在与生产同版本、近似数据量的预生产副本实测执行时间、metadata lock 等待、复制延迟和回滚/中止策略；确认算法与 LOCK 等级可用、低峰窗口及维护窗口，未完成前不得在生产直接执行 alembic upgrade head"),
    ("BLK-012", "迁移 downgrade 数据保全", "逐个审查所有将执行 downgrade 的 revision；特别注意 0002_p0_hardening.py 的 downgrade 会 DROP point_ledger 与 financial_ledger，其他迁移也会删除新建表/列。不得将 downgrade 当作无损回滚；先确认目标版本应用兼容性、导出迁移后新增数据、加密备份并完成恢复验证，优先采用向前修复或经批准的整库恢复。未证明数据可恢复前禁止生产 downgrade"),
    ("BLK-013", "迁移历史数据回填语义核验", "审查 0016 operation_logs.category、0019 NOT NULL 字段回填、0040 marketing_campaigns.code_key 去重后缀及 0042 recommend_opt_in 默认关闭等历史数据变更；在生产数据副本统计影响行数、抽样核对业务语义及唯一键冲突，保存变更前后导出与审批记录。不得仅因迁移成功或唯一索引创建成功就认定历史数据语义正确"),
    ("BLK-014", "0019 回填与唯一约束回滚审查", "在生产数据副本统计 delivery_orders.platform_fee/packing_fee/delivery_fee/refund_status 的 NULL 行；确认金额 NULL→0.00、状态 NULL→NONE 的业务语义；核验 0019 downgrade 恢复 payment_id/refund_id/delivery_refund_id 单列唯一索引前不存在跨 entry_type 等冲突；留存导出、恢复验证与业务审批"),
    ("BLK-015", "0036/0040 降级数据保全", "0036 downgrade 会 DROP archived_order_snapshots、payment_reconcile_diffs、payment_reconcile_batches、role_delegations；0040 downgrade 会 DROP marketing_flash_sale_claims/stocks/sales/campaign_stores、orders 营销标记列及 marketing_campaigns.code_key；禁止将 downgrade 当无损回滚，先导出相关业务数据并验证恢复，优先向前修复或经批准整库恢复"),
]


_SENSITIVE_LOG_RE = re.compile(
    r"(?i)(?:[?&]|\b)(?:secret|access_token|refresh_token|api[_-]?key|private[_-]?key|password)=([^&\s\"']+)"
)


def scan_sensitive_logs() -> int:
    """扫描历史日志中的敏感查询参数；只打印位置，绝不回显凭据值。"""
    log_root = Path(__file__).resolve().parents[1] / "logs" / "backend"
    if not log_root.exists():
        print(
            "[SKIP] 未发现仓库内 logs/backend 目录；"
            "这不代表生产主机、外部日志平台或历史归档已完成扫描。"
        )
        return 0

    log_files = sorted(log_root.rglob("*.log"))
    if not log_files:
        print(
            "[SKIP] 仓库内 logs/backend 目录存在，但没有可扫描的 .log 文件；"
            "这不代表生产主机、外部日志平台或历史归档已完成扫描。"
        )
        return 0

    findings = 0
    for path in log_files:
        try:
            with path.open("r", encoding="utf-8", errors="replace") as stream:
                for line_no, line in enumerate(stream, 1):
                    for match in _SENSITIVE_LOG_RE.finditer(line):
                        value = match.group(1).strip().strip(",;")
                        if value.upper() in {"[REDACTED]", "REDACTED"} or value.upper().startswith(("REPLACE_WITH", "YOUR_")):
                            continue
                        findings += 1
                        print(
                            f"[FAIL] {path.relative_to(log_root)}:{line_no}: "
                            "检测到敏感凭据参数（值已隐藏）"
                        )
                        break
        except OSError:
            findings += 1
            print(f"[FAIL] {path}: 无法读取日志文件，需人工检查")
    if findings:
        print(f"[BLOCKED] 历史日志发现 {findings} 处敏感凭据或不可读文件。")
        return 1
    print("[PASS] 未发现未脱敏的敏感查询参数。")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="列出 SmartNoodleHouse 生产上线前人工阻塞项")
    parser.add_argument(
        "--acknowledge",
        action="store_true",
        help="操作员确认已逐项完成并核验证据；本参数本身不会执行或验证这些事项",
    )
    args = parser.parse_args()

    print("=== 上线前运维检查（本脚本不自动访问生产系统）===")
    log_scan_failed = scan_sensitive_logs()
    for code, title, action in CHECKS:
        print(f"[MANUAL] {code} {title}")
        print(f"  → {action}")

    if not args.acknowledge:
        print("\n[BLOCKED] 人工阻塞项尚未由操作员确认；完成核验后显式传入 --acknowledge。")
        return 2
    if log_scan_failed:
        print("\n[BLOCKED] 日志敏感信息扫描未通过；清理历史日志并轮换泄露凭据后再确认。")
        return 2

    print("\n[ACKNOWLEDGED] 操作员声明以上人工事项已逐项完成并核验。")
    print("注意：此结果是人工确认，不是系统自动验证或第三方平台验收证明。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
