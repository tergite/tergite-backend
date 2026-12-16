# This code is part of Tergite
#
# (C) Copyright Chalmers Next Labs AB 2026
#
# This code is licensed under the Apache License, Version 2.0. You may
# obtain a copy of this license in the LICENSE.txt file in the root directory
# of this source tree or at http://www.apache.org/licenses/LICENSE-2.0.
#
# Any modifications or derivative works of this code must retain this
# copyright notice, and modified files need to carry a notice indicating
# that they have been altered from the originals.
"""Stands in for pyqtgraph.Qt."""

from types import ModuleType

from _left_out import get_stand_in


class _QtModule(ModuleType):
    def __getattr__(self, name: str) -> type:
        return get_stand_in(self.__name__, name)


QtCore = _QtModule("QtCore")
QtWidgets = _QtModule("QtWidgets")
