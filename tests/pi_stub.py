"""A stand-in for Pi's `node cli.js` so catalogue and readiness checks never touch the real ~/.pi/agent.

The stand-in is a shell script shaped like the real launch: `node cli.js --agent-dir <dir> --offline ...`.
`<dir>/catalogue` holds the `--list-models` table, `<dir>/not-ready` lists providers that
`pi auth check` reports as not ready.
"""

import os
from pathlib import Path
import shutil
import tempfile
from unittest.mock import patch

from bugpilot import agents


CATALOGUE = """provider         model                      context  max-out  thinking  images
zai-coding-cn    glm-5.4                    1M       131.1K   yes       yes
mock             mock-1                     128K     16K      yes       yes
mock             mock-plain                 128K     16K      no        no
other            other-1                    128K     16K      yes       no
"""

SCRIPT = """#!/bin/sh
# Stand-in for @earendil-works/pi-coding-agent/dist/bundle/cli.js.
args="$*"
# The real Pi reads the agent directory from PI_CODING_AGENT_DIR; --agent-dir is accepted too.
dir="${PI_CODING_AGENT_DIR:-}"
prev=""
for arg in "$@"; do
  [ "$prev" = "--agent-dir" ] && dir="$arg"
  prev="$arg"
done
case " $args " in
  *" --list-models "*)
    if [ -n "$dir" ] && [ -f "$dir/catalogue" ]; then /bin/cat "$dir/catalogue"; else /bin/echo "provider         model                      context  max-out  thinking  images"; /bin/echo "zai-coding-cn    glm-5.4                    1M       131.1K   yes       yes"; fi
    exit 0 ;;
  *" auth check "*)
    provider=""
    prev=""
    for arg in "$@"; do
      [ "$prev" = "--provider" ] && provider="$arg"
      prev="$arg"
    done
    if [ -n "$dir" ] && [ -f "$dir/auth-fails" ]; then /bin/echo "not json"; exit 2; fi
    if [ -n "$dir" ] && [ -f "$dir/not-ready" ] && /usr/bin/grep -qx "$provider" "$dir/not-ready"; then
      /usr/bin/printf '{"status":"not_ready","provider":"%s","reason":"credentials_not_configured"}\\n' "$provider"
      exit 1
    fi
    /usr/bin/printf '{"status":"ready","provider":"%s","authType":"api_key"}\\n' "$provider"
    exit 0 ;;
  *" --version "*) /bin/echo "1.10.0-stand-in"; exit 0 ;;
esac
exit 0
"""

NODE = '#!/bin/sh\nexec "$@"\n'


def install(testcase, catalogue=CATALOGUE):
    """Patch the program lookup and point the agent directory at a temporary stand-in directory."""
    root = Path(testcase.enterContext(tempfile.TemporaryDirectory())).resolve()
    agent_dir = root / "agent"
    agent_dir.mkdir()
    (agent_dir / "catalogue").write_text(catalogue)
    node = root / "node"
    node.write_text(NODE)
    node.chmod(0o755)
    script = root / "pi-coding-agent" / "dist" / "bundle" / "cli.js"
    script.parent.mkdir(parents=True)
    script.write_text(SCRIPT)
    script.chmod(0o755)
    testcase.enterContext(patch.dict(os.environ, BUGPILOT_PI_AGENT_DIR=str(agent_dir)))
    testcase.enterContext(patch.object(agents, "_program", return_value=(node, script)))
    forget()
    testcase.addCleanup(forget)
    return agent_dir


def forget():
    agents._models.clear()
    agents._states.clear()


def available() -> bool:
    """Whether the real Pi is installed, for tests that exercise the actual extension."""
    return agents._program() is not None and bool(shutil.which("node"))


def standalone(directory):
    """Write the stand-in where a real subprocess can find it: `bin/pi` and `bin/node` on PATH.

    Returns (bin directory, agent directory) for `PATH` and `BUGPILOT_PI_AGENT_DIR`.
    """
    directory = Path(directory)
    script = directory / "pi-coding-agent" / "dist" / "bundle" / "cli.js"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(SCRIPT)
    script.chmod(0o755)
    node = directory / "bin" / "node"
    node.parent.mkdir(exist_ok=True)
    node.write_text(NODE)
    node.chmod(0o755)
    launcher = directory / "bin" / "pi"
    if not launcher.exists():
        launcher.symlink_to(script)
    agent = directory / "agent"
    agent.mkdir(exist_ok=True)
    (agent / "catalogue").write_text(CATALOGUE)
    return node.parent, agent


def not_ready(agent_dir, provider):
    """Make the stand-in's `pi auth check` report `provider` as not ready."""
    path = Path(agent_dir) / "not-ready"
    providers = path.read_text().split() if path.exists() else []
    if provider not in providers:
        path.write_text("\n".join([*providers, provider]) + "\n")
