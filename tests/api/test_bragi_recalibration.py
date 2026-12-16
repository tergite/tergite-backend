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
"""Tests of a device recalibrated by bragi-quantum on its simulated chip, end to end"""

import shutil
from pathlib import Path

import pytest
from qcodes import Instrument

from libs.device_parameters import BackendConfig
from tests.utils.api import create_mss_headers
from tests.utils.env import TEST_SIMQ1_BACKEND_SETTINGS_FILE
from tests.utils.fixtures import get_fixture_path
from tests.utils.recalibrations import get_recalibrations
from tests.utils.workers import set_worker_settings

pytest.importorskip("bragi_quantum.experiments.simulation")

# the whole recalibration takes some 20 seconds
_TIMEOUT = 300


@pytest.fixture(autouse=True)
def recalibrate_with_bragi_at_start(monkeypatch):
    """The simulated device recalibrates with bragi as it starts, from the rough
    parameters of its chip's device config"""
    monkeypatch.setenv("BCC_CALIBRATOR", "bragi")
    monkeypatch.setenv(
        "BCC_CALIBRATION_DEVICE_CONFIG_FILE",
        f"{get_fixture_path('chip_calib_device_config.toml')}",
    )
    monkeypatch.setenv("BCC_SHOULD_RECALIBRATE_AT_START", "true")
    monkeypatch.setenv("BCC_MAX_RECALIBRATION_QUEUE_TIME", f"{_TIMEOUT}")


@pytest.fixture
def sim_1q_seed_file(tmp_path) -> Path:
    """A copy of the rough seed, which the recalibration writes to"""
    seed_file = tmp_path / "sim_1q.rough.seed.toml"
    shutil.copy(get_fixture_path("sim_1q.rough.seed.toml"), seed_file)
    return seed_file


@pytest.mark.timeout(_TIMEOUT)
def test_bragi_recalibrates_the_device_from_its_chip(
    sim_1q_rest_client, sim_1q_worker, sim_1q_seed_file, mock_mss
):
    with sim_1q_rest_client as client:
        before = client.get("/dynamic-properties", headers=create_mss_headers()).json()
        instruments = set(Instrument._all_instruments)

        sim_1q_worker.run(is_burst=True, max_jobs=1)

        after = client.get("/dynamic-properties", headers=create_mss_headers()).json()
        [*_, recalibrated] = [
            event["data"]
            for event in mock_mss.sent_events
            if event["name"] == "recalibrated"
        ]
        chip = BackendConfig.from_toml(
            TEST_SIMQ1_BACKEND_SETTINGS_FILE, seed_file=sim_1q_seed_file
        ).simulator.chip
        truth = chip.qubits["q12"].frequency
        [guessed], [found] = before["qubits"], after["qubits"]
        assert after == recalibrated
        assert abs(found["frequency"]["value"] - truth) < 50e3
        assert abs(guessed["frequency"]["value"] - truth) > 1.5e6
        assert (
            after["discriminators"]["lda"]["q12"]
            != before["discriminators"]["lda"]["q12"]
        )
        assert sim_1q_seed_file.with_suffix(".bragi.json").exists()
        assert set(Instrument._all_instruments) == instruments


@pytest.mark.timeout(_TIMEOUT)
def test_a_time_limit_that_fires_mid_run_stops_bragi_leaving_nothing_open(
    sim_1q_rest_client, sim_1q_worker
):
    with sim_1q_rest_client as client:
        before = client.get("/dynamic-properties", headers=create_mss_headers()).json()
        instruments = set(Instrument._all_instruments)
        set_worker_settings(sim_1q_worker, max_recalibration_queue_time=5)

        sim_1q_worker.run(is_burst=True, max_jobs=1)

        [failed, *_] = get_recalibrations()
        after = client.get("/dynamic-properties", headers=create_mss_headers()).json()
        # the whole run takes some 20 seconds, alone on the machine
        assert (failed.ended_at - failed.started_at).total_seconds() < 15
        assert failed.status == "failed"
        assert "took longer than 5 seconds" in failed.error
        assert after == before
        assert set(Instrument._all_instruments) == instruments
