"""Fictional retail Doris schema, sample rows, and business specification for full-flow E2E.

All names, stores, products, and orders are 100% fictional ("StarSail Retail / 星帆零食铺").
Each run creates a unique schema `of_ff_retail_<hex>` and drops only that schema on cleanup.
"""

from __future__ import annotations

import secrets
from contextlib import suppress
from dataclasses import dataclass

from scripts.regression.doris_fixtures import DorisClient, validate_identifier

EXPECTED_TABLES: tuple[str, ...] = (
    "dim_store",
    "dim_product",
    "fact_order",
    "fact_order_item",
)

# Deterministic QA target: 星帆西湖店 (ST-002) has 2 completed orders (205.00 + 101.00 = 306.00)
# plus 1 cancelled order (150.00, excluded). Missing the status filter yields 456.00 instead of 306.00.
QA_STORE_NAME = "星帆西湖店"
QA_STORE_ID = "ST-002"
QA_EXPECTED_ORDER_TOTAL = 306

# Attachment-only business metric defined solely in starsail_retail_business.md (never in DDL or prompt).
MATERIAL_ONLY_METRIC_NAME = "high_value_order_count"
MATERIAL_ONLY_METRIC_TITLE = "高价值订单数"

# Deterministic strings expected when browsing Doris-backed instances in the UI.
SAMPLE_INSTANCE_MARKERS: dict[str, tuple[str, ...]] = {
    "dim_store": ("星帆静安店", "星帆西湖店", "星帆鼓楼店", "ST-001", "ST-002"),
    "dim_product": ("海盐酥饼", "冷萃乌龙茶", "冻干草莓脆", "手冲挂耳咖啡", "PD-101"),
    "fact_order": ("ORD-20260101", "ORD-20260104", "ORD-20260105"),
    "fact_order_item": ("OI-001", "OI-005", "OI-007"),
}


def generate_schema_name() -> str:
    return f"of_ff_retail_{secrets.token_hex(4)}"


def build_retail_table_ddl(schema: str) -> str:
    """Return Doris CREATE TABLE DDL for the 4 fictional StarSail Retail tables."""
    s = validate_identifier(schema)
    return "\n\n".join(
        [
            f"""
CREATE TABLE `{s}`.`dim_store` (
  `store_id` VARCHAR(32) NOT NULL COMMENT '门店编号',
  `store_name` VARCHAR(100) NOT NULL COMMENT '门店名称',
  `city` VARCHAR(64) NOT NULL COMMENT '所在城市',
  `store_status` VARCHAR(32) NOT NULL COMMENT '门店状态（active营业中/paused暂停营业/closed已闭店）',
  `opened_date` DATE NULL COMMENT '开业日期'
)
UNIQUE KEY(`store_id`)
COMMENT '星帆零售门店主表'
DISTRIBUTED BY HASH(`store_id`) BUCKETS 1
PROPERTIES ("replication_num" = "1");
""".strip(),
            f"""
CREATE TABLE `{s}`.`dim_product` (
  `product_id` VARCHAR(32) NOT NULL COMMENT '商品编号',
  `product_name` VARCHAR(120) NOT NULL COMMENT '商品名称',
  `category` VARCHAR(64) NOT NULL COMMENT '商品品类',
  `unit_price` DECIMAL(10, 2) NOT NULL COMMENT '标准单价（元）'
)
UNIQUE KEY(`product_id`)
COMMENT '星帆零售商品主表'
DISTRIBUTED BY HASH(`product_id`) BUCKETS 1
PROPERTIES ("replication_num" = "1");
""".strip(),
            f"""
CREATE TABLE `{s}`.`fact_order` (
  `order_id` VARCHAR(32) NOT NULL COMMENT '订单编号',
  `store_id` VARCHAR(32) NOT NULL COMMENT '所属门店编号（关联 dim_store.store_id）',
  `order_date` DATE NOT NULL COMMENT '下单日期',
  `order_status` VARCHAR(32) NOT NULL COMMENT '订单状态（paid已支付/completed已完成/cancelled已取消）',
  `pay_amount` DECIMAL(12, 2) NOT NULL COMMENT '实付金额（元）'
)
UNIQUE KEY(`order_id`)
COMMENT '门店销售订单主表'
DISTRIBUTED BY HASH(`order_id`) BUCKETS 1
PROPERTIES ("replication_num" = "1");
""".strip(),
            f"""
CREATE TABLE `{s}`.`fact_order_item` (
  `order_item_id` VARCHAR(32) NOT NULL COMMENT '订单明细编号',
  `order_id` VARCHAR(32) NOT NULL COMMENT '所属订单编号（关联 fact_order.order_id）',
  `product_id` VARCHAR(32) NOT NULL COMMENT '商品编号（关联 dim_product.product_id）',
  `quantity` INT NOT NULL COMMENT '购买数量',
  `line_amount` DECIMAL(12, 2) NOT NULL COMMENT '明细小计金额（元）'
)
UNIQUE KEY(`order_item_id`)
COMMENT '门店销售订单商品明细表'
DISTRIBUTED BY HASH(`order_item_id`) BUCKETS 1
PROPERTIES ("replication_num" = "1");
""".strip(),
        ]
    ) + "\n"


