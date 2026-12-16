"""Action: write declarative files (udev rules, modprobe, profile.d, /etc/environment).

v3 domain "files": each entry is an explicit {name, content}; the on-disk
filename is the chosen name (stable identity). CREATE/DELETE by canonical path
(set-math) + MODIFY on content drift. actual() is scoped to declared paths that
exist (no directory glob). Registered config_key="__root__".
"""
from __future__ import annotations
import hashlib
import os
import re
from typing import Any, Dict, List, Optional
from .abstract_action import AbstractAction
from .initramfs.base import detect_encryption
from ..command_worker.command_worker import Command
from ..exceptions.exceptions import ConfigValidationError
from ..logging import run_logger
from ..state.change import Change, Op
from .pacman_owner import pacman_owners


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


# (config key, target directory) for the per-file sections. These /etc/*.d dirs
# are the LOCAL admin layer (package defaults live under /usr/lib/*), so sync
# discovers user-created files here — modprobe options/blacklists, udev rules,
# modules-load lists, profile.d snippets.
_SECTIONS = [
    ("udev_rules", "/etc/udev/rules.d"),
    ("modprobe_conf", "/etc/modprobe.d"),
    ("modules_load", "/etc/modules-load.d"),
    ("sysctl_d", "/etc/sysctl.d"),
    ("tmpfiles_d", "/etc/tmpfiles.d"),
    ("sddm_conf_d", "/etc/sddm.conf.d"),
    ("profile_d", "/etc/profile.d"),
]
_ENV_PATH = "/etc/environment"
_CRYPTTAB_PATH = "/etc/crypttab"

# Issue #300. A file written under here is read by systemd, which caches what it
# has already parsed — so on a LIVE target the file lands, the next plan is
# silent, and the daemon carries on with the old configuration. `systemctl
# restart` does NOT reload unit files, so restarting the unit is not a
# workaround; only a daemon-reload is.
_SYSTEMD_ETC = "/etc/systemd/"

# Where a daemon-reload is NOT the whole story: prefix -> (what reads it, what
# the user has to run). dasik never runs these itself — restarting logind can end
# the graphical session, and reloading the network stack can drop the connection
# the apply is travelling over. Say it, do not do it.
_SYSTEMD_FOLLOWUP = (
    ("/etc/systemd/logind.conf.d/", "systemd-logind",
     "systemctl restart systemd-logind"),
    ("/etc/systemd/logind.conf", "systemd-logind",
     "systemctl restart systemd-logind"),
    ("/etc/systemd/system.conf.d/", "systemd itself (PID 1)",
     "systemctl daemon-reexec"),
    ("/etc/systemd/network/", "systemd-networkd", "networkctl reload"),
    ("/etc/systemd/resolved.conf.d/", "systemd-resolved",
     "systemctl restart systemd-resolved"),
)

# /etc/systemd/system/<unit>.d/<file>.conf — the unit whose drop-in changed.
_UNIT_DROPIN_RE = re.compile(r"^/etc/systemd/(?:system|user)/([^/]+)\.d/")
_FILES_DOMAIN = "files"

# Two more places a machine keeps admin-written configuration that no
# `_SECTIONS` directory covers, discovered into `files` the way /etc/crypttab
# already is. Both were one-way streets: `apply` wrote them and `sync` could not
# read them, so capturing a machine and re-applying the capture dropped an SSH
# hardening drop-in and every Samba share it had.
#
# `(directory, suffix)`: sshd reads `Include /etc/ssh/sshd_config.d/*.conf`, so
# anything else in there is a leftover the daemon never reads (a .pacnew, an
# editor backup) and capturing it would add a file that changes nothing.
_DISCOVERED_DROP_IN_DIRS = (("/etc/ssh/sshd_config.d", ".conf"),)
# Single files, by EXACT path. /etc/samba is whitelisted rather than blacklisted
# on purpose: smbpasswd, secrets.tdb and passdb.tdb are then unreachable by
# construction, which beats a deny-list somebody has to keep complete.
_DISCOVERED_FILES = ("/etc/samba/smb.conf",)


