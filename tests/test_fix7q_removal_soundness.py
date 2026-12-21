"""Permanent regressions for Python removal execution-order soundness."""

from __future__ import annotations

import inspect
import itertools
import shutil
from pathlib import Path

import pytest

from blastradius.repo_contract_checks import run_repo_contract_checks
from blastradius.snapshot_service import ensure_graph_state
from blastradius.contract_checks import _binds_cleanly, _extract_py_sigs
from blastradius.contract_removal import assess_removed_python_dependencies
from blastradius.indexer import parse_python_source
from tests.test_fix7b_differential import _init_repo


BASE = "def tool(x):\n    return x\n"


def _write_repo(repo: Path, source: str) -> None:
    _init_repo(repo, {"p.py": BASE, "u.py": "from p import tool\ntool(1)\n"})
    ensure_graph_state(repo, persist_cache=True)
    (repo / "p.py").unlink()
    (repo / "u.py").write_text(source, encoding="utf-8")


def _check_warm_cold(repo: Path) -> tuple[dict[str, object], dict[str, object]]:
    warm = run_repo_contract_checks(repo)
    cold_repo = repo.parent / f"{repo.name}-cold"
    shutil.copytree(repo, cold_repo, ignore=shutil.ignore_patterns(".blastradius"))
    cold = run_repo_contract_checks(cold_repo, persist_cache=False)
    return warm, cold


@pytest.mark.parametrize(
    "source",
    [
        """def run():
    return tool(1)

def outer(cb):
    return inner(cb)

def inner(fn):
    return fn()

outer(run)

def tool(x):
    return x
""",
        """def run():
    return tool(1)

def inner(fn):
    return fn()

def outer(cb):
    return inner(cb)

outer(run)

def tool(x):
    return x
""",
    ],
    ids=["forward-helper-declaration", "reverse-helper-declaration"],
)
def test_transitive_callback_forwarding_is_indeterminate(tmp_path: Path, source: str) -> None:
    _write_repo(tmp_path, source)
    warm, cold = _check_warm_cold(tmp_path)
    for result in (warm, cold):
        assert result["overall_status"] == "indeterminate"
        assert result["unknown_scope_count"] >= 1
        assert result["findings"]
    assert warm["overall_status"] == cold["overall_status"]


@pytest.mark.parametrize(
    ("invocation", "status"),
    [
        ("f()", "indeterminate"),
        ("f(run)", "indeterminate"),
        ("f(safe)", "compatible"),
        ("f(cb=safe)", "compatible"),
    ],
)
def test_explicit_callback_overrides_unsafe_default(
    tmp_path: Path, invocation: str, status: str
) -> None:
    source = f"""def run():
    return tool(1)

def safe():
    return 1

def f(cb=run):
    return cb()

{invocation}

def tool(x):
    return x
"""
    _write_repo(tmp_path, source)
    warm, cold = _check_warm_cold(tmp_path)
    assert warm["overall_status"] == cold["overall_status"] == status
    if status == "compatible":
        assert warm["findings"] == cold["findings"] == []


def test_callback_default_expression_executes_at_definition(tmp_path: Path) -> None:
    source = """def run():
    return tool(1)

def f(cb=run()):
    return 1

def tool(x):
    return x
"""
    _write_repo(tmp_path, source)
    result = _check_warm_cold(tmp_path)[0]
    assert result["overall_status"] == "indeterminate"


@pytest.mark.parametrize(
    "source",
    [
        """def run():
    return tool(1)

def third(cb):
    return cb()

def second(callback):
    return third(callback)

def first(callback):
    return second(callback=callback)

first(run)
""",
        """def run():
    return tool(1)

def forward(named):
    return named()

def outer(renamed):
    return forward(named=renamed)

outer(run)
""",
        """def run():
    return tool(1)

def forward(cb):
    saved = cb
    return saved()

forward(run)
""",
    ],
    ids=["three-hop-keyword", "renamed-keyword", "assignment-alias"],
)
def test_callback_forwarding_variants_are_not_safe(tmp_path: Path, source: str) -> None:
    _write_repo(tmp_path, source)
    warm, cold = _check_warm_cold(tmp_path)
    assert warm["overall_status"] == cold["overall_status"] == "indeterminate"
    assert warm["unknown_scope_count"] >= 1


