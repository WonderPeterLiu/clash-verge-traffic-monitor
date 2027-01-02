from __future__ import annotations

import csv
import io
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from clash_traffic_monitor.analytics import (
    Analytics,
    AnalyticsError,
    Filters,
    parse_limit,
    parse_time_ms,
    render_report_csv,
    render_report_markdown,
    resolve_filters,
)
from clash_traffic_monitor.models import ObservedConnection
from clash_traffic_monitor.storage import Storage

TZ = ZoneInfo("Asia/Shanghai")


def ep(year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, second, tzinfo=TZ).timestamp() * 1000)


def conn(
    cid: str,
    started_at: int,
    *,
    app: str = "Google Chrome",
    site: str = "example.com",
    node: str = "日本02",
    group: str = "宝妈云",
    sub: str = "宝妈云",
    up: int = 0,
    down: int = 0,
    last_seen_at: int | None = None,
) -> ObservedConnection:
    return ObservedConnection(
        id=cid,
        started_at=started_at,
        last_seen_at=last_seen_at if last_seen_at is not None else started_at + 500,
        app=app,
        site=site,
        proxy_node=node,
        proxy_group=group,
        subscription=sub,
        network="tcp",
        connection_type="HTTP",
        rule="Domain",
        upload_bytes=up,
        download_bytes=down,
        chains=(node,),
    )


class AnalyticsTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.storage = Storage(Path(self._tmp.name) / "traffic.db")
        self.analytics = Analytics(self.storage, tz=TZ)
        self._seed()

    def tearDown(self) -> None:
        self.storage.close()
        self._tmp.cleanup()

    def _seed(self) -> None:
        # 2026-12-29 当天：c1、c2 走代理；c3 直连且未知应用；c4 被拦截
        self.t1 = ep(2026, 12, 29, 10, 0)
        self.storage.sync_snapshot(
            [
                conn("c1", self.t1, up=100, down=200, last_seen_at=ep(2026, 12, 29, 10, 0, 1)),
                conn(
                    "c2",
                    ep(2026, 12, 29, 10, 30),
                    app="WeChat",
                    site="weixin.qq.com",
                    node="日本03",
                    up=1000,
                    down=2000,
                    last_seen_at=ep(2026, 12, 29, 10, 31),
                ),
            ],
            ep(2026, 12, 29, 10, 31),
        )
        # c1 字节增长；最后一份快照里只剩 c3、c4、c5、c6，因此 c1、c2 变为已结束
        self.storage.sync_snapshot(
            [
                conn(
                    "c1",
                    self.t1,
                    up=150,
                    down=400,
                    last_seen_at=ep(2026, 12, 29, 10, 40),
                ),
                conn(
                    "c3",
                    ep(2026, 12, 29, 11, 15),
                    app="未知应用",
                    site="192.168.1.10",
                    node="DIRECT",
                    group="",
                    sub="直连",
                    up=10,
                    down=20,
                    last_seen_at=ep(2026, 12, 29, 11, 20),
                ),
                conn(
                    "c4",
                    ep(2026, 12, 29, 11, 40),
                    app="WorkBuddy",
                    site="www.workbuddy.cn",
                    node="REJECT",
                    group="",
                    sub="拦截",
                    up=5,
                    down=0,
                    last_seen_at=ep(2026, 12, 29, 11, 41),
                ),
                conn(
                    "c5",
                    ep(2026, 12, 28, 23, 30),
                    up=300,
                    down=600,
                    last_seen_at=ep(2026, 12, 28, 23, 40),
                ),
                conn(
                    "c6",
                    ep(2026, 12, 20, 8, 0),
                    app="Safari",
                    site="apple.com",
                    node="DIRECT",
                    group="",
                    sub="直连",
                    up=7,
                    down=8,
                    last_seen_at=ep(2026, 12, 20, 8, 1),
                ),
            ],
            ep(2026, 12, 29, 11, 41),
        )
        # 第三份快照不再包含 c1，使其归档为已结束（c3、c4、c5、c6 仍活跃）
        self.storage.sync_snapshot(
            [
                conn("c3", ep(2026, 12, 29, 11, 15), app="未知应用", site="192.168.1.10", node="DIRECT",
                     group="", sub="直连", up=10, down=20, last_seen_at=ep(2026, 12, 29, 11, 20)),
                conn("c4", ep(2026, 12, 29, 11, 40), app="WorkBuddy", site="www.workbuddy.cn", node="REJECT",
                     group="", sub="拦截", up=5, down=0, last_seen_at=ep(2026, 12, 29, 11, 41)),
                conn("c5", ep(2026, 12, 28, 23, 30), up=300, down=600, last_seen_at=ep(2026, 12, 28, 23, 40)),
                conn("c6", ep(2026, 12, 20, 8, 0), app="Safari", site="apple.com", node="DIRECT",
                     group="", sub="直连", up=7, down=8, last_seen_at=ep(2026, 12, 20, 8, 1)),
            ],
            ep(2026, 12, 29, 12, 0),
        )

    def day_window(self) -> Filters:
        return Filters(since_ms=ep(2026, 12, 29, 0, 0), until_ms=ep(2026, 12, 30, 0, 0), range_key="1d")