def build_retail_seed_dml(schema: str) -> str:
    """Return deterministic fictional INSERT rows across the 4 tables."""
    s = validate_identifier(schema)
    return "\n".join(
        [
            f"INSERT INTO `{s}`.`dim_store` (`store_id`, `store_name`, `city`, `store_status`, `opened_date`) VALUES",
            "  ('ST-001', '星帆静安店', '上海', 'active', '2025-03-01'),",
            "  ('ST-002', '星帆西湖店', '杭州', 'active', '2025-06-15'),",
            "  ('ST-003', '星帆鼓楼店', '南京', 'paused', '2024-11-20');",
            "",
            f"INSERT INTO `{s}`.`dim_product` (`product_id`, `product_name`, `category`, `unit_price`) VALUES",
            "  ('PD-101', '海盐酥饼', '烘焙零食', 25.00),",
            "  ('PD-102', '冷萃乌龙茶', '即饮茶饮', 12.50),",
            "  ('PD-103', '冻干草莓脆', '果干蜜饯', 38.00),",
            "  ('PD-104', '手冲挂耳咖啡', '冲调饮品', 45.00);",
            "",
            f"INSERT INTO `{s}`.`fact_order` (`order_id`, `store_id`, `order_date`, `order_status`, `pay_amount`) VALUES",
            "  ('ORD-20260101', 'ST-001', '2026-01-10', 'completed', 125.00),",
            "  ('ORD-20260102', 'ST-001', '2026-01-18', 'paid', 88.00),",
            "  ('ORD-20260103', 'ST-001', '2026-01-20', 'cancelled', 50.00),",
            "  ('ORD-20260104', 'ST-002', '2026-01-12', 'completed', 205.00),",
            "  ('ORD-20260105', 'ST-002', '2026-01-25', 'completed', 101.00),",
            "  ('ORD-20260106', 'ST-002', '2026-01-28', 'cancelled', 150.00);",
            "",
            f"INSERT INTO `{s}`.`fact_order_item` (`order_item_id`, `order_id`, `product_id`, `quantity`, `line_amount`) VALUES",
            "  ('OI-001', 'ORD-20260101', 'PD-101', 5, 125.00),",
            "  ('OI-002', 'ORD-20260102', 'PD-102', 4, 50.00),",
            "  ('OI-003', 'ORD-20260102', 'PD-103', 1, 38.00),",
            "  ('OI-004', 'ORD-20260103', 'PD-101', 2, 50.00),",
            "  ('OI-005', 'ORD-20260104', 'PD-104', 4, 180.00),",
            "  ('OI-006', 'ORD-20260104', 'PD-101', 1, 25.00),",
            "  ('OI-007', 'ORD-20260105', 'PD-103', 2, 76.00),",
            "  ('OI-008', 'ORD-20260105', 'PD-102', 2, 25.00),",
            "  ('OI-009', 'ORD-20260106', 'PD-101', 6, 150.00);",
        ]
    ) + "\n"


