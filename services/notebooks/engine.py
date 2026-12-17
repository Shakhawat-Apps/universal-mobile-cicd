#!/usr/bin/env python3
"""Phase 8 - Jupyter notebook CI/CD engine.

Discovers, validates, executes and packages notebooks as part of the central
orchestration engine. Notebook execution is *running the repository's code*,
which makes it a fundamentally different risk profile from compiling Flutter,
and the design reflects that.

Isolation
---------
Notebooks never execute in the platform's own interpreter. ``NotebookEnvironment``
creates a dedicated venv per repository, installs that repository's own
requirements into it, and execution happens by invoking *that* venv's Python
through a driver script. Three consequences, all deliberate:

* a repository cannot import or shadow platform modules;
* a repository's dependency pins cannot fight the platform's;
* the platform interpreter needs no notebook libraries at all.

Never-overwrite rule
--------------------
The source ``.ipynb`` is opened read-only and the executed copy is written to a
separate output path. A notebook is often the artefact a human edits by hand;
executing in place would rewrite their file with machine output and destroy
the diff. ``execute()`` refuses to write over its own input.

Fail-closed rule
----------------
A notebook whose cell raised is a FAILED notebook. nbclient can be told to
continue past errors (``allow_errors``), which is useful for collecting every
failure in one pass - but the result is still a failure, and
``NotebookResult.ok`` is False whenever any cell errored regardless of the
process exit code.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time
from typing import Any, Iterable, Sequence

LOG = logging.getLogger("notebooks.engine")

# Repository shapes. Classification exists so a notebook repo is never handed
# to the Flutter builder and vice versa.
KIND_NOTEBOOK_ONLY = "notebook_only"
KIND_PYTHON_NOTEBOOK = "python_notebook"
KIND_ML_NOTEBOOK = "ml_notebook"
KIND_DATA_SCIENCE = "data_science_notebook"
KIND_MIXED_FLUTTER = "mixed_python_flutter"
KIND_PYTHON_ONLY = "python_only"
KIND_UNKNOWN = "unknown"

SKIP_DIRS = {
    ".git", ".ipynb_checkpoints", "node_modules", "__pycache__", ".venv",
    "venv", ".dart_tool", "build", ".tox", ".mypy_cache", ".pytest_cache",
    "site-packages", ".token-optimizer",
}

# Imports that mark a notebook as ML or data-science work. Used only for
# classification and resource hints, never to decide whether to execute.
ML_IMPORTS = ("torch", "tensorflow", "keras", "sklearn", "xgboost",
              "lightgbm", "transformers", "jax")
DS_IMPORTS = ("pandas", "numpy", "matplotlib", "seaborn", "scipy", "polars")

DEFAULT_TIMEOUT = 1800
DEFAULT_CELL_TIMEOUT = 600

_SECRET_PATTERNS = (
    re.compile(r"gh[pousr]_[A-Za-z0-9]{10,}"),
    re.compile(r"ghs_[A-Za-z0-9]{10,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
    re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    re.compile(r"(?i)\b(password|passwd|secret|token|api[_-]?key|access[_-]?key)\b\s*[:=]\s*\S+"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
)

# Environment variables scrubbed before a notebook runs. A notebook cell can
# read os.environ, so anything the worker holds would otherwise be readable by
# repository code.
SECRET_ENV_PREFIXES = ("GH_", "GITHUB_", "ANDROID_", "APPLE_", "APP_STORE_",
                       "GOOGLE_PLAY_", "HUAWEI_", "SAMSUNG_", "AMAZON_",
                       "FIREBASE_", "API_", "AWS_", "WEBHOOK_", "PLATFORM_")
SECRET_ENV_EXACT = {"APP_REPO_TOKEN", "GITHUB_TOKEN"}


class NotebookError(Exception):
    pass


def redact(text: str) -> str:
    """Strip secret-shaped content. Applied to every captured output."""
    out = str(text or "")
    for pat in _SECRET_PATTERNS:
        out = pat.sub("[REDACTED]", out)
    return out


def scrub_environment(env: dict[str, str]) -> dict[str, str]:
    """Remove platform credentials before handing control to repo code."""
    clean = {}
    for key, value in env.items():
        if key in SECRET_ENV_EXACT:
            continue
        if any(key.startswith(p) for p in SECRET_ENV_PREFIXES):
            continue
        clean[key] = value
    # Keep notebook output deterministic and non-interactive.
    clean["PYTHONDONTWRITEBYTECODE"] = "1"
    clean["MPLBACKEND"] = "Agg"
    clean["JUPYTER_PLATFORM_DIRS"] = "1"
    return clean


# ------------------------------------------------------------- discovery

@dataclasses.dataclass(frozen=True)
class NotebookRef:
    path: str              # repo-relative, posix separators
    cell_count: int
    code_cell_count: int
    kernel_name: str | None
    language: str | None
    has_outputs: bool
    errors: tuple[str, ...] = ()

    @property
    def valid(self) -> bool:
        return not self.errors

    def to_dict(self) -> dict[str, Any]:
        return {**dataclasses.asdict(self), "valid": self.valid}


def validate_notebook(path: str | os.PathLike) -> NotebookRef:
    """Structural validation using plain JSON.

    Deliberately does not require nbformat: a notebook too malformed for
    nbformat to load still needs a usable diagnostic rather than a traceback,
    and discovery must work in the platform interpreter where the notebook
    libraries are intentionally absent.
    """
    p = pathlib.Path(path)
    errors: list[str] = []
    try:
        raw = p.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return NotebookRef(p.as_posix(), 0, 0, None, None, False,
                           (f"unreadable: {type(exc).__name__}",))
    try:
        doc = json.loads(raw)
    except json.JSONDecodeError as exc:
        return NotebookRef(p.as_posix(), 0, 0, None, None, False,
                           (f"not valid JSON: line {exc.lineno}",))
    if not isinstance(doc, dict):
        return NotebookRef(p.as_posix(), 0, 0, None, None, False,
                           ("notebook root is not an object",))

    cells = doc.get("cells")
    if not isinstance(cells, list):
        errors.append("missing or malformed 'cells' array")
        cells = []
    if "nbformat" not in doc:
        errors.append("missing 'nbformat' version")

    meta = doc.get("metadata") or {}
    kernel = (meta.get("kernelspec") or {}).get("name") if isinstance(meta, dict) else None
    language = None
    if isinstance(meta, dict):
        info = meta.get("language_info") or {}
        language = info.get("name") if isinstance(info, dict) else None
        if not kernel:
            errors.append("no kernelspec declared")

    code_cells = 0
    has_outputs = False
    for index, cell in enumerate(cells):
        if not isinstance(cell, dict):
            errors.append(f"cell {index} is not an object")
            continue
        ctype = cell.get("cell_type")
        if ctype not in ("code", "markdown", "raw"):
            errors.append(f"cell {index} has unknown cell_type {ctype!r}")
        if "source" not in cell:
            errors.append(f"cell {index} has no 'source'")
        if ctype == "code":
            code_cells += 1
            outputs = cell.get("outputs")
            if outputs:
                has_outputs = True
                for out in outputs:
                    if isinstance(out, dict) and out.get("output_type") == "error":
                        errors.append(f"cell {index} contains a stored error output")

    return NotebookRef(p.as_posix(), len(cells), code_cells, kernel, language,
                       has_outputs, tuple(errors))


def discover_notebooks(root: str | os.PathLike, *, max_depth: int = 6) -> list[NotebookRef]:
    root = pathlib.Path(root)
    found: list[NotebookRef] = []
    for path in sorted(root.rglob("*.ipynb")):
        rel = path.relative_to(root)
        if any(part in SKIP_DIRS for part in rel.parts):
            continue
        if len(rel.parts) - 1 > max_depth:
            continue
        ref = validate_notebook(path)
        found.append(dataclasses.replace(ref, path=rel.as_posix()))
    return found


def _notebook_imports(root: pathlib.Path, refs: Sequence[NotebookRef]) -> set[str]:
    names: set[str] = set()
    for ref in refs:
        try:
            doc = json.loads((root / ref.path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        for cell in doc.get("cells") or []:
            if not isinstance(cell, dict) or cell.get("cell_type") != "code":
                continue
            src = cell.get("source")
            text = "".join(src) if isinstance(src, list) else str(src or "")
            for m in re.finditer(r"^\s*(?:import|from)\s+([A-Za-z_][\w.]*)", text, re.M):
                names.add(m.group(1).split(".")[0])
    return names


def classify_repository(root: str | os.PathLike) -> dict[str, Any]:
    """Decide what a repository IS, so the right engine handles it."""
    root = pathlib.Path(root)
    notebooks = discover_notebooks(root)
    has_pubspec = (root / "pubspec.yaml").is_file() or any(
        p for p in root.glob("*/pubspec.yaml"))
    py_markers = [n for n in ("requirements.txt", "pyproject.toml", "setup.py", "setup.cfg")
                  if (root / n).is_file()]
    py_sources = [p for p in root.rglob("*.py")
                  if not any(part in SKIP_DIRS for part in p.relative_to(root).parts)]
    imports = _notebook_imports(root, notebooks)

    if notebooks and has_pubspec:
        kind = KIND_MIXED_FLUTTER
    elif notebooks and imports & set(ML_IMPORTS):
        kind = KIND_ML_NOTEBOOK
    elif notebooks and imports & set(DS_IMPORTS):
        kind = KIND_DATA_SCIENCE
    elif notebooks and (py_markers or py_sources):
        kind = KIND_PYTHON_NOTEBOOK
    elif notebooks:
        kind = KIND_NOTEBOOK_ONLY
    elif py_markers or py_sources:
        kind = KIND_PYTHON_ONLY
    else:
        kind = KIND_UNKNOWN

    return {
        "kind": kind,
        "notebook_count": len(notebooks),
        "invalid_notebooks": [n.path for n in notebooks if not n.valid],
        "notebooks": [n.to_dict() for n in notebooks],
        "python_markers": py_markers,
        "python_source_count": len(py_sources),
        "has_flutter_project": bool(has_pubspec),
        "detected_imports": sorted(imports),
        "requires_gpu_hint": bool(imports & {"torch", "tensorflow", "jax"}),
    }


# ----------------------------------------------------------- environment

class NotebookEnvironment:
    """A dedicated venv for one repository's notebooks."""

    def __init__(self, root: str | os.PathLike, *, base_python: str | None = None,
                 runner=subprocess.run):
        self.root = pathlib.Path(root)
        self.base_python = base_python or sys.executable
        self._run = runner

    @property
    def python(self) -> pathlib.Path:
        if os.name == "nt":
            return self.root / "Scripts" / "python.exe"
        return self.root / "bin" / "python"

    @property
    def exists(self) -> bool:
        return self.python.is_file()

    def create(self, *, with_pip: bool = True) -> None:
        if self.exists:
            return
        self.root.parent.mkdir(parents=True, exist_ok=True)
        args = [self.base_python, "-m", "venv", str(self.root)]
        if not with_pip:
            args.append("--without-pip")
        proc = self._run(args, capture_output=True, text=True, timeout=600)
        if proc.returncode != 0 or not self.exists:
            raise NotebookError(f"venv creation failed: {redact(proc.stderr or '')[:400]}")

    def install(self, packages: Sequence[str] = (), *,
                requirements: str | os.PathLike | None = None,
                timeout: int = 1800) -> dict[str, Any]:
        if not self.exists:
            raise NotebookError("environment does not exist; call create() first")
        args = [str(self.python), "-m", "pip", "install", "--disable-pip-version-check",
                "--no-input"]
        if requirements:
            args += ["-r", str(requirements)]
        args += list(packages)
        proc = self._run(args, capture_output=True, text=True, timeout=timeout)
        return {"ok": proc.returncode == 0, "exit_code": proc.returncode,
                "output": redact((proc.stdout or "") + (proc.stderr or ""))[-4000:]}

    def has_module(self, module: str) -> bool:
        if not self.exists:
            return False
        proc = self._run([str(self.python), "-c", f"import {module}"],
                         capture_output=True, text=True, timeout=120)
        return proc.returncode == 0

    def kernel_specs(self) -> list[str]:
        """Kernels visible to this environment."""
        if not self.exists:
            return []
        proc = self._run(
            [str(self.python), "-c",
             "import json;from jupyter_client.kernelspec import KernelSpecManager;"
             "print(json.dumps(sorted(KernelSpecManager().find_kernel_specs())))"],
            capture_output=True, text=True, timeout=120)
        if proc.returncode != 0:
            return []
        try:
            return json.loads(proc.stdout.strip() or "[]")
        except json.JSONDecodeError:
            return []


