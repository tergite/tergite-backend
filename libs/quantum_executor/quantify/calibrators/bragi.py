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
"""Recalibration with bragi-quantum, which tergite-backend[bragi] installs

bragi runs on the executor's own cluster, coordinator and quantum device, set up from the
backend's own configs: the quantify config is its cluster config, the seed's calibration
the device's state, and the backend's device and SPI configs, where they exist, fill in
rough parameters and each coupler's DAC. The node config is tergite-tuner's alone: bragi
sweeps as its node registry says. Its results stay in memory, and the backend keeps them
beside the seed, to start the next recalibration from.
"""

import contextlib
import logging
import math
from dataclasses import replace
from pathlib import Path
from typing import Any, Dict, Iterator, List, Literal, Mapping, Optional, Tuple
from unittest import mock

import toml
from bragi_quantum.api.instruments import (
    attach_hardware_agent,
    create_spi_dac,
    create_spi_rack,
)
from bragi_quantum.api.orchestra import CalibrationOrchestrator
from bragi_quantum.api.setup_config import SetupConfig
from bragi_quantum.datalayer.managing.session import SessionOptions
from bragi_quantum.datalayer.models.coupler import (
    CZ_DOWNCONVERT_FREQUENCY,
    ExtendedCompositeSquareEdge,
    ParametricCZSubmodule,
)
from bragi_quantum.datalayer.models.device import DeviceConfiguration
from bragi_quantum.datalayer.models.qubit import ExtendedTransmon
from bragi_quantum.datalayer.models.spi import SpiConfig
from bragi_quantum.datalayer.utils.device.spi import SpiDAC
from bragi_quantum.experiments.node_graph import CalibrationGraph, NodeRun
from bragi_quantum.experiments.node_names import NodeName
from bragi_quantum.experiments.registry import load_node_registry
from bragi_quantum.experiments.results import (
    CalibrationResults,
    DeviceState,
    NodeRunReport,
    NodeStatus,
)
from qblox_scheduler.backends.graph_compilation import OperationCompilationConfig
from qblox_scheduler.device_under_test.quantum_device import QuantumDevice
from qblox_scheduler.structure.model import Numbers, Parameter
from tergite_twin.lab import Lab

from libs.device_parameters import BackendConfig, DeviceCalibration
from libs.device_parameters.dtos import (
    CalibrationValue,
    CouplerCalibration,
    QubitCalibration,
    ResonatorCalibration,
)
from libs.quantum_executor.quantify.calibrators import (
    CalibrationFiles,
    CalibrationHardware,
    Calibrator,
)
from libs.quantum_executor.quantify.device import (
    DRAG_NR_SIGMA,
    CZSettings,
    DeviceElements,
    get_ahead_elements,
    get_cz_config,
    get_element_name,
)
from utils.datetime import utc_now_str

