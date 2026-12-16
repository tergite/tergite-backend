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
"""Tests of the quantify schedules of gate-level circuits"""

import json
import math
from typing import Any, Collection, Dict, Generator, List, Optional

import numpy as np
import pytest
import toml

from libs.device_parameters import BackendConfig
from libs.quantum_executor.base import gates
from libs.quantum_executor.base.circuits import QasmCircuit
from libs.quantum_executor.base.qasm import to_native_circuit
from libs.quantum_executor.base.quantum_job.dtos import NativeQobjConfig
from libs.quantum_executor.quantify.scheduling import get_compilation_config
from tests.utils.circuits import get_gate_level_seed, get_qasm
from tests.utils.env import (
    TEST_BACKEND_SETTINGS_FILE,
    TEST_QUANTIFY_CONFIG_FILE,
    TEST_QUANTIFY_SEED_FILE,
)
from utils.exc import UnsupportedCircuitError

_ELEMENTS = ["q12", "q13", "q14"]
_NATIVE_CONFIG = NativeQobjConfig.from_measurement_settings(
    meas_level=2, meas_return="single", shots=1, n_qubits=3
)
_DRIVE = gates.Frame(kind="drive", qubit_ids=(12,))
_READOUT = gates.Frame(kind="readout", qubit_ids=(12,))
_COUPLER = gates.Frame(kind="coupler", qubit_ids=(12, 13))
_NS = 1e-9


@pytest.fixture
def quantum_device() -> Generator[Any, Any, None]:
    """A quantum device without hardware, its transmons and edges from the test seed"""
    from qblox_scheduler.device_under_test.quantum_device import QuantumDevice

    from libs.quantum_executor.quantify.device import apply_calibration

    device = QuantumDevice("test_gate_level_circuits")
    backend_config = BackendConfig.from_toml(
        TEST_BACKEND_SETTINGS_FILE, seed_file=TEST_QUANTIFY_SEED_FILE
    )
    apply_calibration(device, backend_config)
    yield device


@pytest.fixture
def calibrated_backend_config(tmp_path) -> BackendConfig:
    """The test backend config, with the seed the gate-level jobs run on, whose coupler of
    q12 and q13 is calibrated"""
    seed_file = tmp_path / "seed.toml"
    seed_file.write_text(toml.dumps(get_gate_level_seed()))
    return BackendConfig.from_toml(TEST_BACKEND_SETTINGS_FILE, seed_file=str(seed_file))


@pytest.fixture
def calibrated_device(calibrated_backend_config) -> Generator[Any, Any, None]:
    """A quantum device without hardware, of the calibrated backend config"""
    from qblox_scheduler.device_under_test.quantum_device import QuantumDevice

    from libs.quantum_executor.quantify.device import apply_calibration

    device = QuantumDevice("test_pulse_level_circuits")
    apply_calibration(device, calibrated_backend_config)
    yield device


def test_each_shot_starts_after_the_qubits_relax(quantum_device):
    """The first operation of a shot waits RELAXATION_DURATION, so that a shot does not
    start in the state the last one left"""
    from qblox_scheduler.backends.graph_compilation import SerialCompiler

    from libs.quantum_executor.quantify.circuits import (
        RELAXATION_DURATION,
        get_circuit_schedule,
    )

    circuit = _get_circuit([gates.Measure(qubit=0, clbit=0, channel=0)])
    schedule = get_circuit_schedule(
        circuit, _NATIVE_CONFIG, **_get_kwargs(quantum_device)
    )
    compiled = SerialCompiler("test").compile(
        schedule, config=get_compilation_config(quantum_device)
    )

    idle, measure = list(schedule.schedulables)
    assert _get_shot(compiled).schedulables[measure]["abs_time"] == RELAXATION_DURATION


