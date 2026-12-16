#!/usr/bin/env python3
"""Serve warmed R2D2 imaging workers over JSON lines or rank-specific FIFOs."""

from __future__ import annotations

import json
import os
import resource
import runpy
import sys
import traceback
import types
from contextlib import contextmanager
from pathlib import Path

R2D2_HOME = Path(os.environ.get("R2D2_HOME", "/opt/r2d2/R2D2-RI"))
IMAGER = Path(os.environ.get("R2D2_IMAGER", R2D2_HOME / "src" / "imager.py"))


@contextmanager
def redirect_fds(out_path: Path, err_path: Path):
    sys.stdout.flush()
    sys.stderr.flush()
    saved_out, saved_err = os.dup(1), os.dup(2)
    with out_path.open("w") as out, err_path.open("w") as err:
        try:
            os.dup2(out.fileno(), 1)
            os.dup2(err.fileno(), 2)
            yield
        finally:
            sys.stdout.flush()
            sys.stderr.flush()
            os.dup2(saved_out, 1)
            os.dup2(saved_err, 2)
            os.close(saved_out)
            os.close(saved_err)


# Forked children reset ru_maxrss; keep the parent's so reports include warm-up.
_PEAK_FLOOR = 0


def peak_memory_bytes() -> int:
    return max(_PEAK_FLOOR, resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024)


# Avoid eager imports from `utils`; the last two pull unused heavy dependencies.
_UTILS_SUBMODULES = ("args", "data", "evaluate", "io", "meas_op", "misc", "util_model", "noise", "util_training")
_CHECKPOINT_CACHE: dict[tuple[int, str], dict] = {}
_NORMALIZED_CHECKPOINT_CACHE: dict[int, tuple[dict, dict]] = {}
_NUFFT_PLAN_CACHE: dict[tuple[int, tuple[int, ...], str, float], object] = {}


def install_lazy_utils() -> None:
    import importlib

    package = types.ModuleType("utils")
    package.__path__ = [str(IMAGER.parent / "utils")]

    def __getattr__(name: str):
        for submodule in _UTILS_SUBMODULES:
            value = getattr(importlib.import_module(f"utils.{submodule}"), name, None)
            if value is not None:
                setattr(package, name, value)
                return value
        raise AttributeError(f"module 'utils' has no attribute {name!r}")

    package.__getattr__ = __getattr__
    sys.modules["utils"] = package


def patch_checkpoint_loading() -> None:
    """Load each checkpoint series once and share it across forked workers."""
    import utils.util_model as util_model

    original = util_model.get_DNNs

    def load_state_dict_from_state_dict(net, state_dict):
        # Keyed by id (dicts are unhashable); the entry pins the source dict so
        # the id cannot be recycled.
        key = id(state_dict)
        cached = _NORMALIZED_CHECKPOINT_CACHE.get(key)
        if cached is None:
            cached = (state_dict, {'.'.join(name.split('.')[1:]): state_dict[name]
                                   for name in state_dict})
            _NORMALIZED_CHECKPOINT_CACHE[key] = cached
        net.load_state_dict(cached[1], assign=True)
        return net

    def get_DNNs(num_iter: int, ckpt_path):
        key = (int(num_iter), os.path.abspath(str(ckpt_path)))
        if key not in _CHECKPOINT_CACHE:
            _CHECKPOINT_CACHE[key] = original(num_iter, ckpt_path)
        return _CHECKPOINT_CACHE[key]

    util_model.get_DNNs = get_DNNs
    util_model.load_state_dict_from_state_dict = load_state_dict_from_state_dict
    package = sys.modules.get("utils")
    if package is not None:
        package.get_DNNs = get_DNNs
    optimiser = sys.modules.get("optimiser.R2D2")
    if optimiser is not None:
        optimiser.get_DNNs = get_DNNs


