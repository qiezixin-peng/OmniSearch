import os
import subprocess
from pathlib import Path
from time import time

import yaml

from omnisearch.network.sticky_proxy import StickyProxyManager


def test_prepare_runtime_creates_isolated_loopback_config(tmp_path: Path) -> None:
    clash = tmp_path / "clash"
    clash.mkdir()
    (clash / "clash-verge.yaml").write_text(
        yaml.safe_dump(
            {
                "mixed-port": 7897,
                "external-controller-pipe": r"\\.\pipe\mihomo",
                "allow-lan": True,
                "tun": {"enable": True},
                "dns": {"enable": True, "listen": "0.0.0.0:7874"},
                "proxies": [{"name": "node", "type": "direct"}],
                "proxy-groups": [{"name": "Proxy", "type": "select", "proxies": ["node"]}],
                "rules": ["MATCH,Proxy"],
            }
        ),
        encoding="utf-8",
    )
    manager = StickyProxyManager(
        runtime_dir=tmp_path / "runtime",
        clash_config_dir=clash,
        mihomo_executable=tmp_path / "mihomo.exe",
    )

    manager.runtime_dir.mkdir(parents=True)
    manager._prepare_runtime(clash / "clash-verge.yaml")

    generated = yaml.safe_load((manager.runtime_dir / "config.yaml").read_text(encoding="utf-8"))
    assert generated["mixed-port"] == 17897
    assert generated["external-controller"] == "127.0.0.1:19097"
    assert generated["bind-address"] == "127.0.0.1"
    assert generated["allow-lan"] is False
    assert generated["tun"]["enable"] is False
    assert generated["dns"]["listen"] == "127.0.0.1:17853"
    assert "external-controller-pipe" not in generated


def test_ensure_rotates_away_from_dead_initial_route(tmp_path: Path, monkeypatch) -> None:
    clash = tmp_path / "clash"
    clash.mkdir()
    (clash / "clash-verge.yaml").write_text("proxies: []\n", encoding="utf-8")
    executable = tmp_path / "mihomo.exe"
    executable.touch()
    manager = StickyProxyManager(
        runtime_dir=tmp_path / "runtime",
        clash_config_dir=clash,
        mihomo_executable=executable,
    )
    rotations: list[bool] = []
    monkeypatch.setattr(manager, "_healthy", lambda: True)
    monkeypatch.setattr(manager, "_egress_healthy", lambda **_kwargs: False)
    monkeypatch.setattr(manager, "_stop", lambda: None)
    monkeypatch.setattr(manager, "_prepare_runtime", lambda _source: None)
    monkeypatch.setattr(manager, "_start", lambda: None)
    monkeypatch.setattr(
        manager,
        "_rotate_unlocked",
        lambda: rotations.append(True) or "working-node",
    )

    manager.ensure()

    assert rotations == [True]


def test_start_uses_private_executable_name_to_avoid_clash_verge_collision(
    tmp_path: Path, monkeypatch
) -> None:
    source = tmp_path / "verge-mihomo.exe"
    source.write_bytes(b"mihomo-binary")
    manager = StickyProxyManager(
        runtime_dir=tmp_path / "runtime",
        clash_config_dir=tmp_path / "clash",
        mihomo_executable=source,
    )
    manager.runtime_dir.mkdir(parents=True)
    (manager.runtime_dir / "config.yaml").write_text("rules: []\n", encoding="utf-8")
    launched: list[list[str]] = []

    class Process:
        pid = 1234

    def fake_popen(command, **_kwargs):
        launched.append(command)
        return Process()

    monkeypatch.setattr("omnisearch.network.sticky_proxy.subprocess.Popen", fake_popen)

    manager._start()

    assert Path(launched[0][0]).name == "omnisearch-mihomo.exe"
    assert (manager.runtime_dir / "omnisearch-mihomo.exe").read_bytes() == b"mihomo-binary"


