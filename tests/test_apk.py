"""发布复测附安装包：上传校验、随发布入库、替换与移除、下载与二维码、清理和命令行登记。

全部使用临时数据根与临时 Git 仓库。校验用的 aapt2 与 java 由两个脚本顶替，它们同样在
断网沙箱里运行；脚本带一个探针：能读到数据根里的数据库就直接失败，所以任何一次上传成功
都证明沙箱生效。不访问网络，也不消耗模型额度。"""

import hashlib
import io
import json
import os
import socket
import subprocess
import threading
import time
import unittest
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import httpx
import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from bugpilot import db, notify, projects
from bugpilot.api import create_app
from bugpilot.previews import android
from bugpilot.previews.shared import PreviewError
from test_build_preview import PACKAGE, BuildCase
from test_wechat_preview import PID, cli

CERT = "ab" * 32
OTHER_CERT = "cd" * 32
UPLOAD = f"/api/projects/{PID}/apk"
OTHER_PROJECT = "P0002"


def package(
    name="com.example.app",
    code="100",
    version="0.1.0-debug",
    label="示例应用（调试）",
    cert=CERT,
    signed=True,
    size=0,
):
    """A stand-in package: its identity rides on the first line, the rest is padding."""
    head = f"BUGPILOT-APK|{name}|{code}|{version}|{label}|{cert}|{int(signed)}".encode()
    return head + b"\n" + os.urandom(max(size - len(head) - 1, 0))


def aapt2_stand_in(probe: Path) -> str:
    """aapt2 的替身：第一行是身份；探针文件读得到，说明沙箱没生效。"""
    return r"""#!/bin/sh
apk="$3"
if cat "__PROBE__" >/dev/null 2>&1; then exit 3; fi
head -n 1 "$apk" | awk -F'|' '
  $1 == "BUGPILOT-APK" {
    q = sprintf("%c", 39)
    printf "package: name=%s%s%s versionCode=%s%s%s versionName=%s%s%s\n", q, $2, q, q, $3, q, q, $4, q
    printf "application-label:%s%s%s\n", q, $5, q
    found = 1
  }
  END { exit !found }' || { echo "no manifest" >&2; exit 1; }
""".replace("__PROBE__", str(probe))


JAVA = r"""#!/bin/sh
# java -jar apksigner.jar verify --print-certs 的替身：没签名的包不通过。
apk="$6"
head -n 1 "$apk" | awk -F'|' '
  $1 == "BUGPILOT-APK" && $7 == "1" {
    printf "Signer #1 certificate DN: CN=stand-in\n"
    printf "Signer #1 certificate SHA-256 digest: %s\n", $6
    ok = 1
  }
  END { exit !ok }' || { echo "DOES NOT VERIFY" >&2; exit 1; }
"""


class ApkCase(BuildCase):
    """The two-platform fixture with the package verifier replaced by scripted tools."""

    def setUp(self):
        super().setUp()
        tools = self.root / "sdk" / "build-tools" / "9.9.9"
        (tools / "lib").mkdir(parents=True)
        java = self.root / "java" / "bin"
        java.mkdir(parents=True)
        self.database = self.root / "data" / "bugpilot.sqlite3"
        self.assertTrue(self.database.is_file())
        self.aapt2 = tools / "aapt2"
        self.jar = tools / "lib" / "apksigner.jar"
        self.java = java / "java"
        self.aapt2.write_text(aapt2_stand_in(self.database))
        self.java.write_text(JAVA)
        self.jar.write_text("")
        for tool in (self.aapt2, self.java):
            tool.chmod(0o755)
        self.enterContext(
            patch.object(
                android, "tools", return_value=(self.aapt2, self.jar, self.java)
            )
        )
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE build_configs SET cert_sha256=? WHERE project_id=?", (CERT, PID)
            )

    def upload(self, data=None, client=None, check=200, pid=PID):
        response = (client or self.client).post(
            f"/api/projects/{pid}/apk",
            content=package() if data is None else data,
            headers={"Content-Type": "application/octet-stream"},
        )
        self.assertEqual(response.status_code, check, response.text)
        return response

    def publish(self, token=None, version="0.1.0-debug 构建 3", check=200):
        fields = {
            "action": "release",
            "expected_revision": self.detail()["preview"]["revision"],
            "version": version,
        }
        if token:
            fields["apk"] = token
        response = self.client.post(self.transition, json=fields)
        self.assertEqual(response.status_code, check, response.text)
        return response

    def released(self, data=None, version="0.1.0-debug 构建 3"):
        """Upload and publish; returns (token, run id) of the package still offered."""
        token = self.upload(data).json()["token"]
        self.publish(token, version)
        with db.connect() as conn:
            run_id = conn.execute(
                "SELECT a.run_id FROM apks a JOIN runs r ON r.id=a.run_id "
                "WHERE r.project_id=? AND r.number=? AND a.removed_at=''",
                (PID, self.number),
            ).fetchone()[0]
        return token, run_id

    def files(self):
        return sorted(path.name for path in android.root().iterdir())

    def event_texts(self):
        with db.connect() as conn:
            return [
                row[0]
                for row in conn.execute(
                    "SELECT text FROM events WHERE project_id=? AND number=? ORDER BY id",
                    (PID, self.number),
                )
            ]


