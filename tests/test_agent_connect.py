import io
import json
import os
from pathlib import Path
import re
import runpy
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from fastapi.testclient import TestClient

from bugpilot import __main__ as cli_main
from bugpilot import __version__, agent_connect, cert, db, mcp_server
from bugpilot.api import create_app
from bugpilot.cli_ui import UI


class _FakeTTY(io.StringIO):
    def isatty(self) -> bool:
        return True


class AgentConnectTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.data_home = self.tmp / "bugpilot_home"
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.enterContext(
            patch.dict(
                os.environ,
                BUGPILOT_HOME=str(self.data_home),
                HOME=str(self.home),
                USERPROFILE=str(self.home),
                XDG_CONFIG_HOME=str(self.home / ".config"),
                APPDATA=str(self.home / "AppData/Roaming"),
                BUGPILOT_URL="",
                BUGPILOT_CODE="",
            )
        )

    def portable(self):
        data = agent_connect.build_portable_plugin_zip("https://bugpilot.test")
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            zf.extractall(self.tmp)
        return runpy.run_path(str(self.tmp / "bugpilot/bin/install_plugin.py"))

    def invoke(self, portable, *args, stdin=None):
        out = _FakeTTY() if stdin is not None else io.StringIO()
        with (
            patch("sys.stdin", stdin or io.StringIO()),
            patch("sys.stdout", out),
            patch("sys.stderr", out),
        ):
            if portable:
                rc = portable["main"]([*args, "--skip-verify"])
            else:
                rc = cli_main.main(["connect", *args])
        return rc, out.getvalue()

    def test_install_uninstall_require_explicit_target_without_ui(self):
        (self.home / ".cursor").mkdir()
        for portable in (None, self.portable()):
            for action in ([], ["--uninstall" if portable else "uninstall"]):
                options = [[], ["--no-input"]]
                if not portable:
                    options.append(["--json"])
                for option in options:
                    with self.subTest(portable=bool(portable), args=action + option):
                        rc, out = self.invoke(portable, *action, *option)
                        self.assertNotEqual(rc, 0)
                        for flag in ("--agent", "--all", "--path"):
                            self.assertIn(flag, out)
                        self.assertEqual(list((self.home / ".cursor").iterdir()), [])

    def test_portable_installer_does_not_prompt_into_captured_output(self):
        portable = self.portable()
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        with (
            os.fdopen(slave, "r") as inp,
            patch("sys.stdin", inp),
            patch("sys.stdout", _FakeTTY()),
            patch("builtins.input", side_effect=AssertionError("invisible prompt")),
            patch(
                "getpass.getpass", side_effect=AssertionError("invisible secret prompt")
            ),
        ):
            self.assertIsNone(
                portable["interactive_multiselect"]("选择", {"codex": True})
            )
            rc, out = self.invoke(portable, stdin=inp)
            self.assertEqual(rc, 1, out)
            self.assertIn("非交互模式", out)
            rc, out = self.invoke(portable, "--agent", "codex", stdin=inp)
            self.assertEqual(rc, 2, out)
            self.assertIn("缺少个人邀请码", out)

    def test_host_uninstall_preserves_targets_before_subcommand(self):
        custom = self.tmp / "custom"
        self.assertEqual(self.invoke(None, "--path", str(custom))[0], 0)
        for agent in ("codex", "cursor", "zcode"):
            self.assertEqual(self.invoke(None, "--agent", agent)[0], 0)

        rc, out = self.invoke(
            None, "--path", str(custom), "uninstall", "--all", "--json"
        )
        self.assertEqual(rc, 0, out)
        self.assertFalse((custom / "bugpilot").exists())
        for agent in ("codex", "cursor", "zcode"):
            self.assertTrue((self.home / f".{agent}/skills/bugpilot").is_dir())

        rc, out = self.invoke(
            None, "--agent", "cursor", "uninstall", "--agent", "zcode", "--json"
        )
        self.assertEqual(rc, 0, out)
        self.assertEqual(json.loads(out)["removed"], ["cursor", "zcode"])
        self.assertTrue((self.home / ".codex/skills/bugpilot").is_dir())
        rc, out = self.invoke(None, "--all", "uninstall", "--json")
        self.assertEqual(rc, 0, out)
        self.assertEqual(json.loads(out)["removed"], ["codex"])

    def test_foreign_mcp_and_invalid_json_are_never_replaced(self):
        for portable in (None, self.portable()):
            for agent, config, cases in (
                (
                    "cursor",
                    ".cursor/mcp.json",
                    [
                        "[]",
                        "false",
                        '{"mcpServers":null}',
                        '{"mcpServers":[]}',
                        '{"mcpServers":{"bugpilot":{"command":"mine"}}}',
                        '{"mcpServers":{},"mcpServers":{}}',
                        '{"mcpServers":{"other":{"scale":1.123456789012345678901}}}',
                        '{"mcpServers":{"other":{"scale":1e-700}}}',
                    ],
                ),
                (
                    "zcode",
                    ".zcode/cli/config.json",
                    [
                        "[]",
                        '{"mcp":null}',
                        '{"mcp":{"servers":1}}',
                        '{"mcp":{"servers":{"bugpilot":null}}}',
                    ],
                ),
            ):
                target = self.home / config
                target.parent.mkdir(parents=True, exist_ok=True)
                for content in cases:
                    with self.subTest(portable=bool(portable), config=content):
                        target.write_text(content)
                        args = ["--agent", agent]
                        rc, _ = self.invoke(
                            portable,
                            *args,
                            *(["--code", "example"] if portable else []),
                        )
                        self.assertNotEqual(rc, 0)
                        self.assertEqual(target.read_text(), content)
                        self.assertFalse((self.home / f".{agent}" / "skills").exists())
                        self.assertFalse(
                            (self.home / ".config/bugpilot-agent").exists()
                        )
                        self.invoke(
                            portable, "--uninstall" if portable else "uninstall", *args
                        )
                        self.assertEqual(target.read_text(), content)
                        row = next(
                            x
                            for x in agent_connect.list_agents()
                            if x["agent"] == agent
                        )
                        self.assertFalse(row["installed"])

    def test_custom_skills_keep_unowned_modified_and_extra_files(self):
        for portable in (None, self.portable()):
            root = self.home / ("portable" if portable else "host")
            args = ["--path", str(root)]
            uninstall = ["--uninstall" if portable else "uninstall", *args]
            skill = root / "bugpilot/SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text("mine")
            self.assertNotEqual(self.invoke(portable, *args)[0], 0)
            self.invoke(portable, *uninstall)
            self.assertEqual(skill.read_text(), "mine")
            skill.unlink()
            skill.parent.rmdir()
            self.assertEqual(self.invoke(portable, *args)[0], 0)
            original = skill.read_bytes()
            extra = skill.parent / "notes"
            extra.write_text("mine")
            skill.write_text("edited")
            self.assertNotEqual(self.invoke(portable, *args)[0], 0)
            self.invoke(portable, *uninstall)
            self.assertEqual(skill.read_text(), "edited")
            skill.write_bytes(original)
            self.assertEqual(self.invoke(portable, *uninstall)[0], 0)
            self.assertFalse(skill.exists())
            self.assertEqual(extra.read_text(), "mine")

    def test_untrusted_manifests_and_symlinks_are_preserved(self):
        for portable in (None, self.portable()):
            root = self.home / ("portable" if portable else "host")
            outside = self.home / "outside"
            outside.mkdir(exist_ok=True)
            user = outside / "note"
            user.write_text("safe")
            root.symlink_to(outside)
            args = ["--path", str(root)]
            uninstall = ["--uninstall" if portable else "uninstall", *args]
            self.assertNotEqual(self.invoke(portable, *args)[0], 0)
            self.invoke(portable, *uninstall)
            self.assertEqual(list(outside.iterdir()), [user])
            root.unlink()
            skill = root / "bugpilot/SKILL.md"
            skill.parent.mkdir(parents=True)
            marker = skill.parent / ".bugpilot-managed.json"
            skill.write_text("mine")
            for content in (
                "[]",
                "{}",
                '{"owner":"bugpilot","files":{"../../outside/note":"abc"}}',
            ):
                marker.write_text(content)
                self.invoke(portable, *uninstall)
                self.assertEqual(skill.read_text(), "mine")
                self.assertEqual(marker.read_text(), content)
            marker.unlink()
            marker.symlink_to(user)
            self.assertNotEqual(self.invoke(portable, *args)[0], 0)
            self.invoke(portable, *uninstall)
            self.assertTrue(marker.is_symlink())
            self.assertEqual(user.read_text(), "safe")

    def test_mcp_fingerprint_only_tracks_our_entry(self):
        for portable, agent, rel in (
            (None, "cursor", ".cursor/mcp.json"),
            (self.portable(), "zcode", ".zcode/cli/config.json"),
        ):
            args = ["--agent", agent]
            install = [*args, *(["--code", "example"] if portable else [])]
            uninstall = ["--uninstall" if portable else "uninstall", *args]
            self.assertEqual(self.invoke(portable, *install)[0], 0)
            config = self.home / rel
            payload = json.loads(config.read_text())
            servers = (
                payload["mcp"]["servers"] if agent == "zcode" else payload["mcpServers"]
            )
            servers["other"] = {"command": "user"}
            saved = servers["bugpilot"].copy()
            servers["bugpilot"]["args"] = ["edited"]
            config.write_text(json.dumps(payload))
            self.assertNotEqual(self.invoke(portable, *install)[0], 0)
            self.invoke(portable, *uninstall)
            self.assertEqual(json.loads(config.read_text()), payload)
            servers["bugpilot"] = saved
            config.write_text(json.dumps(payload))
            self.assertEqual(self.invoke(portable, *uninstall)[0], 0)
            del servers["bugpilot"]
            self.assertEqual(json.loads(config.read_text()), payload)

    def test_minimax_checks_launchers_and_keeps_extra_files(self):
        for portable in (None, self.portable()):
            args = ["--agent", "minimax-code"]
            install = [*args, *(["--code", "example"] if portable else [])]
            uninstall = ["--uninstall" if portable else "uninstall", *args]
            self.assertEqual(self.invoke(portable, *install)[0], 0)
            plugin = self.home / ".minimax/plugins/bugpilot"
            extra = plugin / "skills/bugpilot/notes.md"
            extra.write_text("mine")
            target = plugin / ("mcp.json" if portable else "bin/launch_mcp.py")
            original = target.read_bytes()
            target.write_text("edited")
            self.assertNotEqual(self.invoke(portable, *install)[0], 0)
            self.invoke(portable, *uninstall)
            self.assertEqual(target.read_text(), "edited")
            target.write_bytes(original)
            self.assertEqual(self.invoke(portable, *uninstall)[0], 0)
            self.assertFalse(target.exists())
            self.assertEqual(extra.read_text(), "mine")
            extra.unlink()
            extra.parent.rmdir()
            extra.parent.parent.rmdir()
            plugin.rmdir()

    def test_portable_shared_credentials_require_explicit_cleanup_after_last_target(
        self,
    ):
        portable = self.portable()
        cfg_dir = portable["user_config_dir"]()
        cred = cfg_dir / "credentials.json"
        for agent in ("cursor", "zcode"):
            self.assertEqual(
                self.invoke(portable, "--agent", agent, "--code", "example")[0], 0
            )
        original = cred.read_bytes()
        for args in (["--agent", "cursor"], ["--all"]):
            rc, out = self.invoke(portable, *args, "--code", "replacement")
            self.assertNotEqual(rc, 0)
            self.assertNotIn("replacement", out)
            self.assertEqual(cred.read_bytes(), original)
        for args in (
            ["--update-credentials", "--code", "replacement"],
            ["--uninstall", "--remove-credentials"],
        ):
            self.assertNotEqual(self.invoke(portable, "--agent", "cursor", *args)[0], 0)
            self.assertEqual(cred.read_bytes(), original)
            self.assertTrue((self.home / ".cursor/skills/bugpilot").exists())
        rc, _ = self.invoke(
            portable, "--all", "--update-credentials", "--code", "replacement"
        )
        self.assertEqual(rc, 0)
        original = cred.read_bytes()
        self.assertEqual(json.loads(original)["code"], "replacement")
        self.assertEqual(
            self.invoke(portable, "--uninstall", stdin=_FakeTTY("1\n"))[0], 0
        )
        self.assertFalse((self.home / ".cursor/skills/bugpilot").exists())
        self.assertTrue((self.home / ".zcode/skills/bugpilot").is_dir())
        self.assertEqual(cred.read_bytes(), original)
        extra = cfg_dir / "private.txt"
        extra.write_text("mine")
        self.assertEqual(self.invoke(portable, "--uninstall", "--all")[0], 0)
        self.assertEqual(cred.read_bytes(), original)
        self.assertEqual(
            self.invoke(portable, "--uninstall", "--all", "--remove-credentials")[0], 0
        )
        self.assertFalse(cred.exists())
        self.assertEqual(extra.read_text(), "mine")

    def test_portable_all_clients_and_interactive_selection(self):
        portable = self.portable()
        (self.home / ".codex").mkdir()
        (self.home / ".cursor").mkdir()
        with patch("getpass.getpass", return_value="example"):
            rc, _ = self.invoke(portable, stdin=_FakeTTY("1\n\n"))
        self.assertEqual(rc, 0)
        self.assertTrue((self.home / ".codex/skills/bugpilot/SKILL.md").is_file())
        self.assertFalse((self.home / ".cursor/mcp.json").exists())
        self.assertEqual(
            set(portable["ALL_AGENTS"]), set(agent_connect.SUPPORTED_AGENTS)
        )
        args = [arg for name in portable["ALL_AGENTS"] for arg in ("--agent", name)]
        self.assertEqual(self.invoke(portable, *args)[0], 0)
        self.assertEqual(self.invoke(portable, "--all")[0], 0)
        paths = portable["agent_paths"](self.home)
        self.assertTrue(
            all(portable["installed"](name, target) for name, target in paths.items())
        )
        self.assertFalse(any(item["installed"] for item in agent_connect.list_agents()))
        self.assertEqual(self.invoke(None, "uninstall", "--all")[0], 0)
        self.assertTrue(
            all(portable["installed"](name, target) for name, target in paths.items())
        )
        self.assertEqual(
            self.invoke(portable, "--uninstall", "--all", "--remove-credentials")[0], 0
        )
        self.assertFalse(
            any(portable["installed"](name, target) for name, target in paths.items())
        )

    def test_portable_missing_mcp_receipt_keeps_client_and_shared_runtime(self):
        portable = self.portable()
        cfg = portable["user_config_dir"]()
        manifest = cfg / portable["MANAGED_FILE"]
        for agent, rel, receipt in (
            ("cursor", ".cursor/mcp.json", ".mcp.json.bugpilot-managed.json"),
            ("claude-code", ".claude.json", ".claude.json.bugpilot-managed.json"),
        ):
            with self.subTest(agent=agent):
                config = self.home / rel
                config.parent.mkdir(exist_ok=True)
                config.write_text('{"mcpServers":{"user":{"command":"mine"}}}')
                args = ["--agent", agent]
                self.assertEqual(
                    self.invoke(portable, *args, "--code", "example")[0], 0
                )
                marker = config.with_name(receipt)
                saved = marker.read_bytes()
                marker.unlink()
                skill = (
                    portable["agent_paths"](self.home)[agent].target
                    / "bugpilot/SKILL.md"
                )
                files = (
                    config,
                    skill,
                    manifest,
                    cfg / "credentials.json",
                    cfg / portable["_BRIDGE"],
                )
                before = [p.read_bytes() for p in files]
                rc, out = self.invoke(
                    portable, "--uninstall", *args, "--remove-credentials"
                )
                self.assertNotEqual(rc, 0)
                self.assertIn("MCP", out)
                self.assertEqual([p.read_bytes() for p in files], before)
                marker.write_bytes(saved)
                self.assertEqual(
                    self.invoke(portable, "--uninstall", *args, "--remove-credentials")[
                        0
                    ],
                    0,
                )
                self.assertEqual(
                    json.loads(config.read_text())["mcpServers"],
                    {"user": {"command": "mine"}},
                )

    def test_portable_missing_receipt_blocks_mixed_detach_but_not_unrelated_cleanup(
        self,
    ):
        portable = self.portable()
        cfg = portable["user_config_dir"]()
        manifest = cfg / portable["MANAGED_FILE"]
        targets = ["--agent", "codex", "--agent", "zcode"]
        self.assertEqual(self.invoke(portable, *targets, "--code", "example")[0], 0)
        config = self.home / ".zcode/cli/config.json"
        config.with_name(".config.json.bugpilot-managed.json").unlink()
        foreign = self.home / ".claude.json"
        foreign.write_text('{"mcpServers":{"bugpilot":{"command":"mine"}}}')
        before = manifest.read_bytes()
        for args in (targets, ["--agent", "zcode"], ["--all", "--remove-credentials"]):
            self.assertNotEqual(self.invoke(portable, "--uninstall", *args)[0], 0)
            self.assertEqual(manifest.read_bytes(), before)
            for name in ("codex", "zcode"):
                self.assertTrue(
                    (self.home / f".{name}/skills/bugpilot/SKILL.md").is_file()
                )
        rc, _ = self.invoke(
            portable, "--uninstall", "--agent", "codex", "--agent", "claude-code"
        )
        self.assertEqual(rc, 0)
        self.assertFalse((self.home / ".codex/skills/bugpilot").exists())
        self.assertEqual(json.loads(manifest.read_text())["clients"], ["zcode"])
        self.assertEqual(
            foreign.read_text(), '{"mcpServers":{"bugpilot":{"command":"mine"}}}'
        )
        self.assertTrue((cfg / "credentials.json").is_file())
        self.assertTrue((cfg / portable["_BRIDGE"]).is_file())

    def test_portable_preserves_existing_credentials_and_tampered_bridge(self):
        portable = self.portable()
        cfg = portable["user_config_dir"]()
        cfg.mkdir(parents=True)
        creds = cfg / "credentials.json"
        creds.write_text('{"code":"manual"}')
        args = ["--agent", "cursor", "--code", "example"]
        self.assertNotEqual(self.invoke(portable, *args, "--update-credentials")[0], 0)
        self.invoke(portable, "--uninstall", "--all", "--remove-credentials")
        self.assertEqual(creds.read_text(), '{"code":"manual"}')
        self.assertFalse((self.home / ".cursor").exists())
        creds.unlink()
        self.assertEqual(self.invoke(portable, *args)[0], 0)
        bridge = cfg / "runtime/bin/bugpilot_mcp_bridge.py"
        bridge.write_text("mine")
        self.assertNotEqual(self.invoke(portable, *args)[0], 0)
        self.assertNotEqual(
            self.invoke(portable, "--uninstall", "--all", "--remove-credentials")[0], 0
        )
        self.assertEqual(bridge.read_text(), "mine")
        self.assertTrue(creds.is_file())
        self.assertTrue((self.home / ".cursor/skills/bugpilot/SKILL.md").is_file())

    def test_portable_registers_shared_client_before_publishing_its_mcp(self):
        portable = self.portable()
        cfg = portable["user_config_dir"]()
        manifest = cfg / portable["MANAGED_FILE"]
        credentials = cfg / "credentials.json"
        bridge = cfg / portable["_BRIDGE"]
        cursor = ["--agent", "cursor"]
        zcode = ["--agent", "zcode"]
        self.assertEqual(self.invoke(portable, *cursor, "--code", "example")[0], 0)
        original = [p.read_bytes() for p in (credentials, bridge)]
        config = self.home / ".zcode/cli/config.json"
        config.parent.mkdir(parents=True)
        config.write_text('{"user":true}')
        replace = os.replace

        def interrupt(source, destination):
            if destination == manifest:
                raise OSError("disk full")
            return replace(source, destination)

        with patch("os.replace", side_effect=interrupt):
            self.assertNotEqual(self.invoke(portable, *zcode)[0], 0)
        self.assertEqual(config.read_text(), '{"user":true}')
        self.assertEqual(json.loads(manifest.read_text())["clients"], ["cursor"])

        # A later interruption, after publishing the MCP but before its receipt,
        # must still protect the runtime from Cursor-only removal or rotation.
        with patch("os.link", side_effect=OSError("disk full")):
            self.assertNotEqual(self.invoke(portable, *zcode)[0], 0)
        self.assertIn("bugpilot", json.loads(config.read_text())["mcp"]["servers"])
        self.assertEqual(
            json.loads(manifest.read_text())["clients"], ["cursor", "zcode"]
        )
        for flags in (
            ["--uninstall", "--remove-credentials"],
            ["--update-credentials", "--code", "replacement"],
        ):
            self.assertNotEqual(self.invoke(portable, *cursor, *flags)[0], 0)
            self.assertEqual([p.read_bytes() for p in (credentials, bridge)], original)
            self.assertTrue((self.home / ".cursor/skills/bugpilot/SKILL.md").is_file())

    def test_rechecks_config_after_verification_before_any_write(self):
        portable = self.portable()
        config = self.home / ".cursor/mcp.json"
        config.parent.mkdir()
        config.write_text("{}")

        def edit_during_verification(*args):
            config.write_text('{"edited":true}')
            return True, "ok"

        main = portable["main"]
        with (
            patch.dict(main.__globals__, verify_connection=edit_during_verification),
            patch("sys.stderr", io.StringIO()),
            patch("sys.stdout", io.StringIO()),
        ):
            rc = main(["--agent", "cursor", "--no-input", "--code", "example"])
        self.assertNotEqual(rc, 0)
        self.assertEqual(config.read_text(), '{"edited":true}')
        self.assertFalse((config.parent / "skills").exists())
        self.assertFalse(portable["user_config_dir"]().exists())

    def test_interrupted_install_will_not_adopt_an_entry_without_its_receipt(self):
        for portable, agent, config in (
            (None, "cursor", self.home / ".cursor/mcp.json"),
            (self.portable(), "qwen-code", self.home / ".qwen/settings.json"),
        ):
            with self.subTest(agent=agent):
                config.parent.mkdir()
                user = {"command": "user-command"}
                config.write_text(json.dumps({"mcpServers": {"other": user}}))
                args = ["--agent", agent, *(["--code", "example"] if portable else [])]
                # Fail while publishing the new MCP receipt, after the shared
                # runtime (portable only) and existing config have reached disk.
                link = os.link

                def interrupt(source, destination):
                    if destination == config.with_name(
                        f".{config.name}.bugpilot-managed.json"
                    ):
                        raise OSError("disk full")
                    return link(source, destination)

                with patch("os.link", side_effect=interrupt):
                    rc, out = self.invoke(portable, *args)
                self.assertNotEqual(rc, 0)
                self.assertIn("核对", out)
                partial = json.loads(config.read_text())
                self.assertIn("bugpilot", partial["mcpServers"])
                self.assertEqual(partial["mcpServers"]["other"], user)
                partial["custom"] = "edited after interruption"
                config.write_text(json.dumps(partial))
                previous = config.read_bytes()
                rc, out = self.invoke(portable, *args)
                self.assertNotEqual(rc, 0)
                self.assertIn("无受管记录", out)
                self.assertEqual(config.read_bytes(), previous)
                self.assertFalse((config.parent / "skills").exists())
                # Once the user has checked and removed just the incomplete entry,
                # a new install and uninstall must preserve all other edits.
                del partial["mcpServers"]["bugpilot"]
                config.write_text(json.dumps(partial))
                self.assertEqual(self.invoke(portable, *args)[0], 0)
                action = "--uninstall" if portable else "uninstall"
                self.assertEqual(self.invoke(portable, action, "--agent", agent)[0], 0)
                self.assertEqual(json.loads(config.read_text()), partial)

    def test_connect_and_uninstall_across_all_13_agents_and_os_layouts(self):
        for plat in ("macos", "linux", "windows"):
            with self.subTest(platform=plat):
                home = self.tmp / f"home_{plat}"
                appdata = home / "AppData" / "Roaming"
                xdg = home / ".config"

                # 1. Antigravity (user config.json must stay untouched)
                (home / ".gemini" / "config").mkdir(parents=True)
                ag_user_cfg = home / ".gemini" / "config" / "config.json"
                ag_user_cfg.write_text('{"theme":"paper"}\n', encoding="utf-8")

                # 2. Claude Code (existing user skill + sibling MCP)
                (home / ".claude" / "skills" / "my-custom-skill").mkdir(parents=True)
                (
                    home / ".claude" / "skills" / "my-custom-skill" / "SKILL.md"
                ).write_text("# Custom\n", encoding="utf-8")
                (home / ".claude.json").write_text(
                    json.dumps({"mcpServers": {"other": {"command": "other-mcp"}}}),
                    encoding="utf-8",
                )

                # 3. Claude Desktop
                cd_dir = (
                    appdata / "Claude"
                    if plat == "windows"
                    else (
                        home / "Library" / "Application Support" / "Claude"
                        if plat == "macos"
                        else xdg / "Claude"
                    )
                )
                cd_dir.mkdir(parents=True)
                (cd_dir / "claude_desktop_config.json").write_text(
                    json.dumps({"mcpServers": {"keep-me": {"command": "keep"}}}),
                    encoding="utf-8",
                )

                # 4-5. Codex & Cursor
                (home / ".codex").mkdir(parents=True)
                (home / ".cursor").mkdir(parents=True)

                # 6. Z Code (mcp.servers schema + existing sibling server)
                (home / ".zcode" / "cli").mkdir(parents=True)
                (home / ".zcode" / "cli" / "config.json").write_text(
                    json.dumps(
                        {
                            "hooks": {},
                            "mcp": {
                                "servers": {
                                    "existing-z": {
                                        "type": "stdio",
                                        "command": "node",
                                        "args": ["z.js"],
                                    }
                                }
                            },
                        }
                    ),
                    encoding="utf-8",
                )

                # 7. Kimi Code
                (home / ".kimi-code").mkdir(parents=True)
                (home / ".kimi-code" / "mcp.json").write_text(
                    json.dumps({"mcpServers": {"kimi-ext": {"command": "uvx"}}}),
                    encoding="utf-8",
                )

                # 8. MiniMax Code (`mcode` AGENT_PLUGINS_V1)
                (home / ".minimax").mkdir(parents=True)

                # 9-13. Qwen Code, Trae (+ Trae CN), OpenCode, Windsurf, GitHub Copilot
                (home / ".qwen").mkdir(parents=True)
                (home / ".trae").mkdir(parents=True)
                (home / ".trae-cn").mkdir(parents=True)
                oc_dir = (
                    (home / ".config" / "opencode")
                    if plat == "windows"
                    else (xdg / "opencode")
                )
                oc_dir.mkdir(parents=True)
                (home / ".codeium" / "windsurf").mkdir(parents=True)
                (home / ".copilot").mkdir(parents=True)

                res = agent_connect.connect_agents(
                    home=home,
                    platform_kind=plat,
                    appdata=appdata,
                    xdg_config=xdg,
                    bugpilot_bin="/opt/bugpilot/bin/bugpilot",
                )
                self.assertTrue(res["ok"])
                installed_ids = [item["agent"] for item in res["installed"]]
                self.assertEqual(installed_ids, list(agent_connect.SUPPORTED_AGENTS))

                # Antigravity user config.json untouched
                self.assertEqual(
                    ag_user_cfg.read_text(encoding="utf-8"), '{"theme":"paper"}\n'
                )
                self.assertFalse((home / ".agents" / "skills" / "bugpilot").exists())

                # Z Code `mcp.servers.bugpilot` check
                zcode_cfg = json.loads(
                    (home / ".zcode" / "cli" / "config.json").read_text(
                        encoding="utf-8"
                    )
                )
                self.assertIn("existing-z", zcode_cfg["mcp"]["servers"])
                self.assertEqual(
                    zcode_cfg["mcp"]["servers"]["bugpilot"],
                    {
                        "type": "stdio",
                        "command": "/opt/bugpilot/bin/bugpilot",
                        "args": ["mcp"],
                        "enabled": True,
                    },
                )
                self.assertTrue(
                    (home / ".zcode" / "skills" / "bugpilot" / "SKILL.md").is_file()
                )

                # Kimi Code check
                kimi_cfg = json.loads(
                    (home / ".kimi-code" / "mcp.json").read_text(encoding="utf-8")
                )
                self.assertIn("kimi-ext", kimi_cfg["mcpServers"])
                self.assertIn("bugpilot", kimi_cfg["mcpServers"])
                self.assertTrue(
                    (home / ".kimi-code" / "skills" / "bugpilot" / "SKILL.md").is_file()
                )

                # MiniMax Code AGENT_PLUGINS_V1 schema & bare executable check
                mm_plug = home / ".minimax" / "plugins" / "bugpilot"
                mm_manifest = json.loads(
                    (mm_plug / "plugin.json").read_text(encoding="utf-8")
                )
                self.assertEqual(
                    mm_manifest["$schema"], agent_connect.AGENT_PLUGINS_PLUGIN_SCHEMA
                )
                mm_mcp = json.loads((mm_plug / "mcp.json").read_text(encoding="utf-8"))
                self.assertEqual(
                    mm_mcp["$schema"], agent_connect.AGENT_PLUGINS_MCP_SCHEMA
                )
                mm_srv = mm_mcp["mcpServers"]["bugpilot"]
                self.assertNotIn("/", mm_srv["command"])
                self.assertNotIn("\\", mm_srv["command"])
                self.assertEqual(mm_srv["args"], ["${PLUGIN_ROOT}/bin/launch_mcp.py"])

                # Qwen, Trae/Trae-CN, OpenCode, Windsurf, Copilot checks
                self.assertTrue(
                    (home / ".qwen" / "skills" / "bugpilot" / "SKILL.md").is_file()
                )
                self.assertTrue(
                    (home / ".trae" / "skills" / "bugpilot" / "SKILL.md").is_file()
                )
                self.assertTrue(
                    (home / ".trae-cn" / "skills" / "bugpilot" / "SKILL.md").is_file()
                )
                self.assertTrue((oc_dir / "skills" / "bugpilot" / "SKILL.md").is_file())
                self.assertTrue(
                    (
                        home
                        / ".codeium"
                        / "windsurf"
                        / "skills"
                        / "bugpilot"
                        / "SKILL.md"
                    ).is_file()
                )
                self.assertTrue(
                    (home / ".copilot" / "skills" / "bugpilot" / "SKILL.md").is_file()
                )

                # Uninstall removes all 13 cleanly while preserving user's sibling configs
                un = agent_connect.uninstall_agents(
                    home=home,
                    platform_kind=plat,
                    appdata=appdata,
                    xdg_config=xdg,
                )
                self.assertEqual(
                    set(un["removed"]), set(agent_connect.SUPPORTED_AGENTS)
                )
                self.assertFalse(mm_plug.exists())
                zcode_after = json.loads(
                    (home / ".zcode" / "cli" / "config.json").read_text(
                        encoding="utf-8"
                    )
                )
                self.assertEqual(
                    list(zcode_after["mcp"]["servers"].keys()), ["existing-z"]
                )
                kimi_after = json.loads(
                    (home / ".kimi-code" / "mcp.json").read_text(encoding="utf-8")
                )
                self.assertEqual(list(kimi_after["mcpServers"].keys()), ["kimi-ext"])

    def test_portable_bridge_never_reuses_an_invite_on_another_service(self):
        portable = self.portable()
        self.assertEqual(
            self.invoke(portable, "--agent", "cursor", "--code", "example")[0], 0
        )
        cfg = portable["user_config_dir"]() / "credentials.json"
        bridge = runpy.run_path(str(self.tmp / "bugpilot/bin/bugpilot_mcp_bridge.py"))
        resolve = bridge["resolve_settings"]
        self.assertEqual(resolve("", "", "", "")[1], "example")
        linked = self.tmp / "linked.json"
        linked.hardlink_to(cfg)
        original = cfg.read_bytes()
        self.assertFalse(resolve("", "", "", "")[1])
        for args in ([], ["--uninstall", "--remove-credentials"]):
            self.assertNotEqual(self.invoke(portable, "--agent", "cursor", *args)[0], 0)
            self.assertEqual(cfg.read_bytes(), original)
            self.assertEqual(linked.read_bytes(), original)
            self.assertTrue((self.home / ".cursor/skills/bugpilot").is_dir())
        linked.unlink()
        for url in (
            "https://other.test",
            "https://bugpilot.test:4433",
            "http://127.0.0.1:8123",
        ):
            with patch.dict(os.environ, BUGPILOT_URL=url):
                self.assertFalse(resolve("", "", "", "")[1])
                self.assertEqual(resolve("", "other", "", "")[1], "other")
        if os.name != "nt":
            self.assertEqual(cfg.stat().st_mode & 0o777, 0o600)
            cfg.chmod(0o644)
            self.assertFalse(resolve("", "", "", "")[1])
            cfg.chmod(0o600)
            copy = cfg.with_suffix(".copy")
            cfg.rename(copy)
            cfg.symlink_to(copy)
            self.assertFalse(resolve("", "", "", "")[1])

    def test_portable_distribution_rejects_embedded_credentials(self):
        for url in (
            "https://name:example@bugs.test",
            "https://bugs.test/?code=example",
            "https://bugs.test/#example",
            "https://bugs.test/install/example",
        ):
            with self.assertRaisesRegex(ValueError, "地址"):
                agent_connect.build_portable_plugin_zip(url)

    def test_portable_plugin_zip_desensitization_and_remote_installer(self):
        app = create_app()
        client = self.enterContext(TestClient(app, base_url="http://127.0.0.1"))
        secret_code = db.admin_code()
        self.assertEqual(
            client.post("/api/login", json={"code": secret_code}).status_code, 200
        )

        fake_ca = cert.RootCert(
            path=self.data_home / "root.crt",
            pem_bytes=b"-----BEGIN CERTIFICATE-----\nFAKECA==\n-----END CERTIFICATE-----\n",
            der_bytes=b"FAKE",
            sha256="a" * 64,
            fingerprint="AA:AA",
            short_code="AAAA·AAAA",
            subject="BugPilot Local CA",
            not_before="2026-01-01",
            not_after="2036-01-01",
        )
        with (
            patch.dict(os.environ, BUGPILOT_LAN_IP="192.168.1.88"),
            patch("bugpilot.cert.load_root_cert", return_value=fake_ca),
        ):
            meta = client.get("/api/agent-plugin")
            self.assertEqual(meta.status_code, 200, meta.text)
            self.assertEqual(
                meta.json()["mcp_url"], "https://192.168.1.88:8443/api/mcp"
            )
            self.assertTrue(meta.json()["ca_available"])

            dl = client.get("/api/agent-plugin.zip")
            self.assertEqual(dl.status_code, 200)
            self.assertEqual(dl.headers["content-type"], "application/zip")

        extract_dir = self.tmp / "unpacked"
        with zipfile.ZipFile(io.BytesIO(dl.content)) as zf:
            names = set(zf.namelist())
            self.assertEqual(len(zf.namelist()), len(names))
            self.assertEqual(
                names,
                {
                    "bugpilot/" + name
                    for name in (
                        "LICENSE",
                        "plugin.json",
                        ".claude-plugin/plugin.json",
                        "assets/logo.svg",
                        "skills/bugpilot/SKILL.md",
                        "bin/bugpilot_mcp_bridge.py",
                        "bin/install_plugin.py",
                        "tools_catalog.json",
                        "plugin_server.json",
                        "README.md",
                        "cert/bugpilot-root-ca.crt",
                    )
                },
            )
            self.assertEqual(
                zf.read("bugpilot/LICENSE"), (db.RELEASE / "LICENSE").read_bytes()
            )
            for path in ("plugin.json", ".claude-plugin/plugin.json"):
                manifest = json.loads(zf.read("bugpilot/" + path))
                self.assertEqual(manifest["name"], "bugpilot")
                self.assertEqual(manifest["version"], __version__)
                if path == "plugin.json":
                    self.assertIn("bugpilot/" + manifest["logo"], names)
            catalog = json.loads(zf.read("bugpilot/tools_catalog.json"))
            self.assertEqual(catalog, mcp_server.tools_catalog())
            guide = zf.read("bugpilot/skills/bugpilot/SKILL.md").decode()
            self.assertEqual(
                set(re.findall(r"\bbugpilot_[a-z_]+\b", guide)),
                {tool["name"] for tool in catalog},
            )
            for key in ("expected_revision", "expected_run_id", "cancel_merge"):
                self.assertIn(key, guide)
            readme = zf.read("bugpilot/README.md").decode()
            for option in ("--agent", "--all", "--path", "--remove-credentials"):
                self.assertIn(option, readme)
            self.assertIn("bugpilot/plugin.json", names)
            self.assertIn("bugpilot/skills/bugpilot/SKILL.md", names)
            self.assertIn("bugpilot/bin/bugpilot_mcp_bridge.py", names)
            self.assertIn("bugpilot/bin/install_plugin.py", names)
            self.assertIn("bugpilot/tools_catalog.json", names)
            self.assertIn("bugpilot/cert/bugpilot-root-ca.crt", names)
            for member in names:
                raw_text = zf.read(member).decode("utf-8", errors="ignore")
                self.assertNotIn(secret_code, raw_text)
            zf.extractall(extract_dir)

        # Exercise portable `install_plugin.py` on a simulated remote PC with Z Code, Kimi Code, and MiniMax Code.
        installer_mod = runpy.run_path(
            str(extract_dir / "bugpilot" / "bin" / "install_plugin.py")
        )
        remote_home = self.tmp / "remote_pc_home"
        for d in (".gemini", ".cursor", ".zcode", ".kimi-code", ".minimax"):
            (remote_home / d).mkdir(parents=True)
        remote_cfg = remote_home / ".config" / "bugpilot-agent"

        bridge_path = installer_mod["stage_runtime"](
            remote_cfg, "https://192.168.1.88:8443/api/mcp", "member-invite-xyz"
        )
        self.assertTrue(bridge_path.is_file())
        targets = ["antigravity", "cursor", "zcode", "kimi-code", "minimax-code"]
        installed = installer_mod["install_to_agents"](
            bridge_path, targets, home=remote_home
        )
        self.assertEqual(len(installed), 5)
        zcode_mcp_raw = (remote_home / ".zcode" / "cli" / "config.json").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("member-invite-xyz", zcode_mcp_raw)

        removed = installer_mod["uninstall_from_agents"](targets, home=remote_home)
        self.assertEqual(set(removed), set(targets))

    def test_cli_connect_path_and_export_json(self):
        skills_dir = self.tmp / "repo_skills"
        out_zip = self.tmp / "exported.zip"

        buf = io.StringIO()
        with patch("sys.stdout", buf):
            rc = cli_main.main(["connect", "--path", str(skills_dir), "--json"])
        self.assertEqual(rc, 0)
        res = json.loads(buf.getvalue())
        self.assertTrue(res["ok"])
        self.assertTrue((skills_dir / "bugpilot" / "SKILL.md").is_file())
        self.assertTrue((skills_dir / "bugpilot-onboard" / "SKILL.md").is_file())

        buf2 = io.StringIO()
        with patch("sys.stdout", buf2):
            rc2 = cli_main.main(
                [
                    "connect",
                    "export",
                    str(out_zip),
                    "--url",
                    "https://bugpilotlan.example.com:8443",
                    "--json",
                ]
            )
        self.assertEqual(rc2, 0)
        exp = json.loads(buf2.getvalue())
        self.assertTrue(exp["ok"])
        self.assertTrue(out_zip.is_file())

        buf3 = io.StringIO()
        with patch("sys.stdout", buf3):
            rc3 = cli_main.main(
                ["connect", "uninstall", "--path", str(skills_dir), "--json"]
            )
        self.assertEqual(rc3, 0)
        self.assertFalse((skills_dir / "bugpilot").exists())

    def test_interactive_multiselect_installs_only_chosen_agents_and_supports_all_flag(
        self,
    ):
        home = self.tmp / "interactive_home"
        for d in (".gemini", ".zcode", ".minimax", ".kimi-code"):
            (home / d).mkdir(parents=True)

        with patch("pathlib.Path.home", return_value=home):
            # 1. Interactive Enter without selecting anything -> installs 0, prints Space hint.
            out_empty = _FakeTTY()
            ui_empty = UI(stdin=_FakeTTY("\n"), stdout=out_empty)
            args_default = cli_main.parser().parse_args(["connect"])
            self.assertEqual(cli_main._run_connect_cli(args_default, ui_empty), 0)
            self.assertIn("未勾选任何 AI 助手", out_empty.getvalue())
            self.assertFalse((home / ".zcode" / "skills" / "bugpilot").exists())
            self.assertFalse((home / ".minimax" / "plugins" / "bugpilot").exists())

            # 2. Interactive selection of ONLY Z Code and MiniMax Code (items 2 and 4 in detected order:
            # antigravity=1, zcode=2, kimi-code=3, minimax-code=4).
            out_pick = _FakeTTY()
            ui_pick = UI(stdin=_FakeTTY("2,4\n"), stdout=out_pick)
            self.assertEqual(cli_main._run_connect_cli(args_default, ui_pick), 0)
            self.assertTrue(
                (home / ".zcode" / "skills" / "bugpilot" / "SKILL.md").is_file()
            )
            self.assertTrue(
                (home / ".minimax" / "plugins" / "bugpilot" / "plugin.json").is_file()
            )
            # Antigravity & Kimi Code were NOT selected, so they must remain untouched!
            self.assertFalse(
                (home / ".gemini" / "config" / "plugins" / "bugpilot").exists()
            )
            self.assertFalse((home / ".kimi-code" / "skills" / "bugpilot").exists())

            # 3. Interactive uninstall lists only the 2 installed ones (zcode=1, minimax-code=2); pick 1 (zcode).
            out_un = _FakeTTY()
            ui_un = UI(stdin=_FakeTTY("1\n"), stdout=out_un)
            args_un = cli_main.parser().parse_args(["connect", "uninstall"])
            self.assertEqual(cli_main._run_connect_cli(args_un, ui_un), 0)
            self.assertFalse((home / ".zcode" / "skills" / "bugpilot").exists())
            self.assertTrue(
                (home / ".minimax" / "plugins" / "bugpilot" / "plugin.json").is_file()
            )

            # 4. `--all` flag skips prompt and installs all detected agents.
            out_all = _FakeTTY()
            ui_all = UI(stdin=_FakeTTY(""), stdout=out_all)
            args_all = cli_main.parser().parse_args(["connect", "--all"])
            self.assertEqual(cli_main._run_connect_cli(args_all, ui_all), 0)
            self.assertTrue(
                (home / ".gemini" / "config" / "plugins" / "bugpilot").is_dir()
            )
            self.assertTrue((home / ".kimi-code" / "skills" / "bugpilot").is_dir())

    def test_portable_installer_supports_custom_path_install_and_uninstall(self):
        import runpy
        import zipfile

        zip_bytes = agent_connect.build_portable_plugin_zip("https://192.168.1.9:8443")
        extracted = self.tmp / "portable_extracted"
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            zf.extractall(extracted)

        installer_script = extracted / "bugpilot" / "bin" / "install_plugin.py"
        mod = runpy.run_path(str(installer_script))
        custom_skills = self.tmp / "custom_portable_skills"

        out_install = io.StringIO()
        with patch("sys.stdout", out_install):
            rc_in = mod["main"](["--path", str(custom_skills)])
        self.assertEqual(rc_in, 0)
        self.assertTrue((custom_skills / "bugpilot" / "SKILL.md").is_file())
        self.assertTrue(
            (custom_skills / "bugpilot" / ".bugpilot-managed.json").is_file()
        )

        out_remove = io.StringIO()
        with patch("sys.stdout", out_remove):
            rc_rm = mod["main"](["--uninstall", "--path", str(custom_skills)])
        self.assertEqual(rc_rm, 0)
        self.assertFalse((custom_skills / "bugpilot").exists())


if __name__ == "__main__":
    unittest.main()
