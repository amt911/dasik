"""Every feature must survive a round trip through `dasik sync`.

The mirror of `test_feature_detectability.py`: a feature `apply` converges but
`sync` cannot read back is a one-way street — capture a machine, re-apply the
captured config, and the feature silently disappears. Worse, the ones that ride
another domain (`sysrq` as a kernel parameter, `cpu` as a parameter plus a unit
plus a file) come back as hand-set noise instead of as their block, so the
config no longer says *why* the machine is that way.

Asserted per feature, end to end through the real registry: a machine carrying
it captures the declaration, a machine without it captures nothing (rather than
a false one), and re-planning the captured config proposes no change.
"""
import json

from unittest.mock import MagicMock, patch

import pytest

from dasik.lib.actions.action_context import ActionContext
from dasik.lib.actions.action_registry import get_default_registry
from dasik.lib.actions.bootloader_action import BootloaderAction
from dasik.lib.actions.actions_handler_v2 import setup_actions
from dasik.lib.actions.kernel_cmdline_action import KernelCmdlineAction
from dasik.lib.actions.systemd_conf_action import OomdAction
from dasik.lib.expand import expand_config, subtract_contributions
from dasik.lib.models.json_model import JsonModel
from dasik.lib.reconciler.reconciler import Reconciler
from dasik.lib.target.target import Target

_ENTRY = ("root=/dev/mapper/cryptroot rw amd_pstate=active "
          "sysrq_always_enabled=1 resume=/dev/mapper/cryptswap quiet splash")


def _machine(tmp_path, entry=_ENTRY, reflector=True, governor=True, sudoers=True,
             plymouth=True, libvirt_autostart=True):
    """A fake target root carrying (some of) the block-A/B features."""
    (tmp_path / "boot/loader/entries").mkdir(parents=True)
    (tmp_path / "boot/loader/loader.conf").write_text("default arch\n")
    (tmp_path / "boot/loader/entries/arch.conf").write_text(
        f"title Arch\noptions {entry}\n")
    if reflector:
        (tmp_path / "etc/xdg/reflector").mkdir(parents=True)
        (tmp_path / "etc/xdg/reflector/reflector.conf").write_text(
            "# Managed by dasik\n--country ES\n--protocol https\n"
            "--latest 20\n--sort rate\n--save /etc/pacman.d/mirrorlist\n")
    if governor:
        (tmp_path / "etc/default").mkdir(parents=True, exist_ok=True)
        (tmp_path / "etc/default/cpupower").write_text('governor="performance"\n')
    if sudoers:
        (tmp_path / "etc/sudoers.d").mkdir(parents=True, exist_ok=True)
        (tmp_path / "etc/sudoers.d/10-dasik").write_text(
            "# Managed by dasik\n%wheel ALL=(ALL:ALL) ALL\n")
    if libvirt_autostart:
        networks = tmp_path / "etc/libvirt/qemu/networks"
        (networks / "autostart").mkdir(parents=True, exist_ok=True)
        (networks / "default.xml").write_text("<network><name>default</name></network>\n")
        # Absolute, the way virsh writes it — so inside this scratch root it
        # dangles, and only `islink` sees it.
        (networks / "autostart/default.xml").symlink_to(
            "/etc/libvirt/qemu/networks/default.xml")
    if plymouth:
        (tmp_path / "usr/bin").mkdir(parents=True, exist_ok=True)
        (tmp_path / "usr/bin/plymouthd").write_text("")
        (tmp_path / "etc/plymouth").mkdir(parents=True, exist_ok=True)
        (tmp_path / "etc/plymouth/plymouthd.conf").write_text(
            "# Managed by dasik\n[Daemon]\nTheme=bgrt\n")
    return tmp_path


def _synced(tmp_path, seed=None):
    """What `dasik sync` would write, for a target rooted at *tmp_path*.

    Mirrors _cmd_sync: reconcile, subtract what the toggles contribute, drop
    newly-added empty keys. Per-action failures (no arch-chroot for a fake
    root) are isolated by the Reconciler, exactly as in a real run.
    """
    seed = dict(seed or {"bootloader": "sd-boot"})
    setup_actions()
    target = Target(root=str(tmp_path))
    reconciler = Reconciler(config=seed, target=target, manifest=None,
                            action_metas=get_default_registry().get_all_actions())
    new_config, _manifest = reconciler.sync()
    new_config = subtract_contributions(new_config, seed)
    return {k: v for k, v in new_config.items() if k in seed or v}


# --- captured on a machine that has the feature ---------------------------- #

@pytest.mark.parametrize("key,expected", [
    ("sysrq", True),
    ("cpu", {"scaling_driver": "amd_pstate", "mode": "active",
             "power_profiles_daemon": True, "governor": "performance"}),
    ("reflector", {"countries": ["ES"], "protocols": ["https"], "latest": 20,
                   "sort": "rate", "save": "/etc/pacman.d/mirrorlist"}),
    ("sudo", {"wheel": True, "nopasswd": False, "rules": []}),
    ("plymouth", {"theme": "bgrt"}),
    ("kvm", {"default_network": True}),
])
def test_sync_captures_the_feature(tmp_path, key, expected):
    captured = _synced(_machine(tmp_path))

    assert captured.get(key) == expected


def test_sync_leaves_the_derived_parameters_out_of_kernel_cmdline(tmp_path):
    """Captured as blocks, not as hand-set parameters — otherwise the same
    policy is declared twice and `cpu`/`sysrq` never appear."""
    captured = _synced(_machine(tmp_path))

    assert "amd_pstate=active" not in captured["kernel_cmdline"]
    assert "sysrq_always_enabled=1" not in captured["kernel_cmdline"]
    # `splash` too: the machine has plymouth, so the block owns the parameter.
    assert "splash" not in captured["kernel_cmdline"]
    # …while what somebody really set by hand survives.
    assert "resume=/dev/mapper/cryptswap" in captured["kernel_cmdline"]
    assert "quiet" in captured["kernel_cmdline"]


# --- NOT invented on a machine that lacks it ------------------------------- #

def test_sync_does_not_invent_features_the_machine_lacks(tmp_path):
    bare = _machine(tmp_path, entry="root=LABEL=root rw quiet",
                    reflector=False, governor=False, sudoers=False, plymouth=False,
                    libvirt_autostart=False)

    captured = _synced(bare)

    assert captured.get("sysrq") is None      # flag cleared, dropped as empty
    assert "cpu" not in captured
    assert "reflector" not in captured
    assert "sudo" not in captured
    assert "plymouth" not in captured
    assert "kvm" not in captured


def test_a_splash_nobody_owns_survives_as_a_plain_parameter(tmp_path):
    """No plymouth on the machine ⇒ `splash` is somebody else's parameter, and
    a capture that swallowed it would silently drop it on the next apply."""
    bare = _machine(tmp_path, entry="root=LABEL=root rw splash",
                    reflector=False, governor=False, sudoers=False, plymouth=False,
                    libvirt_autostart=False)

    captured = _synced(bare)

    assert "splash" in captured["kernel_cmdline"]
    assert "plymouth" not in captured


def test_sync_clears_a_flag_the_machine_does_not_carry(tmp_path):
    """A seed that declares sysrq against a machine without it captures False —
    sync reports reality, it does not preserve the declaration."""
    bare = _machine(tmp_path, entry="root=LABEL=root rw quiet",
                    reflector=False, governor=False, sudoers=False, plymouth=False,
                    libvirt_autostart=False)

    captured = _synced(bare, seed={"bootloader": "sd-boot", "sysrq": True})

    assert captured["sysrq"] is False


# --- the captured config is usable ----------------------------------------- #

def test_the_captured_config_validates(tmp_path):
    JsonModel.model_validate(_synced(_machine(tmp_path)))


def test_the_captured_config_is_json_serializable(tmp_path):
    json.dumps(_synced(_machine(tmp_path)))


def test_replanning_the_captured_config_is_a_no_op(tmp_path):
    """sync → plan must be silent: capturing a machine and re-planning it is
    the round trip that proves the block reproduces the parameter it came
    from."""
    machine = _machine(tmp_path)
    captured = _synced(machine)

    action = KernelCmdlineAction(captured, ActionContext(target=Target(root=str(machine))))

    assert action.plan(managed=[]) == []


# --- pendrive LUKS keyfile ------------------------------------------------- #
#
# The end-to-end `_synced` harness cannot reach this one: the capture keys off
# the volume's real LUKS UUID, which comes from `cryptsetup` on a live machine.
# So the machine is faked at that boundary instead — everything above it (the
# parsing, the subtraction, the re-plan) is the real code.