class UploadTest(ApkCase):
    def test_an_upload_is_verified_and_staged_and_never_kept_for_a_member(self):
        # 比普通写请求的 200 KB 上限大，证明这条路径被单独放行。
        data = package(size=300_000)
        response = self.upload(data)
        self.assertEqual(response.headers["content-type"], "application/json")
        info = response.json()
        self.assertEqual(
            info,
            {
                "token": info["token"],
                "package_name": PACKAGE,
                "version_name": "0.1.0-debug",
                "version_code": 100,
                "label": "示例应用（调试）",
                "size": 300_000,
                "sha256": hashlib.sha256(data).hexdigest(),
            },
        )
        self.assertRegex(info["token"], r"^[A-Za-z0-9_-]{22,24}$")
        staged = android.staged_path(info["token"])
        self.assertEqual(staged.stat().st_size, 300_000)
        self.assertEqual(staged.stat().st_mode & 0o777, 0o600)
        self.assertEqual(staged.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.files(), [staged.name])
        with db.connect() as conn:
            row = conn.execute("SELECT * FROM apk_uploads").fetchone()
        self.assertEqual((row["project_id"], row["user_id"]), (PID, 1))
        self.assertTrue(row["created_at"])
        # 成员不能上传，另一个没登记的项目也不能。
        self.upload(package(), client=self.member, check=403)
        self.assertEqual(
            self.member.post(
                f"/api/projects/{OTHER_PROJECT}/apk", content=package()
            ).status_code,
            403,
        )
        self.upload(pid=OTHER_PROJECT, check=409)
        self.upload(b"", check=422)

    def test_a_package_that_fails_verification_is_not_kept(self):
        for data, reason in (
            (package(name="com.example.other"), "包名不符：安装包是 com.example.other"),
            (package(cert=OTHER_CERT), "签名证书与登记的不一致"),
            (package(signed=False), "签名校验未通过"),
            (b"PK\x03\x04" + os.urandom(500), "不是有效的 Android 安装包"),
        ):
            with self.subTest(reason=reason):
                response = self.upload(data, check=422)
                self.assertIn(reason, response.json()["detail"])
                self.assertEqual(self.files(), [])
                with db.connect() as conn:
                    self.assertEqual(
                        conn.execute("SELECT COUNT(*) FROM apk_uploads").fetchone()[0],
                        0,
                    )

    def test_a_registration_without_a_fingerprint_refuses_every_package(self):
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE build_configs SET cert_sha256='' WHERE project_id=?", (PID,)
            )
        response = self.upload(check=422)
        self.assertIn("未登记签名证书指纹", response.json()["detail"])
        self.assertEqual(self.files(), [])

    def test_an_upload_over_the_limit_is_cut_off_and_dropped(self):
        with patch.object(android, "MAX_APK", 1024):
            self.upload(package(size=4096), check=413)
        self.assertEqual(self.files(), [])

    def test_staged_uploads_can_be_dropped_and_expire_after_a_day(self):
        token = self.upload().json()["token"]
        old = self.upload(package(version="0.0.9")).json()["token"]
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE apk_uploads SET created_at=? WHERE token=?",
                (
                    (datetime.now(UTC) - timedelta(hours=25)).isoformat(
                        timespec="milliseconds"
                    ),
                    old,
                ),
            )
        self.assertEqual(len(self.files()), 2)
        # 成员不能删；下一次上传顺手清掉过期的那份，以及回滚或中断留下的文件
        # （没有行的暂存、过期的半截上传），刚开始的上传不动。
        self.assertEqual(self.member.delete(f"{UPLOAD}/{token}").status_code, 403)
        android.staged_path("orphan").write_bytes(b"left behind")
        stale = android.root() / "upload-stale.part"
        fresh = android.root() / "upload-fresh.part"
        for path in (stale, fresh):
            path.write_bytes(b"part")
        ago = time.time() - android.STAGED_SECONDS - 60
        os.utime(stale, (ago, ago))
        kept = self.upload(package(version="0.2.0")).json()["token"]
        self.assertEqual(
            self.files(),
            [
                *sorted(android.staged_path(item).name for item in (token, kept)),
                fresh.name,
            ],
        )
        fresh.unlink()
        self.assertEqual(
            self.client.delete(f"{UPLOAD}/{token}").json(), {"removed": True}
        )
        self.assertEqual(
            self.client.delete(f"{UPLOAD}/{token}").json(), {"removed": False}
        )
        self.assertEqual(
            self.client.delete(f"{UPLOAD}/{'z' * 22}").json(), {"removed": False}
        )
        self.assertEqual(self.files(), [android.staged_path(kept).name])

    def test_the_verifier_runs_in_a_sandbox_that_cannot_read_what_is_denied(self):
        # 不加沙箱直接跑替身：读得到数据库就以 3 退出，证明探针本身有效。
        done = subprocess.run(
            [str(self.aapt2), "dump", "badging", str(self.database)],
            capture_output=True,
            check=False,
        )
        self.assertEqual(done.returncode, 3)
        # 样例放在自己的目录里：校验只放行它所在的目录，不会连带放行别处。
        sample = self.root / "sample" / "sample.apk"
        sample.parent.mkdir()
        sample.write_bytes(package())
        # 探针换成业务仓库：随 repos 传进去的目录，沙箱里读不到，校验照常完成。
        self.aapt2.write_text(aapt2_stand_in(self.repo / "package.json"))
        self.assertEqual(android.inspect(sample, [str(self.repo)])["certs"], {CERT})
        # 没登记的目录读得到：替身以 3 退出，被当作无效安装包拒绝。
        self.aapt2.write_text(aapt2_stand_in(self.root / "other-repo" / "package.json"))
        with self.assertRaisesRegex(android.PreviewError, "不是有效的 Android 安装包"):
            android.inspect(sample, [str(self.repo)])
        self.assertEqual(self.files(), [])

    def test_missing_tools_stop_the_upload_instead_of_skipping_the_check(self):
        with patch.object(
            android, "tools", side_effect=android.PreviewError("缺少校验安装包的工具")
        ):
            self.upload(check=422)
        self.assertEqual(self.files(), [])


