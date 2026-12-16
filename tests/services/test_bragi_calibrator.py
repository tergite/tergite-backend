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
"""Tests of how the bragi calibrator maps the backend's configs onto bragi-quantum's"""

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict

import pytest
import toml

from libs.device_parameters import BackendConfig, DeviceCalibration
from tests.utils.circuits import get_gate_level_seed
from tests.utils.env import TEST_BACKEND_SETTINGS_FILE, TEST_CALIBRATION_SPI_CONFIG_FILE

pytest.importorskip("bragi_quantum")

from bragi_quantum.experiments.results import (  # noqa: E402
    CalibrationResults,
    DeviceState,
)
from qblox_scheduler.device_under_test.quantum_device import (  # noqa: E402
    QuantumDevice,
)

from libs.quantum_executor.quantify.calibrators import CalibrationFiles  # noqa: E402
from libs.quantum_executor.quantify.calibrators.bragi import (  # noqa: E402
    BRAGI_ELEMENTS,
    FIXED_DURATION_COUPLER_NODES,
    BragiCalibrator,
    get_calibration_graph,
    get_cz_transition,
    get_node_runs,
    read_spi_config,
    set_acquisition_channels,
    set_readout_starts,
    to_device_calibration,
)
from libs.quantum_executor.quantify.device import apply_calibration  # noqa: E402

_DEVICE_CONFIG = {
    "device": {
        "qubit": {
            "all": {"rxy": {"duration": 28e-9}, "measure": {"pulse_amp": 0.08}},
            "q12": {"VNA_f01_frequency": 4.5e9, "measure": {"pulse_amp": 0.03}},
        },
        "resonator": {"q12": {"VNA_frequency": 7.26e9}},
        "coupler": {
            "all": {"cz": {"square_amp": 0.5}},
            "q12_q13": {"control_qubit": "q13", "target_qubit": "q12"},
        },
    }
}


@pytest.fixture
def backend_config(tmp_path) -> BackendConfig:
    """The test backend config, its coupler of q12 and q13 calibrated"""
    seed_file = tmp_path / "seed.toml"
    seed_file.write_text(toml.dumps(get_gate_level_seed()))
    return BackendConfig.from_toml(TEST_BACKEND_SETTINGS_FILE, seed_file=str(seed_file))


@pytest.fixture
def calibrator(tmp_path) -> BragiCalibrator:
    """The bragi calibrator of a device config of rough parameters"""
    device_config = tmp_path / "device_config.toml"
    device_config.write_text(toml.dumps(_DEVICE_CONFIG))
    return BragiCalibrator(
        CalibrationFiles(
            seed_file=tmp_path / "seed.toml",
            device_config=device_config,
            spi_config=Path(TEST_CALIBRATION_SPI_CONFIG_FILE),
            node_config=tmp_path / "node_config.toml",
        )
    )


def test_a_recalibration_runs_the_qubit_nodes_then_each_couplers():
    runs = get_node_runs(
        ["q12", "q13"], ["q12_q13", "q13_q14"], fixed_duration_couplers=("q13_q14",)
    )

    names = [(str(run.node), run.qubits, run.couplers) for run in runs]
    assert names[0] == ("resonator_spectroscopy", None, None)
    assert ("ramsey_fringes_12", ["q12"], None) in names
    assert ("ramsey_fringes_12", ["q13"], None) in names
    assert names[-9:] == [
        ("cz_parametrization", None, ["q12_q13"]),
        ("cz_phases_local", None, ["q12_q13"]),
        ("cz_phases_local_swap", None, ["q12_q13"]),
        ("tqg_randomized_benchmarking", None, ["q12_q13"]),
        ("cz_chevron", None, ["q13_q14"]),
        ("cz_parametrization", None, ["q13_q14"]),
        ("cz_phases_local", None, ["q13_q14"]),
        ("cz_phases_local_swap", None, ["q13_q14"]),
        ("tqg_randomized_benchmarking", None, ["q13_q14"]),
    ]


def test_an_elements_rough_parameters_are_its_kinds_then_its_own_in_bragis_names(
    calibrator,
):
    assert calibrator.get_rough_parameters("q12", is_coupler=False) == {
        "rxy.duration": 28e-9,
        "measure.pulse_amp": 0.03,
        "clock_freqs.f01": 4.5e9,
        "clock_freqs.readout": 7.26e9,
    }
    assert calibrator.get_rough_parameters("q13", is_coupler=False) == {
        "rxy.duration": 28e-9,
        "measure.pulse_amp": 0.08,
    }
    assert calibrator.get_rough_parameters("q12_q13", is_coupler=True) == {
        "cz.square_amp": 0.5,
        "control_qubit": "q13",
        "target_qubit": "q12",
        "cz.transition": "02",
    }


@pytest.mark.parametrize(
    "parameters, expected",
    [
        ({}, "20"),
        ({"control_qubit": "q12", "cz_phase_path": "via_20"}, "20"),
        ({"control_qubit": "q12", "cz_phase_path": "via_02"}, "02"),
        ({"control_qubit": "q13", "cz_phase_path": "via_20"}, "02"),
        ({"control_qubit": "q13", "cz_phase_path": "via_02"}, "20"),
    ],
)
def test_bragis_transition_names_the_qubit_the_device_config_takes_to_2(
    parameters, expected
):
    assert get_cz_transition("q12_q13", parameters) == expected


def test_bragis_coupler_nodes_run_each_couplers_transition(calibrator, backend_config):
    device = QuantumDevice("test_bragi_transitions")
    apply_calibration(
        device, backend_config, BRAGI_ELEMENTS, calibrator.get_rough_parameters
    )

    graph = get_calibration_graph(device)

    for node in FIXED_DURATION_COUPLER_NODES:
        parameters = graph.nodes[node].create().parameters
        assert parameters.for_coupler("q12_q13").cz_transition == "02"


