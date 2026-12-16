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
"""The calibrators that recalibrate a device on the quantify executor's own instruments,
each from its own extra of the backend: tergite-tuner or bragi-quantum"""

import importlib
from abc import ABC, abstractmethod
from dataclasses import dataclass
from os import PathLike
from pathlib import Path
from typing import Any, Literal, Mapping, Optional

from qblox_scheduler.backends.qblox_backend import QbloxHardwareCompilationConfig
from qblox_scheduler.device_under_test.quantum_device import QuantumDevice
from qblox_scheduler.instrument_coordinator import InstrumentCoordinator

from libs.device_parameters import BackendConfig, DeviceCalibration
from libs.quantum_executor.quantify.device import DeviceElements
from libs.quantum_executor.quantify.simulated_chip.engine import SimulatedChip
from libs.quantum_executor.quantify.utils.config import (
    InstrumentConfig,
    QuantifyMetadata,
)

# the calibrator a device recalibrates with; none never recalibrates it
CalibratorName = Literal["tuner", "bragi", "none"]

# each calibrator's module, and the extra of the backend that installs what it imports
_CALIBRATOR_MODULES = {
    "tuner": ("libs.quantum_executor.quantify.calibrators.tuner", "tuner"),
    "bragi": ("libs.quantum_executor.quantify.calibrators.bragi", "bragi"),
}


@dataclass(frozen=True)
class CalibrationFiles:
    """The backend's calibration files, which a calibrator reads those of it needs from

    Attributes:
        seed_file: the calibration seed, the calibration the device starts with, beside
            which a calibrator keeps its results of the last recalibration
        device_config: the device's rough parameters, which a recalibration starts from
            where the calibration has none
        spi_config: the SPI rack's DAC of each coupler
        node_config: tergite-tuner's settings of each node
    """

    seed_file: Path
    device_config: Path
    spi_config: Path
    node_config: Path


@dataclass(frozen=True)
class CalibrationHardware:
    """The quantify executor's own instruments that a recalibration runs on, which the
    calibrator uses as they are and leaves open

    Attributes:
        backend_config: the backend's config, with the calibration the device has now
        coordinator: the coordinator of the executor's clusters
        cluster_name: the name of the one cluster that the recalibration runs through
        cluster_config: that cluster's entry in the quantify metadata
        metadata: the quantify metadata, which lists the SPI rack, if any
        hardware_config: the hardware compilation config of the clusters
        quantum_device: the quantum device the executor compiles jobs against, whose
            transmons and edges, of the calibrator's classes, the calibrator calibrates
        data_dir: the executor's data folder
        chip: the simulated chip behind the dummy cluster, if any
    """

    backend_config: BackendConfig
    coordinator: InstrumentCoordinator
    cluster_name: str
    cluster_config: InstrumentConfig
    metadata: QuantifyMetadata
    hardware_config: QbloxHardwareCompilationConfig
    quantum_device: QuantumDevice
    data_dir: Path
    chip: Optional[SimulatedChip]


class Calibrator(ABC):
    """Recalibrates a device on the executor's own instruments"""

    # the classes of the transmons and edges of the device that it calibrates in place
    elements: DeviceElements

    @abstractmethod
    def recalibrate(self, hardware: CalibrationHardware) -> DeviceCalibration:
        """Recalibrates the device, from the calibration it has and the calibrator's
        results of the last recalibration

        Args:
            hardware: the executor's instruments to run on, which it leaves open

        Returns:
            the new calibration
        """

    def get_rough_parameters(self, name: str, is_coupler: bool) -> Mapping[str, Any]:
        """Gets the rough parameters of an element of the device, which it takes before
        the calibration, as the calibrator starts from them where the calibration has none

        Args:
            name: the element's name, e.g. q12 or q12_q13
            is_coupler: whether it is a coupler's edge

        Returns:
            its parameters, each {submodule}.{parameter}; none by default
        """
        return {}


def get_calibrator(
    name: CalibratorName, files: CalibrationFiles
) -> Optional[Calibrator]:
    """Gets the calibrator of the name, which reads the files it needs

    Args:
        name: the calibrator's name, as the setting calibrator gives it
        files: the backend's calibration files

    Returns:
        the calibrator; none for the name none

    Raises:
        ModuleNotFoundError: the calibrator {name} needs tergite-backend[{extra}] ...
        FileNotFoundError: {owner}'s config {file} not found
    """
    if name == "none":
        return None
    module_name, extra = _CALIBRATOR_MODULES[name]
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as exp:
        raise ModuleNotFoundError(
            f"the calibrator {name} needs tergite-backend[{extra}], but {exp.name} "
            f"is not installed; install it, or set BCC_CALIBRATOR to another calibrator",
            name=exp.name,
        ) from exp
    return module.create_calibrator(files)


def check_files_exist(owner: str, *files: Path | PathLike[str]) -> None:
    """Checks that the calibration files a calibrator reads exist

    Args:
        owner: whose configs they are, e.g. tergite-tuner
        files: the files

    Raises:
        FileNotFoundError: {owner}'s config {file} not found
    """
    for file in files:
        if not Path(file).exists():
            raise FileNotFoundError(f"{owner}'s config {file} not found")
