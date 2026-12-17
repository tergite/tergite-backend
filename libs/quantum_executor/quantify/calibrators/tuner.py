# This code is part of Tergite
#
# (C) Chalmers Next Labs (2026)
#
# This code is licensed under the Apache License, Version 2.0. You may
# obtain a copy of this license in the LICENSE.txt file in the root directory
# of this source tree or at http://www.apache.org/licenses/LICENSE-2.0.
#
# Any modifications or derivative works of this code must retain this
# copyright notice, and modified files need to carry a notice indicating
# that they have been altered from the originals.
"""Recalibration with tergite-tuner, which tergite-backend[tuner] installs"""

import contextlib
import enum
import logging
from os import PathLike
from pathlib import Path
from typing import Any, Dict, Literal, Optional, Tuple, Unpack

import toml
from qblox_instruments import Cluster
from qblox_scheduler.backends.graph_compilation import OperationCompilationConfig
from qblox_scheduler.device_under_test.quantum_device import QuantumDevice
from qblox_scheduler.instrument_coordinator import InstrumentCoordinator
from qblox_scheduler.structure.model import Numbers, Parameter
from tergite_tuner import (
    CalibrationResults,
    NodeEnum,
    SessionContext,
    read_result,
    run_node,
)
from tergite_tuner.backend import ExtendedCompositeSquareEdge, ExtendedTransmon
from tergite_tuner.backend.edge import CZ
from tergite_tuner.config.session import SessionOptions
from tergite_tuner.lib.utils.schedules import DOWNCONVERT_FREQUENCY
from tergite_tuner.utils.types.enums import MeasurementMode, SPIMode

from libs.device_parameters import BackendConfig, DeviceCalibration
from libs.quantum_executor.quantify.calibrators import (
    CalibrationFiles,
    CalibrationHardware,
    Calibrator,
    check_files_exist,
)
from libs.quantum_executor.quantify.device import (
    CZSettings,
    DeviceElements,
    get_ahead_elements,
    get_cz_config,
)
from libs.quantum_executor.quantify.simulated_chip.tuner import connect_tuner_to_chip
from libs.quantum_executor.quantify.utils.config import QuantifyMetadata
from utils.datetime import utc_now_str

_FIXED_DURATION_COUPLER_NODES = (
    NodeEnum.CZ_CHEVRON,
    NodeEnum.CZ_CALIBRATION,
    NodeEnum.CZ_LOCAL_PHASES,
    NodeEnum.CZ_RB,
)
_NON_FIXED_DURATION_COUPLER_NODES = (
    NodeEnum.CZ_CALIBRATION,
    NodeEnum.CZ_LOCAL_PHASES,
    NodeEnum.CZ_RB,
)


class TunerCouplerCZ(CZ):
    """tergite-tuner's CZ parameters, and the wait around the CZ's pulse"""

    wait: float = Parameter(
        docstring="The wait before and after the CZ's pulse.",
        unit="s",
        initial_value=0.0,
        vals=Numbers(min_value=0, max_value=1e12, allow_nan=True),
    )


class TunerCouplerEdge(ExtendedCompositeSquareEdge):
    """A tunable coupler between two transmons, named {parent}_{child}, with tergite-tuner's
    CZ parameters, which a recalibration sets; its CZ is the backend's"""

    edge_type: Literal["TunerCouplerEdge"] = "TunerCouplerEdge"
    cz: TunerCouplerCZ

    def get_cz_clock_frequency(self) -> float:
        """Gets the frequency of the CZ's clock, which tergite-tuner keeps as its offset
        from the downconversion frequency

        Returns:
            the frequency the CZ's flux pulse plays at, in hertz
        """
        return DOWNCONVERT_FREQUENCY - self.clock_freqs.cz_freq

    def set_cz(self, cz: CZSettings) -> None:
        """Sets the CZ's pulse, waits, frequency and phase corrections

        Args:
            cz: the CZ's settings
        """
        self.cz.square_amp = cz.amplitude
        self.cz.square_duration = cz.duration
        self.cz.wait = cz.wait
        self.clock_freqs.cz_freq = DOWNCONVERT_FREQUENCY - cz.frequency
        self.cz.parent_phase_correction = cz.parent_phase
        self.cz.child_phase_correction = cz.child_phase

    def generate_edge_config(self) -> Dict[str, Dict[str, OperationCompilationConfig]]:
        """Gets the compilation config of this edge's operations, its CZ the backend's

        Returns:
            the operations' compilation configs, keyed by this edge's name
        """
        config = super().generate_edge_config()
        config[self.name]["CZ"] = get_cz_config(
            self,
            CZSettings(
                amplitude=self.cz.square_amp,
                duration=self.cz.square_duration,
                wait=self.cz.wait,
                frequency=self.get_cz_clock_frequency(),
                parent_phase=self.cz.parent_phase_correction,
                child_phase=self.cz.child_phase_correction,
            ),
        )
        return config


