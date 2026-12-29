import importlib
import sys
import types
from pathlib import Path
from unittest import mock

import numpy as np
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
CONF_DIR = REPO_ROOT / "squid_ssa_char" / "conf_files"


def _load_modules_with_mock_hardware():
    """Import hardware-dependent modules using lightweight in-memory stubs."""
    stub_modules = {}

    if "IPython" not in sys.modules:
        ipython_mod = types.ModuleType("IPython")
        ipython_mod.embed = mock.MagicMock()
        ipython_mod.start_ipython = mock.MagicMock()
        stub_modules["IPython"] = ipython_mod

    named_serial_mod = types.ModuleType("named_serial")
    named_serial_mod.Serial = mock.MagicMock()
    stub_modules["named_serial"] = named_serial_mod

    instruments_mod = types.ModuleType("instruments")
    bluebox_mod = types.ModuleType("instruments.bluebox")

    class FakeBlueBox:
        def __init__(self, port="tower", version="tower", address=0, channel=0, shared=True):
            self.port = port
            self.version = version
            self.address = address
            self.channel = channel
            self.shared = shared
            self.writes = []

        def setVoltDACUnits(self, value):
            self.writes.append((self.address, self.channel, value))

    bluebox_mod.BlueBox = FakeBlueBox
    instruments_mod.bluebox = bluebox_mod
    stub_modules["instruments"] = instruments_mod
    stub_modules["instruments.bluebox"] = bluebox_mod

    nasa_client_mod = types.ModuleType("nasa_client")
    easy_client_mod = types.ModuleType("nasa_client.easyClient")
    easy_client_mod.EasyClient = mock.MagicMock()
    nasa_client_mod.easyClient = easy_client_mod
    stub_modules["nasa_client"] = nasa_client_mod
    stub_modules["nasa_client.easyClient"] = easy_client_mod

    return stub_modules


@pytest.fixture
def ssa_modules(monkeypatch):
    stubs = _load_modules_with_mock_hardware()
    for name, mod in stubs.items():
        monkeypatch.setitem(sys.modules, name, mod)
    for mod_name in [
        "squid_ssa_char.modules.load_conf_yaml",
        "squid_ssa_char.modules.daq",
        "squid_ssa_char.modules.towerchannel",
        "squid_ssa_char.modules.ssa_data_class",
        "squid_ssa_char.scripts.SSA_data_collection",
    ]:
        monkeypatch.delitem(sys.modules, mod_name, raising=False)
    monkeypatch.syspath_prepend(str(REPO_ROOT))
    load_conf_yaml = importlib.import_module("squid_ssa_char.modules.load_conf_yaml")
    daq_mod = importlib.import_module("squid_ssa_char.modules.daq")
    ssa_mod = importlib.import_module("squid_ssa_char.scripts.SSA_data_collection")
    return load_conf_yaml, daq_mod, ssa_mod


def _make_fake_hardware_data(ncol=8, nrow=4, npts=64, active_cols=(5, 6, 7)):
    """Generate synthetic TDM array where only active_cols have a triangle wave on FB."""
    data = np.zeros((ncol, nrow, npts, 2), dtype=float)
    half = npts // 2
    tri = np.concatenate([np.linspace(0.0, 100.0, half), np.linspace(100.0, 0.0, npts - half)])
    tri_rolled = np.roll(tri, 7)
    for col in active_cols:
        for row in range(nrow):
            data[col, row, :, 1] = tri_rolled
            # Deterministic error signal scaled by column index so tests verify indexing
            data[col, row, :, 0] = (col + 1) * np.sin(np.linspace(0, 4 * np.pi, npts)) + 10.0
    return data