_DISKS_SEED = {"disks": [{
    "device": "/dev/vda", "partition_table": "gpt", "wipe_disk": True,
    "partitions": [
        {"label": "boot", "size": "512MiB", "filesystem": "fat32",
         "partition_type": "esp", "mountpoint": "/boot"},
        {"label": "root", "size": "rest", "filesystem": "ext4", "mountpoint": "/",
         "encrypt": True, "luks_name": "cryptroot", "luks_password": "pw"},
    ]}]}


def _captured_partition(cmdline, fstype=b"vfat\n"):
    from dasik.lib.actions.disk_partition_action import DiskPartitionAction

    def fake(cmd, args=None, *_rest, **_kw):
        if cmd == "lsblk":
            return MagicMock(stdout=fstype, returncode=0)
        if cmd == "cryptsetup" and args and args[0] == "status":
            return MagicMock(stdout=b"  device:  /dev/vda2\n", returncode=0)
        if cmd == "cryptsetup" and args and args[0] == "luksUUID":
            return MagicMock(stdout=b"THEUUID\n", returncode=0)
        return MagicMock(stdout=b"", returncode=0)

    action = DiskPartitionAction(_DISKS_SEED, ActionContext(target=Target(root="/")))
    with patch("dasik.lib.actions.disk_partition_action.Command.execute", side_effect=fake), \
         patch.object(DiskPartitionAction, "_kernel_cmdline_text", return_value=cmdline):
        frag = action.import_state(managed=[])
    return frag["disks"]["disks"][0]["partitions"][1]


def test_sync_captures_the_pendrive_unlock():
    part = _captured_partition("rd.luks.name=THEUUID=cryptroot "
                               "rd.luks.key=THEUUID=/keyfile:UUID=1234-ABCD "
                               "rd.luks.options=THEUUID=keyfile-timeout=10s")

    assert part["unlock_keyfile"] == "/keyfile"
    assert part["unlock_keydev"] == "UUID=1234-ABCD"
    assert part["unlock_keydev_fs"] == "vfat"
    # …and the timeout dasik re-derives is not ALSO captured as an option.
    assert part.get("luks_options", []) == []


def test_sync_does_not_invent_a_pendrive_unlock():
    part = _captured_partition("rd.luks.name=THEUUID=cryptroot root=/dev/mapper/cryptroot")

    assert part.get("unlock_keyfile") is None
    assert part.get("unlock_keydev") is None


def test_the_captured_pendrive_config_replans_to_nothing(tmp_path):
    """sync → plan must be silent: the captured fields have to re-derive the
    very parameters they were read from, `UUID=` prefix and timeout included."""
    part = _captured_partition("rd.luks.key=THEUUID=/keyfile:UUID=1234-ABCD "
                               "rd.luks.options=THEUUID=keyfile-timeout=10s")
    captured = {"bootloader": "sd-boot", "disks": {"disks": [
        {"device": "/dev/vda", "partitions": [part]}]}}
    JsonModel.model_validate(captured)          # the capture is a valid config

    # The capture also bakes in the volume's real header UUID, so the re-derived
    # parameters key off THAT, not the deterministic fallback.
    uuid = part["luks_uuid"]
    (tmp_path / "boot/loader/entries").mkdir(parents=True)
    (tmp_path / "boot/loader/loader.conf").write_text("default arch\n")
    (tmp_path / "boot/loader/entries/arch.conf").write_text(
        "title Arch\noptions "
        f"rd.luks.name={uuid}=cryptroot root=/dev/mapper/cryptroot rw "
        f"rd.luks.key={uuid}=/keyfile:UUID=1234-ABCD "
        f"rd.luks.options={uuid}=keyfile-timeout=10s\n")
    action = KernelCmdlineAction(expand_config(captured),
                                 ActionContext(target=Target(root=str(tmp_path))))

    assert action.plan(managed=[]) == []


def test_the_units_a_feature_brings_are_reproducible_from_the_capture(tmp_path):
    """reflector.timer / power-profiles-daemon.service / systemd-boot-update
    ride the systemd domain. What matters is that RE-APPLYING the capture
    enables them again — some arrive listed in `systemd`, and some (here
    systemd-boot-update, which `bootloader: sd-boot` derives) are deliberately
    subtracted from the list because the block re-derives them."""
    enabled = MagicMock(returncode=0, stdout=(
        b"power-profiles-daemon.service enabled\n"
        b"reflector.timer enabled\n"
        b"systemd-boot-update.service enabled\n"))
    with patch("dasik.lib.actions.systemd_action.Command.execute", return_value=enabled):
        captured = _synced(_machine(tmp_path))

    reapplied = expand_config(captured)["systemd"]["enable_units"]

    assert set(reapplied) >= {"power-profiles-daemon.service", "reflector.timer",
                              "systemd-boot-update.service"}


# --- root password --------------------------------------------------------- #

def _with_shadow(tmp_path, root_field):
    """A machine whose /etc/shadow gives root *root_field*."""
    machine = _machine(tmp_path)
    etc = machine / "etc"
    etc.mkdir(parents=True, exist_ok=True)
    (etc / "passwd").write_text("root:x:0:0::/root:/bin/bash\n")
    (etc / "group").write_text("wheel:x:998:\n")
    (etc / "shadow").write_text(f"root:{root_field}:19000:0:99999:7:::\n")
    return machine


def test_sync_captures_the_root_password(tmp_path):
    captured = _synced(_with_shadow(tmp_path, "$6$SET$h"))

    assert captured["users"] == [{"username": "root", "hashed_password": "$6$SET$h"}]


def test_sync_does_not_invent_a_root_password(tmp_path):
    """A locked root is not a password: capturing `!` would both describe a
    login the machine does not offer and fail the model's hash validator."""
    captured = _synced(_with_shadow(tmp_path, "!"))

    assert not captured.get("users")


def test_sync_clears_a_declared_root_password_the_machine_lacks(tmp_path):
    seed = {"bootloader": "sd-boot",
            "users": [{"username": "root", "hashed_password": "$6$GONE$h"}]}
    captured = _synced(_with_shadow(tmp_path, "!"), seed=seed)

    assert captured["users"] == []


def test_the_captured_root_password_config_validates(tmp_path):
    JsonModel.model_validate(_synced(_with_shadow(tmp_path, "$6$SET$h")))


# --- bootloader ------------------------------------------------------------ #

def _mark(machine, loader):
    if loader == "sd-boot":
        d = machine / "boot/EFI/systemd"
        d.mkdir(parents=True, exist_ok=True)
        (d / "systemd-bootx64.efi").write_text("")
    else:
        d = machine / "boot/grub"
        d.mkdir(parents=True, exist_ok=True)
        (d / "grub.cfg").write_text("")


def test_sync_captures_the_installed_bootloader_over_the_seed(tmp_path):
    machine = _machine(tmp_path)
    _mark(machine, "grub")

    assert _synced(machine, seed={"bootloader": "sd-boot"})["bootloader"] == "grub"


def test_replanning_the_captured_bootloader_is_a_no_op(tmp_path):
    """The round trip that matters for a switch: capture a grub machine and the
    plan must not propose reinstalling — or removing — anything."""
    machine = _machine(tmp_path)
    _mark(machine, "grub")
    captured = _synced(machine, seed={"bootloader": "sd-boot"})

    action = BootloaderAction(captured, ActionContext(target=Target(root=str(machine))))

    assert action.plan(managed=[]) == []


def test_a_machine_carrying_two_loaders_still_plans_the_cleanup_after_sync(tmp_path):
    """Not a round-trip violation: a leftover loader IS divergence, so the plan
    staying loud about it is the point — silence would hide it forever."""
    machine = _machine(tmp_path)
    _mark(machine, "grub")
    _mark(machine, "sd-boot")
    captured = _synced(machine, seed={"bootloader": "grub"})

    action = BootloaderAction(captured, ActionContext(target=Target(root=str(machine))))
    ops = {(c.op.name, c.item) for c in action.plan(managed=[])}

    assert ("REMOVE", "grub") in ops        # captured sd-boot, so grub is stale


# --- /etc/systemd/*.conf (oomd, system, user) ------------------------------ #
#
# The reason these needed an owner at all: they are pacman BACKUP files, so
# DropFilesAction's discovery skips them, and /etc/systemd is not one of its
# sections either. Nothing read them back.

_STOCK_OOMD = "[OOM]\n#SwapUsedLimit=90%\n#DefaultMemoryPressureDurationSec=30s\n"


def _with_oomd(tmp_path, text):
    machine = _machine(tmp_path)
    conf = machine / "etc/systemd/oomd.conf"
    conf.parent.mkdir(parents=True, exist_ok=True)
    conf.write_text(text)
    return machine