# the qubit nodes the backend's recalibration runs, in order, as tergite-tuner's did; the
# Ramsey of the 1-2 transition runs on one qubit at a time
QUBIT_NODES: Tuple[Tuple[str, bool], ...] = (
    (NodeName.RESONATOR_SPECTROSCOPY, False),
    (NodeName.QUBIT_SPECTROSCOPY, False),
    (NodeName.RABI_OSCILLATIONS, False),
    (NodeName.RAMSEY_FRINGES, False),
    (NodeName.MOTZOI_PARAMETER, False),
    (NodeName.N_RABI_OSCILLATIONS, False),
    (NodeName.RESONATOR_SPECTROSCOPY_1, False),
    (NodeName.RO_FREQUENCY_OPTIMIZATION_2STATE, False),
    (NodeName.RO_AMPLITUDE_OPTIMIZATION_2STATE, False),
    (NodeName.QUBIT_SPECTROSCOPY_12, False),
    (NodeName.RABI_OSCILLATIONS_12, False),
    (NodeName.RAMSEY_FRINGES_12, True),
    (NodeName.MOTZOI_PARAMETER_12, False),
    (NodeName.RO_FREQUENCY_OPTIMIZATION_3STATE, False),
    (NodeName.RO_AMPLITUDE_OPTIMIZATION_3STATE, False),
    (NodeName.RANDOMIZED_BENCHMARKING, False),
)
# the nodes of each coupler, one coupler after another, by whether its CZ's duration is
# fixed, as tergite-tuner's were
FIXED_DURATION_COUPLER_NODES = (
    NodeName.CZ_CHEVRON,
    NodeName.CZ_PARAMETRIZATION,
    NodeName.CZ_PHASES_LOCAL,
    NodeName.CZ_PHASES_LOCAL_SWAP,
    NodeName.TQG_RANDOMIZED_BENCHMARKING,
)
COUPLER_NODES = (
    NodeName.CZ_PARAMETRIZATION,
    NodeName.CZ_PHASES_LOCAL,
    NodeName.CZ_PHASES_LOCAL_SWAP,
    NodeName.TQG_RANDOMIZED_BENCHMARKING,
)
# what the backend's device config names a rough parameter, which bragi's transmon has
# under its own
DEVICE_CONFIG_ALIASES = {
    "VNA_f01_frequency": "clock_freqs.f01",
    "VNA_f12_frequency": "clock_freqs.f12",
    "VNA_frequency": "clock_freqs.readout",
}
# the highest amplitude of the sweep that finds a CZ's, the most bragi plays: the peak it
# fits has to lie inside the sweep
MAX_CZ_AMPLITUDE = 0.7
SESSION_NAME = "recalibration"
# which qubit of a coupler its CZ takes to |2>, as bragi names it: the first of the
# coupler's name by 20, the second by 02
CZTransition = Literal["20", "02"]

_logger = logging.getLogger(__name__)


class BragiCouplerCZ(ParametricCZSubmodule):
    """bragi-quantum's CZ parameters, the wait around the CZ's pulse, and its transition"""

    wait: float = Parameter(
        docstring="The wait before and after the CZ's pulse.",
        unit="s",
        initial_value=0.0,
        vals=Numbers(min_value=0, max_value=1e12, allow_nan=True),
    )
    transition: CZTransition = Parameter(
        docstring="The qubit the CZ takes to |2>: the parent by 20, the child by 02.",
        initial_value="20",
    )


class BragiCouplerEdge(ExtendedCompositeSquareEdge):
    """A tunable coupler between two transmons, named {parent}_{child}, with bragi-quantum's
    CZ parameters, which a recalibration sets; its CZ is the backend's. bragi's target phase
    correction is that of the qubit the CZ takes to |2>, its control one the other's"""

    # edge_type stays bragi's, as the results it keeps load as its own edge alone
    cz: BragiCouplerCZ

    def set_cz(self, cz: CZSettings) -> None:
        """Sets the CZ's pulse, waits, frequency and phase corrections

        Args:
            cz: the CZ's settings
        """
        self.cz.square_amp = cz.amplitude
        self.cz.square_duration = cz.duration
        self.cz.wait = cz.wait
        self.cz.cz_freq = CZ_DOWNCONVERT_FREQUENCY - cz.frequency
        control_phase, target_phase = self._convert_by_transition(
            cz.parent_phase, cz.child_phase
        )
        self.cz.control_phase_correction = control_phase
        self.cz.target_phase_correction = target_phase

    def get_phase_corrections(self) -> Tuple[float, float]:
        """Gets the phase corrections of the parent and child transmons after the CZ

        Returns:
            the parent's and the child's, in degrees
        """
        return self._convert_by_transition(
            self.cz.control_phase_correction, self.cz.target_phase_correction
        )

    def generate_edge_config(self) -> Dict[str, Dict[str, OperationCompilationConfig]]:
        """Gets the compilation config of this edge's operations, its CZ the backend's

        Returns:
            the operations' compilation configs, keyed by this edge's name
        """
        config = super().generate_edge_config()
        parent_phase, child_phase = self.get_phase_corrections()
        config[self.name]["CZ"] = get_cz_config(
            self,
            CZSettings(
                amplitude=self.cz.square_amp,
                duration=self.cz.square_duration,
                wait=self.cz.wait,
                frequency=self.get_cz_clock_frequency(),
                parent_phase=parent_phase,
                child_phase=child_phase,
            ),
        )
        return config

    def _convert_by_transition(
        self, first: float, second: float
    ) -> Tuple[float, float]:
        """Takes values by parent and child to ones by bragi's control and target, or
        back"""
        return (first, second) if self.cz.transition == "02" else (second, first)


