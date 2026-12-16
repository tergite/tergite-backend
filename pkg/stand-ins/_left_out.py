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
"""Makes the names of the packages that the installers leave out."""


def get_stand_in(module: str, name: str) -> type:
    """Gets a class to import, annotate with or subclass, which cannot be instantiated.

    Args:
        module: The module that is left out.
        name: The name that is imported from it.

    Returns:
        The class.

    Raises:
        AttributeError: The name is one that Python looks up by itself.
    """
    if name.startswith("_"):
        raise AttributeError(f"module {module!r} has no attribute {name!r}")
    return type(name, (_LeftOut,), {"__module__": module})


class _LeftOut:
    def __init__(self, *_, **__):
        raise RuntimeError(
            f"{type(self).__module__} is left out of the backend's installers, which "
            f"draw nothing, so {type(self).__name__} cannot be used"
        )