def test_sync_captures_a_setting_from_the_pacman_owned_file(tmp_path):
    captured = _synced(_with_oomd(
        tmp_path, "[OOM]\nDefaultMemoryPressureDurationSec=20s\n"))

    assert captured["oomd"] == {"DefaultMemoryPressureDurationSec": "20s"}


def test_sync_does_not_invent_settings_from_a_stock_file(tmp_path):
    """Commented-out defaults are documentation, not configuration."""
    captured = _synced(_with_oomd(tmp_path, _STOCK_OOMD))

    assert "oomd" not in captured
    assert "systemd_system_conf" not in captured
    assert "systemd_user_conf" not in captured


def test_the_captured_oomd_config_validates(tmp_path):
    JsonModel.model_validate(_synced(_with_oomd(
        tmp_path, "[OOM]\nDefaultMemoryPressureDurationSec=20s\n")))


def test_sync_clears_a_declared_setting_the_machine_does_not_have(tmp_path):
    """A declaration is not evidence — sync reports the machine.

    Otherwise a hand-removed drop-in stays in the captured config forever, and
    re-applying it looks like a no-op when it is really a change.
    """
    captured = _synced(_with_oomd(tmp_path, _STOCK_OOMD),
                       seed={"bootloader": "sd-boot",
                             "oomd": {"SwapUsedLimit": "90%"}})

    assert captured["oomd"] == {}


def test_replanning_the_captured_oomd_config_is_a_no_op(tmp_path):
    machine = _with_oomd(tmp_path, "[OOM]\nDefaultMemoryPressureDurationSec=20s\n")
    captured = _synced(machine)

    action = OomdAction(captured, ActionContext(target=Target(root=str(machine))))

    assert action.plan(managed=[]) == []


# --- encrypted swap (random key) ------------------------------------------- #
#
# To lsblk the partition is a 1 MiB ext2 filesystem — a type dasik cannot
# represent, so discovery used to skip it and the captured layout came back with
# no swap at all. /etc/crypttab is the only thing that says otherwise.

_SWAP_CRYPTTAB = ("swap LABEL=cryptswap /dev/urandom "
                  "swap,offset=2048,cipher=aes-xts-plain64,size=512,sector-size=4096\n")
_SWAP_FSTAB = ("UUID=abc / ext4 defaults 0 0\n"
               "/dev/mapper/swap none swap defaults 0 0\n")


def _swap_tree():
    return [{"name": "vda", "path": "/dev/vda", "type": "disk", "pttype": "gpt",
             "children": [
                 {"name": "vda1", "path": "/dev/vda1", "type": "part",
                  "fstype": "vfat", "size": 512 * 1024**2,
                  "parttypename": "EFI System", "mountpoint": "/boot"},
                 {"name": "vda2", "path": "/dev/vda2", "type": "part",
                  "fstype": "ext2", "label": "cryptswap", "size": 2 * 1024**3,
                  "parttypename": "Linux swap"},
                 {"name": "vda3", "path": "/dev/vda3", "type": "part",
                  "fstype": "ext4", "size": 20 * 1024**3,
                  "parttypename": "Linux filesystem", "mountpoint": "/"},
             ]}]


def _swap_machine(tmp_path, crypttab=_SWAP_CRYPTTAB):
    machine = _machine(tmp_path)
    (machine / "etc").mkdir(parents=True, exist_ok=True)
    (machine / "etc/crypttab").write_text(crypttab)
    (machine / "etc/fstab").write_text(_SWAP_FSTAB)
    return machine


def _synced_with_disks(tmp_path, crypttab=_SWAP_CRYPTTAB):
    from dasik.lib.actions.disk_partition_action import DiskPartitionAction
    with patch.object(DiskPartitionAction, "_lsblk_tree", return_value=_swap_tree()), \
         patch.object(DiskPartitionAction, "_findmnt_btrfs_rows", return_value=[]):
        return _synced(_swap_machine(tmp_path, crypttab))


def _captured_swap(captured):
    parts = captured["disks"]["disks"][0]["partitions"]
    return next((p for p in parts if p.get("swap_encryption") == "random"), None)


def test_sync_captures_the_random_swap_partition(tmp_path):
    swap = _captured_swap(_synced_with_disks(tmp_path))

    assert swap is not None
    assert swap["filesystem"] == "swap"
    assert swap["label"] == "swap"          # the mapper name, not "cryptswap"


def test_sync_invents_no_swap_on_a_machine_without_one(tmp_path):
    captured = _synced_with_disks(tmp_path, crypttab="")

    assert _captured_swap(captured) is None


def test_the_captured_swap_config_validates(tmp_path):
    captured = _synced_with_disks(tmp_path)

    JsonModel(**captured)          # what `dasik check` does


def test_replanning_the_captured_swap_config_is_a_no_op(tmp_path):
    from dasik.lib.actions.encrypted_swap_action import EncryptedSwapAction

    captured = _synced_with_disks(tmp_path)
    action = EncryptedSwapAction(expand_config(captured),
                                 ActionContext(target=Target(root=str(tmp_path))))

    assert action.plan(managed=["swap"]) == []


# --- apparmor -------------------------------------------------------------- #
#
# The mirror: a machine running AppArmor must capture the block, not the bare
# `lsm=` parameter. Capturing the parameter alone would produce a config that
# re-applies the same policy while never installing AppArmor — the parameter
# names a module that is not there.

_LSM = "lsm=landlock,lockdown,yama,integrity,apparmor,bpf"


def _with_apparmor(tmp_path, params=f"{_ENTRY} {_LSM}", installed=True, auditd=False,
                   profiles=()):
    machine = _machine(tmp_path)
    (machine / "boot/loader/entries/arch.conf").write_text(
        f"title Arch\noptions {params}\n")
    binaries = machine / "usr/bin"
    binaries.mkdir(parents=True, exist_ok=True)
    if installed:
        (binaries / "apparmor_parser").write_text("")
    if auditd:
        (binaries / "auditd").write_text("")
    profile_dir = machine / "etc/apparmor.d"
    profile_dir.mkdir(parents=True, exist_ok=True)
    for name, content in profiles:
        (profile_dir / name).write_text(content)
    return machine


def test_sync_captures_the_apparmor_block(tmp_path):
    captured = _synced(_with_apparmor(tmp_path))

    assert captured["apparmor"] == {"enable": True, "audit": False,
                                    "desktop_notifications": False}


def test_sync_invents_no_apparmor_on_a_machine_without_it(tmp_path):
    captured = _synced(_with_apparmor(tmp_path, installed=False))

    assert "apparmor" not in captured


def test_sync_captures_the_audit_mode(tmp_path):
    captured = _synced(_with_apparmor(tmp_path, params=f"{_ENTRY} {_LSM} audit=1",
                                      auditd=True))

    assert captured["apparmor"]["audit"] is True


def test_sync_captures_a_local_profile(tmp_path):
    captured = _synced(_with_apparmor(
        tmp_path, profiles=[("usr.bin.foo", "profile foo {}\n")]))

    assert captured["apparmor"]["extra_profiles"] == [
        {"name": "usr.bin.foo", "content": "profile foo {}\n"}]


def test_sync_leaves_the_lsm_parameter_out_of_kernel_cmdline(tmp_path):
    """Captured as the block, not as a hand-set parameter — otherwise the same
    policy is declared twice and `apparmor` never appears."""
    captured = _synced(_with_apparmor(tmp_path))

    assert not [p for p in captured["kernel_cmdline"] if p.startswith("lsm=")]


def test_the_captured_apparmor_config_validates(tmp_path):
    JsonModel(**_synced(_with_apparmor(tmp_path)))


def test_replanning_the_captured_apparmor_config_is_a_no_op(tmp_path):
    machine = _with_apparmor(tmp_path)
    captured = _synced(machine)
    action = KernelCmdlineAction(expand_config(captured),
                                 ActionContext(target=Target(root=str(machine))))

    assert [c for c in action.plan(managed=[]) if "lsm" in c.item] == []


# --- pam ------------------------------------------------------------------- #

def _pam_machine(tmp_path, pam_config):
    """A machine that has had `pam_config` applied to it."""
    from dasik.lib.actions.pam_action import PamAction
    machine = _machine(tmp_path)
    (machine / "etc/security").mkdir(parents=True, exist_ok=True)
    (machine / "etc/pam.d").mkdir(parents=True, exist_ok=True)
    (machine / "etc/security/faillock.conf").write_text("# deny = 3\n")
    (machine / "etc/pam.d/passwd").write_text(
        "#%PAM-1.0\npassword\tinclude\t\tsystem-auth\n")
    action = PamAction({"pam": pam_config},
                       ActionContext(target=Target(root=str(machine))))
    action.apply(action.plan(managed=[]))
    return machine


