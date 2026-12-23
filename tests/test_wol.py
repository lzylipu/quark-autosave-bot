"""网络唤醒（WOL）测试：配置读写、命令解析、魔术包、SSH/UDP 路径选择。"""

import json
import stat

import yaml

import nonebot_plugin_quark_autosave as plugin
from nonebot_plugin_quark_autosave.wol import (
    Device,
    wake_device,
    magic_packet,
    normalize_mac,
    parse_command,
    load_wol_config,
    build_remote_command,
)
from nonebot_plugin_quark_autosave.config import plugin_config


def _write_cfg(tmp_path, data):
    p = tmp_path / "wol.yml"
    p.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return p


CFG = {
    "ssh": {"host": "192.168.1.1", "port": 22, "user": "admin", "password": "secret"},
    "interface": "br-lan",
    "broadcast": "192.168.1.255",
    "devices": [
        {"name": "电脑", "mac": "aa-bb-cc-dd-ee-ff"},
        {"name": "群晖", "mac": "11:22:33:44:55:66"},
    ],
}


def test_normalize_mac_and_magic_packet():
    assert normalize_mac("aa-bb-cc-dd-ee-ff") == "AA:BB:CC:DD:EE:FF"
    assert normalize_mac("bad") == ""
    pkt = magic_packet("AA:BB:CC:DD:EE:FF")
    assert len(pkt) == 102
    assert pkt[:6] == b"\xff" * 6
    assert pkt[6:12] == bytes.fromhex("AABBCCDDEEFF")
    assert pkt[6:] == bytes.fromhex("AABBCCDDEEFF") * 16


def test_load_config_list_and_dict_compat(tmp_path):
    cfg = load_wol_config(_write_cfg(tmp_path, CFG))
    assert [d.name for d in cfg.devices] == ["电脑", "群晖"]
    assert cfg.devices[0].mac == "AA:BB:CC:DD:EE:FF"
    assert cfg.ssh_ready() is True

    p = tmp_path / "dict.yml"
    p.write_text(yaml.safe_dump({"devices": {"NAS": "aa:bb:cc:dd:ee:ff", "坏": "xx"}}), encoding="utf-8")
    cfg2 = load_wol_config(p)
    assert [(d.name, d.mac) for d in cfg2.devices] == [("NAS", "AA:BB:CC:DD:EE:FF")]


def test_yaml_block_style_devices(tmp_path):
    """推荐写法：devices 下一行一台，名字: MAC，不用引号/逗号/括号。"""
    p = tmp_path / "wol.yml"
    p.write_text(
        "ssh:\n"
        "  host: 192.168.1.1\n"
        "  port: 22\n"
        "  user: admin\n"
        "  password: pw\n"
        "interface: br-lan\n"
        "broadcast: 192.168.1.255\n"
        "devices:\n"
        "  电脑: AA:BB:CC:DD:EE:FF\n"
        "  群晖: 11:22:33:44:55:66\n",
        encoding="utf-8",
    )
    cfg = load_wol_config(p)
    assert [(d.name, d.mac) for d in cfg.devices] == [
        ("电脑", "AA:BB:CC:DD:EE:FF"),
        ("群晖", "11:22:33:44:55:66"),
    ]
    assert cfg.ssh_ready() is True
    assert cfg.interface == "br-lan"


def test_legacy_json_fallback(tmp_path):
    """老配置 wol.json 还在、wol.yml 还没建时，照样能读。"""
    old = tmp_path / "wol.json"
    old.write_text(json.dumps(CFG, ensure_ascii=False), encoding="utf-8")
    cfg = load_wol_config(tmp_path / "wol.yml")
    assert cfg.path == old
    assert [d.name for d in cfg.devices] == ["电脑", "群晖"]
    cfg.ensure_ready()
    assert not (tmp_path / "wol.yml").exists()


def test_ensure_ready_creates_template(tmp_path):
    p = tmp_path / "sub" / "wol.yml"
    cfg = load_wol_config(p)
    cfg.ensure_ready()
    assert p.exists()
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    text = p.read_text(encoding="utf-8")
    assert "devices:" in text
    assert "# 电脑: AA:BB:CC:DD:EE:FF" in text  # 带注释的示例行
    assert yaml.safe_load(text)["devices"] is None
    # 已存在时不覆盖
    p.write_text("devices: {}\n", encoding="utf-8")
    cfg.ensure_ready()
    assert p.read_text(encoding="utf-8") == "devices: {}\n"