def warm_imports() -> None:
    os.chdir(R2D2_HOME)
    sys.path.insert(0, str(IMAGER.parent))
    install_lazy_utils()
    # Reuse imager.py's imports; keep their output off the JSON reply stream.
    with redirect_fds(Path(os.devnull), Path(os.devnull)):
        try:
            runpy.run_path(str(IMAGER), run_name="__warmup__")
            import torch

            # Selects a faster MKLDNN conv path (~60ms vs ~68ms per U-Net), bit-identical.
            torch.backends.mkldnn.deterministic = True
            interop_threads = int(os.environ.get("R2D2_INTEROP_THREADS", "0"))
            if interop_threads:
                torch.set_num_interop_threads(max(1, interop_threads))
            patch_op_norm()
            patch_nufft_plans()
            patch_checkpoint_loading()
            checkpoint_path = Path(os.environ.get("R2D2_CKPT_PATH", "/checkpoints/R2D2_A1"))
            if checkpoint_path.is_dir():
                # Load before fork so ranks share tensor pages instead of each
                # paying torch.load.
                sys.modules["utils"].get_DNNs(
                    int(os.environ.get("R2D2_NUM_ITER", "25")), str(checkpoint_path)
                )
            # `create_meas_op` imports this lazily; preload it after patching.
            from ri_measurement_operator.pysrc.measOperator import (  # noqa: F401
                meas_op_nufft_pytorch_finufft,
            )
        except Exception:
            traceback.print_exc()


# Upsampling for operator-norm matvecs only (imaging keeps 2.0): a 160x160 FFT
# grid instead of 256x256, eigenvalue moves <=7.3e-8 vs the 1e-3 Lanczos tol.
# See docs/nested-sampling-profiling.md "The operator norm runs on a coarser upsampling grid".
OP_NORM_UPSAMPFAC = 1.25


def patch_nufft_plans() -> None:
    """Cache CPU FINUFFT plans; unsupported devices and batches use upstream."""
    import finufft
    import numpy as np
    import torch
    from ri_measurement_operator.pysrc.measOperator.meas_op_nufft_pytorch_finufft import (
        MeasOpPytorchFinufft,
    )

    forward, adjoint = MeasOpPytorchFinufft._GA, MeasOpPytorchFinufft._AtGt

    def plan(self, nufft_type: int):
        if str(self._device or "cpu") != "cpu":
            return None
        plans = getattr(self, "_ri_nufft_plans", None)
        if plans is None:
            plans = {}
            setattr(self, "_ri_nufft_plans", plans)
        upsampfac = getattr(self, "_ri_upsampfac", 2.0)
        key = (nufft_type, upsampfac)
        if key not in plans:
            points = np.ascontiguousarray(self._traj.detach().numpy())
            shape = tuple(int(size) for size in self._img_size)
            dtype = torch.empty(0, dtype=self._dtype_meas).numpy().dtype
            cache_key = (nufft_type, shape, dtype.str, upsampfac)
            made = _NUFFT_PLAN_CACHE.get(cache_key)
            if made is None:
                made = finufft.Plan(
                    nufft_type,
                    shape,
                    1,
                    # Match pytorch_finufft, which forces isign=-1 for type 1 too.
                    eps=1e-6,
                    isign=-1,
                    dtype=dtype,
                    upsampfac=upsampfac,
                    modeord=0,
                )
                _NUFFT_PLAN_CACHE[cache_key] = made
            # Safe to share: a worker serves one request at a time.
            made.setpts(points[0], points[1])
            plans[key] = made
        return plans[key]

    @torch.inference_mode()
    def _GA(self, x: torch.Tensor) -> torch.Tensor:
        image = x.view(x.shape[0], *x.shape[-2:]).squeeze(0)
        cached = plan(self, 2) if image.ndim == 2 else None
        if cached is None:
            return forward(self, x)
        values = cached.execute(np.ascontiguousarray(image.to(self._dtype_meas).numpy()))
        return torch.from_numpy(values) * self._data_weight

    @torch.inference_mode()
    def _AtGt(self, y: torch.Tensor) -> torch.Tensor:
        values = y.conj() * self._data_weight
        flat = values.reshape(-1, values.shape[-1])
        cached = plan(self, 1) if flat.shape[0] == 1 else None
        if cached is None:
            return adjoint(self, y)
        image = cached.execute(np.ascontiguousarray(flat[0].numpy()))
        return torch.from_numpy(image).reshape(*values.shape[:-1], *self._img_size)

    MeasOpPytorchFinufft._GA = _GA
    MeasOpPytorchFinufft._AtGt = _AtGt