# the elements of a device that bragi-quantum calibrates in place
BRAGI_ELEMENTS = DeviceElements(transmon=ExtendedTransmon, edge=BragiCouplerEdge)


class BragiCalibrator(Calibrator):
    """Recalibrates the device with bragi-quantum on the executor's own cluster,
    coordinator and quantum device, which it leaves as it found them but for the
    calibration"""

    elements = BRAGI_ELEMENTS

    def __init__(self, files: CalibrationFiles):
        """
        Args:
            files: the backend's calibration files; the device and SPI configs are
                read where they exist
        """
        self.files = files
        self.results_file = files.seed_file.with_suffix(".bragi.json")
        self.device_config = read_toml(files.device_config)
        self.spi_config = read_spi_config(files.spi_config)

    def get_rough_parameters(self, name: str, is_coupler: bool) -> Dict[str, Any]:
        """Gets the parameters the backend's device config gives an element, those of
        all of its kind first, the VNA frequencies as bragi's transmon names them

        Args:
            name: the element's name, e.g. q12 or q12_q13
            is_coupler: whether it is a coupler's edge

        Returns:
            its parameters, each {submodule}.{parameter}
        """
        sections = self.device_config.get("device", {})
        kinds = ("coupler",) if is_coupler else ("qubit", "resonator")
        parameters: Dict[str, Any] = {}
        for kind in kinds:
            section = sections.get(kind, {})
            for values in (section.get("all", {}), section.get(name, {})):
                parameters.update(_get_flat_parameters(values))
        if is_coupler:
            parameters["cz.transition"] = get_cz_transition(name, parameters)
        return {
            DEVICE_CONFIG_ALIASES.get(key, key): value
            for key, value in parameters.items()
        }

    def recalibrate(self, hardware: CalibrationHardware) -> DeviceCalibration:
        """Recalibrates the device with bragi-quantum, starting from its results of the
        last recalibration, kept beside the seed file

        Args:
            hardware: the executor's instruments to run on, which it leaves open

        Returns:
            the new calibration

        Raises:
            RuntimeError: bragi's {node} failed on {elements}: {error}
        """
        device = hardware.quantum_device
        before = DeviceState.from_device(device)
        try:
            set_readout_starts(device, hardware.backend_config)
            set_phase_directions(device, hardware)
            set_acquisition_channels(device)
            report = self._run(hardware)
            if not report.is_successful:
                raise RuntimeError(_get_failure_message(report))
        except BaseException:
            before.apply_to(device)
            raise
        self.results_file.write_text(report.results.model_dump_json())
        return to_device_calibration(
            report.results,
            hardware.backend_config,
            coupler_roles=get_coupler_roles(self.device_config),
        )

    def _run(self, hardware: CalibrationHardware) -> NodeRunReport:
        """Runs the recalibration's nodes on the hardware, through an orchestrator that
        owns nothing it is given"""
        backend_config = hardware.backend_config
        device_config = backend_config.device_config
        setup = SetupConfig(
            name=backend_config.general_config.name,
            device=DeviceConfiguration.from_device(hardware.quantum_device),
            cluster=hardware.hardware_config,
            spi=self.spi_config,
        )
        execution_mode = "dummy" if hardware.cluster_config.is_dummy else "measurement"
        if hardware.lab is not None:
            execution_mode = "simulated"
        with contextlib.ExitStack() as stack:
            agent = stack.enter_context(
                attach_hardware_agent(
                    hardware.quantum_device,
                    hardware.hardware_config,
                    hardware.coordinator,
                )
            )
            spi_dac_handler = stack.enter_context(open_spi_dac(hardware, setup))
            orchestrator = stack.enter_context(
                CalibrationOrchestrator(
                    config=setup,
                    hardware_agent=agent,
                    device=hardware.quantum_device,
                    spi_dac_handler=spi_dac_handler,
                    start_from=self._read_previous_results(hardware.quantum_device),
                    name=SESSION_NAME,
                )
            )
            session = stack.enter_context(
                orchestrator.calibration_session(
                    SessionOptions(
                        session_name=SESSION_NAME, execution_mode=execution_mode
                    )
                )
            )
            node_runs = get_node_runs(
                device_config.qubit_ids,
                get_coupler_names(backend_config),
                fixed_duration_couplers=device_config.fixed_duration_couplers,
            )
            for node_run in node_runs:
                # a node's parameters may depend on what the nodes before it found
                report = orchestrator.run_nodes(
                    [node_run],
                    qubits=device_config.qubit_ids,
                    couplers=get_coupler_names(backend_config),
                    graph=get_calibration_graph(hardware.quantum_device),
                    force=True,
                    session=session,
                )
                if not report.is_successful:
                    break
            return report

    def _read_previous_results(
        self, device: QuantumDevice
    ) -> Optional[CalibrationResults]:
        """Reads the results of the last recalibration, if they are of the device's
        elements"""
        if not self.results_file.exists():
            return None
        results = CalibrationResults.model_validate_json(self.results_file.read_text())
        missing = (results.device.transmons.keys() - device.elements.keys()) | (
            results.device.couplers.keys() - device.edges.keys()
        )
        if missing:
            _logger.warning(
                f"not starting from {self.results_file}: the device has none of "
                f"{sorted(missing)}"
            )
            return None
        return results


