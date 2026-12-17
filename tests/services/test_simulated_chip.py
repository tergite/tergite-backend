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
"""Tests of the simulated chip behind tergite-twin's digital twin of the cluster, which plays the
programs schedules compile to"""

import itertools
import json
import math
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

import numpy as np
import pytest
from qblox_instruments import ClusterType
from qblox_scheduler.backends.graph_compilation import SerialCompiler
from qblox_scheduler.backends.qblox_backend import QbloxHardwareCompilationConfig
from qblox_scheduler.enums import BinMode
from qblox_scheduler.instrument_coordinator.components.qblox import ClusterComponent
from qblox_scheduler.operations.control_flow_library import LoopOperation
from qblox_scheduler.operations.gate_library import X90, Measure, Reset, Rxy, X
from qblox_scheduler.operations.pulse_library import (
    IdlePulse,
    SetClockFrequency,
    ShiftClockPhase,
    SoftSquarePulse,
    SquarePulse,
)
from qblox_scheduler.resources import ClockResource
from qblox_scheduler.schedules import TimeableSchedule
from qblox_scheduler.waveforms import soft_square
from tergite_twin.chip.cell import Cell, get_parked_energies
from tergite_twin.chip.resonator import get_transmission

from libs.device_parameters.dtos import ChipConfig
from libs.quantum_executor.quantify.simulated_chip.twin import (
    CZ_MIXER_FREQUENCY,
    create_twin,
    get_lab,
    get_twin_chip,
)
from libs.quantum_executor.quantify.utils.config import (
    QuantifyMetadata,
)
from tests.utils.chips import get_chip_config, get_clusters_device
from tests.utils.env import TEST_QUANTIFY_CONFIG_FILE, TEST_QUANTIFY_METADATA_FILE

_CHIP = get_chip_config()
_QUBIT = _CHIP.qubits["q12"]
_RESONATOR = _CHIP.resonators["q12"]
_REPETITIONS = 1000
_PAIR_REPETITIONS = 400
_COUPLER = _CHIP.couplers["q12_q13"]
_CZ_AMPLITUDE = 0.5
# the dummy cluster under a name of its own, which no other test's cluster takes
_CLUSTER = "test_simulated_chip_cluster"
_HARDWARE_CONFIG = QbloxHardwareCompilationConfig.model_validate(
    json.loads(
        Path(TEST_QUANTIFY_CONFIG_FILE).read_text().replace("clusterA", _CLUSTER)
    )
)
_TWIN_CHIP = get_twin_chip(_CHIP)
_MODULE_TYPES = {
    "QCM_RF": ClusterType.CLUSTER_QCM_RF,
    "QRM_RF": ClusterType.CLUSTER_QRM_RF,
}
# a chip whose shots tell |1> from |2> apart
_QUIET_CHIP = _CHIP.model_copy(update={"readout_noise": 2e-4})


@pytest.fixture(scope="module")
def device(tmp_path_factory):
    """The quantum device of the gate-level seed on the dummy clusters"""
    device = get_clusters_device("test_simulated_chip", tmp_path_factory.mktemp("chip"))
    device.hardware_config = _HARDWARE_CONFIG
    yield device


@pytest.fixture
def chip():
    """The twin of the dummy cluster, the test chip behind it"""
    with _get_twin(_CHIP) as component:
        yield component


@pytest.mark.parametrize("turns", [0.25, 0.5, 0.8])
def test_a_resonant_pulse_rotates_at_the_chips_rabi_frequency(device, chip, turns):
    duration = 100e-9
    amplitude = turns / (_QUBIT.rabi_frequency * duration)
    schedule = _get_schedule()
    schedule.add(SetClockFrequency(clock="q12.01", frequency=_QUBIT.frequency))
    schedule.add(
        SquarePulse(
            amplitude=amplitude, duration=duration, port="q12:mw", clock="q12.01"
        )
    )
    schedule.add(Measure("q12"))

    excited = _get_excited(device, chip, schedule)

    # three standard deviations of the drawn shots' share at its widest, a half
    assert excited == pytest.approx(math.sin(math.pi * turns) ** 2, abs=0.05)


