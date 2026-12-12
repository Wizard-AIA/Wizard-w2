"""The guard must not let an allowed package hand over an FFI.

Regression: ``ctypes`` was banned by name, but ``from numpy import ctypeslib``
passed (its root, ``numpy``, is allowed) and ``ctypeslib.ctypes`` is the real
ctypes module. From there generated code can issue raw syscalls -- which is how
it would reach io_uring and step around the sandbox's network filter.
"""

from __future__ import annotations

import pytest

from src.core.security.code_guard import CodeGuard


@pytest.mark.parametrize(
    "code",
    [
        "from numpy import ctypeslib\nlib = ctypeslib.ctypes.CDLL(None)",
        "import numpy as np\nlib = np.ctypeslib.load_library('libc.so.6', '/lib')",
        "import numpy.ctypeslib",
        "import numpy.ctypeslib as npc",
        "from numpy.ctypeslib import ctypes",
        "import _ctypes",
        "from _ctypes import dlopen",
        "import cffi",
        "from cffi import FFI",
        "import numpy as np\nptr = np.zeros(3).ctypes.data",
    ],
)
def test_ffi_through_an_allowed_package_is_refused(code: str) -> None:
    verdict = CodeGuard.scan(code)

    assert not verdict.ok, code


@pytest.mark.parametrize(
    "code",
    [
        "import numpy as np\nprint(np.mean([1, 2, 3]))",
        "from numpy import linalg\nprint(linalg.norm([3, 4]))",
        "import scipy.signal as ss\nprint(ss.detrend([1, 2, 3]))",
        "import pandas as pd\ndf = pd.DataFrame({'ctypes_count': [1]})\nprint(df['ctypes_count'].sum())",
    ],
)
def test_ordinary_analysis_code_still_passes(code: str) -> None:
    verdict = CodeGuard.scan(code)

    assert verdict.ok, verdict.reason