def test_a_reset_of_one_qubit_leaves_no_other_idle(quantum_device):
    """Each gate runs as late as the next on its qubits lets it, so q12's rotation waits
    out q13's reset instead of holding its state through it"""
    circuit = _get_circuit(
        [
            gates.Rxy(0, math.pi, 0.0),
            gates.Reset(1),
            gates.Measure(qubit=0, clbit=0, channel=0),
            gates.Measure(qubit=1, clbit=1, channel=1),
        ]
    )

    rotation, reset, first_measure, second_measure = _get_start_times(
        quantum_device, circuit
    )

    assert reset == 0.0
    assert first_measure == second_measure == pytest.approx(300e-6)
    assert rotation == pytest.approx(first_measure - 56 * _NS)


def test_each_qubits_last_gate_ends_with_the_circuit(quantum_device):
    circuit = _get_circuit(
        [gates.Rxy(0, math.pi, 0.0), gates.Delay(qubits=(1,), duration=1e-6)]
    )

    rotation, delay = _get_start_times(quantum_device, circuit)

    assert delay == 0.0
    assert rotation == pytest.approx(1e-6 - 56 * _NS)


def test_a_barrier_lines_its_qubits_up(quantum_device):
    circuit = _get_circuit(
        [
            gates.Rxy(0, math.pi, 0.0),
            gates.Barrier(qubits=(0, 1)),
            gates.Rxy(1, math.pi, 0.0),
            gates.Rxy(1, math.pi, 0.0),
        ]
    )

    first, _, second, third = _get_start_times(quantum_device, circuit)

    assert second == pytest.approx(first + 56 * _NS)
    assert third == pytest.approx(second + 56 * _NS)


def test_measurements_of_one_qubit_follow_each_other(quantum_device):
    circuit = _get_circuit(
        [
            gates.Measure(qubit=0, clbit=0, channel=0),
            gates.Measure(qubit=0, clbit=1, channel=1),
        ]
    )

    got = _get_start_times(quantum_device, circuit)

    measure_duration = _get_measure_duration(quantum_device, "q12")
    assert got == pytest.approx([0.0, measure_duration])


def test_a_gate_ends_where_the_next_on_its_qubits_starts(calibrated_device):
    """Each gate takes the time quantify compiles it to, its CZ's waits included"""
    circuit = _get_circuit(
        [
            gates.Rxy(0, math.pi, 0.0),
            gates.CZ(control=0, target=1),
            gates.Rxy(1, math.pi, 0.0),
        ]
    )

    before, cz, after = _get_start_times(calibrated_device, circuit)

    assert cz == pytest.approx(before + 56 * _NS)
    assert after == pytest.approx(cz + _get_cz_duration(calibrated_device))


def test_delays_of_one_qubit_follow_each_other(quantum_device):
    circuit = _get_circuit(
        [
            gates.Delay(qubits=(0,), duration=1e-6),
            gates.Delay(qubits=(0,), duration=1e-6),
        ]
    )

    assert _get_start_times(quantum_device, circuit) == pytest.approx([0.0, 1e-6])


def test_measurements_are_acquired_on_their_channels(quantum_device):
    from libs.quantum_executor.quantify.circuits import get_circuit_schedule

    circuit = _get_circuit(
        [
            gates.Measure(qubit=2, clbit=0, channel=0),
            gates.Measure(qubit=0, clbit=1, channel=1),
        ]
    )

    schedule = get_circuit_schedule(
        circuit, _NATIVE_CONFIG, **_get_kwargs(quantum_device)
    )

    got = {
        operation.data["gate_info"]["acq_channel_override"]: operation.data[
            "gate_info"
        ]["device_elements"]
        for operation in _get_gate_operations(schedule)
    }
    assert got == {0: ["q14"], 1: ["q12"]}


@pytest.mark.parametrize("control, target", [(0, 1), (1, 0)])
def test_cz_runs_on_the_coupler_of_its_qubits_in_either_order(
    quantum_device, control, target
):
    from libs.quantum_executor.quantify.circuits import get_circuit_schedule

    circuit = _get_circuit([gates.CZ(control=control, target=target)])

    schedule = get_circuit_schedule(
        circuit, _NATIVE_CONFIG, **_get_kwargs(quantum_device)
    )

    [operation] = _get_gate_operations(schedule)
    assert operation.data["gate_info"]["device_elements"] == ["q12", "q13"]