# the elements of a device that tergite-tuner calibrates in place
TUNER_ELEMENTS = DeviceElements(transmon=ExtendedTransmon, edge=TunerCouplerEdge)


class TunerCalibrator(Calibrator):
    """Recalibrates the device with tergite-tuner, from its configs, on the executor's own
    cluster, coordinator and quantum device; a simulated chip as the tuner would real
    hardware, in its real cluster mode, its cluster the twin that plays on the chip"""

    elements = TUNER_ELEMENTS

    def __init__(self, files: CalibrationFiles):
        """
        Args:
            files: the backend's calibration files, those of tergite-tuner among them

        Raises:
            FileNotFoundError: tergite-tuner's config {file} not found
        """
        check_files_exist(
            "tergite-tuner", files.node_config, files.device_config, files.spi_config
        )
        self.files = files

    def recalibrate(self, hardware: CalibrationHardware) -> DeviceCalibration:
        """Recalibrates the device with tergite-tuner, starting from its results of the last
        recalibration, which it keeps beside the seed file

        Args:
            hardware: the executor's instruments to run on, which it leaves open

        Returns:
            the new calibration
        """
        is_real = hardware.twin is not None or not hardware.cluster_config.is_dummy
        cluster_mode = MeasurementMode.real if is_real else MeasurementMode.dummy
        logging.info(f"recalibrating {hardware.cluster_name} in {cluster_mode} mode...")
        # without an SPI rack, each coupler sits at its flux offset, as at a current set
        # and watched by hand
        is_following = (
            hardware.twin is not None and hardware.metadata.get_spi_rack() is not None
        )
        chip_connection = (
            connect_tuner_to_chip(hardware.twin)
            if is_following
            else contextlib.nullcontext()
        )
        device_config = hardware.backend_config.device_config
        ahead_elements = get_ahead_elements(
            hardware.quantum_device,
            hardware.hardware_config,
            device_config.phase_directions,
        )
        with chip_connection:
            return recalibrate(
                backend_config=hardware.backend_config,
                results_file=self.files.seed_file.with_suffix(".tuner.json"),
                cluster=hardware.coordinator.get_component(
                    f"ic_{hardware.cluster_name}"
                ).instrument,
                coordinator=hardware.coordinator,
                quantum_device=hardware.quantum_device,
                cluster_mode=cluster_mode,
                stdout_log_level=25,
                file_log_level=25,
                cluster_ip=hardware.cluster_config.ip_address,
                data_dir=hardware.data_dir,
                **_get_spi_options(hardware.metadata),
                qubits=device_config.qubit_ids,
                couplers=[
                    f"{q1}_{q2}" for q1, q2 in device_config.coupling_dict.values()
                ],
                is_recalibration=True,
                ignore_spec=True,
                save_plot=False,
                fixed_duration_couplers=device_config.fixed_duration_couplers,
                # the tuner takes a phase shift to move a carrier behind
                reverse_phase_qubits=tuple(
                    qubit
                    for qubit in device_config.qubit_ids
                    if qubit in ahead_elements
                ),
                cluster_config=hardware.hardware_config,
                spi_config=self.files.spi_config,
                device_config=self.files.device_config,
                node_config=self.files.node_config,
            )


