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
"""tergite-tuner on a simulated chip: it calibrates the chip as it would real hardware,
in its real cluster mode, on tergite-twin's digital twin of the cluster with the chip behind it

tergite-tuner's dummy cluster mode replaces each node's acquisitions with the node's own
fakes, so the tuner runs in its real mode, on the twin, which plays each schedule's
programs on the chip; this sets the currents of its SPI rack on the chip too.
"""

from contextlib import contextmanager
from typing import Dict, Iterator
from unittest import mock

from tergite_tuner.backend import spi
from tergite_twin import TergiteTwin


@contextmanager
def connect_tuner_to_chip(twin: TergiteTwin) -> Iterator[None]:
    """While in the context, the currents tergite-tuner sets on its SPI rack's DACs are
    the chip's

    Args:
        twin: the twin of the chip and the cluster the tuner runs on

    Yields:
        nothing; the tuner's currents reach the chip until the context exits

    Raises:
        AttributeError: tergite-tuner's SpiDAC sets no currents
    """
    set_dac_current = spi.SpiDAC.set_dac_current

    def set_chip_current(dac: spi.SpiDAC, dac_values: Dict[str, float]) -> None:
        """Sets the DACs' currents on the chip too, as the tuner sets them"""
        for coupler, current in dac_values.items():
            twin.set_current(coupler, current)
        set_dac_current(dac, dac_values)

    with mock.patch.object(spi.SpiDAC, "set_dac_current", set_chip_current):
        yield