def test_cz_of_uncoupled_qubits_is_refused(quantum_device):
    from libs.quantum_executor.quantify.circuits import get_circuit_schedule

    circuit = _get_circuit([gates.CZ(control=1, target=2)])

    with pytest.raises(UnsupportedCircuitError, match="q13 and q14 have no coupler"):
        get_circuit_schedule(circuit, _NATIVE_CONFIG, **_get_kwargs(quantum_device))


def test_circuit_wider_than_the_device_is_refused(quantum_device):
    from libs.quantum_executor.quantify.circuits import get_circuit_schedule

    circuit = gates.NativeCircuit(name="wide", num_qubits=4, num_clbits=0, gates=())

    with pytest.raises(UnsupportedCircuitError, match="has 4 qubits"):
        get_circuit_schedule(circuit, _NATIVE_CONFIG, **_get_kwargs(quantum_device))


@pytest.mark.parametrize(
    "roles, expected",
    [(None, ("control", "target")), (("q13", "q12"), ("target", "control"))],
    ids=["by-name", "given"],
)
def test_a_czs_phase_corrections_go_to_its_qubits_by_role(tmp_path, roles, expected):
    """Each correction is its control's or its target's, as the calibration names them,
    or else as the coupler's name orders its qubits"""
    from qblox_scheduler.device_under_test.quantum_device import QuantumDevice

    from libs.quantum_executor.quantify.device import apply_calibration

    seed = get_gate_level_seed()
    coupler = seed["calibration_config"]["coupler"][0]
    if roles is not None:
        coupler["control_qubit"], coupler["target_qubit"] = roles
    seed_file = tmp_path / "seed.toml"
    seed_file.write_text(toml.dumps(seed))
    config = BackendConfig.from_toml(TEST_BACKEND_SETTINGS_FILE, seed_file=seed_file)
    device = QuantumDevice("test_cz_roles")
    apply_calibration(device, config)
    edge = device.get_edge("q12_q13")

    corrections = {
        "control": math.degrees(coupler["control_rz_lambda"]),
        "target": math.degrees(coupler["target_rz_lambda"]),
    }
    got = (edge.cz.parent_phase_correction, edge.cz.child_phase_correction)
    assert got == pytest.approx(tuple(corrections[role] for role in expected))


def test_a_couplers_cz_plays_at_its_calibrated_frequency(tmp_path):
    """tergite-tuner keeps the CZ's frequency as its offset from the downconversion
    frequency, so the edge converts it both ways"""
    from qblox_scheduler.device_under_test.quantum_device import QuantumDevice

    from libs.quantum_executor.quantify.device import (
        apply_calibration,
        get_frame_frequencies,
    )

    seed = get_gate_level_seed()
    frequency = seed["calibration_config"]["coupler"][0]["frequency"]
    seed_file = tmp_path / "seed.toml"
    seed_file.write_text(toml.dumps(seed))
    config = BackendConfig.from_toml(TEST_BACKEND_SETTINGS_FILE, seed_file=seed_file)
    device = QuantumDevice("test_cz_frequency")
    apply_calibration(device, config)
    edge = device.get_edge("q12_q13")

    cz_config = edge.generate_edge_config()["q12_q13"]["CZ"]
    frame_frequency = get_frame_frequencies(device)["q12_q13_coupler"]
    assert cz_config.factory_kwargs["square_freq"] == pytest.approx(frequency)
    assert frame_frequency == pytest.approx(frequency)


def test_a_device_reapplied_without_its_couplers_drops_their_edges(quantum_device):
    from libs.quantum_executor.quantify.device import apply_calibration

    backend_config = BackendConfig.from_toml(
        TEST_BACKEND_SETTINGS_FILE, seed_file=TEST_QUANTIFY_SEED_FILE
    )
    without_couplers = backend_config.model_copy(
        update={
            "calibration_config": backend_config.calibration_config.model_copy(
                update={"coupler": []}
            )
        }
    )

    apply_calibration(quantum_device, without_couplers)

    assert list(quantum_device.edges) == []
    assert list(quantum_device.elements) == ["q12", "q13", "q14"]