class ServiceTest(ApkCase):
    def test_verification_does_not_hold_up_other_requests(self):
        # 替身工具先睡 3 秒：上传在线程里等它，服务照常回答别的请求。
        self.aapt2.write_text(
            aapt2_stand_in(self.database).replace(
                "#!/bin/sh\n", "#!/bin/sh\nsleep 3\n", 1
            )
        )
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        self.addCleanup(listener.close)
        server = uvicorn.Server(
            uvicorn.Config(create_app(), log_level="critical", access_log=False)
        )
        serving = threading.Thread(
            target=server.run, kwargs={"sockets": [listener]}, daemon=True
        )
        serving.start()

        def stop():
            # 先等服务线程自己关掉监听套接字， cleanup 再关一次会报无效的描述符。
            server.should_exit = True
            serving.join(timeout=5)

        self.addCleanup(stop)
        for _ in range(400):
            if server.started:
                break
            time.sleep(0.025)
        self.assertTrue(server.started, "验收服务器启动失败")
        http = self.enterContext(
            httpx.Client(base_url=f"http://127.0.0.1:{listener.getsockname()[1]}")
        )
        self.assertEqual(
            http.post("/api/login", json={"code": db.admin_identity()[1]}).status_code,
            200,
        )
        answers = []
        sending = threading.Thread(
            target=lambda: answers.append(http.post(UPLOAD, content=package()))
        )
        sending.start()
        time.sleep(1)
        started = time.monotonic()
        page = http.get(f"/api/projects/{PID}/bugs/{self.number}")
        waited = time.monotonic() - started
        sending.join()
        self.assertEqual(
            (page.status_code, answers[0].status_code),
            (200, 200),
            answers[0].text[:200],
        )
        self.assertLess(waited, 1.5, f"校验期间别的请求等了 {waited:.1f} 秒")