def create_calibrator(files: CalibrationFiles) -> BragiCalibrator:
    """Creates the bragi-quantum calibrator of the backend's calibration files

    Args:
        files: the backend's calibration files

    Returns:
        the calibrator
    """
    return BragiCalibrator(files)


def get_node_runs(
    qubits: List[str],
    couplers: List[str],
    fixed_duration_couplers: Tuple[str, ...] = (),
) -> List[NodeRun]:
    """Gets the nodes of a recalibration, in order: the qubit nodes on every qubit, then
    each coupler's nodes on it

    Args:
        qubits: the device's qubits, e.g. q12
        couplers: the device's couplers, e.g. q12_q13
        fixed_duration_couplers: the couplers whose CZ's duration is fixed

    Returns:
        the node runs
    """
    runs: List[NodeRun] = []
    for node, is_one_qubit_at_a_time in QUBIT_NODES:
        if is_one_qubit_at_a_time:
            runs.extend(NodeRun(node, qubits=[qubit]) for qubit in qubits)
        else:
            runs.append(NodeRun(node))
    for coupler in couplers:
        nodes = (
            FIXED_DURATION_COUPLER_NODES
            if coupler in fixed_duration_couplers
            else COUPLER_NODES
        )
        runs.extend(NodeRun(node, couplers=[coupler]) for node in nodes)
    return runs


def get_coupler_names(backend_config: BackendConfig) -> List[str]:
    """Gets the names of the device's couplers, each {parent}_{child}

    Args:
        backend_config: the backend's config

    Returns:
        the names
    """
    return [
        f"{q1}_{q2}" for q1, q2 in backend_config.device_config.coupling_dict.values()
    ]


def set_readout_starts(device: QuantumDevice, backend_config: BackendConfig) -> None:
    """Sets each transmon's optimal two-state readout to the calibration's readout, which
    is what bragi's two-state readout optimisation found the last time

    Args:
        device: the quantum device, of bragi's transmons
        backend_config: the backend's config, with its calibration
    """
    if backend_config.calibration_config is None:
        return
    calibration = DeviceCalibration.from_config(backend_config)
    for resonator in calibration.resonators or []:
        transmon = device.elements.get(get_element_name(resonator.id))
        if transmon is None:
            continue
        readout = transmon.measure_2state_opt
        for submodule, parameter, value in (
            (transmon.extended_clock_freqs, "readout_2state_opt", resonator.frequency),
            (readout, "pulse_amp", resonator.pulse_amplitude),
            (readout, "pulse_duration", resonator.pulse_duration),
            (readout, "acq_delay", resonator.acq_delay),
            (readout, "integration_time", resonator.acq_integration_time),
        ):
            if value is not None:
                setattr(submodule, parameter, value.value)


def set_phase_directions(device: QuantumDevice, hardware: CalibrationHardware) -> None:
    """Tells each transmon where a phase shift moves its carrier

    Args:
        device: the quantum device, of bragi's transmons
        hardware: the executor's instruments, with the hardware and backend configs
    """
    ahead_elements = get_ahead_elements(
        device,
        hardware.hardware_config,
        hardware.backend_config.device_config.phase_directions,
    )
    for name, transmon in device.elements.items():
        is_ahead = name in ahead_elements
        transmon.drive.phase_direction = "ahead" if is_ahead else "behind"