def test_resolve_card_config_by_key_and_name(ssa_modules):
    load_conf_yaml, _, _ = ssa_modules
    with open(CONF_DIR / "system_config.yaml", "r") as f:
        sys_conf = yaml.safe_load(f)

    # Resolve by canonical key
    assert load_conf_yaml.resolve_card_config(sys_conf["tower"], "card0")["addr"] == 9
    assert load_conf_yaml.resolve_card_config(sys_conf["tower"], "card1")["addr"] == 12
    # Resolve by human-readable card name
    assert load_conf_yaml.resolve_card_config(sys_conf["tower"], "SSA_BiasCard")["addr"] == 9
    assert load_conf_yaml.resolve_card_config(sys_conf["tower"], "SSA_FB")["addr"] == 12
    assert load_conf_yaml.resolve_card_config(sys_conf["tower"], "SSA_IN")["addr"] == 14
    # Resolve crate cards by both key and unique name
    assert load_conf_yaml.resolve_card_config(sys_conf["crate"], "card4")["slot"] == 5
    assert load_conf_yaml.resolve_card_config(sys_conf["crate"], "DFBx2 3")["slot"] == 5

    # Unknown card raises KeyError
    with pytest.raises(KeyError):
        load_conf_yaml.resolve_card_config(sys_conf["tower"], "NoSuchCard")

    # Duplicate card names raise ValueError
    dup_section = {
        "card0": {"name": "DupCard", "addr": 1},
        "card1": {"name": "DupCard", "addr": 2},
    }
    with pytest.raises(ValueError, match="ambiguous"):
        load_conf_yaml.resolve_card_config(dup_section, "DupCard")


def test_default_system_config_resolves_all_col_map_entries(ssa_modules):
    load_conf_yaml, _, _ = ssa_modules
    with open(CONF_DIR / "system_config.yaml", "r") as f:
        sys_conf = yaml.safe_load(f)

    for col_name, mapping in sys_conf["col_map"].items():
        for role in ("SA_Bias", "SA_FB", "SA_Input"):
            card = load_conf_yaml.resolve_card_config(
                sys_conf["tower"], mapping[role]["tower_card"], section_name="tower"
            )
            assert "addr" in card, f"Failed resolving {col_name}.{role}"
        daq_card = load_conf_yaml.resolve_card_config(
            sys_conf["crate"], mapping["DAQ"]["card"], section_name="crate"
        )
        assert "slot" in daq_card


def test_daq_take_data_roll_subset_ignores_inactive_constant_fb(ssa_modules):
    _, daq_mod, _ = ssa_modules
    fake_client = mock.MagicMock()
    fake_client.ncol = 8
    fake_client.nrow = 4
    fake_client.getNewData.return_value = _make_fake_hardware_data(
        ncol=8, nrow=4, npts=64, active_cols=(5, 6, 7)
    )
    daq_mod.easyClient.EasyClient.return_value = fake_client

    # Default (all columns) raises FeedBackException on inactive column 0
    daq_all = daq_mod.Daq(tri_period=64, averages=2)
    with pytest.raises(daq_mod.Daq.FeedBackException, match="C=0"):
        daq_all.take_data_roll(avg_all_rows=True)

    # Subset [5, 6, 7] succeeds and rolls the selected columns to their minimum at index 0
    daq_sub = daq_mod.Daq(tri_period=64, averages=2, columns=[5, 6, 7])
    fb, err = daq_sub.take_average_data_roll(avg_all_rows=True)
    assert fb.shape == (8, 64)
    assert err.shape == (8, 64)
    for col in (5, 6, 7):
        assert fb[col].argmin() == 0

    # If a selected column itself has constant FB, FeedBackException is still raised
    bad_data = _make_fake_hardware_data(ncol=8, nrow=4, npts=64, active_cols=(5, 6))
    fake_client.getNewData.return_value = bad_data
    with pytest.raises(daq_mod.Daq.FeedBackException, match="C=7"):
        daq_sub.take_data_roll(avg_all_rows=True)

    # Out-of-range selected column raises IndexError
    daq_oob = daq_mod.Daq(tri_period=64, averages=1, columns=[9])
    with pytest.raises(IndexError):
        daq_oob.take_data_roll(avg_all_rows=True)


