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
"""What a schedule compiled for the clusters plays, on the clusters' grid of samples: its
pulses, the changes of its clocks, its resets and its acquisitions. A loop whose body
depends on the loop's variables is unrolled, each iteration with its variables' values;
any other loop's body plays once, each of its iterations read out from it, as do the
repetitions of the schedule, which qblox-scheduler compiles to such a loop
"""

import ast
import math
import re
from bisect import bisect_right
from dataclasses import dataclass, field
from typing import (
    Any,
    Collection,
    Dict,
    Hashable,
    Iterator,
    List,
    Mapping,
    Optional,
    Set,
    Tuple,
    Union,
)

import numpy as np
from qblox_scheduler.backends.qblox.constants import MAX_NCO_FREQ_HZ
from qblox_scheduler.enums import BinMode
from qblox_scheduler.helpers.waveforms import get_waveform
from qblox_scheduler.operations.control_flow_library import LoopOperation
from qblox_scheduler.operations.expressions import Expression
from qblox_scheduler.operations.operation import Operation
from qblox_scheduler.operations.variables import Variable
from qblox_scheduler.schedules.schedule import TimeableScheduleBase

# the clusters' sampling interval, in seconds
SAMPLE = 1e-9
# the waveforms sampled, by their pulses' keys, and how many are kept
_WAVEFORMS: Dict[Hashable, np.ndarray] = {}
_MAX_WAVEFORMS = 100_000
# qblox-scheduler compiles a reset of several transmons to a schedule of this name, which
# keeps none of the gate's info
_MULTIPLEXED_RESET = re.compile(r"Inner schedule for Reset\((.*)\)")

# the values of the variables of the unrolled loops an operation is in
Values = Mapping[Expression, Any]
_TimedOperation = Tuple[int, Any, tuple, Tuple["Loop", ...], Values]


@dataclass(frozen=True)
class Pulse:
    """A pulse, its envelope sampled on the clusters' grid, from its first sample"""

    start: int
    port: str
    clock: str
    samples: np.ndarray
    # the same for pulses of the same samples
    key: Hashable

    @property
    def end(self) -> int:
        """The sample after its last"""
        return self.start + len(self.samples)


@dataclass(frozen=True)
class ClockChange:
    """A change of a clock: its phase reset to 0, shifted by turns, or its frequency set,
    to its own again where none"""

    start: int
    clock: str
    is_reset: bool = False
    phase_shift: float = 0.0
    frequency: Optional[float] = None
    is_frequency_set: bool = False


@dataclass(frozen=True)
class Reset:
    """A reset of transmons to |0>"""

    start: int
    elements: Tuple[str, ...]


@dataclass(frozen=True)
class Loop:
    """A loop around an acquisition

    Attributes:
        repetitions: how many times its body runs
        iteration: the iteration the acquisition is in, if the loop is unrolled; None if
            its body plays once for all its iterations
    """

    repetitions: int
    iteration: Optional[int] = None


@dataclass(frozen=True)
class Acquisition:
    """An acquisition, with the loops it is in, outermost first

    Attributes:
        label: the names of the schedulables it is in, None for a loop's body, by which
            qblox-scheduler numbers its acquisition indices
    """

    start: int
    duration: int
    port: str
    clock: str
    channel: Hashable
    bin_mode: BinMode
    protocol: str
    label: Tuple[Optional[str], ...] = ()
    loops: Tuple[Loop, ...] = ()

    @property
    def element(self) -> str:
        """The transmon it reads out"""
        return self.port.split(":")[0]

    @property
    def iterations(self) -> int:
        """How many times it runs in one repetition of the schedule"""
        return math.prod(
            loop.repetitions for loop in self.loops if loop.iteration is None
        )


@dataclass
class Timeline:
    """What a compiled schedule plays, each in the order of its start"""

    repetitions: int
    pulses: List[Pulse] = field(default_factory=list)
    clock_changes: List[ClockChange] = field(default_factory=list)
    resets: List[Reset] = field(default_factory=list)
    acquisitions: List[Acquisition] = field(default_factory=list)
    # each clock's frequency where no change sets it, in hertz
    frequencies: Dict[str, float] = field(default_factory=dict)