class OverviewTests(AnalyticsTestBase):
    def test_all_time_totals_and_breakdown(self) -> None:
        f = Filters(since_ms=None, until_ms=ep(2026, 12, 31, 0, 0), range_key="all")
        ov = self.analytics.overview(f)
        self.assertEqual(ov["totals"], {"upload": 1472, "download": 3028, "total": 4500, "connections": 6, "active": 4})
        self.assertEqual((ov["proxied"]["upload"], ov["proxied"]["download"], ov["proxied"]["total"]), (1450, 3000, 4450))
        self.assertEqual((ov["proxied"]["connections"], ov["proxied"]["nodes"]), (3, 2))
        self.assertEqual((ov["direct"]["total"], ov["direct"]["connections"]), (45, 2))
        self.assertEqual((ov["blocked"]["total"], ov["blocked"]["connections"]), (5, 1))
        self.assertEqual((ov["unknown_app"]["total"], ov["unknown_app"]["connections"]), (30, 1))
        # 分类互斥且加总等于总量
        self.assertEqual(ov["proxied"]["total"] + ov["direct"]["total"] + ov["blocked"]["total"], ov["totals"]["total"])
        self.assertAlmostEqual(ov["proxied"]["share"] + ov["direct"]["share"] + ov["blocked"]["share"], 1.0, places=5)
        self.assertEqual([s["key"] for s in ov["subscriptions"]], ["宝妈云", "直连", "拦截"])
        self.assertEqual([s["total"] for s in ov["subscriptions"]], [4450, 45, 5])
        self.assertTrue(ov["subscriptions"][0]["is_proxied"])
        self.assertFalse(ov["subscriptions"][1]["is_proxied"])

    def test_single_day_window(self) -> None:
        ov = self.analytics.overview(self.day_window())
        self.assertEqual(ov["totals"], {"upload": 1165, "download": 2420, "total": 3585, "connections": 4, "active": 2})
        self.assertEqual((ov["proxied"]["total"], ov["direct"]["total"], ov["blocked"]["total"]), (3550, 30, 5))
        self.assertEqual(ov["range"], {"since": ep(2026, 12, 29, 0, 0), "until": ep(2026, 12, 30, 0, 0)})

    def test_empty_range(self) -> None:
        f = Filters(since_ms=ep(2026, 1, 1), until_ms=ep(2026, 1, 2), range_key="custom")
        ov = self.analytics.overview(f)
        self.assertEqual(ov["totals"]["total"], 0)
        self.assertEqual(ov["subscriptions"], [])
        self.assertEqual(ov["proxied"]["share"], 0.0)


class FiltersTests(AnalyticsTestBase):
    def test_each_dimension_and_combination(self) -> None:
        base = self.day_window()
        cases = [
            ({"subscription": "宝妈云"}, 2, 3550),
            ({"node": "日本02"}, 1, 550),
            ({"site": "example.com"}, 1, 550),
            ({"app": "Google Chrome"}, 1, 550),
            ({"search": "WORKBUDDY"}, 1, 5),
            ({"search": "example"}, 1, 550),
            ({"search": "宝妈"}, 2, 3550),
            ({"subscription": "宝妈云", "site": "example.com", "app": "Google Chrome"}, 1, 550),
            ({"subscription": "直连"}, 1, 30),
            ({"app": "不存在"}, 0, 0),
        ]
        for extra, count, total in cases:
            f = Filters(since_ms=base.since_ms, until_ms=base.until_ms, **extra)
            ov = self.analytics.overview(f)
            self.assertEqual((ov["totals"]["connections"], ov["totals"]["total"]), (count, total), msg=str(extra))

    def test_exact_match_for_dimensions(self) -> None:
        f = Filters(since_ms=ep(2026, 12, 29, 0, 0), until_ms=ep(2026, 12, 30, 0, 0), site="example")
        self.assertEqual(self.analytics.overview(f)["totals"]["total"], 0)


