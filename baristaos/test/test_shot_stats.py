"""Usage stats and the CSV export, on both storage backends."""

import csv
import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

import jsonschema

from baristaos.shot_history import ShotReadError
from baristaos.shot_stats import CSV_COLUMNS, shots_csv, usage_stats
from baristaos.storage import JSON, SQLITE, open_stores
from baristaos.test.test_contracts import _response_schema
from baristaos.test.test_dashboard_logic import call
from baristaos.water_tank import WaterTank
from baristaos.web.status_server import StatusServer

PAGE = (Path(__file__).resolve().parents[1] / "web/static/index.html").read_text(
    encoding="utf-8"
)
# A Wednesday.
TODAY = date(2026, 12, 9)


def _shot(day, seconds=30.0, ml=40.0, suspect=False):
    # Noon on the test machine's own clock, so the local day is ``day``.
    stamp = datetime(day.year, day.month, day.day, 12).astimezone()
    return {
        "started_at": stamp.isoformat(timespec="seconds"),
        "seconds": seconds,
        "ml": ml,
        "volume_suspect": suspect,
    }


def _rows(data):
    return list(csv.reader(io.StringIO(data.decode("utf-8-sig"), newline="")))


class TestUsageStats(unittest.TestCase):
    def test_days_weeks_and_averages(self):
        stats = usage_stats(
            [
                _shot(TODAY, seconds=30.0, ml=40.0),
                _shot(TODAY, seconds=25.0, ml=30.0),
                _shot(TODAY - timedelta(days=6)),
                # Monday of this week, and the Sunday before it.
                _shot(date(2026, 12, 7)),
                _shot(date(2026, 12, 6)),
                # Dated outside both lists: only in the totals.
                _shot(date(2020, 1, 1)),
            ],
            TODAY,
        )
        self.assertEqual(stats["count"], 6)
        self.assertEqual(stats["water_ml"], 230.0)
        self.assertEqual(stats["average_seconds"], 29.2)
        self.assertEqual(stats["average_ml"], 38.3)
        self.assertEqual([d["shots"] for d in stats["days"]], [1, 0, 0, 1, 1, 0, 2])
        self.assertEqual(stats["days"][-1]["date"], "2026-12-09")
        self.assertEqual([w["shots"] for w in stats["weeks"]], [0, 0, 0, 0, 0, 0, 2, 3])
        self.assertEqual(stats["weeks"][-1]["start"], "2026-12-07")

    def test_a_suspect_volume_counts_as_a_shot_but_not_as_water(self):
        stats = usage_stats(
            [_shot(TODAY, ml=40.0), _shot(TODAY, ml=900.0, suspect=True)], TODAY
        )
        self.assertEqual(stats["count"], 2)
        self.assertEqual(stats["suspect_shots"], 1)
        self.assertEqual(stats["water_ml"], 40.0)
        self.assertEqual(stats["average_ml"], 40.0)

    def test_only_suspect_volumes_have_no_average_volume(self):
        stats = usage_stats([_shot(TODAY, ml=900.0, suspect=True)], TODAY)
        self.assertIsNone(stats["average_ml"])
        self.assertEqual(stats["average_seconds"], 30.0)


class TestShotsCsv(unittest.TestCase):
    def test_text_is_quoted_and_never_a_formula(self):
        texts = ['Guji, "natural"', "קפה é", "=1+1", "@cmd", "-2", "+x", "two\nlines"]
        rows = _rows(shots_csv({"id": n, "bean": t} for n, t in enumerate(texts)))
        bean = CSV_COLUMNS.index("bean")
        self.assertEqual(
            [row[bean] for row in rows[1:]],
            texts[:2] + ["'=1+1", "'@cmd", "-2", "'+x", "two\nlines"],
        )

    def test_a_lone_surrogate_still_makes_a_file(self):
        rows = _rows(shots_csv([{"id": 1, "bean": "קפה 😀", "note": "Syrupy \ud800"}]))
        row = dict(zip(rows[0], rows[1]))
        self.assertEqual((row["bean"], row["note"]), ("קפה 😀", "Syrupy \ufffd"))