class Clocks:
    """The clocks of a timeline, their phases in turns and their frequencies at each sample,
    as the clusters' oscillators keep them: phase continuous across a change of frequency,
    from 0 at the start of each repetition"""

    def __init__(
        self, timeline: Timeline, behind_elements: Collection[str] = ()
    ) -> None:
        """
        Args:
            timeline: the timeline whose clocks these are
            behind_elements: the transmons whose clocks a positive phase shift moves
                behind, not ahead as Qblox documents
        """
        self._starts: Dict[str, List[int]] = {}
        # each change's sample, phase then and frequency after it
        self._states: Dict[str, List[Tuple[int, float, float]]] = {}
        for clock, frequency in timeline.frequencies.items():
            self._starts[clock] = [0]
            self._states[clock] = [(0, 0.0, frequency)]
        for change in sorted(timeline.clock_changes, key=lambda item: item.start):
            if change.clock not in self._states:
                continue
            start, phase, frequency = self._get_state(change.clock, change.start)
            phase = _get_phase(phase, frequency, change.start - start)
            if change.is_reset:
                phase = 0.0
            is_behind = change.clock.split(".")[0] in behind_elements
            shift = -change.phase_shift if is_behind else change.phase_shift
            phase = (phase + shift) % 1.0
            if change.is_frequency_set:
                frequency = (
                    timeline.frequencies[change.clock]
                    if change.frequency is None
                    else change.frequency
                )
            self._starts[change.clock].append(change.start)
            self._states[change.clock].append((change.start, phase, frequency))

    def get_frequency(self, clock: str, sample: int) -> float:
        """Gets the clock's frequency at the sample, in hertz

        Args:
            clock: the clock's name
            sample: the sample

        Returns:
            its frequency

        Raises:
            KeyError: the clock has no frequency
        """
        return self._get_state(clock, sample)[2]

    def get_phases(self, clock: str, samples: np.ndarray) -> np.ndarray:
        """Gets the clock's phase at each of the samples, in turns, as of the state at the
        first: none of its changes after the first is applied

        Args:
            clock: the clock's name
            samples: the samples, the first the earliest

        Returns:
            its phase at each, in [0, 1)

        Raises:
            KeyError: the clock has no frequency
        """
        start, phase, frequency = self._get_state(clock, int(samples[0]))
        return _get_phase(phase, frequency, np.asarray(samples) - start)

    def _get_state(self, clock: str, sample: int) -> Tuple[int, float, float]:
        """Gets the last change of the clock at or before the sample"""
        position = bisect_right(self._starts[clock], sample) - 1
        return self._states[clock][max(position, 0)]


def get_timeline(compiled: TimeableScheduleBase) -> Timeline:
    """Gets what the compiled schedule plays

    Args:
        compiled: the schedule, compiled for the clusters

    Returns:
        its timeline

    Raises:
        ValueError: the simulated chip plays no {operation}
        ValueError: the simulated chip cannot evaluate {expression}
    """
    timeline = Timeline(repetitions=compiled.repetitions)
    offsets: Dict[Tuple[str, str], List[Tuple[int, complex]]] = {}
    for start, operation, label, loops, values in _Unroller().get_operations(compiled):
        _add_operation(timeline, offsets, start, operation, label, loops, values)
    timeline.pulses.extend(_get_offset_pulses(offsets))
    timeline.pulses.sort(key=lambda pulse: pulse.start)
    timeline.clock_changes.sort(key=lambda change: change.start)
    timeline.resets.sort(key=lambda reset: reset.start)
    timeline.acquisitions.sort(key=lambda acquisition: acquisition.start)
    timeline.frequencies = _get_clock_frequencies(compiled)
    return timeline