class RankingsTests(AnalyticsTestBase):
    def test_rankings_order_and_limit(self) -> None:
        rk = self.analytics.rankings(self.day_window(), limit=2)
        self.assertEqual(rk["totals"], {"connections": 4, "upload": 1165, "download": 2420, "total": 3585})
        self.assertEqual([(n["key"], n["total"]) for n in rk["nodes"]], [("日本03", 3000), ("日本02", 550)])
        self.assertEqual([(n["key"], n["total"]) for n in rk["sites"]], [("weixin.qq.com", 3000), ("example.com", 550)])
        self.assertEqual([(n["key"], n["total"]) for n in rk["apps"]], [("WeChat", 3000), ("Google Chrome", 550)])
        self.assertEqual([(s["key"], s["total"]) for s in rk["subscriptions"]], [("宝妈云", 3550), ("直连", 30)])
        self.assertEqual(rk["nodes"][0]["subscription"], "宝妈云")
        self.assertAlmostEqual(rk["nodes"][0]["share"], 3000 / 3585, places=5)
        # 排行各项之和与总览一致
        full = self.analytics.rankings(self.day_window(), limit=100)
        self.assertEqual(sum(x["total"] for x in full["apps"]), 3585)
        self.assertEqual(sum(x["total"] for x in full["sites"]), 3585)
        self.assertEqual(sum(x["total"] for x in full["nodes"]), 3585)
        self.assertEqual(sum(x["total"] for x in full["subscriptions"]), 3585)

    def test_rankings_deepen_metrics_compare_and_others(self) -> None:
        rk = self.analytics.rankings(self.day_window(), limit=2)
        nodes = {n["key"]: n for n in rk["nodes"]}
        self.assertEqual(nodes["日本03"]["avg_bytes"], 3000)
        self.assertEqual(nodes["日本02"]["avg_bytes"], 550)
        # 上一周期（12-28）仅有 c5：日本02（900）
        self.assertEqual(nodes["日本03"]["prev_total"], 0)
        self.assertEqual(nodes["日本03"]["delta_bytes"], 3000)
        self.assertIsNone(nodes["日本03"]["delta_ratio"])
        self.assertEqual(nodes["日本02"]["prev_total"], 900)
        self.assertEqual(nodes["日本02"]["delta_bytes"], -350)
        self.assertEqual(nodes["日本02"]["delta_ratio"], round(-350 / 900, 4))
        subs = {s["key"]: s for s in rk["subscriptions"]}
        self.assertEqual(subs["宝妈云"]["avg_bytes"], 1775)  # 3550 / 2 条连接
        self.assertEqual(subs["宝妈云"]["delta_ratio"], round((3550 - 900) / 900, 4))
        self.assertEqual(subs["直连"]["prev_total"], 0)
        self.assertIsNone(subs["直连"]["delta_ratio"])
        # 长尾聚合：超出 limit 的条目
        self.assertEqual(
            rk["others"]["nodes"],
            {"count": 2, "connections": 2, "upload": 15, "download": 20, "total": 35, "share": round(35 / 3585, 6)},
        )
        self.assertEqual(rk["others"]["subscriptions"]["count"], 1)
        self.assertEqual(rk["others"]["subscriptions"]["total"], 5)
        self.assertEqual(rk["others"]["apps"]["count"], 2)
        self.assertEqual(rk["others"]["sites"]["count"], 2)
        full = self.analytics.rankings(self.day_window(), limit=100)
        for dim in ("subscriptions", "nodes", "sites", "apps"):
            self.assertEqual(full["others"][dim]["count"], 0)
            self.assertEqual(full["others"][dim]["total"], 0)
        # “全部”范围没有上一等长周期，比较字段为 None
        all_rk = self.analytics.rankings(
            Filters(since_ms=None, until_ms=ep(2026, 12, 31, 0, 0), range_key="all"), limit=2
        )
        self.assertIsNone(all_rk["nodes"][0]["prev_total"])
        self.assertIsNone(all_rk["nodes"][0]["delta_bytes"])
        self.assertIsNone(all_rk["nodes"][0]["delta_ratio"])
        self.assertEqual(all_rk["others"]["nodes"]["count"], 2)

    def test_limit_validation(self) -> None:
        for bad in (0, 101, -1):
            with self.assertRaises(AnalyticsError):
                self.analytics.rankings(self.day_window(), limit=bad)