# ------------------------------------------------------------- execution

@dataclasses.dataclass
class NotebookResult:
    notebook: str
    executed_path: str | None
    exit_code: int
    duration_seconds: float
    failed_cells: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    output: str = ""
    timed_out: bool = False
    artifacts: list[str] = dataclasses.field(default_factory=list)

    @property
    def ok(self) -> bool:
        # Fail closed: a non-zero exit OR any errored cell is a failure, even
        # when the runner was asked to continue past errors.
        return self.exit_code == 0 and not self.failed_cells and not self.timed_out

    def to_dict(self) -> dict[str, Any]:
        return {**dataclasses.asdict(self), "ok": self.ok}


# Driver executed INSIDE the repository venv. Kept as a string so the platform
# interpreter never imports nbclient.
_DRIVER = r'''
import json, sys, pathlib
import nbformat
from nbclient import NotebookClient
from nbclient.exceptions import CellExecutionError

src, dest, timeout, cell_timeout, kernel, params_json, allow_errors = sys.argv[1:8]
nb = nbformat.read(src, as_version=4)

params = json.loads(params_json or "{}")
if params:
    # Papermill semantics: the injected cell goes immediately AFTER the cell
    # tagged "parameters", so it overrides that cell's defaults. Inserting at
    # index 0 instead is wrong and silently ineffective -- the notebook's own
    # defaults then run afterwards and overwrite the injected values.
    lines = [f"{k} = {v!r}" for k, v in params.items()]
    cell = nbformat.v4.new_code_cell("\n".join(lines))
    cell.metadata["tags"] = ["injected-parameters"]
    target = 0
    for idx, existing in enumerate(nb.cells):
        if "parameters" in (existing.get("metadata", {}).get("tags") or []):
            target = idx + 1
            break
    nb.cells.insert(target, cell)

kwargs = dict(timeout=int(cell_timeout), allow_errors=allow_errors == "true")
if kernel and kernel != "-":
    kwargs["kernel_name"] = kernel

client = NotebookClient(nb, **kwargs)
status = 0
try:
    client.execute()
except CellExecutionError:
    status = 1
except Exception as exc:
    print(f"DRIVER_ERROR {type(exc).__name__}: {exc}", file=sys.stderr)
    status = 2

failures = []
for i, c in enumerate(nb.cells):
    for out in (c.get("outputs") or []):
        if out.get("output_type") == "error":
            failures.append({
                "cell_index": i,
                "ename": out.get("ename"),
                "evalue": str(out.get("evalue"))[:500],
            })
pathlib.Path(dest).parent.mkdir(parents=True, exist_ok=True)
nbformat.write(nb, dest)
print("FAILED_CELLS_JSON " + json.dumps(failures))
sys.exit(status if status else (1 if failures else 0))
'''