def get_turns(frequency: float, samples: Any) -> Any:
    """Gets the turns of a frequency over the samples, modulo 1

    Args:
        frequency: the frequency, in hertz
        samples: a number of samples, or an array of them

    Returns:
        the turns, in [0, 1)
    """
    return (math.fmod(frequency * SAMPLE, 1.0) * samples) % 1.0


class _Unroller:
    """Walks a schedule's operations, unrolling the loops whose bodies need it"""

    def __init__(self) -> None:
        # whether each loop's body depends on its variables, by the loop's id
        self._is_dependent: Dict[int, bool] = {}

    def get_operations(
        self,
        schedule: TimeableScheduleBase,
        offset: int = 0,
        label: tuple = (),
        loops: Tuple[Loop, ...] = (),
        values: Optional[Values] = None,
    ) -> Iterator[_TimedOperation]:
        """Gets each operation of the schedule, those of its schedules and loops too, with
        its start in samples, its label, the loops it is in and the values of the
        variables of its unrolled loops

        Raises:
            ValueError: the simulated chip plays no {operation}
            ValueError: the simulated chip cannot evaluate {expression}
        """
        values = values or {}
        for schedulable in schedule.schedulables.values():
            start = offset + _to_samples(_resolve(schedulable["abs_time"], values))
            operation = schedule.operations[schedulable["operation_id"]]
            name = (*label, schedulable["name"])
            if isinstance(operation, TimeableScheduleBase) and not _get_reset_elements(
                operation
            ):
                yield from self.get_operations(operation, start, name, loops, values)
            elif isinstance(operation, LoopOperation):
                yield from self._get_loop_operations(
                    operation, start, (*name, None), loops, values
                )
            elif "control_flow_info" in operation.data:
                raise ValueError(f"the simulated chip plays no {operation.name}")
            else:
                yield start, operation, name, loops, values

    def _get_loop_operations(
        self,
        loop: LoopOperation,
        start: int,
        label: tuple,
        loops: Tuple[Loop, ...],
        values: Values,
    ) -> Iterator[_TimedOperation]:
        """Gets the operations of a loop's body, once or for each of its iterations"""
        if id(loop) not in self._is_dependent:
            self._is_dependent[id(loop)] = _is_dependent(loop.body, set(loop.domain))
        if not self._is_dependent[id(loop)]:
            yield from self._get_body_operations(
                loop.body, start, label, (*loops, Loop(loop.repetitions)), values
            )
            return
        for iteration in range(loop.repetitions):
            iteration_values = {
                **values,
                **{
                    variable: domain[iteration]
                    for variable, domain in loop.domain.items()
                },
            }
            yield from self._get_body_operations(
                loop.body,
                start,
                label,
                (*loops, Loop(loop.repetitions, iteration)),
                iteration_values,
            )
            start += _to_samples(_resolve(loop.body.duration, iteration_values))

    def _get_body_operations(
        self,
        body: Union[Operation, TimeableScheduleBase],
        start: int,
        label: tuple,
        loops: Tuple[Loop, ...],
        values: Values,
    ) -> Iterator[_TimedOperation]:
        """Gets the operations of a loop's body, a schedule or an operation"""
        if isinstance(body, TimeableScheduleBase):
            yield from self.get_operations(body, start, label, loops, values)
        else:
            yield start, body, label, loops, values


