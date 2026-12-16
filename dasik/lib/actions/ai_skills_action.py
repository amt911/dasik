"""Action: AI agent skills and plugins, installed through each agent's own CLI.

v3 domain ``ai_skills``. What makes this domain different from every other one:

* **dasik does not install anything itself.** It runs ``claude plugin install``,
  ``codex plugin add`` or ``npx skills add`` as the user, because those are the
  commands that also know how to *update* what they installed. Unpacking the
  files by hand would work once and then fight ``claude plugin update`` forever.
* **Presence, never version.** The config names artefacts, not versions, exactly
  like ``packages`` names packages and lets pacman own the versions.
* **The artefacts live in ``$HOME``.** "System-wide" therefore means "for every
  declared human", and each (user, agent, artefact) triple is its own domain
  item so a plan can say precisely which of them is missing.

Item grammar::

    <user>:<agent>:marketplace:<name>
    <user>:<agent>:plugin:<plugin>@<marketplace>
    <user>:antigravity:plugin:<plugin>
    <user>:<agent>:skill:<name>
"""
from __future__ import annotations

import re
import os
from dataclasses import replace
from functools import partial
from typing import Any, Callable, Dict, List, Optional, Tuple

from .abstract_action import AbstractAction
from .passwd import passwd_entries
from .ai_skills_state import (AGENT_SKILL_DIRS, CANONICAL_SKILL_DIR,
                              antigravity_plugins,
                              carries_skill, claude_plugin_commit,
                              claude_plugin_version,
                              claude_state, codex_remote_installs, codex_state,
                              installed_agents, skill_folder_hash,
                              skills_state)
from .config_access import field as _field
from .opencode_config import (JSON_REL, JSONC_NOTE, JSONC_REL, OpencodeConfigError,
                              read_plugins, refusal)
from .opencode_config import edit as opencode_edit
from ..command_worker.command_worker import Command
from ..command_worker.su_argv import su_argv
from ..exceptions.exceptions import CommandExecutionError
from ..upgrade.fingerprint import tree_fingerprint
from ..logging import run_logger
from ..models.ai_skills_model import (OPENCODE_SPEC_RE, PLUGIN_NAME_RE,
                                      opencode_plugin_name)
from ..state.change import Change, Op
from ..upgrade.steps import UpgradeStep

_DOMAIN = "ai_skills"

# Which agent each marketplace plugin method installs for.
_METHOD_AGENT = {"claude-plugin": "claude-code", "codex-plugin": "codex"}

_AGY_METHOD = "antigravity-plugin"
_AGY_AGENT = "antigravity"

_OC_METHOD = "opencode-plugin"
_OC_AGENT = "opencode"

# `agy plugin install` takes a directory and nothing else (FACT-AGY-5), so the
# repository is cloned into a throwaway directory first. `--` stops git reading
# the URL as an option; the clone is removed whatever happened, and the exit
# status is the installer's. Measured (agy, throwaway HOME): installing the same
# plugin over itself succeeds non-interactively, rc 0, so upgrade reuses it.
_AGY_INSTALL = ('dir=$(mktemp -d) || exit 1; '
                'git clone --depth 1 --quiet -- "$1" "$dir/plugin" '
                '&& agy plugin install "$dir/plugin"; rc=$?; '
                'rm -rf -- "$dir"; exit $rc')

# A marketplace has to exist before a plugin can be installed from it, and a
# plugin has to be gone before its marketplace can be removed — so creates run
# in this order and removals in the reverse one.
_KIND_ORDER = {"marketplace": 0, "plugin": 1, "skill": 2}

# `graphify install --platform claude` — the program's platform names are its
# own, so dasik's agent ids are translated. An agent with no translation is
# passed through: `codex`, `opencode` and `cursor` are already the names
# graphify uses (graphify/install.py, _PLATFORM_CONFIG plus gemini and cursor),
# and only Claude Code differs.
#
# graphify has one `antigravity` platform for both Antigravity agents: it writes
# the shared ~/.agents/skills/graphify, which the IDE and `agy` both read.
_TOOL_PLATFORMS = {"claude-code": "claude", "antigravity-cli": "antigravity"}

# Agents that SHARE one skills directory: whatever is removed for one is removed
# for the other, so a removal waits until no agent of the user declares it.
_SHARED_SKILL_DIR_AGENTS = {"antigravity", "antigravity-cli"}

_ROOT = "root"


def _no_version() -> Optional[str]:
    return None