class DropFilesAction(AbstractAction):
    """Write config snippets into /etc/... directories on the target."""

    def __init__(self, config: Any, context=None):
        super().__init__(config, context)
        cfg: Dict[str, Any] = config if isinstance(config, dict) else {}
        self._sections = {key: cfg.get(key, []) for key, _ in _SECTIONS}
        self.etc_env_lines: List[str] = cfg.get("etc_environment", [])
        self._etc_files: List[Any] = cfg.get("files", [])
        # When dracut is the generator and encryption is declared, DracutBackend
        # is the SOLE owner of /etc/crypttab (it composes the derived root entry +
        # captured non-root lines). DropFiles must yield it, or the two actions
        # rewrite the file on alternating applies (a non-idempotent oscillation).
        self._dracut_owns_crypttab = (
            cfg.get("initramfs") == "dracut" and detect_encryption(cfg)
        )

    @property
    def name(self) -> str:
        return "Drop Config Files"

    @property
    def is_optional(self) -> bool:
        return True

    # -- paths / desired state ----------------------------------------- #

    def _target(self):
        return getattr(self.context, "target", None) if self.context else None

    def _abs(self, canonical: str) -> str:
        t = self._target()
        return t.path(canonical) if t is not None else "/mnt" + canonical

    @staticmethod
    def _entry_fields(entry: Any) -> tuple:
        """Accept a dict or a FileEntry-like object."""
        if isinstance(entry, dict):
            return entry["name"], entry["content"]
        return entry.name, entry.content

    @staticmethod
    def _path_fields(entry: Any) -> tuple:
        """Accept a dict or an EtcFile-like object -> (path, content, mode|None)."""
        if isinstance(entry, dict):
            return entry["path"], entry["content"], entry.get("mode")
        return entry.path, entry.content, getattr(entry, "mode", None)

    def _desired(self) -> Dict[str, str]:
        """Canonical absolute path -> verbatim content."""
        desired: Dict[str, str] = {}
        for key, directory in _SECTIONS:
            for entry in self._sections.get(key, []):
                name, content = self._entry_fields(entry)
                desired[f"{directory}/{name}"] = content
        if self.etc_env_lines:
            desired[_ENV_PATH] = "\n".join(self.etc_env_lines) + "\n"
        for entry in self._etc_files:
            path, content, _mode = self._path_fields(entry)
            if path == _CRYPTTAB_PATH and self._dracut_owns_crypttab:
                continue   # dracut composes/writes /etc/crypttab; yield ownership
            desired[path] = content
        return desired

    def _file_modes(self) -> "Dict[str, int]":
        """Canonical path -> numeric mode, for `files` entries that request one
        (e.g. 0600 for wireguard / NetworkManager keyfiles, which the tools refuse
        to load when world-readable)."""
        modes: Dict[str, int] = {}
        for entry in self._etc_files:
            path, _content, mode = self._path_fields(entry)
            if mode:
                modes[path] = int(mode, 8)
        return modes

    def _mode_of(self, canonical: str) -> Optional[int]:
        """The file's permission bits, or None when it cannot be stat'ed."""
        try:
            return os.stat(self._abs(canonical)).st_mode & 0o777
        except OSError:
            return None

    def _read(self, canonical: str) -> str:
        with open(self._abs(canonical), "r") as f:
            return f.read()

    def _exists(self, canonical: str) -> bool:
        return os.path.exists(self._abs(canonical))

    def _is_symlink(self, canonical: str) -> bool:
        """A managed path that is a link is not the managed file. Its own seam,
        like _exists/_read, so a target-less double can stub it."""
        return os.path.islink(self._abs(canonical))

    def actual(self) -> set:
        """Declared paths that exist on disk (no directory glob)."""
        if self._target() is None:
            return set()
        return {p for p in self._desired() if self._exists(p)}

    def _needs_write(self, canonical: str, desired: str) -> bool:
        if not self._exists(canonical):
            return True
        if self._is_symlink(canonical):
            return True          # a link is not the file, whatever it reads as
        return _sha256(self._read(canonical)) != _sha256(desired)

    # -- v3 contract --------------------------------------------------- #

    def plan(self, managed):
        from ..state.set_math import compute_changes
        desired = self._desired()
        actual = self.actual()
        changes, _drift = compute_changes(
            _FILES_DOMAIN,
            desired=list(desired.keys()),
            managed=managed,
            actual=actual,
            op_install=Op.CREATE,
            op_remove=Op.DELETE,
        )
        modes = self._file_modes()
        for p in sorted(set(desired) & actual):
            reasons = []
            if self._is_symlink(p):
                # Not a content question: a link is not the file, whatever it
                # reads as. Writing through it sent the content to the link's
                # TARGET, so the file never converged and this plan repeated
                # for ever (found by `ln -s /dev/null` over a managed file).
                # Its mode is the link's, not the file's — nothing to compare.
                reasons.append("replaced by a symlink")
            else:
                if self._read(p) != desired[p]:
                    reasons.append("content drift")
                # A declared mode is desired state, not decoration: NetworkManager
                # and wg-quick refuse a keyfile anyone can read, so a file chmod'ed
                # by hand (or restored from a backup) stops working while the plan
                # stays silent. Only files that DECLARE a mode are checked — dasik
                # does not own permissions it was never told about.
                wanted = modes.get(p)
                if wanted is not None:
                    current = self._mode_of(p)
                    if current is not None and current != wanted:
                        reasons.append(f"mode drift ({current:04o} -> {wanted:04o})")
            if reasons:
                changes.append(Change(_FILES_DOMAIN, Op.MODIFY, p,
                                      reason=", ".join(reasons)))
        # One `pacman -Qo` answers for every changed path: the shadow warning
        # of each write and the keep-it note of each delete.
        owners = self._pacman_owners([c.item for c in changes])
        self._warn_shadowed([c.item for c in changes if c.op is not Op.DELETE],
                            owners)
        return [self._explain_package_file(c, owners) for c in changes]

    def _explain_package_file(self, change: Change,
                              owners: Dict[str, Optional[str]]) -> Change:
        """Say, in the plan itself, that a package file survives its removal."""
        if change.op is not Op.DELETE:
            return change
        owner = owners.get(change.item)
        if not owner:
            return change
        return Change(change.domain, change.op, change.item,
                      reason=f"{change.reason}; owned by {owner} — a package file "
                             "is left in place, not deleted")

    def _warn_shadowed(self, paths: List[str],
                       owners: Dict[str, Optional[str]]) -> None:
        """Warn for each declared file that overrides one a package ships.

        Overriding is a legitimate thing to declare (the fingerprint PAM
        snippets do exactly that), but pacman will then leave a `.pacnew` beside
        it on every upgrade and the override never picks the change up — which
        for a PAM file is how a machine stops accepting logins months later. So:
        say it, do not refuse it.
        """
        for path in paths:
            owner = owners.get(path)
            vendor = self._vendor_copy(path)
            if not owner and not vendor:
                continue
            source = f"the {owner} package" if owner else f"the vendor file {vendor}"
            run_logger.get().warning(
                f"{path} overrides {source}",
                detail="pacman will write a .pacnew next to it on upgrade; this "
                       "declaration will NOT pick those changes up. Intentional "
                       "for a deliberate override — check it after a big update.",
            )

    def _pacman_owners(self, paths: List[str]) -> Dict[str, Optional[str]]:
        """``{path: package}`` for *paths*, in one `pacman -Qo` (see
        :func:`pacman_owner.pacman_owners`): a name when a package owns the
        path, ``""`` when one does under a name pacman printed unreadably,
        None when nothing does or the probe failed."""
        return pacman_owners(paths, self._target()) if paths else {}

    def _effective_env_lines(self) -> "Optional[List[str]]":
        """The settings in /etc/environment, or None when it cannot be read.

        Comments and blank lines are not settings: an untouched Arch install
        ships a header of comments and nothing else, which must capture as
        nothing rather than as five comment lines.
        """
        try:
            text = self._read(_ENV_PATH)
        except OSError:
            return None
        return [ln for ln in text.splitlines()
                if ln.strip() and not ln.lstrip().startswith("#")]

    def _vendor_copy(self, path: str) -> Optional[str]:
        """The /usr/lib counterpart of an /etc file, when one exists.

        Arch ships PAM defaults in /usr/lib/pam.d (plasmalogin, polkit-1,
        kde-fingerprint): nothing under /etc owns them, so `pacman -Qo` finds
        nothing, yet an /etc/pam.d file shadows them completely.
        """
        if not path.startswith("/etc/"):
            return None
        vendor = "/usr/lib/" + path[len("/etc/"):]
        try:
            full = self._abs(vendor)
        except AttributeError:          # no usable target (unit-test doubles)
            return None
        return vendor if os.path.exists(full) else None

    def managed_keys(self) -> dict:
        return {_FILES_DOMAIN: sorted(self._desired().keys())}

    # -- discovery (sync from an empty seed) --------------------------- #

    def _discover_section(self, directory: str) -> "List[dict]":
        """User-created files in <directory>: {name, content} for every regular
        file that is not a symlink and not owned by a package. Symlinks and
        package-owned files are the distro's own defaults — capturing them would
        re-encode what a package already provides."""
        base = self._abs(directory)
        out: List[dict] = []
        try:
            names = sorted(os.listdir(base))
        except OSError:
            return out
        regular = [name for name in names
                   if not os.path.islink(os.path.join(base, name))
                   and os.path.isfile(os.path.join(base, name))]
        # A package-owned file is a package default, not local admin config.
        # Best-effort: a probe that cannot answer reads as "not owned", so a
        # genuinely local file is never dropped. One `pacman -Qo` for the
        # whole directory; the canonical path is what pacman sees in the target.
        owners = self._pacman_owners([f"{directory}/{name}" for name in regular])
        for name in regular:
            abs_p = os.path.join(base, name)
            if owners.get(f"{directory}/{name}") is not None:
                continue
            try:
                with open(abs_p, "r") as f:
                    out.append({"name": name, "content": f.read()})
            except OSError:
                continue
        return out

    def _discover_crypttab(self) -> "Optional[str]":
        """The verbatim /etc/crypttab if it has any real (non-comment, non-blank)
        entry — e.g. an encrypted random-key swap that the disks/LUKS config does
        not otherwise describe. None when absent or only comments."""
        try:
            with open(self._abs(_CRYPTTAB_PATH), "r") as f:
                text = f.read()
        except OSError:
            return None
        real = [ln for ln in text.splitlines()
                if ln.strip() and not ln.lstrip().startswith("#")]
        return text if real else None

    def _discover_paths(self) -> "List[tuple]":
        """`[(path, content)]` for the extra well-known locations.

        Same two filters as :meth:`_discover_section` — a symlink or a
        package-owned file is the distro's own default, and re-encoding it into
        the config changes nothing — applied here per absolute path.
        """
        out: List[tuple] = []
        for directory, suffix in _DISCOVERED_DROP_IN_DIRS:
            base = self._abs(directory)
            try:
                names = sorted(os.listdir(base))
            except OSError:
                continue
            for name in names:
                if not name.endswith(suffix):
                    continue
                out.append((f"{directory}/{name}", os.path.join(base, name)))
        out.extend((path, self._abs(path)) for path in _DISCOVERED_FILES)

        regular = [(canonical, abs_p) for canonical, abs_p in out
                   if not os.path.islink(abs_p) and os.path.isfile(abs_p)]
        owners = self._pacman_owners([canonical for canonical, _ in regular])
        found: List[tuple] = []
        for canonical, abs_p in regular:
            if owners.get(canonical) is not None:
                continue
            try:
                with open(abs_p, "r") as f:
                    found.append((canonical, f.read()))
            except OSError:
                continue
        return found

    def import_state(self, managed=None) -> dict:
        actual = self.actual()
        discover = self._target() is not None
        result: Dict[str, Any] = {}
        for key, directory in _SECTIONS:
            by_name: Dict[str, str] = {}
            order: List[str] = []
            # declared entries first (refresh manual edits) ...
            for entry in self._sections.get(key, []):
                name, content = self._entry_fields(entry)
                canonical = f"{directory}/{name}"
                if canonical in actual:
                    content = self._read(canonical)
                if name not in by_name:
                    order.append(name)
                by_name[name] = content
            # ... then discovered local files not already declared.
            if discover:
                for d in self._discover_section(directory):
                    if d["name"] not in by_name:
                        order.append(d["name"])
                        by_name[d["name"]] = d["content"]
            result[key] = [{"name": n, "content": by_name[n]} for n in order]

        # Read the file whenever it is THERE, not only when the config already
        # declared it. It belongs to the `pam` package, so file discovery skips
        # it on purpose, and the old `if _ENV_PATH in actual` (declared paths
        # that exist) meant a first capture of a machine with a customised
        # /etc/environment silently dropped every line in it.
        #
        # The stock file is nothing but comments, so "has effective lines" is
        # exactly the question "did somebody put something here".
        env_lines = self._effective_env_lines()
        if env_lines is not None:
            result["etc_environment"] = env_lines
        else:
            result["etc_environment"] = list(self.etc_env_lines)

        files_out = []
        seen_paths = set()
        for entry in self._etc_files:
            path, content, mode = self._path_fields(entry)
            if path in actual:
                content = self._read(path)
            out_entry: Dict[str, Any] = {"path": path, "content": content}
            if mode:
                out_entry["mode"] = mode
            files_out.append(out_entry)
            seen_paths.add(path)
        if discover:
            # WireGuard tunnels (/etc/wireguard/*.conf and the NM keyfiles with
            # type=wireguard) are NOT discovered here: WireguardAction owns them
            # and captures them as the `wireguard` block. Discovering them here
            # too reported the same private key twice — the entry carried mode
            # 0600 while the toggle contributed the path without one, so the two
            # never compared equal and subtract_contributions stripped neither.
            if _CRYPTTAB_PATH not in seen_paths:
                crypttab = self._discover_crypttab()
                if crypttab is not None:
                    files_out.append({"path": _CRYPTTAB_PATH, "content": crypttab})
            for path, content in self._discover_paths():
                if path not in seen_paths:
                    files_out.append({"path": path, "content": content})
                    seen_paths.add(path)
        result["files"] = files_out
        return result

    @staticmethod
    def _ensure_parent(parent: str, canonical: str) -> None:
        """Make the parent directory, or say exactly what is standing there.

        `os.makedirs` fails with a bare errno when a component of the path is
        not a usable directory, and the whole apply then dies naming nothing:

            FileExistsError: [Errno 17] File exists: '/mnt/etc/sysctl.d'

        A symlink that RESOLVES is written through on purpose — pointing an
        /etc/*.d at another filesystem is a real setup, and that is what the
        admin asked for. Only the broken shapes are refused.
        """
        try:
            os.makedirs(parent, exist_ok=True)
            return
        except OSError as e:
            if os.path.islink(parent):
                raise ConfigValidationError(
                    f"the parent of {canonical} is a symlink to "
                    f"{os.readlink(parent)!r}, which does not resolve on the "
                    "target, so the file has nowhere to go. Point it somewhere "
                    "that exists, or drop the link.") from e
            if os.path.exists(parent) and not os.path.isdir(parent):
                raise ConfigValidationError(
                    f"the parent of {canonical} is not a directory: something "
                    "else is already in that place on the target. Move it out "
                    "of the way, or point the declaration elsewhere.") from e
            raise

    @staticmethod
    def _write_content(path: str, content: str, mode: Optional[int]) -> None:
        """Write a managed file, and never let a secret exist world-readable.

        A declared mode is there because the content IS a secret — a WireGuard
        or NetworkManager private key. Writing the content and chmod'ing after
        put that key on disk readable by every user for the length of the write,
        and left it that way for good if the process died in between.

        So the mode is on the descriptor before any content reaches it:
        O_CREAT's mode argument covers a new file, and fchmod covers one that
        already existed — O_CREAT does not touch the mode of an existing file,
        which is the case that matters (a key left at 0644 by an older dasik).

        A symlink in the managed path is REMOVED first rather than written
        through: following it would send dasik's content to the link's target —
        a file it does not manage, at the target's permissions, which for a
        secret is the same leak by another route — and leave the managed path
        still a link, so the next plan asks for the same write again, for ever.
        The removal lives here, on the only code path that writes, so every
        caller gets it — and so does :meth:`_ensure_parent`, which turns a
        parent that cannot hold the file into a message that names it instead
        of a bare `FileExistsError: [Errno 17]`.
        """
        DropFilesAction._ensure_parent(os.path.dirname(path), path)
        if os.path.islink(path):
            os.remove(path)
        if mode is None:
            with open(path, "w") as f:
                f.write(content)
            return
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w") as f:
            f.write(content)

    def apply(self, changes) -> None:
        if self._target() is None:
            return
        desired = self._desired()
        modes = self._file_modes()
        writes = [c.item for c in changes if c.op in (Op.CREATE, Op.MODIFY)]
        deletes = [c.item for c in changes if c.op is Op.DELETE]

        for canonical in writes:                    # additive first
            self._write_file(canonical, desired.get(canonical, ""), modes)

        owners = self._pacman_owners(deletes)
        for canonical in deletes:
            # The declaration OVERRODE whatever the package ships; dropping it
            # undoes the override, and removing the path would go further than
            # that — `pacman -Qkk` then reports the file missing and the next
            # upgrade of that package silently puts it back. dasik refuses to
            # capture a package file (see import_state); it must not delete one
            # either. A probe that fails means "unknown", and unknown deletes.
            owner = owners.get(canonical)
            if owner:
                run_logger.get().warning(
                    f"{canonical} is owned by the {owner} package",
                    detail="the declaration that overrode it is gone, so dasik "
                           "stops managing the file — but it is left in place. "
                           f"Reinstall {owner} to get the package's own version "
                           "back.")
                continue
            path = self._abs(canonical)
            if os.path.exists(path):
                os.remove(path)

        # A file systemd reads is not configuration until systemd re-reads it.
        self._reload_systemd(writes + deletes)

    # -- systemd sees a file only after a reload (issue #300) ----------- #

    @staticmethod
    def _systemd_followup(canonical: str) -> Optional[str]:
        """What a daemon-reload will NOT do for *canonical*, or None."""
        for prefix, reader, command in _SYSTEMD_FOLLOWUP:
            if canonical.startswith(prefix):
                return (f"{reader} re-reads this on restart, not on "
                        f"daemon-reload — run `{command}` when convenient")
        match = _UNIT_DROPIN_RE.match(canonical)
        if match:
            unit = match.group(1)
            return (f"systemd has re-read it, but a running {unit} keeps its old "
                    f"configuration until `systemctl restart {unit}`")
        return None

    def _reload_systemd(self, touched: List[str]) -> None:
        """Reload systemd when a file it reads changed on a live target.

        Skipped for an install target: there is no systemd running under /mnt to
        reload, and its first boot reads every unit and drop-in there is.
        """
        target = self._target()
        if target is None or target.is_chroot:
            return
        paths = sorted({p for p in touched if p.startswith(_SYSTEMD_ETC)})
        if not paths:
            return
        Command.execute("systemctl", ["daemon-reload"], target=target)
        for canonical in paths:
            followup = self._systemd_followup(canonical)
            if followup:
                run_logger.get().warning(
                    f"{canonical} changed and systemd was reloaded",
                    detail=followup)

    def _write_file(self, canonical: str, content: str, modes: Dict[str, int]) -> None:
        """Write a managed file by its canonical path, replacing whatever is in
        its place — a symlink included, and never through a world-readable
        window. Both live in :meth:`_write_content`; this only resolves the path
        and the file's declared mode."""
        self._write_content(self._abs(canonical), content, modes.get(canonical))

    # -- legacy is_needed / execute / verify (old executor path) ------- #


    def verify(self) -> bool:
        return not any(self._needs_write(p, c) for p, c in self._desired().items())
