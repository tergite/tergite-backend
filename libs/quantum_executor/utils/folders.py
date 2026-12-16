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
"""The folders of experiments in a data directory, laid out as quantify-core laid them
out: {datadir}/{YYYYmmDD}/{tuid}-{name}"""

import os
from pathlib import Path


def create_exp_folder(
    tuid: str, *, datadir: Path | os.PathLike[str], name: str | None = None
) -> str:
    """Creates the folder of the experiment, if it does not exist yet

    Args:
        tuid: the experiment's TUID
        datadir: the data directory
        name: the name the folder's ends in, after the TUID; none for none

    Returns:
        the path of the folder
    """
    folder = Path(datadir) / tuid[:8] / (f"{tuid}-{name}" if name else tuid)
    folder.mkdir(parents=True, exist_ok=True)
    return str(folder)


def locate_experiment_container(tuid: str, *, datadir: Path | os.PathLike[str]) -> str:
    """Gets the folder of the experiment, whatever its name

    Args:
        tuid: the experiment's TUID
        datadir: the data directory

    Returns:
        the path of the folder

    Raises:
        FileNotFoundError: no folder of the TUID's day, or none of the TUID in it
    """
    day_folder = Path(datadir) / tuid[:8]
    for name in os.listdir(day_folder):
        if tuid in name:
            return str(day_folder / name)
    raise FileNotFoundError(f"File with tuid: {tuid} was not found.")