def test_the_logged_timing_table_is_of_one_shot(quantum_device, tmp_path):
    from qblox_scheduler.backends.graph_compilation import SerialCompiler
    from qblox_scheduler.quantify_utils import gen_tuid

    from libs.quantum_executor.quantify.circuits import get_circuit_schedule
    from libs.quantum_executor.utils.folders import create_exp_folder
    from libs.quantum_executor.utils.logger import ExperimentLogger

    native_config = NativeQobjConfig.from_measurement_settings(
        meas_level=2, meas_return="single", shots=3, n_qubits=3
    )
    circuit = _get_circuit([gates.Measure(qubit=0, clbit=0, channel=0)])
    schedule = get_circuit_schedule(
        circuit, native_config, **_get_kwargs(quantum_device)
    )
    compiled = SerialCompiler("test").compile(
        schedule, config=get_compilation_config(quantum_device)
    )
    tuid = gen_tuid()
    create_exp_folder(tuid, datadir=str(tmp_path))

    ExperimentLogger(tuid, datadir=tmp_path).log_schedule(compiled)

    (table,) = tmp_path.glob("*/*/compiled_schedule_expected.csv")
    assert sum("SSBIntegrationComplex" in line for line in table.open()) == 1


@pytest.mark.parametrize("qubit_id, expected", [(6, "q06"), (12, "q12")])
def test_transmons_are_named_as_the_hardware_config_names_ports(qubit_id, expected):
    from libs.quantum_executor.quantify.device import get_element_name

    assert get_element_name(qubit_id) == expected


def test_a_pulse_block_follows_what_precedes_it_and_runs_its_frames_side_by_side(
    calibrated_device,
):
    block = gates.PulseBlock(
        operations=(
            gates.Play(frame=_DRIVE, samples=(0.1,) * 10),
            gates.Play(frame=_READOUT, samples=(0.2,) * 20),
            gates.Play(frame=_COUPLER, samples=(0.1,) * 4),
        )
    )
    circuit = _get_circuit([gates.Rxy(0, math.pi, 0.0), block])

    got = _get_pulse_times(calibrated_device, circuit)

    rotation_end = got[("Rxy", "q12:mw")] + 56 * _NS
    assert got[("NumericalPulse", "q12:mw")] == pytest.approx(rotation_end)
    assert got[("NumericalPulse", "q12:res")] == pytest.approx(rotation_end)
    assert got[("NumericalPulse", "q12_q13:fl")] == pytest.approx(rotation_end)


def test_operations_of_a_frame_follow_each_other_on_the_time_grid(calibrated_device):
    """A frame's next operation starts on the 4 ns grid after its last ends, and a phase
    update takes a grid interval, as a sequencer takes one update at a time"""
    block = gates.PulseBlock(
        operations=(
            gates.Play(frame=_DRIVE, samples=(0.1,) * 10),
            gates.ShiftPhase(frame=_DRIVE, phase=0.5),
            gates.Play(frame=_READOUT, samples=(0.2,) * 20),
            gates.Capture(frame=_READOUT, duration=16 * _NS, clbit=0, channel=0),
        )
    )

    got = _get_pulse_times(calibrated_device, _get_circuit([block]))

    start = got[("NumericalPulse", "q12:mw")]
    assert got[("ShiftClockPhase", "q12.01")] == pytest.approx(start + 12 * _NS)
    assert got[("SSBIntegrationComplex", "q12:res")] == pytest.approx(start + 20 * _NS)