def lanczos_largest_eigenvalue(matvec, size: int, dtype, v0=None, max_restarts: int = 100):
    """Return largest eigenpair; caller falls back on non-convergence."""
    import numpy as np
    from scipy.sparse.linalg import LinearOperator, eigsh

    operator = LinearOperator((size, size), matvec=matvec, dtype=dtype)
    if v0 is None:
        v0 = np.ones(size, dtype=dtype)
    eigenvalues, eigenvectors = eigsh(
        operator,
        k=1,
        which="LA",
        ncv=8,
        tol=1e-3,
        maxiter=max_restarts,
        v0=v0,
        return_eigenvectors=True,
    )
    return float(eigenvalues[0]), np.ascontiguousarray(eigenvectors[:, 0], dtype=dtype)


# First converged eigenvector, reused as every later solve's start (19.6ms ->
# 14.0ms). Frozen, not rolling: rolling has a worse worst case. See
# docs/nested-sampling-profiling.md "The start vector is the last eigenvector...".
_reused_start_vector = None


def patch_op_norm() -> None:
    import numpy as np
    import torch
    from ri_measurement_operator.pysrc.measOperator.meas_op import MeasOp
    from scipy.sparse.linalg import ArpackNoConvergence

    power_iteration = MeasOp.get_op_norm

    @torch.inference_mode()
    def get_op_norm(self, compute_flag=False, rel_tol=1e-5, max_iter=500, verbose=False):
        if self._op_norm is not None and not compute_flag:
            return self._op_norm
        size = tuple(self._img_size)
        dtype = torch.empty(0, dtype=self._dtype).numpy().dtype

        def matvec(vector):
            image = torch.from_numpy(np.ascontiguousarray(vector, dtype=dtype))
            image = image.to(self._device).view(1, 1, *size)
            return self.adjoint_op(self.forward_op(image)).reshape(-1).cpu().numpy()

        global _reused_start_vector
        length = int(np.prod(size))
        v0 = _reused_start_vector
        if v0 is not None and (v0.size != length or v0.dtype != dtype):
            v0 = None

        self._ri_upsampfac = OP_NORM_UPSAMPFAC
        try:
            self._op_norm, eigenvector = lanczos_largest_eigenvalue(matvec, length, dtype, v0)
        except ArpackNoConvergence:
            self._op_norm = None
            return power_iteration(self, True, rel_tol, max_iter, verbose)
        finally:
            self._ri_upsampfac = 2.0
        if _reused_start_vector is None:
            _reused_start_vector = eigenvector
        return self._op_norm

    MeasOp.get_op_norm = get_op_norm