class NotebookRunner:
    """Executes notebooks inside a prepared NotebookEnvironment."""

    def __init__(self, env: NotebookEnvironment, *, runner=subprocess.run,
                 clock=time.monotonic):
        self.env = env
        self._run = runner
        self._clock = clock

    def execute(self, notebook: str | os.PathLike, output: str | os.PathLike, *,
                timeout: int = DEFAULT_TIMEOUT, cell_timeout: int = DEFAULT_CELL_TIMEOUT,
                kernel: str | None = None, parameters: dict[str, Any] | None = None,
                allow_errors: bool = True, env_overrides: dict[str, str] | None = None
                ) -> NotebookResult:
        src = pathlib.Path(notebook).resolve()
        dest = pathlib.Path(output).resolve()
        if src == dest:
            raise NotebookError(
                "refusing to execute a notebook over itself; the source notebook is "
                "a human-edited artefact and must be preserved")
        if not src.is_file():
            raise NotebookError(f"notebook not found: {src}")
        if not self.env.exists:
            raise NotebookError("notebook environment does not exist")

        driver = dest.parent / "_nb_driver.py"
        driver.parent.mkdir(parents=True, exist_ok=True)
        driver.write_text(_DRIVER, encoding="utf-8")

        runtime_env = scrub_environment(dict(os.environ))
        if env_overrides:
            runtime_env.update(env_overrides)

        started = self._clock()
        timed_out = False
        try:
            proc = self._run(
                [str(self.env.python), str(driver), str(src), str(dest),
                 str(timeout), str(cell_timeout), kernel or "-",
                 json.dumps(parameters or {}), "true" if allow_errors else "false"],
                capture_output=True, text=True, timeout=timeout, env=runtime_env,
                cwd=str(src.parent))
            exit_code = proc.returncode
            combined = (proc.stdout or "") + (proc.stderr or "")
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            exit_code = 124
            partial = exc.output or ""
            if isinstance(partial, bytes):
                partial = partial.decode("utf-8", "replace")
            combined = f"{partial}\nnotebook execution exceeded {timeout}s"
        finally:
            driver.unlink(missing_ok=True)

        failed: list[dict[str, Any]] = []
        for line in combined.splitlines():
            if line.startswith("FAILED_CELLS_JSON "):
                try:
                    failed = json.loads(line[len("FAILED_CELLS_JSON "):])
                except json.JSONDecodeError:
                    pass
        return NotebookResult(
            notebook=src.name,
            executed_path=str(dest) if dest.is_file() else None,
            exit_code=exit_code,
            duration_seconds=self._clock() - started,
            failed_cells=failed,
            output=redact(combined)[-8000:],
            timed_out=timed_out,
        )

    def convert(self, executed: str | os.PathLike, fmt: str,
                out_dir: str | os.PathLike, *, timeout: int = 600) -> pathlib.Path | None:
        """nbconvert an executed notebook. Returns None when unsupported."""
        if fmt not in ("html", "python", "pdf", "markdown"):
            raise NotebookError(f"unsupported export format {fmt!r}")
        executed = pathlib.Path(executed)
        out_dir = pathlib.Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        proc = self._run(
            [str(self.env.python), "-m", "nbconvert", "--to", fmt,
             "--output-dir", str(out_dir), str(executed)],
            capture_output=True, text=True, timeout=timeout,
            env=scrub_environment(dict(os.environ)))
        if proc.returncode != 0:
            # PDF needs a LaTeX toolchain that is frequently absent. That is a
            # documented limitation, not a build failure.
            LOG.warning("nbconvert --to %s failed: %s", fmt,
                        redact(proc.stderr or "")[-300:])
            return None
        suffix = {"html": ".html", "python": ".py", "pdf": ".pdf",
                  "markdown": ".md"}[fmt]
        candidate = out_dir / (executed.stem + suffix)
        return candidate if candidate.is_file() else None


def execution_report(results: Iterable[NotebookResult], *,
                     repository: str = "", commit: str = "") -> dict[str, Any]:
    items = [r.to_dict() for r in results]
    return {
        "repository": repository,
        "commit": commit,
        "generated_at": time.time(),
        "total": len(items),
        "succeeded": sum(1 for r in items if r["ok"]),
        "failed": sum(1 for r in items if not r["ok"]),
        "total_duration_seconds": round(sum(r["duration_seconds"] for r in items), 3),
        "notebooks": items,
    }


def checksum(path: str | os.PathLike) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()