def test_a_pulse_block_holds_only_the_transmons_of_its_frames(calibrated_device):
    """A gate on q12 waits for the block's q12 frames to be done; one on q13, which the
    block does not play on, runs beside it"""
    block = gates.PulseBlock(
        operations=(
            gates.Play(frame=_DRIVE, samples=(0.1,) * 8),
            gates.Play(frame=_READOUT, samples=(0.2,) * 20),
            gates.Capture(frame=_READOUT, duration=16 * _NS, clbit=0, channel=0),
        )
    )
    circuit = _get_circuit(
        [block, gates.Rxy(0, math.pi, 0.0), gates.Rxy(1, math.pi, 0.0)]
    )

    got = _get_pulse_times(calibrated_device, circuit)

    start = got[("NumericalPulse", "q12:mw")]
    assert got[("Rxy", "q12:mw")] == pytest.approx(start + 36 * _NS)
    assert got[("Rxy", "q13:mw")] == pytest.approx(got[("Rxy", "q12:mw")])


def test_a_frame_whose_frequency_changes_starts_each_shot_at_its_own(calibrated_device):
    """Each shot runs the program anew, so a frame's frequency a block changes is set to
    its calibrated one as the shot starts"""
    block = gates.PulseBlock(
        operations=(gates.ShiftFrequency(frame=_DRIVE, frequency=-1e6),)
    )
    circuit = _get_circuit([block])

    schedule = _get_schedule(calibrated_device, circuit)

    reset, shift = [
        operation
        for operation in _get_all_operations(schedule)
        if type(operation).__name__ == "SetClockFrequency"
    ]
    drive_frequency = calibrated_device.get_element("q12").clock_freqs.f01
    assert reset.data["pulse_info"]["clock_freq_new"] == drive_frequency
    assert shift.data["pulse_info"]["clock_freq_new"] == drive_frequency - 1e6


def test_a_frame_the_device_has_not_is_refused(calibrated_device):
    frame = gates.Frame(kind="drive", qubit_ids=(15,))
    block = gates.PulseBlock(operations=(gates.Play(frame=frame, samples=(0.1,)),))

    with pytest.raises(UnsupportedCircuitError, match="frame q15_drive is not one of"):
        _get_schedule(calibrated_device, _get_circuit([block]))


def test_the_published_frames_are_those_a_job_plays_on(
    calibrated_device, calibrated_backend_config
):
    from libs.quantum_executor.quantify.defcals import get_pulse_calibration
    from libs.quantum_executor.quantify.device import get_frame_frequencies

    frames, _ = get_pulse_calibration(calibrated_backend_config)

    by_name = {frame.name: frame for frame in frames}
    assert set(by_name) == set(get_frame_frequencies(calibrated_device))
    q13_drive = by_name["q13_drive"]
    assert (q13_drive.kind, q13_drive.qubits, q13_drive.frequency) == (
        "drive",
        [1],
        5.2e9,
    )
    assert by_name["q12_q13_coupler"].qubits == [0, 1]
    # its coupler is not calibrated, so its frame has no frequency to play at
    assert "q12_q14_coupler" not in by_name


def test_a_phase_shift_moves_a_carrier_ahead_whose_lo_sits_below_it_or_as_configured(
    calibrated_device,
):
    """The gate-level seed's q14 is driven at 4.7 GHz, above the dummy clusters' LO of
    4.644 GHz; q12 and q13 below theirs"""
    from libs.quantum_executor.quantify.device import get_ahead_elements

    hardware_config = _get_hardware_config()
    configured = {"q12": "ahead", "q14": "behind"}

    assert get_ahead_elements(calibrated_device, hardware_config, {}) == {"q14"}
    assert get_ahead_elements(calibrated_device, None, {}) == set()
    for config in (hardware_config, None):
        assert get_ahead_elements(calibrated_device, config, configured) == {"q12"}