def test_sync_captures_the_pam_policy(tmp_path):
    captured = _synced(_pam_machine(tmp_path, {"faillock": {"deny": 4}}))

    assert captured["pam"]["faillock"]["deny"] == 4
    assert captured["pam"]["faillock"]["persistent"] is True


def test_sync_invents_no_pam_policy_on_a_stock_machine(tmp_path):
    captured = _synced(_machine(tmp_path))

    assert "pam" not in captured


def test_the_captured_pam_config_validates(tmp_path):
    JsonModel(**_synced(_pam_machine(tmp_path, {"faillock": {}, "limits": {}})))


def test_replanning_the_captured_pam_config_is_a_no_op(tmp_path):
    from dasik.lib.actions.pam_action import PamAction

    machine = _pam_machine(tmp_path, {"faillock": {"deny": 4}, "limits": {}})
    captured = _synced(machine)
    action = PamAction(expand_config(captured),
                       ActionContext(target=Target(root=str(machine))))

    assert action.plan(managed=["faillock", "limits"]) == []


def test_the_package_behind_the_policy_is_reproducible_from_the_capture(tmp_path):
    """`subtract_contributions` strips libpwquality as a toggle contribution;
    what must survive is the declaration that re-derives it."""
    captured = _synced(_pam_machine(tmp_path, {"pwquality": {"minlen": 12}}))

    assert captured["pam"]["pwquality"]["minlen"] == 12
    assert "libpwquality" in expand_config(captured)["packages"]


# --- the network manager (issue #196) --------------------------------------- #

def test_the_capture_of_a_hostname_only_machine_validates(tmp_path):
    """A config with a `hostname` and no `network` block is valid, and so must
    its capture be. It used to come back as `network: {"type": ""}` — which the
    schema rejects, so `sync` produced a file dasik itself refused."""
    machine = _machine(tmp_path)
    (machine / "etc").mkdir(parents=True, exist_ok=True)
    (machine / "etc/hostname").write_text("arch\n")

    captured = _synced(machine, seed={"bootloader": "sd-boot", "hostname": "arch"})

    assert captured["hostname"] == "arch"
    assert "network" not in captured
    JsonModel.model_validate(captured)


# --- a PKGBUILD that was never uploaded to the AUR ------------------------- #
#
# The end-to-end `_synced` harness cannot reach this one either: PackagesAction
# reads reality with `pacman -Qq…`, which a fake root has no way to answer, so
# the Reconciler isolates it and the fragment never appears. The pacman boundary
# is faked here; the capture logic above it is the real code.

_GIT_SRC = {"type": "pkgbuild-git",
            "url": "https://git.example.org/pkgbuilds/config-saver.git",
            "ref": "a520605367e13ec25db4c3c7e1c4bf46175ba8cd", "subdir": "."}


def _packages_capture(seed, manifest, installed=("config-saver",)):
    from dasik.lib.actions.packages_action import PackagesAction

    action = PackagesAction(seed, ActionContext(target=Target(root="/"),
                                                manifest=manifest))
    action._installed_all = MagicMock(return_value=set(installed))
    # Same reason, for the reason probe: `plan` asks `_explicit_raw()`
    # (`pacman -Qqe`, raw) whether a declared package is explicit, and an
    # unstubbed one asks the machine running the tests — which has no
    # pacman at all on CI.
    action._explicit_raw = MagicMock(return_value=set(installed))
    action.actual = MagicMock(return_value=set(installed))
    action._unit_provider_packages = MagicMock(return_value=set())
    return action.import_state(list(installed))


_GIT_MANIFEST = {"managed": {"packages": ["config-saver"]},
                 "action_state": {"packages": {"sources": {"config-saver": _GIT_SRC}}}}


def test_sync_captures_the_git_source_of_a_package_no_repo_has():
    captured = _packages_capture({}, _GIT_MANIFEST)

    assert captured["package_sources"] == {"config-saver": _GIT_SRC}


def test_sync_invents_no_source_on_a_machine_that_has_no_git_package():
    assert "package_sources" not in _packages_capture(
        {"packages": ["git"]}, None, installed=("git",))


def test_the_captured_git_source_validates_and_re_plans_to_nothing():
    captured = _packages_capture({}, _GIT_MANIFEST)
    config = {
        "locales": {"selected_locales": [], "desired_locale": "en_US.UTF-8",
                    "desired_tty_layout": "us"},
        "timezone": {"region": "Europe", "city": "Madrid"},
        "network": {"type": "NetworkManager", "add_default_hosts": True},
        "hostname": "arch", **captured,
    }
    JsonModel(**config)          # `dasik check` on the capture

    from dasik.lib.actions.packages_action import PackagesAction
    replan = PackagesAction(config, ActionContext(target=Target(root="/"),
                                                  manifest=_GIT_MANIFEST))
    replan._installed_all = MagicMock(return_value={"config-saver"})
    replan._explicit_raw = MagicMock(return_value={"config-saver"})
    replan.actual = MagicMock(return_value={"config-saver"})
    assert replan.plan(managed=["config-saver"]) == []


# --- containers (the runtime) ---------------------------------------------- #
#
# Reached through the real registry: the probes are files under the target root
# and one `systemctl is-enabled`, so only that command needs faking.

def _container_machine(tmp_path, runtime="podman", subuid="andres:100000:65536\n"):
    machine = _machine(tmp_path)
    (machine / "usr/bin").mkdir(parents=True, exist_ok=True)
    (machine / "usr/bin" / ("podman" if runtime == "podman" else "dockerd")).write_text("")
    (machine / "etc").mkdir(parents=True, exist_ok=True)
    (machine / "etc/subuid").write_text(subuid)
    (machine / "etc/subgid").write_text(subuid)
    return machine


def _synced_containers(tmp_path, **kw):
    from dasik.lib.actions.containers_action import ContainersAction

    machine = _container_machine(tmp_path, **kw)
    with patch.object(ContainersAction, "_unit_enabled", return_value=False):
        return _synced(machine)


def test_sync_captures_the_container_runtime(tmp_path):
    captured = _synced_containers(tmp_path)

    assert captured["containers"]["runtime"] == "podman"
    assert captured["containers"]["rootless"] is True


def test_sync_invents_no_runtime_on_a_machine_without_one(tmp_path):
    assert "containers" not in _synced(_machine(tmp_path))


def test_the_captured_runtime_validates(tmp_path):
    JsonModel.model_validate(_synced_containers(tmp_path))


def test_replanning_the_captured_runtime_is_a_no_op(tmp_path):
    from dasik.lib.actions.containers_action import ContainersAction

    machine = _container_machine(tmp_path)
    with patch.object(ContainersAction, "_unit_enabled", return_value=False):
        captured = _synced(machine)
    captured.setdefault("users", [{"username": "andres", "hashed_password": "$6$a$b"}])
    action = ContainersAction(expand_config(captured),
                              ActionContext(target=Target(root=str(machine))))

    assert action.plan(managed=["andres"]) == []


def test_the_package_behind_the_runtime_is_reproducible_from_the_capture(tmp_path):
    captured = _synced_containers(tmp_path)

    assert "podman" in expand_config(captured)["packages"]


# --- config-saver ----------------------------------------------------------- #

def _saver_machine(tmp_path):
    machine = _machine(tmp_path)
    (machine / "usr/bin").mkdir(parents=True, exist_ok=True)
    (machine / "usr/bin/config-saver").write_text("")
    (machine / "etc/config-saver/configs").mkdir(parents=True)
    (machine / "etc/config-saver/configs/dotfiles.json").write_text(
        '{"directories": ["$HOME/.config"]}')
    return machine


def _synced_saver(tmp_path, seed=None):
    from dasik.lib.actions.config_saver_action import ConfigSaverAction

    with patch.object(ConfigSaverAction, "_pacman_owners",
                      lambda self, paths: dict.fromkeys(paths)), \
         patch.object(ConfigSaverAction, "_unit_enabled", return_value=False):
        return _synced(_saver_machine(tmp_path), seed=seed)


def test_sync_captures_the_config_saver_documents(tmp_path):
    captured = _synced_saver(tmp_path)

    assert captured["config_saver"]["configs"] == {
        "dotfiles": {"directories": ["$HOME/.config"]}}


def test_sync_invents_no_config_saver_block(tmp_path):
    assert "config_saver" not in _synced(_machine(tmp_path))


def test_the_captured_config_saver_block_validates(tmp_path):
    JsonModel.model_validate(_synced_saver(tmp_path))


def test_the_captured_document_is_not_also_a_hand_written_file(tmp_path):
    """It rides `files`, so subtract_contributions must attribute it to the
    block — or the capture carries the same JSON twice."""
    captured = _synced_saver(tmp_path)
    paths = [f["path"] for f in captured.get("files", [])]

    assert "/etc/config-saver/configs/dotfiles.json" not in paths
    assert "/etc/config-saver/configs/dotfiles.json" in \
        [f["path"] for f in expand_config(captured)["files"]]


