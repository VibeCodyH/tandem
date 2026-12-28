"""1-command `tandem model-setup`, auto-managed `llama-server`, loopback discovery & MCP connect.

Clean-room zero-friction local model onboarding (inspired by localdive & opensky):
- Detects GPU VRAM & system RAM on Linux (DRM sysfs + nvidia-smi), macOS
  (Apple Silicon unified RAM via sysctl), and Windows (64-bit registry
  `qwMemorySize` + nvidia-smi) to recommend Tandem-4B R2 `Q4_K_M` vs `Q8_0`.
- Runs an ephemeral loopback `llama-server` with random 16-byte `--api-prefix`
  anti-CSRF protection, relative `cwd` filenames (Windows non-ASCII path safe),
  and parent-death self-exit (`PR_SET_PDEATHSIG` on Linux, Job Object on Windows).
- Parallel loopback discovery recognizing HTTP 503 loading states and warning on
  Ollama `:cloud` remote-proxy models.
- 1-command `tandem connect claude-code|cursor|codex` MCP registration.
"""
from __future__ import annotations

import asyncio
import atexit
import ctypes
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
from typing import Any, Callable

import httpx

from . import __version__

Say = Callable[[str], None]

HOME = Path.home() / ".local" / "share" / "tandem"
MODELS_DIR = HOME / "models" / "tandem-4b-r2"
HF_REPO = "PokeBench/Tandem-4B-R2-GGUF"
HF_BASE = f"https://huggingface.co/{HF_REPO}/resolve/main"

# Published Tandem-4B-R2 GGUF variants + shared vision projector (verified on HF)
TANDEM_QUANTS: dict[str, dict[str, Any]] = {
    "Q4_K_M": {
        "file": "tandem-holo31-4b-r2-q4km.gguf",
        "mmproj": "holo31-4b-mmproj.gguf",
        "size_gb": 2.6,
        "mmproj_gb": 0.64,
        "min_vram_gb": 5.5,
        "ctx_size": 16384,
    },
    "Q8_0": {
        "file": "tandem-holo31-4b-r2.gguf",
        "mmproj": "holo31-4b-mmproj.gguf",
        "size_gb": 4.2,
        "mmproj_gb": 0.64,
        "min_vram_gb": 8.0,
        "ctx_size": 24576,
    },
}

_PR_SET_PDEATHSIG = 1


# --------------------------------------------------------- Hardware detection
@dataclass(frozen=True)
class HardwareProfile:
    platform: str
    ram_gb: float
    vram_gb: float
    unified_memory: bool = False
    gpu_name: str = ""


@dataclass(frozen=True)
class ModelRecommendation:
    quant: str
    model_file: str
    mmproj_file: str
    model_url: str
    mmproj_url: str
    gpu_layers: int
    ctx_size: int
    reason: str


def _read_linux_ram_gb() -> float:
    try:
        text = Path("/proc/meminfo").read_text(encoding="utf-8", errors="ignore")
        m = re.search(r"^MemTotal:\s+(\d+)\s+kB", text, re.M)
        if m:
            return round(int(m.group(1)) / (1024 * 1024), 1)
    except Exception:
        pass
    return 0.0


def _read_linux_drm_vram_gb() -> float:
    best = 0
    try:
        for p in Path("/sys/class/drm").glob("card*/device/mem_info_vram_total"):
            try:
                val = int(p.read_text(encoding="utf-8").strip())
                if val > best:
                    best = val
            except Exception:
                continue
    except Exception:
        pass
    return round(best / (1024**3), 2) if best else 0.0


def _read_nvidia_smi() -> tuple[float, str]:
    if not shutil.which("nvidia-smi"):
        return 0.0, ""
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.total,name", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=2.5,
            check=False,
        )
        if r.returncode != 0 or not r.stdout.strip():
            return 0.0, ""
        best_mb = 0.0
        best_name = ""
        for line in r.stdout.strip().splitlines():
            parts = [p.strip() for p in line.split(",", 1)]
            if not parts:
                continue
            try:
                mb = float(parts[0])
            except ValueError:
                continue
            if mb > best_mb:
                best_mb = mb
                best_name = parts[1] if len(parts) > 1 else "NVIDIA GPU"
        return round(best_mb / 1024.0, 2), best_name
    except Exception:
        return 0.0, ""


