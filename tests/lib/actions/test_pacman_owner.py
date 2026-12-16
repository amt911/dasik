"""`pacman_owners`: who owns each of many paths, in one `pacman -Qo`.

Four actions asked pacman one path at a time — 31 processes and ~3.9 s of a
torre `plan` (measured 2026-12-16), against 0.13 s for one call carrying every
path. The fake below speaks the contract measured on the host that day
(pacman 7.1):

* an owned path prints ``<path> is owned by <pkg> <version>`` on stdout — but
  the PRINTED path is pacman's resolution of it (``/bin/ls`` comes back as
  ``/usr/bin/ls``), and a directory prints one line per owning package;
* an unowned or missing path prints ``error: No package owns <path>`` on
  stderr, with the path exactly as given;
* the exit code counts the errors, so it says nothing about any single path.

Whatever the batch cannot map back with certainty is asked again on its own,
which is exactly the old one-path question and its old answer.
"""
from types import SimpleNamespace

from dasik.lib.actions.pacman_owner import pacman_owners


OWNERS = {"/etc/pacman.conf": "pacman", "/usr/bin/ls": "coreutils",
          "/etc/pam.d/sudo": "sudo"}
RESOLVED = {"/bin/ls": "/usr/bin/ls"}


class FakePacman:
    """`pacman -Qo` as measured: stdout for owners, stderr for the rest."""

    def __init__(self, owners=None, resolved=None, raises=False, english=True):
        self.owners = OWNERS if owners is None else owners
        self.resolved = RESOLVED if resolved is None else resolved
        self.raises = raises
        self.english = english
        self.calls = []

    def __call__(self, cmd, args, **kw):
        self.calls.append((cmd, list(args)))
        if self.raises:
            raise FileNotFoundError("pacman")
        assert cmd == "pacman" and args[0] == "-Qo"
        out, err = [], []
        for path in args[1:]:
            printed = self.resolved.get(path, path)
            owner = self.owners.get(printed)
            if isinstance(owner, list):
                out += [f"{printed} is owned by {o} 1.0-1" for o in owner]
            elif owner:
                out.append(f"{printed} {'is owned by' if self.english else 'pertenece a'}"
                           f" {owner} 1.0-1")
            else:
                err.append(f"error: No package owns {path}" if self.english
                           else f"error: Ningún paquete contiene {path}")
        return SimpleNamespace(returncode=len(err),
                               stdout=("\n".join(out) + "\n").encode(),
                               stderr=("\n".join(err) + "\n").encode())


def _owners(monkeypatch, fake, paths):
    monkeypatch.setattr("dasik.lib.actions.pacman_owner.Command.execute", fake)
    return pacman_owners(paths, target=None)


def test_many_paths_cost_one_pacman_call(monkeypatch):
    fake = FakePacman()
    got = _owners(monkeypatch, fake,
                  ["/etc/pacman.conf", "/etc/keyd/default.conf", "/etc/pam.d/sudo"])
    assert got == {"/etc/pacman.conf": "pacman",
                   "/etc/keyd/default.conf": None,
                   "/etc/pam.d/sudo": "sudo"}
    assert len(fake.calls) == 1


def test_a_path_pacman_prints_differently_is_asked_again_alone(monkeypatch):
    fake = FakePacman()
    got = _owners(monkeypatch, fake, ["/bin/ls", "/etc/pacman.conf"])
    assert got == {"/bin/ls": "coreutils", "/etc/pacman.conf": "pacman"}
    assert fake.calls[1:] == [("pacman", ["-Qo", "/bin/ls"])]


def test_a_directory_with_several_owners_names_the_first(monkeypatch):
    fake = FakePacman(owners={"/etc/": ["akonadi", "bash"]})
    assert _owners(monkeypatch, fake, ["/etc/"]) == {"/etc/": "akonadi"}


def test_output_it_cannot_read_falls_back_to_the_exit_code(monkeypatch):
    """A localized pacman: the batch maps nothing, so each path is asked alone,
    and an owned path then reads as owned with no readable name (``""``)."""
    fake = FakePacman(english=False)
    got = _owners(monkeypatch, fake, ["/etc/pacman.conf", "/etc/keyd/default.conf"])
    assert got == {"/etc/pacman.conf": "", "/etc/keyd/default.conf": None}
    assert len(fake.calls) == 3


def test_a_probe_that_cannot_run_answers_unknown_for_every_path(monkeypatch):
    fake = FakePacman(raises=True)
    got = _owners(monkeypatch, fake, ["/etc/pacman.conf", "/etc/pam.d/sudo"])
    assert got == {"/etc/pacman.conf": None, "/etc/pam.d/sudo": None}


def test_no_paths_no_process(monkeypatch):
    fake = FakePacman()
    assert _owners(monkeypatch, fake, []) == {}
    assert fake.calls == []


def test_a_repeated_path_is_asked_once(monkeypatch):
    fake = FakePacman()
    got = _owners(monkeypatch, fake, ["/etc/pacman.conf", "/etc/pacman.conf"])
    assert got == {"/etc/pacman.conf": "pacman"}
    assert fake.calls == [("pacman", ["-Qo", "/etc/pacman.conf"])]


def test_the_target_reaches_pacman(monkeypatch):
    seen = {}

    def fake(cmd, args, **kw):
        seen.update(kw)
        return SimpleNamespace(returncode=1, stdout=b"",
                               stderr=b"error: No package owns /x\n")

    monkeypatch.setattr("dasik.lib.actions.pacman_owner.Command.execute", fake)
    target = object()
    pacman_owners(["/x"], target=target)
    assert seen["target"] is target
