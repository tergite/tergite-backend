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
"""Utils for running recalibration"""

import enum
from os import PathLike
from pathlib import Path
from typing import Any, Dict, Optional, Tuple, Unpack

import toml
from qblox_instruments import Cluster
from quantify_scheduler.device_under_test.quantum_device import QuantumDevice
from quantify_scheduler.instrument_coordinator import InstrumentCoordinator
from tergite_tuner import (
    CalibrationResults,
    NodeEnum,
    SessionContext,
    read_result,
    run_node,
)
from tergite_tuner.config.session import SessionOptions

from libs.device_parameters import BackendConfig, DeviceCalibration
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
        reverse_phase_qubits=session.reverse_phase_qubits,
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