def test_parse_command_variants():
    assert parse_command("开电脑") == ("wake", "电脑")
    assert parse_command("开 群晖") == ("wake", "群晖")
    assert parse_command("唤醒 电脑") == ("wake", "电脑")
    assert parse_command("唤醒电脑") == ("wake", "电脑")
    assert parse_command("wol 群晖") == ("wake", "群晖")
    assert parse_command("WAKE 群晖") == ("wake", "群晖")
    assert parse_command("唤醒") == ("list", "")
    assert parse_command("WOL") == ("list", "")
    assert parse_command("开会") == ("wake", "会")
    assert parse_command("今天天气不错") is None
    assert parse_command("") is None


def test_build_remote_command():
    cmd = build_remote_command("br-lan", "aa-bb-cc-dd-ee-ff", "192.168.1.255")
    assert '/usr/bin/etherwake -D -i "br-lan" "AA:BB:CC:DD:EE:FF"' in cmd
    assert 'wol -i "192.168.1.255" "AA:BB:CC:DD:EE:FF"' in cmd


def test_wake_device_prefers_ssh(monkeypatch, tmp_path):
    cfg = load_wol_config(_write_cfg(tmp_path, CFG))
    calls = []
    from nonebot_plugin_quark_autosave import wol

    monkeypatch.setattr(wol, "wake_via_ssh", lambda ssh, cmd: (calls.append(cmd) or wol.WakeResult(True, "ssh", "ok")))
    res = wake_device(cfg, Device("电脑", "AA:BB:CC:DD:EE:FF"))
    assert res.ok
    assert res.via == "ssh"
    assert len(calls) == 1
    assert "etherwake" in calls[0]


def test_wake_device_falls_back_to_udp(monkeypatch, tmp_path):
    cfg = load_wol_config(_write_cfg(tmp_path, CFG))
    from nonebot_plugin_quark_autosave import wol

    monkeypatch.setattr(wol, "wake_via_ssh", lambda ssh, cmd: wol.WakeResult(False, "ssh", "SSH 失败: auth"))
    sent = []
    monkeypatch.setattr(wol, "send_magic_packet", lambda mac, brd: sent.append((mac, brd)))
    res = wake_device(cfg, Device("电脑", "AA:BB:CC:DD:EE:FF"))
    assert res.ok
    assert res.via == "udp"
    assert "SSH 失败" in res.detail
    assert sent == [("AA:BB:CC:DD:EE:FF", "192.168.1.255")]


def test_wake_device_udp_when_ssh_not_configured(monkeypatch, tmp_path):
    data = dict(CFG, ssh={"host": "192.168.1.1", "password": ""})
    cfg = load_wol_config(_write_cfg(tmp_path, data))
    from nonebot_plugin_quark_autosave import wol

    sent = []
    monkeypatch.setattr(wol, "send_magic_packet", lambda mac, brd: sent.append(mac))
    res = wake_device(cfg, Device("电脑", "AA:BB:CC:DD:EE:FF"))
    assert res.ok
    assert res.via == "udp"
    assert sent == ["AA:BB:CC:DD:EE:FF"]


def _event(text):
    class E:
        def get_plaintext(self):
            return text

    return E()


def test_plugin_rule_only_matches_configured_open_command(monkeypatch, tmp_path):
    p = _write_cfg(tmp_path, CFG)
    monkeypatch.setattr(plugin_config, "wol_config_file", str(p))
    assert plugin._is_wol_command(_event("开电脑")) is True
    assert plugin._is_wol_command(_event("开 群晖")) is True
    assert plugin._is_wol_command(_event("唤醒 不存在的设备")) is True
    assert plugin._is_wol_command(_event("唤醒")) is True
    # 普通聊天不能被吞
    assert plugin._is_wol_command(_event("开会")) is False
    assert plugin._is_wol_command(_event("开玩笑")) is False
    assert plugin._is_wol_command(_event("今天天气不错")) is False
