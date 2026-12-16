"""A converged packages plan asks pacman each question once.

`plan()` used to start with ``explicit = self.actual()`` and never read the
result: four queries (`-Qqe`, `-Sg`, `-Qq`, `-T`, ~0.4 s on the torre,
2026-12-16) that only `sync` needs, each asked again a few lines further down.
"""
from unittest.mock import MagicMock, patch

from dasik.lib.actions.action_context import ActionContext
from dasik.lib.actions.packages_action import PackagesAction
from dasik.lib.target.target import Target
from tests.support.pacman import pacman_double


def _plan(cfg, managed, **machine):
    double = pacman_double(**machine)
    action = PackagesAction(cfg, ActionContext(target=Target(root="/")))
    with patch("dasik.lib.actions.packages_action.Command.execute", side_effect=double), \
         patch("dasik.lib.actions.packages_action.run_logger.get", return_value=MagicMock()):
        changes = action.plan(managed=managed)
    return changes, double.calls_for("pacman")


def test_a_converged_plan_asks_each_question_once():
    """Installed list, group membership, and the explicit list for the install
    reason every repo package carries (``explicit`` unless declared)."""
    changes, calls = _plan({"packages": ["vim", "xorg"]}, managed=["vim", "xorg"],
                           installed=["vim", "xorg-server"],
                           groups={"xorg": ["xorg-server"]})
    assert changes == []
    assert calls == [["-Qq"], ["-Sg", "vim", "xorg"], ["-Qqe"]]


def test_a_declared_reason_reads_the_explicit_list_once():
    changes, calls = _plan({"packages": [{"name": "vim", "reason": "dep"}]},
                           managed=["vim"], installed=["vim"], explicit=[])
    assert changes == []
    assert calls.count(["-Qqe"]) == 1
    assert calls.count(["-Qq"]) == 1


def test_a_missing_package_is_still_planned():
    changes, calls = _plan({"packages": ["vim", "htop"]}, managed=["vim"],
                           installed=["vim"])
    assert [(c.op.name, c.item) for c in changes] == [("INSTALL", "htop")]
    assert calls.count(["-T", "htop"]) == 1