@pytest.mark.parametrize(
    "source",
    [
        """class C:
    def __init__(self):
        tool(1)

C()

def tool(x):
    return x
""",
        """class C:
    def __new__(cls):
        return tool(1)

C()

def tool(x):
    return x
""",
        """class C:
    def __init__(self):
        tool(1)

Alias = C
Alias()

def tool(x):
    return x
""",
        """class C:
    def __init__(self):
        tool(1)

def make():
    return C()

make()

def tool(x):
    return x
""",
    ],
    ids=["init", "new", "class-alias", "helper"],
)
def test_constructor_execution_order_is_indeterminate(tmp_path: Path, source: str) -> None:
    _write_repo(tmp_path, source)
    warm, cold = _check_warm_cold(tmp_path)
    for result in (warm, cold):
        assert result["overall_status"] == "indeterminate"
        assert result["unknown_scope_count"] >= 1
        assert result["findings"]
    assert warm["findings"] == cold["findings"]


@pytest.mark.parametrize(
    "source",
    [
        """class C:
    def __init__(self):
        return None

def tool(x):
    return x

C()
""",
        """def run():
    return tool(1)

class C:
    def __init__(self, cb=run):
        cb(1)

def safe(x):
    return x

C(cb=safe)

def tool(x):
    return x
""",
    ],
    ids=["safe-constructor", "safe-explicit-callback"],
)
def test_safe_constructor_execution_remains_compatible(tmp_path: Path, source: str) -> None:
    _write_repo(tmp_path, source)
    warm, cold = _check_warm_cold(tmp_path)
    assert warm["overall_status"] == cold["overall_status"] == "compatible"
    assert warm["findings"] == cold["findings"] == []


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (
            "def tool(x):\n    return x\n\n"
            "class C:\n    def __init__(self):\n        tool(1)\n\nC()\n",
            "compatible",
        ),
        ("class C:\n    pass\n\nAlias = C\n", "compatible"),
        (
            "def run():\n    return tool(1)\n\n"
            "class C:\n    def __init__(self, cb=run):\n        cb()\n\nC()\n\n"
            "def tool(x):\n    return x\n",
            "indeterminate",
        ),
    ],
    ids=["constructor-after-definition", "class-alias-without-call", "unsafe-default"],
)
def test_constructor_controls_preserve_execution_order(
    tmp_path: Path, source: str, expected: str
) -> None:
    _write_repo(tmp_path, source)
    warm, cold = _check_warm_cold(tmp_path)
    assert warm["overall_status"] == cold["overall_status"] == expected
    assert warm["findings"] == cold["findings"]


@pytest.mark.parametrize(
    ("name", "body", "invocation", "expected"),
    [
        (
            "init-explicit",
            "class C:\n    def __init__(self, cb):\n        cb()\n",
            "C(run)",
            "indeterminate",
        ),
        (
            "init-keyword-explicit",
            "class C:\n    def __init__(self, cb):\n        cb()\n",
            "C(cb=run)",
            "indeterminate",
        ),
        (
            "init-default-override",
            "class C:\n    def __init__(self, cb=safe):\n        cb()\n",
            "C(run)",
            "indeterminate",
        ),
        (
            "init-safe-override",
            "class C:\n    def __init__(self, cb=run):\n        cb()\n",
            "C(safe)",
            "compatible",
        ),
        (
            "init-keyword-safe",
            "class C:\n    def __init__(self, cb=run):\n        cb()\n",
            "C(cb=safe)",
            "compatible",
        ),
        (
            "init-omitted-unsafe",
            "class C:\n    def __init__(self, cb=run):\n        cb()\n",
            "C()",
            "indeterminate",
        ),
        (
            "init-multiple-parameters",
            "class C:\n    def __init__(self, first, cb, other=safe):\n        cb()\n",
            "C(0, run)",
            "indeterminate",
        ),
        (
            "nested-init",
            "class C:\n    def __init__(self, cb):\n        cb()\n\n"
            "def make():\n    return C(run)\n",
            "make()",
            "indeterminate",
        ),
        (
            "new-explicit",
            "class C:\n    def __new__(receiver, cb):\n        cb()\n"
            "        return super().__new__(receiver)\n",
            "C(run)",
            "indeterminate",
        ),
        (
            "new-safe-override",
            "class C:\n    def __new__(receiver, cb=run):\n        cb()\n"
            "        return super().__new__(receiver)\n",
            "C(safe)",
            "compatible",
        ),
        (
            "new-and-init-aligned",
            "class C:\n    def __new__(receiver, cb=run):\n"
            "        return super().__new__(receiver)\n\n"
            "    def __init__(receiver, cb=run):\n        cb()\n",
            "C(safe)",
            "compatible",
        ),
    ],
)
def test_constructor_callback_receiver_offset(
    tmp_path: Path, name: str, body: str, invocation: str, expected: str
) -> None:
    source = (
        "def run():\n    return tool(1)\n\n"
        "def safe():\n    return 1\n\n"
        f"{body}\n{invocation}\n\n"
        "def tool(x):\n    return x\n"
    )
    _write_repo(tmp_path / name, source)
    warm, cold = _check_warm_cold(tmp_path / name)
    assert warm == cold
    assert warm["overall_status"] == expected
    if expected == "compatible":
        assert warm["findings"] == []
    else:
        assert warm["findings"]


