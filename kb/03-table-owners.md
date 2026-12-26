# 表资产与变更窗口台账

> 数据规模与写入 QPS 为仿真基准数据。高写入表的索引变更必须对应变更窗口并知会 owner。

## 4.1 orders 订单表
<!-- cite: owner-orders -->
<!-- tags: orders 订单 写入 QPS 350 变更窗口 周三 owner 交易域 -->
表大小约 4 万行，写入 QPS 约 350，owner 为交易域-王工，变更窗口为周三 02:00-04:00。该表是交易主表，索引变更需重点评估写放大；一次变更建议不超过 4 个新索引，并把等值条件合并为复合索引以减少索引数量。

## 4.2 order_items 订单明细表
<!-- cite: owner-order-items -->
<!-- tags: order_items 明细 写入 QPS 400 关联 order_id product_id 窗口 -->
表大小约 12 万行，写入 QPS 约 400，owner 为交易域-王工，变更窗口为周三 02:00-04:00。order_id、product_id 是高频关联列，但当前均无索引，导致 JOIN 时反复扫描明细表；建议成对设计关联索引并注意覆盖查询需要。

## 4.3 audit_logs 审计日志表
<!-- cite: owner-audit-logs -->
<!-- tags: audit_logs 审计 写入 QPS 900 只允许一个 附加索引 周四 窗口 -->
表大小约 8 万行，写入 QPS 约 900（全库最高），owner 为平台域-李工，变更窗口为周四 02:00-03:00。规范要求该表一次变更只允许新增 1 个索引；所有审计类查询（按订单号、按操作类型）应尽量合并到同一个复合索引中承接，无法合并的放到下一变更窗口处理。

## 4.4 products 与 customers 低写入表
<!-- cite: owner-low-write -->
<!-- tags: products customers 商品 客户 低写入 只读 QPS 窗口 -->
products 表约 6 万行（写入 QPS 约 20），customers 表约 5000 行（写入 QPS 约 10），owner 分别为商品域-赵工、营销域-孙工，变更窗口在周五。低写入表的索引写放大风险较小，但商品名称模糊搜索（LIKE '%关键词%'）属于索引无法解决的问题，应走全文检索或业务改写。