def test_spectroscopy_finds_the_chips_frequency_not_the_calibrations(device, chip):
    calibrated = device.get_element("q12").clock_freqs.f01
    frequencies = calibrated + np.linspace(-0.5e6, 0.5e6, 21)
    duration = 4e-6
    # a pi pulse on resonance, so that the line peaks there, not on its side lobes
    amplitude = 0.5 / (_QUBIT.rabi_frequency * duration)
    schedule = _get_schedule()
    for index, frequency in enumerate(frequencies):
        schedule.add(Reset("q12"))
        schedule.add(SetClockFrequency(clock="q12.01", frequency=frequency))
        schedule.add(
            SquarePulse(
                amplitude=amplitude, duration=duration, port="q12:mw", clock="q12.01"
            )
        )
        schedule.add(Measure("q12", coords={"acq_index": index}))

    excited = _get_excited(device, chip, schedule)

    assert frequencies[np.argmax(excited)] == pytest.approx(_QUBIT.frequency, abs=60e3)
    assert abs(calibrated - _QUBIT.frequency) > 100e3


def test_ramsey_fringes_beat_at_the_clocks_detuning(device, chip):
    detuning, delays = 2e6, np.arange(64) * 40e-9
    schedule = _get_schedule()
    for index, delay in enumerate(delays):
        schedule.add(Reset("q12"))
        schedule.add(
            SetClockFrequency(clock="q12.01", frequency=_QUBIT.frequency + detuning)
        )
        schedule.add(X90("q12"))
        schedule.add(X90("q12"), rel_time=delay)
        schedule.add(Measure("q12", coords={"acq_index": index}))

    excited = _get_excited(device, chip, schedule)

    spectrum = np.abs(np.fft.rfft(excited - excited.mean(), n=4096))
    beat = np.fft.rfftfreq(4096, d=40e-9)[np.argmax(spectrum)]
    assert beat == pytest.approx(detuning, rel=0.03)


@pytest.mark.parametrize("phase_shift, expected", [(0, 1.0), (90, 0.5), (180, 0.0)])
def test_a_clocks_phase_shift_turns_its_later_pulses(
    device, chip, phase_shift, expected
):
    schedule = _get_schedule()
    schedule.add(SetClockFrequency(clock="q12.01", frequency=_QUBIT.frequency))
    schedule.add(X90("q12"))
    schedule.add(ShiftClockPhase(phase_shift=phase_shift, clock="q12.01"))
    schedule.add(X90("q12"))
    schedule.add(Measure("q12"))

    assert _get_excited(device, chip, schedule) == pytest.approx(expected, abs=0.05)


def test_a_pulses_phase_advance_undoes_its_clocks_detuning(device, chip):
    """As tergite-tuner's Ramsey nodes take it to, emulating a detuning by the phase of
    their second pulse"""
    delay = 248e-9
    # a quarter turn between the pulses, which a phase advance the wrong way doubles
    turns = 0.25
    detuning = turns / (delay + device.get_element("q12").rxy.duration)
    schedule = _get_schedule()
    schedule.add(
        SetClockFrequency(clock="q12.01", frequency=_QUBIT.frequency + detuning)
    )
    schedule.add(X90("q12"))
    schedule.add(Rxy(90, -360 * turns, "q12"), rel_time=delay)
    schedule.add(Measure("q12"))

    assert _get_excited(device, chip, schedule) == pytest.approx(1.0, abs=0.03)


@pytest.mark.parametrize("direction, phase", [("ahead", -90), ("behind", 90)])
def test_a_clocks_phase_shift_turns_later_pulses_in_the_qubits_phase_direction(
    device, direction, phase
):
    """A shift of 90 then Rxy(90, -90) is X90 where the shift moves the carrier ahead"""
    schedule = _get_schedule()
    schedule.add(SetClockFrequency(clock="q12.01", frequency=_QUBIT.frequency))
    schedule.add(X90("q12"))
    schedule.add(ShiftClockPhase(phase_shift=90, clock="q12.01"))
    schedule.add(Rxy(90, phase, "q12"))
    schedule.add(Measure("q12"))

    with _get_twin(_get_chip(direction)) as chip:
        excited = _get_excited(device, chip, schedule)

    assert excited == pytest.approx(1.0, abs=0.03)


@pytest.mark.parametrize("direction, sign", [("ahead", -1), ("behind", 1)])
def test_a_clocks_phase_shift_undoes_its_detuning(device, direction, sign):
    delay = 248e-9
    turns = 0.25
    detuning = turns / (delay + device.get_element("q12").rxy.duration)
    schedule = _get_schedule()
    schedule.add(
        SetClockFrequency(clock="q12.01", frequency=_QUBIT.frequency + detuning)
    )
    schedule.add(X90("q12"))
    schedule.add(ShiftClockPhase(phase_shift=sign * 360 * turns, clock="q12.01"))
    schedule.add(X90("q12"), rel_time=delay)
    schedule.add(Measure("q12"))

    with _get_twin(_get_chip(direction)) as chip:
        excited = _get_excited(device, chip, schedule)

    assert excited == pytest.approx(1.0, abs=0.03)