# --- wireguard tunnels (issue #249) ---------------------------------------- #

_WGQ_BODY = "[Interface]\nAddress = 10.0.0.2/24\nPrivateKey = SECRET\n"
_NMC_BODY = ("[connection]\nid=work\ntype=wireguard\n\n"
             "[wireguard]\nprivate-key=SECRET\n")


def _machine_with_tunnels(tmp_path, wg_quick=True, nm=True):
    root = _machine(tmp_path)
    if wg_quick:
        (root / "etc/wireguard").mkdir(parents=True, exist_ok=True)
        (root / "etc/wireguard/eu-mad.conf").write_text(_WGQ_BODY)
    if nm:
        d = root / "etc/NetworkManager/system-connections"
        d.mkdir(parents=True, exist_ok=True)
        (d / "work.nmconnection").write_text(_NMC_BODY)
        (d / "MyWifi.nmconnection").write_text(
            "[connection]\nid=MyWifi\ntype=wifi\n")
    return root


def test_sync_captures_a_tunnel_as_its_own_block(tmp_path):
    captured = _synced(_machine_with_tunnels(tmp_path, nm=False))

    assert captured["wireguard"] == [{
        "name": "eu-mad", "source": "wg/eu-mad.conf", "backend": "wg-quick",
        "enable": False, "content": _WGQ_BODY}]


def test_sync_captures_both_backends_and_ignores_other_nm_connections(tmp_path):
    captured = _synced(_machine_with_tunnels(tmp_path))

    assert [(t["name"], t["backend"]) for t in captured["wireguard"]] == [
        ("eu-mad", "wg-quick"), ("work", "networkmanager")]


def test_a_machine_without_a_tunnel_invents_none(tmp_path):
    assert "wireguard" not in _synced(_machine(tmp_path))


def test_the_tunnel_is_captured_once_not_twice(tmp_path):
    """The defect this ownership move fixes: while DropFilesAction discovered
    /etc/wireguard too, the same private key came back as the block AND as a
    `files` entry — and the orphan entry kept writing the tunnel after the
    block was turned off."""
    captured = _synced(_machine_with_tunnels(tmp_path))

    paths = [f["path"] for f in captured.get("files", [])]
    assert not [p for p in paths
                if p.startswith("/etc/wireguard/")
                or p.endswith("work.nmconnection")]


def test_the_captured_tunnel_validates_and_replans_to_nothing(tmp_path):
    """sync -> check -> plan, the invariant that matters: the capture has to be
    a config dasik accepts, and one that proposes no further change."""
    from dasik.lib.actions.drop_files_action import DropFilesAction
    from dasik.lib.json_parser.wireguard_extract import extract_to_wireguard_dir

    root = _machine_with_tunnels(tmp_path)
    captured = _synced(root)

    # `check`: the capture, with bodies extracted to files as sync writes them,
    # is a config the schema accepts.
    extracted = extract_to_wireguard_dir(captured, tmp_path / "repo")
    JsonModel.model_validate(extracted.config)
    assert set(extracted.writes) == {
        tmp_path / "repo/wg/eu-mad.conf", tmp_path / "repo/wg/work.nmconnection"}

    # `plan` on the captured config, against the machine it came from: silent.
    (root / "etc/wireguard/eu-mad.conf").chmod(0o600)
    (root / "etc/NetworkManager/system-connections/work.nmconnection").chmod(0o600)
    action = DropFilesAction(expand_config(captured),
                             ActionContext(target=Target(root=str(root))))
    managed = ["/etc/wireguard/eu-mad.conf",
               "/etc/NetworkManager/system-connections/work.nmconnection"]
    # Scoped to the tunnels: this fake root also carries the block-A features,
    # whose own drift is asserted by their own rows above.
    assert [c for c in action.plan(managed=managed) if c.item in managed] == []


# --- tailscale preferences ------------------------------------------------- #
#
# The domain that prompted this block: `tailscale` the package and
# `tailscaled.service` the unit were already declarable, so a machine looked
# fully captured while every preference on it was invisible.

def _ts_machine(tmp_path, block):
    from dasik.lib.actions.tailscale_action import TailscaleAction
    action = TailscaleAction({"tailscale": block},
                             ActionContext(target=Target(root=str(tmp_path))))
    action.apply(action.plan(managed=[]))
    return tmp_path


def _ts_captured(root, seed=None):
    from dasik.lib.actions.tailscale_action import TailscaleAction
    return TailscaleAction(seed or {},
                           ActionContext(target=Target(root=str(root)))).import_state()


def test_tailscale_prefs_are_captured_as_their_own_block(tmp_path):
    root = _ts_machine(tmp_path, {"accept_routes": True, "ssh": False,
                                  "advertise_routes": ["10.0.0.0/8"]})
    assert _ts_captured(root) == {"tailscale": {
        "accept_routes": True, "ssh": False,
        "advertise_routes": ["10.0.0.0/8"]}}


def test_a_machine_without_the_conffile_invents_no_tailscale_block(tmp_path):
    assert _ts_captured(tmp_path) == {}


def test_a_declared_block_the_machine_lacks_is_cleared_not_kept(tmp_path):
    """sync reports the machine. Silence would leave the stale declaration, since
    ConfigWriter.merge overwrites keys and never deletes them."""
    assert _ts_captured(tmp_path, {"tailscale": {"accept_routes": True}}) == {
        "tailscale": {}}


def test_the_captured_tailscale_block_validates(tmp_path):
    """`check` on a config `sync` just wrote — the round trip that keeps being
    missed. A capture the tool then refuses is a broken capture."""
    root = _ts_machine(tmp_path, {"accept_routes": True, "hostname": "box",
                                  "operator": "andres"})
    JsonModel.model_validate(_ts_captured(root))


def test_sync_then_plan_is_silent_for_tailscale(tmp_path):
    """The real invariant: capture, then plan the capture against the machine it
    came from, and nothing is proposed."""
    from dasik.lib.actions.tailscale_action import TailscaleAction
    root = _ts_machine(tmp_path, {"accept_routes": True, "shields_up": False})
    captured = _ts_captured(root)
    action = TailscaleAction(expand_config(captured),
                             ActionContext(target=Target(root=str(root))))
    assert action.plan(managed=[]) == []


def test_the_package_the_block_derives_is_not_written_back(tmp_path):
    """subtract_contributions must strip what the toggle re-derives, or the
    captured config grows a `tailscale` package line every round trip."""
    original = {"tailscale": {"accept_routes": True}}
    stripped = subtract_contributions(expand_config(original), original)
    assert "tailscale" not in stripped.get("packages", [])


# --- several FIDO2 keys ---------------------------------------------------- #
#
# The full matrix (one key captures as `true`, three as `3`, none invents
# nothing, and the capture re-plans to silence) lives beside the action, in
# tests/lib/actions/test_sync_captures_fido2_count.py, because it needs a
# luksDump fixture per count. What belongs HERE is the rule it enforces: the
# capture states how many keyslots the header really carries, and a machine
# with three keys must never come back describing one.


# --- ai_skills ------------------------------------------------------------- #
#
# The domain nobody else owns on the way back: an AI skill installed by its own
# CLI leaves no package, no unit and no file under /etc, so without an
# import_state a synced machine would lose every one of them silently.

def _ai_machine(tmp_path, plugins=True, skill=True, user="andres"):
    (tmp_path / "etc").mkdir(parents=True, exist_ok=True)
    (tmp_path / "etc/passwd").write_text(
        "root:x:0:0::/root:/bin/bash\n"
        f"{user}:x:1000:1000::/home/{user}:/bin/bash\n")
    home = tmp_path / "home" / user
    if plugins:
        (home / ".claude/plugins").mkdir(parents=True)
        (home / ".claude/plugins/installed_plugins.json").write_text(json.dumps({
            "version": 2, "plugins": {"caveman@caveman": [{"scope": "user"}]}}))
        (home / ".claude/plugins/known_marketplaces.json").write_text(json.dumps({
            "caveman": {"source": {"source": "github",
                                   "repo": "JuliusBrussee/caveman"}}}))
    if skill:
        canonical = home / ".agents/skills/impeccable"
        canonical.mkdir(parents=True)
        (canonical / "SKILL.md").write_text("---\nname: impeccable\n---\n")
        (home / ".codex/skills").mkdir(parents=True)
        (home / ".codex/skills/impeccable").symlink_to(canonical)
        (home / ".agents/.skill-lock.json").write_text(json.dumps({
            "version": 3,
            "skills": {"impeccable": {"source": "pbakaus/impeccable"}}}))
    return tmp_path


