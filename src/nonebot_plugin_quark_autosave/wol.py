"""网络唤醒（WOL）：配置文件 + SSH 旁路由 etherwake + UDP 魔术包兜底。

配置文件默认在 /app/data/wol.yml（YAML，随 bot-data 卷持久化，升级不丢）：

```yaml
ssh:
  host: 192.168.1.1
  port: 22
  user: admin
  password: 你的SSH密码

interface: br-lan
broadcast: 192.168.1.255

devices:
  电脑: AA:BB:CC:DD:EE:FF
  群晖: 11:22:33:44:55:66
```

- `devices` 一行一台设备，`名字: MAC`，加设备就再加一行；也兼容旧的
  `[{name, mac}]` 写法，以及旧的 `wol.json`（JSON 是 YAML 的子集）；
- `ssh` 填了就 SSH 到旁路由执行 `etherwake -i <interface> <mac>`；
- `ssh` 留空（或连接失败）时回退到直接 UDP 广播 Magic Packet。
"""
from __future__ import annotations

import re
import socket
from typing import Any
from pathlib import Path
from dataclasses import dataclass

import yaml
from nonebot import logger

MAC_RE = re.compile(r"^[0-9A-Fa-f]{2}([:-][0-9A-Fa-f]{2}){5}$")
IFACE_RE = re.compile(r"^[A-Za-z0-9_.:@-]+$")

# 首次运行自动落盘的模板（YAML，带注释；照着改就行）
YAML_TEMPLATE = """# 网络唤醒配置。改完保存立即生效，不用重启。
# 加设备：把下面示例行前面的 # 删掉，改成你的名字和 MAC；要加几台就加几行（每台一行）。
ssh:
  host: 192.168.1.1
  port: 22
  user: admin
  password: ""

interface: br-lan
broadcast: 192.168.1.255

devices:
# 电脑: AA:BB:CC:DD:EE:FF
# 群晖: 11:22:33:44:55:66
"""


def normalize_mac(mac: str) -> str:
    """统一成 AA:BB:CC:DD:EE:FF 大写，非法则返回空串。"""
    mac = mac.strip()
    if not MAC_RE.match(mac):
        return ""
    digits = re.sub(r"[^0-9A-Fa-f]", "", mac).upper()
    return ":".join(digits[i : i + 2] for i in range(0, 12, 2))


def magic_packet(mac: str) -> bytes:
    """6 字节 0xFF + MAC 重复 16 次 = 102 字节。"""
    norm = normalize_mac(mac)
    if not norm:
        raise ValueError(f"非法 MAC 地址: {mac!r}")
    raw = bytes.fromhex(norm.replace(":", ""))
    return b"\xff" * 6 + raw * 16


def send_magic_packet(mac: str, broadcast: str = "192.168.1.255", ports: tuple[int, ...] = (9, 7)) -> None:
    """直接 UDP 广播魔术包（端口 9 与 7 都发，提高命中率）。"""
    packet = magic_packet(mac)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for port in ports:
            sock.sendto(packet, (broadcast, port))
    finally:
        sock.close()


@dataclass
class Device:
    name: str
    mac: str