@pytest.mark.parametrize(
    "source",
    [
        "class C:\n    def __init__(self, x=tool(1)):\n        pass\n",
        "def dec(f): return f\n@dec(tool(1))\ndef g(): pass\n",
        "sorted([1], key=lambda x: tool(x))\n",
        "list(map(lambda x: tool(x), [1]))\n",
        "with ctx() as tool:\n    pass\ntool(1)\n",
        "def f():\n    tool(1)\n    tool = 2\nf()\n",
        "async def f():\n    await tool(1)\nasyncio.run(f())\n",
        "def tool(x=missing_ref):\n    pass\ntool()\n",
        "def run(): return tool(1)\nrun()\n",
        "def f():\n    tool(1)\n    def tool(x): pass\nf()\n",
        "a = tool\ndel a\na()\n",
        "def f(): return tool(1)\nf()\n",
        "try: pass\nexcept ValueError as tool: pass\ntool(1)\n",
        "match 1:\n    case tool: pass\ntool(1)\n",
        "from contextlib import nullcontext\nwith nullcontext(1) as tool: pass\ntool(1)\n",
        "tool(1)\ndel tool\n",
        "def f(x=tool(1)): pass\n",
        "@tool(1)\ndef f(): pass\n",
        "class C:\n    value = tool(1)\n",
        "def f(): return lambda: tool(1)\nf()\n",
    ],
)
def test_original_nameerror_fixtures_never_classify_safe(tmp_path: Path, source: str) -> None:
    _write_repo(tmp_path, source)
    result = _check_warm_cold(tmp_path)[0]
    assert result["overall_status"] != "compatible"


def test_original_fixed_signature_binding_matrix() -> None:
    signatures = (
        "a",
        "a,b=0",
        "a,/,b=0",
        "a,*,b",
        "a,/,b,*,c=1",
        "*,a,b=1",
        "a,b=1,/,*,c",
        "a=1,/,b=2,*,c=3",
        "",
        "a,b,/,c=4,*,d",
    )
    counts = 0
    for signature in signatures:
        source = f"def f({signature}): pass\n"
        py_sigs, _ = _extract_py_sigs(source)
        sig = py_sigs["f"]
        namespace: dict[str, object] = {}
        exec(source, namespace)
        runtime_sig = inspect.signature(namespace["f"])
        for positional_count in range(5):
            for keyword_count in range(6):
                for names in itertools.combinations(("a", "b", "c", "d", "x"), keyword_count):
                    try:
                        runtime_sig.bind(*([0] * positional_count), **dict.fromkeys(names))
                    except TypeError:
                        expected = False
                    else:
                        expected = True
                    assert expected == _binds_cleanly(sig, positional_count, names)[0]
                    counts += 1
    assert counts == 1600