def create_calibrator(files: CalibrationFiles) -> TunerCalibrator:
    """Creates the tergite-tuner calibrator of the backend's calibration files

    Args:
        files: the backend's calibration files

    Returns:
        the calibrator

    Raises:
        FileNotFoundError: tergite-tuner's config {file} not found
    """
    return TunerCalibrator(files)


class _RunMode(enum.Enum):
    ALL_QUBITS = 0
    ONE_QUBIT_AT_A_TIME = 1


_INITIAL_QUBITS_NODE_RUN_MAP = {
    NodeEnum.RESONATOR_SPECTROSCOPY: _RunMode.ALL_QUBITS,
    NodeEnum.QUBIT_01_SPECTROSCOPY: _RunMode.ALL_QUBITS,
    NodeEnum.RABI_OSCILLATIONS: _RunMode.ALL_QUBITS,
    NodeEnum.RAMSEY_CORRECTION: _RunMode.ALL_QUBITS,
    NodeEnum.MOTZOI_PARAMETER: _RunMode.ALL_QUBITS,
    NodeEnum.N_RABI_OSCILLATIONS: _RunMode.ALL_QUBITS,
    NodeEnum.RESONATOR_SPECTROSCOPY_1: _RunMode.ALL_QUBITS,
    NodeEnum.RO_FREQUENCY_TWO_STATE_OPTIMIZATION: _RunMode.ALL_QUBITS,
    NodeEnum.RO_AMPLITUDE_TWO_STATE_OPTIMIZATION: _RunMode.ALL_QUBITS,
    NodeEnum.QUBIT_12_SPECTROSCOPY: _RunMode.ALL_QUBITS,
    NodeEnum.RABI_OSCILLATIONS_12: _RunMode.ALL_QUBITS,
    NodeEnum.RAMSEY_CORRECTION_12: _RunMode.ONE_QUBIT_AT_A_TIME,
    NodeEnum.MOTZOI_12_PARAMETER: _RunMode.ALL_QUBITS,
    NodeEnum.RO_FREQUENCY_THREE_STATE_OPTIMIZATION: _RunMode.ALL_QUBITS,
    NodeEnum.RO_AMPLITUDE_THREE_STATE_OPTIMIZATION: _RunMode.ALL_QUBITS,
    NodeEnum.RANDOMIZED_BENCHMARKING: _RunMode.ALL_QUBITS,
}


def recalibrate(
    backend_config: BackendConfig,
    results_file: Path,
    cluster: Cluster,
    coordinator: InstrumentCoordinator,
    quantum_device: QuantumDevice,
    **session_options: Unpack[SessionOptions],
) -> DeviceCalibration:
    """Recalibrate the entire device and updates the calibration seed file

    Args:
        backend_config: The backend configuration
        results_file: where the tuner's results of the last recalibration are kept, which this
            one starts from and replaces, as the tuner keeps nothing between its sessions
        cluster: the connected cluster the tuner measures on, which it leaves open
        coordinator: the instrument coordinator holding the cluster's component
        quantum_device: the quantum device whose transmons and coupler edges the tuner
            calibrates on, setting each back when its node ends
        session_options: the options for creating the session

    Returns:
        the new device calibration
    """
    if results_file.exists():
        # as results, whose unset values the tuner leaves out, where from the file it would
        # take nulls, which those of earlier releases hold, over its device config's values
        session_options["calibration"] = CalibrationResults.model_validate_json(
            results_file.read_text()
        )
    hardware = {
        "cluster": cluster,
        "coordinator": coordinator,
        "quantum_device": quantum_device,
    }
    session = _recalibrate_all_qubits(hardware, **session_options)
    session = _recalibrate_all_couplers(session, hardware)
    results = read_result(session, session_only=False)
    results_file.write_text(results.model_dump_json(by_alias=True, exclude_none=True))
    coupler_index_map = {
        f"{q1}_{q2}": int(k.lstrip("u"))
        for k, (q1, q2) in backend_config.device_config.coupling_dict.items()
    }
    parsed_result = DeviceCalibration.from_calib_results(
        results,
        name_id_map=coupler_index_map,
        coupler_roles=_get_coupler_roles(session_options["device_config"]),
        name=backend_config.general_config.name,
        version=backend_config.general_config.version,
        last_calibrated=utc_now_str(),
    )
    return parsed_result


