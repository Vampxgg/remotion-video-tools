"""Small Windows ego-browser v2.3 bridge. No Playwright, CDP or inherited Chrome session."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory

from .schema import Halt


def _installed_version(executable: Path):
    """Read the launched application's version, ignoring staged updater files."""
    if os.name != "nt" or not executable.is_file():
        return None
    import ctypes as ct

    version = ct.windll.version
    size = version.GetFileVersionInfoSizeW(str(executable), None)
    if not size:
        return None
    info = ct.create_string_buffer(size)
    if not version.GetFileVersionInfoW(str(executable), 0, size, info):
        return None
    data = ct.POINTER(ct.c_uint32)()
    length = ct.c_uint()
    if not version.VerQueryValueW(info, "\\", ct.byref(data), ct.byref(length)):
        return None
    if length.value < 16 or data[0] != 0xFEEF04BD:
        return None
    ms, ls = data[2], data[3]
    return f"{ms >> 16}.{ms & 65535}.{ls >> 16}.{ls & 65535}"


def sdk_path():
    override = os.environ.get("BOSS_OCR_EGO_SDK")
    if override:
        return Path(override).resolve(strict=True)
    base = (
        Path(os.environ.get("ProgramFiles", "C:/Program Files"))
        / "Citro Labs/ego lite/Application"
    )
    installed = _installed_version(base / "ego.exe")
    if installed:
        matching = base / installed / "ego-browser.exe"
        if matching.is_file():
            return matching
    choices = [
        p
        for p in base.glob("*/ego-browser.exe")
        if p.parent.name.replace(".", "").isdigit()
    ]
    if choices:
        return max(choices, key=lambda p: tuple(map(int, p.parent.name.split("."))))
    if path := shutil.which("ego-browser.exe"):
        return Path(path)
    raise Halt("未找到 ego-browser，需安装 Windows 版 ego-lite", "paused")


class SDK:
    def __init__(self, root: Path, *, existing_only: bool = False):
        self.root = root.resolve()
        self.root.mkdir(exist_ok=True, parents=True)
        self.binding = self.root / "ego-space.json"
        self.exe = sdk_path()
        if not self.binding.exists():
            if existing_only:
                raise Halt("未找到专属 Space 绑定")
            with self.binding.open("x", encoding="utf8") as out:
                json.dump({"name": "script-tools-boss-" + uuid.uuid4().hex[:12]}, out)
        self.meta = json.loads(self.binding.read_text("utf8"))

    def call(self, operation, args=None, timeout=25):
        with TemporaryDirectory(prefix="boss-ocr-sdk-") as folder:
            return self._run(operation, args, timeout, Path(folder) / "reply.json")

    def _run(self, operation, args, timeout, reply):
        # Only local, fixed scripts are loaded. Never interpolate browser text as code.
        space = {k: self.meta[k] for k in ("name", "id", "target") if k in self.meta}
        cfg = {"operation": operation, "args": args or {}, "space": space}
        if operation in ("search", "capture"):
            cfg["reply"] = reply.as_posix()
        script = "inspect.js" if operation == "inspect" else "ego_sdk.js"
        body = Path(__file__).with_name(script).read_text("utf8")
        extractor = Path(__file__).with_name("page.js").read_text("utf8")
        source = (
            "const cfg="
            + json.dumps(cfg, ensure_ascii=True)
            + ";\nconst collectVisible="
            + extractor
            + ";\n"
            + body
        )
        if operation in ("search", "capture"):
            source = (
                Path(__file__).with_name("ego_capture.js").read_text("utf8")
                + "\n"
                + source
            )
        try:
            p = subprocess.run(
                [str(self.exe), "nodejs"],
                input=source.encode(),
                check=False,
                capture_output=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise Halt("SDK 超时，停止后续动作，请检查 Space", "paused") from exc
        lines = (p.stdout + b"\n" + p.stderr).decode("utf8", "replace").splitlines()
        records = [json.loads(s[7:]) for s in lines if s.startswith("BOSSv1:")]
        if p.returncode or len(records) != 1:
            if any("Failed to connect to ego_cli" in line for line in lines):
                raise Halt(
                    "ego SDK 连接失败，请核对浏览器和 SDK 版本及运行状态", "paused"
                )
            # Only report errors defined in ego_sdk.js, never the raw browser output.
            for marker, reason in (
                ("space mismatch", "专属 Space 与原绑定不匹配"),
                (
                    "Space ownership changed; paused",
                    "专属 Space 归属已变化或存在同名 Space",
                ),
                ("Missing bound Space", "未找到已绑定的专属 Space"),
                ("not managed", "专属 Space 的 p1 标签缺失或不再受管"),
                ("Space or page changed", "专属 Space 或 p1 标签已被替换"),
            ):
                if any(line.strip() == "Error: " + marker for line in lines):
                    raise Halt(reason, "paused")
            raise Halt(
                "ego-browser 未完成调用，请检查专属 Space 的归属、登录状态和 SDK",
                "paused",
            )
        r = records[0]
        if "reply" in cfg:
            try:
                if (
                    r != {"stored": True}
                    or not reply.is_file()
                    or reply.stat().st_size > 8 * 1024 * 1024
                ):
                    raise Halt("SDK 结果异常", "paused")
                r = json.loads(reply.read_text("utf8"))
            finally:
                reply.unlink(missing_ok=True)
        if operation == "open" and "id" not in self.meta:
            self.meta.update(id=r["id"], target=r["target"])
            tmp = self.binding.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.meta), "utf8")
            tmp.replace(self.binding)
        return r
