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

from tergite_twin.lab import Lab

from libs.quantum_executor.quantify.simulated_chip.twin import get_lab


def get_ground_lab(*args: Any, **kwargs: Any) -> Lab:
    """Gets the simulated device's lab with its drive and flux lines cut, so that its
    clusters run and read out as on the chip, but every transmon stays in its ground
    state and nothing evolves

    Args:
        args: the positional arguments of get_lab
        kwargs: its keyword arguments

    Returns:
        the lab
    """
    lab = get_lab(*args, **kwargs)
    wiring = lab.wiring.model_copy(update={"drives": {}, "fluxes": {}})
    return Lab(lab.chip, wiring)
