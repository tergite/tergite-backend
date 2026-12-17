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
"""A simulated device's chip behind tergite-twin's digital twin of its cluster: the chip of its backend
config's simulator section, wired as its hardware config connects the cluster to it"""

import re
from typing import Dict, Iterator, Mapping, Optional, Tuple

from qblox_scheduler.backends.qblox_backend import QbloxHardwareCompilationConfig
from tergite_twin import TergiteTwin
from tergite_twin.chip import Coupler, Resonator, Transmon, TwinChip
from tergite_twin.instruments import ModuleType, TwinCluster
from tergite_twin.wiring import Feedline, FluxLine, Port, Wiring

from libs.device_parameters.dtos import ChipConfig, ChipQubit
from libs.quantum_executor.quantify.device import get_default_phase_direction

# the frequency of the mixer that takes a coupler's flux line down to its modulation
CZ_MIXER_FREQUENCY = 4.4e9
_OUTPUT = re.compile(
    r"^(?P<cluster>.+)\.module(?P<slot>\d+)\.complex_output_(?P<index>\d+)$"
)


def get_twin(
    chip: ChipConfig,
    hardware_config: QbloxHardwareCompilationConfig,
    cluster: str,
    modules: Mapping[int, ModuleType],
    seed: Optional[int] = None,
) -> TergiteTwin:
    """Gets the twin of the chip and the cluster, wired as the hardware config connects them

    Args:
        chip: the chip's true parameters
        hardware_config: the device's hardware config
        cluster: the name of the cluster the chip is behind
        modules: the type of each of the cluster's modules, by slot
        seed: seeds the shots' levels and noise; fresh if none

    Returns:
        the twin, its cluster closed until it starts

    Raises:
        TwinError: the cluster has a module that the twin cannot play, or lacks one that
            the hardware config connects to the chip
    """
    return TergiteTwin(
        components={
            cluster: TwinCluster(get_twin_chip(chip, hardware_config), modules)
        },
        wiring=get_wiring(chip, hardware_config, cluster),
        seed=seed,
    )


def get_twin_chip(
    chip: ChipConfig, hardware_config: Optional[QbloxHardwareCompilationConfig] = None
) -> TwinChip:
    """Gets the chip as tergite-twin takes it

    Args:
        chip: the chip's true parameters, as the backend config gives them
        hardware_config: the device's hardware config, whose LOs say where a phase shift
            moves the carriers of the qubits that the chip does not say it of

    Returns:
        the same chip, its qubits tergite-twin's transmons
    """
    return TwinChip(
        transmons={
            name: _get_twin_transmon(name, qubit, hardware_config)
            for name, qubit in chip.qubits.items()
        },
        resonators={
            name: Resonator(**resonator.model_dump())
            for name, resonator in chip.resonators.items()
        },
        couplers={
            name: _get_twin_coupler(name, coupler.model_dump())
            for name, coupler in chip.couplers.items()
        },
        should_simulate_static_zz=chip.should_simulate_static_zz,
    )


def get_wiring(
    chip: ChipConfig, hardware_config: QbloxHardwareCompilationConfig, cluster: str
) -> Wiring:
    """Gets the cluster's wiring to the chip: the outputs the hardware config connects to its
    qubits' drive lines, its couplers' flux lines, through the CZ mixer, and its resonators'
    feedlines, each read on its module's input

    Args:
        chip: the chip's true parameters
        hardware_config: the device's hardware config
        cluster: the name of the cluster

    Returns:
        the wiring, of the chip's qubits and couplers alone
    """
    drives: Dict[str, Port] = {}
    fluxes: Dict[str, FluxLine] = {}
    feedlines: Dict[Tuple[int, int], list] = {}
    for output, element, line in _get_connections(hardware_config, cluster):
        if line == "mw" and element in chip.qubits:
            drives[element] = output
        elif line == "fl" and element in chip.couplers:
            fluxes[element] = FluxLine(port=output, mixer_frequency=CZ_MIXER_FREQUENCY)
        elif line == "res" and element in chip.qubits:
            feedlines.setdefault((output.slot, output.index), []).append(element)
    return Wiring(
        drives=drives,
        feedlines=tuple(
            Feedline(
                transmons=tuple(transmons),
                source=Port(component=cluster, slot=slot, index=index),
                sink=Port(component=cluster, slot=slot, index=0),
                noise=chip.readout_noise,
            )
            for (slot, index), transmons in sorted(feedlines.items())
        ),
        fluxes=fluxes,
    )


def _get_twin_transmon(
    name: str,
    qubit: ChipQubit,
    hardware_config: Optional[QbloxHardwareCompilationConfig],
) -> Transmon:
    """Gets a qubit as tergite-twin takes it, its phase direction its own or by its LO"""
    parameters = qubit.model_dump()
    parameters["phase_direction"] = (
        qubit.phase_direction
        or get_default_phase_direction(name, qubit.frequency, hardware_config)
    )
    return Transmon(**parameters)


def _get_twin_coupler(name: str, coupler: dict) -> Coupler:
    """Gets a coupler as tergite-twin takes it, its qubits in the order of its name"""
    couplings = coupler.pop("couplings")
    transmons = tuple(name.split("_"))
    # the chip's flux is per amplitude of the pulse the cluster plays; tergite-twin's, per
    # amplitude at the chip, which the CZ mixer halves
    coupler["flux_per_amplitude"] *= 2
    return Coupler(
        transmons=transmons,
        couplings=tuple(couplings[qubit] for qubit in transmons),
        **coupler,
    )


def _get_connections(
    hardware_config: QbloxHardwareCompilationConfig, cluster: str
) -> Iterator[Tuple[Port, str, str]]:
    """Gets each output of the cluster the hardware config connects to a port of the
    device, with the port's element and line"""
    for first, second in hardware_config.connectivity.graph.edges:
        for output, port in ((first, second), (second, first)):
            match = _OUTPUT.match(str(output))
            if match and match["cluster"] == cluster and ":" in str(port):
                element, line = str(port).split(":", 1)
                yield (
                    Port(
                        component=cluster,
                        slot=int(match["slot"]),
                        index=int(match["index"]),
                    ),
                    element,
                    line,
                )
