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
#
# The coupler edge follows qpi-driver's `FluxTunableCoupler`
# (https://github.com/sopherapps/qpi, MIT License, (C) Copyright Martin Ahindura 2026).
"""The quantify device that gate-level jobs compile against: a transmon for each qubit and
an edge for each coupler, set from the backend's calibration"""

import logging
import math
from typing import (
    Any,
    Callable,
    Dict,
    List,
    Literal,
    Mapping,
    NamedTuple,
    Optional,
    Protocol,
    Set,
    Tuple,
)

from qblox_scheduler.backends.graph_compilation import OperationCompilationConfig
from qblox_scheduler.backends.qblox_backend import QbloxHardwareCompilationConfig
from qblox_scheduler.device_under_test.edge import Edge
from qblox_scheduler.device_under_test.quantum_device import QuantumDevice
from qblox_scheduler.device_under_test.transmon_element import BasicTransmonElement
from qblox_scheduler.operations.pulse_library import (
    IdlePulse,
    ShiftClockPhase,
    SoftSquarePulse,
)
from qblox_scheduler.resources import ClockResource
from qblox_scheduler.schedules import TimeableSchedule
from qblox_scheduler.structure.model import Numbers, Parameter, SchedulerSubmodule

from libs.device_parameters import BackendConfig, DeviceCalibration
from libs.device_parameters.dtos import (
    CalibrationValue,
    CouplerCalibration,
    PhaseDirection,
    QubitCalibration,
    ResonatorCalibration,
)

# the time grid the Qblox instruments play on, in seconds
QBLOX_TIMEGRID_INTERVAL = 4e-9
# how long a reset waits for the qubit to relax, as the SDK's reset did
RESET_DURATION = 300e-6
# the standard deviations a DRAG pulse's duration spans, by which its motzoi, quantify's
# D_amp, gives qblox-scheduler's beta
DRAG_NR_SIGMA = 4

# gets the rough parameters of an element, by its name and whether it is a coupler's edge,
# each as {submodule}.{parameter}
RoughParameters = Callable[[str, bool], Mapping[str, Any]]

_logger = logging.getLogger(__name__)


class CouplerEdge(Protocol):
    """A coupler edge whose CZ the backend's calibration sets and its gate-level jobs play,
    whichever calibrator's edge it is"""

    name: str

    def get_cz_clock_frequency(self) -> float:
        """Gets the frequency the CZ's flux pulse plays at, in hertz"""

    def set_cz(self, cz: "CZSettings") -> None:
        """Sets the CZ's pulse, waits, frequency and phase corrections"""


class CZSettings(NamedTuple):
    """A coupler's CZ: a soft square pulse on its flux port, between two waits, then a
    phase correction of each transmon, in degrees"""

    amplitude: float
    duration: float
    wait: float
    frequency: float
    parent_phase: float
    child_phase: float


class DeviceElements(NamedTuple):
    """The transmon and coupler edge classes of a quantum device, which the calibrator that
    calibrates it in place runs on"""

    transmon: type[BasicTransmonElement]
    edge: type[Edge]


class CoreCZ(SchedulerSubmodule):
    """The CZ of a coupler edge that no calibrator calibrates"""

    square_amp: float = Parameter(
        docstring="The amplitude of the CZ's soft square pulse.",
        unit="V",
        initial_value=0.0,
        vals=Numbers(min_value=0, max_value=1e12, allow_nan=True),
    )
    square_duration: float = Parameter(
        docstring="The duration of the CZ's soft square pulse.",
        unit="s",
        initial_value=0.0,
        vals=Numbers(min_value=0, max_value=1e12, allow_nan=True),
    )
    wait: float = Parameter(
        docstring="The wait before and after the CZ's pulse.",
        unit="s",
        initial_value=0.0,
        vals=Numbers(min_value=0, max_value=1e12, allow_nan=True),
    )
    frequency: float = Parameter(
        docstring="The frequency the CZ's flux pulse plays at.",
        unit="Hz",
        initial_value=math.nan,
        vals=Numbers(allow_nan=True),
    )
    parent_phase_correction: float = Parameter(
        docstring="The phase correction of the parent transmon after the pulse.",
        unit="degrees",
        initial_value=0.0,
        vals=Numbers(min_value=-1e12, max_value=1e12, allow_nan=True),
    )
    child_phase_correction: float = Parameter(
        docstring="The phase correction of the child transmon after the pulse.",
        unit="degrees",
        initial_value=0.0,
        vals=Numbers(min_value=-1e12, max_value=1e12, allow_nan=True),
    )