def _get_coupler_roles(device_config: PathLike) -> Dict[str, Tuple[str, str]]:
    """Gets each coupler's control and target qubits, by its name, as tergite-tuner's
    device config gives them, those of couplers it gives none left out"""
    couplers = toml.load(device_config).get("device", {}).get("coupler", {})
    return {
        name: (coupler["control_qubit"], coupler["target_qubit"])
        for name, coupler in couplers.items()
        if "control_qubit" in coupler and "target_qubit" in coupler
    }


def _recalibrate_all_qubits(
    hardware: Dict[str, Any],
    **session_options: Unpack[SessionOptions],
) -> SessionContext:
    """Recalibrates only the qubits passed, ignoring the couplers

    Args:
        hardware: the cluster, coordinator and quantum device the tuner runs on
        session_options: the options for setting up the session

    Returns:
        the updated session object and the results
    """
    qubits: list = session_options.pop("qubits", [])
    session: Optional[SessionContext] = None
    for node, run_mode in _INITIAL_QUBITS_NODE_RUN_MAP.items():
        if run_mode == _RunMode.ALL_QUBITS:
            session, _ = run_node(
                session=session,
                qubits=qubits,
                node=node,
                refresh_session=False,
                keep_data_files=False,
                **hardware,
                **session_options,
            )
        elif run_mode == _RunMode.ONE_QUBIT_AT_A_TIME:
            for qubit in qubits:
                session, _ = run_node(
                    session=session,
                    qubits=[qubit],
                    node=node,
                    refresh_session=False,
                    keep_data_files=False,
                    **hardware,
                    **session_options,
                )
        else:
            raise RuntimeError(f"Unknown run mode: {run_mode}")

    return session


def _recalibrate_all_couplers(
    session: SessionContext, hardware: Dict[str, Any]
) -> SessionContext:
    """Recalibrates only the couplers in session

    Args:
        session: the session context
        hardware: the cluster, coordinator and quantum device the tuner runs on

    Returns:
        the updated session context
    """
    couplers: list = session.couplers
    fixed_duration_couplers: tuple = session.fixed_duration_couplers

    for coupler in couplers:
        is_fixed_duration = coupler in fixed_duration_couplers
        session = _recalibrate_one_coupler(
            coupler,
            is_fixed_duration=is_fixed_duration,
            session=session,
            hardware=hardware,
        )

    return session


def _recalibrate_one_coupler(
    coupler: str,
    is_fixed_duration: bool,
    session: SessionContext,
    hardware: Dict[str, Any],
) -> SessionContext:
    """Recalibrates the coupler given the session

    Args:
        coupler: the coupler name
        is_fixed_duration: whether the coupler's duration is fixed
        session: the session context
        hardware: the cluster, coordinator and quantum device the tuner runs on

    Returns:
        the updated session context
    """
    qubits = coupler.split("_")
    nodes = (
        _FIXED_DURATION_COUPLER_NODES
        if is_fixed_duration
        else _NON_FIXED_DURATION_COUPLER_NODES
    )
    for node in nodes:
        session, _ = run_node(
            session=session,
            qubits=qubits,
            couplers=[coupler],
            node=node,
            refresh_session=False,
            keep_data_files=False,
            **hardware,
        )

    return session


def _get_spi_options(metadata: QuantifyMetadata) -> Dict[str, Any]:
    """Gets tergite-tuner's options of the metadata's SPI rack: its real one, on its
    port, unless the rack is a dummy or there is none"""
    rack = metadata.get_spi_rack()
    if rack is None or rack.is_dummy:
        return {"spi_mode": SPIMode.dummy}
    return {"spi_mode": SPIMode.real, "spi_serial_port": rack.port}