def serve_pool(fifo_dir: str) -> None:
    """Fork one warmed worker per FIFO pair in `fifo_dir`."""
    global _PEAK_FLOOR
    bases = sorted(str(path)[: -len(".in")] for path in Path(fifo_dir).glob("*.in"))
    # Hold both FIFO ends before warm-up so ranks attach at once instead of
    # idling ~1.2s. `.out` is O_RDWR since that never blocks on a FIFO; the held
    # writer also stops a spurious reply EOF before the child opens its end.
    keeper = {base: (os.open(f"{base}.in", os.O_RDONLY | os.O_NONBLOCK), os.open(f"{base}.out", os.O_RDWR))
              for base in bases}
    warm_imports()
    _PEAK_FLOOR = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
    children = {}
    for base in bases:
        pid = os.fork()
        if pid:
            children[pid] = base
            continue
        status = 0
        try:
            # Drop inherited ends: a second reader would keep a request pipe
            # alive after its worker died.
            for fds in keeper.values():
                for fd in fds:
                    os.close(fd)
            answer(base)
        except Exception:
            traceback.print_exc()
            status = 1
        # Skip inherited atexit hooks and stdio buffers.
        os._exit(status)
    while children:
        pid, _status = os.wait()
        base = children.pop(pid)
        # Close now, else a rank whose worker died waits forever for a reply.
        for fd in keeper.pop(base, ()):
            os.close(fd)


def serve(fifo_base: str | None = None) -> None:
    warm_imports()
    answer(fifo_base)


def answer(fifo_base: str | None) -> None:
    if fifo_base is None:
        requests, replies = sys.stdin, os.fdopen(os.dup(1), "w")
    else:
        # Same order as the caller, or the blocking opens deadlock.
        requests = open(f"{fifo_base}.in")
        replies = open(f"{fifo_base}.out", "w")
    for line in requests:
        request = json.loads(line)
        returncode = 0
        with redirect_fds(Path(request["stdout"]), Path(request["stderr"])):
            saved_argv = sys.argv
            try:
                sys.argv = [str(IMAGER), *request["argv"]]
                runpy.run_path(str(IMAGER), run_name="__main__")
            except SystemExit as exc:
                returncode = exc.code if isinstance(exc.code, int) else 1
            except Exception:
                traceback.print_exc()
                returncode = 1
            finally:
                sys.argv = saved_argv
        replies.write(json.dumps({"returncode": returncode, "peak_memory_bytes": peak_memory_bytes()}) + "\n")
        replies.flush()


# Stub imager exits under real imager's guard, so warm-up imports only.
_GUARDED_EXIT_IMAGER = "import sys\nif __name__ == '__main__':\n    sys.exit(int(sys.argv[1]))\n"


def self_check_serve_reply_stream() -> None:
    import subprocess
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        imager = root / "imager.py"
        imager.write_text(
            "import sys\n"
            "if __name__ == '__main__':\n"
            "    print('chatter on stdout')\n"
            "    print('chatter on stderr', file=sys.stderr)\n"
            "    sys.exit(int(sys.argv[1]))\n"
        )
        worker = subprocess.Popen(
            [sys.executable, __file__],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            env={**os.environ, "R2D2_IMAGER": str(imager), "R2D2_HOME": str(root)},
        )
        for code in (3, 0):
            request = {"argv": [str(code)], "stdout": str(root / "out.log"), "stderr": str(root / "err.log")}
            worker.stdin.write(json.dumps(request) + "\n")
            worker.stdin.flush()
            reply = json.loads(worker.stdout.readline())
            assert reply["returncode"] == code, reply
            assert reply["peak_memory_bytes"] > 0, reply
            assert (root / "out.log").read_text() == "chatter on stdout\n"
            assert (root / "err.log").read_text() == "chatter on stderr\n"
        worker.stdin.close()
        assert worker.wait(timeout=30) == 0
    print("r2d2 serve reply stream self-check passed")