def test_an_excited_transmon_relaxes_at_its_t1(device, chip):
    delay = 30e-6
    schedule = _get_schedule()
    schedule.add(SetClockFrequency(clock="q12.01", frequency=_QUBIT.frequency))
    schedule.add(Rxy(180, 0, "q12"))
    schedule.add(IdlePulse(delay))
    schedule.add(Measure("q12"))

    excited = _get_excited(device, chip, schedule)

    assert excited == pytest.approx(math.exp(-delay / _QUBIT.t1), abs=0.02)


@pytest.mark.parametrize("level", [0, 1])
def test_the_resonators_dip_shifts_with_its_transmons_level(device, chip, level):
    frequencies = _RESONATOR.frequency + np.linspace(-1.5e6, 1e6, 51)
    schedule = _get_schedule()
    for index, frequency in enumerate(frequencies):
        schedule.add(Reset("q12"))
        schedule.add(SetClockFrequency(clock="q12.ro", frequency=frequency))
        if level:
            schedule.add(SetClockFrequency(clock="q12.01", frequency=_QUBIT.frequency))
            schedule.add(X("q12"))
        schedule.add(Measure("q12", coords={"acq_index": index}))

    values = np.asarray(_play(device, chip, schedule)[0]).ravel()

    amplitude = device.get_element("q12").measure.pulse_amp
    dip = frequencies[np.argmin(np.abs(values))]
    expected = _RESONATOR.frequency + level * _RESONATOR.dispersive_shift
    # pulled towards the bare frequency by the readout's amplitude
    pull = 1 / (1 + (amplitude / _RESONATOR.critical_amplitude) ** 2)
    expected = _RESONATOR.bare_frequency + (expected - _RESONATOR.bare_frequency) * pull
    assert dip == pytest.approx(expected, abs=60e3)


def test_appended_shots_run_in_order_each_loop_iteration_too(device, chip):
    body = TimeableSchedule("body")
    body.add(Reset("q12"))
    body.add(SetClockFrequency(clock="q12.01", frequency=_QUBIT.frequency))
    body.add(X("q12"))
    body.add(Measure("q12", coords={"acq_index": 0}, bin_mode=BinMode.APPEND))
    body.add(Reset("q12"))
    body.add(Measure("q12", coords={"acq_index": 1}, bin_mode=BinMode.APPEND))
    schedule = TimeableSchedule("looped", repetitions=3)
    schedule.add(LoopOperation(body=body, repetitions=5))

    acquired = _play(device, chip, schedule)[0]

    assert acquired.shape == (30,)
    excited = _to_excited(device, _get_shots(acquired, 2))
    # a reset of 5 T1 leaves a shot in a hundred or so excited
    assert excited[:, 0].mean() > 0.8 and excited[:, 1].mean() < 0.2


def test_shots_spread_with_the_chips_readout_noise(device, chip):
    schedule = TimeableSchedule("shots", repetitions=4000)
    schedule.add(Reset("q12"))
    schedule.add(Measure("q12", bin_mode=BinMode.APPEND))

    values = np.asarray(_play(device, chip, schedule)[0]).ravel()

    integration = device.get_element("q12").measure.integration_time
    expected = _CHIP.readout_noise * math.sqrt(1e-6 / integration)
    assert np.std(values.real) == pytest.approx(expected, rel=0.05)
    assert np.mean(values) == pytest.approx(_get_response(device, 0), abs=1e-4)


def test_a_transmon_read_mid_circuit_plays_on_from_the_level_it_was_read_in(
    device, chip
):
    schedule = _get_schedule()
    schedule.add(SetClockFrequency(clock="q12.01", frequency=_QUBIT.frequency))
    schedule.add(Measure("q12"))
    schedule.add(X("q12"))
    schedule.add(Measure("q12", coords={"acq_index": 1}))

    excited = _get_excited(device, chip, schedule)

    assert excited == pytest.approx([0.0, 1.0], abs=0.05)


