# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

from unittest import mock

from libmozdata import socorro

from crashclouseau import net


class OfflineSeedMixin:
    """Simulate lookup failures without waiting for network retries."""

    def setUp(self):
        super().setUp()
        offline = RuntimeError("offline test")
        self.enterContext(mock.patch.object(socorro, "SuperSearch", side_effect=offline))
        self.enterContext(mock.patch.object(socorro, "Bugs", side_effect=offline))
        self.enterContext(mock.patch.object(net, "get", side_effect=offline))