def self_check_serve_fifo() -> None:
    import subprocess
    import tempfile
    import time

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        imager = root / "imager.py"
        imager.write_text(_GUARDED_EXIT_IMAGER)
        base = root / "0"
        os.mkfifo(f"{base}.in")
        os.mkfifo(f"{base}.out")
        worker = subprocess.Popen(
            [sys.executable, __file__, "--fifo", str(base)],
            env={**os.environ, "R2D2_IMAGER": str(imager), "R2D2_HOME": str(root)},
        )
        deadline = time.monotonic() + 60
        while True:
            try:
                write_fd = os.open(f"{base}.in", os.O_WRONLY | os.O_NONBLOCK)
                break
            except OSError:
                assert time.monotonic() < deadline, "the --fifo worker never opened its request pipe"
                time.sleep(0.01)
        os.set_blocking(write_fd, True)
        with os.fdopen(write_fd, "w") as requests, open(f"{base}.out") as replies:
            for code in (3, 0):
                request = {"argv": [str(code)], "stdout": str(root / "o.log"), "stderr": str(root / "e.log")}
                requests.write(json.dumps(request) + "\n")
                requests.flush()
                assert json.loads(replies.readline())["returncode"] == code
        assert worker.wait(timeout=30) == 0, "the --fifo worker did not exit on EOF"
    print("r2d2 serve fifo self-check passed")


def self_check_serve_pool() -> None:
    import subprocess
    import tempfile
    import time

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "imager.py").write_text("from utils import vprint\n" + _GUARDED_EXIT_IMAGER)
        # One line per warm-up; the 64MB shows in replies only via _PEAK_FLOOR.
        marker = root / "imports.log"
        package = root / "utils"
        package.mkdir()
        for submodule in _UTILS_SUBMODULES:
            (package / f"{submodule}.py").write_text("")
        (package / "misc.py").write_text(
            # Lets the test attach a rank mid-warm-up.
            "import time\n"
            "time.sleep(0.5)\n"
            f"open({str(marker)!r}, 'a').write('x\\n')\n"
            "_ = bytearray(64 * 1024 * 1024)\n"
            "del _\n"
            "vprint = print\n"
        )
        pool = root / "pool"
        pool.mkdir()
        for rank in (0, 1):
            os.mkfifo(pool / f"{rank}.in")
            os.mkfifo(pool / f"{rank}.out")
        worker = subprocess.Popen(
            [sys.executable, __file__, "--fifo-dir", str(pool)],
            env={**os.environ, "R2D2_IMAGER": str(root / "imager.py"), "R2D2_HOME": str(root)},
        )
        deadline = time.monotonic() + 60
        for rank, code in ((0, 3), (1, 0)):
            base = pool / str(rank)
            while True:
                try:
                    write_fd = os.open(f"{base}.in", os.O_WRONLY | os.O_NONBLOCK)
                    break
                except OSError:
                    assert time.monotonic() < deadline, f"rank {rank} never got a worker"
                    time.sleep(0.01)
            os.set_blocking(write_fd, True)
            if rank == 0:
                assert not marker.exists(), "rank 0's request pipe waited for the warm-up"
            with os.fdopen(write_fd, "w") as requests, open(f"{base}.out") as replies:
                if rank == 0:
                    assert not marker.exists(), "rank 0's reply pipe waited for the warm-up"
                request = {"argv": [str(code)], "stdout": str(root / "o.log"), "stderr": str(root / "e.log")}
                requests.write(json.dumps(request) + "\n")
                requests.flush()
                reply = json.loads(replies.readline())
                assert reply["returncode"] == code
                assert reply["peak_memory_bytes"] > 64 * 1024 * 1024, reply
        assert worker.wait(timeout=30) == 0, "the pool did not exit once every worker saw EOF"
        assert marker.read_text() == "x\n", f"the warm-up ran more than once: {marker.read_text()!r}"
    print("r2d2 serve pool self-check passed")