def test_a_couplers_flux_pulse_at_their_difference_swaps_11_with_02_and_back(device):
    durations = np.arange(24, 328, 16) * 1e-9
    schedule = _get_pair_schedule()
    for index, duration in enumerate(durations):
        _add_pair_preparation(schedule, is_control_excited=True)
        _add_flux_pulse(schedule, duration)
        _add_pair_measurement(schedule, index)

    with _get_twin(_QUIET_CHIP) as chip:
        acquired = _play(device, chip, schedule)

    levels = _get_pair_levels(device, acquired, len(durations))

    swapped = np.mean(np.all(levels == (0, 2), axis=-1), axis=0)
    returned = np.mean(np.all(levels == (1, 1), axis=-1), axis=0)
    # of the |11> the seed's X gates prepare, short of all of it by the coupler's own
    # levels, T1 and the grid of durations
    assert returned[0] > 0.8
    assert swapped.max() > 0.8 * returned[0]
    assert returned[np.argmax(swapped) :].max() > 0.8 * returned[0]


# the twin plays each phase's gate through matrix exponentials of its own, which take minutes
# on a slow CI runner
@pytest.mark.timeout(600)
def test_a_full_swap_through_02_adds_the_chips_conditional_phase(device):
    """Short of pi, as the pulse moves the coupler and so the resonance it was tuned to"""
    duration = _get_full_swap_duration()
    phases = np.arange(4) * 90
    points = list(itertools.product((False, True), phases))
    schedule = _get_pair_schedule()
    for index, (is_control_excited, phase) in enumerate(points):
        _add_pair_preparation(schedule, is_control_excited, is_target_rotated=True)
        _add_flux_pulse(schedule, duration)
        schedule.add(Rxy(90, phase, "q12"))
        schedule.add(Measure("q12", coords={"acq_index": index}))

    with _get_twin(_QUIET_CHIP) as chip:
        excited = _get_excited(device, chip, schedule).reshape(2, len(phases))

    fringes = (excited - 0.5) @ np.exp(-1j * np.radians(phases))
    conditional = np.degrees(np.angle(fringes[1] / fringes[0])) % 360
    assert conditional == pytest.approx(_get_conditional_phase(duration), abs=15)


@pytest.mark.parametrize("is_coupled", [True, False])
def test_coupled_transmons_pick_up_their_static_zz_while_idle(device, is_coupled):
    chip_config = _QUIET_CHIP.model_copy(
        update={"should_simulate_static_zz": is_coupled}
    )
    delay = 2e-6
    phases = np.arange(8) * 45
    points = list(itertools.product((False, True), phases))
    schedule = _get_pair_schedule()
    for index, (is_control_excited, phase) in enumerate(points):
        _add_pair_preparation(schedule, is_control_excited, is_target_rotated=True)
        schedule.add(Rxy(90, phase, "q12"), rel_time=delay)
        schedule.add(Measure("q12", coords={"acq_index": index}))

    with _get_twin(chip_config) as chip:
        excited = _get_excited(device, chip, schedule).reshape(2, len(phases))

    fringes = (excited - 0.5) @ np.exp(-1j * np.radians(phases))
    conditional = np.angle(fringes[1] / fringes[0])
    parked = _get_parked()
    zz = parked[1, 1] - parked[1, 0] - parked[0, 1]
    turns = zz * (delay + device.get_element("q12").rxy.duration) if is_coupled else 0
    assert math.cos(conditional) == pytest.approx(
        math.cos(2 * math.pi * turns), abs=0.05
    )


@pytest.mark.parametrize("current, expected", [(1e-3, 0.0), (0.0, 1.0)])
def test_a_couplers_dc_current_moves_its_transmons(device, current, expected):
    """1 mA moves the coupler 0.1 flux quanta, and q12 megahertz"""
    duration = 4e-6
    schedule = _get_schedule()
    schedule.add(SetClockFrequency(clock="q12.01", frequency=_QUBIT.frequency))
    schedule.add(
        SquarePulse(
            amplitude=0.5 / (_QUBIT.rabi_frequency * duration),
            duration=duration,
            port="q12:mw",
            clock="q12.01",
        )
    )
    schedule.add(Measure("q12"))

    with _get_twin(_CHIP, current) as chip:
        excited = _get_excited(device, chip, schedule)

    flux = _COUPLER.flux_offset + _COUPLER.flux_per_current * 1e-3
    assert abs(_get_parked(flux)[1, 0] - _QUBIT.frequency) > 1e6
    assert excited == pytest.approx(expected, abs=0.1)


