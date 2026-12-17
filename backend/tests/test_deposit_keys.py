"""HD deposit-address derivation, without the crypto libraries installed.

The derivation itself is the libraries' job; what this module owns is the
refusals — auto-generate off, unsupported chain, nonsense index, and a mnemonic
that fails its BIP39 checksum. A typo there derives a perfectly valid-looking
tree that nobody can ever restore, and the mistake only surfaces when someone
tries to sweep funds sent to it.
"""
from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services import deposit_keys as dk  # noqa: E402

VALID = "abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon about"


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(dk.settings, "DEPOSIT_AUTO_GENERATE", True, raising=False)
    monkeypatch.setattr(dk.settings, "DEPOSIT_HD_MNEMONIC", VALID, raising=False)
    return VALID


@pytest.fixture
def fake_crypto(monkeypatch):
    """Stand-in for tronpy / mnemonic / bip32 / eth_account."""
    installed = {}

    mnemonic_mod = types.ModuleType("mnemonic")

    class Mnemonic:
        def __init__(self, language="english"):
            self.language = language
            self.checked = []

        def check(self, phrase):
            self.checked.append(phrase)
            return not phrase.endswith("abandon")  # the "typo" fixture ends badly

        def to_seed(self, phrase):
            return b"seed-for-" + phrase.encode()

    mnemonic_mod.Mnemonic = Mnemonic
    installed["mnemonic"] = mnemonic_mod

    bip32_mod = types.ModuleType("bip32")

    class BIP32:
        @classmethod
        def from_seed(cls, seed):
            return cls()

        def get_privkey_from_path(self, path):
            return b"privkey:" + path.encode()

    bip32_mod.BIP32 = BIP32
    installed["bip32"] = bip32_mod

    tronpy_mod = types.ModuleType("tronpy")
    keys_mod = types.ModuleType("tronpy.keys")

    class _Public:
        def to_base58check_address(self):
            return "TDerivedAddress"

    class PrivateKey:
        def __init__(self, raw):
            self.raw = raw
            self.public_key = _Public()

    keys_mod.PrivateKey = PrivateKey
    tronpy_mod.keys = keys_mod
    installed["tronpy"] = tronpy_mod
    installed["tronpy.keys"] = keys_mod

    eth_mod = types.ModuleType("eth_account")

    class Account:
        calls = []

        @staticmethod
        def enable_unaudited_hdwallet_features():
            Account.calls.append("enabled")

        @staticmethod
        def from_mnemonic(phrase, account_path):
            Account.calls.append(account_path)
            if phrase.endswith("abandon"):
                raise ValueError("Invalid mnemonic words")
            return types.SimpleNamespace(address="0xDerivedAddress")

    eth_mod.Account = Account
    installed["eth_account"] = eth_mod

    for name, mod in installed.items():
        monkeypatch.setitem(sys.modules, name, mod)
    return installed


# ───────────────────────────── configuration gate ─────────────────────────────

def test_auto_generate_is_off_without_the_flag(monkeypatch):
    monkeypatch.setattr(dk.settings, "DEPOSIT_AUTO_GENERATE", False, raising=False)
    monkeypatch.setattr(dk.settings, "DEPOSIT_HD_MNEMONIC", VALID, raising=False)

    assert dk.can_auto_generate() is False
    with pytest.raises(dk.DepositKeyError, match="Auto-generate off"):
        dk.generate_next_address("TRON", 0)


def test_auto_generate_is_off_without_a_mnemonic(monkeypatch):
    monkeypatch.setattr(dk.settings, "DEPOSIT_AUTO_GENERATE", True, raising=False)
    monkeypatch.setattr(dk.settings, "DEPOSIT_HD_MNEMONIC", "   ", raising=False)

    assert dk.can_auto_generate() is False


def test_auto_generate_is_on_with_flag_and_mnemonic(configured):
    assert dk.can_auto_generate() is True


def test_an_unsupported_chain_is_refused(configured):
    with pytest.raises(dk.DepositKeyError, match="Unsupported chain"):
        dk.generate_next_address("DOGE", 0)


@pytest.mark.parametrize("bad_index", [-1, 1.5, "0", None])
def test_a_nonsense_index_is_refused(configured, bad_index):
    with pytest.raises(dk.DepositKeyError, match="Invalid HD index"):
        dk.generate_next_address("ETH", bad_index)


# ───────────────────────────── TRON path ─────────────────────────────

def test_tron_derivation_uses_the_bip44_path(configured, fake_crypto):
    result = dk.generate_next_address("tron", 7)

    assert result == {"address": "TDerivedAddress", "index": 7, "chain": "TRON",
                      "path": "m/44'/195'/0'/0/7"}


def test_tron_refuses_a_mnemonic_that_fails_its_checksum(configured, fake_crypto, monkeypatch):
    monkeypatch.setattr(dk.settings, "DEPOSIT_HD_MNEMONIC",
                        "abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon",
                        raising=False)

    with pytest.raises(dk.DepositKeyError, match="checksum failed"):
        dk.generate_next_address("TRON", 0)


def test_tron_explains_which_packages_are_missing(configured, monkeypatch):
    real_import = __import__

    def no_tronpy(name, *a, **kw):
        if name.startswith("tronpy"):
            raise ImportError("No module named 'tronpy'")
        return real_import(name, *a, **kw)

    monkeypatch.setattr("builtins.__import__", no_tronpy)
    monkeypatch.delitem(sys.modules, "tronpy", raising=False)

    with pytest.raises(dk.DepositKeyError, match="pip install tronpy"):
        dk._derive_tron(VALID, 0)


# ───────────────────────────── ETH path ─────────────────────────────

def test_eth_derivation_uses_the_bip44_path(configured, fake_crypto):
    result = dk.generate_next_address("ETH", 3)

    assert result == {"address": "0xDerivedAddress", "index": 3, "chain": "ETH",
                      "path": "m/44'/60'/0'/0/3"}
    assert "enabled" in fake_crypto["eth_account"].Account.calls


def test_eth_translates_a_bad_mnemonic_into_our_error(configured, fake_crypto, monkeypatch):
    monkeypatch.setattr(dk.settings, "DEPOSIT_HD_MNEMONIC",
                        "abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon",
                        raising=False)

    with pytest.raises(dk.DepositKeyError, match="Invalid BIP39 mnemonic"):
        dk.generate_next_address("ETH", 0)


def test_eth_explains_a_missing_package(configured, monkeypatch, fake_crypto):
    monkeypatch.delitem(sys.modules, "eth_account", raising=False)
    real_import = __import__

    def no_eth(name, *a, **kw):
        if name == "eth_account":
            raise ImportError("No module named 'eth_account'")
        return real_import(name, *a, **kw)

    monkeypatch.setattr("builtins.__import__", no_eth)

    with pytest.raises(dk.DepositKeyError, match="eth-account"):
        dk._derive_eth(VALID, 0)


def test_the_module_never_stores_a_private_key():
    """Only public addresses leave this module; signing stays outside."""
    source = Path(dk.__file__).read_text(encoding="utf-8")

    for forbidden in ("private_key=", "save_key", "export"):  # no persistence hooks
        assert forbidden not in source
    assert "to_base58check_address" in source  # addresses, not keys