class ReleaseTest(ApkCase):
    def test_a_release_with_a_package_is_one_transaction(self):
        data = package()
        token = self.upload(data).json()["token"]
        notices = []
        with patch.object(
            notify,
            "enqueue",
            side_effect=lambda conn, event, pid, number, **fields: (
                notices.append((event, fields.get("detail"))) or 0
            ),
        ):
            response = self.publish(token)
        # 通知里说明附了安装包；时间线同样记一笔。
        self.assertIn(
            ("bug.released", "测试版本 0.1.0-debug 构建 3，附 Android 安装包"), notices
        )
        bug = response.json()
        self.assertEqual(
            (bug["status"], bug["test_version"]), ("retest", "0.1.0-debug 构建 3")
        )
        detail = self.detail()
        entry = self.entry()
        self.assertEqual(
            (entry["status"], entry["run_id"], entry["android"]["source"]),
            ("ready", detail["preview"]["acceptance_run_id"], "upload"),
        )
        self.assertEqual(detail["preview"]["acceptance_platform"], "release")
        run_id = entry["run_id"]
        info = entry["android"]
        self.assertEqual(info["label"], "示例应用（调试）")
        self.assertEqual(info["version_name"], "0.1.0-debug")
        self.assertEqual(info["version_code"], 100)
        self.assertEqual(info["size"], len(data))
        self.assertEqual(info["sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(info["package_name"], PACKAGE)
        self.assertEqual(info["cert_sha256"], CERT)
        self.assertTrue(info["ready_at"])
        self.assertEqual(info["download_url"], f"/api/projects/{PID}/runs/{run_id}/apk")
        self.assertEqual(
            info["qr_url"], f"/api/projects/{PID}/runs/{run_id}/apk/qr.png"
        )
        # 发布记录带着安装包，暂存文件挪到了发布记录名下。
        self.assertEqual(
            [
                (run["stage"], run["apk"])
                for run in detail["runs"]
                if run["id"] == run_id
            ],
            [("release", True)],
        )
        self.assertFalse(
            any(run["apk"] for run in detail["runs"] if run["id"] != run_id)
        )
        self.assertEqual(self.files(), [android.apk_path(run_id).name])
        self.assertEqual(android.apk_path(run_id).stat().st_mode & 0o777, 0o600)
        with db.connect() as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM apk_uploads").fetchone()[0], 0
            )
            row = conn.execute("SELECT * FROM apks").fetchone()
            self.assertEqual((row["run_id"], row["removed_at"]), (run_id, ""))
        self.assertIn(
            "提供测试版本 0.1.0-debug 构建 3，等待复测，附安装包",
            self.event_texts()[-1],
        )
        # 确认关闭时以这条发布为验收。
        closed = self.act("close", expected_run_id=run_id, check=200).json()
        self.assertEqual(closed["status"], "closed")

    def test_a_release_without_a_package_is_unchanged(self):
        self.publish()
        detail = self.detail()
        self.assertEqual(self.entry()["status"], "idle")
        self.assertEqual(
            [run["apk"] for run in detail["runs"]], [False] * len(detail["runs"])
        )
        self.assertEqual(self.files(), [])

    def test_unknown_tokens_and_unregistered_projects_are_refused(self):
        unknown = "z" * 22
        self.publish(unknown, check=409)
        self.assertEqual(self.detail()["bug"]["status"], "modified")
        self.assertEqual(
            self.client.post(
                self.transition,
                json={
                    "action": "release",
                    "expected_revision": self.detail()["preview"]["revision"],
                    "version": "x",
                    "apk": unknown,
                },
            ).json()["detail"],
            "上传的安装包已失效，请重新上传",
        )
        with db.connect(write=True) as conn:
            conn.execute("DELETE FROM build_configs WHERE project_id=?", (PID,))
        self.upload(check=409)
        self.assertEqual(
            self.client.post(
                self.transition,
                json={
                    "action": "release",
                    "expected_revision": self.detail()["preview"]["revision"],
                    "version": "x",
                    "apk": unknown,
                },
            ).status_code,
            409,
        )
        # 其他动作不带安装包。
        self.assertEqual(
            self.client.post(
                self.transition, json={"action": "more", "text": "补充", "apk": unknown}
            ).status_code,
            422,
        )

    def test_releasing_again_keeps_only_the_new_package(self):
        # 发布复测只从已修改出发：上一份安装包先被移除，第二份才有地方挂。
        _, first = self.released(package(version="0.1.0"), version="第一版")
        self.act("stop_preview", platform="android", expected_run_id=first, check=200)
        second = self.released(package(version="0.2.0"), version="第二版")[1]
        entry = self.entry()
        self.assertEqual(
            (entry["android"]["version_name"], entry["run_id"]), ("0.2.0", second)
        )
        self.assertEqual(self.files(), [android.apk_path(second).name])
        with db.connect() as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT removed_at<>'' FROM apks WHERE run_id=?", (first,)
                ).fetchone()[0],
                1,
            )
        self.assertEqual(self.detail()["bug"]["test_version"], "第二版")

    def test_replacing_the_package_is_one_release_from_retest(self):
        _, first = self.released(package(version="0.1.0"), version="第一版")
        data = package(version="0.2.0")
        token = self.upload(data).json()["token"]
        bug = self.publish(token, "第二版").json()
        self.assertEqual((bug["status"], bug["test_version"]), ("retest", "第二版"))
        entry = self.entry()
        self.assertEqual(
            (entry["status"], entry["android"]["version_name"]), ("ready", "0.2.0")
        )
        self.assertEqual(entry["android"]["sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(self.files(), [android.apk_path(entry["run_id"]).name])
        with db.connect() as conn:
            old = conn.execute(
                "SELECT r.result, a.removed_at<>'' FROM runs r JOIN apks a ON a.run_id=r.id "
                "WHERE r.id=?",
                (first,),
            ).fetchone()
        self.assertEqual(tuple(old), ("stopped", 1))
        self.assertTrue(
            any("0.1.0" in text and "已替换" in text for text in self.event_texts())
        )
        # 微信预览已就绪时照样替换：微信不受影响，验收仍是新的发布。
        self.seed("wechat", "ready")
        wechat = self.entry("wechat")["run_id"]
        self.publish(self.upload(package(version="0.3.0")).json()["token"], "第三版")
        self.assertEqual(
            (self.entry("wechat")["run_id"], self.entry("wechat")["status"]),
            (wechat, "ready"),
        )
        self.assertEqual(self.entry()["android"]["version_name"], "0.3.0")
        detail = self.detail()
        self.assertEqual(
            (detail["bug"]["test_version"], detail["preview"]["acceptance_run_id"]),
            ("第三版", self.entry()["run_id"]),
        )
        self.act("close", expected_run_id=self.entry()["run_id"], check=200)

    def test_replacing_waits_for_a_working_platform_and_needs_an_uploaded_package(self):
        self.released()
        token = self.upload().json()["token"]
        working = self.seed("wechat", "building")
        refused = self.act("release", version="1.0", apk=token, check=409)
        self.assertEqual(refused.json()["detail"], "请先停止当前隔离预览")
        self.assertEqual(self.entry()["android"]["version_name"], "0.1.0-debug")
        # 待复测下只有文字测试版本、或只有微信就绪时，带包的发布同样不可用。
        self.act(
            "stop_preview",
            platform="android",
            expected_run_id=self.entry()["run_id"],
            check=200,
        )
        self.act("stop_preview", platform="wechat", expected_run_id=working, check=200)
        self.publish()
        refused = self.publish(token, "x", check=409)
        self.assertEqual(refused.json()["detail"], "状态已变更，当前操作不可用")
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE bugs SET status='modified', test_version='' WHERE number=?",
                (self.number,),
            )
        self.seed("wechat", "ready")
        refused = self.publish(token, "x", check=409)
        self.assertEqual(refused.json()["detail"], "状态已变更，当前操作不可用")
        self.assertEqual(self.files(), [android.staged_path(token).name])

    def test_a_release_waits_for_a_build_like_any_release_and_keeps_the_upload(self):
        token = self.upload().json()["token"]
        for state, detail in (
            ("queued", "请先停止当前隔离预览"),
            ("ready", "状态已变更，当前操作不可用"),
        ):
            with self.subTest(state=state):
                built = self.seed("android", state, step="pack")
                refused = self.act("release", version="1.0", apk=token, check=409)
                self.assertEqual(refused.json()["detail"], detail)
                # 被拒不丢暂存的上传：停掉这一端之后，同一份直接发布。
                self.assertEqual(self.files(), [android.staged_path(token).name])
                self.act(
                    "stop_preview", platform="android", expected_run_id=built, check=200
                )
                self.publish(token, "1.0")
                entry = self.entry()
                self.assertEqual(
                    (entry["status"], entry["android"]["source"]), ("ready", "upload")
                )
                self.assertEqual(self.files(), [android.apk_path(entry["run_id"]).name])
                self.act(
                    "stop_preview",
                    platform="android",
                    expected_run_id=entry["run_id"],
                    check=200,
                )
                token = self.upload().json()["token"]

    def test_a_later_round_needs_the_earlier_package_removed_first(self):
        _, run_id = self.released()
        token = self.upload(package(version="0.2.0")).json()["token"]
        self.repair("another fix", round_no=2)
        bug = self.detail()["bug"]
        self.assertEqual((bug["status"], bug["test_version"]), ("modified", ""))
        # 上一轮的安装包仍在提供，发布要先把它移除。
        self.assertEqual(self.entry()["status"], "ready")
        refused = self.act("release", version="1.1", apk=token, check=409)
        self.assertEqual(refused.json()["detail"], "请先停止当前隔离预览")
        self.act("stop_preview", platform="android", expected_run_id=run_id, check=200)
        self.publish(token, "1.1")
        entry = self.entry()
        self.assertEqual(entry["android"]["version_name"], "0.2.0")
        self.assertEqual(self.files(), [android.apk_path(entry["run_id"]).name])

    def test_removing_the_package_voids_its_release(self):
        _, run_id = self.released()
        path = android.apk_path(run_id)
        self.assertTrue(path.exists())
        response = self.act(
            "stop_preview", platform="android", expected_run_id=run_id + 100, check=409
        )
        self.assertEqual(
            response.json()["detail"], "预览运行已变化，请核对当前运行后重试"
        )
        self.act("stop_preview", platform="android", expected_run_id=run_id, check=200)
        bug = self.detail()
        self.assertEqual(
            (bug["bug"]["status"], bug["bug"]["test_version"]), ("modified", "")
        )
        entry = self.entry()
        self.assertEqual(
            (entry["status"], entry["android"]["source"]), ("stopped", "upload")
        )
        self.assertEqual(
            (entry["android"]["download_url"], entry["android"]["qr_url"]), ("", "")
        )
        self.assertFalse(path.exists())
        self.assertEqual(
            self.client.get(f"/api/projects/{PID}/runs/{run_id}/apk").status_code, 404
        )
        with db.connect() as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT result FROM runs WHERE id=?", (run_id,)
                ).fetchone()[0],
                "stopped",
            )
        self.assertTrue(any("已移除" in text for text in self.event_texts()))

    def test_removing_one_platform_keeps_the_other_ready(self):
        _, run_id = self.released()
        # 微信预览在带安装包的发布之后出码；移除安装包不影响到手的微信预览。
        self.seed("wechat", "ready")
        self.act("stop_preview", platform="android", expected_run_id=run_id, check=200)
        bug = self.detail()
        self.assertEqual(bug["bug"]["status"], "retest")
        self.assertRegex(bug["bug"]["test_version"], r"^微信预览 #\d+$")
        self.assertEqual(self.entry("wechat")["status"], "ready")

    def test_a_new_build_retires_the_uploaded_package(self):
        _, run_id = self.released()
        path = android.apk_path(run_id)
        self.act("start_preview", platform="android", expected_run_id=run_id, check=200)
        entry = self.entry()
        self.assertEqual(
            (entry["status"], entry["android"]["source"]), ("queued", "build")
        )
        self.assertFalse(path.exists())

    def test_close_and_reopen_delete_packages(self):
        for action in ("close", "reopen"):
            with self.subTest(action=action):
                _, run_id = self.released()
                path = android.apk_path(run_id)
                self.act(action, expected_run_id=run_id, check=200)
                self.assertFalse(path.exists())
                self.assertTrue(
                    any(
                        "安装包 0.1.0-debug" in text
                        and ("已关闭" in text or "已打回" in text)
                        for text in self.event_texts()
                    )
                )
                with db.connect(write=True) as conn:
                    conn.execute(
                        "UPDATE bugs SET status='modified', test_version='' WHERE number=?",
                        (self.number,),
                    )


