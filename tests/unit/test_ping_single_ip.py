"""Unit tests for ping_single_ip() in netbox_ping/utils.py.

ping_single_ip() is the shared code path behind the "Ping Now" button,
SingleIPPingJob and the ``ping-results/ping-now/`` API action. The NetBox
models it imports lazily are replaced with fakes via sys.modules, and
ping_host / the SSH helpers are mocked — no database, no real pings.
"""

import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from netbox_ping import utils
from netbox_ping.utils import JumpHostUnavailable, ping_single_ip


def _settings(**overrides):
    values = {
        "ping_count": 3,
        "ping_timeout": 2,
        "perform_dns_lookup": False,
        "dns_sync_to_netbox": False,
        "get_dns_servers": list,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _ip(pk=7, address="10.0.0.5", dns_name=""):
    return SimpleNamespace(
        pk=pk,
        address=SimpleNamespace(ip=address),
        vrf=None,
        dns_name=dns_name,
        save=MagicMock(),
    )


@pytest.fixture
def fake_env():
    """Install fake netbox_ping.models / netbox_ping.jobs / ipam.models."""
    models = ModuleType("netbox_ping.models")
    models.PluginSettings = MagicMock()
    models.PingResult = MagicMock()
    models.PingResult.objects.filter.return_value.first.return_value = None
    saved = SimpleNamespace(is_reachable=None, response_time_ms=None)
    models.PingResult.objects.update_or_create.return_value = (saved, True)
    models.PingHistory = MagicMock()
    models.DnsHistory = MagicMock()
    models.ScanEvent = MagicMock()

    jobs = ModuleType("netbox_ping.jobs")
    jobs._resolve_jumphost = MagicMock(return_value=(None, True))

    ipam_models = ModuleType("ipam.models")
    ipam_models.Prefix = MagicMock()

    with patch.dict(sys.modules, {
        "netbox_ping.models": models,
        "netbox_ping.jobs": jobs,
        "ipam.models": ipam_models,
    }):
        yield SimpleNamespace(models=models, jobs=jobs, saved=saved)


def _ping_ok(rtt=1.5):
    return {"is_reachable": True, "response_time_ms": rtt}


def test_local_ping_uses_configured_count_and_timeout(fake_env):
    with patch.object(utils, "ping_host", return_value=_ping_ok()) as ping:
        result = ping_single_ip(_ip(), settings=_settings())

    assert result is fake_env.saved
    ping.assert_called_once_with(
        "10.0.0.5", count=3, timeout=2, ssh_socket=None, ssh_target=None,
    )
    defaults = fake_env.models.PingResult.objects.update_or_create.call_args.kwargs["defaults"]
    assert defaults["is_reachable"] is True
    assert defaults["response_time_ms"] == 1.5
    fake_env.models.PingHistory.objects.create.assert_called_once()


def test_jumphost_is_used_when_configured(fake_env):
    """Regression for #41: Ping Now must go through the default jumphost."""
    jumphost = SimpleNamespace(pk=3, username="probe", host="jump.example")
    fake_env.jobs._resolve_jumphost.return_value = (jumphost, False)

    with patch.object(utils, "_start_ssh_master") as start, \
         patch.object(utils, "_stop_ssh_master") as stop, \
         patch.object(utils, "ping_host", return_value=_ping_ok()) as ping:
        ping_single_ip(_ip(), settings=_settings())

    start.assert_called_once()
    stop.assert_called_once()
    kwargs = ping.call_args.kwargs
    assert kwargs["ssh_target"] == "probe@jump.example"
    assert kwargs["ssh_socket"] == start.call_args.args[1]


def test_unreachable_jumphost_without_fallback_raises(fake_env):
    jumphost = SimpleNamespace(pk=3, username="probe", host="jump.example")
    fake_env.jobs._resolve_jumphost.return_value = (jumphost, False)

    with patch.object(utils, "_start_ssh_master", side_effect=OSError("refused")), \
         patch.object(utils, "ping_host") as ping, \
         pytest.raises(JumpHostUnavailable):
        ping_single_ip(_ip(), settings=_settings())

    ping.assert_not_called()
    fake_env.models.PingHistory.objects.create.assert_not_called()


def test_unreachable_jumphost_with_fallback_pings_locally(fake_env):
    jumphost = SimpleNamespace(pk=3, username="probe", host="jump.example")
    fake_env.jobs._resolve_jumphost.return_value = (jumphost, True)

    with patch.object(utils, "_start_ssh_master", side_effect=OSError("refused")), \
         patch.object(utils, "_stop_ssh_master") as stop, \
         patch.object(utils, "ping_host", return_value=_ping_ok()) as ping:
        ping_single_ip(_ip(), settings=_settings())

    assert ping.call_args.kwargs["ssh_target"] is None
    stop.assert_not_called()


def test_state_change_creates_scan_event(fake_env):
    """The button now emits digest events too (it used to skip them)."""
    previous = SimpleNamespace(
        is_skipped=False, is_reachable=True, response_time_ms=0.9,
        dns_name="host.example", last_seen="earlier",
    )
    fake_env.models.PingResult.objects.filter.return_value.first.return_value = previous

    down = {"is_reachable": False, "response_time_ms": None}
    with patch.object(utils, "ping_host", return_value=down):
        ping_single_ip(_ip(), settings=_settings())

    event = fake_env.models.ScanEvent.objects.create.call_args.kwargs
    assert event["event_type"] == "ip_went_down"
    defaults = fake_env.models.PingResult.objects.update_or_create.call_args.kwargs["defaults"]
    assert defaults["last_seen"] == "earlier"
    assert defaults["dns_name"] == "host.example"


def test_most_specific_containing_prefix_picks_jumphost(fake_env):
    """The per-prefix jumphost comes from the longest matching prefix."""
    p16 = SimpleNamespace(prefix=SimpleNamespace(prefixlen=16))
    p24 = SimpleNamespace(prefix=SimpleNamespace(prefixlen=24))
    prefix_model = sys.modules["ipam.models"].Prefix
    prefix_model.objects.filter.return_value = [p16, p24]

    with patch.object(utils, "ping_host", return_value=_ping_ok()):
        ping_single_ip(_ip(), settings=_settings())

    assert fake_env.jobs._resolve_jumphost.call_args.args[0] is p24