def _read_windows_registry_vram_gb() -> tuple[float, str]:
    """Read 64-bit `qwMemorySize` from HKLM display adapter keys (avoids WMI 4 GB cap)."""
    if sys.platform != "win32":
        return 0.0, ""
    try:
        import winreg  # type: ignore[import-not-found]

        base = r"SYSTEM\ControlSet001\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
        best = 0
        best_name = ""
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base) as root:
            for i in range(16):
                try:
                    sub_name = winreg.EnumKey(root, i)
                except OSError:
                    break
                if not sub_name.isdigit():
                    continue
                try:
                    with winreg.OpenKey(root, sub_name) as sub:
                        val, _ = winreg.QueryValueEx(sub, "HardwareInformation.qwMemorySize")
                        if isinstance(val, bytes):
                            mem = int.from_bytes(val[:8], "little", signed=False)
                        else:
                            mem = int(val)
                        if mem > best:
                            best = mem
                            try:
                                best_name = str(winreg.QueryValueEx(sub, "DriverDesc")[0])
                            except OSError:
                                best_name = ""
                except OSError:
                    continue
        return round(best / (1024**3), 2), best_name
    except Exception:
        return 0.0, ""


def _read_windows_ram_gb() -> float:
    if sys.platform != "win32":
        return 0.0
    try:
        class _MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        st = _MEMORYSTATUSEX()
        st.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):  # type: ignore[attr-defined]
            return round(st.ullTotalPhys / (1024**3), 1)
    except Exception:
        pass
    return 0.0


def _read_macos_ram_gb() -> float:
    if sys.platform != "darwin":
        return 0.0
    try:
        r = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=2.0, check=False)
        if r.returncode == 0 and r.stdout.strip().isdigit():
            return round(int(r.stdout.strip()) / (1024**3), 1)
    except Exception:
        pass
    return 0.0


def detect_hardware(platform: str | None = None) -> HardwareProfile:
    """Detect RAM and VRAM across Linux, macOS, and Windows (fail-soft)."""
    plat = sys.platform if platform is None else platform
    if plat == "darwin":
        ram = _read_macos_ram_gb()
        # Apple Silicon shares unified RAM (~75% usable by Metal)
        return HardwareProfile(
            platform="darwin",
            ram_gb=ram,
            vram_gb=round(ram * 0.75, 1),
            unified_memory=True,
            gpu_name="Apple Unified Memory",
        )
    if plat == "win32":
        ram = _read_windows_ram_gb()
        nv_gb, nv_name = _read_nvidia_smi()
        reg_gb, reg_name = _read_windows_registry_vram_gb()
        if nv_gb >= reg_gb:
            return HardwareProfile(platform="win32", ram_gb=ram, vram_gb=nv_gb, gpu_name=nv_name)
        return HardwareProfile(platform="win32", ram_gb=ram, vram_gb=reg_gb, gpu_name=reg_name)
    # Linux
    ram = _read_linux_ram_gb()
    nv_gb, nv_name = _read_nvidia_smi()
    drm_gb = _read_linux_drm_vram_gb()
    if nv_gb >= drm_gb:
        return HardwareProfile(platform="linux", ram_gb=ram, vram_gb=nv_gb, gpu_name=nv_name)
    return HardwareProfile(platform="linux", ram_gb=ram, vram_gb=drm_gb, gpu_name="AMD/Intel DRM GPU")


def recommend_tandem_quant(hw: HardwareProfile, *, quant_override: str | None = None) -> ModelRecommendation:
    """Select Q8_0 vs Q4_K_M and GPU offload layers for `Tandem-4B-R2-GGUF`."""
    if quant_override:
        q = quant_override.upper()
        if q not in TANDEM_QUANTS:
            raise ValueError(f"Unsupported quant {quant_override!r}; choose from {', '.join(TANDEM_QUANTS)}")
        info = TANDEM_QUANTS[q]
        gpu_layers = -1 if hw.vram_gb >= info["min_vram_gb"] else 0
        reason = f"explicit --quant {q}"
    elif hw.vram_gb >= 8.0 and (not hw.unified_memory or hw.ram_gb >= 16.0):
        q = "Q8_0"
        info = TANDEM_QUANTS[q]
        gpu_layers = -1
        reason = f"{hw.vram_gb:.1f} GB VRAM detected — fits full Q8_0 on GPU"
    elif hw.vram_gb >= 5.5:
        q = "Q4_K_M"
        info = TANDEM_QUANTS[q]
        gpu_layers = -1
        reason = f"{hw.vram_gb:.1f} GB VRAM detected — Q4_K_M (2.6 GB) fits comfortably on GPU"
    else:
        q = "Q4_K_M"
        info = TANDEM_QUANTS[q]
        gpu_layers = 0
        reason = f"{hw.vram_gb:.1f} GB VRAM detected — using Q4_K_M (2.6 GB) with CPU fallback"

    return ModelRecommendation(
        quant=q,
        model_file=info["file"],
        mmproj_file=info["mmproj"],
        model_url=f"{HF_BASE}/{info['file']}",
        mmproj_url=f"{HF_BASE}/{info['mmproj']}",
        gpu_layers=gpu_layers,
        ctx_size=int(info["ctx_size"]),
        reason=reason,
    )


