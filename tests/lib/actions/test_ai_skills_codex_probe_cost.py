"""`codex plugin list` is asked only when nothing on disk can answer.

Measured on the torre, 2026-12-16 (codex-cli 0.175.0): `codex plugin list`
takes 0.8 s while codex's cache of the remote catalog is fresh and 137-154 s
when it is not — it downloads the whole catalog, ~175 MB, `--json` included.
Every plan that declared a codex plugin paid that, to learn that one plugin
was installed.

Codex leaves its own record of a remote-catalog install on disk:
``~/.codex/plugins/cache/<marketplace>/<plugin>/.codex-remote-plugin-install.json``
(seven markers there for the seven plugins `codex plugin list` called
installed). That marker is read first; the CLI is asked only for a declared
remote plugin that has none. A plugin of a REGISTERED marketplace (a git one)
never needs the CLI: for those codex's own idea of "installed" is
`config.toml` itself (measured in a guest, see guest-codex-plugin.sh).

The trade, chosen by the user: a remote plugin disabled from the web keeps its
marker, so `plan` does not see that until the marker goes.
"""
from unittest.mock import MagicMock

import pytest

from dasik.lib.actions.action_context import ActionContext
from dasik.lib.actions.ai_skills_action import AiSkillsAction
from dasik.lib.actions.ai_skills_state import codex_remote_installs
from dasik.lib.target.target import Target

_REMOTE = {"name": "superpowers", "method": "codex-plugin",
           "marketplace": {"name": "openai-curated-remote"}}
_GIT = {"name": "21st", "method": "codex-plugin",
        "marketplace": {"name": "21st-dev",
                        "source": "https://github.com/21st-dev/magic-mcp.git"}}
_REMOTE_ID = "andres:codex:plugin:superpowers@openai-curated-remote"
_GIT_ID = "andres:codex:plugin:21st@21st-dev"

_IN_SCOPE = ("MARKETPLACE  ROOT\n"
             "21st-dev     /home/andres/.codex/.tmp/marketplaces/21st-dev\n")
_INSTALLED = ("Marketplace `openai-curated-remote`\nRemote catalog\n\n"
              "PLUGIN                              STATUS              VERSION\n"
              "superpowers@openai-curated-remote   installed, enabled  7.1.0\n")
_NOT_INSTALLED = _INSTALLED.replace("installed, enabled", "not installed     ")


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    monkeypatch.setattr("dasik.lib.actions.ai_skills_action.run_logger.get",
                        lambda: MagicMock())


def _machine(tmp_path, registry="", markers=()):
    (tmp_path / "etc").mkdir(parents=True, exist_ok=True)
    (tmp_path / "etc/passwd").write_text(
        "root:x:0:0::/root:/bin/bash\n"
        "andres:x:1000:1000::/home/andres:/bin/bash\n")
    codex = tmp_path / "home/andres/.codex"
    codex.mkdir(parents=True, exist_ok=True)
    (codex / "config.toml").write_text(registry)
    for plugin_id in markers:
        plugin, market = plugin_id.split("@")
        folder = codex / "plugins/cache" / market / plugin
        folder.mkdir(parents=True, exist_ok=True)
        (folder / ".codex-remote-plugin-install.json").write_text(
            '{"schema_version": 1, "remote_plugin_id": "plugins~x"}\n')
    return tmp_path


def _codex(monkeypatch, plugin_list=_INSTALLED, marketplaces=_IN_SCOPE):
    """The codex CLI behind `su`, recording which listing was asked for."""
    asked = []

    def fake(binary, args, **kwargs):
        script = " ".join(str(a) for a in args)
        if "codex plugin marketplace list" in script:
            asked.append("marketplace list")
            out = marketplaces
        elif "codex plugin list" in script:
            asked.append("plugin list")
            out = plugin_list
        else:
            out = ""
        return MagicMock(returncode=0, stdout=out.encode(), stderr=b"")

    monkeypatch.setattr("dasik.lib.actions.ai_skills_action.Command.execute",
                        staticmethod(fake))
    return asked


def _action(root, entries):
    return AiSkillsAction(
        {"users": [{"username": "andres"}], "ai_skills": {"entries": entries}},
        ActionContext(target=Target(root=str(root))))


def _items(changes):
    return [(c.op.name, c.item) for c in changes]


_GIT_REGISTRY = ('[marketplaces.21st-dev]\nsource_type = "git"\n'
                 'source = "https://github.com/21st-dev/magic-mcp.git"\n')


