"""DropFiles asks pacman about every path of a plan — and of a discovery — at once.

Each changed file needs "does a package own this?" (the shadow warning for a
write, the keep-it note for a delete). One `pacman -Qo` per path cost a torre
`plan` 31 processes and ~3.9 s (2026-12-16); one call with every path costs
0.13 s and answers the same question.
"""
from types import SimpleNamespace
from unittest.mock import patch

from dasik.lib.actions.action_context import ActionContext
from dasik.lib.actions.drop_files_action import DropFilesAction
from dasik.lib.state.change import Op
from dasik.lib.target.target import Target

from .test_pacman_owner import FakePacman


def _action(tmp_path, paths):
    cfg = {"files": [{"path": p, "content": "x\n"} for p in paths]}
    return DropFilesAction(cfg, ActionContext(target=Target(root=str(tmp_path))))


def _qo_calls(fake):
    return [args for cmd, args in fake.calls if cmd == "pacman" and args[:1] == ["-Qo"]]


def _run(fake, fn):
    def execute(cmd, args, **kw):
        if cmd == "pacman" and args[:1] == ["-Qo"]:
            return fake(cmd, args, **kw)
        return SimpleNamespace(returncode=1, stdout=b"", stderr=b"")

    with patch("dasik.lib.actions.drop_files_action.Command.execute", side_effect=execute), \
         patch("dasik.lib.actions.drop_files_action.run_logger") as logger:
        return fn(), logger.get.return_value


def test_a_plan_with_many_new_files_asks_pacman_once(tmp_path):
    paths = ["/etc/pam.d/sudo", "/etc/keyd/default.conf", "/etc/pacman.conf"]
    fake = FakePacman()
    changes, log = _run(fake, lambda: _action(tmp_path, paths).plan(managed=[]))
    assert sorted(c.item for c in changes) == sorted(paths)
    assert _qo_calls(fake) == [["-Qo", *sorted(paths)]]
    warned = " ".join(str(c) for c in log.warning.call_args_list)
    assert "/etc/pam.d/sudo overrides the sudo package" in warned
    assert "/etc/pacman.conf overrides the pacman package" in warned
    assert "/etc/keyd/default.conf" not in warned


def test_writes_and_deletes_share_the_one_call(tmp_path):
    """A removed package file is kept, and the plan says so — from the same
    batch that decided the shadow warnings."""
    fake = FakePacman()
    changes, _log = _run(fake, lambda: _action(tmp_path, ["/etc/keyd/default.conf"])
                         .plan(managed=["/etc/pam.d/sudo", "/etc/keyd/default.conf"]))
    by_item = {c.item: c for c in changes}
    assert by_item["/etc/pam.d/sudo"].op is Op.DELETE
    assert "owned by sudo" in by_item["/etc/pam.d/sudo"].reason
    assert len(_qo_calls(fake)) == 1


def test_a_converged_plan_asks_pacman_nothing(tmp_path):
    (tmp_path / "etc/keyd").mkdir(parents=True)
    (tmp_path / "etc/keyd/default.conf").write_text("x\n")
    fake = FakePacman()
    changes, _log = _run(fake, lambda: _action(tmp_path, ["/etc/keyd/default.conf"])
                         .plan(managed=["/etc/keyd/default.conf"]))
    assert changes == []
    assert _qo_calls(fake) == []


def test_apply_asks_once_for_every_delete(tmp_path):
    for rel in ("etc/a.conf", "etc/b.conf"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("x\n")
    action = _action(tmp_path, [])
    fake = FakePacman(owners={"/etc/a.conf": "pkg-a"})

    def apply():
        changes = action.plan(managed=["/etc/a.conf", "/etc/b.conf"])
        fake.calls.clear()
        action.apply(changes)

    _run(fake, apply)
    assert _qo_calls(fake) == [["-Qo", "/etc/a.conf", "/etc/b.conf"]]
    assert (tmp_path / "etc/a.conf").exists()        # a package's: kept
    assert not (tmp_path / "etc/b.conf").exists()    # dasik's own: deleted


def test_discovery_asks_once_per_directory(tmp_path):
    conf = tmp_path / "etc/modprobe.d"
    conf.mkdir(parents=True)
    for name in ("mine.conf", "theirs.conf", "also-mine.conf"):
        (conf / name).write_text(f"{name}\n")
    fake = FakePacman(owners={"/etc/modprobe.d/theirs.conf": "kmod"})
    found, _log = _run(fake, lambda: _action(tmp_path, [])
                       ._discover_section("/etc/modprobe.d"))
    assert [f["name"] for f in found] == ["also-mine.conf", "mine.conf"]
    assert len(_qo_calls(fake)) == 1