# ------------------------------------------------ Parallel loopback discovery
@dataclass(frozen=True)
class DiscoveredServer:
    vendor: str
    url: str
    status: str  # ready | loading | offline
    models: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


DEFAULT_LOCAL_ENDPOINTS: tuple[tuple[str, str], ...] = (
    ("llama-server", "http://127.0.0.1:8080/v1"),
    ("vllm", "http://127.0.0.1:8000/v1"),
    ("ollama", "http://127.0.0.1:11434/v1"),
    ("lmstudio", "http://127.0.0.1:1234/v1"),
    ("mlx-vlm", "http://127.0.0.1:8081/v1"),
)

_CLOUD_PROXY_MODEL = re.compile(r"(?::cloud$|\bcloud-proxy\b)", re.I)


async def _probe_one(
    client: httpx.AsyncClient,
    vendor: str,
    url: str,
) -> DiscoveredServer:
    base = url.rstrip("/")
    try:
        r = await client.get(f"{base}/models")
    except Exception:
        return DiscoveredServer(vendor, base, "offline")
    if r.status_code == 503:
        return DiscoveredServer(
            vendor,
            base,
            "loading",
            warnings=("Server is reachable and still loading model weights (HTTP 503).",),
        )
    if r.status_code != 200:
        return DiscoveredServer(vendor, base, "offline")
    try:
        payload = r.json()
    except Exception:
        return DiscoveredServer(vendor, base, "ready")
    ids = tuple(
        str(m.get("id") or m.get("name") or "")
        for m in (payload.get("data") or payload.get("models") or [])
        if isinstance(m, dict) and (m.get("id") or m.get("name"))
    )
    warns: list[str] = []
    if vendor == "ollama" and any(_CLOUD_PROXY_MODEL.search(mid) for mid in ids):
        warns.append(
            "Ollama lists a ':cloud' proxy model — screenshots sent to ':cloud' leave this machine."
        )
    return DiscoveredServer(vendor, base, "ready", models=ids, warnings=tuple(warns))


