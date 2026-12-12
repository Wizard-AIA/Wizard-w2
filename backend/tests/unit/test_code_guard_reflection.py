"""Literal reflection must not reach what the guard refuses by attribute.

Regression: after ``np.ctypeslib`` was refused as an attribute,
``getattr(np, 'ctypeslib')`` still passed, because the literal-name check for
reflection calls did not include the FFI names. ``operator.attrgetter`` and
``operator.methodcaller`` were not checked at all, so a dotted string such as
``attrgetter('__class__.__bases__')`` walked to interpreter internals that
``getattr`` already refuses. And because these checks key on the callee's
name, a renamed helper (``from operator import attrgetter as ag``,
``g = getattr``) skipped them entirely.
"""

from __future__ import annotations

import pytest

from src.core.security.code_guard import CodeGuard


@pytest.mark.parametrize(
    "code",
    [
        # getattr family with FFI names
        "import numpy as np\nffi = getattr(getattr(np, 'ctypeslib'), 'ctypes')",
        "import numpy as np\nptr = getattr(np.zeros(3), 'ctypes')",
        "import numpy as np\nhasattr(np, 'ctypeslib')",
        "import numpy as np\ngetattr(np, '_ctypes', None)",
        # operator.attrgetter / methodcaller
        "import operator\nimport numpy as np\nffi = operator.attrgetter('ctypeslib.ctypes')(np)",
        "from operator import attrgetter\nimport numpy as np\nattrgetter('ctypeslib')(np)",
        "import operator\ncls = operator.attrgetter('__class__')(1)",
        "import operator\nsubs = operator.attrgetter('__class__.__base__')(1)",
        "import operator\nf = operator.attrgetter('shape', '__globals__')",
        "import operator\nr = operator.methodcaller('__reduce_ex__', 2)(1)",
        "import operator\nr = operator.methodcaller('eval')",
        "import operator\nname = 'ctypes'\nf = operator.attrgetter(name)",
        "import operator\nnames = ['ctypes']\nf = operator.attrgetter(*names)",
        "import operator\nf = operator.methodcaller(**{'name': 'x'})",
        # renamed or indirect helpers skip the name-keyed checks above
        "from operator import attrgetter as ag\nb = ag('__self__.__dict__')(print)",
        "from operator import methodcaller as mc\nmc('system', 'id')",
        "import operator\nag = operator.attrgetter\nag('__self__')(print)",
        "import operator\nhelpers = [operator.attrgetter]",
        "g = getattr\ng(print, '__self__')",
        "import functools\nf = functools.partial(getattr, print)\nf('__self__')",
        "pick = lambda: getattr\npick()(print, '__self__')",
    ],
)
def test_literal_reflection_to_restricted_names_is_refused(code: str) -> None:
    verdict = CodeGuard.scan(code)
    assert not verdict.ok, code


@pytest.mark.parametrize(
    "code",
    [
        "import pandas as pd\nrows = getattr(pd.DataFrame(), 'shape')",
        "import operator\ncols = operator.attrgetter('shape', 'columns')",
        "import operator\nf = operator.attrgetter('index.name')",
        "import operator\ntop = operator.methodcaller('head', 5)",
        "import operator\nget = operator.itemgetter('revenue')",
        "import operator\nf = operator.methodcaller('fillna', '__missing__')",
        "import operator as op\ncols = op.attrgetter('columns')",
        "from operator import attrgetter\nrows = attrgetter('shape')",
    ],
)
def test_ordinary_attribute_access_is_allowed(code: str) -> None:
    verdict = CodeGuard.scan(code)
    assert verdict.ok, verdict.reason