def self_check_lanczos_largest_eigenvalue() -> None:
    try:
        import numpy as np
    except ImportError:
        print("r2d2 op-norm self-check skipped: no numpy")
        return
    try:
        import scipy.sparse.linalg  # noqa: F401
    except ImportError:
        print("r2d2 op-norm self-check skipped: no scipy")
        return

    size = 400
    # Tightly packed top eigenvalues, like the real operator: slow for power iteration.
    spectrum = 1.0 - 0.001 * np.arange(size)
    rng = np.random.default_rng(0)
    basis = np.linalg.qr(rng.standard_normal((size, size)))[0]
    matrix = (basis * spectrum) @ basis.T
    largest, eigenvector = lanczos_largest_eigenvalue(lambda v: matrix @ v, size, np.float64)

    # A reused eigenvector must start a neighbouring operator faster than `ones`.
    nudged = matrix + 1e-3 * (basis * np.roll(spectrum, 1)) @ basis.T
    counts = {}
    for label, start in (("ones", None), ("reused", eigenvector)):
        applied = [0]

        def count(v, applied=applied):
            applied[0] += 1
            return nudged @ v

        counts[label] = (lanczos_largest_eigenvalue(count, size, np.float64, start)[0], applied[0])
    assert counts["reused"][1] < counts["ones"][1], counts
    assert abs(counts["reused"][0] - counts["ones"][0]) / counts["ones"][0] < 1e-3, counts

    # Upstream's power iteration, 1e-5 relative-change stop.
    vector = np.ones(size) / np.sqrt(size)
    previous, applications = 1.0, 0
    while applications < 500:
        vector = matrix @ vector
        value = float(np.linalg.norm(vector))
        applications += 1
        if abs(value - previous) / previous < 1e-5:
            break
        previous, vector = value, vector / value
    assert abs(value - 1.0) > 1e-4, f"the power iteration was accurate in {applications}; pick a harder spectrum"
    # Relative to power iteration, not an absolute digit, so tuning `tol` stays free.
    assert abs(largest - 1.0) < abs(value - 1.0) / 10, (largest, value)
    print("r2d2 op-norm self-check passed")


def self_check_nufft_plan_reuse() -> None:
    sys.path.insert(0, str(IMAGER.parent))
    try:
        import torch
        from ri_measurement_operator.pysrc.measOperator.meas_op_nufft_pytorch_finufft import (
            MeasOpPytorchFinufft,
        )
    except ImportError:
        print("r2d2 nufft plan self-check skipped: no R2D2 measurement operator")
        return

    def operator():
        torch.manual_seed(0)
        points = (torch.rand(1, 1, 200, dtype=torch.float64) - 0.5) * 6.0
        return MeasOpPytorchFinufft(u=points, v=points.flip(-1), img_size=(16, 16), dtype=torch.float64)

    torch.manual_seed(1)
    image = torch.randn(1, 1, 16, 16, dtype=torch.float64)
    upstream = operator()
    visibilities = upstream.forward_op(image)
    adjoint = upstream.adjoint_op(visibilities)
    second = operator()
    second._traj = second._traj + 0.01
    expected_second = second.forward_op(image)

    patch_nufft_plans()
    patched = operator()
    # Forward is bitwise reproducible; the adjoint's threaded spreading varies in
    # the last bit (4e-16) at this sparsity, hence its tolerance.
    assert torch.equal(patched.forward_op(image), visibilities), "the cached plan changed the forward transform"
    assert torch.allclose(patched.adjoint_op(visibilities), adjoint, rtol=1e-12, atol=0.0), (
        "the cached plan changed the adjoint transform"
    )
    # Batches must fall back to upstream, not silently image the first row.
    batch = torch.cat((visibilities, -visibilities), dim=0)
    assert torch.allclose(patched.adjoint_op(batch), upstream.adjoint_op(batch), rtol=1e-12, atol=0.0)

    # One missed upsampfac restore would silently change every later transform.
    patch_op_norm()
    assert patched.get_op_norm(True) > 0.0
    assert torch.equal(patched.forward_op(image), visibilities), "the op-norm plan leaked into imaging"
    assert set(patched._ri_nufft_plans) == {(1, OP_NORM_UPSAMPFAC), (1, 2.0), (2, OP_NORM_UPSAMPFAC), (2, 2.0)}
    assert torch.allclose(second.forward_op(image), expected_second, rtol=1e-12, atol=0.0)
    assert patched._ri_nufft_plans[(2, 2.0)] is second._ri_nufft_plans[(2, 2.0)]
    print("r2d2 nufft plan self-check passed")