def test_ssa_subset_5_6_7_with_full_8_slot_config_and_card_names(ssa_modules, tmp_path):
    _, daq_mod, ssa_mod = ssa_modules

    with open(CONF_DIR / "system_config.yaml", "r") as f:
        sys_conf = yaml.safe_load(f)
    # Explicitly test tower card names across SA_Bias, SA_FB, SA_Input, and crate card name
    sys_conf["col_map"]["col5"]["SA_Bias"]["tower_card"] = "SSA_BiasCard"
    sys_conf["col_map"]["col5"]["SA_FB"]["tower_card"] = "SSA_FB"
    sys_conf["col_map"]["col5"]["SA_Input"]["tower_card"] = "SSA_IN"
    sys_conf["col_map"]["col6"]["DAQ"]["card"] = "DFBx2 3"
    sys_path = tmp_path / "system_config.yaml"
    sys_path.write_text(yaml.safe_dump(sys_conf))

    with open(CONF_DIR / "ssa_test_config.yaml", "r") as f:
        test_conf = yaml.safe_load(f)
    test_conf["test_globals"]["columns"] = [5, 6, 7]
    test_conf["test_globals"]["bias_change_wait_ms"] = 0
    test_conf["info"]["chip_flavor"] = [f"flav{i}" for i in range(8)]
    test_conf["info"]["SSA_type"] = [f"type{i}" for i in range(8)]
    test_conf["phase0_0"]["bias_sweep_npoints"] = 4
    test_conf["phase0_0"]["bias_change_wait_ms"] = 0
    test_conf["phase0_0"]["n_avg"] = 1
    test_conf["phase0_0"]["crate"]["tri_steps"] = 5
    test_conf["phase0_0"]["crate"]["tri_dwell"] = 0
    test_conf["phase0_1"]["bias_change_wait_ms"] = 0
    test_conf["phase0_1"]["n_avg"] = 1
    test_conf["phase0_1"]["crate"]["tri_steps"] = 5
    test_conf["phase0_1"]["crate"]["tri_dwell"] = 0
    test_conf["phase1_0"]["bias_change_wait_ms"] = 0
    test_conf["phase1_0"]["n_avg"] = 1
    test_conf["phase1_0"]["crate"]["tri_steps"] = 5
    test_conf["phase1_0"]["crate"]["tri_dwell"] = 0
    test_path = tmp_path / "ssa_test_config.yaml"
    test_path.write_text(yaml.safe_dump(test_conf))

    fake_client = mock.MagicMock()
    fake_client.ncol = 8
    fake_client.nrow = 4
    fake_client.getNewData.side_effect = lambda minimumNumPoints=64, exactNumPoints=True: _make_fake_hardware_data(
        ncol=8, nrow=4, npts=minimumNumPoints, active_cols=(5, 6, 7)
    )
    daq_mod.easyClient.EasyClient.return_value = fake_client

    ssa = ssa_mod.SSA(str(sys_path), str(test_path), verbosity=0)

    assert ssa.sel_col == [5, 6, 7]
    assert ssa.ncol == 3
    assert len(ssa.data) == 3
    assert [d.sys.channel_num for d in ssa.data] == [5, 6, 7]
    # Full 8-slot metadata lists must index slots 5, 6, and 7
    assert [d.chip_id for d in ssa.data] == ["w00_r02_c04", "w00_r05_c06", "w00_r22_c00"]
    assert [d.chip_flavor for d in ssa.data] == ["flav5", "flav6", "flav7"]
    assert [d.SSA_type for d in ssa.data] == ["type5", "type6", "type7"]
    assert ssa.data[0].file_name.startswith("w00_r02_c04_")
    assert ssa.data[0].file_name.endswith("_chan05")
    # Card parameters resolved through names and nbits not overwritten by dac_gain
    assert ssa.data[0].sys.amp_bias_r == 14500
    assert ssa.data[0].sys.fb_bias_r == 5100
    assert ssa.data[0].sys.fb_dac_nbits == 14
    assert ssa.data[0].sys.fb_dac_gain == 1
    assert ssa.data[0].sys.in_bias_r == 2000
    assert ssa.data[0].sys.in_dac_nbits == 14
    assert ssa.data[0].sys.in_dac_gain == 1

    # Voltage bias writes target physical tower channels 5, 6, and 7 at card0 addr 9
    ssa.zero_everything()
    assert ssa.tower.bluebox.writes == [(9, 5, 0), (9, 6, 0), (9, 7, 0)]

    # End-to-end collection phases succeed for subset [5, 6, 7]
    call_counter = {"n": 0}

    def _sweep_data(minimumNumPoints=64, exactNumPoints=True):
        call_counter["n"] += 1
        d = _make_fake_hardware_data(ncol=8, nrow=4, npts=minimumNumPoints, active_cols=(5, 6, 7))
        # Model a realistic SQUID modulation curve peaking at sweep point 2 (call 4) then rolling off
        scales = {1: 0.05, 2: 0.05, 3: 2.0, 4: 5.0, 5: 3.0}
        scale = scales.get(call_counter["n"], 5.0)
        for col in (5, 6, 7):
            d[col, :, :, 0] = 10.0 + scale * (col + 1) * np.sin(np.linspace(0, 4 * np.pi, minimumNumPoints))
        return d

    fake_client.getNewData.side_effect = _sweep_data
    ssa.phase0_0()
    ssa.phase0_1()
    ssa.phase1_0()
    assert ssa.data[0].phase0_0_vphis.shape == (4, 64)
    assert ssa.data[0].dac_ic_max > 0
    assert ssa.data[0].phase0_1_icmax_vphi.shape == (64,)
    assert ssa.data[2].phase1_0_icmax_vphi.shape == (64,)
    # Verify distinct per-column error amplitudes were captured from indices 5, 6, and 7
    assert np.max(ssa.data[2].phase0_1_icmax_vphi) > np.max(ssa.data[0].phase0_1_icmax_vphi)