def test_a_remote_plugin_with_codex_s_marker_needs_no_cli(tmp_path, monkeypatch):
    asked = _codex(monkeypatch)
    root = _machine(tmp_path, markers=["superpowers@openai-curated-remote"])
    assert _action(root, [_REMOTE]).plan(managed=[_REMOTE_ID]) == []
    assert "plugin list" not in asked


def test_without_a_marker_the_cli_answers_once(tmp_path, monkeypatch):
    asked = _codex(monkeypatch, plugin_list=_INSTALLED)
    assert _action(_machine(tmp_path), [_REMOTE]).plan(managed=[_REMOTE_ID]) == []
    assert asked.count("plugin list") == 1


def test_a_missing_remote_plugin_is_planned_with_one_listing_of_each(tmp_path,
                                                                    monkeypatch):
    """The create also wakes the reachability warning, which needs both
    listings again: it must reuse the answers the scan already has."""
    asked = _codex(monkeypatch, plugin_list=_NOT_INSTALLED, marketplaces=_IN_SCOPE)
    root = _machine(tmp_path, registry=_GIT_REGISTRY)
    changes = _action(root, [_REMOTE]).plan(managed=[])
    assert ("CREATE", _REMOTE_ID) in _items(changes)
    assert asked.count("plugin list") == 1
    assert asked.count("marketplace list") == 1


def test_a_git_marketplace_plugin_is_decided_by_the_registry(tmp_path, monkeypatch):
    asked = _codex(monkeypatch)
    root = _machine(tmp_path, registry=_GIT_REGISTRY)
    changes = _action(root, [_GIT]).plan(managed=[])
    assert _items(changes) == [("CREATE", _GIT_ID)]
    assert "plugin list" not in asked


def test_a_second_plan_asks_again(tmp_path, monkeypatch):
    """`verify()` re-plans the same action after apply: a listing kept from
    before the install would report the plugin missing."""
    asked = _codex(monkeypatch, plugin_list=_NOT_INSTALLED)
    action = _action(_machine(tmp_path), [_REMOTE])
    action.plan(managed=[])
    action.plan(managed=[])
    assert asked.count("plugin list") == 2


def test_the_reader_names_every_marked_remote_install(tmp_path):
    root = _machine(tmp_path, markers=["superpowers@openai-curated-remote",
                                       "gmail@openai-curated-remote"])
    # A plugin cache with no marker is a git marketplace's copy, not a remote
    # install: the registry speaks for those.
    (root / "home/andres/.codex/plugins/cache/openai-curated/superpowers/2f1a").mkdir(
        parents=True)
    assert codex_remote_installs(str(root / "home/andres")) == {
        "superpowers@openai-curated-remote", "gmail@openai-curated-remote"}


def test_the_reader_answers_nothing_without_a_cache(tmp_path):
    assert codex_remote_installs(str(tmp_path)) == set()


def test_a_remote_plugin_the_registry_disables_is_not_explained_by_its_marker(tmp_path):
    """`enabled = false` is codex's own word that the plugin is off: the marker
    stays on disk, and the registry wins."""
    root = _machine(tmp_path,
                    registry='[plugins."gmail@openai-curated-remote"]\nenabled = false\n',
                    markers=["superpowers@openai-curated-remote",
                             "gmail@openai-curated-remote"])
    assert codex_remote_installs(str(root / "home/andres")) == {
        "superpowers@openai-curated-remote"}


def test_removing_a_codex_plugin_takes_codex_s_marker_with_it(tmp_path, monkeypatch):
    """dasik's own removal must leave nothing that reads as installed: a marker
    surviving `codex plugin remove` would make a later re-declaration plan
    nothing, for ever. The marker only, never the folder around it."""
    ran = []

    def fake(binary, args, **kwargs):
        ran.append(" ".join(str(a) for a in args))
        return MagicMock(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr("dasik.lib.actions.ai_skills_action.Command.execute",
                        staticmethod(fake))
    root = _machine(tmp_path, markers=["superpowers@openai-curated-remote"])
    action = _action(root, [])
    action.apply(action.plan(managed=[_REMOTE_ID]))
    removal = [r for r in ran if "codex plugin remove" in r]
    assert len(removal) == 1
    assert ('rm -f "$HOME/.codex/plugins/cache/$2/$3/'
            '.codex-remote-plugin-install.json"') in removal[0]
    assert removal[0].endswith(
        "superpowers@openai-curated-remote openai-curated-remote superpowers")