@dataclass
class WolConfig:
    path: Path
    ssh: dict[str, Any]
    interface: str
    broadcast: str
    devices: list[Device]

    # ---------- 读写 ----------

    def ensure_ready(self) -> None:
        """文件不存在时落一份模板（600 权限，里面会存 SSH 密码）。"""
        if self.path.exists():
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(YAML_TEMPLATE, encoding="utf-8")
        try:
            self.path.chmod(0o600)
        except OSError:
            pass
        logger.info(f"WOL 配置模板已创建: {self.path}")

    def save(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")

    # ---------- 查询 ----------

    def find(self, name: str) -> Device | None:
        key = re.sub(r"\s+", "", name).lower()
        if not key:
            return None
        for dev in self.devices:
            if re.sub(r"\s+", "", dev.name).lower() == key:
                return dev
        return None

    def names(self) -> list[str]:
        return [d.name for d in self.devices]

    def ssh_ready(self) -> bool:
        return bool(self.ssh.get("host") and self.ssh.get("user") and self.ssh.get("password"))


def load_wol_config(path: str | Path) -> WolConfig:
    path = Path(path)
    # 兼容升级前留下的 wol.json：YAML 配置不存在但同名 JSON 在，就直接读它
    if not path.exists() and path.suffix.lower() in (".yml", ".yaml"):
        legacy = path.with_suffix(".json")
        if legacy.exists():
            logger.info(f"WOL 读取旧的 JSON 配置: {legacy}")
            path = legacy
    data: dict[str, Any] = {}
    if path.exists():
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                data = raw
            elif raw is not None:
                logger.error(f"WOL 配置格式错误（应为键值对）: {path}")
        except Exception as exc:
            logger.error(f"WOL 配置读取失败: {exc}")

    ssh = data.get("ssh") if isinstance(data.get("ssh"), dict) else {}
    devices: list[Device] = []
    raw_devices = data.get("devices") or []
    # 兼容两种写法：list[{"name","mac"}] 或 {"名字": "MAC"}
    if isinstance(raw_devices, dict):
        raw_devices = [{"name": k, "mac": v} for k, v in raw_devices.items()]
    if isinstance(raw_devices, list):
        for item in raw_devices:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name", "")).strip()
            mac = normalize_mac(str(item.get("mac", "")))
            if name and mac:
                devices.append(Device(name=name, mac=mac))
            elif name or item.get("mac"):
                logger.warning(f"WOL 设备配置无效（name/mac 缺失或 MAC 格式错）: {item}")

    return WolConfig(
        path=path,
        ssh=dict(ssh),
        interface=str(data.get("interface") or "br-lan").strip(),
        broadcast=str(data.get("broadcast") or "192.168.1.255").strip(),
        devices=devices,
    )


# ---------------------------------------------------------------------------
# 命令解析
# ---------------------------------------------------------------------------

# 显式命令：唤醒 / 开机 / wol / wake + 设备名；「开电脑」这种中文连写直接按设备名匹配
_EXPLICIT_RE = re.compile(r"^\s*(唤醒|开机|WOL|WAKE)\s*(.*)$", re.IGNORECASE | re.DOTALL)
_OPEN_RE = re.compile(r"^\s*开\s*(.+)$", re.DOTALL)


def parse_command(text: str) -> tuple[str, str] | None:
    """解析聊天文本。

    返回 ("list", "")（查看设备）或 ("wake", "设备名") 或 ("wake", "")（缺设备名）。
    不是唤醒命令返回 None。
    """
    text = text.strip()
    if not text:
        return None
    m = _EXPLICIT_RE.match(text)
    if m:
        arg = m.group(2).strip()
        if not arg:
            return ("list", "")
        return ("wake", arg)
    m = _OPEN_RE.match(text)
    if m:
        return ("wake", m.group(1).strip())
    return None


# ---------------------------------------------------------------------------
# 唤醒执行
# ---------------------------------------------------------------------------

@dataclass
class WakeResult:
    ok: bool
    via: str
    detail: str


def build_remote_command(iface: str, mac: str, broadcast: str) -> str:
    """旁路由上要执行的命令：优先 etherwake（luci-app-wol 同款），再退 wol。"""
    if not IFACE_RE.match(iface):
        raise ValueError(f"非法网卡名: {iface!r}")
    norm = normalize_mac(mac)
    if not norm:
        raise ValueError(f"非法 MAC 地址: {mac!r}")
    brd = broadcast if re.match(r"^\d+\.\d+\.\d+\.\d+$", broadcast) else "192.168.1.255"
    # 与旧的人形机器人脚本保持完全一致：/usr/bin/etherwake -D -i "br-lan" "<MAC>"
    # （-D 只是打印调试信息；再兜底 PATH 里的 etherwake 与 wol）
    return (
        f'if [ -x /usr/bin/etherwake ]; then /usr/bin/etherwake -D -i "{iface}" "{norm}"; '
        f'elif command -v etherwake >/dev/null 2>&1; then etherwake -D -i "{iface}" "{norm}"; '
        f'elif command -v wol >/dev/null 2>&1; then wol -i "{brd}" "{norm}"; '
        "else echo NO_WOL_TOOL; exit 127; fi"
    )


def wake_via_ssh(ssh: dict[str, Any], command: str, timeout: float = 8.0) -> WakeResult:
    """SSH 到旁路由执行唤醒命令（阻塞，调用方放线程里跑）。"""
    import paramiko

    host = str(ssh.get("host", "")).strip()
    port = int(ssh.get("port", 22) or 22)
    user = str(ssh.get("user", "")).strip()
    password = str(ssh.get("password", ""))
    if not host or not user:
        return WakeResult(False, "ssh", "SSH 配置缺少 host 或 user")

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        client.connect(
            host, port=port, username=user, password=password,
            timeout=timeout, look_for_keys=False, allow_agent=False,
        )
        _, stdout, stderr = client.exec_command(command, timeout=timeout)
        out = stdout.read().decode(errors="replace").strip()
        err = stderr.read().decode(errors="replace").strip()
        code = stdout.channel.recv_exit_status()
    except Exception as exc:
        return WakeResult(False, "ssh", f"SSH 失败: {type(exc).__name__}: {exc}")
    finally:
        client.close()

    if code == 0:
        return WakeResult(True, "ssh", f"经旁路由 {host} 执行 etherwake 完成" + (f"（{out}）" if out else ""))
    message = err or out or f"exit {code}"
    if "NO_WOL_TOOL" in message:
        message = "旁路由上没装 etherwake / wol"
    return WakeResult(False, "ssh", f"旁路由执行失败: {message}")


def wake_device(cfg: WolConfig, device: Device) -> WakeResult:
    """先走 SSH（配置齐全时），失败再回退直接 UDP 广播。"""
    notes: list[str] = []
    if cfg.ssh_ready():
        try:
            cmd = build_remote_command(cfg.interface, device.mac, cfg.broadcast)
        except ValueError as exc:
            return WakeResult(False, "ssh", str(exc))
        res = wake_via_ssh(cfg.ssh, cmd)
        if res.ok:
            return res
        notes.append(res.detail)
    try:
        send_magic_packet(device.mac, cfg.broadcast)
    except Exception as exc:
        notes.append(f"UDP 广播失败: {exc}")
        return WakeResult(False, "none", "；".join(notes))
    detail = f"直接发送 UDP 魔术包到 {cfg.broadcast}:9/7"
    if notes:
        detail = "；".join([*notes, detail])
    return WakeResult(True, "udp", detail)
