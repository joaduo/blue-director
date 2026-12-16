"""Project discovery — ``agent_users`` config is the source of truth.

``AgentProjectsRegistry`` lists the projects declared under
``agent.runner.agent_users`` (blue-secretary config): each entry knows
its agent user and resolves to ``<agent home>/<user.path>/<project>``.
Projects are dispatchable before their checkout exists — the
blue-agent broker provisions them lazily via ``setup_project``.

``ProjectRegistry`` (``projects_paths`` roots scanned one level deep)
is the fallback for configs without ``agent_users`` (host-single
mode — the pre-``agent_users`` project list).
"""

import logging
from collections import Counter
from pathlib import Path

from blue_agent.agent_users import (
    AgentUser,
    AgentUsersConfig,
    agent_home,
    projects_root,
)

logger = logging.getLogger(__name__)


class ProjectRegistry:
    def __init__(self, roots=()) -> None:
        self._roots = [Path(r).expanduser() for r in roots if r]

    def scan(self) -> "dict[str, Path]":
        """name -> resolved path; first root wins on collisions."""
        projects: dict[str, Path] = {}
        for root in self._roots:
            try:
                children = sorted(root.iterdir())
            except OSError:
                logger.warning("projects_path unreadable: %s", root)
                continue
            for child in children:
                if child.name.startswith("."):
                    continue
                try:
                    if not child.is_dir():
                        continue
                except OSError:
                    continue
                resolved = child.resolve()
                if child.name in projects:
                    logger.warning(
                        "project name %r collision: %s shadows %s",
                        child.name,
                        resolved,
                        projects[child.name],
                    )
                    continue
                projects[child.name] = resolved
        return projects

    def list(self) -> list[dict]:
        return [
            {"name": name, "path": str(path)}
            for name, path in sorted(self.scan().items())
        ]

    def names(self) -> list[str]:
        return sorted(self.scan())

    def resolve(self, name: str) -> "Path | None":
        """Entry name -> resolved project path, or None."""
        if (
            not name
            or "/" in name
            or "\\" in name
            or name in (".", "..")
        ):
            return None
        return self.scan().get(name)

    def entry(self, name: str) -> "dict | None":
        """The ``list()`` entry for ``name``, or None."""
        path = self.resolve(name)
        if path is None:
            return None
        return {"name": name, "path": str(path)}


class AgentProjectsRegistry:
    """Projects declared in ``agent.runner.agent_users``.

    Each project resolves to ``<agent home>/<user.path>/<project name>``
    — the same path BlueBroker routes on, so dispatch cwds always land
    inside the agent user's boundary. Entries carry ``agent_user`` so
    callers (LLM tools, UI) can show who runs the project. A project
    name claimed by several users is disambiguated as ``<user>/<name>``.
    """

    def __init__(self, agent_users: dict, *, home_lookup=None) -> None:
        cfg = AgentUsersConfig.from_mapping(agent_users)
        lookup = home_lookup or agent_home
        pairs: list[tuple[AgentUser, str, Path, str]] = []
        for user in (cfg.users.values() if cfg else []):
            # runtime:docker — `path` resolves against the CONTAINER
            # user's home (`/home/<user>`), not an account on the host;
            # the sidecar inside the container sees the same strings.
            if (user.runtime or "") == "docker":
                home = f"/home/{user.name}"
            else:
                home = lookup(user.name)
            if not home:
                logger.warning(
                    "agent user %r has no resolvable home — "
                    "its projects are not dispatchable",
                    user.name,
                )
                continue
            root = projects_root(user, home)
            for proj in user.projects.values():
                pairs.append((user, proj.name, root / proj.name, proj.repo))
        counts = Counter(pname for _, pname, _, _ in pairs)
        self._projects: dict[str, dict] = {}
        for user, pname, path, repo in pairs:
            ref = pname if counts[pname] == 1 else f"{user.name}/{pname}"
            if (user.runtime or "") == "docker":
                # Container path — host-side resolution would rewrite
                # it (e.g. macOS maps /home -> /System/Volumes/Data/home).
                spath = str(path)
            else:
                spath = str(path.resolve())
            self._projects[ref] = {
                "name": ref,
                "path": spath,
                "agent_user": user.name,
                "project": pname,
                "repo": repo,
                "runtime": user.runtime,
                "sidecar_url": user.sidecar_url,
            }

    def list(self) -> list[dict]:
        return [self._projects[k] for k in sorted(self._projects)]

    def names(self) -> list[str]:
        return sorted(self._projects)

    def resolve(self, name: str) -> "Path | None":
        """Project ref (``name`` or ``user/name``) -> project path."""
        if (
            not name
            or name.startswith("/")
            or "\\" in name
            or ".." in name.split("/")
        ):
            return None
        entry = self._projects.get(name)
        if entry is not None:
            return Path(entry["path"])
        # Tolerate "<user>/<project>" even when the name is unambiguous —
        # callers may qualify refs proactively.
        if "/" in name:
            user, _, proj = name.partition("/")
            for e in self._projects.values():
                if e["agent_user"] == user and e["project"] == proj:
                    return Path(e["path"])
        return None

    def entry(self, name: str) -> "dict | None":
        """The ``list()`` entry for ``name`` or ``user/name``, or None."""
        entry = self._projects.get(name)
        if entry is not None:
            return entry
        if name and "/" in name:
            user, _, proj = name.partition("/")
            for e in self._projects.values():
                if e["agent_user"] == user and e["project"] == proj:
                    return e
        return None
