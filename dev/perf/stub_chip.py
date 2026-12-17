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
"""The simulated chip with its physics stubbed out, for dev/perf/stub_worker.py"""

from typing import Any

from tergite_twin.wiring import Wiring

from libs.quantum_executor.quantify.simulated_chip.twin import get_wiring


def get_readout_wiring(*args: Any) -> Wiring:
    """Gets the simulated device's wiring with its drive and flux lines cut, so that its
    clusters run and read out as on the chip, but every transmon stays in its ground
    state and nothing evolves

    Args:
        args: the arguments of get_wiring

    Returns:
        the wiring
    """
    return get_wiring(*args).model_copy(update={"drives": {}, "fluxes": {}})