def self_check_lazy_utils() -> None:
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        package = Path(tmp) / "src" / "utils"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("from .misc import vprint\nfrom .noise import compute_tau\n")
        for submodule in _UTILS_SUBMODULES:
            (package / f"{submodule}.py").write_text("")
        (package / "misc.py").write_text("vprint = 'from misc'\n")
        (package / "noise.py").write_text("compute_tau = 'from noise'\n")

        global IMAGER
        saved_path, saved_imager = list(sys.path), IMAGER
        try:
            IMAGER = package.parent / "imager.py"
            sys.path.insert(0, str(package.parent))
            for name in [key for key in sys.modules if key == "utils" or key.startswith("utils.")]:
                del sys.modules[name]
            install_lazy_utils()
            import utils

            assert utils.vprint == "from misc", utils.vprint
            # Finding a name in `misc` must not import later submodules.
            assert "utils.noise" not in sys.modules, "the lazy shim imported past the name it found"
            assert utils.compute_tau == "from noise", utils.compute_tau
            assert "utils.noise" in sys.modules
        finally:
            for name in [key for key in sys.modules if key == "utils" or key.startswith("utils.")]:
                del sys.modules[name]
            sys.path[:] = saved_path
            IMAGER = saved_imager
    print("r2d2 lazy utils self-check passed")


def self_check_checkpoint_cache() -> None:
    calls = []
    package = types.ModuleType("utils")
    module = types.ModuleType("utils.util_model")

    def loader(num_iter, ckpt_path):
        calls.append((num_iter, ckpt_path))
        return {"N1": object()}

    module.get_DNNs = loader
    module.load_state_dict_from_state_dict = lambda net, state_dict: net
    optimiser = types.ModuleType("optimiser.R2D2")
    optimiser.get_DNNs = loader
    sys.modules["utils"] = package
    sys.modules["utils.util_model"] = module
    sys.modules["optimiser.R2D2"] = optimiser
    _CHECKPOINT_CACHE.clear()
    _NORMALIZED_CHECKPOINT_CACHE.clear()
    try:
        patch_checkpoint_loading()
        package.get_DNNs(1, "/checkpoints/R2D2_A1")
        optimiser.get_DNNs(1, "/checkpoints/R2D2_A1")
        assert calls == [(1, "/checkpoints/R2D2_A1")], calls
        state_dict = {"unet.layer.weight": object()}

        class Net:
            def load_state_dict(self, values, **kwargs):
                assert list(values) == ["layer.weight"]
                assert kwargs == {"assign": True}

        module.load_state_dict_from_state_dict(Net(), state_dict)
        module.load_state_dict_from_state_dict(Net(), state_dict)
        assert len(_NORMALIZED_CHECKPOINT_CACHE) == 1
        assert _NORMALIZED_CHECKPOINT_CACHE[id(state_dict)][0] is state_dict
    finally:
        _CHECKPOINT_CACHE.clear()
        _NORMALIZED_CHECKPOINT_CACHE.clear()
        del sys.modules["utils.util_model"]
        del sys.modules["utils"]
        del sys.modules["optimiser.R2D2"]
    print("r2d2 checkpoint cache self-check passed")


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-check"]:
        self_check_lanczos_largest_eigenvalue()
        self_check_nufft_plan_reuse()
        self_check_lazy_utils()
        self_check_checkpoint_cache()
        self_check_serve_reply_stream()
        self_check_serve_fifo()
        self_check_serve_pool()
    elif sys.argv[1:2] == ["--fifo-dir"]:
        serve_pool(sys.argv[2])
    else:
        serve(sys.argv[2] if sys.argv[1:2] == ["--fifo"] else None)