def build_business_spec_markdown(schema: str) -> str:
    """Return a concise fictional business specification uploaded in Step 2."""
    return f"""# 星帆零食铺门店订单业务说明

本说明定义「星帆零食铺」门店销售域的核心业务概念、关联关系与统计口径（数据源库：`{schema}`）。

## 1. 核心业务对象

- **门店（Store）**：线下零售门店，对应主表 `dim_store`，业务标识为 `store_id`，显示名称为 `store_name`。
  - 门店状态（`store_status`）枚举：`active`（营业中）、`paused`（暂停营业）、`closed`（已闭店）。
- **商品（Product）**：在售零售商品，对应主表 `dim_product`，业务标识为 `product_id`，显示名称为 `product_name`。
- **订单（Order）**：门店产生的零售销售订单，对应主表 `fact_order`，业务标识为 `order_id`。
  - 订单状态（`order_status`）枚举：`paid`（已支付）、`completed`（已完成）、`cancelled`（已取消）。
- **订单明细（OrderItem）**：订单内单个商品的购买明细行，对应明细表 `fact_order_item`，业务标识为 `order_item_id`。

## 2. 核心关联关系

- **订单属于门店**：每笔订单归属一家门店（`fact_order.store_id` 关联 `dim_store.store_id`），多对一。
- **订单包含订单明细**：一笔订单包含一条或多条订单明细（`fact_order_item.order_id` 关联 `fact_order.order_id`），一对多。
- **订单明细指向商品**：每条订单明细对应一种商品（`fact_order_item.product_id` 关联 `dim_product.product_id`），多对一。

## 3. 核心业务指标

- **有效订单总额（order_total_amount / 门店订单总额）**：
  - 定义：统计已支付或已完成订单的实付金额之和（`SUM(pay_amount)`），排除已取消订单（`order_status != 'cancelled'`，即 `order_status IN ('paid', 'completed')`）。
  - 数据集：`fact_order`；时间字段：`order_date`；计量列：`pay_amount`（元）。
  - 可按所属门店（`store_id` / 门店名称）分组汇总。
- **{MATERIAL_ONLY_METRIC_TITLE}（{MATERIAL_ONLY_METRIC_NAME}）**：
  - 定义：仅在本业务说明中约定的星帆零食铺内部运营口径——统计单笔实付金额不低于 `100` 元（`pay_amount >= 100`）且订单状态为已支付或已完成（`order_status IN ('paid', 'completed')`）的订单笔数（`COUNT(order_id)`）。
  - 数据集：`fact_order`；时间字段：`order_date`；计量列：`order_id`（笔）。
  - 可按所属门店（`store_id` / 门店名称）分组汇总。
"""


def find_material_only_line_range(spec_markdown: str) -> tuple[int, int]:
    """Return 1-based inclusive (line_start, line_end) of the attachment-only metric block."""
    lines = spec_markdown.splitlines()
    start = None
    end = None
    for idx, line in enumerate(lines, start=1):
        if MATERIAL_ONLY_METRIC_NAME in line or MATERIAL_ONLY_METRIC_TITLE in line:
            start = idx
            end = idx
        elif start is not None:
            if line.startswith(("  -", "    ")):
                end = idx
            else:
                break
    if start is None or end is None:
        raise ValueError("Attachment-only metric block not found in business spec markdown")
    return start, end


@dataclass
class RetailFixture:
    schema: str
    ro_user: str
    ro_password: str
    tables: tuple[str, ...] = EXPECTED_TABLES


def create_retail_fixture(doris: DorisClient, schema: str | None = None) -> RetailFixture:
    """Create an isolated fictional retail database, seed rows, and grant read-only user."""
    target_schema = validate_identifier(schema or generate_schema_name())
    if target_schema in doris.list_databases():
        raise RuntimeError(f"Refusing to overwrite existing Doris database `{target_schema}`")

    ro_user = f"of_ff_{secrets.token_hex(4)}"
    ro_password = secrets.token_hex(16)

    doris.execute(f"CREATE DATABASE `{target_schema}`;")
    try:
        doris.execute(build_retail_table_ddl(target_schema))
        doris.execute(build_retail_seed_dml(target_schema))
        doris.create_readonly_user(ro_user, ro_password, (target_schema,))
        created_tables = tuple(sorted(doris.list_tables(target_schema)))
        if set(created_tables) != set(EXPECTED_TABLES):
            raise RuntimeError(
                f"Expected tables {EXPECTED_TABLES} in `{target_schema}`, got {created_tables}"
            )
        return RetailFixture(
            schema=target_schema,
            ro_user=ro_user,
            ro_password=ro_password,
            tables=created_tables,
        )
    except Exception:
        with suppress(Exception):
            doris.drop_user(ro_user)
        with suppress(Exception):
            doris.drop_synthetic_schema(target_schema)
        raise


def cleanup_retail_fixture(doris: DorisClient, fixture: RetailFixture) -> None:
    """Drop only the per-run fictional Doris user and schema."""
    with suppress(Exception):
        doris.drop_user(fixture.ro_user)
    with suppress(Exception):
        doris.drop_synthetic_schema(fixture.schema)
