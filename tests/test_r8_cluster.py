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

from crashclouseau import db, models, utils  # noqa: E402

SHAPE = ("java.lang.RuntimeException | mozilla.components.browser.engine.gecko.GeckoEngine."
         "_init_$lambda$1(GeckoEngine.kt) | org.mozilla.geckoview.GeckoRuntime$1.handleMessage"
         "(GeckoRuntime.java)")


def _store_stack(uuid, *, task=None, lines=(True,)):
    models.UUID.set_analyzed(uuid, False)
    frames = [
        dict(stackpos=pos, original="at a.B.c(B.kt:1)" if task else "hg:repo:f.cpp:abc",
             module="a.B" if task else "xul", filename="", function="c", line=1,
             node="", internal=True, changesets={}, line_trusted=trusted)
        for pos, trusted in enumerate(lines)
    ]
    models.CrashStack.put_frames(uuid, {"frames": frames, "r8_task": task}, bool(task))


def _swept():
    return {uuid for _, uuid, _ in models.UUID.untriaged(0, 0, 10 ** 9, 50)}


@unittest.skipUnless(db.engine.dialect.name == "postgresql", "the cluster query reads JSONB")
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
        db.session.query(models.UUID).filter(models.UUID.uuid.in_(("u0", "u1", "n0", "n1", "j0"))).delete()
        db.session.query(models.R8Proto).filter_by(
            protohash=utils.hash(models.R8_PROTO_PREFIX + SHAPE)
        ).delete()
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

    def test_an_unrelated_r8_shape_leaves_native_clusters_alone(self):
        # Two native crashes, one shape, two signatures: two clusters, as before -- in the
        # direct gate AND in the sweep, whatever R8 shape exists elsewhere.
        for name, sig, build in (("n0", "Native::A", self.builds[0]),
                                 ("n1", "Native::B", self.builds[1])):
            models.UUID.add(name, models.Signature.get_id(sig), "native | f | g", build.id)
            _store_stack(name)
        models.Dossier.upsert("n0", payload={"dossier": {}}, status="done")
        models.UUID.add("j0", models.Signature.get_id("java.lang.X: at og4.a(SourceFile:1)"),
                        models.R8_PROTO_PREFIX + SHAPE, self.builds[0].id)
        self.assertFalse(models.UUID.proto_already_analyzed("n1"))
        self.assertIn("n1", _swept())

    def test_the_sweep_closes_a_retraced_cluster(self):
        self._pair(models.R8_PROTO_PREFIX + SHAPE)
        _store_stack("u1", task="T")
        self.assertNotIn("u1", _swept())


@unittest.skipUnless(db.engine.dialect.name == "postgresql", "get_by_uuid joins the scored changesets")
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
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        db.session.rollback()
        db.session.query(models.UUID).filter_by(uuid="ua").delete()
        db.session.delete(self.build)
        db.session.delete(self.node)
        db.session.commit()

    def test_round_trip(self):
        _store_stack("ua", task="T", lines=(True, False, True))
        models.UUID.add_stack_hash("ua", "", "jh")
        stack, info = models.CrashStack.get_by_uuid("ua")
        self.assertTrue(info["r8_retraced"])
        self.assertEqual([f["line_trusted"] for f in stack["frames"]], [True, False, True])


if __name__ == "__main__":
    unittest.main()