def _ai_captured(root, seed=None):
    from dasik.lib.actions.ai_skills_action import AiSkillsAction
    return AiSkillsAction(seed if seed is not None else {},
                          ActionContext(target=Target(root=str(root)))).import_state()


def test_ai_skills_are_captured_as_their_own_block(tmp_path):
    captured = _ai_captured(_ai_machine(tmp_path))["ai_skills"]
    assert captured["users"] == ["andres"]
    assert sorted(e["name"] for e in captured["entries"]) == ["caveman",
                                                              "impeccable"]


def test_a_machine_without_any_agent_invents_no_ai_skills_block(tmp_path):
    (tmp_path / "etc").mkdir()
    (tmp_path / "etc/passwd").write_text("root:x:0:0::/root:/bin/bash\n")
    assert _ai_captured(tmp_path) == {"ai_skills": {}}


def test_a_declared_ai_skill_the_machine_lacks_is_cleared_not_kept(tmp_path):
    """sync reports the machine: a declaration nothing backs must not survive."""
    root = _ai_machine(tmp_path, plugins=False, skill=False)
    seed = {"users": [{"username": "andres"}],
            "ai_skills": {"entries": [
                {"name": "caveman", "method": "skills",
                 "source": "JuliusBrussee/caveman", "agents": ["codex"]}]}}
    assert _ai_captured(root, seed) == {"ai_skills": {}}


def test_the_captured_ai_skills_block_validates(tmp_path):
    captured = _ai_captured(_ai_machine(tmp_path))
    JsonModel.model_validate({"hostname": "box", **captured})


def test_sync_then_plan_is_silent_for_ai_skills(tmp_path):
    from dasik.lib.actions.ai_skills_action import AiSkillsAction
    root = _ai_machine(tmp_path)
    captured = _ai_captured(root)
    action = AiSkillsAction({"users": [{"username": "andres"}], **captured},
                            ActionContext(target=Target(root=str(root))))
    assert action.plan(managed=[]) == []


# --- uv_tools -------------------------------------------------------------- #

def _uv_machine(tmp_path, tools=("graphifyy",), user="andres"):
    (tmp_path / "etc").mkdir(parents=True, exist_ok=True)
    (tmp_path / "etc/passwd").write_text(
        "root:x:0:0::/root:/bin/bash\n"
        f"{user}:x:1000:1000::/home/{user}:/bin/bash\n")
    for tool in tools:
        (tmp_path / "home" / user / ".local/share/uv/tools" / tool).mkdir(
            parents=True)
    return tmp_path


def _uv_captured(root, seed=None):
    from dasik.lib.actions.uv_tools_action import UvToolsAction
    return UvToolsAction(seed if seed is not None else {},
                         ActionContext(target=Target(root=str(root)))).import_state()


def test_uv_tools_are_captured_as_their_own_block(tmp_path):
    captured = _uv_captured(_uv_machine(tmp_path, ("graphifyy", "semgrep")))
    assert captured == {"uv_tools": {"users": ["andres"],
                                     "tools": ["graphifyy", "semgrep"]}}


def test_a_machine_with_no_uv_tools_invents_no_block(tmp_path):
    assert _uv_captured(_uv_machine(tmp_path, ())) == {"uv_tools": {}}


def test_a_declared_uv_tool_the_machine_lacks_is_cleared_not_kept(tmp_path):
    root = _uv_machine(tmp_path, ())
    seed = {"users": [{"username": "andres"}],
            "uv_tools": {"tools": ["graphifyy"]}}
    assert _uv_captured(root, seed) == {"uv_tools": {}}


def test_the_captured_uv_tools_block_validates(tmp_path):
    JsonModel.model_validate({"hostname": "box",
                              **_uv_captured(_uv_machine(tmp_path))})


def test_sync_then_plan_is_silent_for_uv_tools(tmp_path):
    from dasik.lib.actions.uv_tools_action import UvToolsAction
    root = _uv_machine(tmp_path, ("graphifyy", "semgrep"))
    captured = _uv_captured(root)
    action = UvToolsAction({"users": [{"username": "andres"}], **captured},
                           ActionContext(target=Target(root=str(root))))
    assert action.plan(managed=[]) == []


# --- container search registries -------------------------------------------- #

def _registry_machine(tmp_path, registries=("docker.io",)):
    """A podman machine, with or without the unqualified-search drop-in."""
    from dasik.lib.actions.container_registries_action import DROP_IN
    (tmp_path / "usr/bin").mkdir(parents=True, exist_ok=True)
    (tmp_path / "usr/bin/podman").write_text("")
    (tmp_path / "etc").mkdir(parents=True, exist_ok=True)
    (tmp_path / "etc/subuid").write_text("andres:100000:65536\n")
    (tmp_path / "etc/subgid").write_text("andres:100000:65536\n")
    if registries:
        path = tmp_path / DROP_IN.lstrip("/")
        path.parent.mkdir(parents=True, exist_ok=True)
        listed = ", ".join(f'"{r}"' for r in registries)
        path.write_text(f"unqualified-search-registries = [{listed}]\n")
    return tmp_path


def _registry_captured(root, seed=None):
    from dasik.lib.actions.containers_action import ContainersAction
    config = {"users": [{"username": "andres"}]}
    if seed is not None:
        config["containers"] = seed
    return ContainersAction(
        config, ActionContext(target=Target(root=str(root)))).import_state([])


def test_the_search_registries_are_captured_into_the_containers_block(tmp_path):
    captured = _registry_captured(_registry_machine(tmp_path, ("docker.io", "quay.io")))
    assert captured["containers"]["search_registries"] == ["docker.io", "quay.io"]


def test_a_machine_without_the_drop_in_invents_no_search_registries(tmp_path):
    captured = _registry_captured(_registry_machine(tmp_path, ()))
    assert "search_registries" not in captured["containers"]


def test_a_declared_registry_the_machine_lacks_is_cleared_not_kept(tmp_path):
    """The bug this rule exists for: a config claiming docker.io on a machine
    whose drop-in is gone would keep claiming it, and `plan` would stay silent
    about a machine that cannot resolve a short name."""
    captured = _registry_captured(
        _registry_machine(tmp_path, ()),
        seed={"runtime": "podman", "search_registries": ["docker.io"]})
    assert captured["containers"]["search_registries"] == []


def test_the_captured_containers_block_validates(tmp_path):
    JsonModel.model_validate({"hostname": "box",
                              **_registry_captured(_registry_machine(tmp_path))})


def test_sync_then_plan_is_silent_for_the_search_registries(tmp_path):
    from dasik.lib.actions.container_registries_action import (
        ContainerRegistriesAction)
    root = _registry_machine(tmp_path, ("docker.io",))
    captured = _registry_captured(root)
    action = ContainerRegistriesAction(
        captured, ActionContext(target=Target(root=str(root))))
    assert action.plan(managed=["docker.io"]) == []


# --- mcp_servers ------------------------------------------------------------ #
#
# End to end through the real registry, because that is the half that broke for
# every domain before it: `Reconciler.sync` only visits v3 actions, and an
# action whose import_state nobody reaches captures nothing while looking fine
# in its own unit test.

def _mcp_machine(tmp_path, registered=None, user="andres"):
    (tmp_path / "etc").mkdir(parents=True, exist_ok=True)
    (tmp_path / "etc/passwd").write_text(
        "root:x:0:0::/root:/bin/bash\n"
        f"{user}:x:1000:1000::/home/{user}:/bin/bash\n")
    home = tmp_path / "home" / user
    home.mkdir(parents=True, exist_ok=True)
    if registered is not None:
        (home / ".claude.json").write_text(json.dumps({"mcpServers": registered}))
    return tmp_path


_MCP_ON_DISK = {"inkscape_mcp": {"type": "stdio", "command": "uvx",
                                 "args": ["inkscape_mcp"], "env": {}}}


def test_sync_captures_the_mcp_servers_a_machine_has(tmp_path):
    captured = _synced(_mcp_machine(tmp_path, _MCP_ON_DISK))
    assert captured["mcp_servers"] == {
        "users": ["andres"],
        "entries": [{"name": "inkscape_mcp", "command": "uvx",
                     "args": ["inkscape_mcp"], "agents": ["claude-code"]}]}


def test_sync_invents_no_mcp_servers_on_a_machine_without_any(tmp_path):
    captured = _synced(_mcp_machine(tmp_path, {}))
    assert not captured.get("mcp_servers")


def test_the_captured_mcp_block_validates(tmp_path):
    captured = _synced(_mcp_machine(tmp_path, _MCP_ON_DISK))
    JsonModel.model_validate({"hostname": "box",
                              "mcp_servers": captured["mcp_servers"]})