def test_each_transmon_reads_out_on_an_acquisition_channel_of_its_own(backend_config):
    device = QuantumDevice("test_bragi_acquisition_channels")
    apply_calibration(device, backend_config, BRAGI_ELEMENTS)

    set_acquisition_channels(device)

    for channel, transmon in enumerate(device.elements.values()):
        readouts = (
            transmon.measure,
            transmon.measure_1,
            transmon.measure_2state_opt,
            transmon.measure_3state_opt,
        )
        assert {readout.acq_channel for readout in readouts} == {channel}


def test_rough_parameters_reach_the_device_where_its_calibration_has_none(
    calibrator, backend_config
):
    device = QuantumDevice("test_bragi_rough_parameters")
    apply_calibration(
        device, backend_config, BRAGI_ELEMENTS, calibrator.get_rough_parameters
    )

    q12, q13 = device.elements["q12"], device.elements["q13"]
    calibrated = DeviceCalibration.from_config(backend_config)
    assert q12.clock_freqs.f01 == calibrated.qubits[0].frequency.value
    assert q12.rxy.duration == pytest.approx(
        calibrated.qubits[0].pi_pulse_duration.value
    )
    assert q13.measure.pulse_amp == calibrated.resonators[1].pulse_amplitude.value


def test_the_spi_config_gives_bragi_each_couplers_dac_alone(tmp_path):
    spi_config = read_spi_config(Path(TEST_CALIBRATION_SPI_CONFIG_FILE))

    assert spi_config.model_dump() == {
        "q12_q13": {"spi_module_number": 1, "dac_name": "dac1"},
        "q12_q14": {"spi_module_number": 1, "dac_name": "dac2"},
    }
    assert read_spi_config(tmp_path / "missing.toml") is None


@pytest.mark.parametrize("transition", ["20", "02"])
def test_bragis_device_state_gives_back_the_calibration_it_was_set_from(
    backend_config, transition
):
    device = QuantumDevice(f"test_bragi_round_trip_{transition}")
    apply_calibration(
        device,
        backend_config,
        BRAGI_ELEMENTS,
        lambda _, is_coupler: {"cz.transition": transition} if is_coupler else {},
    )
    set_readout_starts(device, backend_config)
    expected = DeviceCalibration.from_config(backend_config)
    roles = {
        coupler.full_name: (coupler.control_qubit, coupler.target_qubit)
        for coupler in expected.couplers
    }

    got = to_device_calibration(
        CalibrationResults(device=DeviceState.from_device(device)),
        backend_config,
        coupler_roles=roles,
    )

    got_values = _get_values(got)
    for key, value in _get_values(expected).items():
        # the device puts its times on the 4 ns grid
        assert got_values[key] == pytest.approx(value, abs=4e-9), key


def test_bragis_phase_corrections_are_negated_where_a_shift_moves_the_carrier_behind(
    backend_config,
):
    device = QuantumDevice("test_bragi_behind")
    apply_calibration(device, backend_config, BRAGI_ELEMENTS)
    results = CalibrationResults(device=DeviceState.from_device(device))

    ahead, behind = (
        to_device_calibration(results, backend_config, behind_elements=elements)
        for elements in ((), ("q13",))
    )

    for before, after in zip(ahead.couplers, behind.couplers):
        for role in ("control", "target"):
            sign = -1 if getattr(before, f"{role}_qubit") == "q13" else 1
            phase = getattr(before, f"{role}_rz_lambda").value
            assert getattr(after, f"{role}_rz_lambda").value == sign * phase


def test_bragi_refuses_to_recalibrate_qubits_whose_carrier_a_shift_moves_behind(
    calibrator, backend_config
):
    """As its Ramsey would move their frequency away from the qubit"""
    device = QuantumDevice("test_bragi_refuses")
    apply_calibration(device, backend_config, BRAGI_ELEMENTS)
    directions = dict.fromkeys(backend_config.device_config.qubit_ids, "ahead")
    backend_config.device_config.phase_directions = {**directions, "q13": "behind"}
    hardware = SimpleNamespace(
        quantum_device=device,
        hardware_config=None,
        backend_config=backend_config,
        chip=None,
    )

    with pytest.raises(RuntimeError, match=r"those of \['q13'\] behind"):
        calibrator.recalibrate(hardware)


def _get_values(calibration: DeviceCalibration) -> Dict[str, Any]:
    """Gets the values of the calibration the device compiles gates with, by element
    and field"""
    fields = {
        "qubits": (
            "frequency",
            "pi_pulse_amplitude",
            "pi_pulse_duration",
            "pi_pulse_motzoi",
        ),
        "resonators": (
            "frequency",
            "pulse_amplitude",
            "pulse_duration",
            "acq_delay",
            "acq_integration_time",
        ),
        "couplers": (
            "frequency",
            "cz_pulse_amplitude",
            "cz_pulse_duration_before",
            "control_rz_lambda",
            "target_rz_lambda",
        ),
    }
    values = {}
    for kind, names in fields.items():
        for element in getattr(calibration, kind) or []:
            for name in names:
                value = getattr(element, name)
                if value is not None:
                    values[f"{kind}.{element.id}.{name}"] = value.value
    for coupler in calibration.couplers or []:
        # the CZ plays its rise and constant part as one square pulse
        values[f"couplers.{coupler.id}.cz_pulse_duration"] = sum(
            part.value
            for part in (
                coupler.cz_pulse_duration_rise,
                coupler.cz_pulse_duration_constant,
            )
            if part is not None
        )
    return values