def _get_chip(phase_direction: str) -> ChipConfig:
    """Gets the test chip, q12's carrier moved in the direction by a phase shift"""
    qubit = _QUBIT.model_copy(update={"phase_direction": phase_direction})
    return _CHIP.model_copy(update={"qubits": {**_CHIP.qubits, "q12": qubit}})


def _get_schedule() -> TimeableSchedule:
    """Gets a schedule of the test's repetitions, from a reset of q12"""
    schedule = TimeableSchedule("test", repetitions=_REPETITIONS)
    schedule.add(Reset("q12"))
    return schedule


@contextmanager
def _get_twin(chip: ChipConfig, current: float = 0.0) -> Iterator[ClusterComponent]:
    """Gets the component of a twin of the dummy cluster with the chip behind it, its
    coupler's DC current set, closing the twin after"""
    lab = get_lab(chip, _HARDWARE_CONFIG, _CLUSTER, seed=5)
    lab.set_current("q12_q13", current)
    modules = (
        QuantifyMetadata.from_yaml(TEST_QUANTIFY_METADATA_FILE).root["clusterA"].modules
    )
    cluster = create_twin(
        _CLUSTER,
        lab,
        {
            int(slot): _MODULE_TYPES[module.instrument_type]
            for slot, module in modules.items()
        },
    )
    component = ClusterComponent(cluster)
    try:
        yield component
    finally:
        # the cluster's component makes its modules' and leaves them open
        for module in component._cluster_modules.values():
            module.close()
        component.close()
        cluster.close()


def _play(device, chip: ClusterComponent, schedule: TimeableSchedule):
    """Compiles the schedule for the dummy cluster and plays it on its twin"""
    compiled = SerialCompiler("test").compile(
        schedule, config=device.generate_compilation_config()
    )
    chip.prepare(compiled.compiled_instructions[_CLUSTER])
    chip.start()
    chip.wait_done(timeout_sec=60)
    return chip.retrieve_acquisition()


def _get_excited(
    device, chip: ClusterComponent, schedule: TimeableSchedule
) -> np.ndarray:
    """Plays the schedule and gets the share of q12 in |1> at each of its averaged
    acquisitions"""
    return _to_excited(device, np.asarray(_play(device, chip, schedule)[0]).ravel())


def _get_shots(acquired, points: int) -> np.ndarray:
    """Gets the shots of a channel's appended acquisitions, a row per shot and a column
    per acquisition index"""
    indices = acquired["acq_index"].values
    values = np.asarray(acquired)
    return np.stack([values[indices == index] for index in range(points)], axis=1)


def _to_excited(device, values: np.ndarray) -> np.ndarray:
    """Gets where each value lies between q12's responses of |0> and |1>, 0 at |0>"""
    ground, excited = _get_response(device, 0), _get_response(device, 1)
    span = excited - ground
    return np.real((values - ground) * np.conj(span)) / abs(span) ** 2


def _get_response(device, level: int, element: str = "q12") -> complex:
    """Gets what a transmon's calibrated measurement integrates with it in the level:
    its pulse's amplitude times the resonator's transmission, over the share of the
    integration the pulse fills"""
    measure = device.get_element(element).measure
    frequency = device.get_element(element).clock_freqs.readout
    amplitude = measure.pulse_amp
    filled = (measure.pulse_duration - measure.acq_delay) / measure.integration_time
    transmission = get_transmission(
        _TWIN_CHIP.resonators[element], np.array(frequency), level, np.array(amplitude)
    )
    return complex(amplitude * transmission * filled)


def _get_pair_schedule() -> TimeableSchedule:
    """Gets a schedule of shots of q12 and q13, with the clock of their coupler's flux
    pulse resonant with |11> to |02>"""
    schedule = TimeableSchedule("pair", repetitions=_PAIR_REPETITIONS)
    frequency = CZ_MIXER_FREQUENCY - _get_resonance()
    schedule.add_resource(ClockResource("q12_q13.cz", frequency))
    return schedule


def _add_pair_preparation(
    schedule: TimeableSchedule,
    is_control_excited: bool,
    is_target_rotated: bool = False,
) -> None:
    """Resets q12 and q13 and prepares q12, the target, in |1> or, rotated, on the
    equator, and q13, the control, in |1> if it is excited"""
    schedule.add(Reset("q12", "q13"))
    target = schedule.add(X90("q12") if is_target_rotated else X("q12"))
    if is_control_excited:
        schedule.add(X("q13"), ref_op=target, ref_pt="start")