def test_sync_then_plan_is_silent_for_the_mcp_servers(tmp_path):
    from dasik.lib.actions.mcp_servers_action import McpServersAction
    root = _mcp_machine(tmp_path, _MCP_ON_DISK)
    captured = _synced(root)
    action = McpServersAction(captured, ActionContext(target=Target(root=str(root))))
    assert action.plan(managed=["andres:claude-code:inkscape_mcp"]) == []


# --- pacman.repositories / pacman.keys (task 7) ----------------------------- #
#
# Same boundary as the git-source packages case above: PacmanRepositoriesAction
# reads the pacman keyring via `gpg`, which the end-to-end `_synced` harness
# cannot answer against a fake root without a real gnupg homedir. The pacman
# boundary is faked here (same gpg-mock idiom as test_pacman_repositories_plan.py,
# reused via import); the capture logic under test — PacmanAction._import_fragment
# adding `repositories`/`keys` to its own fragment, and
# PacmanRepositoriesAction.import_state staying `{}` so the two never collide on
# the shared `pacman` config_key (see both docstrings) — is the real code.

from dasik.lib.actions.pacman_action import PacmanAction  # noqa: E402
from dasik.lib.actions.pacman_repos_state import render  # noqa: E402
from tests.lib.actions.test_pacman_repositories_plan import (  # noqa: E402
    AMT911_FPR, AMT_KEY_CFG, AMT_REPO_CFG, AMT_SECTION, AMT_SERVER,
    LIST_SECRET_KEYS, LIST_SIGS_LSIGNED, STOCK, _patched, _write_conf, _write_db,
)


def _pacman_capture(tmp_path, seed_pacman, secret_out=LIST_SECRET_KEYS,
                    sigs_out=LIST_SIGS_LSIGNED):
    action = PacmanAction(seed_pacman, ActionContext(target=Target(root=str(tmp_path))))
    with _patched(secret_out=secret_out, sigs_out=sigs_out):
        return action.import_state()["pacman"]


def test_sync_captures_the_declared_repository_and_key(tmp_path):
    _write_conf(tmp_path, render(STOCK, [AMT_SECTION], remove=[]))
    _write_db(tmp_path, "amt911")
    captured = _pacman_capture(
        tmp_path, {"repositories": [AMT_REPO_CFG], "keys": [AMT_KEY_CFG]})
    assert captured["repositories"] == [
        {"name": "amt911", "servers": [AMT_SERVER], "sig_level": "Required"}]
    assert captured["keys"] == [
        {"fingerprint": AMT911_FPR, "url": AMT_KEY_CFG["url"]}]


def test_sync_invents_no_repository_or_key_on_a_machine_without_either(tmp_path):
    _write_conf(tmp_path, STOCK)  # no [amt911] section, no trusted key
    captured = _pacman_capture(
        tmp_path, {"repositories": [AMT_REPO_CFG], "keys": [AMT_KEY_CFG]},
        secret_out="", sigs_out="")
    assert captured["repositories"] == []
    assert captured["keys"] == []


def test_the_captured_pacman_block_validates_and_re_plans_to_nothing(tmp_path):
    from dasik.lib.actions.pacman_repositories_action import PacmanRepositoriesAction

    _write_conf(tmp_path, render(STOCK, [AMT_SECTION], remove=[]))
    _write_db(tmp_path, "amt911")
    captured = _pacman_capture(
        tmp_path, {"repositories": [AMT_REPO_CFG], "keys": [AMT_KEY_CFG]})

    JsonModel.model_validate({"pacman": captured})

    action = PacmanRepositoriesAction(captured, ActionContext(target=Target(root=str(tmp_path))))
    with _patched(secret_out=LIST_SECRET_KEYS, sigs_out=LIST_SIGS_LSIGNED):
        assert action.plan(managed=[]) == []


# --- btrfs root: rootflags sync drift (noatime + compression-level norm) --- #
#
# A declared config (not a bootstrap seed — `dasik sync` refreshing an EXISTING
# install, the realistic case per the bug report) whose root `@` subvolume
# declares `mount_options: ["compress-force=zstd", "noatime"]` (the exact
# shape `config/vm-btrfs.json` and the wizard recipes use). findmnt reports the
# kernel's resolved truth: the compression LEVEL filled in and — before the
# fix — only `compress*` survived capture, silently dropping `noatime`.

_BTRFS_SEED = {
    "bootloader": "sd-boot",
    "disks": {"disks": [{
        "device": "/dev/vda", "partition_table": "gpt", "wipe_disk": True,
        "partitions": [
            {"label": "esp", "size": "512MiB", "filesystem": "fat32",
             "partition_type": "esp", "mountpoint": "/boot"},
            {"label": "root", "size": "rest", "filesystem": "btrfs",
             "partition_type": "linux", "mountpoint": "/",
             "btrfs_subvolumes": [
                 {"name": "@", "mountpoint": "/",
                  "mount_options": ["compress-force=zstd", "noatime"]},
             ]},
        ]}]},
}

# The order deliberately does NOT match the declared config — findmnt's own
# order plus the kernel-resolved level is exactly what makes the naive string
# comparison fail (root causes A + B together).
_BTRFS_ROWS = [
    ("/", "/dev/vda2[/@]",
     "rw,noatime,compress-force=zstd:3,ssd,discard=async,space_cache=v2,"
     "subvolid=256,subvol=/@"),
]


def _synced_btrfs_root(tmp_path):
    from dasik.lib.actions.disk_partition_action import DiskPartitionAction

    machine = _machine(tmp_path, entry=(
        "root=LABEL=root rw rootflags=compress-force=zstd,noatime,subvol=@ quiet"),
        reflector=False, governor=False, sudoers=False, plymouth=False,
        libvirt_autostart=False)
    with patch.object(DiskPartitionAction, "_findmnt_btrfs_rows", return_value=_BTRFS_ROWS):
        return _synced(machine, seed=_BTRFS_SEED)


def test_sync_captures_noatime_on_a_declared_btrfs_root(tmp_path):
    """N6 (review of fix/rootflags-sync-drift): assert on partition ∪
    subvolume options, not the subvolume alone — if the correction path ever
    starts hoisting an option shared by every subvolume (as discovery already
    does), this must not go red for the WRONG reason."""
    captured = _synced_btrfs_root(tmp_path)
    root_part = captured["disks"]["disks"][0]["partitions"][1]
    root_sv = next(s for s in root_part["btrfs_subvolumes"] if s["name"] == "@")

    everywhere = set(root_part.get("mount_options", [])) | set(root_sv["mount_options"])
    assert "noatime" in everywhere


def test_the_captured_btrfs_root_config_validates(tmp_path):
    JsonModel.model_validate(_synced_btrfs_root(tmp_path))


# The managed set a REAL install of `_BTRFS_SEED` (the bare, undeclared-level
# config) actually writes to the manifest for `kernel_cmdline`: at install
# time the entry does not exist yet, so there is nothing to substitute and
# `managed_keys()` records the literal bare token — this is what
# `test_the_captured_btrfs_root_replans_to_nothing` must diff against, not an
# install manifest with no `rootflags=` at all (S6 review finding: no real
# install manifest ever omits the token it owns).
_INSTALL_MANAGED = ["root=LABEL=root", "rw",
                    "rootflags=compress-force=zstd,noatime,subvol=@", "quiet"]


def test_the_captured_btrfs_root_replans_to_nothing(tmp_path):
    """The invariant: `sync` -> `check` -> `plan` is silent. The boot entry
    still carries the bare `zstd` dasik wrote at install; the captured config
    now (correctly) carries the kernel-reported `zstd:3` — same mount, so the
    plan-time comparison must treat the two as equivalent."""
    captured = _synced_btrfs_root(tmp_path)

    action = KernelCmdlineAction(expand_config(captured),
                                 ActionContext(target=Target(root=str(tmp_path))))

    assert action.plan(managed=_INSTALL_MANAGED) == []


def test_the_manifest_after_a_silent_plan_still_agrees_with_the_entry(tmp_path):
    """S3 (review of fix/rootflags-sync-drift): `managed_keys()` must record
    the token that is REALLY on the entry (the bare `zstd`), not the literal
    captured `zstd:3` the config derives — otherwise a manifest rebuilt after
    this silent plan would own a `rootflags=` the entry does not carry, and
    the next `sync` could find neither the literal nor the live bare token
    among "owned ∪ declared", silently losing ownership of `rootflags=`."""
    captured = _synced_btrfs_root(tmp_path)
    action = KernelCmdlineAction(expand_config(captured),
                                 ActionContext(target=Target(root=str(tmp_path))))
    assert action.plan(managed=_INSTALL_MANAGED) == []   # sanity: still silent

    managed = action.managed_keys()["kernel_cmdline"]

    assert "rootflags=compress-force=zstd,noatime,subvol=@" in managed
    assert "rootflags=compress-force=zstd:3,noatime,subvol=@" not in managed