def _add_operation(
    timeline: Timeline,
    offsets: Dict[Tuple[str, str], List[Tuple[int, complex]]],
    start: int,
    operation: Any,
    label: tuple,
    loops: Tuple[Loop, ...],
    values: Values,
) -> None:
    """Adds what the operation plays to the timeline, its voltage offsets to the offsets
    of their port and clock"""
    elements = _get_reset_elements(operation)
    if elements:
        timeline.resets.append(Reset(start=start, elements=elements))
        return
    for raw in _get_infos(operation.data, "pulse_info"):
        info = _resolve_info(raw, values)
        if isinstance(raw.get("clock_freq_new"), Variable):
            info["clock_freq_new"] = _to_clock_frequency(info)
        _add_pulse_info(timeline, offsets, start + _to_samples(info["t0"]), info)
    for raw in _get_infos(operation.data, "acquisition_info"):
        info = _resolve_info(raw, values)
        timeline.acquisitions.append(
            Acquisition(
                start=start + _to_samples(info["t0"]),
                duration=_to_samples(info["duration"]),
                port=info["port"],
                clock=info["clock"],
                channel=info["acq_channel"],
                bin_mode=BinMode(info["bin_mode"]),
                protocol=info["protocol"],
                label=label,
                loops=loops,
            )
        )


def _add_pulse_info(
    timeline: Timeline,
    offsets: Dict[Tuple[str, str], List[Tuple[int, complex]]],
    start: int,
    info: Dict[str, Any],
) -> None:
    """Adds the pulse, voltage offset or clock change of the pulse info"""
    clock = info.get("clock")
    if "offset_path_I" in info:
        amplitude = complex(info["offset_path_I"], info["offset_path_Q"])
        offsets.setdefault((info["port"], clock), []).append((start, amplitude))
    elif info.get("reset_clock_phase"):
        timeline.clock_changes.append(ClockChange(start, clock, is_reset=True))
    elif "phase_shift" in info:
        shift = info["phase_shift"] / 360
        timeline.clock_changes.append(ClockChange(start, clock, phase_shift=shift))
    elif "clock_freq_new" in info:
        timeline.clock_changes.append(
            ClockChange(
                start, clock, frequency=info["clock_freq_new"], is_frequency_set=True
            )
        )
    elif info.get("wf_func") is not None:
        key = _get_key(info)
        samples = _get_samples(key, info)
        timeline.pulses.append(Pulse(start, info["port"], clock, samples, key))


def _get_offset_pulses(
    offsets: Dict[Tuple[str, str], List[Tuple[int, complex]]],
) -> Iterator[Pulse]:
    """Gets the pulses of the voltage offsets, each held until the next on its port and
    clock"""
    for (port, clock), changes in offsets.items():
        changes = sorted(changes, key=lambda change: change[0])
        for (start, amplitude), (end, _) in zip(changes, changes[1:]):
            if amplitude and end > start:
                samples = np.full(end - start, amplitude)
                yield Pulse(
                    start, port, clock, samples, ("offset", amplitude, end - start)
                )


def _get_clock_frequencies(schedule: TimeableScheduleBase) -> Dict[str, float]:
    """Gets the frequency of each clock of the schedule and of those within it, in hertz"""
    frequencies = {}
    for operation in schedule.operations.values():
        if isinstance(operation, LoopOperation):
            operation = operation.body
        if isinstance(operation, TimeableScheduleBase):
            frequencies.update(_get_clock_frequencies(operation))
    for name, resource in schedule.resources.items():
        frequency = resource.data.get("freq")
        if isinstance(frequency, (int, float)) and not math.isnan(frequency):
            frequencies[name] = frequency
    return frequencies


def _get_reset_elements(operation: Any) -> Tuple[str, ...]:
    """Gets the transmons the operation resets, none if it is no reset"""
    if isinstance(operation, TimeableScheduleBase):
        match = _MULTIPLEXED_RESET.fullmatch(operation.name)
        if match is None:
            return ()
        return tuple(ast.literal_eval(f"({match.group(1)},)"))
    gate_info = operation.data.get("gate_info") or {}
    if gate_info.get("operation_type") == "reset":
        return tuple(gate_info["device_elements"])
    return ()


def _get_infos(data: Mapping[str, Any], key: str) -> List[Dict[str, Any]]:
    """Gets an operation's pulse or acquisition infos, which it keeps as one or a list"""
    infos = data.get(key) or []
    return [infos] if isinstance(infos, Mapping) else list(infos)


