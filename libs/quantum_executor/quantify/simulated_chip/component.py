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
"""The component of a dummy cluster whose acquisitions are a simulated chip's"""

from typing import Any, Dict, Hashable, List, Mapping, Optional, Tuple, Union

from qblox_instruments import Cluster, DummyBinnedAcquisitionData
from qblox_scheduler.backends.qblox.qblox_acq_index_manager import (
    BinnedAcqControlFlowNode,
    BinnedAcqInfo,
)
from qblox_scheduler.enums import BinMode
from qblox_scheduler.instrument_coordinator import InstrumentCoordinator
from qblox_scheduler.instrument_coordinator.components.qblox import (
    ClusterComponent,
)
from qblox_scheduler.schedules.schedule import CompiledSchedule

from .engine import SimulatedChip

# a bin's mean IQ point, and how many shots it averages
_Bin = Tuple[complex, int]


class SimulatingClusterComponent(ClusterComponent):
    """A dummy cluster's component that, as it is prepared for a schedule, plays the
    schedule on a simulated chip and loads the cluster's bins with the chip's
    acquisitions, so that the coordinator's start and retrieve_acquisition return them,
    through qblox-scheduler's whole path"""

    def __new__(
        cls, instrument: Cluster, chip: SimulatedChip
    ) -> "SimulatingClusterComponent":
        """Keeps the instance from the garbage collector, as qblox-scheduler's components do,
        whose constructor takes the instrument alone"""
        return super().__new__(cls, instrument)

    def __init__(self, instrument: Cluster, chip: Optional[SimulatedChip]) -> None:
        """
        Args:
            instrument: the dummy cluster
            chip: the chip its schedules play on; none plays them on no chip, as while
                a calibrator plays them on its own
        """
        super().__init__(instrument)
        self.chip = chip

    def prepare(self, options: Dict[str, Any]) -> None:
        """Prepares the cluster for a schedule, as qblox-scheduler's coordinator does, and loads
        its bins with what the chip acquires in the schedule

        Args:
            options: the schedule's compiled instructions for the cluster

        Raises:
            LookupError: no instrument coordinator is preparing the schedule of these
                instructions
            LookupError: the simulated chip read out no index {index} of channel
                {channel}
            ValueError: the simulated chip plays no {operation}, or another schedule it
                cannot play
        """
        super().prepare(options)
        if self.chip is None:
            return
        acquired = self.chip.run(_get_prepared_schedule(self.instrument.name, options))
        bins = {
            channel: dict(
                zip(channel_bins.indices, zip(channel_bins.values, channel_bins.counts))
            )
            for channel, channel_bins in acquired.items()
        }
        for name, module in options.items():
            if isinstance(module, Mapping) and module.get("acq_hardware_mapping"):
                _load_module(self.instrument, name, module, bins)


def _get_prepared_schedule(cluster: str, options: Dict[str, Any]) -> CompiledSchedule:
    """Gets the schedule an instrument coordinator is preparing, whose compiled
    instructions for the cluster are these options: a coordinator keeps the schedule it
    prepares before it prepares its components

    Raises:
        LookupError: no instrument coordinator is preparing the schedule of these
            instructions
    """
    for coordinator in InstrumentCoordinator.instances():
        try:
            schedule = coordinator.last_schedule
        except ValueError:
            continue
        if schedule["compiled_instructions"].get(cluster) is options:
            return schedule
    raise LookupError(
        f"no instrument coordinator is preparing the schedule of {cluster}'s instructions"
    )


def _load_module(
    cluster: Cluster,
    name: str,
    module: Mapping[str, Any],
    bins: Mapping[Hashable, Mapping[int, _Bin]],
) -> None:
    """Loads each sequencer of the module with the bins of its acquisitions, each bin the
    integral the clusters return: the mean IQ point times the integration's samples

    Raises:
        LookupError: the simulated chip read out no index {index} of channel {channel}
    """
    slot = int(name.rsplit("module", 1)[1])
    for sequencer, mapping in module["acq_hardware_mapping"].items():
        index = int(sequencer.removeprefix("seq"))
        length = _get_integration_length(module["sequencers"][sequencer])
        loaded_bins: Dict[int, List[Union[DummyBinnedAcquisitionData, None]]] = {}
        for binned in mapping.binned:
            loaded = loaded_bins.setdefault(binned.qblox_acq_index, [])
            values: List[_Bin] = []
            _add_bins(binned.tree, bins, 0, values)
            end = binned.qblox_acq_bin_offset + len(values)
            loaded.extend([None] * (end - len(loaded)))
            loaded[binned.qblox_acq_bin_offset : end] = [
                DummyBinnedAcquisitionData(
                    data=(value.real * length, value.imag * length),
                    thres=0,
                    avg_cnt=count,
                )
                for value, count in values
            ]
        cluster.delete_dummy_binned_acquisition_data(slot, index)
        for qblox_index, loaded in loaded_bins.items():
            cluster.set_dummy_binned_acquisition_data(
                slot, index, str(qblox_index), loaded
            )


def _add_bins(
    node: Union[BinnedAcqControlFlowNode, BinnedAcqInfo],
    bins: Mapping[Hashable, Mapping[int, _Bin]],
    offset: int,
    values: List[_Bin],
) -> None:
    """Adds the bins of the node's acquisitions, in the order the clusters fill them, as
    qblox-scheduler reads them back: an appending loop's acquisitions in each of its
    iterations, an averaging loop's once

    Raises:
        LookupError: the simulated chip read out no index {index} of channel {channel}
    """
    if isinstance(node, BinnedAcqInfo):
        acq_index = node.acq_index.acq_index[offset]
        channel_bins = bins.get(node.acq_channel, {})
        if acq_index not in channel_bins:
            raise LookupError(
                f"the simulated chip read out no index {acq_index} of channel "
                f"{node.acq_channel}"
            )
        values.append(channel_bins[acq_index])
        return
    repetitions = (
        node.repetitions
        if node.repetitions is not None and node.bin_mode == BinMode.APPEND
        else 1
    )
    for iteration in range(repetitions):
        for child in node.children:
            _add_bins(child, bins, repetitions * offset + iteration, values)


def _get_integration_length(settings: Any) -> int:
    """Gets a sequencer's integration length, in samples, from its settings"""
    if isinstance(settings, Mapping):
        return settings["integration_length_acq"]
    return settings.integration_length_acq
