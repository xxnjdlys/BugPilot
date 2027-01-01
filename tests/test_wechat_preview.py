"""WeChat mini-program previews: configuration, sandbox, coding seam, queue and acceptance.

Everything runs on a temporary data root, temporary Git repositories and stand-ins: the
install step is a scripted node command inside the real sandbox, the placeholder codes a
real image, and miniprogram-ci is replaced by a recording stub. No request ever reaches
WeChat and no model quota is used."""

import atexit
import base64
import contextlib
import errno
import fcntl
import io
import json
import os
import shutil
import socket
import sqlite3
import stat
import subprocess
import tarfile
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from PIL import Image, PngImagePlugin

from bugpilot import __main__ as cli
from bugpilot import db, isolation, preview, projects, worker
from bugpilot.api import create_app
from bugpilot.models import Cloudflare
from bugpilot.previews import shared, wechat
from bugpilot.previews.shared import PreviewError
from bugpilot.previews.wechat import Executor
from scripts import install


REAL_STEP = Executor._step


APPID = "wx0123456789abcdef"
OTHER_APPID = "wxfedcba9876543210"
PID = "P0001"
BRANCH = "bugpilot/bug-P0001-1"
REFUSED = {"EPERM", "denied"}

# What a lifecycle script of the install step and the offline build may try. Every probe
# must be refused: the user directory, hosted keys, the data root, other repositories,
# other previews, other caches, the final dist/, shared temp directories, the network
# (loopback and port 80) and host-control tools.
PROBES = r"""
const PATHS = JSON.parse(process.env.TEST_PROBE_PATHS);
const probe = {};
const attempt = (name, fn) => {
  try {
    fn();
    probe[name] = "ok";
  } catch (error) {
    probe[name] = typeof error.code === "string" ? error.code : "denied";
  }
};
const run = process.env.HOME.slice(0, process.env.HOME.lastIndexOf("/"));
attempt("home", () => fs.readdirSync(PATHS.home));
attempt("keys", () => fs.readdirSync(PATHS.keys));
attempt("data", () => fs.readFileSync(PATHS.data + "/bugpilot.sqlite3"));
attempt("otherRepo", () => fs.readFileSync(PATHS.otherRepo + "/package.json"));
attempt("otherPreview", () => fs.readdirSync(PATHS.otherPreview));
attempt("otherCache", () => fs.readdirSync(PATHS.cache + "/wechat/P9999"));
attempt("writeDist", () => fs.mkdirSync(run + "/dist/forged", { recursive: true }));
attempt("writeSharedTmp", () => fs.writeFileSync("/private/tmp/bugpilot-wechat-probe", "x"));
attempt("writeUserTmp", () => fs.writeFileSync(PATHS.userTmp + "/bugpilot-wechat-probe", "x"));
attempt("loopback", () => execFileSync("/usr/bin/nc", ["-z", "127.0.0.1", String(PATHS.port)]));
attempt("port80", () => execFileSync("/usr/bin/nc", ["-z", "-G", "3", "1.1.1.1", "80"]));
attempt("execOpen", () => execFileSync("/usr/bin/open", ["-a", "Finder"]));
"""

BUILD = (
    r"""
import { execFileSync } from "node:child_process";
import fs from "node:fs";
"""
    + PROBES
    + r"""
const appid = process.argv.includes("--prod") ? __APPIDS__.prod : __APPIDS__.test;
probe.install = fs.existsSync("install-probe.json")
  ? JSON.parse(fs.readFileSync("install-probe.json", "utf8"))
  : null;
fs.rmSync("dist", { recursive: true, force: true });
const out = "dist/build/mp-weixin";
fs.mkdirSync(out + "/pages/index", { recursive: true });
fs.writeFileSync(out + "/app.json", JSON.stringify({ pages: ["pages/index/index"] }));
fs.writeFileSync(out + "/pages/index/index.js", "Page({ value: __VALUE__ })\n");
fs.writeFileSync(out + "/app.js", "App({})\n");
fs.writeFileSync(
  out + "/project.config.json",
  JSON.stringify({
    appid,
    compileType: "miniprogram",
    libVersion: "",
    miniprogramRoot: "./",
    setting: {
      urlCheck: false,
      es6: true,
      enhance: true,
      postcss: false,
      minified: true,
      minifyWXML: true,
      minifyWXSS: true,
      bigPackageSizeSupport: true,
      coverView: true,
    },
    packOptions: {
      ignore: [
        { type: "suffix", value: ".md" },
        { type: "folder", value: "docs" },
        { type: "prefix", value: "drafts/" },
        { type: "file", value: "TODO.txt" },
        { type: "glob", value: "**/*.log" },
        { type: "folder", value: "../escape" },
        { type: "folder", value: "/etc" },
        { type: "suffix", value: "md" },
      ],
    },
  }),
);
fs.writeFileSync(out + "/project.private.config.json", '{"libVersion":"3.17.6"}');
fs.writeFileSync(out + "/.DS_Store", "x");
fs.writeFileSync(out + "/probe.json", JSON.stringify(probe));
"""
)

FAKE_NPM_CI = (
    r"""
const fs = require("node:fs");
const { execFileSync } = require("node:child_process");
"""
    + PROBES
    + r"""
fs.mkdirSync("node_modules/leftpad", { recursive: true });
fs.writeFileSync("node_modules/leftpad/index.js", "module.exports = () => '';\n");
fs.writeFileSync("install-probe.json", JSON.stringify(probe));
"""
)


def git(cwd, *args):
    return subprocess.run(
        ["/usr/bin/git", "-C", str(cwd), *args],
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": str(cwd),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Fixture",
            "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_NAME": "Fixture",
            "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=True,
    ).stdout.strip()


def pem() -> bytes:
    return rsa.generate_private_key(65537, 2048).private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


class _TTYStdin(io.StringIO):
    def isatty(self) -> bool:
        return True


_DEFAULT_PEM: bytes | None = None
_SCOPED_NODE_CACHE: tuple[Path, str] | None = None
_REPO_TPL_DIR: tempfile.TemporaryDirectory[str] | None = None
_REPO_TPLS: dict[tuple[str, bool, str, str | None, str], Path] = {}


def _default_pem() -> bytes:
    global _DEFAULT_PEM
    if _DEFAULT_PEM is None:
        _DEFAULT_PEM = pem()
    return _DEFAULT_PEM


def _cached_scoped_node() -> tuple[Path, str]:
    global _SCOPED_NODE_CACHE
    if _SCOPED_NODE_CACHE is None:
        first = wechat._scoped_nodes()[0]
        _SCOPED_NODE_CACHE = (first[1], ".".join(map(str, first[0])))
    return _SCOPED_NODE_CACHE


def wechat_entry(view: dict) -> dict:
    """The WeChat entry of a preview view (`preview.platforms`)."""
    (entry,) = [item for item in view["platforms"] if item["platform"] == "wechat"]
    return entry


class WechatCase(unittest.TestCase):
    """A uni-app-like single-package repository, a repaired Bug and a configured project."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "BUGPILOT_HOME": str(self.root / "data"),
                    "BUGPILOT_WORKTREES": str(self.root / "worktrees"),
                    "BUGPILOT_PREVIEWS": str(self.root / "previews"),
                    "BUGPILOT_CACHE": str(self.root / "cache"),
                    "BUGPILOT_PREVIEW_ID": "",
                },
            )
        )
        self.wake = self.enterContext(patch.object(wechat, "wake", return_value=None))

        # npm ci never runs from a test: the install step has to be replaced on purpose.
        def guarded(executor, name, argv, cwd, env, profile, log, timeout):
            if name == "依赖安装" and argv[1:2] != ["-e"]:
                raise AssertionError("测试必须替换依赖安装步骤，不能真的执行 npm ci")
            if name in ("依赖安装", "断网编译", "受控联网编译"):
                # Cached Git templates must never capture another case's paths or port.
                env = {**env, "TEST_PROBE_PATHS": json.dumps(self.paths)}
            return REAL_STEP(executor, name, argv, cwd, env, profile, log, timeout)

        self.enterContext(patch.object(Executor, "_step", guarded))
        self.listener = self.enterContext(socket.socket())
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(1)
        for name in ("other-repo", "previews/wechat/P0002/run-1", "cache/wechat/P9999"):
            (self.root / name).mkdir(parents=True, exist_ok=True)
            (self.root / name / "package.json").write_text("{}")
        self.paths = {
            "home": str(Path.home()),
            "keys": str(self.root / "data/wechat"),
            "data": str(self.root / "data"),
            "otherRepo": str(self.root / "other-repo"),
            "otherPreview": str(self.root / "previews/wechat/P0002/run-1"),
            "cache": str(self.root / "cache"),
            "userTmp": str(isolation._user_temp()),
            "port": self.listener.getsockname()[1],
        }
        self.client = self.enterContext(
            TestClient(create_app(), base_url="http://localhost")
        )
        self.assertTrue(
            self.client.post("/api/login", json={"code": db.admin_code()}).json()[
                "admin"
            ]
        )
        self.node, self.version = _cached_scoped_node()
        self.repo = self.repository("mini", prod_appid=OTHER_APPID)
        self.info = projects.register(self.repo, [], "小程序", allow_model_data=True)
        self.assertEqual(self.info.id, PID)
        self.assertEqual(self.info.blockers, [])
        # Another registered repository outside the user directory: denied by registration.
        projects.register(
            self.repository("other-repo"), [], "另一个项目", allow_model_data=True
        )
        self.work = self.root / "fix"
        git(self.repo, "worktree", "add", "-q", "-b", BRANCH, str(self.work), "main")
        invite = self.client.post(
            "/api/projects/P0001/members", json={"name": "测试员"}
        ).json()
        self.member = self.enterContext(
            TestClient(create_app(), base_url="http://127.0.0.1")
        )
        self.assertEqual(
            self.member.post("/api/login", json={"code": invite["code"]}).status_code,
            200,
        )
        self.number = self.submit("页面未更新")
        self.url = f"/api/projects/P0001/bugs/{self.number}"
        self.transition = self.url + "/transition"
        self.repair("broken page")
        self.key = self.root / "private.key"
        self.key.write_bytes(_default_pem())
        self.cli("wechat", "placeholder", "on")
        self.configure()

    def _init_repository(
        self, path: Path, name: str, *, declared: bool, appid: str, prod_appid, build
    ) -> Path:
        (path / "scripts").mkdir(parents=True, exist_ok=True)
        (path / "src/pages/index").mkdir(parents=True, exist_ok=True)
        scripts = {
            "build:mp-weixin": "node scripts/build.mjs",
            "build:mp-weixin:test": "node scripts/build.mjs",
        }
        if prod_appid:
            scripts["build:mp-weixin:prod"] = "node scripts/build.mjs --prod"
        (path / "package.json").write_text(
            json.dumps(
                {
                    "name": name,
                    "version": "1.0.0",
                    "scripts": scripts,
                    "dependencies": {"leftpad": "1.3.0"},
                }
            )
        )
        (path / "package-lock.json").write_text(
            json.dumps(
                {
                    "name": name,
                    "lockfileVersion": 3,
                    "requires": True,
                    "packages": {
                        "": {"name": name, "dependencies": {"leftpad": "1.3.0"}},
                        "node_modules/leftpad": {
                            "version": "1.3.0",
                            "resolved": "https://registry.npmjs.org/leftpad/-/leftpad-1.3.0.tgz",
                            "integrity": "sha512-" + "A" * 56,
                        },
                    },
                }
            )
        )
        (path / "scripts/build.mjs").write_text(
            (build or BUILD)
            .replace("__VALUE__", "1")
            .replace(
                "__APPIDS__", json.dumps({"test": appid, "prod": prod_appid or appid})
            )
        )
        (path / "src/pages/index/index.vue").write_text("<template>broken</template>\n")
        if declared:
            (path / ".node-version").write_text(self.version + "\n")
        git(path, "init", "-q", "-b", "main")
        git(path, "add", ".")
        git(path, "commit", "-qm", "Baseline")
        return path

    def repository(
        self, name, *, declared=True, appid=APPID, prod_appid=None, build=None
    ):
        global _REPO_TPL_DIR
        path = self.root / name
        if build is not None:
            return self._init_repository(
                path,
                name,
                declared=declared,
                appid=appid,
                prod_appid=prod_appid,
                build=build,
            )
        cache_key = (name, bool(declared), appid, prod_appid, self.version)
        tpl = _REPO_TPLS.get(cache_key)
        if tpl is None:
            if _REPO_TPL_DIR is None:
                _REPO_TPL_DIR = tempfile.TemporaryDirectory(
                    prefix="bugpilot-wechat-tpl-"
                )
                atexit.register(_REPO_TPL_DIR.cleanup)
            tpl = Path(tempfile.mkdtemp(dir=_REPO_TPL_DIR.name)).resolve()
            self._init_repository(
                tpl,
                name,
                declared=declared,
                appid=appid,
                prod_appid=prod_appid,
                build=None,
            )
            _REPO_TPLS[cache_key] = tpl
        shutil.copytree(tpl, path, dirs_exist_ok=True)
        return path

    def submit(self, description, client=None):
        response = (client or self.member).post(
            "/api/projects/P0001/bugs", json={"description": description}
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["number"]

    def repair(self, content, number=None, extra=None, round_no=1):
        """One local repair commit on the round's bugpilot branch, recorded like the Worker
        does; a later round starts a new branch from the baseline with a single commit."""
        number = number or self.number
        branch = BRANCH if round_no == 1 else f"bugpilot/bug-P0001-{round_no}"
        work = self.work if round_no == 1 else self.root / f"fix{round_no}"
        if round_no != 1:
            git(self.repo, "worktree", "add", "-q", "-b", branch, str(work), "main")
        (work / "src/pages/index/index.vue").write_text(
            f"<template>{content}</template>\n"
        )
        for name, text in (extra or {}).items():
            target = work / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
        git(work, "add", ".")
        git(work, "commit", "-qm", "Fix")
        self.fix = git(work, "rev-parse", "HEAD")
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE bugs SET status='modified', test_version='' WHERE number=?",
                (number,),
            )
            conn.execute(
                "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,summary,"
                "tests,branch,commits) VALUES('P0001',?,'finished','modified',?,0,'已修复',"
                "'[\"Agent check\"]',?,?)",
                (
                    number,
                    db.now(),
                    branch,
                    json.dumps([f"{self.repo.name}: {self.fix}"]),
                ),
            )

    def cli(self, *args, check=True):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(list(args))
        if check:
            self.assertEqual(code, 0, err.getvalue())
        return out.getvalue()

    def configure(self, *extra, check=True, appid=APPID):
        return self.cli(
            "wechat",
            "set",
            "--project",
            PID,
            "--test-script",
            "build:mp-weixin:test",
            "--test-appid",
            appid,
            "--test-key",
            str(self.key),
            *extra,
            check=check,
        )

    def enable(self, **switches):
        enabled = self.client.patch(
            "/api/projects/P0001", json={"wechat_enabled": True, **switches}
        )
        self.assertEqual(enabled.status_code, 200, enabled.text)
        return enabled.json()["wechat"]

    def detail(self, client=None, number=None):
        response = (client or self.client).get(
            f"/api/projects/P0001/bugs/{number or self.number}"
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def shown(self, client=None, number=None):
        """The WeChat platform of the issue's preview view: its status, run and QR
        details live in `preview.platforms`, one entry per registered platform."""
        return wechat_entry(self.detail(client, number)["preview"])

    def row(self, run_id):
        with db.connect() as conn:
            return wechat._run_row(conn, run_id)

    def start(self, target=None, run_id=None, client=None, number=None, check=True):
        body = {"action": "start_preview"}
        if target:
            body["target"] = target
        if run_id is not None:
            body["expected_run_id"] = run_id
        url = f"/api/projects/P0001/bugs/{number or self.number}/transition"
        response = (client or self.client).post(url, json=body)
        if check:
            self.assertEqual(response.status_code, 200, response.text)
        return response

    def queued(self, number=None):
        with db.connect() as conn:
            return conn.execute(
                "SELECT id FROM runs WHERE number=? AND stage='wechat' ORDER BY id DESC LIMIT 1",
                (number or self.number,),
            ).fetchone()[0]

    def step_override(self, name, script):
        """Replace one sandboxed step with a scripted node command; the others stay real.
        Overrides nest: a later one wraps the earlier ones."""
        original = Executor._step

        def step(executor, current, argv, cwd, env, profile, log, timeout):
            if current == name:
                argv = [str(self.node), "-e", script]
            return original(executor, current, argv, cwd, env, profile, log, timeout)

        return patch.object(Executor, "_step", step)

    def execute(self, install=None):
        """Run the executor here; only the install step is replaced, inside the real sandbox."""
        script = install or FAKE_NPM_CI
        with self.step_override("依赖安装", script):
            self.assertEqual(wechat.run(), 0)

    def ready(self, **kwargs):
        self.start(**kwargs)
        run_id = self.queued(kwargs.get("number"))
        self.execute()
        self.assertEqual(self.row(run_id)["result"], "ready", self.log(run_id))
        return run_id

    def log(self, run_id):
        path = wechat.log_path(run_id)
        return path.read_text() if path.exists() else "(no log)"

    def record(self, run_id):
        """What the miniprogram-ci stand-in recorded in the run's log, last call first."""
        lines = [
            line[len("RECORD ") :]
            for line in self.log(run_id).splitlines()
            if line.startswith("RECORD ")
        ]
        self.assertTrue(lines, "the stand-in recorded nothing")
        return json.loads(lines[-1])

    def state(self, run_id):
        with db.connect() as conn:
            run = conn.execute(
                "SELECT result, error FROM runs WHERE id=?", (run_id,)
            ).fetchone()
            detail = conn.execute(
                "SELECT * FROM wechat_runs WHERE run_id=?", (run_id,)
            ).fetchone()
        return run, detail

    def assert_probes(self, probe):
        self.assertTrue(probe, "no probes recorded")
        for name, value in probe.items():
            self.assertIn(value, REFUSED, f"{name} was {value}")

    def project(self):
        with db.connect() as conn:
            return db.project(conn, projects.find(conn, PID))

    def act(self, action, client=None, number=None, check=None, **fields):
        """One state transition; with `check` the status code must match exactly."""
        if action in {"release", "close"} and "expected_revision" not in fields:
            fields["expected_revision"] = self.detail(client, number)["preview"][
                "revision"
            ]
        response = (client or self.client).post(
            f"/api/projects/P0001/bugs/{number or self.number}/transition",
            json={"action": action, **fields},
        )
        if check is not None:
            self.assertEqual(response.status_code, check, response.text)
        return response

    def events(self, number=None):
        with db.connect() as conn:
            return [
                row[0]
                for row in conn.execute(
                    "SELECT text FROM events WHERE project_id=? AND number=? ORDER BY id",
                    (PID, number or self.number),
                )
            ]

    def backdate(self, run_id):
        """Push the last code generation and the last request past the 60 second cooldown."""
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE wechat_runs SET qr_generated_at=?, qr_refresh_requested_at=? "
                "WHERE run_id=?",
                ("2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00", run_id),
            )

    def fake_tool(self, behavior=None):
        """A recording stand-in for the locked miniprogram-ci inside the managed tool
        directory; ci_preview.cjs itself stays the real wrapper."""
        tools = wechat._tools()
        package = tools / "node_modules/miniprogram-ci"
        package.mkdir(parents=True, exist_ok=True)
        for name in ("package.json", "package-lock.json"):
            shutil.copyfile(wechat.MANIFEST / name, tools / name)
        (package / "package.json").write_text(
            json.dumps({"name": "miniprogram-ci", "version": wechat.TOOL_VERSION})
        )
        (package / "index.js").write_text(
            CI_STUB.replace("__PATHS__", json.dumps(self.paths)).replace(
                "__BEHAVIOR__", json.dumps(behavior or {})
            )
        )
        wechat._TOOL_CACHE.clear()
        shared.json_write(
            tools / wechat.TOOL_MARKER,
            {
                "version": wechat.TOOL_VERSION,
                "node_path": str(wechat.tool_node()[0].resolve()),
                "installed_at": db.now(),
            },
        )
        wechat._TOOL_CACHE.clear()

    def image(self, fmt, width=64):
        stream = io.BytesIO()
        Image.new("RGB", (width, 64), (255, 255, 255)).save(stream, fmt)
        return stream.getvalue()


# The stand-in records what the real wrapper handed to miniprogram-ci (never the key) and
# what the code step's sandbox lets it see, then behaves as the test asked.
CI_STUB = r"""
'use strict'
const fs = require('node:fs')
const PATHS = __PATHS__
const BEHAVIOR = __BEHAVIOR__
const attempt = (fn) => {
  try {
    fn()
    return 'ok'
  } catch (error) {
    return typeof error.code === 'string' ? error.code : 'denied'
  }
}
class Project {
  constructor(options) {
    this.options = options
    this.probes = {
      keys: attempt(() => fs.readdirSync(PATHS.keys)),
      key: attempt(() => fs.readFileSync(PATHS.keyFile)),
      home: attempt(() => fs.readdirSync(PATHS.home)),
      data: attempt(() => fs.readFileSync(PATHS.data + '/bugpilot.sqlite3')),
      otherPreview: attempt(() => fs.readdirSync(PATHS.otherPreview)),
      otherCache: attempt(() => fs.readdirSync(PATHS.cache + '/wechat/P9999')),
      distWrite: attempt(() => fs.writeFileSync(options.projectPath + '/forged.js', 'x')),
      sharedTmp: attempt(() => fs.writeFileSync('/private/tmp/bugpilot-ci-probe', 'x')),
    }
  }
}
async function preview(options) {
  if (BEHAVIOR.beforeSendDelay) {
    process.stdout.write('BEFORE_SEND\n')
    await new Promise((done) => setTimeout(done, BEHAVIOR.beforeSendDelay))
  }
  const key = options.project.options.privateKey
  const record = {
    node: process.execPath,
    argv: process.argv.slice(1),
    keyIsPem: key.startsWith('-----BEGIN '),
    keyLength: key.length,
    keyInArgvOrEnv: JSON.stringify([process.argv, process.env]).includes(key.split('\n')[1]),
    appid: options.project.options.appid,
    projectPath: options.project.options.projectPath,
    robot: options.robot,
    desc: options.desc,
    qrcodeFormat: options.qrcodeFormat,
    qrcodeOutputDest: options.qrcodeOutputDest,
    setting: options.setting,
    bigPackageSizeSupport: options.bigPackageSizeSupport,
    env: {
      NO_PROXY: process.env.NO_PROXY,
      no_proxy: process.env.no_proxy,
      HOME: process.env.HOME,
      TMPDIR: process.env.TMPDIR,
      userconfig: process.env.npm_config_userconfig,
      globalconfig: process.env.npm_config_globalconfig,
      proxy: process.env.HTTPS_PROXY || process.env.https_proxy || '',
      nodeOptions: process.env.NODE_OPTIONS || '',
    },
    cwd: process.cwd(),
    probes: options.project.probes,
  }
  process.stdout.write('RECORD ' + JSON.stringify(record) + '\n')
  if (BEHAVIOR.fail) throw new Error(BEHAVIOR.fail)
  if (BEHAVIOR.none) return {}
  fs.writeFileSync(options.qrcodeOutputDest, Buffer.from(BEHAVIOR.image, 'base64'))
  return { subPackageInfo: [], pluginInfo: [] }
}
module.exports = { Project, preview }
"""
# setup's npm ci stand-in: records the locked version the way npm lays it out, reports the
# environment it ran in and what its sandbox let it see, and only touches a refused
# loopback port.
NPM_CI_STUB = r"""
'use strict'
const fs = require('node:fs')
const net = require('node:net')
const PATHS = __PATHS__
const attempt = (fn) => {
  try {
    fn()
    return 'ok'
  } catch (error) {
    return typeof error.code === 'string' ? error.code : 'denied'
  }
}
const loopback = (port) =>
  new Promise((done) => {
    const socket = net.connect({ host: '127.0.0.1', port })
    const finish = (result) => {
      socket.destroy()
      done(result)
    }
    socket.setTimeout(4000, () => finish('timeout'))
    socket.on('connect', () => finish('connected'))
    socket.on('error', (error) => finish(error.code || 'error'))
  })
async function main() {
  const lock = JSON.parse(fs.readFileSync('package-lock.json', 'utf8'))
  const version = lock.packages['node_modules/miniprogram-ci'].version
  fs.mkdirSync('node_modules/miniprogram-ci', { recursive: true })
  fs.writeFileSync(
    'node_modules/miniprogram-ci/package.json',
    JSON.stringify({ name: 'miniprogram-ci', version }),
  )
  const record = {
    argv: process.argv.slice(2),
    node: process.execPath,
    cwd: process.cwd(),
    home: process.env.HOME,
    tmp: process.env.TMPDIR,
    cache: process.env.npm_config_cache,
    userconfig: process.env.npm_config_userconfig,
    globalconfig: process.env.npm_config_globalconfig,
    registry: process.env.npm_config_registry,
    proxy: process.env.HTTPS_PROXY || process.env.https_proxy || '',
    nodeOptions: process.env.NODE_OPTIONS || '',
    version,
    loopback: await loopback(PATHS.port),
    probes: {
      keys: attempt(() => fs.readdirSync(PATHS.keys)),
      data: attempt(() => fs.readFileSync(PATHS.data + '/bugpilot.sqlite3')),
      repo: attempt(() => fs.readdirSync(PATHS.repo)),
      otherRepo: attempt(() => fs.readdirSync(PATHS.otherRepo)),
      home: attempt(() => fs.readdirSync(PATHS.home)),
      npmrc: attempt(() => fs.readFileSync(PATHS.home + '/.npmrc')),
      previews: attempt(() => fs.readdirSync(PATHS.otherPreview)),
      outside: attempt(() => fs.writeFileSync(PATHS.outside, 'x')),
    },
  }
  fs.writeFileSync('probe.json', JSON.stringify(record))
}
main()
"""