def set_acquisition_channels(device: QuantumDevice) -> None:
    """Gives each transmon an acquisition channel of its own, by which bragi tells the
    readouts of a schedule apart

    Args:
        device: the quantum device, of bragi's transmons
    """
    for channel, transmon in enumerate(device.elements.values()):
        for submodule in transmon.submodules.values():
            if "acq_channel" in type(submodule).model_fields:
                submodule.acq_channel = channel


def get_calibration_graph(device: QuantumDevice) -> CalibrationGraph:
    """Gets bragi's node definitions, its coupler nodes' with the parameters that each
    coupler's present CZ gives them

    Args:
        device: the quantum device, with its coupler edges

    Returns:
        the graph of the definitions
    """
    definitions = load_node_registry()
    return CalibrationGraph.from_registry(
        nodes=[
            replace(
                definitions[node],
                parameters={
                    **definitions[node].parameters,
                    "custom_parameters": get_coupler_parameters(node, device),
                },
            )
            for node in FIXED_DURATION_COUPLER_NODES
        ]
    )


def get_coupler_parameters(
    node: str, device: QuantumDevice
) -> Dict[str, Dict[str, Any]]:
    """Gets what a coupler node is told of each coupler's CZ

    A CZ takes |11> to |2> and back, so the pulse that takes it there, whose peak
    CZ_PARAMETRIZATION looks for, is half as long.

    Args:
        node: the node's name
        device: the quantum device, with its coupler edges

    Returns:
        each parameter's value by the coupler's name
    """
    edges = device.edges
    parameters = {"cz_transition": {k: v.cz.transition for k, v in edges.items()}}
    if node == NodeName.CZ_PARAMETRIZATION:
        parameters["amplitude_max"] = {name: MAX_CZ_AMPLITUDE for name in edges}
        parameters["cz_pulse_duration"] = {
            name: round(edge.cz.square_duration / 2 * 1e9) * 1e-9
            for name, edge in edges.items()
            # a coupler without a CZ yet is swept with bragi's own pulse
            if edge.cz.square_duration > 0
        }
    return parameters


def get_cz_transition(name: str, parameters: Mapping[str, Any]) -> CZTransition:
    """Gets a coupler's transition from what the backend's device config says of its CZ

    Args:
        name: the coupler's name, e.g. q12_q13
        parameters: its parameters in the device config: by the cz_phase_path via_20, the
            default, the control_qubit goes to |2>, and by via_02 the target_qubit

    Returns:
        the transition as bragi names it
    """
    parent = name.split("_")[0]
    is_parent_control = parameters.get("control_qubit", parent) == parent
    is_control_excited = parameters.get("cz_phase_path", "via_20") == "via_20"
    return "20" if is_parent_control == is_control_excited else "02"


def read_spi_config(spi_config: Path) -> Optional[SpiConfig]:
    """Reads each coupler's DAC from the backend's SPI config

    Args:
        spi_config: the SPI config, of a table per coupler; none if it does not exist

    Returns:
        bragi's SPI config, or none
    """
    channels = read_toml(spi_config)
    if not channels:
        return None
    return SpiConfig.model_validate(
        {
            coupler: {
                key: value
                for key, value in channel.items()
                if key in ("spi_module_number", "dac_name")
            }
            for coupler, channel in channels.items()
        }
    )


def get_coupler_roles(device_config: Mapping[str, Any]) -> Dict[str, Tuple[str, str]]:
    """Gets each coupler's control and target qubits, as the backend's device config gives
    them, those of couplers it gives none left out

    Args:
        device_config: the device config, as toml loads it

    Returns:
        the control and target qubit of each coupler, by its name
    """
    couplers = device_config.get("device", {}).get("coupler", {})
    return {
        name: (coupler["control_qubit"], coupler["target_qubit"])
        for name, coupler in couplers.items()
        if "control_qubit" in coupler and "target_qubit" in coupler
    }