class TrendTests(AnalyticsTestBase):
    def test_hourly_trend_sums_match_overview(self) -> None:
        f = self.day_window()
        tr = self.analytics.trend(f, "1h")
        self.assertEqual(tr["interval"], "1h")
        self.assertEqual(len(tr["points"]), 25)
        self.assertEqual(sum(p["total"] for p in tr["points"]), 3585)
        self.assertEqual(sum(p["upload"] for p in tr["points"]), 1165)
        self.assertEqual(sum(p["download"] for p in tr["points"]), 2420)
        self.assertEqual(tr["points"][0]["bucket"], ep(2026, 12, 29, 0, 0))
        peak = tr["peak"]
        self.assertEqual(peak["bucket"], ep(2026, 12, 29, 10, 0))
        self.assertEqual((peak["upload"], peak["download"], peak["total"]), (1150, 2400, 3550))
        # 除峰值桶外其余桶都为 0（c3、c4 在同一小时以外各自的开销）
        nonzero = {p["bucket"]: p["total"] for p in tr["points"] if p["total"]}
        self.assertEqual(nonzero, {ep(2026, 12, 29, 10, 0): 3550, ep(2026, 12, 29, 11, 0): 35})

    def test_trend_respects_filters(self) -> None:
        f = Filters(since_ms=ep(2026, 12, 29, 0, 0), until_ms=ep(2026, 12, 30, 0, 0), subscription="宝妈云")
        tr = self.analytics.trend(f, "1h")
        self.assertEqual(sum(p["total"] for p in tr["points"]), 3550)

    def test_auto_interval_selection(self) -> None:
        now = ep(2026, 12, 29, 12, 0)
        expectations = [
            ("1h", "5m"),
            ("6h", "30m"),
            ("24h", "1h"),
            ("7d", "6h"),
            ("30d", "1d"),
        ]
        for range_key, interval in expectations:
            f = resolve_filters({"range": range_key}, now, TZ)
            self.assertEqual(self.analytics.trend(f, "auto")["interval"], interval, msg=range_key)

    def test_all_range_starts_from_earliest_record(self) -> None:
        f = Filters(since_ms=None, until_ms=ep(2026, 12, 31, 0, 0), range_key="all")
        tr = self.analytics.trend(f, "auto")
        self.assertEqual(tr["interval"], "6h")
        self.assertEqual(tr["since"], ep(2026, 12, 20, 8, 0))
        self.assertEqual(sum(p["total"] for p in tr["points"]), 4500)
        self.assertEqual(tr["points"][0]["bucket"], ep(2026, 12, 20, 6, 0))

    def test_all_range_empty_database(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            storage = Storage(Path(tmp) / "empty.db")
            try:
                analytics = Analytics(storage, tz=TZ)
                tr = analytics.trend(Filters(since_ms=None, until_ms=ep(2026, 12, 31), range_key="all"), "auto")
                self.assertEqual(tr["points"], [])
                self.assertIsNone(tr["peak"])
            finally:
                storage.close()

    def test_trend_compare_previous_period(self) -> None:
        # 2026-12-29 当日总流量 3585；上一周期 12-28 含 c5（900）
        f = self.day_window()
        tr = self.analytics.trend(f, "1h", compare=True)
        cmp = tr["compare"]
        self.assertEqual(cmp["start_ms"], ep(2026, 12, 28, 0, 0))
        self.assertEqual(cmp["end_ms"], ep(2026, 12, 29, 0, 0))
        self.assertEqual(
            cmp["totals"],
            {"upload": 300, "download": 600, "total": 900, "connections": 1},
        )
        self.assertEqual(cmp["delta_bytes"], 3585 - 900)
        self.assertEqual(cmp["delta_ratio"], round((3585 - 900) / 900, 4))
        # 未开启 compare 时 compare 为 None
        self.assertIsNone(self.analytics.trend(f, "1h")["compare"])

        # 沿用维度筛选：仅「宝妈云」当前 3550，上一周期仍为 900
        f_sub = Filters(
            since_ms=ep(2026, 12, 29, 0, 0),
            until_ms=ep(2026, 12, 30, 0, 0),
            subscription="宝妈云",
            range_key="custom",
        )
        cmp_sub = self.analytics.trend(f_sub, "1h", compare=True)["compare"]
        self.assertEqual(cmp_sub["totals"]["total"], 900)
        self.assertEqual(cmp_sub["delta_bytes"], 3550 - 900)

    def test_trend_compare_without_previous_data(self) -> None:
        # 12-20 仅 Safari 一条（15 B），上一周期 12-19 无数据
        f = Filters(
            since_ms=ep(2026, 12, 20, 0, 0),
            until_ms=ep(2026, 12, 21, 0, 0),
            app="Safari",
            range_key="custom",
        )
        cmp = self.analytics.trend(f, "1h", compare=True)["compare"]
        self.assertEqual(
            cmp["totals"],
            {"upload": 0, "download": 0, "total": 0, "connections": 0},
        )
        self.assertEqual(cmp["delta_bytes"], 15)
        self.assertIsNone(cmp["delta_ratio"])

        # “all”范围同样计算上一等长周期（早于最早记录，必为空）
        f_all = Filters(since_ms=None, until_ms=ep(2026, 12, 31, 0, 0), range_key="all")
        tr_all = self.analytics.trend(f_all, "auto", compare=True)
        self.assertEqual(tr_all["compare"]["totals"]["total"], 0)
        self.assertEqual(tr_all["compare"]["delta_bytes"], 4500)
        self.assertIsNone(tr_all["compare"]["delta_ratio"])
        self.assertEqual(tr_all["compare"]["end_ms"], tr_all["since"])
        self.assertEqual(
            tr_all["compare"]["start_ms"], tr_all["since"] - (ep(2026, 12, 31, 0, 0) - tr_all["since"])
        )

    def test_invalid_interval(self) -> None:
        with self.assertRaises(AnalyticsError):
            self.analytics.trend(self.day_window(), "2m")
        for bad in ("2m", "15m", "2h"):
            with self.assertRaises(AnalyticsError):
                self.analytics.trend(self.day_window(), bad)

    def test_too_many_buckets_rejected(self) -> None:
        f = Filters(since_ms=ep(2026, 1, 1), until_ms=ep(2026, 12, 31), range_key="custom")
        with self.assertRaises(AnalyticsError):
            self.analytics.trend(f, "5m")


class DetailsAndExportTests(AnalyticsTestBase):
    def test_details_sorting_and_pagination(self) -> None:
        f = self.day_window()
        page1 = self.analytics.details(f, page=1, page_size=2, sort="total", order="desc")
        self.assertEqual((page1["total"], page1["pages"], page1["page"]), (4, 2, 1))
        self.assertEqual([(i["app"], i["total"]) for i in page1["items"]], [("WeChat", 3000), ("Google Chrome", 550)])
        self.assertEqual((page1["sort"], page1["order"]), ("total", "desc"))

        page2 = self.analytics.details(f, page=2, page_size=2, sort="total", order="desc")
        self.assertEqual([(i["app"], i["total"]) for i in page2["items"]], [("未知应用", 30), ("WorkBuddy", 5)])
        # 超出页码时收敛到最后一页
        clamped = self.analytics.details(f, page=99, page_size=2, sort="total", order="desc")
        self.assertEqual(clamped["page"], 2)

        asc = self.analytics.details(f, page=1, page_size=10, sort="upload", order="asc")
        self.assertEqual([i["upload"] for i in asc["items"]], [5, 10, 150, 1000])

        by_time = self.analytics.details(f, page=1, page_size=10, sort="time", order="desc")
        self.assertEqual([i["app"] for i in by_time["items"]], ["WorkBuddy", "未知应用", "WeChat", "Google Chrome"])
        first = by_time["items"][0]
        self.assertEqual((first["site"], first["proxy_node"], first["subscription"]), ("www.workbuddy.cn", "REJECT", "拦截"))
        self.assertTrue(first["active"])
        self.assertEqual((first["network"], first["connection_type"], first["rule"]), ("tcp", "HTTP", "Domain"))
        ended = by_time["items"][-1]
        self.assertFalse(ended["active"])
        self.assertIsNotNone(ended["ended_at"])

    def test_details_field_shape_and_active_flags(self) -> None:
        d = self.analytics.details(self.day_window(), page=1, page_size=10, sort="time", order="asc")
        self.assertEqual(
            set(d["items"][0].keys()),
            {
                "started_at", "app", "site", "proxy_node", "subscription", "upload", "download",
                "total", "active", "ended_at", "last_seen_at", "network", "connection_type", "rule",
            },
        )
        self.assertEqual([i["active"] for i in d["items"]], [False, False, True, True])

    def test_invalid_sort_and_order(self) -> None:
        with self.assertRaises(AnalyticsError):
            self.analytics.details(self.day_window(), sort="site")
        with self.assertRaises(AnalyticsError):
            self.analytics.details(self.day_window(), order="sideways")

    def test_export_csv_contents_and_alignment(self) -> None:
        f = Filters(since_ms=ep(2026, 12, 29, 0, 0), until_ms=ep(2026, 12, 30, 0, 0), range_key="custom")
        text = self.analytics.export_csv(f, sort="time", order="asc")
        rows = list(csv.reader(io.StringIO(text)))
        self.assertEqual(
            rows[0],
            ["时间", "应用/工具", "访问网站", "代理节点", "订阅", "上传(字节)", "下载(字节)", "合计(字节)", "状态", "网络", "连接类型", "规则", "结束时间"],
        )
        self.assertEqual(len(rows), 5)
        self.assertEqual(
            rows[1][:9],
            ["2026-12-29T10:00:00+08:00", "Google Chrome", "example.com", "日本02", "宝妈云", "150", "400", "550", "已结束"],
        )
        self.assertEqual(rows[1][12], "2026-12-29T10:40:00+08:00")
        self.assertEqual(rows[4][:9], ["2026-12-29T11:40:00+08:00", "WorkBuddy", "www.workbuddy.cn", "REJECT", "拦截", "5", "0", "5", "活跃"])
        self.assertEqual(rows[4][12], "")
        # 导出的字节合计与总览一致
        total = sum(int(r[7]) for r in rows[1:])
        self.assertEqual(total, 3585)

    def test_export_csv_neutralizes_formula_injection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            storage = Storage(Path(tmp) / "inject.db")
            try:
                now = ep(2026, 12, 29, 12, 0)
                storage.sync_snapshot(
                    [
                        conn("x1", now, app="=cmd|' /C calc'!A0", site="example.com", up=1, down=1),
                        conn("x2", now, app="  leading", site="@SUM(A1)", up=1, down=1),
                        conn("x3", now, app="+danger", site="normal.com", up=1, down=1),
                        conn("x4", now, app="-danger", site="normal.com", up=1, down=1),
                    ],
                    now,
                )
                analytics = Analytics(storage, tz=TZ)
                f = Filters(since_ms=now - 3600_000, until_ms=now + 3600_000, range_key="custom")
                rows = list(csv.reader(io.StringIO(analytics.export_csv(f, sort="time", order="asc"))))
                apps = {r[1] for r in rows[1:]}
                sites = {r[2] for r in rows[1:]}
                self.assertIn("'=cmd|' /C calc'!A0", apps)
                self.assertIn("'+danger", apps)
                self.assertIn("'-danger", apps)
                self.assertIn("'@SUM(A1)", sites)
                self.assertIn("  leading", apps)
                # 时间列不受影响
                self.assertTrue(all(r[0].startswith("2026-12-29T12:00:00") for r in rows[1:]))
            finally:
                storage.close()


class OptionsTests(AnalyticsTestBase):
    def test_options_cover_all_dimensions(self) -> None:
        opts = self.analytics.options()
        self.assertEqual(
            [x["value"] for x in opts["subscriptions"]],
            ["宝妈云", "直连", "拦截"],
        )
        self.assertEqual(opts["subscriptions"][0]["total"], 4450)
        self.assertEqual([x["value"] for x in opts["nodes"]], ["日本03", "日本02", "DIRECT", "REJECT"])
        self.assertEqual([x["value"] for x in opts["apps"]], ["WeChat", "Google Chrome", "未知应用", "Safari", "WorkBuddy"])
        self.assertEqual([x["value"] for x in opts["sites"]][:2], ["weixin.qq.com", "example.com"])
        self.assertEqual(sum(x["total"] for x in opts["sites"]), 4500)
        self.assertEqual(set(opts.keys()), {"subscriptions", "nodes", "sites", "apps"})


class ReportTests(AnalyticsTestBase):
    def test_daily_report_totals_and_compare(self) -> None:
        report = self.analytics.report("day", "2026-12-29")
        self.assertEqual(report["kind"], "day")
        self.assertEqual(report["label"], "2026-12-29")
        self.assertEqual(report["totals"], {"upload": 1165, "download": 2420, "total": 3585, "connections": 4})
        self.assertEqual(report["compare"]["totals"]["total"], 900)
        self.assertEqual(report["compare"]["delta_bytes"], 2685)
        self.assertAlmostEqual(report["compare"]["delta_ratio"], 2.9833, places=4)
        self.assertEqual(report["subscriptions"][0]["key"], "宝妈云")
        self.assertEqual(report["subscriptions"][0]["total"], 3550)
        self.assertEqual(report["apps"][0]["key"], "WeChat")
        self.assertEqual(report["apps"][0]["total"], 3000)
        self.assertEqual(report["period"]["timezone"], "Asia/Shanghai")

    def test_weekly_report_spans_monday_to_monday(self) -> None:
        report = self.analytics.report("week", "2026-12-31")
        self.assertEqual(report["kind"], "week")
        self.assertEqual(report["label"], "2026-W53")
        # 12-28 00:00 ~ 2027-01-04 00:00：c5(900) + c1..c4(3585)
        self.assertEqual(report["totals"]["total"], 4485)
        # 上一周仅 c6（12-20）所在周，不在 12-21~12-28 区间内 → 无上周期数据
        self.assertEqual(report["compare"]["totals"]["total"], 0)
        self.assertIsNone(report["compare"]["delta_ratio"])

    def test_report_markdown_and_csv_render(self) -> None:
        report = self.analytics.report("day", "2026-12-29")
        md = render_report_markdown(report)
        self.assertIn("# 流量日报 · 2026-12-29", md)
        self.assertIn("较上一周期 +298.3%", md)
        self.assertIn("## 订阅用量", md)
        self.assertIn("| 宝妈云 |", md)
        rows = list(csv.reader(io.StringIO(render_report_csv(report))))
        self.assertEqual(rows[0][0], "section")
        totals = [row for row in rows if row[0] == "totals"]
        self.assertEqual(totals[0][4], "3585")
        self.assertTrue(any(row[0] == "apps" and row[1] == "WeChat" for row in rows))
        self.assertTrue(any(row[0] == "previous_totals" for row in rows))

    def test_report_validation_errors(self) -> None:
        with self.assertRaises(AnalyticsError):
            self.analytics.report("month", "2026-12-29")
        with self.assertRaises(AnalyticsError):
            self.analytics.report("day", "2026/12/29")
        with self.assertRaises(AnalyticsError):
            self.analytics.report("day", "2026-12-29", top_n=0)
        with self.assertRaises(AnalyticsError):
            self.analytics.report("day", "2026-12-29", top_n=21)

    def test_report_without_data_is_empty_not_error(self) -> None:
        report = self.analytics.report("day", "2020-01-01")
        self.assertEqual(report["totals"]["total"], 0)
        self.assertEqual(report["apps"], [])
        md = render_report_markdown(report)
        self.assertIn("（无数据）", md)


class FilterParsingTests(unittest.TestCase):
    def test_range_and_validation(self) -> None:
        now = ep(2026, 12, 29, 12, 0)
        f = resolve_filters({"range": "1h"}, now, TZ)
        self.assertEqual((f.since_ms, f.until_ms, f.range_key), (now - 3_600_000, now, "1h"))
        f = resolve_filters({"range": "all"}, now, TZ)
        self.assertEqual((f.since_ms, f.until_ms, f.range_key), (None, now, "all"))
        f = resolve_filters({}, now, TZ)
        self.assertEqual(f.range_key, "24h")
        for bad in ({"range": "42h"}, {"range": "24h", "since": "not-a-time"}, {"since": "2026-12-30T00:00", "until": "2026-12-29T00:00"}):
            with self.assertRaises(AnalyticsError, msg=str(bad)):
                resolve_filters(bad, now, TZ)

    def test_custom_window_and_formats(self) -> None:
        now = ep(2026, 12, 29, 12, 0)
        f = resolve_filters({"since": "2026-12-29T00:00:00", "until": "2026-12-29T06:00:00Z"}, now, TZ)
        self.assertEqual(f.range_key, "custom")
        self.assertEqual(f.since_ms, ep(2026, 12, 29, 0, 0))
        self.assertEqual(f.until_ms, ep(2026, 12, 29, 14, 0))  # 06:00 UTC = 14:00 +08

        f = resolve_filters({"since": "1766937600"}, now, TZ)  # epoch 秒
        self.assertEqual(f.since_ms, 1_766_937_600_000)
        self.assertEqual(f.until_ms, now)
        f = resolve_filters({"since": "1766937600000", "range": "1h"}, now, TZ)  # epoch 毫秒
        self.assertEqual((f.since_ms, f.until_ms), (1_766_937_600_000, now))
        f = resolve_filters({"range": "all", "until": "2026-12-29T00:00:00"}, now, TZ)
        self.assertIsNone(f.since_ms)

    def test_dimension_lengths_and_search_truncation(self) -> None:
        now = ep(2026, 12, 29, 12, 0)
        with self.assertRaises(AnalyticsError):
            resolve_filters({"subscription": "x" * 201}, now, TZ)
        f = resolve_filters({"search": "  " + "y" * 150}, now, TZ)
        self.assertEqual(len(f.search), 100)
        f = resolve_filters({"subscription": " 宝妈云 ", "node": ["日本02", "日本03"], "search": "   "}, now, TZ)
        self.assertEqual((f.subscription, f.node, f.search), ("宝妈云", "日本02", None))

    def test_parse_time_and_limit_helpers(self) -> None:
        self.assertEqual(parse_time_ms("1766937600", TZ), 1_766_937_600_000)
        self.assertEqual(parse_limit(None, 10, 100), 10)
        self.assertEqual(parse_limit("50", 10, 100), 50)
        for bad in ("0", "101", "abc", "-3"):
            with self.assertRaises(AnalyticsError):
                parse_limit(bad, 10, 100)
        with self.assertRaises(AnalyticsError):
            parse_limit("x", 1, 10, "page")


class TimezoneEdgeTests(unittest.TestCase):
    def test_dst_transition_buckets_stay_aligned(self) -> None:
        """夏令时切换日按本地墙上时间步进，不出现重复/缺失桶。"""
        ny = ZoneInfo("America/New_York")
        with tempfile.TemporaryDirectory() as tmp:
            storage = Storage(Path(tmp) / "dst.db")
            try:
                analytics = Analytics(storage, tz=ny)
                start = int(datetime(2026, 3, 8, 0, 0, tzinfo=ny).timestamp() * 1000)
                end = int(datetime(2026, 3, 9, 0, 0, tzinfo=ny).timestamp() * 1000)
                started = int(datetime(2026, 3, 8, 3, 30, tzinfo=ny).timestamp() * 1000)
                storage.sync_snapshot([conn("d1", started, up=10, down=20)], started + 1000)
                tr = analytics.trend(Filters(since_ms=start, until_ms=end, range_key="custom"), "1h")
                buckets = [p["bucket"] for p in tr["points"]]
                self.assertEqual(len(buckets), len(set(buckets)))
                self.assertEqual(sum(p["total"] for p in tr["points"]), 30)
                self.assertEqual(len(tr["points"]), 24)  # 23 个本地小时 + 右端点所在的 24:00 边界桶
            finally:
                storage.close()

    def test_dst_fallback_repeated_hour_buckets_are_distinct(self) -> None:
        """秋令时回拨当天，重复的本地 01:00 小时生成两个不同时间戳的桶，流量不被吞并。"""
        ny = ZoneInfo("America/New_York")
        with tempfile.TemporaryDirectory() as tmp:
            storage = Storage(Path(tmp) / "dst-fallback.db")
            try:
                analytics = Analytics(storage, tz=ny)
                start = int(datetime(2026, 11, 1, 0, 0, tzinfo=ny).timestamp() * 1000)
                end = int(datetime(2026, 11, 2, 0, 0, tzinfo=ny).timestamp() * 1000)
                first_one = int(datetime(2026, 11, 1, 1, 30, tzinfo=ny, fold=0).timestamp() * 1000)
                second_one = int(datetime(2026, 11, 1, 1, 30, tzinfo=ny, fold=1).timestamp() * 1000)
                self.assertNotEqual(first_one, second_one)
                storage.sync_snapshot(
                    [conn("d1", first_one, up=10, down=20), conn("d2", second_one, up=100, down=200, app="WeChat")],
                    second_one + 1000,
                )
                tr = analytics.trend(Filters(since_ms=start, until_ms=end, range_key="custom"), "1h")
                buckets = [p["bucket"] for p in tr["points"]]
                self.assertEqual(len(buckets), len(set(buckets)))
                self.assertEqual(len(buckets), 26)  # 25 个真实小时 + 右端点边界桶
                self.assertEqual(sum(p["total"] for p in tr["points"]), 330)
                nonzero = [p for p in tr["points"] if p["total"]]
                self.assertEqual([p["total"] for p in nonzero], [30, 300])
            finally:
                storage.close()


if __name__ == "__main__":
    unittest.main()