def test_a_virtual_z_is_a_negative_shift_where_a_shift_moves_the_carrier_ahead(
    quantum_device,
):
    circuit = _get_circuit(
        [
            gates.Rz(0, 0.3),
            gates.Rxy(0, math.pi / 2, 0.4),
            gates.Rz(1, 0.3),
            gates.Rxy(1, math.pi / 2, 0.4),
        ]
    )

    schedule = _get_schedule(quantum_device, circuit, ahead_elements={"q12"})

    q12_rz, q12_rxy, q13_rz, q13_rxy = [
        operation.data["gate_info"] for operation in _get_gate_operations(schedule)
    ]
    assert q12_rz["theta"] % 360 == pytest.approx(-math.degrees(0.3) % 360)
    assert q12_rxy["phi"] % 360 == pytest.approx(math.degrees(0.4))
    assert q12_rxy["theta"] == pytest.approx(90.0)
    assert q13_rz["theta"] % 360 == pytest.approx(math.degrees(0.3))
    assert q13_rxy["phi"] % 360 == pytest.approx(math.degrees(0.4))


def test_a_cal_blocks_shifts_are_negated_where_they_move_the_carrier_ahead(
    calibrated_device,
):
    block = gates.PulseBlock(
        operations=(
            gates.ShiftPhase(frame=_DRIVE, phase=0.5),
            gates.SetPhase(frame=_DRIVE, phase=0.25),
            gates.ShiftPhase(frame=_READOUT, phase=0.5),
        )
    )
    circuit = _get_circuit([block])

    schedule = _get_schedule(calibrated_device, circuit, ahead_elements={"q12"})

    got = [
        (info["clock"], info["phase_shift"])
        for operation in _get_all_operations(schedule)
        for info in _get_pulse_infos(operation)
        if "phase_shift" in info
    ]
    assert got == [
        ("q12.01", pytest.approx(-math.degrees(0.5))),
        ("q12.01", pytest.approx(-math.degrees(0.25))),
        ("q12.ro", pytest.approx(math.degrees(0.5))),
    ]


@pytest.mark.parametrize("is_q13_ahead", [False, True])
@pytest.mark.parametrize(
    "statement",
    ["x $1;", "sx $1;", "rz(0.3) $1;", "cz $0, $1;", "cz $1, $0;", "cz $0, $2;"],
)
def test_a_published_defcal_plays_what_its_gate_plays(
    calibrated_device, calibrated_backend_config, statement, is_q13_ahead
):
    """Also where a shift moves the carrier ahead, whose gates' and cal blocks' shifts are
    negated, though not the CZ's calibrated phase corrections"""
    from libs.quantum_executor.quantify.defcals import get_pulse_calibration
    from libs.quantum_executor.quantify.device import get_ahead_elements

    hardware_config = None
    if is_q13_ahead:
        hardware_config = _get_hardware_config(lo_frequencies={"q13": 5.0e9})
    ahead_elements = get_ahead_elements(calibrated_device, hardware_config, {})
    _, defcals = get_pulse_calibration(calibrated_backend_config, hardware_config)
    programs = "\n".join(defcal.program for defcal in defcals)

    by_gate = _get_played(calibrated_device, _translate(statement), ahead_elements)
    by_defcal = _get_played(
        calibrated_device,
        _translate(f'defcalgrammar "openpulse";\n{programs}\n{statement}'),
        ahead_elements,
    )

    assert by_gate
    assert [event[:2] for event in by_defcal] == [event[:2] for event in by_gate]
    for (*_, defcal_values), (*_, gate_values) in zip(by_defcal, by_gate):
        np.testing.assert_allclose(defcal_values, gate_values, rtol=0, atol=1e-12)


def test_a_published_defcal_replaces_its_gate(calibrated_backend_config):
    from libs.quantum_executor.quantify.defcals import get_pulse_calibration

    _, defcals = get_pulse_calibration(calibrated_backend_config)
    programs = "\n".join(defcal.program for defcal in defcals)

    circuit = _translate(f'defcalgrammar "openpulse";\n{programs}\nx $1;\ncz $0, $1;')

    assert all(isinstance(gate, gates.PulseBlock) for gate in circuit.gates)