def to_device_calibration(
    results: CalibrationResults,
    backend_config: BackendConfig,
    coupler_roles: Optional[Mapping[str, Tuple[str, str]]] = None,
) -> DeviceCalibration:
    """Gets the device's calibration from bragi's results of a recalibration: its
    transmons' and couplers' state, and its readout's discriminators

    Args:
        results: bragi's results
        backend_config: the backend's config
        coupler_roles: each coupler's control and target qubits; a coupler without
            them takes the order of its name

    Returns:
        the calibration
    """
    device_config = backend_config.device_config
    coupler_ids = {
        f"{q1}_{q2}": int(k.lstrip("u"))
        for k, (q1, q2) in device_config.coupling_dict.items()
    }
    transmons = results.device.transmons
    return DeviceCalibration(
        name=backend_config.general_config.name,
        version=backend_config.general_config.version,
        last_calibrated=utc_now_str(),
        qubits=[_to_qubit(name, transmon) for name, transmon in transmons.items()],
        resonators=[
            _to_resonator(name, transmon) for name, transmon in transmons.items()
        ],
        couplers=[
            _to_coupler(
                name,
                edge,
                coupler_id=coupler_ids[name],
                roles=(coupler_roles or {}).get(name, tuple(name.split("_"))),
            )
            for name, edge in results.device.couplers.items()
            if name in coupler_ids
        ],
        discriminators={"lda": _get_discriminators(results)},
    )


def read_toml(file: Path) -> Dict[str, Any]:
    """Reads a TOML file of the backend's

    Args:
        file: the file

    Returns:
        its content; none if it does not exist
    """
    return toml.load(file) if Path(file).exists() else {}


@contextlib.contextmanager
def open_spi_dac(
    hardware: CalibrationHardware, setup: SetupConfig
) -> Iterator[Optional[SpiDAC]]:
    """Opens the SPI rack the quantify metadata lists, with a DAC for each coupler of
    the SPI config, and closes it when the context exits

    Args:
        hardware: the executor's instruments, and the metadata that lists the rack
        setup: bragi's setup, with the SPI config

    Yields:
        the rack's DAC handler; none without a rack, an SPI config or a coupler
    """
    rack_config = hardware.metadata.get_spi_rack()
    if rack_config is None or setup.spi is None or not hardware.quantum_device.edges:
        yield None
        return
    is_dummy = bool(rack_config.is_dummy)
    rack = create_spi_rack(
        str(rack_config.port),
        is_dummy=is_dummy,
        name=f"{hardware.backend_config.general_config.name}_spi_rack",
    )
    try:
        with _connect_dac_to_chip(hardware.lab):
            yield create_spi_dac(
                setup, hardware.quantum_device, rack, is_dummy=is_dummy
            )
    finally:
        rack.close()


def _get_flat_parameters(values: Mapping[str, Any], prefix: str = "") -> Dict[str, Any]:
    """Flattens the tables TOML reads dotted keys as into the keys, joined by dots"""
    flat: Dict[str, Any] = {}
    for key, value in values.items():
        path = f"{prefix}{key}"
        if isinstance(value, Mapping):
            flat.update(_get_flat_parameters(value, f"{path}."))
        else:
            flat[path] = value
    return flat


def _to_qubit(name: str, transmon: ExtendedTransmon) -> QubitCalibration:
    """Gets a qubit's calibration from its transmon's state, its motzoi quantify's D_amp
    of qblox-scheduler's beta"""
    duration = transmon.rxy.duration
    f01 = transmon.clock_freqs.f01
    f12 = transmon.clock_freqs.f12
    return QubitCalibration(
        id=name,
        frequency=CalibrationValue.from_scalar(f01, unit="Hz"),
        anharmonicity=(
            CalibrationValue.from_scalar(f12 - f01, unit="Hz")
            if math.isfinite(f12) and math.isfinite(f01)
            else None
        ),
        pi_pulse_amplitude=CalibrationValue.from_scalar(transmon.rxy.amp180),
        pi_pulse_duration=CalibrationValue.from_scalar(duration, unit="s"),
        pi_pulse_motzoi=CalibrationValue.from_scalar(
            transmon.rxy.beta * 2 * DRAG_NR_SIGMA / duration
        ),
        pulse_type=CalibrationValue.from_scalar("Gaussian"),
        pulse_sigma=CalibrationValue.from_scalar(duration / DRAG_NR_SIGMA, unit="s"),
    )


