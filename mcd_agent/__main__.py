from __future__ import annotations

import sys

from mcd_agent.version_identity import installed_agent_version


def _load_main():
    # Runtime prerequisites belong to the verified external bootstrap. An import
    # failure must never turn a normal agent invocation into an installer.
    from mcd_agent.cli import main
    return main


def main() -> int:
    if sys.argv[1:] == ["--version"]:
        print(f"mcd-cli {installed_agent_version()}")
        return 0
    return _load_main()()


if __name__ == "__main__":
    raise SystemExit(main())