def _original_matrix_sources() -> dict[str, str]:
    base = "def run():return tool(1)\ndef safe():return 1\n"
    bindings = {
        "direct": "a=run",
        "copy": "b=run;a=b",
        "swap": "a,b=safe,run\na,b=b,a",
        "walrus": "(a:=run)",
        "cond": "a=run if True else safe",
        "branch": "if True:a=run\nelse:a=safe",
        "boolop": "a=True and run",
        "subscript": "a=[run][0]",
        "tuple": "a,=[run]",
        "star": "a,*_= [run]",
        "get": 'a=dict(x=run).get("x")',
        "closure": "def make():return run\na=make()",
        "partial": "from functools import partial\na=partial(run)",
        "match": "match 1:\n case 1:a=run",
        "annotated": "a:object=run",
        "loop": "for a in [run]:pass",
        "trybody": "try:\n a=run\nexcept ValueError:pass",
        "withctx": "from contextlib import nullcontext\nwith nullcontext(run) as a:pass",
        "classattr": "class C: a=run\na=C.a",
    }
    result: dict[str, str] = {}
    for name, binding in bindings.items():
        for timing, tail in {
            "early": "\na()",
            "late": "\ndef tool(x): return x\na()",
            "replaced": "\na=safe\na()",
            "unused": "",
        }.items():
            definition = "\ndef tool(x): return x\n" if timing != "late" else ""
            result[f"{name}_{timing}"] = base + binding + tail + definition
    result.update(
        {
            "decorator": "def deco(f):return tool(f)\n@deco\ndef f():pass\n"
            "def tool(x): return x\n",
            "classdeco": "def deco(f):return tool(f)\n@deco\nclass C:pass\n"
            "def tool(x): return x\n",
            "default": "def f(x=tool(1)):pass\ndef tool(x): return x\n",
            "deffactory": "def deco():return lambda f:tool(f)\n@deco()\n"
            "def f():pass\ndef tool(x): return x\n",
            "defself": "def f():return tool(1)\nf()\ndef tool(x): return x\n",
            "tryalias": base
            + "try:\n a=run\n raise ValueError\nexcept ValueError:a()\ndef tool(x): return x\n",
            "exceptname": "try:raise ValueError\nexcept ValueError as tool:pass\n"
            "tool(1)\ndef tool(x): return x\n",
            "finallyalias": base + "try:a=run\nfinally:a()\ndef tool(x): return x\n",
            "loopelse": base + "for a in [run]:pass\nelse:a()\ndef tool(x): return x\n",
            "walruscall": base + "(a:=run)()\ndef tool(x): return x\n",
            "ternarycall": base + "(run if True else safe)()\ndef tool(x): return x\n",
            "lambda1": "(lambda:tool(1))()\ndef tool(x): return x\n",
            "lambda2": "(lambda:lambda:tool(1))()()\ndef tool(x): return x\n",
            "nested": "def f():\n def g():return tool(1)\n return g\n"
            "cb=f()\ndef tool(x): return x\n",
            "lateclosure": "def f():return lambda:tool(1)\ncb=f()\ndef tool(x): return x\n",
            "gen": "def g():yield tool(1)\na=g()\ndef tool(x): return x\n",
            "genexpr": "a=(tool(x) for x in [1])\ndef tool(x): return x\n",
            "comp": "a=[tool(x) for x in [1]]\ndef tool(x): return x\n",
            "compshadow": "a=[tool(1) for tool in [lambda x:x]]\ndef tool(x): return x\n",
            "cls_local": "class C:\n def tool(x):return x\n x=tool(1)\ndef tool(x): return x\n",
            "classcall": "class C:\n def f():return tool(1)\nC.f()\ndef tool(x): return x\n",
            "classbody": "class C:\n v=tool(1)\ndef tool(x): return x\n",
            "method": "class C:\n def __init__(self):tool(1)\nC()\ndef tool(x): return x\n",
            "staticmethod": "class C:\n @staticmethod\n def f():return tool(1)\n"
            "C.f()\ndef tool(x): return x\n",
            "classdefault": "class C:\n def f(self,x=tool(1)):pass\ndef tool(x): return x\n",
            "nestedalias": base + "def f():\n a=run\n return a()\nf()\ndef tool(x): return x\n",
            "argalias": base + "def f(cb):return cb()\nf(run)\ndef tool(x): return x\n",
            "defaultalias": base + "def f(cb=run):return cb()\nf()\ndef tool(x): return x\n",
            "listmap": base + "list(map(lambda x:run(),[1]))\ndef tool(x): return x\n",
            "sortkey": "sorted([1],key=lambda x:tool(x))\ndef tool(x): return x\n",
            "chain": "def a():return b()\ndef b():return tool(1)\na()\ndef tool(x): return x\n",
            "localbefore": "def f():\n tool(1)\n def tool(x):pass\nf()\ndef tool(x): return x\n",
            "localafter": "def f():\n def tool(x):pass\n tool(1)\nf()\ndef tool(x): return x\n",
            "classref": "class C:\n x=tool\ndef tool(x): return x\n",
            "aliasref": base + "a=run\ndef tool(x): return x\n",
            "dead": "if False:tool(1)\ndef tool(x): return x\n",
            "short": "False and tool(1)\ndef tool(x): return x\n",
            "annotation": "def f(x:tool):pass\ndef tool(x): return x\n",
            "future": "from __future__ import annotations\ndef f(x:tool):pass\n"
            "def tool(x): return x\n",
            "shadowlambda": "(lambda tool:tool(1))(lambda x:x)\ndef tool(x): return x\n",
            "deflater": "def f():return tool(1)\ndef tool(x): return x\n",
            "direct": "tool(1)\ndef tool(x): return x\n",
            "assign_target": "obj={}\nobj[tool(1)]=1\ndef tool(x): return x\n",
            "helper_target": base + "obj={}\nobj[run()]=1\ndef tool(x): return x\n",
            "recursive": "def a(n):return b(n-1) if n else 0\n"
            "def b(n):return tool(1)\na(1)\ndef tool(x): return x\n",
            "walrusshadow": "\ndef tool(x): return x\n(tool:=1)\ntool(1)\n",
            "exceptdelete": "\ndef tool(x): return x\ntry:raise ValueError\n"
            "except ValueError as tool:pass\ntool(1)\n",
            "matchshadow": "\ndef tool(x): return x\nmatch 1:\n case tool:pass\ntool(1)\n",
            "withshadow": "\ndef tool(x): return x\nfrom contextlib import nullcontext\n"
            "with nullcontext(1) as tool:pass\ntool(1)\n",
            "delname": "\ndef tool(x): return x\ndel tool\ntool(1)\n",
            "badalias": "\ndef tool(x): return x\na=tool\na()\n",
            "missing": "\ndef tool(x): return x\ntool()\n",
            "wrongkw": "\ndef tool(x): return x\ntool(y=2)\n",
            "wrapped": "\ndef tool(x): return x\na=tool\na(1)\n",
            "deletedalias": "\ndef tool(x): return x\na=tool\ndel a\na()\n",
            "lambda_shadow": "\ndef tool(x): return x\n(lambda tool:tool())(lambda:1)\n",
            "comprehension": "\ndef tool(x): return x\n[tool() for tool in [lambda:1]]\n",
        }
    )
    return result