# --- day-2 btrfs subvolumes ------------------------------------------------ #
#
# The `disks` block has ONE author on the way back (DiskPartitionAction), so a
# subvolume added day-2 only survives `sync` if that capture lists it — and
# the captured config must then re-plan to nothing in `btrfs_subvolumes`.

_SUBVOL_UUID = "1111-2222"


def _subvol_machine(tmp_path, monkeypatch):
    """A converged btrfs machine carrying a day-2 `@var_lib_ollama` mount."""
    from types import SimpleNamespace
    from dasik.lib.actions.disk_partition_action import DiskPartitionAction
    from dasik.lib.command_worker.command_worker import Command

    mounted = {"@": "/", "@home": "/home", "@var_lib_ollama": "/var/lib/ollama"}
    (tmp_path / "etc").mkdir()
    (tmp_path / "etc/fstab").write_text("".join(
        f"UUID={_SUBVOL_UUID} {mp} btrfs rw,subvol=/{n} 0 0\n"
        for n, mp in mounted.items()))
    rows = [(mp, f"/dev/vda2[/{n}]",
             f"rw,relatime,subvolid={256 + i},subvol=/{n}")
            for i, (n, mp) in enumerate(mounted.items())]

    def fake(cmd, args, **kw):
        if cmd == "lsblk":
            out = "ESP\nROOT\nboot\nroot\n"
        elif cmd == "findmnt":
            out = "".join(
                f"{tmp_path}{'' if mp == '/' else mp} /dev/vda2[/{n}] {_SUBVOL_UUID} "
                f"rw,relatime,subvol=/{n}\n" for n, mp in mounted.items())
        elif cmd == "btrfs":
            out = "".join(f"ID {256 + i} gen 9 top level 5 path {n}\n"
                          for i, n in enumerate(mounted))
        else:
            raise FileNotFoundError(cmd)
        return SimpleNamespace(stdout=out, returncode=0, stderr="")

    monkeypatch.setattr(Command, "execute", staticmethod(fake))
    monkeypatch.setattr(DiskPartitionAction, "_findmnt_btrfs_rows",
                        lambda self: rows)
    return tmp_path


def _declared_without_the_new_subvolume():
    return {"disks": {"disks": [{
        "device": "/dev/vda", "partition_table": "gpt", "wipe_disk": False,
        "partitions": [
            {"label": "ESP", "size": "512MiB", "filesystem": "fat32",
             "partition_type": "esp", "mountpoint": "/boot"},
            {"label": "ROOT", "size": "rest", "filesystem": "btrfs",
             "partition_type": "linux", "mountpoint": "/",
             "btrfs_subvolumes": [{"name": "@", "mountpoint": "/"},
                                  {"name": "@home", "mountpoint": "/home"}]},
        ]}]}}


def _discovered(ctx, monkeypatch):
    """`sync` from an empty seed: the disks block is discovered off the machine."""
    from dasik.lib.actions.disk_partition_action import DiskPartitionAction
    tree = [{"name": "vda", "path": "/dev/vda", "type": "disk", "pttype": "gpt",
             "children": [
                 {"name": "vda1", "path": "/dev/vda1", "type": "part",
                  "fstype": "vfat", "size": 536870912, "mountpoint": "/boot",
                  "parttypename": "EFI System"},
                 {"name": "vda2", "path": "/dev/vda2", "type": "part",
                  "fstype": "btrfs", "size": 10737418240, "mountpoint": "/",
                  "parttypename": "Linux filesystem"}]}]
    monkeypatch.setattr(DiskPartitionAction, "_lsblk_tree", lambda self: tree)
    return DiskPartitionAction(None, ctx).import_state(managed=[])


def test_sync_captures_a_day2_subvolume_and_replans_to_nothing(tmp_path, monkeypatch):
    from dasik.lib.actions.btrfs_subvolume_action import BtrfsSubvolumeAction

    root = _subvol_machine(tmp_path, monkeypatch)
    ctx = ActionContext(target=Target(root=str(root)))
    captured = _discovered(ctx, monkeypatch)

    root_part = next(p for p in captured["disks"]["disks"][0]["partitions"]
                     if p.get("btrfs_subvolumes"))
    names = {s["name"]: s["mountpoint"] for s in root_part["btrfs_subvolumes"]}
    assert names["@var_lib_ollama"] == "/var/lib/ollama"

    JsonModel.model_validate({**captured, "bootloader": "sd-boot"})
    assert BtrfsSubvolumeAction(captured, ctx).plan(managed=[]) == []

    # Not vacuous: the same probe DOES plan an addition the machine lacks.
    root_part["btrfs_subvolumes"].append({"name": "@new", "mountpoint": "/srv/new"})
    assert [c.item for c in BtrfsSubvolumeAction(captured, ctx).plan(managed=[])] \
        == [f"{root_part['label']}:@new"]


def test_a_declared_block_is_echoed_back_by_a_declared_sync(tmp_path, monkeypatch):
    """Pins the ECHO-BACK of a declared `disks` block, not capture: with the
    disks declared, sync returns the declaration, so a subvolume the user wrote
    survives. Capturing a mounted-but-undeclared one is the discovery test above."""
    from dasik.lib.actions.disk_partition_action import DiskPartitionAction
    root = _subvol_machine(tmp_path, monkeypatch)
    ctx = ActionContext(target=Target(root=str(root)))
    cfg = _declared_without_the_new_subvolume()
    cfg["disks"]["disks"][0]["partitions"][1]["btrfs_subvolumes"].append(
        {"name": "@var_lib_ollama", "mountpoint": "/var/lib/ollama"})
    captured = DiskPartitionAction(cfg["disks"], ctx).import_state(managed=[])
    part = captured["disks"]["disks"][0]["partitions"][1]
    assert "@var_lib_ollama" in [s["name"] for s in part["btrfs_subvolumes"]]


# --- optional (nofail) encrypted data volume: options live in crypttab ------- #

def _captured_from_crypttab(tmp_path, crypttab):
    from dasik.lib.actions.disk_partition_action import DiskPartitionAction
    (tmp_path / "etc").mkdir(exist_ok=True)
    (tmp_path / "etc/crypttab").write_text(crypttab)

    def fake(cmd, args=None, *_rest, **_kw):
        if cmd == "cryptsetup" and args and args[0] == "status":
            return MagicMock(stdout=b"  device:  /dev/vda2\n", returncode=0)
        if cmd == "cryptsetup" and args and args[0] == "luksUUID":
            return MagicMock(stdout=b"THEUUID\n", returncode=0)
        return MagicMock(stdout=b"", returncode=0)

    action = DiskPartitionAction(_DISKS_SEED, ActionContext(target=Target(root=str(tmp_path))))
    with patch("dasik.lib.actions.disk_partition_action.Command.execute", side_effect=fake), \
         patch.object(DiskPartitionAction, "_kernel_cmdline_text",
                      return_value="root=/dev/mapper/cryptroot rw"):
        frag = action.import_state(managed=[])
    return frag["disks"]["disks"][0]["partitions"][1]


def test_sync_captures_an_optional_volume_options_from_crypttab(tmp_path):
    part = _captured_from_crypttab(
        tmp_path, "cryptroot UUID=THEUUID none "
                  "luks,fido2-device=auto,token-timeout=10s,nofail,headless=true\n")

    assert part["luks_options"] == ["token-timeout=10s", "nofail", "headless=true"]


def test_the_captured_optional_volume_replans_to_nothing(tmp_path):
    """sync -> plan silent: with nofail captured, the volume re-derives NO
    kernel parameter, so an entry without any for it is already converged."""
    part = _captured_from_crypttab(
        tmp_path, "cryptroot UUID=THEUUID none luks,token-timeout=10s,nofail\n")
    part["mountpoint"] = "/data"                  # a DATA volume, not the root
    captured = {"bootloader": "sd-boot", "initramfs": "dracut", "disks": {"disks": [
        {"device": "/dev/vda", "partitions": [part]}]}}
    JsonModel.model_validate(captured)

    (tmp_path / "boot/loader/entries").mkdir(parents=True)
    (tmp_path / "boot/loader/loader.conf").write_text("default arch\n")
    (tmp_path / "boot/loader/entries/arch.conf").write_text("title Arch\noptions rw\n")
    action = KernelCmdlineAction(expand_config(captured),
                                 ActionContext(target=Target(root=str(tmp_path))))

    assert action.plan(managed=[]) == []