def _to_resonator(name: str, transmon: ExtendedTransmon) -> ResonatorCalibration:
    """Gets a resonator's calibration from its transmon's state: its readout as the
    two-state optimisation found it"""
    return ResonatorCalibration(
        id=name,
        acq_delay=CalibrationValue.from_scalar(transmon.measure.acq_delay, unit="s"),
        acq_integration_time=CalibrationValue.from_scalar(
            transmon.measure.integration_time, unit="s"
        ),
        frequency=CalibrationValue.from_scalar(
            transmon.extended_clock_freqs.readout_2state_opt, unit="Hz"
        ),
        pulse_duration=CalibrationValue.from_scalar(
            transmon.measure.pulse_duration, unit="s"
        ),
        pulse_amplitude=CalibrationValue.from_scalar(
            transmon.measure_2state_opt.pulse_amp
        ),
        pulse_type=CalibrationValue.from_scalar("Square"),
    )


def _to_coupler(
    name: str,
    edge: BragiCouplerEdge,
    coupler_id: int,
    roles: Tuple[str, str],
) -> CouplerCalibration:
    """Gets a coupler's calibration from its edge's state, its phase corrections in
    radians by control and target"""
    control_qubit, target_qubit = roles
    parent_phase, child_phase = edge.get_phase_corrections()
    phases = {
        edge.parent_element_name: parent_phase,
        edge.child_element_name: child_phase,
    }
    control_phase, target_phase = (phases[qubit] for qubit in roles)
    return CouplerCalibration(
        id=coupler_id,
        full_name=name,
        control_qubit=control_qubit,
        target_qubit=target_qubit,
        frequency=CalibrationValue.from_scalar(
            CZ_DOWNCONVERT_FREQUENCY - edge.cz.cz_freq, unit="Hz"
        ),
        cz_pulse_amplitude=CalibrationValue.from_scalar(edge.cz.square_amp),
        cz_pulse_duration_constant=CalibrationValue.from_scalar(
            edge.cz.square_duration, unit="s"
        ),
        cz_pulse_duration_before=CalibrationValue.from_scalar(edge.cz.wait, unit="s"),
        control_rz_lambda=CalibrationValue.from_scalar(
            math.radians(control_phase), unit="rad"
        ),
        target_rz_lambda=CalibrationValue.from_scalar(
            math.radians(target_phase), unit="rad"
        ),
        pulse_type=CalibrationValue.from_scalar("wacqt_cz"),
    )


def _get_discriminators(results: CalibrationResults) -> Dict[str, Dict[str, float]]:
    """Gets each qubit's linear discriminator, as the last two-state readout amplitude
    optimisation found it"""
    discriminators = {}
    for node in results.nodes:
        if node.node != NodeName.RO_AMPLITUDE_OPTIMIZATION_2STATE:
            continue
        for qubit, result in node.elements.items():
            if result.status == "calibrated":
                discriminators[qubit] = {
                    "coef_0": result.qoi.lda_coef_0,
                    "coef_1": result.qoi.lda_coef_1,
                    "intercept": result.qoi.lda_intercept,
                }
    return discriminators


def _get_failure_message(report: NodeRunReport) -> str:
    """Describes the node of the report that failed"""
    failed = next(
        outcome for outcome in report.outcomes if outcome.status == NodeStatus.FAILED
    )
    return f"bragi's {failed.node} failed on {failed.elements}: {failed.error}"


@contextlib.contextmanager
def _connect_dac_to_chip(lab: Optional[Lab]) -> Iterator[None]:
    """While in the context, the DC currents bragi sets on its SPI rack's DACs, from its
    parking of the couplers on, move those of the lab's chip, if there is one"""
    if lab is None:
        yield
        return
    set_dac_currents = SpiDAC.set_dac_currents

    def set_chip_currents(
        handler: SpiDAC, dac_values: Dict[str, float], *args: Any, **kwargs: Any
    ) -> None:
        for coupler, current in dac_values.items():
            lab.set_current(coupler, current)
        set_dac_currents(handler, dac_values, *args, **kwargs)

    with mock.patch.object(SpiDAC, "set_dac_currents", set_chip_currents):
        yield