class AiSkillsAction(AbstractAction):
    """Converge the AI skills/plugins each user's agents carry."""

    def __init__(self, config: Any, context=None):
        super().__init__(config, context)
        cfg: Dict[str, Any] = config if isinstance(config, dict) else {}
        block = cfg.get("ai_skills") or {}
        self._block: Any = block
        self._config_users: List[Any] = cfg.get("users") or []
        # `(user, script) -> result` of the codex listings asked during ONE
        # scan: the scan and the plan's warnings ask the same two questions,
        # and `codex plugin list` alone can take minutes. Emptied when the next
        # scan starts, so a plan after an apply (`verify`) asks again.
        self._codex_runs: Dict[Tuple[str, str], Any] = {}
        # Items whose installer failed under `warn-and-continue`. Excluded from
        # managed_keys so the manifest never claims dasik installed something it
        # could not — the next plan then asks for it again.
        self.failed_items: List[str] = []
        # (user, skill) pairs already removed for every agent in this apply.
        self._removed_everywhere: set = set()
        # (user, agent, skill) triples this apply is deleting.
        self._deleting: set = set()
        # Directories already removed in this apply (the Antigravity agents
        # share one, so the second DELETE would repeat the same rm).
        self._removed_dirs: set = set()

    @classmethod
    def empty_config(cls) -> Any:
        return {}

    @property
    def name(self) -> str:
        return "AI Skills"

    @property
    def is_optional(self) -> bool:
        return True

    # -- config ------------------------------------------------------------ #

    @property
    def _entries(self) -> List[Any]:
        return _field(self._block, "entries", []) or []

    @property
    def failure_policy(self) -> str:
        return _field(self._block, "failure_policy", "warn-and-continue") \
            or "warn-and-continue"

    def _users(self) -> List[str]:
        """Whose $HOME receives the artefacts.

        The block's own list when it has one; otherwise every declared user that
        is not root — a plugin in /root is nobody's idea of "system-wide", and
        the agents are interactive tools run by people.
        """
        named = _field(self._block, "users", []) or []
        if named:
            return sorted(named)
        return sorted({_field(u, "username") for u in self._config_users
                       if _field(u, "username") and _field(u, "username") != _ROOT})

    # -- target / passwd ---------------------------------------------------- #

    def _target(self):
        return getattr(self.context, "target", None) if self.context else None

    def _abs(self, canonical: str) -> str:
        target = self._target()
        return target.path(canonical) if target is not None else "/mnt" + canonical

    def _passwd(self) -> Dict[str, str]:
        """``{username: home}`` from the TARGET's /etc/passwd."""
        return {user: home for user, (home, _uid, _gid) in self._passwd_entries().items()}

    def _passwd_entries(self) -> Dict[str, Tuple[str, int, int]]:
        """``{username: (home, uid, gid)}`` from the TARGET's /etc/passwd."""
        return passwd_entries(self._abs("/etc/passwd"))

    def _home_of(self, user: str, homes: Dict[str, str]) -> str:
        """Where the machine says *user* lives, or where useradd would put them.

        The fallback is what makes the domain plannable on a fresh install: the
        whole plan is computed before UsersAction has created anybody.
        """
        return homes.get(user) or f"/home/{user}"

    # -- desired state ------------------------------------------------------ #

    @staticmethod
    def _item(user: str, agent: str, kind: str, value: str) -> str:
        return f"{user}:{agent}:{kind}:{value}"

    def _desired(self) -> Dict[str, Dict[str, Any]]:
        """item -> spec, in install order (marketplace, plugin, skill)."""
        desired: Dict[str, Dict[str, Any]] = {}
        managed_users = self._users()
        for user in managed_users:
            for entry in self._entries:
                # An entry may narrow the block's users, never widen them: the
                # block's list is the boundary of the domain, and an entry that
                # reached outside it would install for somebody whose artefacts
                # the domain would then never remove.
                only = _field(entry, "users", []) or []
                if only and user not in only:
                    continue
                method = _field(entry, "method")
                name = _field(entry, "name")
                if method == _AGY_METHOD:
                    plugin = _field(entry, "plugin") or name
                    desired[self._item(user, _AGY_AGENT, "plugin", plugin)] = {
                        "kind": "plugin", "user": user, "agent": _AGY_AGENT,
                        "method": method, "plugin": plugin, "name": name,
                        "source": _field(entry, "source"),
                    }
                elif method == _OC_METHOD:
                    source = _field(entry, "source")
                    desired[self._item(user, _OC_AGENT, "plugin", source)] = {
                        "kind": "plugin", "user": user, "agent": _OC_AGENT,
                        "method": method, "name": name, "source": source,
                    }
                elif method in _METHOD_AGENT:
                    agent = _METHOD_AGENT[method]
                    market = _field(entry, "marketplace") or {}
                    market_name = _field(market, "name")
                    market_source = _field(market, "source")
                    if market_source:
                        # A marketplace the agent ships with (Codex's
                        # openai-curated) has nothing to register and no source
                        # to drift, so it is not an item at all.
                        desired[self._item(user, agent, "marketplace", market_name)] = {
                            "kind": "marketplace", "user": user, "agent": agent,
                            "method": method, "name": market_name,
                            "source": market_source,
                        }
                    plugin = _field(entry, "plugin") or name
                    desired[self._item(user, agent, "plugin",
                                       f"{plugin}@{market_name}")] = {
                        "kind": "plugin", "user": user, "agent": agent,
                        "method": method, "plugin": plugin,
                        "marketplace": market_name,
                    }
                else:
                    for agent in _field(entry, "agents", []) or []:
                        desired[self._item(user, agent, "skill", name)] = {
                            "kind": "skill", "user": user, "agent": agent,
                            "method": method, "name": name,
                            "source": _field(entry, "source"),
                            "command": _field(entry, "command"),
                        }
        return desired

    # -- system reality ----------------------------------------------------- #

    def _scan(self) -> Tuple[set, Dict[str, str]]:
        """(items present on the machine, ``{marketplace item: source}``).

        Only the users this action manages are scanned: a home is not a place to
        go looking, and an agent belonging to somebody the config never mentions
        is none of dasik's business.
        """
        items: set = set()
        markets: Dict[str, str] = {}
        self._codex_runs = {}
        homes = self._passwd()
        for user in self._users():
            home = self._abs(self._home_of(user, homes))

            for agent, reader in (("claude-code", claude_state),
                                  ("codex", codex_state)):
                plugins, sources = reader(home)
                for plugin_id in plugins:
                    items.add(self._item(user, agent, "plugin", plugin_id))
                # The probe costs a process, so it is only worth asking when
                # codex has a marketplace registered at all: with none, there
                # is nothing the cache could have lost.
                unusable = (self._codex_unusable_marketplaces(user)
                            if agent == "codex" and sources else set())
                if agent == "codex":
                    # Codex does NOT write a remote-catalog install into
                    # config.toml — that state is account-side. Measured on a
                    # real machine: seven plugins `installed, enabled`, one in
                    # the registry. Reading the file alone makes apply install
                    # the plugin and the next plan ask for it again, for ever.
                    # Codex's own install marker answers first; the CLI, which
                    # can take minutes, only for what nothing on disk explains.
                    remote = codex_remote_installs(home)
                    for plugin_id in remote:
                        items.add(self._item(user, agent, "plugin", plugin_id))
                    if self._unexplained_codex_plugins(user, plugins | remote,
                                                       sources):
                        for plugin_id in self._codex_installed_plugins(user):
                            items.add(self._item(user, agent, "plugin", plugin_id))
                for market_name, source in sources.items():
                    if market_name in unusable:
                        # Registered and unusable: codex's own cache for it is
                        # gone, so the registry is describing something that no
                        # longer exists. Reporting it as present makes `plan`
                        # answer "No changes" for a machine whose plugin
                        # manager refuses to start (measured in a guest).
                        continue
                    item = self._item(user, agent, "marketplace", market_name)
                    items.add(item)
                    markets[item] = source

            for plugin in antigravity_plugins(home):
                items.add(self._item(user, _AGY_AGENT, "plugin", plugin))

            for source in read_plugins(home):
                items.add(self._item(user, _OC_AGENT, "plugin", source))

            canonical, per_agent, _sources = skills_state(home)
            # Only the agents this user's entries name: a universal agent reads
            # the canonical directory, so every one of them "has" every skill
            # there, and enumerating all of them would flood the domain with
            # items nobody declared.
            for agent in self._agents_of(user):
                for skill in canonical | set(per_agent.get(agent, set())):
                    if carries_skill(agent, skill, canonical, per_agent):
                        items.add(self._item(user, agent, "skill", skill))
        return items, markets

    def _declared_tools(self, user: str) -> Dict[str, Tuple[str, List[str]]]:
        """``{skill: (command, agents)}`` for the `tool` entries *user* gets."""
        tools: Dict[str, Tuple[str, List[str]]] = {}
        for item, spec in self._desired().items():
            if spec["kind"] == "skill" and spec["user"] == user \
                    and spec.get("method") == "tool":
                command, agents = tools.setdefault(
                    spec["name"], (spec["command"], []))
                agents.append(spec["agent"])
        return tools

    def _declared_agy_plugins(self, user: str) -> Dict[str, Tuple[str, str]]:
        """``{plugin: (entry name, source)}`` for *user*'s antigravity plugins."""
        return {spec["plugin"]: (spec["name"], spec["source"])
                for spec in self._desired().values()
                if spec.get("method") == _AGY_METHOD and spec["user"] == user}

    def _agents_of(self, user: str) -> set:
        """Agents some entry names for *user* (skills methods only)."""
        return {spec["agent"] for item, spec in self._desired().items()
                if spec["kind"] == "skill" and spec["user"] == user}

    def actual(self) -> set:
        if self._target() is None:
            return set()
        return self._scan()[0]

    # -- v3 contract -------------------------------------------------------- #

    @staticmethod
    def _same_source(declared: Optional[str], recorded: Optional[str]) -> bool:
        """Whether two marketplace sources name the same repository.

        Each CLI records the source in its own spelling — Claude keeps
        ``owner/repo``, codex keeps the URL it cloned, with the ``.git`` the
        config never wrote — so a plain string comparison made an eternal
        MODIFY: apply re-registered the marketplace and the next plan asked
        again, forever. Only the shapes that genuinely mean the same repository
        are folded together; a different host or a different owner still counts
        as different.
        """
        if declared is None or recorded is None:
            return declared == recorded
        return AiSkillsAction._canonical_source(declared) == \
            AiSkillsAction._canonical_source(recorded)

    @staticmethod
    def _canonical_source(source: str) -> str:
        value = source.strip().rstrip("/")
        for scheme in ("https://", "http://", "ssh://"):
            if value.startswith(scheme):
                value = value[len(scheme):]
                break
        else:
            if value.startswith("git@"):
                value = value[len("git@"):].replace(":", "/", 1)
        if value.endswith(".git"):
            value = value[: -len(".git")]
        # A bare `owner/repo` is GitHub shorthand — every one of these CLIs
        # expands it there — so it has to compare equal to the URL it expands to.
        if value.count("/") == 1 and "." not in value.split("/")[0]:
            value = f"github.com/{value}"
        return value.lower()

    @staticmethod
    def _kind(item: str) -> str:
        parts = item.split(":")
        return parts[2] if len(parts) > 2 else ""

    def plan(self, managed) -> List[Change]:
        if self._target() is None:
            return []
        from ..state.set_math import compute_changes

        desired = self._desired()
        actual, market_sources = self._scan()
        changes, _drift = compute_changes(
            _DOMAIN,
            desired=list(desired.keys()),
            managed=managed,
            actual=actual,
            op_install=Op.CREATE,
            op_remove=Op.DELETE,
        )
        creates = sorted((c for c in changes if c.op is Op.CREATE),
                         key=lambda c: (_KIND_ORDER.get(self._kind(c.item), 9),
                                        c.item))
        deletes = sorted((c for c in changes if c.op is Op.DELETE),
                         key=lambda c: (-_KIND_ORDER.get(self._kind(c.item), 9),
                                        c.item))

        modifies: List[Change] = []
        for item in sorted(set(desired) & actual):
            spec = desired[item]
            if spec["kind"] != "marketplace":
                continue
            # A marketplace registered from somewhere else is not the one the
            # config asked for: the plugin would come from another repository
            # under the same name.
            if not self._same_source(spec["source"], market_sources.get(item)):
                modifies.append(Change(_DOMAIN, Op.MODIFY, item,
                                       reason="source drift"))
        self._warn_unreachable_codex_marketplaces(creates, desired)
        deletes = [self._with_jsonc_note(c) for c in deletes]
        return creates + modifies + deletes

    def _with_jsonc_note(self, change: Change) -> Change:
        """An opencode plugin living in opencode.jsonc is removed by rewriting
        that file, which drops its comments: the plan line says so."""
        parts = change.item.split(":", 3)
        if len(parts) != 4 or parts[1] != _OC_AGENT or parts[2] != "plugin":
            return change
        ids = self._passwd_entries().get(parts[0])
        home = self._abs(ids[0] if ids else f"/home/{parts[0]}")
        hit = read_plugins(home).get(parts[3])
        if hit is None or hit.rel != JSONC_REL:
            return change
        return replace(change, reason=(f"{change.reason}; {JSONC_NOTE}"
                                       if change.reason else JSONC_NOTE))

    # -- the prerequisite a plan cannot see ---------------------------------- #

    # `codex plugin marketplace list` prints one of these, and exits 0 EITHER
    # WAY (measured, codex-cli 0.151.0) — so the output is the signal and the
    # exit code only says whether the probe itself ran.
    _NO_MARKETPLACES = "no plugin marketplaces in scope"
    _MARKETPLACE_PROBE = "codex plugin marketplace list"
    # The curated catalog is served REMOTELY now (measured against codex-cli
    # 0.154.0, 2026-09-20: `openai-curated-remote`, carrying superpowers). It
    # never appears in the marketplace listing — only `codex plugin list` names
    # it, under a `Marketplace `<name>`` heading. That probe reaches the
    # network, so it is the second question, asked only when the cheap local
    # one has already missed.
    _PLUGIN_PROBE = "codex plugin list"

    def _warn_unreachable_codex_marketplaces(self, creates, desired) -> None:
        """Say why a codex plugin will not install, at PLAN time.

        `openai-curated` is not a repository anyone can register: codex fetches
        it itself, against its API, and it does not exist until codex has been
        signed in. On a freshly installed machine the marketplace is therefore
        not in scope, `codex plugin add superpowers@openai-curated` answers

            Error: plugin `superpowers` was not found in marketplace
            `openai-curated`

        and the entry is proposed again on every run. That is the correct
        behaviour — the item is never owned, so the plan keeps telling the truth
        — but the reason only appears as a red line deep in the run log, while
        the plan shows a bare `+ [ai_skills] create ...`. Reading it out loud
        here is the difference between "dasik is broken" and "log in first".

        Probed only when a codex plugin is actually proposed: it costs a
        process, and a plan that changes nothing must ask nothing.
        """
        # A marketplace this same plan registers is not a marketplace the user
        # has to go and fetch: warning about it sends them to `codex login` for
        # something the next line of the plan already does.
        being_added = {
            (desired.get(c.item) or {}).get("name")
            for c in creates
            if (desired.get(c.item) or {}).get("kind") == "marketplace"
            and (desired.get(c.item) or {}).get("agent") == "codex"
        }
        wanted: Dict[str, List[Tuple[str, str]]] = {}
        for change in creates:
            spec = desired.get(change.item) or {}
            if spec.get("kind") != "plugin" or spec.get("agent") != "codex":
                continue
            if spec.get("marketplace") in being_added:
                continue
            wanted.setdefault(spec["user"], []).append(
                (spec["marketplace"], f"{spec['plugin']}@{spec['marketplace']}"))
        for user, entries in sorted(wanted.items()):
            in_scope = self._codex_marketplaces(user)
            if in_scope is None:
                # Cannot tell (no codex, no su, a sandbox). "Unknown" is not
                # "missing", and a warning nobody can act on is worse than none.
                continue
            remote: Optional[set] = None
            for marketplace, plugin_id in entries:
                if marketplace in in_scope:
                    continue
                if remote is None:
                    remote = self._codex_remote_catalogs(user)
                if remote is None or marketplace in remote:
                    # Either the catalog carries it, or the question could not
                    # be asked — and "unknown" is not "missing".
                    continue
                run_logger.get().warning(
                    f"ai_skills: codex has no marketplace '{marketplace}' in "
                    f"scope for {user}, so {plugin_id} cannot be installed.",
                    detail=(
                        f"`codex plugin add {plugin_id}` will fail with "
                        f"\"plugin `{plugin_id.split('@')[0]}` was not found in "
                        f"marketplace `{marketplace}`\". A curated marketplace "
                        "is fetched by codex itself and does not exist until it "
                        f"has been signed in: run `codex login` as {user}, check "
                        "`codex plugin marketplace list`, then apply again. "
                        "dasik will keep proposing this entry until then — it "
                        "never claims an item it could not install."),
                )

    def _codex_marketplaces(self, user: str) -> Optional[set]:
        """The marketplace names codex has in scope for *user*, or None.

        None means the question could not be asked, which is deliberately
        different from the empty set: only the latter is evidence.
        """
        result = self._codex_run(user, self._MARKETPLACE_PROBE)
        if result is None or getattr(result, "returncode", 1) != 0:
            return None
        out = getattr(result, "stdout", b"") or b""
        if isinstance(out, bytes):
            out = out.decode("utf-8", errors="replace")
        if self._NO_MARKETPLACES in out.lower():
            return set()
        names = set()
        for line in out.splitlines():
            first = line.split()
            # The table's own header is not a marketplace.
            if first and first[0] != "MARKETPLACE":
                names.add(first[0])
        # Neither the sentence nor a single row: the probe ran but did not
        # answer the question (a wrapper, a locale, a stub). Inventing "there
        # are none" from silence would warn about a machine that is fine.
        return names or None

    # `- `21st-dev` at /home/...: marketplace root does not contain a supported
    # manifest` — one line per marketplace codex knows about and cannot load.
    _UNUSABLE_LINE = re.compile(r"^-\s+`([^`]+)`\s+at\s")
    _UNUSABLE_HEADER = "failed to load marketplace"

    def _codex_unusable_marketplaces(self, user: str) -> set:
        """Marketplaces codex has registered but cannot load.

        Only what codex SAYS is broken counts. A probe that cannot run answers
        nothing, so the registry stays the evidence — inventing "missing" from
        silence would re-add every marketplace on every run.
        """
        out = self._codex_probe(user, self._MARKETPLACE_PROBE,
                                accept_failure=True)
        names: set = set()
        if out and self._UNUSABLE_HEADER in out.lower():
            for line in out.splitlines():
                match = self._UNUSABLE_LINE.match(line.strip())
                if match:
                    names.add(match.group(1))
        return names

    # `superpowers@openai-curated-remote  installed, enabled  6.4.1  ...` —
    # one row per plugin, with the status codex itself reports. `not installed`
    # contains the word too, so the whole status is matched, never a substring.
    _PLUGIN_ROW = re.compile(
        r"^(\S+@\S+)\s{2,}(installed, enabled|installed, disabled|not installed)")

    def _unexplained_codex_plugins(self, user: str, known: set,
                                   registered: Dict[str, str]) -> bool:
        """Does *user* declare a remote-catalog codex plugin nothing on disk
        accounts for?

        Only then is `codex plugin list` worth asking: it reaches the network
        and, with codex's catalog cache stale, takes minutes (137-154 s on the
        torre, 2026-12-16). A plugin of a REGISTERED marketplace never needs it
        — for those, codex's own idea of installed is the registry (*known*
        already holds it); a remote one is explained by codex's install marker.
        A config with no codex plugin pays for nothing.
        """
        for spec in self._desired().values():
            if (spec.get("kind") != "plugin" or spec.get("agent") != "codex"
                    or spec.get("user") != user
                    or spec.get("marketplace") in registered):
                continue
            if f"{spec['plugin']}@{spec['marketplace']}" not in known:
                return True
        return False

    def _codex_installed_plugins(self, user: str) -> set:
        """`plugin@marketplace` ids codex reports as installed AND enabled.

        Empty when the probe cannot run: the registry is then the only evidence
        there is, and it is read anyway.
        """
        out = self._codex_probe(user, self._PLUGIN_PROBE)
        names: set = set()
        for line in (out or "").splitlines():
            match = self._PLUGIN_ROW.match(line.strip())
            if match and match.group(2) == "installed, enabled":
                names.add(match.group(1))
        return names

    # `Marketplace `openai-curated-remote`` — the heading `codex plugin list`
    # prints above each catalog's table.
    _MARKETPLACE_HEADING = re.compile(r"^Marketplace\s+`([^`]+)`")

    def _codex_remote_catalogs(self, user: str) -> Optional[set]:
        """Every marketplace `codex plugin list` names, or None.

        None means the probe could not RUN. An output with no heading in it is
        evidence of none: this is only ever asked after the local listing has
        already answered, so the pair says "not here either" rather than
        "unknown" — and swallowing that would drop the warning the signed-out
        machine needs.
        """
        out = self._codex_probe(user, self._PLUGIN_PROBE)
        if out is None:
            return None
        return {match.group(1)
                for match in (self._MARKETPLACE_HEADING.match(line)
                              for line in out.splitlines()) if match}

    def _codex_probe(self, user: str, script: str,
                     accept_failure: bool = False) -> Optional[str]:
        """stdout of *script* run as *user*, or None when it could not run.

        ``accept_failure`` keeps the output of a non-zero run AND its stderr:
        codex reports a marketplace it cannot load by failing and printing the
        report on stderr, so reading stdout alone sees an empty answer and
        concludes nothing is wrong (measured in a guest).
        """
        result = self._codex_run(user, script)
        if result is None:
            return None
        if getattr(result, "returncode", 1) != 0 and not accept_failure:
            return None
        parts = []
        streams = ("stdout", "stderr") if accept_failure else ("stdout",)
        for attr in streams:
            raw = getattr(result, attr, b"") or b""
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="replace")
            if raw:
                parts.append(raw)
        return "\n".join(parts)

    def _codex_run(self, user: str, script: str) -> Any:
        """*script* run as *user* — once per scan — or None when it could not run."""
        key = (user, script)
        if key not in self._codex_runs:
            try:
                self._codex_runs[key] = Command.execute(
                    "su", self._su_argv(user, script),
                    target=self._target(), check=False)
            except Exception:  # nosec B110 - an unusable probe answers nothing
                self._codex_runs[key] = None
        return self._codex_runs[key]

    # -- upgrade ------------------------------------------------------------ #

    def _upgrade_commands(self, spec: Dict[str, Any]
                          ) -> Tuple[Tuple[str, Tuple[str, ...]], ...]:
        """The native updater of one declared item, as (script, args) pairs."""
        kind, agent = spec["kind"], spec["agent"]
        if kind == "marketplace":
            if agent == "claude-code":
                return (('claude plugin marketplace update "$1"',
                         (spec["name"],)),)
            return (('codex plugin marketplace upgrade "$1"', (spec["name"],)),)
        if kind == "plugin" and agent == _OC_AGENT:
            # `opencode plugin add` of an installed spec is not known to refresh.
            return ()
        if kind == "plugin" and agent == _AGY_AGENT:
            return ((_AGY_INSTALL, (self._clone_url(spec["source"]),)),)
        if kind == "plugin":
            plugin_id = f"{spec['plugin']}@{spec['marketplace']}"
            if agent == "claude-code":
                return (('claude plugin update "$1" -s user -y', (plugin_id,)),)
            # Re-adding after the marketplace refresh is how codex is told to
            # take the new revision; it has no `update` verb of its own.
            return (('codex plugin add "$1"', (plugin_id,)),)
        # method `tool`: the program's installer rewrites the copy it ships.
        return tuple((script, args) for script, args in
                     self._command_for(Change(_DOMAIN, Op.CREATE, ""), spec))

    @staticmethod
    def _upgrade_fingerprint(spec: Dict[str, Any], home: str
                             ) -> Callable[[], Optional[str]]:
        """What tells whether an item's update changed anything on disk.

        Only places measured on real machines; anything else answers None and
        stays "refreshed". The `skills` method has none on purpose: its lock
        hash already is one.
        """
        kind, agent = spec["kind"], spec["agent"]
        paths: List[str] = []
        if kind == "plugin" and agent == "claude-code":
            return partial(claude_plugin_commit, home,
                           f"{spec['plugin']}@{spec['marketplace']}")
        if kind == "marketplace" and agent == "claude-code":
            paths = [os.path.join(home, ".claude/plugins/marketplaces",
                                  spec["name"])]
        elif kind == "plugin" and agent == _AGY_AGENT:
            paths = [os.path.join(home, ".gemini/config/plugins", spec["plugin"])]
        elif kind == "plugin" and agent == "codex":
            paths = [os.path.join(home, ".codex/plugins/cache",
                                  spec["marketplace"], spec["plugin"])]
        elif kind == "skill" and spec.get("method") == "tool":
            paths = [os.path.join(home, AGENT_SKILL_DIRS.get(agent, CANONICAL_SKILL_DIR),
                                  spec["name"]),
                     os.path.join(home, CANONICAL_SKILL_DIR, spec["name"])]
        if not paths:
            return _no_version
        return partial(tree_fingerprint, paths)

    def upgrade_steps(self) -> List[UpgradeStep]:
        """One step per declared marketplace, plugin and skill."""
        if self._target() is None:
            return []
        installed = self.actual()
        homes = self._passwd()
        desired = self._desired()
        steps: List[UpgradeStep] = []
        seen_skills: set = set()
        for item, spec in desired.items():
            user = spec["user"]
            home = self._abs(self._home_of(user, homes))
            version: Callable[[], Optional[str]] = _no_version
            fingerprint: Callable[[], Optional[str]] = _no_version
            commands: Tuple[Tuple[str, Tuple[str, ...]], ...]
            after: Optional[str] = None
            failure_text: Tuple[str, ...] = ()
            if spec["kind"] == "skill" and spec["method"] == "skills":
                # One `skills update` covers the shared copy every agent reads,
                # so it is one step per (user, name), however many agents.
                if (user, spec["name"]) in seen_skills:
                    continue
                seen_skills.add((user, spec["name"]))
                item = f"{user}:skills:{spec['name']}"
                present = any(
                    other in installed for other, o in desired.items()
                    if o["kind"] == "skill" and o["method"] == "skills"
                    and o["user"] == user and o["name"] == spec["name"])
                commands = (('npx -y skills update "$1" -g -y',
                             (spec["name"],)),)
                version = partial(skill_folder_hash, home, spec["name"])
                # Measured offline: the CLI prints this and still exits 0.
                failure_text = ("Failed to check skills",)
            else:
                present = item in installed
                commands = self._upgrade_commands(spec)
                fingerprint = self._upgrade_fingerprint(spec, home)
                if spec["kind"] == "plugin" and spec["agent"] == "claude-code":
                    plugin_id = f"{spec['plugin']}@{spec['marketplace']}"
                    version = partial(claude_plugin_version, home, plugin_id)
                if spec["kind"] == "plugin" and spec.get("marketplace"):
                    market = (f"{user}:{spec['agent']}:marketplace:"
                              f"{spec['marketplace']}")
                    if market in desired:
                        after = market
                    elif spec["agent"] == "codex":
                        # No `source`: codex serves that catalog itself, so a
                        # re-add would report success without refreshing.
                        steps.append(UpgradeStep(
                            _DOMAIN, item, user,
                            skip="catalog managed by codex" if present
                            else "not installed — run dasik apply"))
                        continue
            if (present and spec["kind"] == "plugin"
                    and spec["agent"] == _OC_AGENT):
                steps.append(UpgradeStep(
                    _DOMAIN, item, user,
                    skip="opencode has no update step in dasik yet"))
                continue
            if not present:
                steps.append(UpgradeStep(_DOMAIN, item, user,
                                         skip="not installed — run dasik apply"))
                continue
            steps.append(UpgradeStep(_DOMAIN, item, user, commands=commands,
                                     version=version, fingerprint=fingerprint,
                                     after=after, failure_text=failure_text))
        return steps

    # -- apply -------------------------------------------------------------- #

    @staticmethod
    def _su_argv(user: str, script: str, *args: str) -> List[str]:
        """See :func:`su_argv`."""
        return su_argv(user, script, *args)

    def _command_for(self, change: Change, spec: Dict[str, Any]
                     ) -> List[Tuple[str, Tuple[str, ...]]]:
        """The official command(s) for one change: (script, args) pairs."""
        kind, agent = spec["kind"], spec["agent"]
        if kind == "marketplace":
            cli = "claude" if agent == "claude-code" else "codex"
            add = (f'{cli} plugin marketplace add "$1"', (spec["source"],))
            remove = (f'{cli} plugin marketplace remove "$1"', (spec["name"],))
            if change.op is Op.DELETE:
                return [remove]
            if change.op is Op.MODIFY:
                # Re-register: `marketplace add` on a name that already exists
                # would keep pointing at the other repository.
                return [remove, add]
            return [add]
        if kind == "plugin" and agent == _AGY_AGENT:
            if change.op is Op.DELETE:
                return [('agy plugin uninstall "$1"', (spec["plugin"],))]
            return [(_AGY_INSTALL, (self._clone_url(spec["source"]),))]
        if kind == "plugin" and agent == _OC_AGENT:
            verb = "remove" if change.op is Op.DELETE else "add"
            return [(f'opencode plugin {verb} "$1"', (spec["source"],))]
        if kind == "plugin":
            plugin_id = f"{spec['plugin']}@{spec['marketplace']}"
            if agent == "claude-code":
                if change.op is Op.DELETE:
                    return [('claude plugin uninstall "$1"', (plugin_id,))]
                # -y accepts the marketplace-declared command without a prompt,
                # which is required when stdin is not a TTY (it never is here).
                return [('claude plugin install "$1" -y --scope user',
                         (plugin_id,))]
            if change.op is Op.DELETE:
                # The full selector, not the bare name: `codex plugin remove`
                # takes PLUGIN@MARKETPLACE and is ambiguous without it when two
                # marketplaces carry the same plugin.
                #
                # Then codex's remote-install marker: plan reads it in place of
                # `codex plugin list`, so one left behind would answer
                # "installed" for ever and a re-declaration would plan nothing.
                # The marker file only, never the folder around it, and only
                # once the removal succeeded.
                return [('codex plugin remove "$1" && rm -f "$HOME/'
                         '.codex/plugins/cache/$2/$3/'
                         '.codex-remote-plugin-install.json"',
                         (plugin_id, spec["marketplace"], spec["plugin"]))]
            return [('codex plugin add "$1"', (plugin_id,))]
        if change.op is Op.DELETE:
            return self._removal_for_skill(spec)
        if spec.get("method") == "tool":
            # The program ships the skill and writes the copy that matches its
            # own version; `--platform` is how it names the agent.
            #
            # The PATH prefix is not decoration: a stock Arch /etc/profile puts
            # only /usr/local/bin on a login shell's path, while `uv tool
            # install` and `pipx install` put their commands in ~/.local/bin. A
            # tool dasik had just installed through `uv_tools` would otherwise be
            # "command not found" here.
            platform = _TOOL_PLATFORMS.get(agent, agent)
            return [('PATH="$HOME/.local/bin:$PATH"; "$1" install '
                     '--platform "$2"', (spec["command"], platform))]
        # A plain skill, through the cross-agent `skills` CLI. Named options
        # only: its remove takes variadic agents AND positional skills, so
        # `--agent a name` would be ambiguous.
        return [('npx -y skills add "$1" --skill "$2" -g -a "$3" -y',
                 (spec["source"], spec["name"], agent))]

    @staticmethod
    def _clone_url(source: str) -> str:
        """GitHub shorthand made into something `git clone` understands."""
        if source.startswith("https://"):
            return source
        return f"https://github.com/{source}"

    def _removal_for_skill(self, spec: Dict[str, Any]
                           ) -> List[Tuple[str, Tuple[str, ...]]]:
        """How to remove a skill — decided by where it actually IS.

        An item the config no longer declares cannot say which installer put it
        there, and the two undo each other's work badly: `npx skills remove`
        does nothing to a directory the `skills` CLI never recorded, and
        deleting the canonical copy behind its back would leave its lock
        describing a skill that is gone.
        """
        # NOT the tool's own uninstall verb, even where there is one: read
        # graphify's `uninstall` and it ignores --platform outside a project
        # scope and removes the skill from EVERY platform it finds. Dropping
        # codex from the config would then take claude-code with it. Removing
        # the one directory dasik owns removes exactly what it owns.
        user, agent, name = spec["user"], spec["agent"], spec["name"]
        home = self._abs(self._home_of(user, self._passwd()))
        canonical, per_agent, sources = skills_state(home)
        if name in canonical and name in sources:
            if self._only_dasik_is_leaving(user, name, per_agent):
                # Nobody in the config wants it any more. Per-agent removals
                # never delete the canonical copy while some other UNIVERSAL
                # agent is merely detected on the machine (FACT-AGY-6), which
                # left the skill readable by every universal agent. The
                # agent-less remove takes the copy, the links and the lock
                # entry at once — so it runs once for the whole skill.
                if (user, name) in self._removed_everywhere:
                    return []
                self._removed_everywhere.add((user, name))
                return [('npx -y skills remove --skill "$1" --global --yes',
                         (name,))]
            return [('npx -y skills remove --skill "$1" --agent "$2" '
                     '--global --yes', (name, agent))]
        if agent in _SHARED_SKILL_DIR_AGENTS:
            if self._still_wanted(user, name):
                # Both Antigravity agents read the same directory: removing it
                # for one would take the skill from the other.
                return []
            # Which of the two places the program wrote depends on its version
            # (graphify ≤ 0.9.x wrote the canonical copy, 0.9.63 writes the
            # gemini one), so remove whichever is there.
            home = self._home_of(user, self._passwd()).rstrip("/")
            commands: List[Tuple[str, Tuple[str, ...]]] = []
            for relative in (AGENT_SKILL_DIRS[agent], CANONICAL_SKILL_DIR):
                path = f"{home}/{relative}/{name}"
                if path in self._removed_dirs or not os.path.isdir(self._abs(path)):
                    continue
                self._removed_dirs.add(path)
                commands.append(('rm -rf -- "$1"', (path,)))
            return commands
        directory = self._skill_dir_for(user, agent, name, self._passwd())
        if directory is None:
            return []
        return [('rm -rf -- "$1"', (directory,))]

    def _only_dasik_is_leaving(self, user: str, name: str,
                               per_agent: Dict[str, set]) -> bool:
        """Whether the whole skill can go: nobody declares it any more, and
        every agent with a copy or link of its own is one this apply deletes.

        A link dasik does not own (made by hand, or by another tool) keeps the
        skill in place — the agent-less remove would delete it too.
        """
        if self._still_wanted(user, name):
            return False
        return all((user, agent, name) in self._deleting
                   for agent, names in per_agent.items() if name in names)

    def _still_wanted(self, user: str, name: str) -> bool:
        """Whether any agent of *user* still declares skill *name*."""
        return any(spec["kind"] == "skill" and spec["user"] == user
                   and spec.get("name") == name
                   for spec in self._desired().values())

    def _skill_dir_for(self, user: str, agent: str, name: str,
                       homes: Dict[str, str]) -> Optional[str]:
        """The agent's own skill directory for *name*, under the user's home.

        ``None`` for an agent dasik has no directory for — better to remove
        nothing than to guess a path and delete it.
        """
        relative = AGENT_SKILL_DIRS.get(agent)
        if relative is None:
            return None
        return f"{self._home_of(user, homes).rstrip('/')}/{relative}/{name}"

    def apply(self, changes) -> None:
        if self._target() is None:
            return
        desired = self._desired()
        self._deleting = set()
        for change in changes:
            spec = desired.get(change.item) or self._spec_from_item(change.item)
            if change.op is Op.DELETE and spec and spec.get("kind") == "skill":
                self._deleting.add((spec["user"], spec["agent"], spec["name"]))
        # A DELETE is not in the config any more, so its spec comes from the
        # item itself: user, agent, kind and value are all the command needs.
        for change in changes:
            spec = desired.get(change.item) or self._spec_from_item(change.item)
            if spec is None:
                continue
            agy_plugin = spec["kind"] == "plugin" and spec["agent"] == _AGY_AGENT
            if agy_plugin and not PLUGIN_NAME_RE.match(spec.get("plugin") or ""):
                # The manifest is a file on disk: a DELETE rebuilt from it gets
                # the same check as a declaration before anything runs.
                self._fail(change.item, f"ai_skills: {change.item} refused: "
                                        "not a plain plugin name")
                continue
            if spec["kind"] == "plugin" and spec["agent"] == _OC_AGENT:
                if not OPENCODE_SPEC_RE.fullmatch(spec.get("source") or ""):
                    # Same as the antigravity name check above: a DELETE rebuilt
                    # from the manifest is re-validated before anything runs.
                    self._fail(change.item, f"ai_skills: {change.item} refused: "
                                            "not a plain opencode plugin specifier")
                    continue
                self._apply_opencode_plugin(change, spec)
                continue
            completed = True
            for script, args in self._command_for(change, spec):
                if not self._run(spec["user"], script, args, change.item):
                    completed = False
                    break
            if completed and agy_plugin and change.op is not Op.DELETE:
                self._check_agy_install(spec, change.item)

    @staticmethod
    def _spec_from_item(item: str) -> Optional[Dict[str, Any]]:
        """Rebuild a spec from an item dasik owns but the config dropped."""
        parts = item.split(":", 3)
        if len(parts) != 4:
            return None
        user, agent, kind, value = parts
        spec: Dict[str, Any] = {"kind": kind, "user": user, "agent": agent}
        if agent == _OC_AGENT and kind == "plugin":
            # The value is the exact specifier, and it may itself hold colons.
            spec.update(method=_OC_METHOD, name=opencode_plugin_name(value),
                        source=value)
        elif kind == "plugin":
            plugin, _, marketplace = value.partition("@")
            spec.update(plugin=plugin, marketplace=marketplace)
        else:
            spec.update(name=value, source=None)
        return spec

    def _apply_opencode_plugin(self, change: Change,
                               spec: Dict[str, Any]) -> None:
        """One opencode plugin change, refused when the config is not safe."""
        item = change.item
        ids = self._passwd_entries().get(spec["user"])
        if ids is not None:
            home = self._abs(ids[0])
            why = refusal(home)
            if why is not None:
                self._fail(item, f"ai_skills: {item} refused: {why}")
                return
        if change.op is Op.DELETE:
            self._remove_opencode_plugin(spec, item)
            return
        if not os.path.exists(self._abs("/usr/bin/opencode")):
            self._fail(item, f"ai_skills: {item} failed: opencode is not "
                             "installed in the target (no /usr/bin/opencode)")
            return
        if ids is not None and not os.path.lexists(os.path.join(home, JSON_REL)):
            # With only a hand-written opencode.jsonc, `plugin add` writes into
            # it (FACT-OC), changing its checksum and, on removal, dropping its
            # comments. With opencode.json present the CLI writes there.
            try:
                opencode_edit(home, JSON_REL, lambda _data: None, ids[1], ids[2])
            except (OpencodeConfigError, OSError) as exc:
                self._fail(item, f"ai_skills: {item} failed: {exc}")
                return
        for script, args in self._command_for(change, spec):
            if not self._run(spec["user"], script, args, item):
                return

    def _remove_opencode_plugin(self, spec: Dict[str, Any], item: str) -> None:
        """Take one specifier out of every file opencode reads it from.

        The CLI only edits the `plugins` key of opencode.json (and exits 0
        having removed nothing), so a spec living in opencode.jsonc or in the
        legacy `plugin` key is dropped by editing the file, and
        the config is re-read after every step: only a spec that is really gone
        counts as removed.
        """
        user, source = spec["user"], spec["source"]
        ids = self._passwd_entries().get(user)
        if ids is None:
            self._fail(item, f"ai_skills: {item} failed: {user} is not in the "
                             "target's /etc/passwd")
            return
        home_rel, uid, gid = ids
        home = self._abs(home_rel)

        def drop(data: dict) -> None:
            for key in ("plugin", "plugins"):
                if isinstance(data.get(key), list):
                    data[key] = [p for p in data[key] if p != source]

        try:
            # One pass per file opencode loads; the latest wins the read.
            ran_cli = False
            for _ in range(3):
                found = read_plugins(home).get(source)
                if found is None:
                    break
                if found.rel == JSONC_REL or not found.nested:
                    # opencode.jsonc, or the legacy `plugin` key: nobody has
                    # measured the CLI on those, so dasik edits the file.
                    opencode_edit(home, found.rel, drop, uid, gid)
                    continue
                if ran_cli:
                    break
                ran_cli = True
                script, args = self._command_for(
                    Change(_DOMAIN, Op.DELETE, item), spec)[0]
                if not self._run(user, script, args, item):
                    return
            why = refusal(home)
            if why is not None:
                self._fail(item, f"ai_skills: {item} refused: {why}")
            elif source in read_plugins(home):
                self._fail(item, f"ai_skills: {item} is still in opencode's "
                                 "config after the removal; dasik did not "
                                 "remove it, so it stays owned")
        except (OpencodeConfigError, OSError) as exc:
            self._fail(item, f"ai_skills: {item} failed: {exc}")

    def _check_agy_install(self, spec: Dict[str, Any], item: str) -> None:
        """agy names a plugin after its own marketplace.json, not after the
        config. An install that succeeded under another name is not the
        declared plugin — owning it would re-plan the same CREATE forever."""
        home = self._abs(self._home_of(spec["user"], self._passwd()))
        if spec["plugin"] in antigravity_plugins(home):
            return
        self._fail(item, (
            f"ai_skills: {item}: `agy plugin install` succeeded but no plugin "
            f"named '{spec['plugin']}' was registered. The repository's "
            ".agents/plugins/marketplace.json names it differently: set "
            "`plugin` to that name (`agy plugin list` shows it)."))

    def _fail(self, item: str, message: str) -> None:
        if self.failure_policy == "abort":
            raise CommandExecutionError(message)
        print(f"\033[31m{message}\033[0m")
        if item not in self.failed_items:
            self.failed_items.append(item)

    # What codex answers when its config.toml still carries a marketplace
    # whose cached root is gone: the registration is there, the listing is not,
    # so dasik plans a create that can never succeed until the stale entry is
    # removed. Self-healing it is the difference between an apply that
    # converges and one the user has to unblock by hand.
    _STALE_MARKETPLACE = "already added from a different source"

    def _output_of(self, result) -> str:
        """Everything the command printed.

        `Command.execute(stream=True)` merges stderr INTO stdout and returns an
        empty `stderr`, so reading only `.stderr` yields a failure message with
        a command line and no reason — measured on a real apply.
        """
        for attr in ("stderr", "stdout"):
            raw = getattr(result, attr, "") or ""
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="replace")
            if raw.strip():
                return raw.strip()
        return ""

    def _run(self, user: str, script: str, args: Tuple[str, ...],
             item: str, retry_stale: bool = True) -> bool:
        """Run one installer command. False when it failed (and was tolerated)."""
        result = Command.execute(
            "su", self._su_argv(user, script, *args),
            target=self._target(), check=False, stream=True,
            label=f"ai_skills: {item}")
        if getattr(result, "returncode", 1) == 0:
            return True
        detail = self._output_of(result)
        if (retry_stale and "marketplace add" in script
                and self._STALE_MARKETPLACE in detail):
            return self._heal_stale_marketplace(user, script, args, item)
        message = (f"ai_skills: {item} failed. Command: su - {user} -c "
                   f"{script!r} -- sh {' '.join(args)}"
                   + (f"\n{detail}" if detail else ""))
        # warn-and-continue: the rest of the apply is worth more than this one
        # artefact, and disowning the item makes the next plan ask again.
        self._fail(item, message)
        return False

    def _heal_stale_marketplace(self, user: str, script: str,
                                args: Tuple[str, ...], item: str) -> bool:
        """Drop the registration the cache lost, then add it once more.

        The name is taken from the ITEM (``<user>:<agent>:marketplace:<name>``),
        never from the error text: the message is another program's output and
        this value reaches a command line.
        """
        name = item.split(":", 3)[3] if item.count(":") >= 3 else ""
        if not name:
            return self._run(user, script, args, item, retry_stale=False)
        cli = "claude" if ":claude-code:" in item else "codex"
        # Quiet on purpose: only the RETRY's outcome means anything. A removal
        # that answers non-zero because the name was already gone must not
        # disown an entry the add then installs.
        try:
            Command.execute(
                "su",
                self._su_argv(user, f'{cli} plugin marketplace remove "$1"',
                              name),
                target=self._target(), check=False, stream=True,
                label=f"ai_skills: {item} (stale registration)")
        except Exception:      # nosec B110 - the retry is the real answer
            pass
        return self._run(user, script, args, item, retry_stale=False)

    # -- sync ---------------------------------------------------------------- #

    def _sync_users(self) -> List[str]:
        """Whose homes `sync` reads.

        The declared users when there are any, and otherwise the machine's own
        humans — a bootstrap sync starts from ``{}``, where nothing is declared
        yet, and a domain that captured nothing there would be invisible until
        somebody wrote the block by hand. System accounts are never read: their
        homes are service state, not somebody's tools.
        """
        declared = self._users()
        if declared:
            return declared
        return sorted(user for user, (_home, uid, _gid) in self._passwd_entries().items()
                      if 1000 <= uid < 65534)

    def import_state(self, managed=None) -> Dict[str, Any]:
        """Report the artefacts each user's agents actually carry."""
        if self._target() is None:
            return {_DOMAIN: {}}

        homes = self._passwd()
        users = self._sync_users()
        # key -> {users}, where the key is everything that makes two artefacts
        # the same declaration.
        found: Dict[Tuple[Any, ...], set] = {}
        skipped: List[str] = []

        for user in users:
            home = self._abs(self._home_of(user, homes))
            for method, reader in (("claude-plugin", claude_state),
                                   ("codex-plugin", codex_state)):
                plugins, sources = reader(home)
                for plugin_id in sorted(plugins):
                    plugin, _, market = plugin_id.partition("@")
                    if not market:
                        # No marketplace to install it from again; it cannot be
                        # expressed as a declaration.
                        skipped.append(f"{user}: {plugin_id}")
                        continue
                    plugin_key: Tuple[Any, ...] = (method, plugin, market,
                                                   sources.get(market))
                    found.setdefault(plugin_key, set()).add(user)

            declared_agy = self._declared_agy_plugins(user)
            for plugin in sorted(antigravity_plugins(home)):
                if plugin not in declared_agy:
                    # agy records no source, and no other machine could
                    # reproduce a plugin nobody says where it came from.
                    skipped.append(f"{user}: antigravity plugin {plugin}")
                    continue
                agy_name, agy_source = declared_agy[plugin]
                found.setdefault((_AGY_METHOD, agy_name, plugin, agy_source),
                                 set()).add(user)

            reason = refusal(home)
            if reason:
                # An unreadable config looks like "no plugins"; capturing
                # nothing is honest, and the reason says why.
                skipped.append(f"{user}: opencode config ({reason})")
            else:
                for spec in sorted(read_plugins(home)):
                    if not OPENCODE_SPEC_RE.fullmatch(spec):
                        skipped.append(f"{user}: opencode plugin {spec}")
                        continue
                    found.setdefault((_OC_METHOD, opencode_plugin_name(spec),
                                      spec), set()).add(user)

            canonical, per_agent, skill_sources = skills_state(home)
            present = installed_agents(home)
            declared = self._agents_of(user)
            tools = self._declared_tools(user)
            for skill in sorted(canonical | {n for names in per_agent.values()
                                             for n in names}):
                if skill in tools:
                    # No lock records a skill its own program installed, so
                    # reality cannot say where it came from. The config can, and
                    # the machine confirms which agents actually have it.
                    command, wanted = tools[skill]
                    agents = {a for a in wanted
                              if carries_skill(a, skill, canonical, per_agent)}
                    if agents:
                        tool_key: Tuple[Any, ...] = ("tool", skill,
                                                     tuple(sorted(agents)),
                                                     command)
                        found.setdefault(tool_key, set()).add(user)
                    continue
                source = skill_sources.get(skill)
                if not source:
                    # Nothing records where it came from, so no other machine
                    # could reproduce it. Reported, never invented.
                    skipped.append(f"{user}: {skill}")
                    continue
                agents = {a for a in (present | declared)
                          if carries_skill(a, skill, canonical, per_agent)}
                if not agents:
                    # The canonical copy is there but no agent on this machine
                    # reads it, and nothing declares one either: naming an agent
                    # would be inventing a machine that does not exist.
                    skipped.append(f"{user}: {skill} (no agent reads it)")
                    continue
                skill_key: Tuple[Any, ...] = ("skills", skill,
                                              tuple(sorted(agents)), source)
                found.setdefault(skill_key, set()).add(user)

        if skipped:
            print("  ai_skills: not captured (no known source): "
                  + ", ".join(sorted(skipped)))
        if not found:
            return {_DOMAIN: {}}

        all_owners = sorted({u for owners in found.values() for u in owners})
        entries: List[Dict[str, Any]] = []
        for key in sorted(found, key=lambda k: (str(k[1]), str(k[0]))):
            owners = sorted(found[key])
            entry: Dict[str, Any]
            if key[0] == "tool":
                entry = {"name": key[1], "method": "tool", "command": key[3],
                         "agents": list(key[2])}
            elif key[0] == _OC_METHOD:
                entry = {"name": key[1], "method": _OC_METHOD, "source": key[2]}
            elif key[0] == "skills":
                entry = {"name": key[1], "method": "skills", "source": key[3],
                         "agents": list(key[2])}
            elif key[0] == _AGY_METHOD:
                entry = {"name": key[1], "method": _AGY_METHOD, "source": key[3]}
                if key[2] != key[1]:
                    entry["plugin"] = key[2]
            else:
                marketplace: Dict[str, Any] = {"name": key[2]}
                if key[3]:
                    marketplace["source"] = key[3]
                entry = {"name": key[1], "method": key[0],
                         "marketplace": marketplace}
            if owners != all_owners:
                entry["users"] = owners
            entries.append(entry)

        block: Dict[str, Any] = {"users": all_owners, "entries": entries}
        declared_policy = _field(self._block, "failure_policy")
        if declared_policy and declared_policy != "warn-and-continue":
            # Not something a machine can report: policy is carried over from
            # the config that was applied, or it would be lost on every sync.
            block["failure_policy"] = declared_policy
        return {_DOMAIN: block}

    def managed_keys(self) -> dict:
        """Items this action owns after apply.

        Excludes what an installer failed to produce under `warn-and-continue`,
        so the manifest never claims an artefact dasik could not install.
        """
        failed = set(self.failed_items)
        return {_DOMAIN: [i for i in sorted(self._desired()) if i not in failed]}

    def verify(self) -> bool:
        return not self.plan(managed=[])