def _add_flux_pulse(schedule: TimeableSchedule, duration: float) -> None:
    """Adds a flux pulse of the duration on q12 and q13's coupler"""
    schedule.add(
        SoftSquarePulse(
            amplitude=_CZ_AMPLITUDE,
            duration=duration,
            port="q12_q13:fl",
            clock="q12_q13.cz",
        )
    )


def _add_pair_measurement(schedule: TimeableSchedule, index: int) -> None:
    """Adds single shots of q12 and q13, at once, on channels 0 and 1"""
    first = schedule.add(
        Measure("q12", coords={"acq_index": index}, bin_mode=BinMode.APPEND)
    )
    schedule.add(
        Measure(
            "q13", coords={"acq_index": index}, acq_channel=1, bin_mode=BinMode.APPEND
        ),
        ref_op=first,
        ref_pt="start",
    )


def _get_pair_levels(device, acquired, points: int) -> np.ndarray:
    """Gets the levels of q12 and q13 in each shot of each point, the nearest of each
    one's level's responses"""
    levels = []
    for channel, element in enumerate(("q12", "q13")):
        values = _get_shots(acquired[channel], points)
        responses = np.array(
            [_get_response(device, level, element) for level in range(3)]
        )
        distances = np.abs(values[..., np.newaxis] - responses)
        levels.append(np.argmin(distances, axis=-1))
    return np.stack(levels, axis=-1)


def _get_full_swap_duration() -> float:
    """Gets the duration of the flux pulse that takes |11> to |02> and back, on a grid of
    4 ns"""
    cell = _get_pair_cell()
    index = [tuple(state) for state in cell.basis].index((1, 1, 0))
    eleven = cell._dressed[:, index]
    durations = np.arange(24, 400, 4)
    returned = []
    for duration in durations:
        # the CZ mixer halves the pulse on its way to the chip
        samples = soft_square(np.arange(duration) * 1e-9, _CZ_AMPLITUDE / 2)
        state = cell.play_flux(
            np.outer(eleven, eleven.conj()).ravel(),
            "q12_q13",
            samples.astype(complex),
            -_get_resonance(),
            0.0,
        )
        returned.append(cell.get_populations(state)[index])
    swapped = int(np.argmin(returned))
    return float(durations[swapped + np.argmax(returned[swapped:])]) * 1e-9


def _get_conditional_phase(duration: float) -> float:
    """Gets the conditional phase, in degrees, of the coupler's resonant flux pulse of the
    duration, as the chip's q12, q13 and coupler play it"""
    cell = _get_pair_cell()
    samples = soft_square(np.arange(round(duration * 1e9)) * 1e-9, _CZ_AMPLITUDE / 2)
    states = [tuple(state) for state in cell.basis]
    indices = [
        states.index(levels + (0,)) for levels in ((0, 0), (1, 0), (0, 1), (1, 1))
    ]
    ground = cell._dressed[:, indices[0]]
    phases = [0.0]
    for index in indices[1:]:
        state = (ground + cell._dressed[:, index]) / math.sqrt(2)
        played = cell.play_flux(
            np.outer(state, state.conj()).ravel(),
            "q12_q13",
            samples.astype(complex),
            -_get_resonance(),
            0.0,
        ).reshape(len(cell.basis), len(cell.basis))
        dressed = cell._dressed.conj().T @ played @ cell._dressed
        phases.append(np.angle(dressed[index, indices[0]]))
    return float(np.degrees(phases[3] - phases[1] - phases[2]) % 360)


def _get_pair_cell() -> Cell:
    """Gets q12, q13 and their coupler as the twin plays them while the coupler's line plays"""
    return Cell(
        {name: _TWIN_CHIP.transmons[name] for name in ("q12", "q13")},
        {"q12_q13": _TWIN_CHIP.couplers["q12_q13"]},
    )


def _get_resonance() -> float:
    """Gets the difference of the energies of q12 and q13's |02> and |11>, parked"""
    parked = _get_parked()
    return parked[0, 2] - parked[1, 1]


def _get_parked(flux: Optional[float] = None) -> np.ndarray:
    """Gets the energies of q12 and q13 with their coupler parked at a flux, its offset if
    none, by their levels"""
    coupler = _TWIN_CHIP.couplers["q12_q13"]
    first, second = (_TWIN_CHIP.transmons[name] for name in coupler.transmons)
    flux = coupler.flux_offset if flux is None else flux
    return get_parked_energies(first, second, coupler, flux)