def _get_circuit(native_gates: List[gates.Gate]) -> gates.NativeCircuit:
    """Gets a circuit of the gates on the three qubits of the test device"""
    return gates.NativeCircuit(
        name="test", num_qubits=3, num_clbits=2, gates=tuple(native_gates)
    )


def _get_kwargs(quantum_device) -> Dict[str, Any]:
    """Gets the device's arguments of get_circuit_schedule"""
    from libs.quantum_executor.quantify.device import get_edge_names

    return {
        "element_names": _ELEMENTS,
        "edge_names": get_edge_names(quantum_device),
        "calibrated_elements": list(quantum_device.elements),
    }


def _get_measure_duration(quantum_device, element: str) -> float:
    """Gets the seconds a measurement of the device's transmon takes: its pulse, or its
    acquisition after the delay, whichever ends later"""
    measure = quantum_device.get_element(element).measure
    return max(measure.pulse_duration, measure.acq_delay + measure.integration_time)


def _get_cz_duration(quantum_device) -> float:
    """Gets the seconds the device's CZ of q12 and q13 takes, as quantify compiles it"""
    from qblox_scheduler.backends.graph_compilation import SerialCompiler
    from qblox_scheduler.operations.gate_library import CZ
    from qblox_scheduler.schedules import TimeableSchedule

    schedule = TimeableSchedule("cz")
    schedule.add(CZ(qC="q12", qT="q13"))
    compiled = SerialCompiler("test").compile(
        schedule, config=quantum_device.generate_compilation_config()
    )
    return _get_shot(compiled).duration


def _get_start_times(quantum_device, circuit: gates.NativeCircuit) -> List[float]:
    """Gets when each operation of the circuit's compiled schedule starts, in the order
    they were added, from the end of the idle each shot starts with"""
    from qblox_scheduler.backends.graph_compilation import SerialCompiler

    from libs.quantum_executor.quantify.circuits import get_circuit_schedule

    schedule = get_circuit_schedule(
        circuit, _NATIVE_CONFIG, **_get_kwargs(quantum_device)
    )
    compiled = SerialCompiler("test").compile(
        schedule, config=get_compilation_config(quantum_device)
    )
    from libs.quantum_executor.quantify.circuits import RELAXATION_DURATION

    shot = _get_shot(compiled)
    _, *times = [
        shot.schedulables[label]["abs_time"] for label in schedule.schedulables
    ]
    return [time - RELAXATION_DURATION for time in times]


def _get_gate_operations(schedule) -> List[Any]:
    """Gets the schedule's operations but the idle each shot starts with"""
    from qblox_scheduler.operations.pulse_library import IdlePulse

    return [
        operation
        for operation in schedule.operations.values()
        if not isinstance(operation, IdlePulse)
    ]


def _get_schedule(
    quantum_device,
    circuit: gates.NativeCircuit,
    ahead_elements: Collection[str] = (),
) -> Any:
    """Gets the circuit's schedule, its pulse-level blocks on the device's frames, the
    phase shifts negated on the transmons whose carrier they move ahead"""
    from libs.quantum_executor.quantify.circuits import (
        DeviceFrames,
        get_circuit_schedule,
    )
    from libs.quantum_executor.quantify.device import get_frame_frequencies

    frames = DeviceFrames(dt=_NS, frequencies=get_frame_frequencies(quantum_device))
    return get_circuit_schedule(
        circuit,
        _NATIVE_CONFIG,
        **_get_kwargs(quantum_device),
        frames=frames,
        ahead_elements=ahead_elements,
    )


def _get_pulse_times(quantum_device, circuit: gates.NativeCircuit) -> Dict[Any, float]:
    """Gets when each operation of the circuit's compiled schedule starts, in seconds, by
    its kind, as the timing table writes it, and its port, or its clock where it has no
    port"""
    from qblox_scheduler.backends.graph_compilation import SerialCompiler

    compiled = SerialCompiler("test").compile(
        _get_schedule(quantum_device, circuit),
        config=get_compilation_config(quantum_device),
    )
    return {
        (str(row.operation).split("(")[0], row.port or row.clock): row.abs_time
        for _, row in compiled.timing_table.data.iterrows()
    }