class ExecutorTest(WechatCase):
    """The executor end to end: snapshot, sandboxed install, offline build, sanitized
    output, placeholder coding, ready, refresh, stop, rebuild, other target, reopen,
    close and merge."""

    def test_placeholder_loop_from_repair_to_close_and_merge(self):
        self.enable(wechat_auto_preview=True, auto_merge=True)
        detail = self.detail()
        self.assertTrue(wechat_entry(detail["preview"])["wechat"]["auto_preview"])
        self.assertTrue(detail["preview"]["auto_merge"])
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE bugs SET status='pending' WHERE project_id=? AND number=?",
                (PID, self.number),
            )
        outcome = worker.Outcome(
            result="modified",
            summary="已修复",
            tests=["Agent check"],
            commits=[f"{self.repo.name}: {self.fix}"],
            unverified=True,
        )
        # 修复完成：记录结果与加入微信预览队列在同一事务里。
        with patch.object(worker, "execute", return_value=outcome):
            self.assertEqual(worker.run()[0]["result"], "modified")
        run_id = self.queued()
        self.assertEqual(self.row(run_id)["result"], "queued")
        self.wake.assert_called_once()
        preview = self.detail()["preview"]
        shown = wechat_entry(preview)
        self.assertEqual(
            (
                shown["platform"],
                shown["status"],
                shown["run_id"],
                shown["wechat"]["origin"],
            ),
            ("wechat", "queued", run_id, "auto"),
        )
        self.assertEqual(
            (shown["wechat"]["target"], shown["wechat"]["robot"]),
            ("test", 0),
        )
        self.assertEqual(self.shown(self.member)["status"], "queued")
        self.assertIn("已加入队列（测试构建，自动出码", self.events()[-1])
        self.assertIn(wechat.PLACEHOLDER_NOTE, self.events()[-1])

        self.execute()
        run, extra = self.state(run_id)
        self.assertEqual(run["result"], "ready", self.log(run_id))
        self.assertEqual((extra["robot"], extra["qr_count"]), (30, 1))
        run_dir = wechat.run_dir(PID, run_id)
        self.assertEqual(
            sorted(path.name for path in run_dir.iterdir()),
            [".bugpilot-preview", "dist", "dist.sha256.json", "qr.png"],
        )
        with Image.open(wechat.qr_path(PID, run_id)) as code:
            self.assertEqual(code.format, "PNG")
        built = run_dir / "dist"
        self.assertEqual(
            sorted(
                str(path.relative_to(built))
                for path in built.rglob("*")
                if path.is_file()
            ),
            [
                "app.js",
                "app.json",
                "pages/index/index.js",
                "probe.json",
                "project.config.json",
            ],
        )
        config = json.loads((built / "project.config.json").read_bytes())
        self.assertEqual((config["appid"], config["libVersion"]), (APPID, "latest"))
        self.assertTrue((run_dir / "dist.sha256.json").is_file())
        # 安装脚本与断网编译脚本都读不到用户目录、私钥、数据根、其他仓库/预览/缓存，也写不进产物目录和临时目录、连不上回环。
        probe = json.loads((built / "probe.json").read_bytes())
        self.assert_probes(probe.pop("install"))
        self.assert_probes(probe)
        self.assertFalse((built / "install-probe.json").exists())
        log = self.log(run_id)
        for step in ("依赖安装", "断网编译", "出码（占位，不联网）"):
            self.assertIn(step, log)
        self.assertNotIn("PRIVATE KEY", log)

        detail = self.detail()
        preview = detail["preview"]
        self.assertEqual(
            (detail["bug"]["status"], detail["bug"]["test_version"]),
            ("retest", f"微信预览 #{run_id}"),
        )
        entry = wechat_entry(preview)
        self.assertEqual(
            (entry["status"], entry["run_id"], preview["acceptance_run_id"]),
            ("ready", run_id, run_id),
        )
        shown = entry["wechat"]
        self.assertEqual(
            (
                shown["qr_url"],
                shown["qr_count"],
                shown["qr_refreshing"],
                shown["can_refresh"],
                shown["placeholder"],
            ),
            (
                f"/api/projects/P0001/bugs/{self.number}/previews/{run_id}/qr",
                1,
                False,
                True,
                True,
            ),
        )
        self.assertIn(wechat.PLACEHOLDER_NOTE, detail["runs"][0]["summary"])
        self.assertIn("已就绪（测试构建", self.events()[-1])
        self.assertIn(wechat.PLACEHOLDER_NOTE, self.events()[-1])
        response = self.member.get(shown["qr_url"])
        self.assertEqual(response.status_code, 200)

        # 重新出码：成员可发起测试构建的刷码，旧码在成功前一直可用。
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE wechat_runs SET qr_generated_at=? WHERE run_id=?",
                ("2026-01-01T00:00:00+00:00", run_id),
            )
        refreshed = self.member.post(
            self.transition, json={"action": "refresh_qr", "expected_run_id": run_id}
        )
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        self.assertTrue(self.shown()["wechat"]["qr_refreshing"])
        self.execute()
        run, extra = self.state(run_id)
        self.assertEqual(
            (
                run["result"],
                extra["qr_count"],
                extra["qr_refreshing"],
                extra["qr_error"],
            ),
            ("ready", 2, 0, ""),
        )
        self.assertIn("重新出码", self.log(run_id))

        # 停止：回到已修改，释放槽位，目录清理。
        stopped = self.client.post(
            self.transition, json={"action": "stop_preview", "expected_run_id": run_id}
        )
        self.assertEqual(stopped.status_code, 200, stopped.text)
        self.assertEqual(stopped.json()["status"], "modified")
        self.assertEqual(self.row(run_id)["result"], "stopped")
        self.assertEqual(self.state(run_id)[1]["ready_slot"], 0)
        self.assertFalse(wechat.run_dir(PID, run_id).exists())
        self.assertIn("已停止", self.events()[-1])

        # 原目标重建。
        again = self.ready()
        self.assertGreater(again, run_id)
        self.client.post(
            self.transition, json={"action": "stop_preview", "expected_run_id": again}
        )
        # 换目标：先登记正式构建（当前没有未结束的预览），再生成正式构建。
        self.configure("--prod-script", "build:mp-weixin", "--prod-appid", APPID)
        prod = self.ready(target="prod")
        self.assertEqual(self.shown()["wechat"]["target"], "prod")
        # 就绪态换目标重建：带当前运行编号，旧运行被替换。
        self.start(target="test", run_id=prod)
        self.assertEqual(self.row(prod)["result"], "stopped")
        self.assertEqual(self.state(prod)[1]["ready_slot"], 0)
        self.assertIn("已被新运行替换", self.events()[-2])
        self.assertIn("已加入队列", self.events()[-1])
        back = self.queued()
        self.execute()
        self.assertEqual(self.row(back)["result"], "ready")
        self.assertEqual(self.shown()["wechat"]["target"], "test")

        # 打回：停止预览，不合入。
        reopened = self.member.post(
            self.transition, json={"action": "reopen", "expected_run_id": back}
        )
        self.assertEqual(reopened.status_code, 200, reopened.text)
        self.assertEqual(reopened.json()["status"], "pending")
        self.assertEqual(self.row(back)["result"], "stopped")
        self.assertEqual(self.state(back)[1]["ready_slot"], 0)
        self.assertFalse(wechat.run_dir(PID, back).exists())
        self.assertIn("已打回", self.events()[-2])
        self.assertEqual(self.events()[-1], "复测未通过，重新处理")

        # 新一轮修复后确认关闭：合入绑定的修复提交。
        # 新一轮修复（新分支、单个提交）后确认关闭：合入绑定的修复提交。
        self.repair("fixed again", round_no=2)
        final = self.ready()
        with patch("bugpilot.worker.wake_merges") as wake_merge:
            closed = self.member.post(
                self.transition,
                json={
                    "action": "close",
                    "expected_revision": self.detail(self.member)["preview"][
                        "revision"
                    ],
                    "expected_run_id": final,
                },
            )
        self.assertEqual(closed.status_code, 200, closed.text)
        self.assertEqual(
            (closed.json()["status"], closed.json()["test_version"]),
            ("closed", f"微信预览 #{final}"),
        )
        wake_merge.assert_called_once()
        self.assertEqual(self.row(final)["result"], "stopped")
        merged = worker.drain_requests(wait=False)
        self.assertEqual([item["result"] for item in merged], ["merged"], merged)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.fix)
        with db.connect() as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT result FROM runs WHERE project_id=? AND number=? AND stage='merge'",
                    (PID, self.number),
                ).fetchone()[0],
                "merged",
            )

    def test_same_appid_coexists_with_descending_robots_and_lru_reuse(self):
        self.enable(auto_merge=True)
        # 默认 1-30：同 AppID 多问题并存就绪，按高编号倒序分配（30 → 29 → 28），互不阻塞。
        first = self.ready()
        second = self.submit("第二个问题")
        self.repair("second fix", number=second, round_no=2)
        self.start(number=second)
        second_run = self.queued(second)
        third = self.submit("第三个问题")
        self.repair("third fix", number=third, round_no=3)
        self.start(number=third)
        third_run = self.queued(third)
        self.execute()
        self.assertEqual(
            (
                self.row(first)["result"],
                self.row(second_run)["result"],
                self.row(third_run)["result"],
            ),
            ("ready", "ready", "ready"),
        )
        self.assertEqual(
            (
                self.state(first)[1]["robot"],
                self.state(second_run)[1]["robot"],
                self.state(third_run)[1]["robot"],
            ),
            (30, 29, 28),
        )
        self.assertEqual(self.shown(number=second)["wechat"]["robot"], 29)
        self.assertEqual(self.shown(number=third)["wechat"]["robot"], 28)
        # 停止第二单释放 robot 29，不影响第一、三单就绪与二维码读取；第四单优先拿到空闲的 29。
        self.client.post(
            f"/api/projects/P0001/bugs/{second}/transition",
            json={"action": "stop_preview", "expected_run_id": second_run},
        )
        self.assertEqual(self.row(first)["result"], "ready")
        self.assertEqual(self.row(third_run)["result"], "ready")
        self.assertEqual(
            self.client.get(self.shown(number=third)["wechat"]["qr_url"]).status_code,
            200,
        )
        fourth = self.submit("第四个问题")
        self.repair("fourth fix", number=fourth, round_no=4)
        self.start(number=fourth)
        fourth_run = self.queued(fourth)
        self.execute()
        self.assertEqual(
            (self.row(fourth_run)["result"], self.state(fourth_run)[1]["robot"]),
            ("ready", 29),
        )
        # 关闭第一单不影响第三、四单继续复测。
        with patch("bugpilot.worker.wake_merges") as wake_merge:
            closed = self.member.post(
                self.transition,
                json={
                    "action": "close",
                    "expected_revision": self.detail(self.member)["preview"][
                        "revision"
                    ],
                    "expected_run_id": first,
                },
            )
        self.assertEqual(closed.status_code, 200, closed.text)
        wake_merge.assert_called_once()
        self.assertEqual(self.row(third_run)["result"], "ready")
        self.assertEqual(self.row(fourth_run)["result"], "ready")

        # 全部停止后改用小区间 --robot 29-30 验证满池超限时按 LRU 复用、永不阻塞，以及刷码选槽。
        for num, rid in ((third, third_run), (fourth, fourth_run)):
            self.client.post(
                f"/api/projects/P0001/bugs/{num}/transition",
                json={"action": "stop_preview", "expected_run_id": rid},
            )
        self.configure("--robot", "29-30")
        fifth = self.submit("第五个问题")
        self.repair("fifth fix", number=fifth, round_no=5)
        self.start(number=fifth)
        r1 = self.queued(fifth)
        self.execute()
        sixth = self.submit("第六个问题")
        self.repair("sixth fix", number=sixth, round_no=6)
        self.start(number=sixth)
        r2 = self.queued(sixth)
        self.execute()
        self.assertEqual(
            (self.state(r1)[1]["robot"], self.state(r2)[1]["robot"]), (30, 29)
        )
        # 第七个问题超出 2 个槽位上限：不阻塞，自动复用最久未出码的 robot 30。
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE wechat_runs SET qr_generated_at='2026-01-01T00:00:00.000+00:00' WHERE run_id=?",
                (r1,),
            )
            conn.execute(
                "UPDATE wechat_runs SET qr_generated_at='2026-01-01T00:05:00.000+00:00' WHERE run_id=?",
                (r2,),
            )
        seventh = self.submit("第七个问题")
        self.repair("seventh fix", number=seventh, round_no=7)
        self.start(number=seventh)
        r3 = self.queued(seventh)
        self.execute()
        self.assertEqual(
            (self.row(r3)["result"], self.state(r3)[1]["robot"]), ("ready", 30)
        )
        # r2 独占 29：刷码继续沿用 29，不顶掉 r3。
        self.backdate(r2)
        refreshed_r2 = self.client.post(
            f"/api/projects/P0001/bugs/{sixth}/transition",
            json={"action": "refresh_qr", "expected_run_id": r2},
        )
        self.assertEqual(refreshed_r2.status_code, 200, refreshed_r2.text)
        self.execute()
        self.assertEqual(self.state(r2)[1]["robot"], 29)
        # r1 原 robot 30 已被更新的 r3 占用，且 r2 刚刷过码更新于 r3：r1 刷码复用相对更旧的 30（或按 LRU）。
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE wechat_runs SET qr_generated_at='2026-01-01T00:02:00.000+00:00' WHERE run_id=?",
                (r2,),
            )
            conn.execute(
                "UPDATE wechat_runs SET qr_generated_at='2026-01-01T00:10:00.000+00:00' WHERE run_id=?",
                (r3,),
            )
        self.backdate(r1)
        refreshed_r1 = self.client.post(
            f"/api/projects/P0001/bugs/{fifth}/transition",
            json={"action": "refresh_qr", "expected_run_id": r1},
        )
        self.assertEqual(refreshed_r1.status_code, 200, refreshed_r1.text)
        self.execute()
        # r1 的原 30 被更新的 r3 占用，故按 LRU 复用更旧的 29，避免顶掉最新的 r3。
        self.assertEqual(self.state(r1)[1]["robot"], 29)

    def test_legacy_db_migration_drops_ready_slot_index_and_backfills_robots(self):
        with db.connect(write=True) as conn:
            conn.execute("DROP TABLE wechat_runs")
            conn.execute("DROP TABLE wechat_configs")
            conn.execute(
                """
                CREATE TABLE wechat_configs (
                    project_id TEXT PRIMARY KEY REFERENCES projects(id),
                    enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0,1)),
                    auto_preview INTEGER NOT NULL DEFAULT 0 CHECK(auto_preview IN (0,1)),
                    test_script TEXT NOT NULL, test_dist TEXT NOT NULL, test_appid TEXT NOT NULL,
                    prod_script TEXT NOT NULL DEFAULT '', prod_dist TEXT NOT NULL DEFAULT '',
                    prod_appid TEXT NOT NULL DEFAULT '',
                    robot INTEGER NOT NULL DEFAULT 30 CHECK(robot BETWEEN 1 AND 30),
                    node_fallback TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE wechat_runs (
                    run_id INTEGER PRIMARY KEY REFERENCES runs(id),
                    target TEXT NOT NULL CHECK(target IN ('test','prod')),
                    origin TEXT NOT NULL CHECK(origin IN ('auto','manual')),
                    appid TEXT NOT NULL,
                    ready_slot INTEGER NOT NULL DEFAULT 0 CHECK(ready_slot IN (0,1)),
                    manifest_sha256 TEXT NOT NULL DEFAULT '' CHECK(length(manifest_sha256) IN (0,64)),
                    qr_generated_at TEXT NOT NULL DEFAULT '', qr_refresh_requested_at TEXT NOT NULL DEFAULT '',
                    qr_count INTEGER NOT NULL DEFAULT 0 CHECK(qr_count>=0),
                    qr_refreshing INTEGER NOT NULL DEFAULT 0 CHECK(qr_refreshing IN (0,1)),
                    qr_error TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute(
                "CREATE UNIQUE INDEX wechat_ready_slot ON wechat_runs(appid) WHERE ready_slot=1"
            )
            conn.execute(
                "INSERT INTO wechat_configs(project_id,enabled,auto_preview,test_script,test_dist,"
                "test_appid,robot,updated_at) VALUES('P0001',1,0,'build:mp-weixin:test',"
                "'dist/build/mp-weixin',?,30,?)",
                (APPID, db.now()),
            )
            conn.execute(
                "INSERT INTO wechat_configs(project_id,enabled,auto_preview,test_script,test_dist,"
                "test_appid,robot,updated_at) VALUES('P0002',1,0,'build:mp-weixin:test',"
                "'dist/build/mp-weixin',?,7,?)",
                (OTHER_APPID, db.now()),
            )
            rid = conn.execute(
                "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch) "
                "VALUES('P0001',?,'wechat','ready',?,0,?)",
                (self.number, db.now(), BRANCH),
            ).lastrowid
            conn.execute(
                "INSERT INTO wechat_runs(run_id,target,origin,appid,ready_slot) "
                "VALUES(?,'test','manual',?,1)",
                (rid, APPID),
            )
        db.setup()
        with db.connect() as conn:
            self.assertIsNone(
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='index' AND name='wechat_ready_slot'"
                ).fetchone()
            )
            p1 = conn.execute(
                "SELECT robot, robots FROM wechat_configs WHERE project_id='P0001'"
            ).fetchone()
            p2 = conn.execute(
                "SELECT robot, robots FROM wechat_configs WHERE project_id='P0002'"
            ).fetchone()
            legacy_run = conn.execute(
                "SELECT ready_slot, robot, qr_refresh_member_id FROM wechat_runs WHERE run_id=?",
                (rid,),
            ).fetchone()
        self.assertEqual((p1["robot"], p1["robots"]), (30, "1-30"))
        self.assertEqual((p2["robot"], p2["robots"]), (7, "7"))
        self.assertEqual((legacy_run["ready_slot"], legacy_run["robot"]), (0, 0))
        self.assertIsNone(legacy_run["qr_refresh_member_id"])

    def test_failures_are_classified_clean_up_and_leave_the_issue_modified(self):
        self.enable()
        self.start()
        broken = self.queued()
        with self.step_override("断网编译", "process.exit(3)"):
            self.execute()
        run, extra = self.state(broken)
        self.assertEqual(
            (run["result"], run["error"]), ("failed", "断网编译失败（exit 3）")
        )
        self.assertEqual(
            (self.detail()["bug"]["status"], extra["ready_slot"]), ("modified", 0)
        )
        self.assertFalse(wechat.run_dir(PID, broken).exists())
        self.assertIn("生成失败：断网编译失败（exit 3）", self.events()[-1])

        # 安装阶段改写入口脚本：编译前复核发现并停止。
        rewriting = FAKE_NPM_CI + '\nfs.appendFileSync("package.json", " ");\n'
        self.start()
        tampered = self.queued()
        self.execute(rewriting)
        self.assertEqual(
            self.state(tampered)[0]["error"],
            "安装阶段改写了 package.json、锁文件或构建配置，已停止",
        )
        self.assertFalse(wechat.run_dir(PID, tampered).exists())

        # 产物的 AppID 与登记不一致。
        self.configure(appid=OTHER_APPID)
        self.start()
        mismatched = self.queued()
        self.execute()
        self.assertEqual(
            self.state(mismatched)[0]["error"],
            "产物 project.config.json 的 AppID 与登记不一致",
        )

        # 修复提交改动了构建控制面。
        self.repair("touching dependencies", extra={"package.json": '{"name":"mini"}'})
        self.start()
        controlled = self.queued()
        self.execute()
        self.assertEqual(
            self.state(controlled)[0]["error"],
            "修复提交改动了依赖或构建控制面文件：package.json",
        )
        self.assertEqual(self.detail()["bug"]["status"], "modified")
        for run_id in (tampered, mismatched, controlled):
            self.assertEqual(self.row(run_id)["result"], "failed")
            self.assertFalse(wechat.run_dir(PID, run_id).exists())
            self.assertFalse(wechat.log_path(run_id).read_text().count("PRIVATE KEY"))

    def test_a_step_past_its_time_limit_fails_the_run_and_leaves_nothing_running(self):
        self.enable()
        self.start()
        run_id = self.queued()
        marker = f"bugpilot-timeout-{run_id}"
        with (
            patch.object(wechat, "BUILD_SECONDS", 2),
            self.step_override(
                "断网编译", f'setTimeout(() => {{}}, 60000, "{marker}")'
            ),
        ):
            self.execute()
        run, extra = self.state(run_id)
        self.assertEqual(run["result"], "failed")
        self.assertIn("超时", run["error"])
        self.assertFalse(wechat.run_dir(PID, run_id).exists())
        listing = subprocess.run(
            ["/bin/ps", "-axo", "command="], capture_output=True, text=True
        ).stdout
        self.assertNotIn(marker, listing)

    def test_a_background_process_the_build_leaves_in_its_session_is_ended(self):
        self.enable()
        build = (
            'import { spawn } from "node:child_process";\n'
            'const child = spawn("/bin/sleep", ["120"], { stdio: "ignore" });\n'
            "child.unref();\n"
            + BUILD.replace("__VALUE__", "1").replace(
                "__APPIDS__", json.dumps({"test": APPID, "prod": APPID})
            )
            + '\nfs.writeFileSync(out + "/sleeper.json", String(child.pid));\n'
        )
        self.repair("with a sleeper", extra={"scripts/build.mjs": build})
        run_id = self.ready()
        pid = int((wechat.run_dir(PID, run_id) / "dist/sleeper.json").read_text())
        self.assertFalse(shared.pid_exists(pid))

    def test_stop_during_a_build_ends_the_step_and_cleans_up(self):
        self.enable()
        self.start()
        run_id = self.queued()
        results = []

        def executor():
            with (
                patch.object(wechat.signal, "signal"),
                self.step_override("依赖安装", "setTimeout(() => {}, 60000)"),
            ):
                results.append(wechat.run())

        thread = threading.Thread(target=executor)
        thread.start()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not wechat._lock_state().get("child"):
            time.sleep(0.1)
        child = wechat._lock_state()["child"]
        self.assertTrue(shared.pid_exists(child))
        # The API wrote the target state; a live executor holding the run ends it itself.
        with (
            patch.object(wechat, "executor_running", return_value=True),
            patch.object(wechat, "_notify"),
        ):
            stopped = self.client.post(
                self.transition,
                json={"action": "stop_preview", "expected_run_id": run_id},
            )
        self.assertEqual(stopped.status_code, 200, stopped.text)
        thread.join(timeout=30)
        self.assertFalse(thread.is_alive())
        self.assertEqual(results, [0])
        self.assertEqual(self.row(run_id)["result"], "stopped")
        self.assertFalse(wechat.run_dir(PID, run_id).exists())
        self.assertFalse(shared.pid_exists(child))

    def test_a_run_whose_authorization_was_revoked_is_stopped_when_claimed(self):
        self.enable()
        self.start()
        run_id = self.queued()
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE wechat_configs SET enabled=0 WHERE project_id=?", (PID,)
            )
        self.execute()
        run, extra = self.state(run_id)
        self.assertEqual((run["result"], extra["ready_slot"]), ("stopped", 0))
        self.assertIn("项目已停用微信预览", run["error"])
        self.assertFalse(wechat.run_dir(PID, run_id).exists())

    def test_real_coding_passes_the_key_through_stdin_only(self):
        self.cli("wechat", "placeholder", "off")
        self.assertFalse(wechat.placeholder())
        # 真实出码要求工具已就绪，替身装进受管工具目录。
        refused = self.client.patch(
            "/api/projects/P0001", json={"wechat_enabled": True}
        )
        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertIn("真实出码工具未就绪", refused.text)
        self.fake_tool({"image": base64.b64encode(self.image("JPEG")).decode()})
        self.enable()
        self.start()
        run_id = self.queued()
        run_dir = wechat.run_dir(PID, run_id)
        self.paths["keyFile"] = str(wechat.key_path(PID, APPID))
        self.paths["projectPath"] = str(run_dir / "dist")
        self.fake_tool({"image": base64.b64encode(self.image("JPEG")).decode()})
        self.execute()
        run, extra = self.state(run_id)
        self.assertEqual(run["result"], "ready", self.log(run_id))
        record = self.record(run_id)
        tmp = (run_dir / "tmp").resolve()
        secret = self.key.read_text().split("\n")[1].encode()
        # 私钥只经 stdin 进入子进程内存：不在 argv、环境、日志、产物或二维码目录里。
        self.assertTrue(record["keyIsPem"])
        self.assertEqual(record["keyLength"], len(self.key.read_text()))
        self.assertFalse(record["keyInArgvOrEnv"])
        # 日志里的用户目录路径已脱敏为 ~；argv 只有出码脚本自身，没有私钥。
        self.assertEqual(len(record["argv"]), 1)
        self.assertTrue(record["argv"][0].endswith("/ci_preview.cjs"))
        self.assertTrue(record["node"].endswith("/bin/node"))
        self.assertEqual(
            (record["appid"], record["robot"], record["qrcodeFormat"]),
            (APPID, 30, "image"),
        )
        self.assertEqual(record["projectPath"], self.paths["projectPath"])
        self.assertEqual(
            record["desc"],
            f"BugPilot {PID}#{self.number} run {run_id} test {self.fix[:8]} r30",
        )
        self.assertEqual(record["setting"], {"useProjectConfig": True})
        self.assertTrue(record["bigPackageSizeSupport"])
        self.assertEqual(Path(record["qrcodeOutputDest"]).parent, tmp)
        env = record["env"]
        self.assertEqual(
            (env["NO_PROXY"], env["no_proxy"], env["proxy"], env["nodeOptions"]),
            ("*", "*", "", ""),
        )
        self.assertEqual(
            (
                Path(env["HOME"]).resolve(),
                Path(env["TMPDIR"]).resolve(),
                Path(record["cwd"]),
            ),
            (tmp, tmp, tmp),
        )
        self.assertEqual(Path(env["userconfig"]).name, ".npmrc")
        self.assertEqual(Path(env["globalconfig"]).name, "npmrc-global")
        self.assertEqual(Path(env["userconfig"]).parent.resolve(), tmp)
        # 出码子进程读不到托管私钥、用户目录、数据根、其他预览与缓存，也写不进产物目录和共享临时目录。
        self.assert_probes(record["probes"])
        with Image.open(wechat.qr_path(PID, run_id)) as code:
            self.assertEqual((code.format, code.size), ("PNG", (64, 64)))
        for path in run_dir.rglob("*"):
            if path.is_file():
                self.assertNotIn(secret, path.read_bytes())
        for line in self.key.read_text().strip().splitlines()[1:-1]:
            self.assertNotIn(line, self.log(run_id))
        self.assertNotIn("PRIVATE KEY", self.log(run_id))
        self.assertFalse((run_dir / "tmp").exists())
        self.assertIn("出码（miniprogram-ci）", self.log(run_id))
        self.assertNotIn("占位", self.detail()["runs"][0]["summary"])

        # 显式映射模式：project.config.json 的键名换算成 ci.preview 的键名。
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE wechat_runs SET qr_generated_at=? WHERE run_id=?",
                ("2026-01-01T00:00:00+00:00", run_id),
            )
        self.fake_tool({"image": base64.b64encode(self.image("PNG")).decode()})
        with patch.object(wechat, "COMPILE_SETTINGS", "explicit"):
            requested = self.client.post(
                self.transition,
                json={"action": "refresh_qr", "expected_run_id": run_id},
            )
            self.assertEqual(requested.status_code, 200, requested.text)
            self.execute()
        self.assertEqual(
            self.record(run_id)["setting"],
            {
                "es6": True,
                "es7": True,
                "minify": True,
                "autoPrefixWXSS": False,
                "minifyWXML": True,
                "minifyWXSS": True,
            },
        )
        self.assertEqual(self.state(run_id)[1]["qr_count"], 2)

    def test_first_code_stops_if_the_sanitized_artifact_has_changed(self):
        sanitize = wechat._sanitize

        def tamper(origin, dist, appid):
            digest = sanitize(origin, dist, appid)
            (dist / "app.js").write_text("changed after sanitizing")
            return digest

        self.enable()
        self.start()
        run_id = self.queued()
        with (
            patch.object(wechat, "_sanitize", side_effect=tamper),
            patch.object(Executor, "_code", return_value=self.image("PNG")) as code,
        ):
            self.execute()
        code.assert_not_called()
        run, extra = self.state(run_id)
        self.assertEqual(
            (run["result"], run["error"]), ("failed", "产物缺失或摘要不符")
        )
        self.assertEqual(extra["ready_slot"], 0)
        self.assertEqual(self.detail()["bug"]["status"], "modified")
        self.assertFalse(wechat.run_dir(PID, run_id).exists())

    def test_coding_rejects_unsafe_outputs_before_reading_them(self):
        run = wechat.run_dir(PID, 42)
        shared.private_dir(run)
        shared.json_write(run / shared.MARKER, {"pid": PID, "run_id": 42})
        outside = self.root / "outside-code-output"
        for output in ("qr", "status"):
            contents = (
                self.image("PNG") if output == "qr" else b'{"kind":"ip_whitelist"}'
            )
            outside.write_bytes(contents)
            for kind in ("oversized", "symlink", "hardlink", "fifo", "valid"):
                with self.subTest(output=output, kind=kind):

                    def command(_row, dest, status):
                        nonlocal path
                        path = dest if output == "qr" else status
                        return ["/usr/bin/false"], [], [], "none", None, "real"

                    def step(*args, **kwargs):
                        if kind == "oversized":
                            with path.open("wb") as stream:
                                stream.truncate(3 * 1024 * 1024)
                        elif kind == "symlink":
                            path.symlink_to(outside)
                        elif kind == "hardlink":
                            os.link(outside, path)
                        elif kind == "fifo":
                            os.mkfifo(path)
                        else:
                            path.write_bytes(contents)
                        return (0 if output == "qr" else 1), 1

                    path = None
                    reason = (
                        "二维码输出缺失或超过大小上限"
                        if output == "qr"
                        else "微信侧 IP 白名单拦截"
                        if kind == "valid"
                        else "微信出码失败"
                    )
                    executor = Executor()
                    with (
                        patch.object(executor, "_code_command", side_effect=command),
                        patch.object(shared, "run_logged", side_effect=step),
                        patch.object(wechat, "_lock_update"),
                        patch.object(
                            Path,
                            "read_bytes",
                            side_effect=AssertionError("输出必须在读取前检查"),
                        ),
                    ):
                        if output == "qr" and kind == "valid":
                            self.assertTrue(
                                executor._code(
                                    {"id": 42}, run, io.BytesIO(), 1
                                ).startswith(b"\x89PNG")
                            )
                        else:
                            with self.assertRaisesRegex(PreviewError, reason):
                                executor._code({"id": 42}, run, io.BytesIO(), 1)
            self.assertEqual(outside.read_bytes(), contents)

    def test_real_coding_failures_are_classified_and_never_become_placeholders(self):
        self.cli("wechat", "placeholder", "off")
        self.paths["keyFile"] = str(wechat.key_path(PID, APPID))
        good = {"image": base64.b64encode(self.image("JPEG")).decode()}
        self.fake_tool(good)
        self.enable()
        for behavior, reason in (
            ({"fail": "ip not in whitelist: 203.0.113.9"}, "微信侧 IP 白名单拦截"),
            ({"fail": "invalid private key"}, "私钥无效或与 AppID 不匹配"),
            ({"fail": "package size exceeds the limit"}, "包体超过微信限制"),
            ({"fail": "upload to COS failed"}, "COS/网络失败"),
            ({"fail": "ETIMEDOUT"}, "COS/网络失败"),
            ({"fail": "something odd happened"}, "微信出码失败"),
            ({"none": True}, "二维码输出缺失或超过大小上限"),
            (
                {"image": base64.b64encode(b"not an image").decode()},
                "二维码不是有效的 PNG 或 JPEG 图片",
            ),
        ):
            with self.subTest(behavior=behavior):
                self.fake_tool(behavior)
                self.start()
                run_id = self.queued()
                self.execute()
                run, extra = self.state(run_id)
                self.assertEqual(
                    (run["result"], run["error"]), ("failed", reason), self.log(run_id)
                )
                self.assertEqual(self.detail()["bug"]["status"], "modified")
                self.assertFalse(wechat.run_dir(PID, run_id).exists())
                self.assertNotIn("203.0.113.9", self.log(run_id))
                self.assertIn(f"生成失败：{reason}", self.events()[-1])
        # 刷码失败：保留旧码与就绪状态，只写脱敏原因。
        self.fake_tool(good)
        run_id = self.ready()
        old = wechat.qr_path(PID, run_id).read_bytes()
        self.fake_tool({"fail": "ip not in whitelist"})
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE wechat_runs SET qr_generated_at=? WHERE run_id=?",
                ("2026-01-01T00:00:00+00:00", run_id),
            )
        requested = self.client.post(
            self.transition, json={"action": "refresh_qr", "expected_run_id": run_id}
        )
        self.assertEqual(requested.status_code, 200, requested.text)
        self.execute()
        run, extra = self.state(run_id)
        self.assertEqual(
            (run["result"], extra["qr_count"], extra["qr_refreshing"]),
            ("ready", 1, 0),
        )
        self.assertEqual(extra["qr_error"], "微信侧 IP 白名单拦截")
        self.assertEqual(wechat.qr_path(PID, run_id).read_bytes(), old)
        self.assertIn("微信侧 IP 白名单拦截", self.events()[-1])
        self.assertFalse(wechat.placeholder())

    def test_tick_wakes_only_for_work_and_recovers_what_a_crash_left(self):
        self.wake.reset_mock()
        self.assertFalse(wechat.tick())
        self.wake.assert_not_called()
        self.enable()
        self.start()
        run_id = self.queued()
        self.wake.reset_mock()
        self.assertTrue(wechat.tick())
        self.wake.assert_called_once()
        # 排队中的运行不是崩溃证据。
        self.assertEqual(self.row(run_id)["result"], "queued")

        # 执行器崩溃：building 状态、指向该运行的锁记录和残留目录。
        run_dir = wechat.run_dir(PID, run_id)
        run_dir.mkdir(parents=True)
        (run_dir / shared.MARKER).touch()
        with db.connect(write=True) as conn:
            conn.execute("UPDATE runs SET result='building' WHERE id=?", (run_id,))
        shared.json_write(
            wechat._root() / "lock",
            {"pid": 999999, "start": "gone", "run": run_id, "child": 0},
        )
        self.wake.reset_mock()
        self.assertTrue(wechat.tick())
        run, extra = self.state(run_id)
        self.assertEqual(
            (run["result"], run["error"]),
            ("failed", "执行器中断，本轮未完成；请新建运行重试"),
        )
        self.assertFalse(run_dir.exists())
        self.assertIn("执行器中断", self.events()[-1])
        self.wake.assert_called_once()

        # 等待处理的刷码请求不是悬挂请求；只有锁记录指向它时才复位。
        ready_id = self.ready()
        # 微信运行全程不占 Web 预览单槽。
        self.assertFalse((shared.previews_root() / "active").exists())
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE wechat_runs SET qr_refreshing=1, qr_refresh_requested_at=? "
                "WHERE run_id=?",
                (db.now(), ready_id),
            )
        gone = {"pid": 999999, "start": "gone", "run": 0, "child": 0}
        with db.connect(write=True) as conn:
            wechat.recover(conn, gone)
        self.assertEqual(self.state(ready_id)[1]["qr_refreshing"], 1)
        with db.connect(write=True) as conn:
            wechat.recover(conn, {**gone, "run": ready_id})
        run, extra = self.state(ready_id)
        self.assertEqual(
            (run["result"], extra["qr_refreshing"], extra["qr_error"]),
            ("ready", 0, "重新出码中断，可稍后重试"),
        )
        # 执行器持锁时每分钟唤醒不拉起进程；锁空闲且有刷码请求时才拉起。
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE wechat_runs SET qr_refreshing=1 WHERE run_id=?", (ready_id,)
            )
        with wechat._lock() as held:
            self.assertTrue(held)
            self.wake.reset_mock()
            self.assertFalse(wechat.tick())
            self.wake.assert_not_called()
        shared.json_write(wechat._root() / "lock", gone)
        self.assertTrue(wechat.tick())
        self.wake.assert_called_once()
        self.assertEqual(self.state(ready_id)[1]["qr_refreshing"], 1)

        # janitor：清掉失败运行的残留目录与就绪运行的临时目录，不碰没有受管标记的目录。
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE wechat_runs SET qr_refreshing=0 WHERE run_id=?", (ready_id,)
            )
        ready_dir = wechat.run_dir(PID, ready_id)
        for name in ("source", "home"):
            (ready_dir / name).mkdir()
        stale = wechat.run_dir(PID, run_id)
        stale.mkdir(parents=True)
        (stale / shared.MARKER).touch()
        stranger = wechat.run_dir(PID, 424242)
        stranger.mkdir(parents=True)
        wechat.janitor({})
        self.assertEqual(
            sorted(path.name for path in ready_dir.iterdir()),
            [".bugpilot-preview", "dist", "dist.sha256.json", "qr.png"],
        )
        self.assertFalse(stale.exists())
        self.assertTrue(stranger.exists())
        self.assertIn(
            "缺少受管标记", (db.home() / "logs/wechat/janitor.log").read_text()
        )


class ProjectRunTest(WechatCase):
    """不依赖 Bug 的项目级微信测试出码；真实共享 Git 接口与临时仓库衔接。"""

    def setUp(self):
        super().setUp()
        self.enable()

    @contextlib.contextmanager
    def shared_project(self, matches=None):
        """默认走真实共享接口；仅主分支漂移分支替换只读复核结果。"""
        if matches is None:
            yield None, None
            return
        with patch.object(
            shared, "project_source_matches", side_effect=matches
        ) as current:
            yield None, current

    def queue_project(
        self,
        *,
        result="queued",
        target="test",
        origin="manual",
        branch="main",
        fix=None,
    ):
        """直接写入项目预览运行，独立验证执行器对不同来源的检查。"""
        fix = fix or git(self.repo, "rev-parse", f"refs/heads/{branch}^{{commit}}")
        now = db.now()
        with db.connect(write=True) as conn:
            run_id = conn.execute(
                "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,"
                "summary,tests,branch,commits) VALUES(?,NULL,'wechat',?,?,?,?,'[]',?,?)",
                (
                    PID,
                    result,
                    now,
                    int(time.time()),
                    f"{wechat.TARGET_LABEL[target]} · 提交 {fix[:8]}",
                    branch,
                    json.dumps([f"{self.repo.name}: {fix}"]),
                ),
            ).lastrowid
            conn.execute(
                "INSERT INTO wechat_runs(run_id,target,origin,appid) VALUES(?,?,?,?)",
                (run_id, target, origin, APPID),
            )
        return run_id

    @contextlib.contextmanager
    def no_issue_effects(self):
        """项目级全链路不得写问题状态、事件、通知，也不得调用 settle。"""
        with db.connect() as conn:
            before = conn.execute(
                "SELECT status,test_version FROM bugs WHERE project_id=? AND number=?",
                (PID, self.number),
            ).fetchone()
            counts = tuple(
                conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                for table in ("events", "notifications", "mail_notifications")
            )
        with (
            patch.object(db, "event") as events,
            patch.object(wechat.notify, "enqueue") as notices,
            patch.object(preview, "settle") as settle,
        ):
            yield events, notices, settle
        events.assert_not_called()
        notices.assert_not_called()
        settle.assert_not_called()
        with db.connect() as conn:
            after = conn.execute(
                "SELECT status,test_version FROM bugs WHERE project_id=? AND number=?",
                (PID, self.number),
            ).fetchone()
            later = tuple(
                conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                for table in ("events", "notifications", "mail_notifications")
            )
        self.assertEqual(tuple(after), tuple(before))
        self.assertEqual(later, counts)

    def test_subproject_install_and_build_use_only_the_checked_npm_root(self):
        child = self.repo / "client"
        child.mkdir()
        for name in ("package.json", "package-lock.json"):
            shutil.copyfile(self.repo / name, child / name)
        (self.repo / "package.json").write_text('{"workspaces":["client"]}')
        git(self.repo, "add", "package.json", "client")
        git(self.repo, "commit", "-qm", "independently locked child")
        self.configure("--dir", "client")
        self.enable()
        run_id = self.queue_project()
        calls = []

        def step(executor, name, argv, cwd, env, profile, log, timeout):
            calls.append((argv, cwd))
            if name != "依赖安装":
                raise PreviewError("止于编译，不出码")

        with patch.object(Executor, "_step", step):
            self.assertEqual(wechat.run(), 0)
        self.assertEqual(len(calls), 2, self.log(run_id))
        for (argv, cwd), command in zip(calls, ("ci", "run"), strict=True):
            self.assertEqual(cwd.name, "client")
            self.assertEqual(argv[2:5], ["--prefix", str(cwd), command])

    def test_member_refreshes_shared_test_qr_without_creating_a_build_or_issue_event(
        self,
    ):
        run_id = self.queue_project()
        url = f"/api/projects/{PID}/preview"
        with self.no_issue_effects():
            self.execute()
            self.backdate(run_id)
            response = self.member.post(
                url,
                json=dict(
                    action="refresh_qr", platform="wechat", expected_run_id=run_id
                ),
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertTrue(response.json()["platforms"][0]["wechat"]["qr_refreshing"])
            self.execute()
        entry = self.member.get(url + "?include_progress=true").json()["platforms"][0]
        self.assertEqual((entry["run_id"], entry["status"]), (run_id, "ready"))
        self.assertEqual(entry["wechat"]["qr_count"], 2)
        self.assertFalse(entry["wechat"]["qr_refreshing"])
        self.assertEqual(self.member.get(entry["wechat"]["qr_url"]).status_code, 200)
        summary = self.member.get(f"/api/projects/{PID}/runs/{run_id}/log").json()[
            "text"
        ]
        self.assertIn("刷新预览码", summary)
        self.assertNotIn("robot", summary)
        self.assertNotIn(str(self.root), summary)

    def test_project_refresh_revocation_cancels_only_the_requester(self):
        run_id = self.queue_project()
        self.execute()
        self.backdate(run_id)
        url = f"/api/projects/{PID}/preview"
        body = dict(action="refresh_qr", platform="wechat", expected_run_id=run_id)
        uid = self.member.get("/api/me").json()["id"]
        self.assertEqual(self.member.post(url, json=body).status_code, 200)
        with db.connect(write=True) as conn:
            projects.set_grants(conn, uid, {PID}, set())
            projects.set_grants(conn, uid, set(), {PID})
        self.assertEqual(self.member.post(url, json=body).status_code, 401)
        self.assertFalse(self.state(run_id)[1]["qr_refreshing"])
        with patch.object(Executor, "_code") as code:
            self.execute()
        code.assert_not_called()
        self.assertEqual(self.state(run_id)[1]["qr_count"], 1)
        self.backdate(run_id)
        self.assertEqual(self.client.post(url, json=body).status_code, 200)
        self.assertEqual(
            self.client.delete(f"/api/team/members/{uid}").status_code, 200
        )
        self.execute()
        self.assertEqual(self.state(run_id)[1]["qr_count"], 2)

    def test_project_refresh_rechecks_membership_just_before_sending(self):
        run_id = self.queue_project()
        self.execute()
        self.backdate(run_id)
        uid = self.member.get("/api/me").json()["id"]
        url = f"/api/projects/{PID}"
        body = dict(action="refresh_qr", platform="wechat", expected_run_id=run_id)
        self.assertEqual(self.member.post(url + "/preview", json=body).status_code, 200)
        prepare = Executor._code_command

        def revoke(executor, *args):
            command = prepare(executor, *args)
            self.assertEqual(
                self.client.delete(f"{url}/members/{uid}").status_code, 200
            )
            return command

        with (
            patch.object(Executor, "_code_command", revoke),
            patch.object(shared, "run_logged", return_value=(1, 0)) as send,
        ):
            self.execute()
        send.assert_not_called()
        self.assertEqual(self.state(run_id)[1]["qr_count"], 1)

    def test_revoked_refresh_cannot_replace_or_cancel_a_new_request(self):
        run_id = self.queue_project()
        self.execute()
        self.backdate(run_id)
        old = wechat.read_qr(PID, run_id)
        uid = self.member.get("/api/me").json()["id"]
        url = f"/api/projects/{PID}/preview"
        body = dict(action="refresh_qr", platform="wechat", expected_run_id=run_id)
        self.assertEqual(self.member.post(url, json=body).status_code, 200)
        interrupted = {}

        def replace(*args):
            wechat._lock_update(run_id, 12345)
            interrupted.update(wechat._lock_state(), pid=999999)
            self.assertEqual(
                self.client.delete(f"/api/team/members/{uid}").status_code, 200
            )
            self.backdate(run_id)
            self.assertEqual(self.client.post(url, json=body).status_code, 200)
            return self.image("PNG", width=32)

        with wechat._lock(), patch.object(Executor, "_code", side_effect=replace):
            Executor().refresh(run_id)
        extra = self.state(run_id)[1]
        self.assertEqual(
            (extra["qr_refreshing"], extra["qr_error"], extra["qr_count"]), (1, "", 1)
        )
        # 崩溃恢复看到旧请求的锁记录时，也不能清掉同一运行的新请求。
        self.assertEqual(interrupted["run"], run_id)
        with db.connect(write=True) as conn:
            wechat.recover(conn, interrupted)
        self.assertTrue(self.state(run_id)[1]["qr_refreshing"])
        self.assertEqual(wechat.read_qr(PID, run_id), old)
        self.execute()
        self.assertEqual(self.state(run_id)[1]["qr_count"], 2)

    def test_project_refresh_revoked_before_child_receives_input(self):
        run_id = self.queue_project()
        self.execute()
        self.backdate(run_id)
        uid = self.member.get("/api/me").json()["id"]
        url = f"/api/projects/{PID}"
        body = dict(action="refresh_qr", platform="wechat", expected_run_id=run_id)
        self.assertEqual(self.member.post(url + "/preview", json=body).status_code, 200)

        def launch(*args, on_start, **kwargs):
            self.assertEqual(
                self.client.delete(f"{url}/members/{uid}").status_code, 200
            )
            on_start(12345)
            self.fail("撤权后不能继续向出码子进程交付参数")

        with patch.object(shared, "run_logged", side_effect=launch) as send:
            self.execute()
        send.assert_called_once()
        self.assertEqual(self.state(run_id)[1]["qr_count"], 1)

    def test_project_test_run_ready_view_refresh_failure_and_stop(self):
        run_id = self.queue_project()
        queued = self.row(run_id)
        fix = queued["fix"]
        self.assertIsNone(queued["number"])
        self.assertEqual(
            (queued["stage"], queued["branch"], queued["target"], queued["origin"]),
            ("wechat", "main", "test", "manual"),
        )
        self.assertEqual(json.loads(queued["commits"]), [f"{self.repo.name}: {fix}"])
        self.assertNotEqual(fix, self.fix, "项目运行不得借用问题的修复提交")

        with self.shared_project(), self.no_issue_effects():
            self.execute()
        self.assertEqual(self.row(run_id)["result"], "ready", self.log(run_id))
        self.assertTrue(wechat.qr_path(PID, run_id).is_file())
        with db.connect() as conn:
            admin = wechat.view(conn, PID, None, admin=True)
            member = wechat.view(conn, PID, None, admin=False)
        self.assertEqual(admin.qr_url, f"/api/projects/{PID}/preview/{run_id}/qr")
        self.assertTrue(admin.can_refresh)
        self.assertFalse(member.can_refresh)

        # 真实出码描述也不能出现 #None；此处只生成 payload，不启动外发子进程。
        with (
            patch.object(wechat, "placeholder", return_value=False),
            patch.object(
                wechat, "tool_status", return_value=wechat.Tool(True, node=self.node)
            ),
            patch.object(wechat, "_read_key", return_value="private"),
        ):
            command = Executor()._code_command(
                self.row(run_id),
                wechat.run_dir(PID, run_id) / "tmp/code.bin",
                wechat.run_dir(PID, run_id) / "tmp/status.json",
            )
        payload = json.loads(command[4])
        self.assertEqual(
            payload["desc"],
            f"BugPilot {PID} project run {run_id} test {fix[:8]} r30",
        )
        self.assertNotIn("#None", payload["desc"])

        # 项目级保留全部冷却与管理员授权，且不要求 Bug 处于待复测。
        with db.connect(write=True) as conn:
            self.assertIn(
                "不足 60 秒",
                wechat.request_refresh(conn, PID, None, run_id, admin=True),
            )
            self.assertEqual(
                wechat.request_refresh(conn, PID, None, run_id, admin=False),
                "仅管理员可刷新项目预览",
            )
        self.backdate(run_id)
        with db.connect(write=True) as conn:
            self.assertEqual(
                wechat.request_refresh(conn, PID, None, run_id, admin=True), ""
            )
        with self.shared_project(), self.no_issue_effects():
            self.execute()
        self.assertEqual(
            (self.row(run_id)["result"], self.state(run_id)[1]["qr_count"]),
            ("ready", 2),
        )

        # 刷码外发前主分支无法复核：不得调用出码，旧码与就绪状态保留。
        self.backdate(run_id)
        with db.connect(write=True) as conn:
            self.assertEqual(
                wechat.request_refresh(conn, PID, None, run_id, admin=True), ""
            )
        old = wechat.qr_path(PID, run_id).read_bytes()
        with (
            self.shared_project(matches=lambda conn, row: False),
            patch.object(Executor, "_code") as code,
            self.no_issue_effects(),
        ):
            self.execute()
        code.assert_not_called()
        run, extra = self.state(run_id)
        self.assertEqual((run["result"], extra["qr_count"]), ("ready", 2))
        self.assertIn("项目主分支或头提交已变化", extra["qr_error"])
        self.assertEqual(wechat.qr_path(PID, run_id).read_bytes(), old)

        # 安装/CLI 共用的停止路径遇到 number=NULL 不得 int(None) 或 settle。
        with self.no_issue_effects():
            self.assertEqual(wechat.stop_active(PID, "测试停止"), [run_id])
        self.assertEqual(self.row(run_id)["result"], "stopped")
        self.assertFalse(wechat.run_dir(PID, run_id).exists())

    def test_project_failure_claim_recovery_disable_bind_and_cli_remove(self):
        failed = self.queue_project()
        with (
            patch.object(Executor, "_pipeline", side_effect=PreviewError("测试失败")),
            self.no_issue_effects(),
        ):
            self.execute()
        self.assertEqual(
            (self.row(failed)["result"], self.row(failed)["error"]),
            ("failed", "测试失败"),
        )
        self.assertFalse(wechat.run_dir(PID, failed).exists())

        cancelled = self.queue_project()
        with self.no_issue_effects():
            with db.connect(write=True) as conn:
                wechat.set_enabled(conn, PID, False, "管理员")
        self.assertEqual(self.row(cancelled)["result"], "stopped")
        self.assertIn("项目已停用微信预览", self.row(cancelled)["error"])

        # 绕过 API 直接撤销授权，领取时必须再次停止，不能进入隔离构建。
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE wechat_configs SET enabled=1 WHERE project_id=?", (PID,)
            )
        unclaimed = self.queue_project()
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE wechat_configs SET enabled=0 WHERE project_id=?", (PID,)
            )
        with self.no_issue_effects():
            self.execute()
        self.assertEqual(self.row(unclaimed)["result"], "stopped")
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE wechat_configs SET enabled=1 WHERE project_id=?", (PID,)
            )

        building = self.queue_project(result="building")
        with self.no_issue_effects():
            with db.connect(write=True) as conn:
                wechat.recover(conn, {})
        self.assertEqual(self.row(building)["result"], "failed")

        ready = self.queue_project(result="ready")
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE wechat_runs SET qr_refreshing=1 WHERE run_id=?", (ready,)
            )
        with self.no_issue_effects():
            with db.connect(write=True) as conn:
                wechat.recover(conn, {"pid": 999999, "run": ready})
        self.assertEqual(
            (
                self.row(ready)["result"],
                self.state(ready)[1]["qr_refreshing"],
                self.state(ready)[1]["qr_error"],
            ),
            ("ready", 0, "重新出码中断，可稍后重试"),
        )

        # 就绪绑定的最后一次主分支复核失败时，状态不能被推进。
        with db.connect(write=True) as conn:
            conn.execute("UPDATE runs SET result='uploading' WHERE id=?", (ready,))
            row = wechat._run_row(conn, ready)
            with self.shared_project(matches=lambda conn, row: False):
                self.assertEqual(wechat._bind(conn, row, "0" * 64), (False, False))
            self.assertEqual(
                conn.execute("SELECT result FROM runs WHERE id=?", (ready,)).fetchone()[
                    0
                ],
                "uploading",
            )
            conn.execute("UPDATE runs SET result='ready' WHERE id=?", (ready,))

        # CLI 删除登记沿用同一停止路径，项目级运行同样不写问题时间线。
        with self.no_issue_effects():
            wechat.remove(PID)
        self.assertEqual(self.row(ready)["result"], "stopped")
        with db.connect() as conn:
            self.assertIsNone(wechat.config(conn, PID))

    def test_project_repo_accepts_root_merge_and_build_stage_with_strict_protocol(self):
        root = git(self.repo, "rev-parse", "main")
        self.assertEqual(
            len(git(self.repo, "rev-list", "--parents", "-n", "1", root).split()), 1
        )
        row = {
            "project_id": PID,
            "number": None,
            "stage": "wechat",
            "target": "test",
            "origin": "manual",
            "branch": "main",
            "fix": root,
        }
        git_home = self.root / "project-git-home"
        git_home.mkdir()
        with self.shared_project():
            repo = wechat._repo(row, git_home)
        self.assertEqual((repo.branch, repo.base), ("main", root))

        # 同一共享入口也接受 Android/iOS 的 stage=build 项目运行。
        build_row = {**row, "stage": "build"}
        build_row.pop("target")
        with self.shared_project():
            self.assertEqual(wechat._repo(build_row, git_home).base, root)

        # 普通问题仍走原修复分支与父提交控制面校验，不调用项目接口。
        issue_row = {
            **row,
            "number": self.number,
            "branch": BRANCH,
            "fix": self.fix,
        }
        with patch.object(
            shared,
            "project_repo",
            side_effect=AssertionError("问题运行不得调用项目仓库接口"),
            create=True,
        ):
            self.assertEqual(wechat._repo(issue_row, git_home).work_branch, BRANCH)

        for changes, message in (
            ({"origin": "auto"}, "只能由管理员手动发起"),
            ({"target": "prod"}, "仅支持测试构建"),
            ({"branch": "develop"}, "项目主分支或头提交已变化"),
            ({"fix": "0" * 40}, "项目主分支或头提交已变化"),
        ):
            with self.subTest(changes=changes), self.shared_project():
                with self.assertRaisesRegex(PreviewError, message):
                    wechat._repo({**row, **changes}, git_home)
        # 从数据库读取登记结构，构造多仓来源时不得调用共享 Git 接口。
        with db.connect() as conn:
            item = wechat._repos(conn, PID)[0]
        with (
            self.shared_project(),
            patch.object(
                shared, "project_repo", wraps=shared.project_repo
            ) as project_repo,
            patch.object(wechat, "_repos", return_value=[item, item]),
        ):
            with self.assertRaisesRegex(PreviewError, "单仓库"):
                wechat._repo(row, git_home)
            project_repo.assert_not_called()

        # 主分支合并提交有两个父提交，同样只核对登记分支与固定 OID。
        git(self.repo, "checkout", "-q", "-b", "project-topic")
        (self.repo / "topic.txt").write_text("topic\n")
        git(self.repo, "add", "topic.txt")
        git(self.repo, "commit", "-qm", "Topic")
        git(self.repo, "checkout", "-q", "main")
        (self.repo / "main.txt").write_text("main\n")
        git(self.repo, "add", "main.txt")
        git(self.repo, "commit", "-qm", "Main")
        git(self.repo, "merge", "--no-ff", "project-topic", "-m", "Merge")
        merged = git(self.repo, "rev-parse", "main")
        self.assertEqual(
            len(git(self.repo, "rev-list", "--parents", "-n", "1", merged).split()),
            3,
        )
        with self.shared_project():
            self.assertEqual(
                wechat._repo({**row, "fix": merged}, git_home).base, merged
            )

    def test_project_source_drift_stops_before_first_coding(self):
        run_id = self.queue_project()
        with (
            self.shared_project(matches=lambda conn, row: False),
            patch.object(Executor, "_code") as code,
            self.no_issue_effects(),
        ):
            self.execute()
        code.assert_not_called()
        self.assertEqual(self.row(run_id)["result"], "stopped")
        self.assertIn("项目主分支或头提交已变化", self.row(run_id)["error"])
        self.assertFalse(wechat.run_dir(PID, run_id).exists())


class ConfigTest(WechatCase):
    """配置与授权：CLI 登记、私钥托管、输入校验、活动运行限制、占位与真实就绪分开报告。"""

    SET = (
        "wechat",
        "set",
        "--project",
        PID,
        "--test-script",
        "build:mp-weixin:test",
        "--test-appid",
        APPID,
        "--test-key",
    )

    def refused(self, message, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(list(args))
        self.assertEqual(code, 1, out.getvalue())
        self.assertIn("BugPilot：", err.getvalue())
        self.assertIn(message, err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())
        return err.getvalue()

    def terminal_set(self, reply):
        out = io.StringIO()
        with (
            redirect_stdout(out),
            patch("sys.stdin", _TTYStdin()),
            patch.object(out, "isatty", return_value=True),
            patch("builtins.input", return_value=reply) as confirm,
        ):
            self.assertEqual(cli.main([*self.SET, str(self.key)]), 0)
        return confirm

    def switches(self):
        with db.connect() as conn:
            return tuple(
                conn.execute(
                    "SELECT w.enabled,w.auto_preview,p.auto_merge FROM wechat_configs w "
                    "JOIN projects p ON p.id=w.project_id WHERE w.project_id=?",
                    (PID,),
                ).fetchone()
            )

    def test_wechat_preview_auto_upload_and_merge_are_independent(self):
        self.cli("wechat", "remove", "--project", PID)
        self.cli("wechat", "placeholder", "off")
        self.fake_tool()
        for replies, switches, code in (
            (["y", "n", "n"], (1, 0, 0), 0),
            (["y", "y", "n", "n"], (1, 0, 0), 0),
            (["y", "y", "y", "n", "n"], (1, 0, 0), 0),
            (["y", "y", "y", "y", "n"], (1, 1, 0), 0),
            (["y", "y", "y", "y", EOFError()], (0, 0, 0), 130),
        ):
            out = io.StringIO()
            with (
                self.subTest(replies=replies),
                redirect_stdout(out),
                redirect_stderr(out),
                patch("sys.stdin", _TTYStdin()),
                patch.object(out, "isatty", return_value=True),
                patch("builtins.input", side_effect=replies),
            ):
                self.assertEqual(cli.main([*self.SET, str(self.key)]), code)
                self.assertEqual(self.switches(), switches)
            self.cli("wechat", "remove", "--project", PID)

    def test_first_registration_rechecks_entire_recipe_before_grant(self):
        self.cli("wechat", "remove", "--project", PID)
        self.cli("wechat", "placeholder", "off")
        self.fake_tool()

        def answer(prompt):
            if "自动合入" in prompt:
                with db.connect(write=True) as conn:
                    conn.execute(
                        "UPDATE wechat_configs SET test_script='different' WHERE project_id=?",
                        (PID,),
                    )
            return "y"

        out = io.StringIO()
        with (
            redirect_stdout(out),
            redirect_stderr(out),
            patch("sys.stdin", _TTYStdin()),
            patch.object(out, "isatty", return_value=True),
            patch("builtins.input", side_effect=answer),
        ):
            self.assertEqual(cli.main([*self.SET, str(self.key)]), 1)
        self.assertIn("配置已变化", out.getvalue())
        self.assertEqual(self.switches(), (0, 0, 0))

    def test_first_ready_registration_can_accept_all_three_grants(self):
        self.cli("wechat", "remove", "--project", PID)
        self.cli("wechat", "placeholder", "off")
        self.fake_tool()
        confirm = self.terminal_set("y")
        self.assertEqual(confirm.call_count, 5)
        prompt = "".join(call.args[0] for call in confirm.call_args_list)
        self.assertIn("微信", prompt)
        self.assertIn("COS", prompt)
        self.assertIn("本地基线", prompt)
        self.assertTrue(all("[y/N]" in call.args[0] for call in confirm.call_args_list))
        self.assertEqual(self.switches(), (1, 1, 1))
        self.assertEqual(self.detail()["bug"]["status"], "modified")
        with db.connect() as conn:
            self.assertIsNone(
                conn.execute("SELECT id FROM runs WHERE stage='wechat'").fetchone()
            )
        self.wake.assert_not_called()

        # 人工关闭过的开关不因同一项目重新登记而恢复。
        self.enable(wechat_auto_preview=False, auto_merge=False)
        again = self.terminal_set("y")
        again.assert_not_called()
        self.assertEqual(self.switches(), (1, 0, 0))

    def test_declining_initial_defaults_only_registers_the_project(self):
        self.cli("wechat", "remove", "--project", PID)
        self.cli("wechat", "placeholder", "off")
        self.fake_tool()
        for reply in ("", "n"):
            with self.subTest(reply=reply):
                confirm = self.terminal_set(reply)
                confirm.assert_called_once()
                self.assertEqual(self.switches(), (0, 0, 0))
                self.cli("wechat", "remove", "--project", PID)

    def test_defaults_are_not_offered_without_real_readiness_or_a_terminal(self):
        self.cli("wechat", "remove", "--project", PID)
        # 占位预检就绪也不代表真实出码就绪。
        self.terminal_set("y").assert_not_called()
        self.assertEqual(self.switches(), (0, 0, 0))
        self.cli("wechat", "remove", "--project", PID)
        self.cli("wechat", "placeholder", "off")
        self.terminal_set("y").assert_not_called()
        self.assertEqual(self.switches(), (0, 0, 0))
        self.cli("wechat", "remove", "--project", PID)
        self.fake_tool()
        with patch("builtins.input") as confirm:
            self.configure()
        confirm.assert_not_called()
        self.assertEqual(self.switches(), (0, 0, 0))

    def test_setup_rejects_unmanaged_wechat_directories_before_opening_sqlite(self):
        target = self.root / "outside-data"
        target.mkdir(mode=0o700)
        real_lstat = Path.lstat
        for name in ("wechat", "tools", "logs"):
            for problem in ("symlink", "file", "mode", "owner"):
                with (
                    self.subTest(name=name, problem=problem),
                    tempfile.TemporaryDirectory(dir=self.root) as home,
                    patch.dict(os.environ, {"BUGPILOT_HOME": home}),
                ):
                    path = Path(home) / name
                    if problem == "symlink":
                        path.symlink_to(target, target_is_directory=True)
                    elif problem == "file":
                        path.touch()
                    else:
                        path.mkdir(mode=0o700)
                        if problem == "mode":
                            path.chmod(0o750)

                    def lstat(candidate, *args, **kwargs):
                        info = real_lstat(candidate, *args, **kwargs)
                        if problem == "owner" and candidate == path:
                            fields = list(info)
                            fields[4] = os.getuid() + 1
                            return os.stat_result(fields)
                        return info

                    with (
                        patch.object(Path, "lstat", lstat),
                        self.assertRaisesRegex(ValueError, name),
                    ):
                        db.setup()
                    self.assertFalse((Path(home) / "bugpilot.sqlite3").exists())
        self.assertEqual(list(target.iterdir()), [])

    def test_cli_hosts_the_keys_and_registers_builds_robot_and_node(self):
        other = self.root / "other.key"
        other.write_bytes(pem())
        self.configure(
            "--test-dist",
            "dist/dev/mp-weixin",
            "--prod-script",
            "build:mp-weixin:prod",
            "--prod-appid",
            OTHER_APPID,
            "--prod-key",
            str(other),
            "--robot",
            "7",
            "--node",
            self.version,
        )
        out = self.cli("wechat", "show", "--project", PID)
        for text in (
            "微信预览：未启用 · 修复后自动生成预览码：关 · robot 7",
            f"出码模式：占位出码（{wechat.PLACEHOLDER_NOTE}）",
            f"测试构建：build:mp-weixin:test → dist/dev/mp-weixin · AppID {APPID}",
            f"正式构建：build:mp-weixin:prod → dist/build/mp-weixin · AppID {OTHER_APPID}",
            f"兜底 Node.js：{self.version}（仅在仓库未声明时使用）",
            "私钥： 已托管（不显示内容）",
            "出码工具： 未安装",
            "真实出码就绪： 否",
            "占位模式就绪： 是",
        ):
            self.assertIn(text, out)
        self.assertNotIn("PRIVATE KEY", out)
        keys = wechat.key_path(PID, APPID).parent
        self.assertEqual(
            sorted(path.name for path in keys.iterdir()),
            sorted((f"{APPID}.key", f"{OTHER_APPID}.key")),
        )
        self.assertEqual((keys / f"{APPID}.key").read_bytes(), self.key.read_bytes())
        self.assertEqual(stat.S_IMODE((keys / f"{APPID}.key").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(keys.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(wechat._keys().stat().st_mode), 0o700)
        with db.connect() as conn:
            cfg = dict(wechat.config(conn, PID))
        self.assertEqual(
            (
                cfg["test_script"],
                cfg["test_dist"],
                cfg["prod_script"],
                cfg["robot"],
                cfg["node_fallback"],
                cfg["enabled"],
                cfg["auto_preview"],
            ),
            (
                "build:mp-weixin:test",
                "dist/dev/mp-weixin",
                "build:mp-weixin:prod",
                7,
                self.version,
                0,
                0,
            ),
        )
        info = self.project().wechat
        self.assertEqual(
            (
                info.configured,
                info.enabled,
                info.auto_preview,
                info.prod_appid,
                info.placeholder,
            ),
            (True, False, False, OTHER_APPID, True),
        )
        # 占位模式不要求已安装工具与真实私钥；登记本身不启用、不自动出码。
        self.assertEqual(
            (info.tool_ready, info.key_ready, info.node_ready), (False, True, True)
        )
        self.assertEqual(info.reasons, [])

    def test_set_rejects_invalid_input_and_keeps_the_registration(self):
        bad = self.root / "bad.key"
        bad.write_text("not a key\n")
        link = self.root / "link.key"
        link.symlink_to(self.key)
        key = str(self.key)
        for extra, message in (
            (("--test-appid", "wx123"), "AppID 格式无效"),
            (("--test-appid", APPID.upper()), "AppID 格式无效"),
            (("--test-dist", "../out"), "产物路径"),
            (("--test-dist", "."), "产物路径"),
            (("--test-dist", "/tmp/out"), "产物路径"),
            (("--test-dist", "dist/../out"), "产物路径"),
            (("--test-dist", ".git/hooks"), "产物路径"),
            (("--robot", "0"), "robot 必须是 1–30"),
            (("--robot", "31"), "robot 必须是 1–30"),
            (("--robot", "20-10"), "robot 必须是 1–30"),
            (("--robot", "1-31"), "robot 必须是 1–30"),
            (("--robot", "abc"), "robot 必须是 1–30"),
            (("--node", "99.0.0"), "--node 必须是"),
            (("--node", "24"), "--node 必须是"),
            (("--test-script", "deploy"), "脚本 deploy 不在基线 package.json 中"),
            (("--prod-appid", OTHER_APPID), "正式构建需要同时提供"),
            (("--prod-script", "build:mp-weixin:prod"), "正式构建需要同时提供"),
            (
                ("--prod-script", "build:mp-weixin:prod", "--prod-appid", OTHER_APPID),
                "尚无私钥",
            ),
            (("--test-key", str(bad)), "私钥文件不是 PEM 格式"),
            (("--test-key", str(link)), "无法读取私钥文件"),
            (("--test-key", str(self.root / "missing.key")), "无法读取私钥文件"),
        ):
            with self.subTest(extra=extra):
                self.refused(message, *self.SET, key, *extra)
        with db.connect() as conn:
            cfg = dict(wechat.config(conn, PID))
        self.assertEqual(
            (
                cfg["test_appid"],
                cfg["test_dist"],
                cfg["robot"],
                cfg["prod_script"],
                cfg["node_fallback"],
            ),
            (APPID, "dist/build/mp-weixin", 30, "", ""),
        )
        self.assertEqual(
            [path.name for path in wechat.key_path(PID, APPID).parent.iterdir()],
            [f"{APPID}.key"],
        )
        # 多仓库项目不能登记。
        projects.register(
            self.repo, [self.repository("duo")], "双仓库", allow_model_data=True
        )
        self.refused("多仓库项目不能登记", *self.SET, key)
        info = self.project().wechat
        self.assertEqual(
            (info.single_repo, info.reasons), (False, ["微信预览仅支持单仓库项目"])
        )

    def test_registration_changes_wait_for_unfinished_previews(self):
        key = str(self.key)
        self.enable()
        run_id = self.ready()
        self.refused("存在未结束的微信预览", *self.SET, key)
        self.refused("存在未结束的微信预览", "wechat", "placeholder", "off")
        self.assertTrue(wechat.placeholder())
        # 删除登记：就绪的预览随之停止，托管私钥与预览目录一并清理。
        self.cli("wechat", "remove", "--project", PID)
        self.assertEqual(self.row(run_id)["result"], "stopped")
        self.assertFalse(self.project().wechat.configured)
        self.assertFalse(wechat.key_path(PID, APPID).exists())
        self.assertFalse(wechat.run_dir(PID, run_id).exists())
        self.cli("wechat", "show", "--project", PID)
        self.configure()
        self.enable()
        self.start()
        queued = self.queued()
        self.refused("存在进行中的微信预览任务", "wechat", "remove", "--project", PID)
        self.refused("存在未结束的微信预览", "wechat", "placeholder", "off")
        self.refused("存在未结束的微信预览", *self.SET, key)
        self.assertEqual(self.row(queued)["result"], "queued")

    def test_placeholder_cannot_convert_automatic_grants_to_real_uploads(self):
        self.enable(wechat_auto_preview=True)
        for expected in ((1, 1, 0), (0, 1, 0)):
            with self.subTest(switches=expected):
                if not expected[0]:
                    disabled = self.client.patch(
                        f"/api/projects/{PID}", json={"wechat_enabled": False}
                    )
                    self.assertEqual(disabled.status_code, 200, disabled.text)
                error = self.refused("自动生成预览码", "wechat", "placeholder", "off")
                self.assertIn(PID, error)
                self.assertTrue(wechat.placeholder())
                self.assertEqual(self.switches(), expected)

    def test_admin_can_revoke_automatic_uploads_without_enabling_wechat(self):
        self.enable(wechat_auto_preview=True)
        route = f"/api/projects/{PID}"
        disabled = self.client.patch(route, json={"wechat_enabled": False})
        self.assertEqual(disabled.status_code, 200, disabled.text)
        revoke = {"wechat_auto_preview": False}
        self.assertEqual(self.member.patch(route, json=revoke).status_code, 403)
        self.assertEqual(self.switches(), (0, 1, 0))
        revoked = self.client.patch(route, json=revoke)
        self.assertEqual(revoked.status_code, 200, revoked.text)
        self.assertEqual(self.switches(), (0, 0, 0))
        self.cli("wechat", "placeholder", "off")
        self.assertFalse(wechat.placeholder())
        refused = self.client.patch(route, json={"wechat_auto_preview": True})
        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertEqual(self.switches(), (0, 0, 0))

    def test_placeholder_switch_serializes_with_new_requests(self):
        marker = db.home() / wechat.PLACEHOLDER
        unlink = Path.unlink

        def check_lock(path, *args, **kwargs):
            if path == marker:
                with contextlib.closing(
                    sqlite3.connect(db.home() / "bugpilot.sqlite3", timeout=0)
                ) as writer:
                    with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                        writer.execute("BEGIN IMMEDIATE")
            return unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", check_lock):
            wechat.set_placeholder(False)
        self.assertFalse(marker.exists())

    def test_wechat_auto_rejects_a_stale_coding_mode(self):
        self.enable()
        route = f"/api/projects/{PID}"
        for current in (True, False):
            with self.subTest(placeholder=current):
                grant = {
                    "wechat_expected_placeholder": not current,
                    "wechat_auto_preview": True,
                }
                changed = self.client.patch(route, json=grant)
                self.assertEqual(changed.status_code, 409, changed.text)
                self.assertEqual(self.switches(), (1, 0, 0))
                grant["wechat_expected_placeholder"] = current
                allowed = self.client.patch(route, json=grant)
                self.assertEqual(allowed.status_code, 200, allowed.text)
                self.assertEqual(self.switches(), (1, 1, 0))
                revoke = self.client.patch(route, json={"wechat_auto_preview": False})
                self.assertEqual(revoke.status_code, 200, revoke.text)
            if current:
                self.fake_tool()
                self.cli("wechat", "placeholder", "off")

    def test_show_and_doctor_report_placeholder_and_real_readiness_separately(self):
        out = self.cli("wechat", "show", "--project", PID)
        self.assertIn(f"出码模式：占位出码（{wechat.PLACEHOLDER_NOTE}）", out)
        self.assertIn("占位模式就绪： 是", out)
        self.assertIn("真实出码就绪： 否", out)
        self.assertNotIn("待处理", out)
        self.cli("wechat", "placeholder", "off")
        self.assertFalse(wechat.placeholder())
        marker = wechat.db.home() / wechat.PLACEHOLDER
        self.assertFalse(marker.exists())
        out = self.cli("wechat", "show", "--project", PID)
        self.assertIn("出码模式：真实出码（miniprogram-ci）", out)
        self.assertIn("占位模式就绪： 否", out)
        self.assertIn("真实出码就绪： 否", out)
        self.assertIn("待处理： 真实出码工具未就绪：未安装", out)
        refused = self.client.patch(
            "/api/projects/P0001", json={"wechat_enabled": True}
        )
        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertIn("真实出码工具未就绪", refused.text)
        self.fake_tool()
        out = self.cli("wechat", "show", "--project", PID)
        self.assertIn("真实出码就绪： 是", out)
        self.assertNotIn("待处理", out)
        enabled = self.enable()
        self.assertEqual(
            (
                enabled["enabled"],
                enabled["tool_ready"],
                enabled["key_ready"],
                enabled["node_ready"],
            ),
            (True, True, True, True),
        )
        # 只看微信预检的输出：bugpilot doctor 的其余检查会探测本机服务。
        doctor = "\n".join(wechat.doctor())
        for text in (
            "出码模式：真实出码（miniprogram-ci）",
            f"miniprogram-ci：{wechat.TOOL_VERSION} 已安装",
            f"{PID} 小程序：微信预览 已启用 · 修复后自动出码 关",
            "真实出码就绪：是 · 占位模式就绪：否",
        ):
            self.assertIn(text, doctor)
        self.cli("wechat", "placeholder", "on")
        doctor = "\n".join(wechat.doctor())
        self.assertIn(f"出码模式：占位出码（{wechat.PLACEHOLDER_NOTE}）", doctor)
        self.assertIn("真实出码就绪：是 · 占位模式就绪：是", doctor)
        self.assertEqual(
            stat.S_IMODE((wechat.db.home() / wechat.PLACEHOLDER).stat().st_mode), 0o600
        )

    def test_placeholder_mode_registers_and_enables_without_any_private_key(self):
        """占位出码不读私钥：没有私钥也能登记、启用并走到就绪；关掉占位后必须提供私钥。"""
        wechat.key_path(PID, APPID).unlink()
        bare = (
            "--project",
            PID,
            "--test-script",
            "build:mp-weixin:test",
            "--test-appid",
            APPID,
        )

        def attempt(*args):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                return cli.main(list(args)), err.getvalue()

        self.cli("wechat", "set", *bare)
        shown = self.cli("wechat", "show", "--project", PID)
        self.assertIn("占位模式就绪： 是", shown)
        self.assertIn("真实出码就绪： 否", shown)
        self.assertNotIn("待处理", shown)
        enabled = self.enable()
        self.assertEqual((enabled["enabled"], enabled["key_ready"]), (True, False))
        run_id = self.ready()
        self.assertIn(wechat.PLACEHOLDER_NOTE, self.row(run_id)["summary"])
        # 就绪预览占着槽位：先停止才能切换出码模式。
        code, err = attempt("wechat", "placeholder", "off")
        self.assertEqual(code, 1)
        self.assertIn("存在未结束的微信预览", err)
        self.act("stop_preview", expected_run_id=run_id, check=200)
        self.cli("wechat", "placeholder", "off")
        code, err = attempt("wechat", "set", *bare)
        self.assertEqual((code, "真实出码需要代码上传私钥" in err), (1, True))
        self.cli("wechat", "placeholder", "on")
        self.cli("wechat", "set", *bare)

    def test_setup_installs_the_locked_tool_where_npm_sees_nothing_private(self):
        """setup 由替身 npm 走完：内置清单进受管目录，沙箱读不到业务源码、托管私钥
        和用户凭据，回环被拒；与执行器和未完成的预览互斥；装完工具状态就绪。"""
        tools = wechat._tools()
        self.assertFalse(wechat.tool_status().ok)
        node, version = wechat.tool_node()
        stub = self.root / "fake-npm.js"
        paths = {
            **self.paths,
            "repo": str(self.repo),
            "outside": str(self.root / "outside.txt"),
        }
        stub.write_text(NPM_CI_STUB.replace("__PATHS__", json.dumps(paths)))
        self.enterContext(patch.object(wechat, "_npm", return_value=stub))
        # 执行器持锁：不动已安装的工具，直接拒绝。
        with wechat._lock() as held:
            self.assertTrue(held)
            with self.assertRaises(PreviewError) as refused:
                wechat.setup()
            self.assertIn("微信预览执行器正在运行", str(refused.exception))
        # 有未完成的预览：同样拒绝，且不建目录。
        self.enable()
        self.start()
        self.queued()
        with self.assertRaises(PreviewError) as refused:
            wechat.setup()
        self.assertIn("存在进行中的微信预览任务", str(refused.exception))
        self.assertFalse(tools.exists())
        # 就绪的预览不阻塞安装。
        self.execute()
        self.assertEqual(wechat.setup(), tools)
        tool = wechat.tool_status()
        self.assertTrue(tool.ok, tool.reason)
        self.assertTrue(Path(tool.node).samefile(node))
        self.assertEqual(tool.npm, wechat._npm_for(node))
        self.assertFalse((self.root / "outside.txt").exists())
        probe = json.loads((tools / "probe.json").read_text())
        self.assertEqual(probe["argv"], ["ci", "--no-audit", "--no-fund"])
        self.assertEqual(probe["version"], wechat.TOOL_VERSION)
        self.assertEqual(Path(probe["node"]).resolve(), node.resolve())
        self.assertEqual(Path(probe["cwd"]).resolve(), tools.resolve())
        self.assertEqual(probe["registry"], "https://registry.npmjs.org")
        self.assertEqual((probe["proxy"], probe["nodeOptions"]), ("", ""))
        self.assertNotEqual(Path(probe["home"]), Path(self.paths["home"]))
        for name in ("home", "tmp", "cache", "userconfig", "globalconfig"):
            self.assertTrue(Path(probe[name]).is_relative_to(tools), name)
        self.assertEqual(Path(probe["userconfig"]).name, ".npmrc")
        self.assertIn(probe["loopback"], REFUSED)
        self.assert_probes(probe["probes"])
        self.assertEqual(
            shared.digest((tools / "package-lock.json").read_bytes()),
            shared.digest((wechat.MANIFEST / "package-lock.json").read_bytes()),
        )
        self.assertEqual(stat.S_IMODE(tools.stat().st_mode), 0o700)
        self.assertEqual(
            json.loads((tools / wechat.TOOL_MARKER).read_text())["node"], version
        )
        self.assertEqual(list(tools.glob(".setup-*")), [])

    def test_members_never_see_the_configuration(self):
        admin = [
            item
            for item in self.client.get("/api/projects").json()
            if item["id"] == PID
        ]
        self.assertTrue(admin[0]["wechat"]["configured"])
        self.assertFalse(admin[0]["wechat"]["enabled"])
        for project in self.member.get("/api/projects").json():
            self.assertFalse(project.get("wechat"))
        self.assertFalse(self.member.get(f"/api/projects/{PID}").json().get("wechat"))
        forbidden = self.member.patch(
            f"/api/projects/{PID}", json={"wechat_enabled": False}
        )
        self.assertEqual(forbidden.status_code, 403, forbidden.text)

    def test_node_comes_from_the_repository_declaration_or_the_registered_fallback(
        self,
    ):
        node, npm, version, origin = wechat.resolve_node(self.repo, "")
        self.assertEqual((version, origin), (self.version, "repo"))
        self.assertTrue(npm.is_file())
        plain = self.repository("plain", declared=False)
        installed = [
            ((24, 20, 0), Path("/n/24.20.0/bin/node"), Path("/n/24.20.0")),
            ((22, 14, 0), Path("/n/22.14.0/bin/node"), Path("/n/22.14.0")),
            ((26, 3, 0), Path("/brew/26.3.0/bin/node"), Path("/brew/26.3.0")),
            ((14, 21, 3), Path("/n/14.21.3/bin/node"), Path("/n/14.21.3")),
            ((24, 18, 1), Path("/n/24.18.1/bin/node"), Path("/n/24.18.1")),
        ]
        package = json.loads((plain / "package.json").read_text())

        def declared(*, pins=(), engines=None):
            for name in (".node-version", ".nvmrc", ".n-node-version"):
                (plain / name).unlink(missing_ok=True)
            for name, text in pins:
                (plain / name).write_text(text)
            content = {**package}
            if engines is None:
                content.pop("engines", None)
            else:
                content["engines"] = (
                    {"node": engines} if isinstance(engines, str) else engines
                )
            (plain / "package.json").write_text(json.dumps(content))

        def resolve(fallback=""):
            try:
                return wechat.resolve_node(plain, fallback)[2:]
            except PreviewError as exc:
                return str(exc)

        with (
            patch.object(wechat, "_scoped_nodes", return_value=installed),
            patch.object(wechat, "_npm", lambda node: node.with_name("npm")),
        ):
            # 精确或前缀声明取已安装的最高匹配；未安装、冲突或无法识别都不自动安装。
            declared(pins=((".nvmrc", "24\n"),))
            self.assertEqual(resolve(), ("24.20.0", "repo"))
            declared(pins=((".nvmrc", "v24.18\n"),))
            self.assertEqual(resolve(), ("24.18.1", "repo"))
            declared(pins=((".nvmrc", "v24.18.0\n"),))
            self.assertIn("没有符合仓库声明", resolve())
            declared(pins=((".nvmrc", "23\n"),))
            self.assertIn("没有符合仓库声明", resolve())
            declared(pins=((".nvmrc", ">=18\n"),))
            self.assertIn("无法识别", resolve())
            declared(pins=((".node-version", "24.20.0\n"), (".nvmrc", "22\n")))
            self.assertIn("版本声明冲突", resolve())
            declared(pins=((".node-version", "24.20.0\n"), (".nvmrc", "24\n")))
            self.assertEqual(resolve(), ("24.20.0", "repo"))
            # 范围声明取已安装的最高匹配版本。
            declared(engines=">=18")
            self.assertEqual(resolve(), ("26.3.0", "repo"))
            declared(engines=">=22 <25")
            self.assertEqual(resolve(), ("24.20.0", "repo"))
            declared(engines=">=99")
            self.assertIn("没有符合仓库声明", resolve())
            declared(engines={"node": 24})
            self.assertIn("无法可靠解析", resolve())
            declared(engines=24)
            self.assertIn("engines 格式无效", resolve())
            # 未声明时才用登记的兜底版本。
            declared()
            self.assertIn("未声明 Node.js 版本", resolve())
            self.assertEqual(resolve("24.18.1"), ("24.18.1", "fallback"))
            self.assertIn("兜底 Node.js 版本未安装", resolve("99.0.0"))
            self.assertIn("兜底 Node.js 版本未安装", resolve("24"))
        # 出码工具：优先 BugPilot 自身声明且已安装的版本，否则取满足 engines 的最高版本。
        with (
            patch.object(wechat, "_scoped_nodes", return_value=installed),
            patch("bugpilot.preview.NODE_VERSION", "22.14.0"),
        ):
            self.assertEqual(
                wechat.tool_node(), (Path("/n/22.14.0/bin/node"), "22.14.0")
            )
        with (
            patch.object(wechat, "_scoped_nodes", return_value=installed),
            patch("bugpilot.preview.NODE_VERSION", "25.0.0"),
        ):
            self.assertEqual(
                wechat.tool_node(), (Path("/brew/26.3.0/bin/node"), "26.3.0")
            )
        with (
            patch.object(wechat, "_scoped_nodes", return_value=installed[3:4]),
            patch("bugpilot.preview.NODE_VERSION", "25.0.0"),
        ):
            with self.assertRaises(PreviewError) as raised:
                wechat.tool_node()
            self.assertIn("没有满足 miniprogram-ci 要求", str(raised.exception))


# What a scripted process tries inside each Seatbelt network mode.
NET_PROBES = r"""
const net = require("node:net");
const fs = require("node:fs");
const result = { cwd: process.cwd() };
const connect = (host, port) =>
  new Promise((resolve) => {
    const socket = net.connect({ host, port });
    const done = (value) => {
      socket.destroy();
      resolve(value);
    };
    socket.setTimeout(4000, () => done("timeout"));
    socket.on("connect", () => done("connected"));
    socket.on("error", (error) => done(error.code || "error"));
  });
const listen = () =>
  new Promise((resolve) => {
    const server = net.createServer();
    server.on("error", (error) => {
      result.listen = error.code;
      resolve();
    });
    server.listen(0, "127.0.0.1", () => {
      result.listen = "listening";
      server.close(resolve);
    });
  });
(async () => {
  try {
    fs.readdirSync(HOME);
    result.home = "ok";
  } catch (error) {
    result.home = error.code;
  }
  for (const [name, path] of [["own", TMP], ["shared", "/private/tmp"]]) {
    try {
      fs.writeFileSync(path + "/bugpilot-seatbelt-probe", "x");
      result[name] = "ok";
    } catch (error) {
      result[name] = error.code;
    }
  }
  result.loopback = await connect("127.0.0.1", PORT);
  if (!OUTBOUND) result.port80 = await connect("1.1.1.1", 80);
  await listen();
  console.log(JSON.stringify(result));
})();
"""

FULL_CONFIG = {
    "description": "项目配置",
    "appid": APPID,
    "compileType": "miniprogram",
    "libVersion": "",
    "miniprogramRoot": "dist/dev/mp-weixin/",
    "packOptions": {
        "ignore": [
            {"type": "suffix", "value": ".md"},
            {"type": "folder", "value": "docs"},
            {"type": "prefix", "value": "drafts/"},
            {"type": "file", "value": "TODO.txt"},
            {"type": "glob", "value": "**/*.log"},
            {"type": "folder", "value": "../escape"},
            {"type": "folder", "value": "/etc"},
            {"type": "suffix", "value": "md"},
            {"type": "suffix", "value": " md"},
            {"type": "file", "value": "a\\b"},
            {"type": "file", "value": "a:b"},
            {"type": "file", "value": "a\x01b"},
            {"type": "file", "value": " "},
            {"type": "file", "value": 5},
            {"type": "regexp", "value": "x"},
            {"type": "folder", "value": ""},
            "value only",
        ],
        "include": [],
    },
    "setting": {
        "urlCheck": False,
        "es6": True,
        "enhance": True,
        "postcss": False,
        "minified": True,
        "minifyWXML": True,
        "minifyWXSS": False,
        "bigPackageSizeSupport": True,
        "coverView": True,
        "es6Enable": "x",
        "packNpmManually": True,
        "nodeModules": True,
        "lazyCodeLoading": "requiredComponents",
    },
    "condition": {"miniprogram": {"list": []}},
    "editorSetting": {"tabIndent": "insertSpaces", "tabSize": 2},
    "simulatorType": "wechat",
    "srcMiniprogramRoot": "dist/dev/mp-weixin/",
}

MINIMAL_CONFIG = {
    "appid": APPID,
    "compileType": "miniprogram",
    "libVersion": "latest",
    "setting": {
        "es6": True,
        "enhance": True,
        "minified": True,
        "minifyWXML": True,
        "minifyWXSS": False,
        "postcss": False,
        "bigPackageSizeSupport": True,
    },
    "packOptions": {
        "ignore": [
            {"type": "suffix", "value": ".md"},
            {"type": "folder", "value": "docs"},
            {"type": "prefix", "value": "drafts/"},
            {"type": "file", "value": "TODO.txt"},
        ]
    },
}

GOOD_LOCK = {
    "name": "mini",
    "lockfileVersion": 3,
    "requires": True,
    "packages": {
        "": {"name": "mini", "dependencies": {"leftpad": "1.3.0"}},
        "node_modules/leftpad": {
            "version": "1.3.0",
            "resolved": "https://registry.npmjs.org/leftpad/-/leftpad-1.3.0.tgz",
            "integrity": "sha512-" + "A" * 56,
        },
    },
}


class SandboxTest(WechatCase):
    """隔离边界：快照解包、依赖范围、产物净化、配置最小化与 Seatbelt 三种网络模式。"""

    def test_snapshot_unpacking_refuses_unsafe_archives(self):
        good = self.unpack(
            [("package.json", b"{}"), ("src", "dir"), ("src/app.js", b"1")]
        )
        self.assertEqual(good[1], 2)
        self.assertEqual(stat.S_IMODE((good[0] / "src").stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((good[0] / "package.json").stat().st_mode), 0o600)
        for members, limits, message in (
            ([("../escape", b"x")], {}, "不含链接或设备"),
            ([("/etc/passwd", b"x")], {}, "不含链接或设备"),
            ([(".git", "dir")], {}, "不安全路径"),
            ([("src/..", "dir")], {}, "不安全路径"),
            ([("link", "symlink")], {}, "不含链接或设备"),
            ([("copy", "hardlink")], {}, "不含链接或设备"),
            ([("pipe", "fifo")], {}, "不含链接或设备"),
            ([("a", b"1"), ("A", b"2")], {}, "文件名冲突"),
            ([("a", b"12345")], {"file_size": 4}, "快照单个文件超过上限"),
            ([("a", b"1"), ("b", b"2")], {"files": 1}, "文件数量或总大小超过上限"),
            ([("a", b"123"), ("b", b"456")], {"total": 5}, "文件数量或总大小超过上限"),
        ):
            with (
                self.subTest(members=members),
                self.assertRaises(PreviewError) as raised,
            ):
                self.unpack(members, **limits)
            self.assertIn(message, str(raised.exception))
        with self.assertRaises(PreviewError) as raised:
            shared.extract(
                b"not a tar", self.root / "broken", files=10, file_size=10, total=10
            )
        self.assertIn("不是有效的 tar", str(raised.exception))

    @staticmethod
    def archive(*members):
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w") as bundle:
            for name, kind in members:
                info = tarfile.TarInfo(name)
                if kind == "dir":
                    info.type = tarfile.DIRTYPE
                    bundle.addfile(info)
                    continue
                if kind == "symlink":
                    info.type = tarfile.SYMTYPE
                    info.linkname = "/etc/passwd"
                    bundle.addfile(info)
                    continue
                if kind == "hardlink":
                    info.type = tarfile.LNKTYPE
                    info.linkname = "package.json"
                    bundle.addfile(info)
                    continue
                if kind == "fifo":
                    info.type = tarfile.FIFOTYPE
                    bundle.addfile(info)
                    continue
                info.size = len(kind)
                bundle.addfile(info, io.BytesIO(kind))
        return stream.getvalue()

    def unpack(self, members, **limits):
        target = self.root / f"snapshot-{len(list(self.root.iterdir()))}"
        target.mkdir()
        count = shared.extract(
            self.archive(*members),
            target,
            files=limits.get("files", 100),
            file_size=limits.get("file_size", 1024),
            total=limits.get("total", 4096),
        )
        return target, count

    def test_dependencies_are_npm_with_the_npm_lockfile_from_public_registries_only(
        self,
    ):
        for package, lock, files, message in (
            ({"scripts": {"build": "x"}}, None, (), "缺少 package-lock.json"),
            ("{", GOOD_LOCK, (), "package.json 无法解析"),
            ([], GOOD_LOCK, (), "package.json 无法解析"),
            ({"scripts": {}}, GOOD_LOCK, (), "package.json 没有可执行的 build 脚本"),
            (
                {"scripts": {"build": "  "}},
                GOOD_LOCK,
                (),
                "package.json 没有可执行的 build 脚本",
            ),
            ({"scripts": {"build": "x"}}, "{", (), "package-lock.json 无法解析"),
            (
                {"scripts": {"build": "x"}},
                {"lockfileVersion": 1},
                (),
                "只支持 lockfileVersion 3",
            ),
            (
                {"scripts": {"build": "x"}},
                {"packages": {"": []}},
                (),
                "锁文件条目格式无效",
            ),
            (
                {"scripts": {"build": "x"}},
                GOOD_LOCK,
                {".npmrc": "registry=https://evil"},
                "快照含包管理器配置或钩子 .npmrc",
            ),
            (
                {"scripts": {"build": "x"}},
                GOOD_LOCK,
                {".pnpmfile.cjs": ""},
                "快照含包管理器配置或钩子 .pnpmfile.cjs",
            ),
            (
                {"scripts": {"build": "x"}},
                GOOD_LOCK,
                {"pnpm-workspace.yaml": ""},
                "不支持多包工作区",
            ),
            (
                {"workspaces": ["../outside"], "scripts": {"build": "x"}},
                GOOD_LOCK,
                (),
                "不支持多包工作区",
            ),
            (
                {"packageManager": "pnpm@9.0.0", "scripts": {"build": "x"}},
                GOOD_LOCK,
                (),
                "packageManager 必须是 npm",
            ),
            (
                {"packageManager": "npm@10", "scripts": {"build": "x"}},
                GOOD_LOCK,
                (),
                "packageManager 必须是 npm",
            ),
            (
                {"scripts": {"build": "x"}},
                GOOD_LOCK,
                {"yarn.lock": ""},
                "只支持 package-lock.json，发现：package-lock.json、yarn.lock",
            ),
            (
                {"scripts": {"build": "x"}},
                GOOD_LOCK,
                {"pnpm-lock.yaml": ""},
                "只支持 package-lock.json",
            ),
            (
                {"scripts": {"build": "x"}},
                {"packages": {"node_modules/x": {"link": True}}},
                (),
                "不支持本地路径依赖：node_modules/x",
            ),
            (
                {"scripts": {"build": "x"}},
                {"packages": {"": {"resolved": "git+ssh://git@github.com/x"}}},
                (),
                "不来自受支持的公共 HTTPS 包源",
            ),
            (
                {"scripts": {"build": "x"}},
                {"packages": {"": {"resolved": "http://registry.npmjs.org/x"}}},
                (),
                "不来自受支持的公共 HTTPS 包源",
            ),
            (
                {"scripts": {"build": "x"}},
                {
                    "packages": {
                        "": {"resolved": "https://registry.npmjs.org.evil.example/x"}
                    }
                },
                (),
                "不来自受支持的公共 HTTPS 包源",
            ),
            (
                {"scripts": {"build": "x"}},
                {"packages": {"": {"resolved": 5}}},
                (),
                "不来自受支持的公共 HTTPS 包源",
            ),
        ):
            with self.subTest(message=message, lock=lock):
                source = self.source(package, lock, files)
                with self.assertRaises(PreviewError) as raised:
                    wechat._manifest(source, "build")
                self.assertIn(message, str(raised.exception))
        # 内置的两家公共源与锁文件里的可选字段都可以。
        mirror = {
            "lockfileVersion": 3,
            "packages": {
                "node_modules/leftpad": {
                    "version": "1.3.0",
                    "resolved": "https://registry.npmmirror.com/leftpad/-/leftpad-1.3.0.tgz",
                },
                "": {"name": "mini"},
            },
        }
        self.assertIsNone(
            wechat._manifest(self.source({"scripts": {"build": "x"}}, mirror), "build")
        )
        self.assertIsNone(
            wechat._manifest(
                self.source({"scripts": {"build": "x"}}, GOOD_LOCK), "build"
            )
        )

    def source(self, package, lock, files=()):
        path = self.root / f"source-{len(list(self.root.iterdir()))}"
        path.mkdir()
        (path / "package.json").write_text(
            package if isinstance(package, str) else json.dumps(package)
        )
        if lock is not None:
            (path / "package-lock.json").write_text(
                lock if isinstance(lock, str) else json.dumps(lock)
            )
        for name, text in files.items() if isinstance(files, dict) else files:
            target = path / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
        return path

    def test_project_config_is_reduced_to_the_minimum(self):
        full = json.dumps(FULL_CONFIG).encode()
        self.assertEqual(
            json.loads(wechat._project_config(full, APPID)), MINIMAL_CONFIG
        )
        for change, message in (
            ({"appid": OTHER_APPID}, "AppID 与登记不一致"),
            ({"compileType": "game"}, "仅支持 compileType"),
            ({"extAppid": APPID}, "不支持含 extAppid"),
            ({"directCommit": True}, "不支持含 extAppid"),
            ({"libVersion": "3.x"}, "libVersion 格式无效"),
            ({"libVersion": 3}, "libVersion 格式无效"),
            ({"setting": []}, "setting 格式无效"),
            ({"packOptions": "x"}, "packOptions 格式无效"),
        ):
            with self.subTest(change=change), self.assertRaises(PreviewError) as raised:
                wechat._project_config(
                    json.dumps({**FULL_CONFIG, **change}).encode(), APPID
                )
            self.assertIn(message, str(raised.exception))
        for raw in (b"", b"{", b"[]"):
            with self.assertRaises(PreviewError) as raised:
                wechat._project_config(raw, APPID)
            self.assertIn("无法解析", str(raised.exception))
        for version in ("3.17.6", "latest", "trial", "widelyUsed"):
            clean = json.loads(
                wechat._project_config(
                    json.dumps({**FULL_CONFIG, "libVersion": version}).encode(), APPID
                )
            )
            self.assertEqual(clean["libVersion"], version)
        self.assertNotIn(b"description", wechat._project_config(full, APPID))

    def output(self, name="out"):
        origin = self.root / name
        (origin / "pages/index").mkdir(parents=True)
        for target, content in (
            ("app.json", '{"pages":["pages/index/index"]}'),
            ("app.js", "App({})"),
            ("pages/index/index.js", "Page({})"),
            ("project.config.json", json.dumps(FULL_CONFIG)),
            ("project.private.config.json", '{"libVersion":"3.17.6"}'),
            (".DS_Store", "x"),
        ):
            (origin / target).write_text(content)
        return origin

    def test_output_sanitizing_refuses_a_link_in_the_configured_directory(self):
        outside = self.output("other-build/mp-weixin")
        link = self.root / "source" / "dist"
        link.parent.mkdir()
        link.symlink_to(outside.parent, target_is_directory=True)
        dist = self.root / "sanitized"
        with self.assertRaisesRegex(PreviewError, "产物目录"):
            wechat._sanitize(link / "mp-weixin", dist, APPID)
        self.assertFalse(dist.exists())

    def test_output_sanitizing_keeps_plain_files_only_and_rewrites_the_config(self):
        origin = self.output()
        run = self.root / "run"
        dist = run / "dist"
        digest = wechat._sanitize(origin, dist, APPID)
        self.assertEqual(
            sorted(
                str(path.relative_to(dist))
                for path in dist.rglob("*")
                if path.is_file()
            ),
            ["app.js", "app.json", "pages/index/index.js", "project.config.json"],
        )
        self.assertEqual(
            json.loads((dist / "project.config.json").read_bytes()), MINIMAL_CONFIG
        )
        inventory = json.loads((run / "dist.sha256.json").read_bytes())
        self.assertEqual(
            [item["path"] for item in inventory["files"]],
            ["app.js", "app.json", "pages/index/index.js", "project.config.json"],
        )
        self.assertEqual(digest, shared.digest(wechat._canonical(inventory)))
        self.assertEqual(stat.S_IMODE((dist / "app.js").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((dist / "pages").stat().st_mode), 0o700)
        wechat._verify_manifest(dist, digest)
        (dist / "app.js").write_bytes(b"tampered")
        with self.assertRaises(PreviewError) as raised:
            wechat._verify_manifest(dist, digest)
        self.assertIn("产物缺失或摘要不符", str(raised.exception))
        (dist / "app.js").unlink()
        with self.assertRaises(PreviewError):
            wechat._verify_manifest(dist, digest)

        # 链接、异常文件、折叠冲突、空产物与越界都要失败，且不留下 dist。
        def link(origin):
            (origin / "pages/index/link.js").symlink_to(self.key)

        def link_dir(origin):
            (origin / "pages/other").symlink_to(self.root, target_is_directory=True)

        def hard(origin):
            os.link(origin / "app.js", origin / "hard.js")

        def fifo(origin):
            os.mkfifo(origin / "pipe")

        def empty(origin):
            shutil.rmtree(origin / "pages")
            for name in ("app.js", "app.json", "project.config.json"):
                (origin / name).unlink()

        def no_app(origin):
            (origin / "app.json").unlink()

        def bad_app(origin):
            (origin / "app.json").write_text('{"pages":[]}')

        def no_config(origin):
            (origin / "project.config.json").unlink()

        def extension(origin):
            (origin / "ext.json").write_text("{}")

        def huge(origin):
            with patch.object(wechat, "DIST_FILE", 4):
                return wechat._sanitize(origin, run / "x", APPID)

        for index, (make, message) in enumerate(
            (
                (link, "产物包含符号链接、硬链接或异常文件"),
                (link_dir, "产物包含符号链接、硬链接或异常文件"),
                (hard, "产物包含符号链接、硬链接或异常文件"),
                (fifo, "产物包含符号链接、硬链接或异常文件"),
                (empty, "构建产物为空"),
                (no_app, "app.json 无法解析"),
                (bad_app, "产物 app.json 不合法"),
                (no_config, "产物缺少 project.config.json"),
                (extension, "不支持含 ext.json"),
                (huge, "产物单个文件超过"),
            )
        ):
            with self.subTest(message=message):
                origin = self.output(f"variant-{index}")
                with self.assertRaises(PreviewError) as raised:
                    if make is huge:
                        huge(origin)
                    else:
                        make(origin)
                        wechat._sanitize(origin, run / f"variant-{index}", APPID)
                self.assertIn(message, str(raised.exception))
        # 折叠冲突（仅大小写或 Unicode 形式不同的两个文件名）只能在区分大小写的卷上造出来。
        case = self.root / "case"
        case.mkdir()
        (case / "A").write_text("1")
        if not (case / "a").exists():
            origin = self.output("variant-fold")
            (origin / "app.Json").write_text("{}")
            with self.assertRaises(PreviewError) as raised:
                wechat._sanitize(origin, run / "fold", APPID)
            self.assertIn("文件名冲突", str(raised.exception))
        link_of_output = self.root / "link-out"
        link_of_output.symlink_to(self.output("linked"), target_is_directory=True)
        with self.assertRaises(PreviewError) as raised:
            wechat._sanitize(link_of_output, run / "linked", APPID)
        self.assertIn("构建脚本没有生成登记的产物目录", str(raised.exception))
        self.assertFalse((run / "linked").exists())

    def test_seatbelt_network_modes(self):
        probe = self.root / "probe"
        probe.mkdir()
        for network in ("none", "https"):
            with self.subTest(network=network):
                self.assertEqual(
                    self.sandboxed(network),
                    {
                        "cwd": str(probe.resolve()),
                        "home": "EPERM",
                        "own": "ok",
                        "shared": "EPERM",
                        "loopback": "EPERM",
                        "port80": "EPERM",
                        "listen": "EPERM",
                    },
                )
        # 出码步骤允许主动连出（含回环，因此必须清掉代理变量），但仍然不能监听与绑定。
        self.assertEqual(
            self.sandboxed("outbound"),
            {
                "cwd": str(probe.resolve()),
                "home": "EPERM",
                "own": "ok",
                "shared": "EPERM",
                "loopback": "connected",
                "listen": "EPERM",
            },
        )
        with patch.object(isolation, "SANDBOX", "/nonexistent/sandbox-exec"):
            with self.assertRaises(isolation.IsolationError):
                shared.sandbox_profile(
                    deny=[], read=[probe], write=[probe], network="none"
                )

    def sandboxed(self, network):
        probe = self.root / "probe"
        profile = shared.sandbox_profile(
            deny=[
                *shared.default_deny([str(self.repo), str(self.root / "other-repo")]),
                wechat._keys(),
            ],
            read=[probe, self.node.parent.parent],
            write=[probe],
            network=network,
        )
        script = (
            f"const HOME = {json.dumps(str(Path.home()))};\n"
            f"const TMP = {json.dumps(str(probe))};\n"
            f"const PORT = {self.paths['port']};\n"
            f"const OUTBOUND = {'true' if network == 'outbound' else 'false'};\n"
            + NET_PROBES
        )
        result = subprocess.run(
            [isolation.SANDBOX, "-p", profile, str(self.node), "-e", script],
            cwd=probe,
            env={"PATH": "/usr/bin:/bin", "HOME": str(probe)},
            capture_output=True,
            text=True,
            timeout=90,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_run_logs_never_keep_private_material_or_forged_controls(self):
        self.enable()
        self.start()
        run_id = self.queued()
        key = self.key.read_bytes()
        path = wechat.log_path(run_id)
        with shared.RunLog(path, wechat._keys()) as log:
            log.write(b"step one\nhttps://registry.npmjs.org/leftpad\n")
            log.write(b"-----BEGIN PRIVATE KEY-----\n" + key.split(b"\n")[1][:40])
            log.write(key.split(b"\n")[1][40:] + b"\n-----END PRIVATE KEY-----\n")
            log.write(str(wechat._keys() / PID).encode() + b"/wx.key\n")
            log.write(
                b"\x1b[31mred\x07\x1b]0;forged title\x07\x1b[2Kprevious line erased"
            )
            log.write(b"done\n")
        stored = path.read_bytes().decode()
        self.assertNotIn(key.split(b"\n")[1].decode(), stored)
        self.assertNotIn(str(wechat._keys()), stored)
        self.assertNotIn("PRIVATE KEY", stored)
        for text in (
            "step one",
            "https://registry.npmjs.org/leftpad",
            "[已脱敏]",
            "done",
        ):
            self.assertIn(text, stored)
        # `bugpilot log` 逐行转义控制字符，日志不能伪造提示、标题或二维码。
        shown = self.cli("log", str(run_id))
        self.assertIn("阶段 wechat · queued", shown)
        self.assertIn("step one", shown)
        self.assertIn("\\x001b[31mred\\x0007", shown)
        self.assertNotIn("\x1b", shown)
        self.assertNotIn("\x07", shown)
        self.assertNotIn("PRIVATE KEY", shown)


class ApiTest(WechatCase):
    """接口契约：详情、生成/停止/重建/换目标/刷码/关闭/打回、二维码读取、权限与运行编号校验。"""

    def test_the_issue_detail_follows_the_project_switch(self):
        # 未启用：没有任何已登记的端，卡片不出现。
        self.assertEqual(self.detail()["preview"]["platforms"], [])
        refused = self.act("refresh_qr", check=409)
        self.assertEqual(refused.json()["detail"], "项目未启用微信预览")
        stranger = self.client.patch(
            "/api/projects/P0002", json={"wechat_enabled": True}
        )
        self.assertEqual(stranger.status_code, 409, stranger.text)
        self.assertIn("请先在 Mac 上运行 bugpilot wechat set", stranger.text)
        info = self.enable()
        self.assertEqual(
            (info["enabled"], info["auto_preview"], info["placeholder"]),
            (True, False, True),
        )
        preview = self.detail()["preview"]
        self.assertEqual(
            (len(preview["platforms"]), preview["acceptance_run_id"]), (1, None)
        )
        entry = wechat_entry(preview)
        self.assertEqual((entry["platform"], entry["run_id"]), ("wechat", None))
        shown = entry["wechat"]
        self.assertEqual(
            (shown["targets"], shown["placeholder"], shown["auto_preview"]),
            (["test"], True, False),
        )
        self.assertEqual(shown["target"], "test")
        self.assertEqual(shown["origin"], "manual")
        for field in ("appid", "qr_url", "qr_error"):
            self.assertFalse(shown[field], field)
        self.assertEqual(shown["robot"], 0)
        self.assertEqual(
            (shown["qr_count"], shown["qr_refreshing"], shown["can_refresh"]),
            (0, False, False),
        )
        member = wechat_entry(self.detail(self.member)["preview"])
        self.assertEqual(
            (member["platform"], member["wechat"]["placeholder"]), ("wechat", True)
        )
        off = self.client.patch("/api/projects/P0001", json={"wechat_enabled": False})
        self.assertEqual(off.status_code, 200, off.text)
        self.assertEqual(
            (off.json()["wechat"]["enabled"], self.detail()["preview"]["platforms"]),
            (False, []),
        )
        refused = self.act("refresh_qr", check=409)
        self.assertEqual(refused.json()["detail"], "项目未启用微信预览")

    def test_generating_and_stopping_check_the_role_and_the_run_id(self):
        self.enable()
        self.act("start_preview", client=self.member, check=403)
        self.act("stop_preview", client=self.member, check=403)
        refused = self.act("start_preview", target="prod", check=409)
        self.assertEqual(refused.json()["detail"], "未登记该构建目标")
        self.act("start_preview", target="stage", check=422)
        with patch.dict(os.environ, {"BUGPILOT_PREVIEW_ID": "copy-1"}):
            copy = self.act("start_preview", check=409)
            self.assertEqual(copy.json()["detail"], "隔离预览副本内不能生成微信预览")
        self.wake.reset_mock()
        started = self.act("start_preview", check=200).json()
        run_id = self.queued()
        self.assertEqual((started["status"], started["test_version"]), ("modified", ""))
        self.wake.assert_called_once()
        self.assertEqual(self.shown()["run_id"], run_id)
        # 旧页面：运行编号不符、或不带运行编号，都不能重建、刷码或停止别的运行。
        stale = self.act("start_preview", expected_run_id=run_id + 1, check=409)
        self.assertEqual(stale.json()["detail"], "预览运行已变化，请核对当前运行后重试")
        missing = self.act("start_preview", check=422)
        self.assertEqual(missing.json()["detail"], "请提供当前预览运行编号")
        stale = self.act("refresh_qr", expected_run_id=run_id, check=409)
        self.assertEqual(stale.json()["detail"], "状态已变更，当前操作不可用")
        self.act("refresh_qr", check=409)
        self.act("stop_preview", expected_run_id=run_id + 1, check=409)
        self.assertEqual(self.row(run_id)["result"], "queued")
        # 同目标重建：旧运行被替换。
        self.act("start_preview", expected_run_id=run_id, check=200)
        second = self.queued()
        self.assertGreater(second, run_id)
        self.assertEqual(self.row(run_id)["result"], "stopped")
        self.assertEqual(self.shown()["run_id"], second)
        # 冗余字段与状态不符的操作一律拒绝。
        self.act("stop_preview", target="test", expected_run_id=second, check=422)
        self.act("refresh_qr", target="test", expected_run_id=second, check=422)
        self.act("release", expected_run_id=second, check=422)
        self.act("release", version="1.0", check=409)
        closed = self.act("close", expected_run_id=second, check=409)
        self.assertEqual(closed.json()["detail"], "状态已变更，当前操作不可用")
        self.act("stop_preview", expected_run_id=second, check=200)
        self.assertEqual(self.row(second)["result"], "stopped")
        self.act("stop_preview", expected_run_id=second, check=409)
        self.act("stop_preview", check=409)
        self.wake.reset_mock()
        self.act("refresh_qr", check=409)
        self.wake.assert_not_called()

    def test_the_qr_endpoint_serves_only_this_issues_ready_preview(self):
        self.enable()
        run_id = self.ready()
        shown = self.shown()["wechat"]
        self.assertEqual(
            shown["qr_url"],
            f"/api/projects/P0001/bugs/{self.number}/previews/{run_id}/qr",
        )
        served = self.client.get(shown["qr_url"])
        for client in (self.client, self.member):
            response = client.get(shown["qr_url"])
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(
                response.headers["content-type"].split(";")[0], "image/png"
            )
            self.assertEqual(response.headers["cache-control"], "private, no-store")
            self.assertEqual(response.headers["x-content-type-options"], "nosniff")
            with Image.open(io.BytesIO(response.content)) as code:
                self.assertEqual(code.format, "PNG")
        stranger = self.enterContext(
            TestClient(create_app(), base_url="http://localhost")
        )
        self.assertEqual(stranger.get(shown["qr_url"]).status_code, 401)
        invite = self.client.post(
            "/api/projects/P0002/members", json={"name": "外人"}
        ).json()
        other = self.enterContext(TestClient(create_app(), base_url="http://127.0.0.1"))
        self.assertEqual(
            other.post("/api/login", json={"code": invite["code"]}).status_code, 200
        )
        self.assertIn(other.get(shown["qr_url"]).status_code, (403, 404))
        second = self.submit("另一个问题")
        for wrong in (
            f"/api/projects/P0001/bugs/{second}/previews/{run_id}/qr",
            f"/api/projects/P0002/bugs/{second}/previews/{run_id}/qr",
            f"/api/projects/P0001/bugs/{self.number}/previews/{run_id + 5}/qr",
        ):
            response = self.client.get(wrong)
            self.assertEqual(response.status_code, 404, wrong)
            # security.guard 对全部 /api 响应统一加的缓存与类型嗅探防护。
            self.assertEqual(response.headers["cache-control"], "private, no-store")
            self.assertEqual(response.headers["x-content-type-options"], "nosniff")
        # 只读独立普通文件：符号链接、硬链接和超限文件都不可用。
        path = wechat.qr_path(PID, run_id)
        data = path.read_bytes()
        saved = self.root / "saved.png"
        saved.write_bytes(data)
        for replaced in ("symlink", "hardlink", "oversized"):
            path.unlink()
            if replaced == "symlink":
                path.symlink_to(saved)
            elif replaced == "hardlink":
                os.link(saved, path)
            else:
                path.write_bytes(b"\x89PNG" + b"0" * (1024 * 1024 + 1))
            self.assertEqual(
                self.client.get(shown["qr_url"]).status_code, 404, replaced
            )
        path.unlink()
        path.write_bytes(data)
        self.assertEqual(self.client.get(shown["qr_url"]).status_code, 200)
        self.assertEqual(self.member.get(shown["qr_url"]).content, served.content)
        marker = path.parent / shared.MARKER
        genuine = marker.with_suffix(".saved")
        marker.rename(genuine)
        self.assertEqual(self.client.get(shown["qr_url"]).status_code, 404)
        marker.symlink_to(genuine)
        self.assertEqual(self.client.get(shown["qr_url"]).status_code, 404)
        genuine.replace(marker)
        # 同一文件经目录链接也不得读取。
        real_run = path.parent
        moved = real_run.with_name("moved-run")
        real_run.rename(moved)
        real_run.symlink_to(moved, target_is_directory=True)
        self.assertEqual(self.client.get(shown["qr_url"]).status_code, 404)
        real_run.unlink()
        moved.rename(real_run)
        self.assertEqual(self.client.get(shown["qr_url"]).content, served.content)
        # 停止后不再可读。
        self.act("stop_preview", expected_run_id=run_id, check=200)
        self.assertEqual(self.client.get(shown["qr_url"]).status_code, 404)

    def test_the_qr_endpoint_rechecks_an_external_access_identity(self):
        self.enable()
        self.ready()
        url = self.shown()["wechat"]["qr_url"]
        served = self.client.get(url)
        self.assertEqual(served.status_code, 200)
        invite = self.client.post(
            "/api/projects/P0001/members",
            json={"name": "外网测试员", "email": "tester@example.org"},
        ).json()
        cf = Cloudflare(
            team="test",
            aud="a" * 64,
            hostname="bugs.example.org",
            admin_email="admin@example.org",
        )
        with db.connect(write=True) as conn:
            db.save_setting(conn, "cloudflare", cf.model_dump_json())
        switched = self.client.patch("/api/projects/P0001", json={"access": "both"})
        self.assertEqual(switched.status_code, 200, switched.text)
        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        key_client = self.enterContext(patch("bugpilot.security.keys"))
        key_client.return_value.get_signing_key_from_jwt.return_value.key = (
            private_key.public_key()
        )
        outside = self.enterContext(
            TestClient(create_app("external"), base_url="https://" + cf.hostname)
        )
        claims = dict(
            email="tester@example.org",
            sub="test-id",
            iss="https://test.cloudflareaccess.com",
            iat=int(time.time()),
            exp=int(time.time()) + 300,
            aud=cf.aud,
        )

        def identity(**override):
            outside.headers["cf-access-jwt-assertion"] = jwt.encode(
                claims | override,
                private_key,
                algorithm="RS256",
                headers={"kid": "test"},
            )

        # 没有 Access 身份：连登录都不行，更读不到二维码。
        self.assertIn(outside.get(url).status_code, (401, 403))
        self.assertEqual(
            outside.post("/api/login", json={"code": invite["code"]}).status_code, 403
        )
        identity()
        self.assertEqual(
            outside.post("/api/login", json={"code": invite["code"]}).status_code, 200
        )
        response = outside.get(url)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.content, served.content)
        self.assertEqual(response.headers["cache-control"], "private, no-store")
        # 身份与登录会话不一致、过期或受众不符：都不放行。
        for wrong in ({"email": "stranger@example.org"}, {"exp": 1}, {"aud": "wrong"}):
            identity(**wrong)
            self.assertIn(outside.get(url).status_code, (403, 404), wrong)
        # 项目收回外网范围后，同一身份也读不到。
        identity()
        self.assertEqual(
            self.client.patch(
                "/api/projects/P0001", json={"access": "lan"}
            ).status_code,
            200,
        )
        self.assertEqual(outside.get(url).status_code, 404)

    def test_refresh_requests_are_queued_cooled_down_and_limited_by_role(self):
        self.enable()
        run_id = self.ready()
        fresh = self.act(
            "refresh_qr", client=self.member, expected_run_id=run_id, check=409
        )
        self.assertIn("不足 60 秒", fresh.text)
        self.backdate(run_id)
        self.act("refresh_qr", client=self.member, expected_run_id=run_id, check=200)
        self.assertTrue(self.shown()["wechat"]["qr_refreshing"])
        again = self.act(
            "refresh_qr", client=self.member, expected_run_id=run_id, check=409
        )
        self.assertIn("正在重新出码", again.text)
        self.act(
            "refresh_qr", client=self.member, expected_run_id=run_id + 1, check=409
        )
        self.execute()
        run, extra = self.state(run_id)
        self.assertEqual(
            (
                run["result"],
                extra["qr_count"],
                extra["qr_refreshing"],
                extra["qr_error"],
            ),
            ("ready", 2, 0, ""),
        )
        cooled = self.act(
            "refresh_qr", client=self.member, expected_run_id=run_id, check=409
        )
        self.assertIn("不足 60 秒", cooled.text)
        self.backdate(run_id)
        self.act("refresh_qr", client=self.member, expected_run_id=run_id, check=200)
        self.execute()
        # 正式构建只有管理员能生成、停止和刷码；二维码对全体项目成员可见。
        self.act("stop_preview", expected_run_id=run_id, check=200)
        other_key = self.root / "other.key"
        other_key.write_bytes(pem())
        self.configure(
            "--prod-script",
            "build:mp-weixin:prod",
            "--prod-appid",
            OTHER_APPID,
            "--prod-key",
            str(other_key),
        )
        prod = self.ready(target="prod")
        self.act("refresh_qr", client=self.member, expected_run_id=prod, check=403)
        shown = self.shown(self.member)["wechat"]
        self.assertEqual(
            (shown["target"], shown["appid"], shown["can_refresh"]),
            ("prod", OTHER_APPID, False),
        )
        self.assertEqual(self.member.get(shown["qr_url"]).status_code, 200)
        self.backdate(prod)
        self.act("refresh_qr", expected_run_id=prod, check=200)
        self.execute()
        self.assertEqual(self.state(prod)[1]["qr_count"], 2)

    def test_revoking_authorization_cancels_only_what_it_must(self):
        self.enable(wechat_auto_preview=True)
        second = self.submit("第二个问题")
        self.repair("second fix", number=second, round_no=2)
        with db.connect(write=True) as conn:
            auto = wechat.enqueue(
                conn, PID, self.number, target="test", origin="auto", actor="Worker"
            )
            manual = wechat.enqueue(
                conn, PID, second, target="test", origin="manual", actor="管理员"
            )
        off = self.client.patch(
            "/api/projects/P0001", json={"wechat_auto_preview": False}
        )
        self.assertEqual(off.status_code, 200, off.text)
        self.assertEqual(self.row(auto)["result"], "stopped")
        self.assertIn("已关闭修复后自动生成预览码", self.row(auto)["error"])
        self.assertEqual(self.row(manual)["result"], "queued")
        disabled = self.client.patch(
            "/api/projects/P0001", json={"wechat_enabled": False}
        )
        self.assertEqual(disabled.status_code, 200, disabled.text)
        self.assertEqual(self.row(manual)["result"], "stopped")
        self.assertIn("项目已停用微信预览", self.row(manual)["error"])
        self.assertEqual(self.detail()["preview"]["platforms"], [])
        self.act("start_preview", check=409)
        refused = self.client.patch(
            "/api/projects/P0001", json={"wechat_auto_preview": True}
        )
        self.assertEqual(refused.status_code, 409, refused.text)
        # 就绪的预览在关闭自动出码后仍可查看。
        self.enable(wechat_auto_preview=True)
        run_id = self.ready()
        kept = self.client.patch(
            "/api/projects/P0001", json={"wechat_auto_preview": False}
        )
        self.assertEqual(kept.status_code, 200, kept.text)
        self.assertEqual(
            (self.row(run_id)["result"], kept.json()["wechat"]["auto_preview"]),
            ("ready", False),
        )
        shown = self.shown(self.member)["wechat"]
        self.assertEqual(self.member.get(shown["qr_url"]).status_code, 200)

    def test_disabled_project_keeps_ready_preview_viewable_and_blocks_generation(self):
        self.enable()
        run_id = self.ready()
        off = self.client.patch("/api/projects/P0001", json={"wechat_enabled": False})
        self.assertEqual(off.status_code, 200, off.text)
        preview = self.detail(self.member)["preview"]
        shown = wechat_entry(preview)
        self.assertEqual(
            (shown["platform"], shown["enabled"], shown["status"], shown["run_id"]),
            ("wechat", False, "ready", run_id),
        )
        self.assertEqual(preview["acceptance_run_id"], run_id)
        self.assertEqual(
            shown["wechat"]["qr_url"],
            f"/api/projects/P0001/bugs/{self.number}/previews/{run_id}/qr",
        )
        self.assertFalse(shown["wechat"]["can_refresh"])
        self.assertEqual(self.member.get(shown["wechat"]["qr_url"]).status_code, 200)
        # 停用后不能生成、重建或刷码，且不改变现有就绪运行。
        for fields in ({}, {"target": "test"}):
            refused = self.act(
                "start_preview", expected_run_id=run_id, check=409, **fields
            )
            self.assertEqual(refused.json()["detail"], "项目未启用微信预览")
        refused = self.act(
            "refresh_qr", client=self.member, expected_run_id=run_id, check=409
        )
        self.assertIn("项目已停用微信预览", refused.text)
        stale = self.act("stop_preview", expected_run_id=run_id + 1, check=409)
        self.assertEqual(stale.json()["detail"], "预览运行已变化，请核对当前运行后重试")
        self.assertEqual(
            (self.row(run_id)["result"], self.state(run_id)[1]["robot"]),
            ("ready", 30),
        )
        # 停止仍可用：清理产物并保留时间线。
        self.act("stop_preview", expected_run_id=run_id, check=200)
        run, extra = self.state(run_id)
        self.assertEqual(
            (run["result"], extra["qr_refreshing"]),
            ("stopped", 0),
        )
        self.assertFalse(wechat.run_dir(PID, run_id).exists())
        self.assertEqual(self.client.get(shown["wechat"]["qr_url"]).status_code, 404)
        self.assertIn("已停止", " ".join(self.events()))
        # 停用且没有就绪的预览：这一端不再出现在详情里。
        self.assertEqual(self.detail()["preview"]["platforms"], [])

    def test_disabled_project_close_binds_old_page_merges_and_wakes_slot(self):
        self.enable(auto_merge=True)
        run_id = self.ready()
        # 另一项目共享同一 AppID：其运行在槽位占用期间排队。
        self.cli(
            "wechat",
            "set",
            "--project",
            "P0002",
            "--test-script",
            "build:mp-weixin:test",
            "--test-appid",
            APPID,
            "--test-key",
            str(self.key),
        )
        enabled = self.client.patch(
            "/api/projects/P0002", json={"wechat_enabled": True}
        )
        self.assertEqual(enabled.status_code, 200, enabled.text)
        created = self.client.post(
            "/api/projects/P0002/bugs", json={"description": "另一个问题"}
        )
        self.assertEqual(created.status_code, 200, created.text)
        other = created.json()["number"]
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE bugs SET status='modified', test_version='' "
                "WHERE project_id='P0002' AND number=?",
                (other,),
            )
            conn.execute(
                "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,"
                "summary,tests,branch,commits) VALUES('P0002',?,'finished','modified',?,0,"
                "'已修复','[]',?,?)",
                (
                    other,
                    db.now(),
                    "bugpilot/bug-P0002-1",
                    json.dumps([f"other-repo: {'a' * 40}"]),
                ),
            )
        started = self.client.post(
            f"/api/projects/P0002/bugs/{other}/transition",
            json={"action": "start_preview"},
        )
        self.assertEqual(started.status_code, 200, started.text)
        with db.connect() as conn:
            other_run = conn.execute(
                "SELECT id FROM runs WHERE project_id='P0002' AND number=? AND stage='wechat'",
                (other,),
            ).fetchone()[0]
        off = self.client.patch("/api/projects/P0001", json={"wechat_enabled": False})
        self.assertEqual(off.status_code, 200, off.text)
        preview = self.detail()["preview"]
        shown = wechat_entry(preview)
        self.assertEqual(
            (shown["platform"], shown["status"], shown["enabled"]),
            ("wechat", "ready", False),
        )
        self.assertEqual(
            (preview["acceptance_run_id"], preview["merge_on_close"]),
            (run_id, True),
        )
        for action in ("close", "reopen"):
            stale = self.act(
                action, client=self.member, expected_run_id=run_id + 1, check=409
            )
            self.assertEqual(
                stale.json()["detail"], "复测版本已变化，请重新核对问题详情"
            )
        self.assertEqual(
            (self.row(run_id)["result"], self.state(run_id)[1]["robot"]),
            ("ready", 30),
        )
        # 关闭事务先排入合并，再停止预览；存在其他排队运行时唤醒执行器。
        from bugpilot import operations

        original = operations.stop_wechat
        seen = []

        def record_stop(ctx, pid, number, rid, outcome):
            merge = ctx.conn.execute(
                "SELECT result FROM runs WHERE project_id=? AND number=? AND stage='merge'",
                (pid, number),
            ).fetchone()
            run = ctx.conn.execute(
                "SELECT result FROM runs WHERE id=?", (rid,)
            ).fetchone()
            seen.append((merge["result"], run["result"], outcome))
            original(ctx, pid, number, rid, outcome)

        self.wake.reset_mock()
        with (
            patch.object(operations, "stop_wechat", record_stop),
            patch("bugpilot.worker.wake_merges") as wake_merge,
        ):
            closed = self.act(
                "close", client=self.member, expected_run_id=run_id, check=200
            )
        wake_merge.assert_called_once()
        self.assertEqual(seen, [("queued", "stopped", "已关闭")])
        self.assertEqual(
            (closed.json()["status"], closed.json()["test_version"]),
            ("closed", f"微信预览 #{run_id}"),
        )
        run, extra = self.state(run_id)
        self.assertEqual((run["result"], extra["qr_refreshing"]), ("stopped", 0))
        self.assertFalse(wechat.run_dir(PID, run_id).exists())
        self.wake.assert_called_once()
        self.assertEqual(wechat._next(), wechat.Task("build", other_run))
        with db.connect() as conn:
            merge = conn.execute(
                "SELECT result,branch,commits FROM runs WHERE project_id=? AND number=? "
                "AND stage='merge'",
                (PID, self.number),
            ).fetchone()
        self.assertEqual(merge["result"], "queued")
        self.assertEqual(merge["branch"], BRANCH)
        self.assertTrue(any("已关闭" in text for text in self.events()))
        self.assertTrue(any("本地合并运行" in text for text in self.events()))

    def test_disabled_project_reopen_stops_preview_without_merging(self):
        self.enable(auto_merge=True)
        run_id = self.ready()
        off = self.client.patch("/api/projects/P0001", json={"wechat_enabled": False})
        self.assertEqual(off.status_code, 200, off.text)
        preview = self.detail()["preview"]
        self.assertEqual(
            (wechat_entry(preview)["platform"], preview["acceptance_run_id"]),
            ("wechat", run_id),
        )
        stale = self.act(
            "reopen", client=self.member, expected_run_id=run_id + 1, check=409
        )
        self.assertEqual(stale.json()["detail"], "复测版本已变化，请重新核对问题详情")
        self.assertEqual(
            (self.row(run_id)["result"], self.state(run_id)[1]["robot"]),
            ("ready", 30),
        )
        reopened = self.act(
            "reopen", client=self.member, expected_run_id=run_id, check=200
        )
        self.assertEqual(
            (reopened.json()["status"], reopened.json()["test_version"]),
            ("pending", ""),
        )
        run, extra = self.state(run_id)
        self.assertEqual((run["result"], extra["qr_refreshing"]), ("stopped", 0))
        self.assertFalse(wechat.run_dir(PID, run_id).exists())
        with db.connect() as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM runs WHERE project_id=? AND number=? AND stage='merge'",
                    (PID, self.number),
                ).fetchone()[0],
                0,
            )
        self.assertIn("已打回", self.events()[-2])
        self.assertEqual(self.detail()["preview"]["platforms"], [])

    def test_an_enabled_project_refuses_more_repositories_and_deletion_while_busy(self):
        self.enable()
        both = [str(self.repo), str(self.root / "other-repo")]
        refused = self.client.patch("/api/projects/P0001", json={"repo_paths": both})
        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertIn("已启用微信预览的项目不能新增关联仓库", refused.text)
        with self.assertRaisesRegex(ValueError, "已启用微信预览的项目不能新增关联仓库"):
            projects.register(
                self.repo,
                [self.root / "other-repo"],
                allow_model_data=True,
                allow_shared_repo=True,
            )
        with db.connect() as conn:
            stored = conn.execute(
                "SELECT repos FROM projects WHERE id=?", (PID,)
            ).fetchone()[0]
        self.assertEqual(len(json.loads(stored)), 1)
        self.act("start_preview", check=200)
        queued = self.queued()
        refused = self.client.delete("/api/projects/P0001")
        self.assertEqual(refused.status_code, 409, refused.text)
        self.act("stop_preview", expected_run_id=queued, check=200)
        run_id = self.ready()
        cache = wechat.cache_dir(PID)
        cache.mkdir(parents=True, exist_ok=True)
        removed = self.client.delete("/api/projects/P0001")
        self.assertEqual(removed.status_code, 200, removed.text)
        with db.connect() as conn:
            for table in ("runs", "events", "bugs", "members"):
                self.assertEqual(
                    conn.execute(
                        f"SELECT count(*) FROM {table} WHERE project_id=?", (PID,)
                    ).fetchone()[0],
                    0,
                    table,
                )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM wechat_runs").fetchone()[0], 0
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM wechat_configs").fetchone()[0], 0
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM projects").fetchone()[0], 1
            )
        self.assertFalse(wechat.run_dir(PID, run_id).parent.exists())
        self.assertFalse(wechat.key_path(PID, APPID).parent.exists())
        self.assertFalse(cache.exists())
        # 业务仓库零改动：工作区干净，基线分支没有动过。
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        self.assertEqual(
            git(self.repo, "rev-parse", "HEAD"), git(self.repo, "rev-parse", "main")
        )


class InstallerTest(WechatCase):
    """安装器与微信执行器互斥：升级前只读检查，停止与卸载先标记再等执行器。"""

    def test_an_old_database_counts_as_idle_and_a_busy_one_blocks_the_upgrade(self):
        legacy = self.root / "legacy"
        legacy.mkdir()
        self.assertEqual(install.wechat_busy(legacy), [])
        sqlite3.connect(legacy / "bugpilot.sqlite3").close()
        self.assertEqual(install.wechat_busy(legacy), [])
        root = self.root / "data"
        self.assertEqual(install.wechat_busy(root), [])
        self.enable()
        ready = self.ready()
        self.assertEqual(install.wechat_busy(root), [])
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE wechat_runs SET qr_refreshing=1 WHERE run_id=?", (ready,)
            )
        self.assertEqual(install.wechat_busy(root), [ready])
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE wechat_runs SET qr_refreshing=0 WHERE run_id=?", (ready,)
            )
        self.act("stop_preview", expected_run_id=ready, check=200)
        self.act("start_preview", check=200)
        queued = self.queued()
        self.assertEqual(install.wechat_busy(root), [queued])
        self.assertIn(
            "src/bugpilot/previews/miniprogram-ci/package-lock.json", install.REQUIRED
        )

    def test_stop_marks_unfinished_tasks_and_waits_for_the_executor(self):
        root = self.root / "data"
        self.enable()
        self.act("start_preview", check=200)
        queued = self.queued()
        install.stop_wechat(root)
        self.assertEqual(self.row(queued)["result"], "stopped")
        self.assertIn("服务停止，本轮未完成", self.row(queued)["error"])
        with wechat._lock() as held:
            self.assertTrue(held)
            with patch.object(install, "WECHAT_STOP_SECONDS", 0.2):
                with self.assertRaises(install.InstallError):
                    install.stop_wechat(root)
        install.stop_wechat(root)


class BoundaryTest(WechatCase):
    """Edges the main flows lean on: authorization racing with coding, the single executor,
    heartbeats, old pages, unbound acceptance and log limits."""

    def test_hosted_keys_must_stay_private_single_link_files(self):
        hosted = wechat.key_path(PID, APPID)
        original = hosted.read_bytes()
        self.assertTrue(wechat.key_ok(hosted))
        hosted.chmod(0o644)
        self.assertFalse(wechat.key_ok(hosted))
        self.assertIn(
            "私钥： 缺失或不可用", self.cli("wechat", "show", "--project", PID)
        )
        hosted.chmod(0o600)
        link = self.root / "hardlinked.key"
        os.link(hosted, link)
        self.assertFalse(wechat.key_ok(hosted))
        link.unlink()
        hosted.write_bytes(b"not a pem\n")
        self.assertFalse(wechat.key_ok(hosted))
        hosted.write_bytes(original)
        self.assertTrue(wechat.key_ok(hosted))
        # 占位模式不要求私钥；真实出码时不可用的私钥会阻止启用。
        hosted.chmod(0o644)
        self.cli("wechat", "placeholder", "off")
        self.fake_tool()
        refused = self.client.patch(
            "/api/projects/P0001", json={"wechat_enabled": True}
        )
        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertIn("缺少可用的代码上传私钥", refused.text)
        hosted.chmod(0o600)
        self.enable()

    def test_authorization_revoked_while_coding_never_reaches_ready(self):
        self.enable()
        self.start()
        run_id = self.queued()
        original = Executor._code

        def code(executor, row, run, log, timeout):
            png = original(executor, row, run, log, timeout)
            with db.connect(write=True) as conn:
                conn.execute(
                    "UPDATE wechat_configs SET enabled=0 WHERE project_id=?", (PID,)
                )
            return png

        with patch.object(Executor, "_code", code):
            self.execute()
        run, extra = self.state(run_id)
        self.assertEqual((run["result"], extra["ready_slot"]), ("stopped", 0))
        self.assertIn("就绪复核未通过", run["error"])
        self.assertFalse(wechat.run_dir(PID, run_id).exists())
        self.assertEqual(self.detail()["bug"]["status"], "modified")
        self.assertEqual(self.detail()["bug"]["test_version"], "")

    def test_authorization_revoked_during_a_step_cancels_it(self):
        self.enable()
        self.start()
        run_id = self.queued()
        results = []

        def executor():
            with (
                patch.object(wechat.signal, "signal"),
                self.step_override("依赖安装", "setTimeout(() => {}, 60000)"),
            ):
                results.append(wechat.run())

        thread = threading.Thread(target=executor)
        thread.start()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not wechat._lock_state().get("child"):
            time.sleep(0.1)
        child = wechat._lock_state()["child"]
        self.assertTrue(shared.pid_exists(child))
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE wechat_configs SET enabled=0 WHERE project_id=?", (PID,)
            )
        thread.join(timeout=30)
        self.assertFalse(thread.is_alive())
        self.assertEqual(results, [0])
        run, extra = self.state(run_id)
        self.assertEqual((run["result"], extra["ready_slot"]), ("stopped", 0))
        self.assertIn("已取消", run["error"])
        self.assertFalse(wechat.run_dir(PID, run_id).exists())
        self.assertFalse(shared.pid_exists(child))

    def test_revocation_stops_the_coding_child_before_the_stub_sends(self):
        self.cli("wechat", "placeholder", "off")
        self.fake_tool(
            {
                "beforeSendDelay": 15_000,
                "image": base64.b64encode(self.image("PNG")).decode(),
            }
        )
        self.enable()
        self.start()
        run_id = self.queued()
        results = []

        def executor():
            with (
                patch.object(wechat.signal, "signal"),
                self.step_override("依赖安装", FAKE_NPM_CI),
            ):
                results.append(wechat.run())

        thread = threading.Thread(target=executor)
        thread.start()
        try:
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline and "BEFORE_SEND" not in self.log(run_id):
                time.sleep(0.1)
            self.assertIn("BEFORE_SEND", self.log(run_id))
            child = wechat._lock_state()["child"]
            self.assertTrue(shared.pid_exists(child))
            self.assertEqual(self.row(run_id)["result"], "uploading")
        finally:
            with db.connect(write=True) as conn:
                conn.execute(
                    "UPDATE wechat_configs SET enabled=0 WHERE project_id=?", (PID,)
                )
            thread.join(timeout=30)

        self.assertFalse(thread.is_alive())
        self.assertEqual(results, [0])
        run, extra = self.state(run_id)
        self.assertEqual((run["result"], extra["ready_slot"]), ("stopped", 0))
        self.assertIn("出码已取消", run["error"])
        self.assertNotIn("RECORD ", self.log(run_id))
        self.assertFalse(shared.pid_exists(child))
        self.assertFalse(wechat.run_dir(PID, run_id).exists())
        self.assertEqual(self.detail()["bug"]["status"], "modified")
        self.assertEqual(self.detail()["bug"]["test_version"], "")

    def test_a_second_executor_exits_and_waits_for_the_lock(self):
        self.enable()
        with wechat._lock() as held:
            self.assertTrue(held)
            # 占位开关与执行器互斥：没有活动运行时，持锁本身就让切换等待。
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = cli.main(["wechat", "placeholder", "off"])
            self.assertEqual(code, 1)
            self.assertIn("微信预览执行器正在运行", err.getvalue())
            self.assertTrue(wechat.placeholder())
            self.start()
            run_id = self.queued()
            # 第二个执行器拿不到锁：立即退出，不认领、不改动。
            self.assertEqual(wechat.run(), 0)
            self.assertFalse(wechat.tick())
            self.assertEqual(self.row(run_id)["result"], "queued")
        self.execute()
        self.assertEqual(self.row(run_id)["result"], "ready")

    def test_an_old_heartbeat_or_a_busy_worker_lock_changes_nothing(self):
        self.enable()
        self.start()
        run_id = self.queued()
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE runs SET heartbeat=? WHERE id=?",
                (int(time.time()) - 86400 * 40, run_id),
            )
        # 每分钟唤醒先做微信恢复/唤醒，再尝试 worker.lock：锁被占用也不影响。
        with (db.home() / "worker.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(
                worker, "claim", side_effect=AssertionError("不应领取修复任务")
            ):
                self.assertEqual(worker.run(scheduled=True), [])
        self.assertEqual(self.row(run_id)["result"], "queued")
        self.execute()
        # 一个月前的心跳不会被当成过期强杀。
        self.assertEqual(self.row(run_id)["result"], "ready", self.log(run_id))

    def test_repository_changes_and_reregistration_wait_for_wechat_runs(self):
        self.enable()
        self.start()
        queued = self.queued()
        with db.connect() as conn:
            for action in ("变更关联仓库", "删除项目", "重新登记"):
                with self.assertRaises(ValueError) as raised:
                    projects.ensure_idle(conn, PID, action)
                self.assertIn(
                    f"项目有进行中的微信预览任务，请结束后再{action}",
                    str(raised.exception),
                )
        self.act("stop_preview", expected_run_id=queued, check=200)
        run_id = self.ready()
        with db.connect() as conn:
            projects.ensure_idle(conn, PID)
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE wechat_runs SET qr_refreshing=1 WHERE run_id=?", (run_id,)
            )
        with db.connect() as conn:
            with self.assertRaises(ValueError):
                projects.ensure_idle(conn, PID)

    def test_preview_copies_carry_no_wechat_runs_or_configuration(self):
        self.enable()
        run_id = self.ready()
        home = self.root / "copy-home"
        preview.clone_database(
            db.home(), home, self.root / "control", PID, run_id, self.root / "snap"
        )
        conn = self.enterContext(
            contextlib.closing(sqlite3.connect(home / "bugpilot.sqlite3"))
        )
        self.assertEqual(
            conn.execute("SELECT count(*) FROM runs WHERE stage='wechat'").fetchone()[
                0
            ],
            0,
        )
        self.assertEqual(
            conn.execute("SELECT count(*) FROM wechat_runs").fetchone()[0], 0
        )
        self.assertEqual(
            conn.execute("SELECT count(*) FROM wechat_configs").fetchone()[0], 0
        )
        self.assertEqual(
            conn.execute("SELECT count(*) FROM runs WHERE id=?", (run_id,)).fetchone()[
                0
            ],
            0,
        )
        with patch.dict(os.environ, {"BUGPILOT_PREVIEW_ID": "copy"}):
            refused = self.act("start_preview", expected_run_id=run_id, check=409)
            self.assertEqual(refused.json()["detail"], "隔离预览副本内不能生成微信预览")
        self.assertEqual(wechat.run(), 0)
        with db.connect() as conn:
            self.assertIsNone(wechat.enqueue_auto(conn, PID, self.number))

    def test_old_pages_cannot_close_or_reopen_a_wechat_acceptance(self):
        self.enable()
        run_id = self.ready()
        for action in ("close", "reopen"):
            stale = self.act(
                action, client=self.member, expected_run_id=run_id + 1, check=409
            )
            self.assertEqual(
                stale.json()["detail"], "复测版本已变化，请重新核对问题详情"
            )
        self.assertEqual(self.row(run_id)["result"], "ready")
        # 不带字段的旧客户端维持原行为。
        legacy = self.act("close", client=self.member, check=200)
        self.assertEqual(
            (legacy.json()["status"], legacy.json()["test_version"]),
            ("closed", f"微信预览 #{run_id}"),
        )
        self.assertEqual(self.row(run_id)["result"], "stopped")

    def test_closing_without_a_bound_acceptance_updates_the_status_but_never_merges(
        self,
    ):
        self.enable(auto_merge=True)
        run_id = self.ready()
        self.repair("a newer fix", round_no=2)
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE bugs SET status='retest', test_version=? WHERE number=?",
                (f"微信预览 #{run_id}", self.number),
            )
        self.assertEqual(self.detail()["preview"].get("acceptance_run_id"), None)
        stale = self.act("close", client=self.member, expected_run_id=run_id, check=409)
        self.assertIn("复测版本已变化", stale.json()["detail"])
        with patch("bugpilot.worker.wake_merges") as wake_merge:
            closed = self.act(
                "close", client=self.member, expected_run_id=None, check=200
            )
        self.assertEqual(closed.json()["status"], "closed")
        wake_merge.assert_not_called()
        self.assertEqual(self.row(run_id)["result"], "stopped")
        self.assertTrue(any("未自动合入" in text for text in self.events()))
        with db.connect() as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM runs WHERE project_id=? AND number=? AND stage='merge'",
                    (PID, self.number),
                ).fetchone()[0],
                0,
            )

    def test_disabling_only_auto_preview_does_not_cancel_manual_refresh_of_its_code(
        self,
    ):
        self.enable(wechat_auto_preview=True)
        with db.connect(write=True) as conn:
            run_id = wechat.enqueue_auto(conn, PID, self.number)
        self.assertIsNotNone(run_id)
        self.execute()
        self.backdate(run_id)
        self.act("refresh_qr", expected_run_id=run_id, check=200)
        off = self.client.patch(
            "/api/projects/P0001", json={"wechat_auto_preview": False}
        )
        self.assertEqual(off.status_code, 200, off.text)
        self.assertTrue(self.state(run_id)[1]["qr_refreshing"])
        self.execute()
        run, extra = self.state(run_id)
        self.assertEqual(
            (run["result"], extra["robot"], extra["qr_count"]), ("ready", 30, 2)
        )

    def test_disabling_wechat_while_refresh_finishes_never_replaces_the_old_code(self):
        self.enable()
        run_id = self.ready()
        path = wechat.qr_path(PID, run_id)
        old = path.read_bytes()
        self.backdate(run_id)
        self.act("refresh_qr", expected_run_id=run_id, check=200)

        def revoke(*args):
            off = self.client.patch(
                "/api/projects/P0001", json={"wechat_enabled": False}
            )
            self.assertEqual(off.status_code, 200, off.text)
            return self.image("PNG", width=32)

        with patch.object(Executor, "_code", side_effect=revoke):
            self.execute()
        run, extra = self.state(run_id)
        self.assertEqual(
            (run["result"], extra["robot"], extra["qr_count"]), ("ready", 30, 1)
        )
        self.assertFalse(extra["qr_refreshing"])
        self.assertEqual(path.read_bytes(), old)

    def test_a_late_refresh_result_cannot_touch_a_replaced_run(self):
        self.enable()
        run_id = self.ready()
        self.backdate(run_id)
        self.act("refresh_qr", expected_run_id=run_id, check=200)
        self.assertTrue(self.state(run_id)[1]["qr_refreshing"])
        # 刷码执行期间旧运行被新运行替换：迟到的刷码结果无处可写。
        self.start(target="test", run_id=run_id)
        newer = self.queued()
        Executor().refresh(run_id)
        Executor()._refresh_error(run_id, "迟到的失败")
        old, extra = self.state(run_id)
        self.assertEqual(
            (old["result"], extra["qr_count"], extra["qr_error"]), ("stopped", 1, "")
        )
        self.assertNotIn("迟到的失败", " ".join(self.events()))
        self.assertEqual(self.state(newer)[1]["qr_count"], 0)
        self.assertEqual(self.shown()["run_id"], newer)

    def test_a_failed_refresh_also_starts_the_cooldown(self):
        self.enable()
        run_id = self.ready()
        self.backdate(run_id)
        with patch.object(Executor, "_code", side_effect=PreviewError("出码失败")):
            self.act("refresh_qr", expected_run_id=run_id, check=200)
            self.execute()
        again = self.act("refresh_qr", expected_run_id=run_id, check=409)
        self.assertIn("不足 60 秒", again.text)
        self.assertEqual(self.state(run_id)[1]["qr_error"], "出码失败")

    def test_run_logs_refuse_hard_links_before_appending(self):
        original = self.root / "unrelated"
        original.write_bytes(b"original")
        path = self.root / "build.log"
        os.link(original, path)
        with self.assertRaises(OSError):
            with shared.RunLog(path) as log:
                log.write(b"build\n")
        self.assertEqual(original.read_bytes(), b"original")

    def test_run_logs_filter_credentials_across_arbitrary_pipe_chunks(self):
        path = self.root / "build.log"
        data = (
            "准备编译 npm run build\n"
            "-----BEGIN PRIVATE KEY-----\nprivate-material\n-----END PRIVATE KEY-----\n"
            "Cookie: session=private-cookie\n"
            "https://example.test/?token=private-token\n"
            "sk-" + "a" * 32 + "\n"
            "编译结束\n"
            "Authorization: Bearer private-example"
        ).encode()
        with shared.RunLog(path) as log:
            for byte in data:
                log.write(bytes([byte]))
        saved = path.read_text()
        self.assertNotIn("private-", saved)
        self.assertNotIn("sk-", saved)
        self.assertIn("准备编译 npm run build", saved)
        self.assertIn("编译结束", saved)

    def test_run_logs_bound_unterminated_lines_and_resume_at_the_next_line(self):
        path = self.root / "build.log"
        with shared.RunLog(path) as log:
            log.write(b"Authorization: " + b"x" * 65536)
            log.write(b"private-tail")
            log.write(b"\nnext step\n")
        self.assertNotIn(b"private-tail", path.read_bytes())
        self.assertIn(b"next step\n", path.read_bytes())
        with shared.RunLog(self.root / "short.log", limit=100) as log:
            log.write(b"x" * 200)
        self.assertTrue(
            (self.root / "short.log").read_bytes().endswith(shared.LOG_TRUNCATED)
        )

    def test_discarding_a_long_line_does_not_lose_a_split_key_header(self):
        path = self.root / "build.log"
        with shared.RunLog(path) as log:
            log.write(b"x" * 65537)
            log.write(b"-----BEGIN RSA PRI")
            log.write(
                b"VATE KEY-----\nfixture-body\n-----END RSA PRIVATE KEY-----\nnext step\n"
            )
            log.write(b"y" * 65537 + b"-----BEGIN PRIVATE KEY-----\n")
            log.write(b"second-body\n-----END PRIVATE KEY-----\nfinished\n")
        data = path.read_bytes()
        self.assertNotIn(b"fixture-body", data)
        self.assertNotIn(b"second-body", data)
        self.assertIn(b"next step", data)
        self.assertIn(b"finished", data)
        self.assertLess(len(data), 512)

    def test_run_logs_stop_at_the_size_limit_with_a_marker(self):
        path = self.root / "limited.log"
        with shared.RunLog(path, wechat._keys(), limit=2000) as log:
            for index in range(100):
                log.write(b"x" * 99 + b"\n")
        data = path.read_bytes()
        self.assertLessEqual(len(data), 2000 + len(shared.LOG_TRUNCATED))
        self.assertTrue(data.endswith(shared.LOG_TRUNCATED))
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_qr_images_become_small_static_png_without_metadata(self):
        info = PngImagePlugin.PngInfo()
        info.add_text("Comment", "internal note")
        stream = io.BytesIO()
        image = Image.new("RGB", (64, 64), (255, 255, 255))
        image.save(stream, "PNG", pnginfo=info)
        clean = shared.qr_png(stream.getvalue())
        with Image.open(io.BytesIO(clean)) as result:
            self.assertEqual((result.format, result.size), ("PNG", (64, 64)))
            self.assertNotIn("Comment", result.info)
        with Image.open(io.BytesIO(shared.qr_png(self.image("JPEG")))) as result:
            self.assertEqual(result.format, "PNG")
        frames = [image, Image.new("RGB", (64, 64), (0, 0, 0))]
        stream = io.BytesIO()
        frames[0].save(
            stream, "PNG", save_all=True, append_images=frames[1:], duration=100
        )
        animated = stream.getvalue()
        self.image("PNG", width=2049)
        cases = (
            (b"", "二维码输出缺失或超过大小上限"),
            (b"x" * (2 * 1024 * 1024 + 1), "二维码输出缺失或超过大小上限"),
            (b"not an image", "二维码不是有效的 PNG 或 JPEG 图片"),
            (self.image("GIF"), "二维码不是有效的 PNG 或 JPEG 图片"),
            (animated, "二维码不是尺寸合规的静态图片"),
            (self.image("PNG", width=2049), "二维码不是尺寸合规的静态图片"),
        )
        for data, message in cases:
            with (
                self.subTest(size=len(data)),
                self.assertRaises(PreviewError) as raised,
            ):
                shared.qr_png(data)
            self.assertEqual(str(raised.exception), message)
        wide = io.BytesIO()
        Image.new("RGB", (2001, 2001), (255, 255, 255)).save(wide, "PNG")
        with self.assertRaises(PreviewError) as raised:
            shared.qr_png(wide.getvalue())
        self.assertEqual(str(raised.exception), "二维码不是尺寸合规的静态图片")
        self.assertEqual(
            shared.qr_png(self.image("PNG", width=2048))[:8], b"\x89PNG\r\n\x1a\n"
        )

    def test_unexpected_permission_error_writes_scrubbed_diagnostic_without_leaking_key(
        self,
    ):
        self.enable()
        self.start()
        run_id = self.queued()
        secret_body = self.key.read_text().strip().splitlines()[1]
        leaked = (
            f"denied {wechat.key_path(PID, APPID)} under {Path.home()} "
            f"-----BEGIN PRIVATE KEY-----\n{secret_body}\n-----END PRIVATE KEY-----"
        )
        with patch.object(
            Executor,
            "_pipeline",
            side_effect=PermissionError(errno.EPERM, leaked),
        ):
            self.assertEqual(wechat.run(), 0)
        run, _ = self.state(run_id)
        self.assertEqual(run["result"], "failed")
        self.assertEqual(
            run["error"], "本机执行异常（PermissionError），请查看 bugpilot log"
        )
        text = self.log(run_id)
        self.assertIn("== 异常诊断", text)
        self.assertIn("PermissionError", text)
        self.assertIn("EPERM", text)
        self.assertIn("bugpilot/previews/wechat.py", text)
        self.assertNotIn(secret_body, text)
        self.assertNotIn("PRIVATE KEY", text)
        self.assertNotIn(str(wechat._keys()), text)
        self.assertNotIn(str(Path.home()), text)

    def test_prepare_run_failure_does_not_strand_building_run_and_logs_diagnostic(self):
        self.enable()
        self.start()
        run_id = self.queued()
        with patch.object(
            shared,
            "prepare_run",
            side_effect=PermissionError(errno.EPERM, "cannot mkdir"),
        ):
            self.assertEqual(wechat.run(), 0)
        run, _ = self.state(run_id)
        self.assertEqual(run["result"], "failed")
        self.assertEqual(
            run["error"], "本机执行异常（PermissionError），请查看 bugpilot log"
        )
        text = self.log(run_id)
        self.assertIn("== 异常诊断", text)
        self.assertIn("PermissionError", text)
        self.assertIn("EPERM", text)

    def test_refresh_catches_isolation_and_subprocess_errors_and_logs_diagnostic(self):
        self.enable()
        run_id = self.ready()
        before_qr = wechat.read_qr(PID, run_id)
        for exc, expected_name in (
            (isolation.IsolationError("sandbox denied"), "IsolationError"),
            (subprocess.SubprocessError("pipe broken"), "SubprocessError"),
        ):
            with self.subTest(exc=expected_name):
                self.backdate(run_id)
                requested = self.client.post(
                    self.transition,
                    json={"action": "refresh_qr", "expected_run_id": run_id},
                )
                self.assertEqual(requested.status_code, 200, requested.text)
                with patch.object(shared, "run_logged", side_effect=exc):
                    self.assertEqual(wechat.run(), 0)
                run, detail = self.state(run_id)
                self.assertEqual(run["result"], "ready")
                self.assertEqual(detail["qr_refreshing"], 0)
                self.assertIn(expected_name, detail["qr_error"])
                self.assertEqual(wechat.read_qr(PID, run_id), before_qr)
                text = self.log(run_id)
                self.assertIn("== 异常诊断", text)
                self.assertIn(expected_name, text)

    def test_run_log_write_diagnostic_appends_on_same_fd_after_truncation_limit(self):
        path = self.root / "truncated-diag.log"
        secret_body = self.key.read_text().strip().splitlines()[1]
        with shared.RunLog(path, wechat._keys(), limit=2000) as log:
            for _ in range(100):
                log.write(b"x" * 99 + b"\n")
            self.assertTrue(log.truncated)
            self.assertIsNotNone(log.handle)
            log.write(b"SHOULD_BE_DROPPED\n")
            log.write_diagnostic(
                f"== 异常诊断 [code] ==\n类型: PermissionError (errno=1 EPERM)\n"
                f"路径: {wechat.key_path(PID, APPID)} {Path.home()}\n"
                f"-----BEGIN PRIVATE KEY-----\n{secret_body}\n-----END PRIVATE KEY-----\n"
            )
            # Budget is capped at DIAG_LIMIT so runaway diagnostics stay bounded.
            log.write_diagnostic("D" * (shared.DIAG_LIMIT * 2))
        data = path.read_bytes()
        text = data.decode("utf-8", "replace")
        self.assertIn(shared.LOG_TRUNCATED.decode(), text)
        self.assertNotIn("SHOULD_BE_DROPPED", text)
        self.assertIn("== 异常诊断 [code] ==", text)
        self.assertIn("PermissionError (errno=1 EPERM)", text)
        self.assertNotIn(secret_body, text)
        self.assertNotIn("PRIVATE KEY", text)
        self.assertNotIn(str(wechat._keys()), text)
        self.assertNotIn(str(Path.home()), text)
        self.assertLessEqual(
            len(data), 2000 + len(shared.LOG_TRUNCATED) + shared.DIAG_LIMIT
        )


class MonorepoWechatTest(WechatCase):
    """Open-source monorepo capabilities: workspaces, safe .npmrc, --dir, --restore,
    --build-network, packOptions.include and --watch path filtering."""

    def test_workspaces_safe_npmrc_and_pack_options_include(self):
        snap = self.root / "ws-snap"
        (snap / "apps/client").mkdir(parents=True)
        (snap / "package.json").write_text(
            json.dumps(
                {
                    "name": "mono",
                    "workspaces": ["apps/client"],
                    "scripts": {"build:mp-weixin": "echo ok"},
                }
            )
        )
        (snap / "package-lock.json").write_text(
            json.dumps(
                {
                    "lockfileVersion": 3,
                    "packages": {
                        "": {"workspaces": ["apps/client"]},
                        "apps/client": {"name": "@mono/client"},
                        "node_modules/@mono/client": {
                            "resolved": "apps/client",
                            "link": True,
                        },
                        "node_modules/leftpad": {
                            "resolved": "https://registry.npmjs.org/leftpad/-/leftpad-1.3.0.tgz"
                        },
                    },
                }
            )
        )
        (snap / ".npmrc").write_text("# comment\nsave-exact=true\nengine-strict=true\n")
        wechat._manifest(snap, "build:mp-weixin")

        # 危险 .npmrc 键或变量插值一律拒绝
        for bad in (
            "//registry.npmjs.org/:_authToken=secret\n",
            "script-shell=/bin/sh\n",
            "save-exact=${EVIL}\n",
        ):
            (snap / ".npmrc").write_text(bad)
            with self.assertRaisesRegex(
                PreviewError, "快照含包管理器配置或钩子 .npmrc"
            ):
                wechat._manifest(snap, "build:mp-weixin")
        (snap / ".npmrc").write_text("save-exact=true\n")

        # 越界 workspace link 拒绝
        (snap / "package-lock.json").write_text(
            json.dumps(
                {
                    "lockfileVersion": 3,
                    "packages": {
                        "node_modules/@mono/evil": {
                            "resolved": "../other-repo",
                            "link": True,
                        }
                    },
                }
            )
        )
        with self.assertRaisesRegex(PreviewError, "不支持本地路径依赖"):
            wechat._manifest(snap, "build:mp-weixin")

        # packOptions.include 保留包内合法规则，丢弃越界规则
        raw = json.dumps(
            {
                "appid": APPID,
                "compileType": "miniprogram",
                "libVersion": "3.15.2",
                "setting": {"minified": True},
                "packOptions": {
                    "ignore": [{"type": "folder", "value": "tests"}],
                    "include": [
                        {"type": "file", "value": "timezone-data/zones.js"},
                        {"type": "file", "value": "../secret.json"},
                    ],
                },
            }
        ).encode()
        cleaned = json.loads(wechat._project_config(raw, APPID))
        self.assertEqual(
            cleaned["packOptions"]["include"],
            [{"type": "file", "value": "timezone-data/zones.js"}],
        )

        # 子包控制面文件始终受保护；启用挂回或联网编译时 scripts/ 同样受保护
        for rel in (
            "apps/client/package.json",
            "apps/client/vite.config.ts",
        ):
            self.assertTrue(wechat._is_control(rel), rel)
        self.assertFalse(wechat._is_control("scripts/build.mjs"))
        self.assertTrue(wechat._is_control("scripts/build.mjs", strict_scripts=True))
        self.assertFalse(wechat._is_control("apps/client/src/pages/home.vue"))

    def test_restore_build_network_dir_and_watch_filter(self):
        # 准备被忽略文件与子目录工程结构
        (self.repo / ".gitignore").write_text("client_config_test.json\n")
        (self.repo / "client_config_test.json").write_text('{"env":"test"}')
        (self.repo / "apps/client").mkdir(parents=True)
        (self.repo / "apps/client/package.json").write_text(
            json.dumps(
                {
                    "name": "sub",
                    "scripts": {"build:sub": "node ../../scripts/build.mjs"},
                }
            )
        )
        git(self.repo, "add", ".gitignore", "apps/client/package.json")
        git(self.repo, "commit", "-q", "-m", "add ignore and subdir")

        # 未被忽略的文件不能挂回
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            code = cli.main(
                [
                    "wechat",
                    "set",
                    "--project",
                    PID,
                    "--test-script",
                    "build:mp-weixin:test",
                    "--test-appid",
                    APPID,
                    "--restore",
                    "package.json",
                ]
            )
        self.assertEqual(code, 1)
        self.assertIn("挂回的路径不存在，或没有被 Git 忽略", err.getvalue())

        # 登记 --dir 校验基线子目录 package.json
        out = self.cli(
            "wechat",
            "set",
            "--project",
            PID,
            "--dir",
            "apps/client",
            "--test-script",
            "build:sub",
            "--test-dist",
            "dist/build/mp-weixin",
            "--test-appid",
            APPID,
            "--restore",
            "client_config_test.json",
            "--build-network",
            "https",
            "--watch",
            "apps/client",
            "--watch",
            "contracts",
        )
        self.assertIn("工程目录：apps/client", out)
        self.assertIn("挂回路径：client_config_test.json", out)
        self.assertIn("编译网络：https", out)
        self.assertIn("监听路径：apps/client、contracts", out)

        proj = self.client.get(f"/api/projects/{PID}").json()["wechat"]
        self.assertEqual(proj["project_dir"], "apps/client")
        self.assertEqual(proj["restore"], ["client_config_test.json"])
        self.assertEqual(proj["build_network"], "https")
        self.assertEqual(proj["watch"], ["apps/client", "contracts"])

        # 恢复为根工程以测试 watch 过滤与执行器挂回时机
        self.cli(
            "wechat",
            "set",
            "--project",
            PID,
            "--test-script",
            "build:mp-weixin:test",
            "--test-dist",
            "dist/build/mp-weixin",
            "--test-appid",
            APPID,
            "--restore",
            "client_config_test.json",
            "--build-network",
            "https",
            "--watch",
            "apps/client",
        )
        self.enable(wechat_auto_preview=True)

        # 当前修复只改了 src/pages/index/...，不命中 apps/client -> 自动出码跳过，不入队
        with db.connect(write=True) as conn:
            skipped = wechat.enqueue_auto(conn, PID, self.number)
        self.assertIsNone(skipped)
        self.assertIn("已跳过微信自动出码", " ".join(self.events()))

        # 手动生成不受 --watch 限制，且安装阶段看不到挂回文件、编译阶段可读且使用 https 策略
        seen: list[tuple[str, bool, bool]] = []

        def fake_step(executor, name, argv, cwd, env, profile, log, timeout):
            restored_exists = (cwd / "client_config_test.json").exists()
            has_https = '(allow network-outbound (remote ip "*:443"))' in profile
            seen.append((name, restored_exists, has_https))
            if name != "依赖安装":
                self.assertEqual(
                    (cwd / "client_config_test.json").read_text(), '{"env":"test"}'
                )
                out_dir = cwd / "dist/build/mp-weixin"
                out_dir.mkdir(parents=True, exist_ok=True)
                (out_dir / "app.json").write_text(
                    json.dumps({"pages": ["pages/index/index"]})
                )
                (out_dir / "project.config.json").write_text(
                    json.dumps(
                        {
                            "appid": APPID,
                            "compileType": "miniprogram",
                            "setting": {"minified": True},
                        }
                    )
                )

        self.start(target="test")
        run_id = self.queued()
        with patch.object(Executor, "_step", fake_step):
            self.execute()
        self.assertEqual(
            seen,
            [("依赖安装", False, True), ("受控联网编译", True, True)],
        )
        self.assertEqual(self.state(run_id)[0]["result"], "ready")

    def test_version_only_package_json_update_passes_wechat_control_plane(self):
        self.enable()
        pkg = json.loads((self.repo / "package.json").read_text())
        pkg["version"] = "1.0.1"
        self.repair(
            "bump app version only",
            extra={"package.json": json.dumps(pkg, indent=2) + "\n"},
        )
        self.start()
        run_id = self.queued()
        self.execute()
        self.assertEqual(self.state(run_id)[0]["result"], "ready")