async def discover_local_servers(
    endpoints: list[tuple[str, str]] | tuple[tuple[str, str], ...] = DEFAULT_LOCAL_ENDPOINTS,
    *,
    timeout_s: float = 0.8,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[DiscoveredServer]:
    """Probe common loopback model servers concurrently."""
    kwargs: dict[str, Any] = {"timeout": timeout_s}
    if transport is not None:
        kwargs["transport"] = transport
    async with httpx.AsyncClient(**kwargs) as client:
        return list(await asyncio.gather(*(_probe_one(client, v, u) for v, u in endpoints)))


# -------------------------------------------- Managed anti-CSRF llama-server
def _pick_free_port(host: str = "127.0.0.1") -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((host, 0))
        return int(s.getsockname()[1])


def _linux_pdeathsig_preexec() -> None:
    if sys.platform != "linux":
        return
    try:
        libc = ctypes.CDLL("libc.so.6")
        libc.prctl(_PR_SET_PDEATHSIG, signal.SIGTERM)
    except Exception:
        pass


def _attach_win32_kill_job(pid: int) -> Any | None:
    """Attach a Windows child process to a Job Object that kills it on parent exit."""
    if sys.platform != "win32":
        return None
    try:
        k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        job = k32.CreateJobObjectW(None, None)
        if not job:
            return None

        class _IO_COUNTERS(ctypes.Structure):
            _fields_ = [(n, ctypes.c_ulonglong) for n in ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount", "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class _BASIC_LIMIT(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_longlong),
                ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", ctypes.c_ulong),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", ctypes.c_ulong),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", ctypes.c_ulong),
                ("SchedulingClass", ctypes.c_ulong),
            ]

        class _EXTENDED_LIMIT(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _BASIC_LIMIT),
                ("IoInfo", _IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        info = _EXTENDED_LIMIT()
        info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
        proc_h = k32.OpenProcess(0x1F0FFF, False, int(pid))
        if proc_h:
            k32.AssignProcessToJobObject(job, proc_h)
            k32.CloseHandle(proc_h)
        return job
    except Exception:
        return None


def find_llama_server() -> str | None:
    for candidate in (
        shutil.which("llama-server"),
        str(HOME / "bin" / ("llama-server.exe" if sys.platform == "win32" else "llama-server")),
    ):
        if candidate and Path(candidate).is_file():
            return candidate
    return None


@dataclass
class ManagedLlamaServer:
    """Ephemeral anti-CSRF loopback `llama-server` with safe lifecycle management."""

    model_path: Path
    mmproj_path: Path | None = None
    binary: str | None = None
    ctx_size: int = 16384
    gpu_layers: int = -1
    host: str = "127.0.0.1"
    port: int = 0
    api_prefix: str = ""
    _proc: subprocess.Popen | None = field(default=None, init=False, repr=False)
    _win_job: Any = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        self.model_path = Path(self.model_path)
        if self.mmproj_path is not None:
            self.mmproj_path = Path(self.mmproj_path)
        if not self.api_prefix:
            self.api_prefix = f"/t-{secrets.token_hex(16)}"
        if not self.port:
            self.port = _pick_free_port(self.host)

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}{self.api_prefix}/v1"

    @property
    def health_url(self) -> str:
        return f"http://{self.host}:{self.port}{self.api_prefix}/health"

    def build_launch(self) -> tuple[list[str], Path]:
        """Return `(argv, cwd)` using relative filenames for Windows non-ASCII safety."""
        exe = self.binary or find_llama_server() or "llama-server"
        cwd = self.model_path.parent
        argv = [
            exe,
            "-m",
            self.model_path.name,
            "--host",
            self.host,
            "--port",
            str(self.port),
            "--api-prefix",
            self.api_prefix,
            "--ctx-size",
            str(self.ctx_size),
            "--n-gpu-layers",
            str(self.gpu_layers),
            "--jinja",
        ]
        if self.mmproj_path is not None:
            mm_arg = (
                self.mmproj_path.name
                if self.mmproj_path.parent == cwd
                else os.path.relpath(self.mmproj_path, cwd)
            )
            argv.extend(["--mmproj", mm_arg])
        return argv, cwd

    def start(self, *, wait_ready_s: float = 0.0) -> str:
        if self._proc is not None and self._proc.poll() is None:
            return self.base_url
        argv, cwd = self.build_launch()
        popen_kwargs: dict[str, Any] = {
            "cwd": str(cwd),
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.PIPE,
        }
        if sys.platform == "linux":
            popen_kwargs["preexec_fn"] = _linux_pdeathsig_preexec
        self._proc = subprocess.Popen(argv, **popen_kwargs)
        if sys.platform == "win32":
            self._win_job = _attach_win32_kill_job(self._proc.pid)
        atexit.register(self.stop)
        if wait_ready_s > 0:
            self.wait_ready(timeout_s=wait_ready_s)
        return self.base_url

    def wait_ready(self, *, timeout_s: float = 60.0) -> bool:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self._proc is not None and self._proc.poll() is not None:
                raise RuntimeError(f"llama-server exited early (code {self._proc.returncode})")
            try:
                r = httpx.get(self.health_url, timeout=1.0)
                if r.status_code == 200:
                    return True
            except Exception:
                pass
            time.sleep(0.25)
        raise TimeoutError(f"llama-server did not become healthy within {timeout_s:.0f}s")

    def stop(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        if self._win_job is not None and sys.platform == "win32":
            try:
                ctypes.windll.kernel32.CloseHandle(self._win_job)  # type: ignore[attr-defined]
            except Exception:
                pass
            self._win_job = None


# -------------------------------------------- 1-command `tandem model-setup`
def install_model(
    *,
    quant: str | None = None,
    dest_dir: Path | None = None,
    download_fn: Callable[[str, Path, Say], None] | None = None,
    say: Say = print,
) -> dict[str, Any]:
    """Download Tandem-4B R2 GGUF + mmproj matched to this machine's VRAM/RAM."""
    from .voice_setup import _download_unchecked

    hw = detect_hardware()
    rec = recommend_tandem_quant(hw, quant_override=quant)
    target_dir = Path(dest_dir) if dest_dir else MODELS_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    fetch = download_fn or _download_unchecked

    say(f"Hardware: {hw.ram_gb:.1f} GB RAM, {hw.vram_gb:.1f} GB VRAM ({hw.gpu_name or hw.platform})")
    say(f"Selected Tandem-4B-R2 {rec.quant}: {rec.reason}")

    model_dest = target_dir / rec.model_file
    mmproj_dest = target_dir / rec.mmproj_file
    if not model_dest.exists():
        say(f"Downloading {rec.model_file} from {HF_REPO}...")
        fetch(rec.model_url, model_dest, say)
    else:
        say(f"Model already present: {model_dest}")
    if not mmproj_dest.exists():
        say(f"Downloading vision projector {rec.mmproj_file}...")
        fetch(rec.mmproj_url, mmproj_dest, say)
    else:
        say(f"Vision projector already present: {mmproj_dest}")

    llama_bin = find_llama_server()
    if llama_bin:
        say(f"llama-server found: {llama_bin}")
    else:
        say("Note: install llama.cpp (`llama-server`) to launch Tandem-4B locally, or point Tandem at Ollama/LM Studio.")

    return {
        "hardware": hw,
        "recommendation": rec,
        "model_path": str(model_dest),
        "mmproj_path": str(mmproj_dest),
        "llama_server": llama_bin,
    }


# ---------------------------------------- 1-command `tandem connect <client>`
def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def connect_mcp_client(
    client: str,
    *,
    home_dir: Path | None = None,
    use_uvx: bool = False,
    dry_run: bool = False,
) -> tuple[Path, str]:
    """Register Tandem's local MCP server in Claude Code, Cursor, or Codex config."""
    home = Path(home_dir) if home_dir else Path.home()
    name = client.strip().lower()
    if use_uvx:
        # Never resolve the bare "tandem" package from PyPI: that name
        # belongs to a different project. Match this installed release's tag.
        command = "uvx"
        args = ["--from", f"git+https://github.com/VibeCodyH/tandem@v{__version__}", "tandem", "mcp"]
    else:
        # Use the Python environment running this CLI, even when its venv
        # (e.g. the Windows installer) is not on the client's PATH.
        command = sys.executable
        args = ["-m", "tandem.cli", "mcp"]

    if name in {"claude-code", "claude"}:
        cfg_path = home / ".claude.json"
        data = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.is_file() else {}
        servers = data.setdefault("mcpServers", {})
        servers["tandem"] = {"type": "stdio", "command": command, "args": args}
        rendered = json.dumps(data, indent=2) + "\n"
    elif name == "cursor":
        cfg_path = home / ".cursor" / "mcp.json"
        data = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.is_file() else {}
        servers = data.setdefault("mcpServers", {})
        servers["tandem"] = {"command": command, "args": args}
        rendered = json.dumps(data, indent=2) + "\n"
    elif name == "codex":
        cfg_path = home / ".codex" / "config.toml"
        existing = cfg_path.read_text(encoding="utf-8") if cfg_path.is_file() else ""
        block = (
            "[mcp_servers.tandem]\n"
            f'command = {json.dumps(command)}\n'
            f"args = {json.dumps(args)}\n"
        )
        if re.search(r"(?m)^\[mcp_servers\.tandem\]\s*$", existing):
            rendered = re.sub(
                r"(?ms)^\[mcp_servers\.tandem\]\s*\n.*?(?=^\[|\Z)",
                block + "\n",
                existing,
            )
        else:
            sep = "\n" if existing and not existing.endswith("\n") else ""
            gap = "\n" if existing.strip() else ""
            rendered = existing + sep + gap + block
    else:
        raise ValueError(f"Unsupported MCP client {client!r}; choose claude-code, cursor, or codex")

    if not dry_run:
        _atomic_write_text(cfg_path, rendered)
    return cfg_path, rendered