def test_ssa_subset_with_dict_mapped_metadata(ssa_modules, tmp_path):
    _, daq_mod, ssa_mod = ssa_modules

    with open(CONF_DIR / "ssa_test_config.yaml", "r") as f:
        test_conf = yaml.safe_load(f)
    test_conf["test_globals"]["columns"] = [2, 5, 7]
    test_conf["info"]["chip_ids"] = {2: "chip_c2", 5: "chip_c5", 7: "chip_c7"}
    test_path = tmp_path / "ssa_test_config.yaml"
    test_path.write_text(yaml.safe_dump(test_conf))

    fake_client = mock.MagicMock()
    fake_client.ncol = 8
    fake_client.nrow = 4
    daq_mod.easyClient.EasyClient.return_value = fake_client

    ssa = ssa_mod.SSA(str(CONF_DIR / "system_config.yaml"), str(test_path), verbosity=0)
    assert [d.chip_id for d in ssa.data] == ["chip_c2", "chip_c5", "chip_c7"]
    assert [d.sys.channel_num for d in ssa.data] == [2, 5, 7]


def test_ssa_subset_5_6_7_with_compact_3_element_chip_ids(ssa_modules, tmp_path):
    _, daq_mod, ssa_mod = ssa_modules

    with open(CONF_DIR / "ssa_test_config.yaml", "r") as f:
        test_conf = yaml.safe_load(f)
    test_conf["test_globals"]["columns"] = [5, 6, 7]
    test_conf["info"]["chip_ids"] = ["chip_slot5", "chip_slot6", "chip_slot7"]
    test_path = tmp_path / "ssa_test_config.yaml"
    test_path.write_text(yaml.safe_dump(test_conf))

    fake_client = mock.MagicMock()
    fake_client.ncol = 8
    fake_client.nrow = 4
    daq_mod.easyClient.EasyClient.return_value = fake_client

    ssa = ssa_mod.SSA(str(CONF_DIR / "system_config.yaml"), str(test_path), verbosity=0)
    assert [d.chip_id for d in ssa.data] == ["chip_slot5", "chip_slot6", "chip_slot7"]
    assert [d.sys.channel_num for d in ssa.data] == [5, 6, 7]
    # Optional chip_flavor and SSA_type default to empty strings when omitted from config
    assert [d.chip_flavor for d in ssa.data] == ["", "", ""]
    assert [d.SSA_type for d in ssa.data] == ["", "", ""]


def test_ssa_rejects_invalid_or_duplicate_columns(ssa_modules, tmp_path):
    _, _, ssa_mod = ssa_modules
    with open(CONF_DIR / "ssa_test_config.yaml", "r") as f:
        base_conf = yaml.safe_load(f)

    for bad_cols, exc_type in [([], ValueError), ([5, 5], ValueError), ([9], KeyError)]:
        cfg = dict(base_conf)
        cfg["test_globals"] = dict(base_conf["test_globals"], columns=bad_cols)
        p = tmp_path / f"bad_{len(bad_cols)}_{bad_cols[0] if bad_cols else 'empty'}.yaml"
        p.write_text(yaml.safe_dump(cfg))
        with pytest.raises(exc_type):
            ssa_mod.SSA(str(CONF_DIR / "system_config.yaml"), str(p), verbosity=0)