class DownloadTest(ApkCase):
    def test_the_package_downloads_with_the_session_and_ranges(self):
        data = package(size=5000)
        _, run_id = self.released(data)
        url = f"/api/projects/{PID}/runs/{run_id}/apk"
        served = self.client.get(url)
        self.assertEqual(served.status_code, 200)
        self.assertEqual(served.content, data)
        self.assertEqual(
            served.headers["content-type"], "application/vnd.android.package-archive"
        )
        disposition = served.headers["content-disposition"]
        self.assertTrue(disposition.startswith("attachment;"), disposition)
        self.assertIn(".apk", disposition)
        self.assertIn("filename*=utf-8''", disposition)
        self.assertEqual(served.headers["cache-control"], "private, no-store")
        self.assertEqual(served.headers["content-length"], "5000")
        # 提报人也是项目成员；分段请求由文件响应处理。
        self.assertEqual(self.member.get(url).content, data)
        partial = self.member.get(url, headers={"Range": "bytes=10-19"})
        self.assertEqual(partial.status_code, 206)
        self.assertEqual(
            (partial.content, partial.headers["content-range"]),
            (data[10:20], "bytes 10-19/5000"),
        )
        # 没登录、别的项目的成员、别的运行都不行。
        stranger = self.enterContext(
            TestClient(create_app(), base_url="http://127.0.0.1")
        )
        self.assertEqual(stranger.get(url).status_code, 401)
        invite = self.client.post(
            f"/api/projects/{OTHER_PROJECT}/members", json={"name": "外人"}
        ).json()
        self.assertEqual(
            stranger.post("/api/login", json={"code": invite["code"]}).status_code, 200
        )
        self.assertEqual(stranger.get(url).status_code, 404)
        self.assertEqual(
            self.client.get(f"/api/projects/{PID}/runs/{run_id + 1}/apk").status_code,
            404,
        )
        # 移除之后不再提供；记录还在而文件不在时同样拒绝。
        self.act("stop_preview", platform="android", expected_run_id=run_id, check=200)
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_a_missing_file_is_not_served_even_while_the_record_says_ready(self):
        _, run_id = self.released()
        android.apk_path(run_id).unlink()
        self.assertEqual(
            self.client.get(f"/api/projects/{PID}/runs/{run_id}/apk").status_code, 404
        )

    def test_the_qr_code_points_at_the_issue_page_that_downloads_the_package(self):
        _, run_id = self.released()
        import qrcode

        seen = []
        original = qrcode.QRCode.add_data

        def spy(self, data):
            seen.append(data)
            return original(self, data)

        with patch.object(qrcode.QRCode, "add_data", spy):
            image = self.member.get(f"/api/projects/{PID}/runs/{run_id}/apk/qr.png")
        self.assertEqual(image.status_code, 200)
        self.assertEqual(image.headers["content-type"], "image/png")
        self.assertTrue(image.content.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(
            seen, [f"{self.project().url}/bugs/{self.number}?apk={run_id}"]
        )
        self.assertEqual(
            self.client.get(
                f"/api/projects/{PID}/runs/{run_id + 1}/apk/qr.png"
            ).status_code,
            404,
        )

    def test_deleting_the_project_removes_its_packages(self):
        _, run_id = self.released()
        staged = self.upload().json()["token"]
        paths = [android.apk_path(run_id), android.staged_path(staged)]
        self.assertTrue(all(path.exists() for path in paths))
        with db.connect(write=True) as conn:
            files = projects.remove(conn, PID)
        self.assertEqual(
            sorted(path.name for path in files if path.parent == android.root()),
            sorted(path.name for path in paths),
        )
        with db.connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM apks").fetchone()[0], 0)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM apk_uploads").fetchone()[0], 0
            )


