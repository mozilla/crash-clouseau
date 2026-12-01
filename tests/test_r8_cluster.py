# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

# Retraced Fenix Java stacks on Postgres: a retraced shape is one cluster across R8's per-build
# signatures, and a stored stack keeps the positions the R8 mapping left ambiguous.
#   DATABASE_URL=postgresql://clouseau:passwd@localhost:55432/clouseau_test \
#     REDIS_URL=redis://localhost:6379/0 uv run python -m unittest tests.test_r8_cluster
import os

os.environ.setdefault("DATABASE_URL", "sqlite://")

import unittest  # noqa: E402
from datetime import datetime, timezone  # noqa: E402

from crashclouseau import db, models  # noqa: E402

SHAPE = ("java.lang.RuntimeException | mozilla.components.browser.engine.gecko.GeckoEngine."
         "_init_$lambda$1(GeckoEngine.kt) | org.mozilla.geckoview.GeckoRuntime$1.handleMessage"
         "(GeckoRuntime.java)")


def _is_postgres():
    try:
        return db.engine.dialect.name == "postgresql"
    except Exception:
        return False


@unittest.skipUnless(_is_postgres(), "the cluster query reads the dossiers' JSONB")
class TestClusters(unittest.TestCase):
    def setUp(self):
        models.create()
        self.builds = []
        for day in (19, 20):
            build = models.Build(datetime(2026, 11, day, 21, 19, 19, tzinfo=timezone.utc),
                                 "Fenix", "nightly", "163.0a1", None)
            db.session.add(build)
            self.builds.append(build)
        db.session.commit()
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        db.session.rollback()
        for model in (models.Dossier, models.R8Stack, models.CrashStack, models.UUID,
                      models.R8Proto):
            db.session.query(model).delete()
        for build in self.builds:
            db.session.delete(build)
        db.session.commit()

    def _pair(self, proto):
        """The same crash site on two builds, under two R8 spellings of its signature."""
        for i, (spelling, build) in enumerate(zip(("og4", "pk7"), self.builds)):
            sig = models.Signature.get_id(
                "java.lang.RuntimeException: at {}.onShutdown(R8$$SyntheticClass:5)".format(spelling))
            models.UUID.add("u{}".format(i), sig, proto, build.id)
        models.Dossier.upsert("u0", payload={"dossier": {}}, status="done")

    def test_a_retraced_shape_spans_the_signatures(self):
        self._pair(models.R8_PROTO_PREFIX + SHAPE)
        self.assertTrue(models.UUID.proto_already_analyzed("u1"))

    def test_an_obfuscated_shape_keeps_its_signature(self):
        self._pair("java | " + SHAPE)
        self.assertFalse(models.UUID.proto_already_analyzed("u1"))

    def test_the_tables_exist_on_a_long_lived_db(self):
        for name in ("r8_protos", "r8_stacks"):
            self.assertIn(name, models._ADDED_TABLES)
            self.assertTrue(db.inspect(db.engine).has_table(name))


@unittest.skipUnless(_is_postgres(), "get_by_uuid joins the scored changesets")
class TestAmbiguousFrames(unittest.TestCase):
    def setUp(self):
        models.create()
        when = datetime(2026, 11, 19, 21, 19, 19, tzinfo=timezone.utc)
        self.node = models.Node("nightly", {"node": "55b1289e3236", "date": when,
                                            "backedout": False, "merge": False, "bug": None,
                                            "author": []})
        db.session.add(self.node)
        db.session.commit()
        self.build = models.Build(when, "Fenix", "nightly", "163.0a1", self.node.id)
        db.session.add(self.build)
        db.session.commit()
        models.UUID.add("ua", models.Signature.get_id("S"), "p", self.build.id)
        models.UUID.set_analyzed("ua", False)
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        db.session.rollback()
        for model in (models.R8Stack, models.CrashStack, models.UUID):
            db.session.query(model).delete()
        db.session.delete(self.build)
        db.session.delete(self.node)
        db.session.commit()

    def test_round_trip(self):
        frames = [dict(stackpos=i, original="at a.B.c(B.kt:{})".format(10 + i), module="a.B",
                       filename="", function="c", line=10 + i, node="", internal=True,
                       changesets={}, line_trusted=(i != 1)) for i in range(3)]
        models.CrashStack.put_frames("ua", {"frames": frames, "hash": "h", "r8_task": "T"}, True)
        models.UUID.add_stack_hash("ua", "", "jh")
        stack, info = models.CrashStack.get_by_uuid("ua")
        self.assertTrue(info["r8_retraced"])
        self.assertEqual([f["line_trusted"] for f in stack["frames"]], [True, False, True])
        self.assertEqual([f["line_ambiguous"] for f in stack["frames"]], [False, True, False])


if __name__ == "__main__":
    unittest.main()