def test_provider_challenge_quarantine_is_persistent_and_scoped(tmp_path: Path) -> None:
    manager = StickyProxyManager(
        runtime_dir=tmp_path / "runtime",
        clash_config_dir=tmp_path / "clash",
        mihomo_executable=tmp_path / "mihomo.exe",
        route_quarantine_seconds=600,
    )

    manager._quarantine_route("google", "node-a")

    assert manager._active_quarantined_routes("google") == {"node-a"}
    assert manager._active_quarantined_routes("duckduckgo") == set()
    quarantine = manager.runtime_dir / "route-quarantine.json"
    assert quarantine.is_file()
    assert quarantine.stat().st_mtime <= time()


def test_selector_discovery_works_without_hardcoded_tagss_name(tmp_path: Path) -> None:
    manager = StickyProxyManager(
        runtime_dir=tmp_path / "runtime",
        clash_config_dir=tmp_path / "clash",
        mihomo_executable=tmp_path / "mihomo.exe",
    )
    proxies = {
        "GLOBAL": {"type": "Selector", "all": ["DIRECT", "Proxy"]},
        "Auto": {"type": "URLTest", "all": ["hk-1", "jp-1"]},
        "节点选择": {"type": "Selector", "all": ["hk-1", "jp-1", "剩余流量: 99GB"]},
        "hk-1": {"type": "Shadowsocks"},
        "jp-1": {"type": "Trojan"},
    }

    assert manager._pick_selector_group(proxies) == "节点选择"


def test_rotate_waits_for_active_route_lease_and_coalesces_bursts(
    tmp_path: Path, monkeypatch
) -> None:
    import threading
    import time as time_module

    manager = StickyProxyManager(
        runtime_dir=tmp_path / "runtime",
        clash_config_dir=tmp_path / "clash",
        mihomo_executable=tmp_path / "mihomo.exe",
        min_rotate_interval_seconds=10.0,
        rotate_wait_idle_seconds=2.0,
    )
    rotations: list[str] = []
    monkeypatch.setattr(manager, "ensure", lambda: None)
    monkeypatch.setattr(manager, "current_route", lambda: "node-b")
    monkeypatch.setattr(
        manager,
        "_rotate_unlocked",
        lambda reason="": rotations.append(reason) or "node-b",
    )

    events: list[str] = []

    def holder() -> None:
        with manager.use_route():
            events.append("lease_acquired")
            time_module.sleep(0.15)
            events.append("lease_releasing")

    worker = threading.Thread(target=holder)
    worker.start()
    while "lease_acquired" not in events:
        time_module.sleep(0.01)

    first = manager.rotate("duckduckgo:access_denied")
    events.append("rotated")
    second = manager.rotate("duckduckgo:access_denied")
    worker.join()

    assert first == "node-b"
    assert second == "node-b"
    assert rotations == ["duckduckgo:access_denied"]
    assert events.index("lease_releasing") < events.index("rotated")


