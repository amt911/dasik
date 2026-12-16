"""`plan` asks systemd only about the units it reasons about, in one process.

The set math of a plan needs A only where it meets the declared (D) and the
forced-off (F) units: INSTALL = D \\ A and forced removals = F ∩ A; removals of
owned units (M \\ D) and drift do not read A at all. `actual()` lists every
enabled unit on the machine (`systemctl list-unit-files`, 0.85 s on the torre,
2026-12-16) because `sync` needs all of them; one `systemctl is-enabled` over
D ∪ F costs 0.006 s and is the probe that also sees template instances and the
chroot enablements the listing misses.

The contract measured on the host (systemd 262): one stdout line per unit
named, in order, `not-found` included. An older systemd that drops the line of
a unit it cannot find would shift every answer after it, so a reply whose line
count does not match is not read positionally — each unit is asked alone.
"""
from types import SimpleNamespace

from dasik.lib.actions.systemd_action import SystemdAction
from dasik.lib.state.change import Op


class FakeSystemctl:
    def __init__(self, states, drop_not_found=False):
        self.states = states
        self.drop_not_found = drop_not_found
        self.calls = []

    def __call__(self, cmd, args, **kw):
        self.calls.append(list(args))
        assert cmd == "systemctl"
        if args[0] == "list-unit-files":
            raise AssertionError("plan must not list every unit file")
        lines = []
        for unit in args[1:]:
            state = self.states.get(unit, "not-found")
            if state == "not-found" and self.drop_not_found:
                continue
            lines.append(state)
        return SimpleNamespace(returncode=0, stdout=("\n".join(lines) + "\n").encode(),
                               stderr=b"")


def _plan(monkeypatch, cfg, states, managed=(), **fake_kw):
    fake = FakeSystemctl(states, **fake_kw)
    monkeypatch.setattr("dasik.lib.actions.systemd_action.Command.execute", fake)
    action = SystemdAction(cfg, SimpleNamespace(target=SimpleNamespace(root="/")))
    changes = action.plan(managed=list(managed))
    return [(c.op, c.item) for c in changes], fake.calls


def test_one_is_enabled_for_every_declared_and_forced_unit(monkeypatch):
    changes, calls = _plan(
        monkeypatch,
        {"enable_units": ["sshd.service", "ufw.service"],
         "enable_sockets": ["cups.socket"],
         "disable_units": ["bluetooth.service"]},
        {"sshd.service": "enabled", "ufw.service": "disabled",
         "cups.socket": "enabled", "bluetooth.service": "enabled"})
    assert calls == [["is-enabled", "sshd.service", "ufw.service", "cups.socket",
                      "bluetooth.service"]]
    assert changes == [(Op.ENABLE, "ufw.service"), (Op.DISABLE, "bluetooth.service")]


def test_only_the_word_enabled_counts(monkeypatch):
    """`static`, `indirect`, `alias`, `not-found` are not an enablement — the
    same reading the one-unit probe always had."""
    changes, _calls = _plan(
        monkeypatch,
        {"enable_units": ["a.service", "b.service", "c.service", "d.service"]},
        {"a.service": "static", "b.service": "indirect", "c.service": "enabled"})
    assert changes == [(Op.ENABLE, "a.service"), (Op.ENABLE, "b.service"),
                       (Op.ENABLE, "d.service")]


def test_a_reply_short_of_a_line_is_asked_again_unit_by_unit(monkeypatch):
    changes, calls = _plan(
        monkeypatch,
        {"enable_units": ["gone.service", "sshd.service"]},
        {"sshd.service": "enabled"}, drop_not_found=True)
    assert changes == [(Op.ENABLE, "gone.service")]
    assert calls[1:] == [["is-enabled", "gone.service"], ["is-enabled", "sshd.service"]]


def test_nothing_declared_asks_systemd_nothing(monkeypatch):
    changes, calls = _plan(monkeypatch, {"enable_units": []},
                           {"old.service": "enabled"}, managed=["old.service"])
    assert changes == [(Op.DISABLE, "old.service")]
    assert calls == []


def test_an_enabled_forced_off_template_instance_is_disabled(monkeypatch):
    """`list-unit-files` never shows a template instance, so `main` could not see
    an enabled getty@tty2.service it was told to keep off: no DISABLE, ever.
    `is-enabled` answers for instances, and the forced removal now fires."""
    changes, _calls = _plan(monkeypatch, {"disable_units": ["getty@tty2.service"]},
                            {"getty@tty2.service": "enabled"})
    assert changes == [(Op.DISABLE, "getty@tty2.service")]