class TestRoutes(unittest.TestCase):
    def _client(self, backend):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        stores = open_stores(
            backend,
            *(
                os.path.join(folder.name, name)
                for name in ("shots.json", "references.json", "beans.json")
            ),
            sim=False,
        )
        self.addCleanup(stores.close)
        self.stores = stores
        server = StatusServer(tank=WaterTank(state_path=None), stores=stores)
        return server.app.test_client()

    def _save(self, seconds, ml):
        history = self.stores.shot_history
        history.open()
        history.sample(0.0, 9.0, 1.2, 1.5)
        history.sample(seconds, 9.0, 1.2, 1.5)
        return history.commit(seconds, ml)

    def test_saved_shots_on_both_backends(self):
        for backend in (SQLITE, JSON):
            with self.subTest(backend):
                client = self._client(backend)
                first = self._save(30.0, 40.0)
                self._save(20.0, 30.0)
                client.post(
                    f"/api/shots/{first['id']}",
                    json={"bean": "Guji, washed", "dose": 18, "rating": 4},
                    headers={"X-Espresso-Dashboard": "1"},
                )

                stats = client.get("/api/shots/stats").get_json()
                jsonschema.validate(stats, _response_schema("/api/shots/stats"))
                self.assertEqual(stats["count"], 2)
                self.assertEqual(stats["water_ml"], 70.0)
                self.assertEqual(stats["average_seconds"], 25.0)
                self.assertEqual(stats["average_ml"], 35.0)
                self.assertEqual(sum(d["shots"] for d in stats["days"]), 2)
                self.assertEqual(sum(w["shots"] for w in stats["weeks"]), 2)

                answer = client.get("/api/shots.csv")
                self.assertEqual(answer.status_code, 200)
                self.assertEqual(answer.mimetype, "text/csv")
                self.assertRegex(
                    answer.headers["Content-Disposition"],
                    r'^attachment; filename="baristaos-shots-\d{4}-\d\d-\d\d\.csv"$',
                )
                header, *rows = _rows(answer.data)
                self.assertEqual(tuple(header), CSV_COLUMNS)
                self.assertEqual(len(rows), 2)
                row = dict(zip(header, rows[0]))
                self.assertEqual(row["id"], str(first["id"]))
                self.assertEqual(row["started_at"], first["started_at"])
                self.assertEqual(row["bean"], "Guji, washed")
                self.assertEqual(row["dose"], "18.0")
                self.assertEqual(row["rating"], "4")
                self.assertEqual(row["note"], "")
                self.assertEqual(row["volume_suspect"], "false")

    def test_every_served_summary_field_has_a_column(self):
        client = self._client(JSON)
        self._save(30.0, 40.0)
        summary = client.get("/api/shots").get_json()["shots"][0]
        self.assertLessEqual(set(summary), set(CSV_COLUMNS))

    def test_no_saved_shots(self):
        for backend in (SQLITE, JSON):
            with self.subTest(backend):
                client = self._client(backend)
                stats = client.get("/api/shots/stats").get_json()
                jsonschema.validate(stats, _response_schema("/api/shots/stats"))
                self.assertEqual((stats["count"], stats["water_ml"]), (0, 0))
                self.assertIsNone(stats["average_seconds"])
                rows = _rows(client.get("/api/shots.csv").data)
                self.assertEqual(rows, [list(CSV_COLUMNS)])

    def test_both_are_read_only(self):
        client = self._client(JSON)
        for path in ("/api/shots/stats", "/api/shots.csv"):
            for method in ("post", "put", "delete"):
                self.assertEqual(getattr(client, method)(path).status_code, 405)

    def test_unreadable_shots_answer_503(self):
        client = self._client(SQLITE)
        with mock.patch.object(
            self.stores.shot_history, "list_payload", side_effect=ShotReadError("disk")
        ), redirect_stdout(io.StringIO()):
            for path in ("/api/shots/stats", "/api/shots.csv"):
                answer = client.get(path)
                self.assertEqual(answer.status_code, 503)
                self.assertEqual(answer.get_json(), {"error": "shot not read"})


class TestStatsSection(unittest.TestCase):
    def test_figures_and_bars(self):
        view = call(
            "logic.shotStatsView({count: 3, water_ml: 12345, suspect_shots: 1,"
            " average_seconds: 27.45, average_ml: 36,"
            ' days: [{date: "2026-12-08", shots: 1}, {date: "2026-12-09", shots: 2}],'
            ' weeks: [{start: "2026-12-07", shots: 3}]}, Date.UTC(2026, 11, 9))'
        )
        self.assertEqual(
            [figure["value"] for figure in view["figures"]],
            ["3", "12.3 L", "27.4 s", "36.0 ml"],
        )
        self.assertEqual([bar["height"] for bar in view["days"]], [50, 100])
        self.assertTrue(all(bar["label"] for bar in view["days"] + view["weeks"]))
        self.assertIn("1 shot with an unreliable volume", view["note"])

    def test_no_saved_shots_reads_zero(self):
        view = call(
            "logic.shotStatsView({count: 0, water_ml: 0, suspect_shots: 0,"
            " average_seconds: null, average_ml: null, days: [], weeks: []})"
        )
        self.assertEqual(
            [figure["value"] for figure in view["figures"]],
            ["0", "0 ml", "0.0 s", "0.0 ml"],
        )
        self.assertEqual(view["note"], "No saved shots yet.")
        self.assertEqual((view["days"], view["weeks"]), ([], []))

    def test_only_suspect_volumes_show_no_average_volume(self):
        view = call(
            "logic.shotStatsView({count: 1, water_ml: 0, suspect_shots: 1,"
            " average_seconds: 30, average_ml: null, days: [], weeks: []})"
        )
        self.assertEqual(
            [figure["value"] for figure in view["figures"]],
            ["1", "0 ml", "30.0 s", "—"],
        )

    def test_an_unreadable_answer_has_no_view(self):
        self.assertIsNone(call("logic.shotStatsView({})"))

    def test_the_page_offers_the_download(self):
        self.assertRegex(PAGE, r'<a [^>]*href="/api/shots\.csv" download>Download CSV<')