def test_prepare_runtime_syncs_providers_and_injects_dedicated_egress(tmp_path: Path) -> None:
    clash = tmp_path / "clash"
    (clash / "proxy_providers").mkdir(parents=True)
    (clash / "ruleset").mkdir(parents=True)
    (clash / "proxy_providers" / "broker-BoostNet.yaml").write_text(
        "proxies: []\n", encoding="utf-8"
    )
    (clash / "ruleset" / "github.mrs").write_bytes(b"ruleset-bytes")
    (clash / "clash-verge.yaml").write_text(
        yaml.safe_dump(
            {
                "mixed-port": 7897,
                "proxies": [
                    {"name": "🇭🇰 香港 01", "type": "ss"},
                    {"name": "剩余流量：100GB", "type": "ss"},
                ],
                "proxy-providers": {
                    "BoostNet": {"type": "file", "path": "./proxy_providers/broker-BoostNet.yaml"}
                },
                "proxy-groups": [
                    {"name": "🚀 节点选择", "type": "select", "proxies": ["DIRECT"]},
                ],
                "dns": {
                    "enable": True,
                    "enhanced-mode": "fake-ip",
                    "nameserver": ["https://doh.pub/dns-query"],
                },
                "rules": ["RULE-SET,github,🚀 节点选择", "MATCH,🚀 节点选择"],
                "rule-providers": {
                    "github": {
                        "type": "http",
                        "path": "./ruleset/github.mrs",
                        "url": "https://raw.githubusercontent.com/example/github.mrs",
                    }
                },
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    manager = StickyProxyManager(
        runtime_dir=tmp_path / "runtime",
        clash_config_dir=clash,
        mihomo_executable=tmp_path / "mihomo.exe",
    )

    manager._prepare_runtime(clash / "clash-verge.yaml")

    copied_provider = (
        tmp_path / "runtime" / "sticky-proxy" / "proxy_providers" / "broker-BoostNet.yaml"
    )
    assert copied_provider.is_file()
    generated = yaml.safe_load(
        (tmp_path / "runtime" / "sticky-proxy" / "config.yaml").read_text(encoding="utf-8")
    )
    assert "rule-providers" not in generated
    assert generated["dns"]["enhanced-mode"] == "fake-ip"
    assert generated["dns"]["nameserver"] == ["https://doh.pub/dns-query"]
    assert generated["dns"]["proxy-server-nameserver"] == ["223.5.5.5", "119.29.29.29"]
    assert len(generated["proxy-groups"]) == 1
    egress = generated["proxy-groups"][0]
    assert egress["name"] == "OmniSearch-Egress"
    assert egress["type"] == "select"
    assert egress["proxies"] == ["🇭🇰 香港 01"]
    assert egress["use"] == ["BoostNet"]
    assert "剩余" in egress["exclude-filter"]
    assert generated["rules"] == [
        "IP-CIDR,127.0.0.0/8,DIRECT,no-resolve",
        "IP-CIDR6,::1/128,DIRECT,no-resolve",
        "MATCH,OmniSearch-Egress",
    ]
    picked = manager._pick_selector_group(
        {
            "TAGSS-Main": {"type": "Selector", "all": ["JP-1"]},
            "OmniSearch-Egress": {"type": "Selector", "all": ["🇭🇰 香港 01"]},
        }
    )
    assert picked == "OmniSearch-Egress"


def test_sticky_proxy_diagnostics_reports_selector_and_quarantine(
    tmp_path: Path, monkeypatch
) -> None:
    manager = StickyProxyManager(
        runtime_dir=tmp_path / "runtime",
        clash_config_dir=tmp_path / "clash",
        mihomo_executable=tmp_path / "mihomo.exe",
    )
    manager._quarantine_route("google", "JP-1")
    monkeypatch.setattr(manager, "_healthy", lambda: True)
    monkeypatch.setattr(
        manager,
        "_selector_snapshot",
        lambda: (
            {
                "OmniSearch-Egress": {"type": "Selector", "now": "HK-1", "all": ["HK-1", "JP-1"]},
                "HK-1": {"type": "Shadowsocks"},
                "JP-1": {"type": "Shadowsocks"},
            },
            "OmniSearch-Egress",
            {"type": "Selector", "now": "HK-1", "all": ["HK-1", "JP-1"]},
        ),
    )

    diag = manager.diagnostics()

    assert diag == {
        "enabled": True,
        "healthy": True,
        "proxy_port": 17897,
        "controller_port": 19097,
        "selector_group": "OmniSearch-Egress",
        "current_route": "HK-1",
        "candidate_count": 2,
        "quarantined_count": 1,
    }


def test_rotate_unlocked_prioritizes_lowest_latency_non_quarantined_nodes(
    tmp_path: Path, monkeypatch
) -> None:
    manager = StickyProxyManager(
        runtime_dir=tmp_path / "runtime",
        clash_config_dir=tmp_path / "clash",
        mihomo_executable=tmp_path / "mihomo.exe",
    )
    manager._quarantine_route("google", "quarantined-fast")
    monkeypatch.setattr(
        manager,
        "_selector_snapshot",
        lambda: (
            {
                "OmniSearch-Egress": {
                    "type": "Selector",
                    "now": "dead-node",
                    "all": ["dead-node", "slow-node", "quarantined-fast", "fastest-alive"],
                },
                "dead-node": {"type": "Shadowsocks"},
                "slow-node": {"type": "Shadowsocks"},
                "quarantined-fast": {"type": "Shadowsocks"},
                "fastest-alive": {"type": "Shadowsocks"},
            },
            "OmniSearch-Egress",
            {
                "type": "Selector",
                "now": "dead-node",
                "all": ["dead-node", "slow-node", "quarantined-fast", "fastest-alive"],
            },
        ),
    )
    selected_puts: list[str] = []

    class OkResponse:
        status_code = 204

        def raise_for_status(self) -> None:
            return None

    monkeypatch.setattr(
        "omnisearch.network.sticky_proxy.httpx.put",
        lambda _url, *, json, **_kwargs: selected_puts.append(json["name"]) or OkResponse(),
    )
    monkeypatch.setattr(manager, "_egress_healthy", lambda **_kwargs: True)
    monkeypatch.setattr(
        "omnisearch.network.sticky_proxy.fetch_group_delays",
        lambda _port, _group: {
            "quarantined-fast": 40,
            "fastest-alive": 80,
            "slow-node": 300,
        },
    )

    picked = manager._rotate_unlocked("google:access_denied")

    assert picked == "fastest-alive"
    assert selected_puts == ["fastest-alive"]

    selected_puts.clear()
    monkeypatch.setattr(
        "omnisearch.network.sticky_proxy.fetch_group_delays",
        lambda _port, _group: {},
    )
    picked_fallback = manager._rotate_unlocked()
    assert picked_fallback in {"slow-node", "quarantined-fast", "fastest-alive"}
    assert len(selected_puts) == 1


def test_ensure_rotates_healthy_instance_with_dead_egress_without_restarting(
    tmp_path: Path, monkeypatch
) -> None:
    clash = tmp_path / "clash"
    clash.mkdir()
    (clash / "clash-verge.yaml").write_text("proxies: []\n", encoding="utf-8")
    executable = tmp_path / "mihomo.exe"
    executable.touch()
    manager = StickyProxyManager(
        runtime_dir=tmp_path / "runtime",
        clash_config_dir=clash,
        mihomo_executable=executable,
    )
    events: list[str] = []
    monkeypatch.setattr(manager, "_healthy", lambda: True)
    monkeypatch.setattr(manager, "_egress_healthy", lambda **_kwargs: False)
    monkeypatch.setattr(manager, "_rotate_unlocked", lambda: events.append("rotate") or "node-ok")
    monkeypatch.setattr(manager, "_stop", lambda: events.append("stop"))
    monkeypatch.setattr(manager, "_start", lambda: events.append("start"))

    manager.ensure()

    assert events == ["rotate"]


def test_dedup_wraps_cross_region_failover_and_log_rotation(
    tmp_path: Path, monkeypatch
) -> None:
    from omnisearch.network.sticky_proxy_config import inject_dedicated_egress

    (tmp_path / "proxy_providers").mkdir()
    (tmp_path / "proxy_providers" / "p1.yaml").write_text(
        "proxies:\n- {name: '🇭🇰 HK-01', type: ss, server: 1.2.3.4, port: 443}\n", encoding="utf-8"
    )
    cfg = {
        "proxies": [
            {"name": "[HEALTHY:p1] 🇭🇰 HK-01", "type": "ss", "server": "1.2.3.4", "port": 443},
            {"name": "🇺🇸 US-01", "type": "ss", "server": "5.6.7.8", "port": 443},
        ],
        "proxy-providers": {"p1": {"type": "file", "path": "./proxy_providers/p1.yaml"}},
    }
    assert inject_dedicated_egress(cfg, clash_config_dir=tmp_path)
    assert cfg["proxy-groups"][0]["proxies"] == ["🇺🇸 US-01"]

    exe = tmp_path / "verge-mihomo.exe"
    exe.write_bytes(b"bin")
    mgr = StickyProxyManager(
        runtime_dir=tmp_path / "rt", clash_config_dir=tmp_path, mihomo_executable=exe
    )
    mgr._quarantine_route("google", "[HEALTHY:p1] 🇭🇰 HK-03")
    group = {
        "type": "Selector",
        "now": "[HEALTHY:p1] 🇭🇰 HK-01",
        "all": ["[HEALTHY:p1] 🇭🇰 HK-01", "[p1] 🇭🇰 HK-01", "[p1] 🇭🇰 HK-03", "🇭🇰 HK-02", "🇯🇵 JP-01"],
    }
    proxies = {"OmniSearch-Egress": group, "[p1] 🇭🇰 HK-03": {}, "🇭🇰 HK-02": {}, "🇯🇵 JP-01": {}}
    monkeypatch.setattr(mgr, "_selector_snapshot", lambda: (proxies, "OmniSearch-Egress", group))
    delays = {"[p1] 🇭🇰 HK-03": 20, "🇭🇰 HK-02": 30, "🇯🇵 JP-01": 90}
    monkeypatch.setattr("omnisearch.network.sticky_proxy.fetch_group_delays", lambda *_: delays)
    puts: list[str] = []
    ok = type("R", (), {"raise_for_status": lambda _s: None})()
    monkeypatch.setattr(
        "omnisearch.network.sticky_proxy.httpx.put",
        lambda _u, *, json, **_kw: puts.append(json["name"]) or ok,
    )
    monkeypatch.setattr(mgr, "_egress_healthy", lambda **_kw: True)
    assert mgr._rotate_unlocked("google:access_denied") == "🇯🇵 JP-01" and puts == ["🇯🇵 JP-01"]

    log_path = mgr.runtime_dir / "mihomo.log"
    log_path.write_bytes(b"x" * 1_048_577)
    proc = type("P", (), {"pid": 9})()
    monkeypatch.setattr("omnisearch.network.sticky_proxy.subprocess.Popen", lambda *a, **kw: proc)
    mgr._start()
    assert (mgr.runtime_dir / "mihomo.prev.log").stat().st_size == 1_048_577
    assert log_path.stat().st_size == 0


def test_provider_inventory_and_sync_block_path_escape_and_reparse(tmp_path: Path) -> None:
    from omnisearch.network.sticky_proxy_config import inject_dedicated_egress, sync_asset_dir

    outside = tmp_path / "outside.yaml"
    outside.write_text(
        "proxies:\n- {name: 'EscapeNode', type: ss, server: 10.9.9.9, port: 9999}\n",
        encoding="utf-8",
    )
    clash = tmp_path / "clash"
    (clash / "ruleset").mkdir(parents=True)
    cfg = {
        "proxies": [
            {"name": "[HEALTHY:evil] EscapeNode", "type": "ss", "server": "10.9.9.9", "port": 9999}
        ],
        "proxy-providers": {"evil": {"type": "file", "path": "../outside.yaml"}},
    }
    assert inject_dedicated_egress(cfg, clash_config_dir=clash)
    assert cfg["proxy-groups"][0]["proxies"] == ["[HEALTHY:evil] EscapeNode"]

    ext_rules = tmp_path / "ext_rules"
    ext_rules.mkdir()
    (ext_rules / "secret.yaml").write_text("payload: []\n", encoding="utf-8")
    link = clash / "ruleset" / "ext"
    if os.name == "nt":
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(ext_rules)],
            check=True,
            capture_output=True,
        )
    else:
        link.symlink_to(ext_rules, target_is_directory=True)
    try:
        sync_asset_dir(clash, tmp_path / "rt", "ruleset")
        assert not (tmp_path / "rt" / "ruleset" / "ext").exists()
    finally:
        if os.name == "nt":
            link.rmdir()
        else:
            link.unlink()