def _is_dependent(operation: Any, variables: Set[Variable]) -> bool:
    """Whether what the operation plays, or when, depends on any of the variables; an
    acquisition's coordinates label its data and play nothing"""
    if not variables:
        return False
    if isinstance(operation, TimeableScheduleBase):
        return any(
            _is_variable_in(schedulable["abs_time"], variables)
            for schedulable in operation.schedulables.values()
        ) or any(
            _is_dependent(inner, variables) for inner in operation.operations.values()
        )
    if isinstance(operation, LoopOperation):
        return _is_dependent(operation.body, variables)
    infos = _get_infos(operation.data, "pulse_info") + [
        {name: value for name, value in info.items() if name != "coords"}
        for info in _get_infos(operation.data, "acquisition_info")
    ]
    return any(_is_variable_in(info, variables) for info in infos)


def _is_variable_in(value: Any, variables: Set[Variable]) -> bool:
    """Whether the value, or any within it, holds any of the variables"""
    if isinstance(value, Expression):
        return any(variable == value or variable in value for variable in variables)
    if isinstance(value, Mapping):
        return any(_is_variable_in(item, variables) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_is_variable_in(item, variables) for item in value)
    return False


def _resolve_info(info: Mapping[str, Any], values: Values) -> Dict[str, Any]:
    """Resolves the expressions of a pulse or acquisition info, but its coordinates"""
    return {
        name: value if name == "coords" else _resolve(value, values)
        for name, value in info.items()
    }


def _resolve(value: Any, values: Values) -> Any:
    """Resolves the value, if an expression, with the variables' values

    Raises:
        ValueError: the simulated chip cannot evaluate {expression}
    """
    if not isinstance(value, Expression):
        return value
    evaluated = value.substitute(dict(values))
    if isinstance(evaluated, Expression):
        evaluated = evaluated.reduce()
    if isinstance(evaluated, Expression):
        raise ValueError(f"the simulated chip cannot evaluate {value}")
    return evaluated


def _to_clock_frequency(info: Mapping[str, Any]) -> float:
    """Gets the clock frequency a swept SetClockFrequency sets: the compiler moves the
    sweep's domain to the sequencer's NCO, so that the variable's values are intermediate
    frequencies, whose clock frequency is the LO's plus theirs"""
    frequency = info["clock_freq_new"]
    if abs(frequency) > MAX_NCO_FREQ_HZ:
        return frequency
    return info["clock_freq_old"] - info["interm_freq_old"] + frequency


def _get_samples(key: Hashable, info: Dict[str, Any]) -> np.ndarray:
    """Gets the samples of the pulse info, kept by its key"""
    samples = _WAVEFORMS.get(key)
    if samples is None:
        samples = np.asarray(get_waveform(info, sampling_rate=1 / SAMPLE), complex)
        samples.setflags(write=False)
        if len(_WAVEFORMS) > _MAX_WAVEFORMS:
            _WAVEFORMS.clear()
        _WAVEFORMS[key] = samples
    return samples


def _get_key(info: Dict[str, Any]) -> Hashable:
    """Gets a key of what the pulse info plays, wherever it starts"""
    return tuple(
        (name, _get_hashable(value))
        for name, value in sorted(info.items())
        if name != "t0"
    )


def _get_hashable(value: Any) -> Hashable:
    """Gets a hashable of the value, an array by its bytes"""
    if isinstance(value, np.ndarray):
        return value.dtype.str, value.shape, value.tobytes()
    if isinstance(value, (list, tuple)):
        return tuple(_get_hashable(item) for item in value)
    if isinstance(value, dict):
        return tuple(
            (name, _get_hashable(item)) for name, item in sorted(value.items())
        )
    return value


def _to_samples(seconds: float) -> int:
    """Gets the samples of the seconds, to the nearest"""
    return round(seconds / SAMPLE)


def _get_phase(phase: float, frequency: float, samples: Any) -> Any:
    """Gets the phase, in turns, after the samples at the frequency, from the phase"""
    return (phase + get_turns(frequency, samples)) % 1.0