def certificate():
    """A self-signed certificate in both encodings, as a registration reads it."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name(
        [x509.NameAttribute(x509.oid.NameOID.COMMON_NAME, "BugPilot 测试")]
    )
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    return (
        cert.public_bytes(serialization.Encoding.DER),
        cert.public_bytes(serialization.Encoding.PEM),
    )


class RegistrationTest(ApkCase):
    """`bugpilot android set/show/remove` on the fixture's second, single-repository project."""

    def command(self, *args):
        """One command line, as the entry point dispatches it; returns what it printed."""
        out = io.StringIO()
        with redirect_stdout(out):
            code = android.run_cli(cli.parser().parse_args(["android", *args]))
        self.assertEqual(code, 0)
        return out.getvalue()

    def register(self, *args):
        return self.command("set", "--project", OTHER_PROJECT, *args)

    def shown(self):
        return self.command("show", "--project", OTHER_PROJECT)

    def refused(self, *args):
        with self.assertRaises(PreviewError) as raised:
            self.command(*args)
        return str(raised.exception)

    def row(self):
        with db.connect() as conn:
            return conn.execute(
                "SELECT * FROM build_configs WHERE project_id=?", (OTHER_PROJECT,)
            ).fetchone()

    def write(self, data, name="signing.cer"):
        path = self.root / name
        path.write_bytes(data)
        return path

    def test_the_fingerprint_is_the_sha256_of_the_certificate(self):
        der, pem = certificate()
        digest = hashlib.sha256(der).hexdigest()
        self.assertEqual(android.fingerprint(self.write(der)), digest)
        self.assertEqual(android.fingerprint(self.write(pem)), digest)
        with self.assertRaisesRegex(android.PreviewError, "不是有效的证书文件"):
            android.fingerprint(self.write(b"not a certificate" * 8))
        with self.assertRaisesRegex(android.PreviewError, "读不到证书文件"):
            android.fingerprint(self.root / "missing.cer")

    def test_set_show_and_remove_register_the_package_identity(self):
        der, pem = certificate()
        digest = hashlib.sha256(der).hexdigest()
        out = self.register(
            "--package", "com.example.wallet", "--cert", str(self.write(pem))
        )
        self.assertIn(
            f"包名 com.example.wallet · 签名证书指纹 {digest[:16]}… · 未启用", out
        )
        self.assertNotIn(digest[16:], out)
        row = self.row()
        self.assertEqual(
            (row["package_name"], row["cert_sha256"]), ("com.example.wallet", digest)
        )
        self.assertEqual((row["enabled"], row["auto_build"]), (0, 0))
        # 网页上启用后再登记：只换身份，不动开关。
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE build_configs SET enabled=1 WHERE project_id=?",
                (OTHER_PROJECT,),
            )
        self.register("--package", "com.example.wallet2")
        self.assertIn("包名 com.example.wallet2", self.shown())
        self.assertIn("已启用", self.shown())
        self.assertEqual(self.row()["cert_sha256"], digest)
        # 上传按登记值校验：包名与签名都要对得上。
        self.upload(package(name="com.example.wallet2", cert=digest), pid=OTHER_PROJECT)
        self.upload(
            package(name="com.example.wallet2", cert=OTHER_CERT),
            pid=OTHER_PROJECT,
            check=422,
        )
        # 有进行中的构建，或仍有随发布提供的安装包时，不能删除登记。
        submitted = self.client.post(
            f"/api/projects/{OTHER_PROJECT}/bugs",
            json={"description": "另一个项目的问题"},
        )
        self.assertEqual(submitted.status_code, 200, submitted.text)
        with db.connect(write=True) as conn:
            run_id = conn.execute(
                "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,summary,"
                "tests,branch,commits) VALUES(?,?,'build','queued',?,0,'排队','[]','',?)",
                (OTHER_PROJECT, submitted.json()["number"], db.now(), json.dumps([])),
            ).lastrowid
            conn.execute(
                "INSERT INTO build_runs(run_id,platform,origin) VALUES(?,'android','manual')",
                (run_id,),
            )
        self.assertIn(
            "进行中的 Android 构建", self.refused("remove", "--project", OTHER_PROJECT)
        )
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE runs SET stage='release',result='released' WHERE id=?",
                (run_id,),
            )
            conn.execute(
                "INSERT INTO apks(run_id,size,sha256,package_name,version_name,version_code,"
                "label,cert_sha256,ready_at) VALUES(?,1,'x','com.example.wallet2','',0,'',?,?)",
                (run_id, digest, db.now()),
            )
        self.assertIn(
            "随发布提供的安装包", self.refused("remove", "--project", OTHER_PROJECT)
        )
        self.assertIn("包名 com.example.wallet2", self.shown())
        with db.connect(write=True) as conn:
            conn.execute("UPDATE apks SET removed_at='x' WHERE run_id=?", (run_id,))
        # 删除登记会清掉暂存的上传（上面那次通过校验的上传）。
        self.assertEqual(len(self.files()), 1)
        self.command("remove", "--project", OTHER_PROJECT)
        self.assertEqual(self.files(), [])
        self.assertIn("尚未登记", self.shown())
        self.assertIsNone(self.row())

    def test_identity_change_is_refused_while_an_upload_is_staged(self):
        der, _ = certificate()
        digest = hashlib.sha256(der).hexdigest()
        self.register("--package", "com.example.wallet", "--cert", str(self.write(der)))
        self.upload(package(name="com.example.wallet", cert=digest), pid=OTHER_PROJECT)
        self.assertIn(
            "不能修改包名或签名证书",
            self.refused(
                "set",
                "--project",
                OTHER_PROJECT,
                "--package",
                "com.example.wallet2",
            ),
        )
        self.assertEqual(self.row()["package_name"], "com.example.wallet")

    def test_identity_change_is_refused_for_active_builds_and_offered_packages(self):
        der, _ = certificate()
        digest = hashlib.sha256(der).hexdigest()
        self.register("--package", "com.example.wallet", "--cert", str(self.write(der)))
        submitted = self.client.post(
            f"/api/projects/{OTHER_PROJECT}/bugs",
            json={"description": "登记变体问题"},
        )
        self.assertEqual(submitted.status_code, 200, submitted.text)
        with db.connect(write=True) as conn:
            run_id = conn.execute(
                "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,summary,"
                "tests,branch,commits) VALUES(?,?,'build','queued',?,0,'排队','[]','',?)",
                (OTHER_PROJECT, submitted.json()["number"], db.now(), json.dumps([])),
            ).lastrowid
            conn.execute(
                "INSERT INTO build_runs(run_id,platform,origin) VALUES(?,'android','manual')",
                (run_id,),
            )
        for stage in ("build", "release"):
            with self.subTest(stage=stage):
                self.assertIn(
                    "不能修改包名或签名证书",
                    self.refused(
                        "set",
                        "--project",
                        OTHER_PROJECT,
                        "--package",
                        "com.example.wallet2",
                    ),
                )
                if stage == "build":
                    with db.connect(write=True) as conn:
                        conn.execute(
                            "UPDATE runs SET stage='release',result='released' WHERE id=?",
                            (run_id,),
                        )
                        conn.execute(
                            "INSERT INTO apks(run_id,size,sha256,package_name,version_name,"
                            "version_code,label,cert_sha256,ready_at) "
                            "VALUES(?,1,'x','com.example.wallet','',0,'',?,?)",
                            (run_id, digest, db.now()),
                        )
        with db.connect(write=True) as conn:
            conn.execute("UPDATE apks SET removed_at='x' WHERE run_id=?", (run_id,))
        self.register("--package", "com.example.wallet2")
        self.assertEqual(self.row()["package_name"], "com.example.wallet2")

    def test_bad_registrations_are_refused_and_keep_the_old_one(self):
        der, _ = certificate()
        self.register("--package", "com.example.wallet", "--cert", str(self.write(der)))
        for args, message in (
            (
                (
                    "--package",
                    "not a package",
                    "--cert",
                    str(self.write(der, "valid.cer")),
                ),
                "请提供有效的包名",
            ),
            (
                (
                    "--package",
                    "com.example.other",
                    "--cert",
                    str(self.root / "missing.cer"),
                ),
                "读不到证书文件",
            ),
            (
                (
                    "--package",
                    "com.example.other",
                    "--cert",
                    str(self.write(b"junk" * 40, "junk.cer")),
                ),
                "不是有效的证书文件",
            ),
        ):
            with self.subTest(message=message):
                self.assertIn(
                    message, self.refused("set", "--project", OTHER_PROJECT, *args)
                )
                self.assertIn("包名 com.example.wallet", self.shown())
                self.assertEqual(self.row()["package_name"], "com.example.wallet")
        # 首次登记缺包名或缺证书都不行。
        self.command("remove", "--project", OTHER_PROJECT)
        for args in (
            ("--package", "com.example.app"),
            ("--cert", str(self.write(der))),
        ):
            with self.subTest(args=args):
                self.assertIn(
                    "请提供", self.refused("set", "--project", OTHER_PROJECT, *args)
                )
        self.assertIsNone(self.row())


if __name__ == "__main__":
    unittest.main()