class CoreCouplerEdge(Edge):
    """A tunable coupler between two transmons, named {parent}_{child}, of a device that
    no calibrator calibrates; its CZ is the backend's"""

    edge_type: Literal["CoreCouplerEdge"] = "CoreCouplerEdge"
    cz: CoreCZ

    def get_cz_clock_frequency(self) -> float:
        """Gets the frequency the CZ's flux pulse plays at

        Returns:
            the frequency, in hertz
        """
        return self.cz.frequency

    def set_cz(self, cz: CZSettings) -> None:
        """Sets the CZ's pulse, waits, frequency and phase corrections

        Args:
            cz: the CZ's settings
        """
        self.cz.square_amp = cz.amplitude
        self.cz.square_duration = cz.duration
        self.cz.wait = cz.wait
        self.cz.frequency = cz.frequency
        self.cz.parent_phase_correction = cz.parent_phase
        self.cz.child_phase_correction = cz.child_phase

    def generate_edge_config(self) -> Dict[str, Dict[str, OperationCompilationConfig]]:
        """Gets the compilation config of this edge's CZ

        Returns:
            the CZ's compilation config, keyed by this edge's name
        """
        return {
            self.name: {
                "CZ": get_cz_config(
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
            }
        }


# the elements of a device that no calibrator calibrates
CORE_ELEMENTS = DeviceElements(transmon=BasicTransmonElement, edge=CoreCouplerEdge)


def get_cz_config(edge: Edge, cz: CZSettings) -> OperationCompilationConfig:
    """Gets the compilation config of a coupler edge's CZ, as the backend plays it

    Args:
        edge: the coupler edge
        cz: its CZ's settings

    Returns:
        the compilation config of its CZ operation
    """
    return OperationCompilationConfig(
        factory_func=get_cz_schedule,
        factory_kwargs={
            "square_amp": cz.amplitude,
            "square_duration": cz.duration,
            "square_port": f"{edge.name}:fl",
            "square_clock": f"{edge.name}.cz",
            "square_freq": cz.frequency,
            "wait_duration": cz.wait,
            "parent_phase": cz.parent_phase,
            "parent_clock": f"{edge.parent_element_name}.01",
            "child_phase": cz.child_phase,
            "child_clock": f"{edge.child_element_name}.01",
        },
    )


def get_cz_schedule(
    square_amp: float,
    square_duration: float,
    square_port: str,
    square_clock: str,
    square_freq: float,
    wait_duration: float,
    parent_phase: float,
    parent_clock: str,
    child_phase: float,
    child_clock: str,
) -> TimeableSchedule:
    """Gets the schedule of a coupler's CZ: a wait, the soft square pulse, a wait again,
    the phase corrections of the two transmons, and a grid interval before the next phase
    update; a pulse of no duration is left out, and an uncalibrated (NaN) phase shifts none

    Args:
        square_amp: the pulse's amplitude
        square_duration: the pulse's duration, in seconds
        square_port: the coupler's flux port
        square_clock: the coupler's clock
        square_freq: the frequency of the coupler's clock, in Hz
        wait_duration: the wait before and after the pulse, in seconds
        parent_phase: the phase correction of the parent transmon, in degrees
        parent_clock: the parent transmon's drive clock
        child_phase: the phase correction of the child transmon, in degrees
        child_clock: the child transmon's drive clock

    Returns:
        the schedule of the CZ
    """
    schedule = TimeableSchedule("CZ")
    if square_duration > 0:
        schedule.add_resource(ClockResource(name=square_clock, freq=square_freq))
        if wait_duration > 0:
            schedule.add(IdlePulse(duration=wait_duration))
        schedule.add(
            SoftSquarePulse(
                amplitude=square_amp,
                duration=square_duration,
                port=square_port,
                clock=square_clock,
            )
        )
        if wait_duration > 0:
            schedule.add(IdlePulse(duration=wait_duration))
    for phase, clock in ((parent_phase, parent_clock), (child_phase, child_clock)):
        shift = 0.0 if math.isnan(phase) else phase
        schedule.add(ShiftClockPhase(phase_shift=shift, clock=clock))
    # a Qblox sequencer updates a clock's phase at most once per grid interval
    schedule.add(IdlePulse(duration=QBLOX_TIMEGRID_INTERVAL))
    return schedule


def get_element_name(qubit_id: int) -> str:
    """Gets the name of the qubit's transmon, which its ports and clocks carry, e.g. q06
    for qubit 6, as the hardware config names them

    Args:
        qubit_id: the number in the qubit's id

    Returns:
        the transmon's name
    """
    return f"q{qubit_id:02d}"


def apply_calibration(
    device: QuantumDevice,
    backend_config: BackendConfig,
    elements: DeviceElements = CORE_ELEMENTS,
    get_rough_parameters: Optional[RoughParameters] = None,
) -> None:
    """Sets the device's transmons and coupler edges from the backend's calibration, the
    device holding those alone, whatever it held before; a device without a calibration
    is left without them

    Args:
        device: the quantum device that gate-level jobs compile against
        backend_config: the backend's config, with its calibration
        elements: the classes of the transmons and edges, those of the calibrator that
            calibrates the device in place; by default, those of none
        get_rough_parameters: gets each element's rough parameters, which it takes
            before the calibration, where the calibration has none; a parameter the
            element lacks is left out
    """
    transmons: List[BasicTransmonElement] = []
    edges: List[Edge] = []
    if backend_config.calibration_config is not None:
        calibration = DeviceCalibration.from_config(backend_config)
        resonators = {
            resonator.id: resonator for resonator in calibration.resonators or []
        }
        for qubit in calibration.qubits:
            transmon = elements.transmon(get_element_name(qubit.id))
            if get_rough_parameters is not None:
                _set_parameters(transmon, get_rough_parameters(transmon.name, False))
            _set_transmon(transmon, qubit, resonators.get(qubit.id))
            transmons.append(transmon)

        qubit_ids = {qubit.id for qubit in calibration.qubits}
        for coupler in calibration.couplers or []:
            parent_id, child_id = _get_coupler_qubit_ids(coupler)
            if not {parent_id, child_id} <= qubit_ids:
                continue
            edge = elements.edge(
                get_element_name(parent_id), get_element_name(child_id)
            )
            if get_rough_parameters is not None:
                _set_parameters(edge, get_rough_parameters(edge.name, True))
            _set_edge(
                edge, coupler, is_parent_control=_is_parent_control(coupler, parent_id)
            )
            edges.append(edge)
    _set_elements(device, transmons, edges)


def remove_elements(device: QuantumDevice) -> None:
    """Takes the device's coupler edges and transmons off it

    Args:
        device: the quantum device that gate-level jobs compile against
    """
    for name in list(device.edges):
        device.remove_edge(name)
    for name in list(device.elements):
        device.remove_element(name)


def get_frame_frequencies(device: QuantumDevice) -> Dict[str, float]:
    """Gets the calibrated frequency of each frame the device publishes: each transmon's
    drive and readout, and each coupler edge's flux, at its CZ's frequency; a frame of no
    calibrated frequency is left out

    Args:
        device: the quantum device that gate-level jobs compile against

    Returns:
        the frequencies in hertz, by the frames' names, e.g. q12_drive, q12_readout and
        q12_q13_coupler
    """
    frequencies = {}
    for name, element in device.elements.items():
        frequencies[f"{name}_drive"] = element.clock_freqs.f01
        frequencies[f"{name}_readout"] = element.clock_freqs.readout
    for name in device.edges:
        frequencies[f"{name}_coupler"] = device.get_edge(name).get_cz_clock_frequency()
    return {
        name: float(frequency)
        for name, frequency in frequencies.items()
        if frequency and not math.isnan(frequency)
    }


def get_edge_names(device: QuantumDevice) -> List[str]:
    """Gets the names of the device's edges, each {parent}_{child}

    Args:
        device: the quantum device

    Returns:
        the names of its edges
    """
    return list(device.edges)


def get_ahead_elements(
    device: QuantumDevice,
    hardware_config: Optional[QbloxHardwareCompilationConfig],
    phase_directions: Mapping[str, PhaseDirection],
) -> Set[str]:
    """Gets the transmons whose drive's carrier a positive phase shift moves ahead, not
    behind as qblox-scheduler's `Rz` takes it to, so that a virtual Z on them is a negative
    shift

    Args:
        device: the quantum device, with its transmons' frequencies
        hardware_config: the hardware config of the clusters, whose LOs tell of the
            transmons that phase_directions does not; none for no clusters
        phase_directions: the backend config's, by qubit id

    Returns:
        the names of the transmons
    """
    configured = {
        get_element_name(int(qubit_id.lstrip("q"))): direction
        for qubit_id, direction in phase_directions.items()
    }
    return {
        name
        for name, element in device.elements.items()
        if (
            configured.get(name)
            or get_default_phase_direction(
                name, element.clock_freqs.f01, hardware_config
            )
        )
        == "ahead"
    }


def get_default_phase_direction(
    name: str,
    frequency: Optional[float],
    hardware_config: Optional[QbloxHardwareCompilationConfig],
) -> PhaseDirection:
    """Gets where a positive phase shift moves a transmon's carrier, as was found on
    hardware: ahead if its drive's local oscillator sits below its frequency, else behind

    Args:
        name: the transmon's name
        frequency: its frequency, in hertz
        hardware_config: the hardware config of the clusters; none for no clusters

    Returns:
        the direction; behind if the config or the frequency does not say
    """
    if hardware_config is None or frequency is None or math.isnan(frequency):
        return "behind"
    modulations = hardware_config.hardware_options.modulation_frequencies or {}
    modulation = modulations.get(f"{name}:mw-{name}.01")
    if modulation is None:
        return "behind"
    if modulation.lo_freq is not None:
        is_lo_below = modulation.lo_freq < frequency
    else:
        is_lo_below = (modulation.interm_freq or 0.0) > 0
    return "ahead" if is_lo_below else "behind"


def _set_transmon(
    transmon: BasicTransmonElement,
    qubit: QubitCalibration,
    resonator: Optional[ResonatorCalibration],
) -> None:
    """Sets the transmon's pulses and clocks from its qubit's and resonator's calibration,
    leaving the defaults of what they lack"""
    transmon.reset.duration = RESET_DURATION
    _set_if_given(transmon.rxy, "amp180", qubit.pi_pulse_amplitude)
    if qubit.pi_pulse_duration is not None:
        transmon.rxy.duration = _to_timegrid(qubit.pi_pulse_duration.value)
    if qubit.pi_pulse_motzoi is not None:
        _set_motzoi(transmon, qubit.pi_pulse_motzoi.value)
    _set_if_given(transmon.clock_freqs, "f01", qubit.frequency)
    if qubit.frequency is not None and qubit.anharmonicity is not None:
        transmon.clock_freqs.f12 = qubit.frequency.value + qubit.anharmonicity.value
    if resonator is None:
        return
    _set_if_given(transmon.clock_freqs, "readout", resonator.frequency)
    _set_if_given(transmon.measure, "pulse_amp", resonator.pulse_amplitude)
    if resonator.pulse_duration is not None:
        transmon.measure.pulse_duration = _to_timegrid(resonator.pulse_duration.value)
    if resonator.acq_delay is not None:
        transmon.measure.acq_delay = _to_timegrid(resonator.acq_delay.value)
    if resonator.acq_integration_time is not None:
        transmon.measure.integration_time = _to_timegrid(
            resonator.acq_integration_time.value
        )


def _set_elements(
    device: QuantumDevice,
    transmons: List[BasicTransmonElement],
    edges: List[Edge],
) -> None:
    """Makes the device hold the transmons and edges alone, in place of those it held"""
    remove_elements(device)
    for transmon in transmons:
        device.add_element(transmon)
    for edge in edges:
        device.add_edge(edge)


def _get_coupler_qubit_ids(coupler: CouplerCalibration) -> Tuple[int, int]:
    """Gets the numbers in the ids of the coupler's qubits, in the order of its name"""
    parent, child = coupler.full_name.split("_")
    return int(parent.lstrip("q")), int(child.lstrip("q"))


def _set_edge(
    edge: CouplerEdge, coupler: CouplerCalibration, is_parent_control: bool
) -> None:
    """Sets the edge's CZ from its coupler's calibration, which times the pulse as a rise
    and a constant part, and names its phase corrections by control and target"""
    rise = _get_value(coupler.cz_pulse_duration_rise)
    constant = _get_value(coupler.cz_pulse_duration_constant)
    control_phase = math.degrees(_get_value(coupler.control_rz_lambda))
    target_phase = math.degrees(_get_value(coupler.target_rz_lambda))
    parent_phase, child_phase = (
        (control_phase, target_phase)
        if is_parent_control
        else (target_phase, control_phase)
    )
    edge.set_cz(
        CZSettings(
            amplitude=_get_value(coupler.cz_pulse_amplitude),
            duration=_to_timegrid(rise + constant),
            wait=_to_timegrid(_get_value(coupler.cz_pulse_duration_before)),
            frequency=_get_value(coupler.frequency),
            parent_phase=parent_phase,
            child_phase=child_phase,
        )
    )


def _is_parent_control(coupler: CouplerCalibration, parent_id: int) -> bool:
    """Whether the coupler's parent qubit, the first of its name, is the control of its CZ,
    as its calibration says, whose phase corrections are by control and target"""
    return int(str(coupler.control_qubit).lstrip("q")) == parent_id


def _set_parameters(element: Any, parameters: Mapping[str, Any]) -> None:
    """Sets the element's parameters, each {submodule}.{parameter}, those it lacks left
    out"""
    for path, value in parameters.items():
        submodule_name, _, parameter = path.partition(".")
        submodule = element.submodules.get(submodule_name)
        if submodule is None or parameter not in type(submodule).model_fields:
            _logger.debug(f"{element.name} has no {path}; left out")
            continue
        setattr(submodule, parameter, value)


def _set_motzoi(transmon: BasicTransmonElement, motzoi: float) -> None:
    """Sets the DRAG coefficient of the transmon's pulse from the calibration's motzoi,
    as its own motzoi if its pulse has one, else as qblox-scheduler's beta"""
    if "motzoi" in type(transmon.rxy).model_fields:
        transmon.rxy.motzoi = motzoi
    else:
        transmon.rxy.beta = motzoi * transmon.rxy.duration / (2 * DRAG_NR_SIGMA)


def _set_if_given(
    submodule: SchedulerSubmodule, parameter: str, value: Optional[CalibrationValue]
) -> None:
    """Sets the submodule's parameter to the calibration value, unless there is none"""
    if value is not None:
        setattr(submodule, parameter, value.value)


def _get_value(value: Optional[CalibrationValue]) -> float:
    """Gets the calibration value's number, or 0 if there is none"""
    if value is None:
        return 0.0
    return float(value.value)


def _to_timegrid(seconds: float) -> float:
    """Gets the time on the Qblox time grid nearest the given one, in seconds"""
    return round(seconds / QBLOX_TIMEGRID_INTERVAL) * QBLOX_TIMEGRID_INTERVAL