def _translate(statements: str) -> gates.NativeCircuit:
    """Translates the statements, on the physical qubits of the test device, into native
    gates"""
    qasm = get_qasm(statements, num_clbits=0)
    return to_native_circuit(QasmCircuit(name="test", qasm=qasm, num_clbits=0), dt=_NS)


def _get_played(
    quantum_device,
    circuit: gates.NativeCircuit,
    ahead_elements: Collection[str] = (),
) -> List[Any]:
    """Gets what the circuit's compiled schedule plays, in time order: each waveform's
    samples and each phase shift, with the nanosecond it starts at and its port, or its
    clock where it has none"""
    from qblox_scheduler.backends.graph_compilation import SerialCompiler
    from qblox_scheduler.helpers.waveforms import get_waveform

    compiled = SerialCompiler("test").compile(
        _get_schedule(quantum_device, circuit, ahead_elements),
        config=get_compilation_config(quantum_device),
    )
    played = []
    for start, pulse in _get_timed_pulses(_get_shot(compiled), 0.0):
        if pulse.get("wf_func") is not None and pulse.get("port"):
            samples = get_waveform(pulse, sampling_rate=1 / _NS)
            played.append((round(start / _NS), pulse["port"], samples))
        elif "phase_shift" in pulse:
            played.append((round(start / _NS), pulse["clock"], [pulse["phase_shift"]]))
    return sorted(played, key=lambda event: event[:2])


def _get_hardware_config(lo_frequencies: Optional[Dict[str, float]] = None) -> Any:
    """Gets the dummy clusters' hardware config, the transmons' drive LOs at the given
    frequencies, in hertz, by their names"""
    from qblox_scheduler.backends.qblox_backend import (
        QbloxHardwareCompilationConfig,
    )

    with open(TEST_QUANTIFY_CONFIG_FILE) as file:
        config = json.load(file)
    modulations = config["hardware_options"]["modulation_frequencies"]
    for element, frequency in (lo_frequencies or {}).items():
        modulations[f"{element}:mw-{element}.01"]["lo_freq"] = frequency
    return QbloxHardwareCompilationConfig.model_validate(config)


def _get_timed_pulses(schedule, offset: float) -> List[Any]:
    """Gets each pulse of the compiled schedule, those within it too, with its start in
    seconds"""
    timed_pulses = []
    for schedulable in schedule.schedulables.values():
        start = offset + schedulable["abs_time"]
        operation = schedule.operations[schedulable["operation_id"]]
        if hasattr(operation, "schedulables"):
            timed_pulses.extend(_get_timed_pulses(operation, start))
            continue
        for pulse in _get_pulse_infos(operation):
            timed_pulses.append((start + pulse.get("t0", 0.0), pulse))
    return timed_pulses


def _get_all_operations(schedule) -> List[Any]:
    """Gets the schedule's operations, those of the schedules within it too"""
    operations = []
    for operation in schedule.operations.values():
        if hasattr(operation, "operations"):
            operations.extend(_get_all_operations(operation))
        else:
            operations.append(operation)
    return operations


def _get_pulse_infos(operation) -> List[Dict[str, Any]]:
    """Gets the operation's pulse infos, which qblox-scheduler keeps as one or a list"""
    infos = operation.data.get("pulse_info") or []
    return [infos] if isinstance(infos, dict) else list(infos)


def _get_shot(compiled) -> Any:
    """Gets the compiled schedule of one shot: qblox-scheduler compiles the repetitions
    to a loop whose body resets the clocks' phases, idles and then plays it"""
    from qblox_scheduler.operations.control_flow_library import LoopOperation
    from qblox_scheduler.schedules.schedule import TimeableScheduleBase

    (loop,) = compiled.operations.values()
    assert isinstance(loop, LoopOperation)
    (shot,) = [
        operation
        for operation in loop.body.operations.values()
        if isinstance(operation, TimeableScheduleBase)
    ]
    return shot