def test_original_133_removal_matrix_is_permanently_analyzed() -> None:
    cases = _original_matrix_sources()
    assert len(cases) == 133
    facts = {
        "p.py": parse_python_source("p.py", "def tool(x): return x\n", ["def tool(x): return x"])
    }
    invalid = {
        "direct_early",
        "copy_early",
        "swap_early",
        "walrus_early",
        "cond_early",
        "branch_early",
        "boolop_early",
        "subscript_early",
        "tuple_early",
        "star_early",
        "get_early",
        "closure_early",
        "partial_early",
        "match_early",
        "annotated_early",
        "loop_early",
        "trybody_early",
        "withctx_early",
        "classattr_early",
        "decorator",
        "classdeco",
        "default",
        "deffactory",
        "defself",
        "tryalias",
        "exceptname",
        "finallyalias",
        "loopelse",
        "walruscall",
        "ternarycall",
        "lambda1",
        "lambda2",
        "comp",
        "classcall",
        "classbody",
        "method",
        "staticmethod",
        "classdefault",
        "nestedalias",
        "argalias",
        "defaultalias",
        "listmap",
        "sortkey",
        "chain",
        "localbefore",
        "classref",
        "direct",
        "assign_target",
        "helper_target",
        "recursive",
        "walrusshadow",
        "exceptdelete",
        "matchshadow",
        "withshadow",
        "delname",
        "badalias",
        "deletedalias",
        "missing",
        "wrongkw",
    }
    annotation = {"annotation"}
    safe = {
        *(f"{prefix}_{timing}" for prefix in (
            "direct", "copy", "swap", "walrus", "cond", "branch", "boolop",
            "subscript", "tuple", "star", "get", "closure", "partial", "match",
            "annotated", "loop", "trybody", "withctx", "classattr",
        ) for timing in ("late", "replaced", "unused")),
        "nested", "lateclosure", "gen", "genexpr", "compshadow", "cls_local",
        "localafter", "aliasref", "dead", "short", "future", "shadowlambda",
        "deflater", "wrapped", "lambda_shadow", "comprehension",
    }
    expected_names = invalid | annotation | safe
    assert expected_names == set(cases)
    classifications = {"invalid": 0, "safe": 0, "annotation": 0}
    for name, source in cases.items():
        findings, scope = assess_removed_python_dependencies(
            {"u.py": source},
            {"u.py": "from p import tool\ntool(1)\n"},
            facts,
            {"u.py": parse_python_source("u.py", source, source.splitlines())},
            {"u.py": {"tool": ("p.py", "tool")}},
            {},
        )
        if name in invalid:
            assert findings, name
            classifications["invalid"] += 1
        elif name in annotation:
            assert findings, name
            classifications["annotation"] += 1
        else:
            assert not findings, (name, scope)
            classifications["safe"] += 1
    assert classifications == {"invalid": 59, "safe": 73, "annotation": 1}
