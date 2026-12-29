"""iOS 安装包上传校验、双端随发布入库、短期无线 OTA 令牌与 manifest.plist。

全部使用临时数据根与临时 Git 仓库。校验用的 codesign 与 security 由替身脚本顶替，同样在
断网 Seatbelt 沙箱里运行；替身带探针验证数据根与已登记业务仓库不可读。不联网，不调模型。"""

from datetime import UTC, datetime, timedelta
import hashlib
import io
import json
import os
from pathlib import Path
import plistlib
import subprocess
import time
import unittest
from unittest.mock import patch
import zipfile

from fastapi.testclient import TestClient

from bugpilot import db, notify
from bugpilot.api import create_app
from bugpilot.previews import android, ios, shared
from test_apk import CERT, OTHER_CERT, ApkCase, package as apk_package
from test_wechat_preview import PID

BUNDLE_ID = "com.example.iosapp"
TEAM_ID = "TEAM987654"
SYNTHETIC_UDID = "00008110-SYNTHETICUDID0001"


def ipa_package(
    bundle_id: str = BUNDLE_ID,
    version: str = "1.2.0",
    build_number: str = "42",
    label: str = "示例 iOS 应用",
    cert: str = CERT,
    team_id: str = TEAM_ID,
    signed: bool = True,
    method: str = "development",
    expired: bool = False,
    extra_entries: dict[str, bytes] | None = None,
    symlink: tuple[str, str] | None = None,
    padding: int = 0,
) -> bytes:
    """Construct a valid or adversarial `.ipa` ZIP archive in memory."""
    now = datetime.now(UTC)
    exp = now - timedelta(days=2) if expired else now + timedelta(days=180)
    entitlements: dict[str, object] = {
        "application-identifier": f"{team_id}.{bundle_id}",
    }
    devices: list[str] = []
    all_devices = False
    if method == "development":
        entitlements["get-task-allow"] = True
        devices = [SYNTHETIC_UDID, "00008110-SYNTHETICUDID0002"]
    elif method == "ad-hoc":
        entitlements["get-task-allow"] = False
        devices = [SYNTHETIC_UDID]
    elif method == "enterprise":
        all_devices = True
    elif method == "app-store":
        entitlements["get-task-allow"] = False

    profile_dict: dict[str, object] = {
        "Name": f"Test {method} Profile",
        "ExpirationDate": exp,
        "TeamIdentifier": [team_id],
        "Entitlements": entitlements,
        "ProvisionsAllDevices": all_devices,
    }
    if devices:
        profile_dict["ProvisionedDevices"] = devices

    info_dict = {
        "CFBundleIdentifier": bundle_id,
        "CFBundleShortVersionString": version,
        "CFBundleVersion": build_number,
        "CFBundleDisplayName": label,
        "CFBundleExecutable": "Sample",
    }
    binary_head = f"BUGPILOT-IPA|{cert}|{int(signed)}|{team_id}\n".encode()
    if padding > len(binary_head):
        binary_data = binary_head + (b"0" * (padding - len(binary_head)))
    else:
        binary_data = binary_head

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr(
            "Payload/Sample.app/Info.plist",
            plistlib.dumps(info_dict, fmt=plistlib.FMT_XML),
        )
        zf.writestr("Payload/Sample.app/Sample", binary_data)
        zf.writestr(
            "Payload/Sample.app/embedded.mobileprovision",
            plistlib.dumps(profile_dict, fmt=plistlib.FMT_XML),
        )
        for rel, raw in (extra_entries or {}).items():
            zf.writestr(rel, raw)
        if symlink is not None:
            link_name, link_target = symlink
            zi = zipfile.ZipInfo(link_name)
            zi.create_system = 3
            zi.external_attr = 0o120777 << 16
            zf.writestr(zi, link_target.encode("utf-8"))
    return buf.getvalue()


def codesign_stand_in(probe: Path) -> str:
    """codesign 替身：若在沙箱内能读到被拒探针文件则直接以 3 退出。"""
    return r"""#!/bin/sh
if cat "__PROBE__" >/dev/null 2>&1; then exit 3; fi
last=""
for arg in "$@"; do last="$arg"; done
bin_file="$last/Sample"
if [ ! -f "$bin_file" ]; then echo "missing binary" >&2; exit 1; fi
if [ "$1" = "--verify" ]; then
  head -n 1 "$bin_file" | awk -F'|' '$1 == "BUGPILOT-IPA" && $3 == "1" { ok = 1 } END { exit !ok }'
  exit $?
fi
head -n 1 "$bin_file" | awk -F'|' '
  $1 == "BUGPILOT-IPA" && $3 == "1" {
    printf "TeamIdentifier=%s\n", $4 > "/dev/stderr"
    printf "Certificate SHA-256: %s\n", $2 > "/dev/stderr"
    ok = 1
  }
  END { exit !ok }'
""".replace("__PROBE__", str(probe))


SECURITY_STAND_IN = r"""#!/bin/sh
# security cms -D -i <mobileprovision> 替身
if [ "$1" = "cms" ] && [ "$2" = "-D" ] && [ "$3" = "-i" ] && [ -f "$4" ]; then
  cat "$4"
  exit 0
fi
exit 1
"""


class IpaCase(ApkCase):
    """在微信 + Android 夹具基础上登记第三端 iOS，并用沙箱替身顶替 codesign / security。"""

    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(ios, "wake", return_value=None))
        self.enterContext(patch.object(ios, "tick", return_value=False))
        ios_tools = self.root / "ios-tools" / "bin"
        ios_tools.mkdir(parents=True)
        self.codesign = ios_tools / "codesign"
        self.security_cli = ios_tools / "security"
        self.codesign.write_text(codesign_stand_in(self.database))
        self.security_cli.write_text(SECURITY_STAND_IN)
        for tool in (self.codesign, self.security_cli):
            tool.chmod(0o755)
        self.enterContext(
            patch.object(ios, "tools", return_value=(self.codesign, self.security_cli))
        )
        with db.connect(write=True) as conn:
            conn.execute(
                "INSERT INTO build_configs(project_id,platform,enabled,auto_build,package_name,"
                "cert_sha256,command,updated_at) VALUES(?,'ios',1,0,?,?,?,?)",
                (PID, BUNDLE_ID, CERT, json.dumps(["true"]), db.now()),
            )

    def upload_ipa(self, data=None, client=None, check=200, pid=PID):
        payload = ipa_package() if data is None else data
        response = (client or self.client).post(
            f"/api/projects/{pid}/ipa",
            content=payload,
            headers={"Content-Type": "application/octet-stream"},
        )
        self.assertEqual(response.status_code, check, response.text)
        return response

    def ipa_files(self) -> list[str]:
        return sorted(path.name for path in ios.root().iterdir())


class IpaUploadAndVerifyTest(IpaCase):
    def test_staging_rollback_removes_only_the_new_upload(self):
        for module, upload in ((android, self.upload), (ios, self.upload_ipa)):
            with self.subTest(platform=module.BUILDER):
                kept = module.staged_path(upload().json()["token"])
                stage = module.stage

                def fail_after_stage(*args, **kwargs):
                    stage(*args, **kwargs)
                    raise shared.PreviewError("暂存后中断")

                with patch.object(module, "stage", side_effect=fail_after_stage):
                    self.assertIn("暂存后中断", upload(check=422).text)
                self.assertEqual(list(module.root().iterdir()), [kept])

    def test_dual_release_rollback_preserves_both_tokens_and_allows_retry(self):
        apk = self.upload().json()["token"]
        ipa = self.upload_ipa().json()["token"]
        fields = {"version": "1.0", "apk": apk, "ipa": ipa}
        attach = ios.attach

        def fail_after_attach(*args):
            attach(*args)
            raise shared.PreviewError("双端绑定后中断")

        with patch.object(ios, "attach", side_effect=fail_after_attach):
            self.assertIn(
                "双端绑定后中断", self.act("release", check=409, **fields).text
            )
        self.assertEqual(self.files(), [android.staged_path(apk).name])
        self.assertEqual(self.ipa_files(), [ios.staged_path(ipa).name])
        self.assertEqual(self.detail()["bug"]["status"], "modified")
        self.act("release", version="1.0", apk=apk, ipa="x" * 24, check=409)
        self.assertEqual(self.files(), [android.staged_path(apk).name])
        self.act("release", check=200, **fields)
        run_id = self.entry("ios")["run_id"]
        self.assertEqual(self.files(), [android.apk_path(run_id).name])
        self.assertEqual(self.ipa_files(), [ios.ipa_path(run_id).name])
        self.act("release", check=409, **fields)
        self.assertEqual(self.entry("android")["run_id"], run_id)
        self.assertEqual(self.entry("ios")["run_id"], run_id)
        self.assertEqual(self.files(), [android.apk_path(run_id).name])
        self.assertEqual(self.ipa_files(), [ios.ipa_path(run_id).name])

    def test_interrupted_binding_is_recovered_without_removing_unrelated_files(self):
        for module, upload, package_path in (
            (android, self.upload, android.apk_path),
            (ios, self.upload_ipa, ios.ipa_path),
        ):
            with self.subTest(platform=module.BUILDER):
                staged = module.staged_path(upload().json()["token"])
                before_commit = package_path(912)
                os.link(staged, before_commit)
                unrelated = package_path(913)
                unrelated.write_bytes(b"unrelated")
                upload()
                self.assertFalse(before_commit.exists())
                self.assertTrue(staged.is_file())
                self.assertEqual(unrelated.read_bytes(), b"unrelated")

    def test_retry_after_interruption_reuses_only_the_same_file(self):
        apk = self.upload().json()["token"]
        staged = android.staged_path(apk)
        with db.connect() as conn:
            next_id = conn.execute("SELECT MAX(id)+1 FROM runs").fetchone()[0]
        final = android.apk_path(next_id)
        final.write_bytes(b"unrelated")
        self.publish(apk, check=409)
        self.assertEqual(final.read_bytes(), b"unrelated")
        self.assertTrue(staged.is_file())
        final.unlink()
        os.link(staged, final)
        self.publish(apk)
        self.assertFalse(staged.exists())
        self.assertEqual(self.entry()["run_id"], next_id)
        os.link(final, staged)
        self.upload()
        self.assertFalse(staged.exists())
        self.assertTrue(final.is_file())

    def test_rollback_never_deletes_a_replacement_or_follows_a_staged_link(self):
        token = self.upload_ipa().json()["token"]
        staged = ios.staged_path(token)
        replacement = self.root / "unrelated"
        replacement.write_bytes(b"unrelated")
        target = ios.ipa_path(712)
        with self.assertRaisesRegex(ValueError, "回滚"):
            with db.connect(write=True) as conn:
                shared.link_package(conn, staged, target, staged.stat().st_size)
                replacement.replace(target)
                raise ValueError("回滚")
        self.assertEqual(target.read_bytes(), b"unrelated")
        self.assertTrue(staged.is_file())
        staged.replace(replacement)
        staged.symlink_to(replacement)
        self.act("release", version="1.0", ipa=token, check=409)
        self.assertTrue(staged.is_symlink())
        self.assertTrue(replacement.is_file())

    def test_ipa_upload_is_verified_staged_and_never_persists_device_udids(self):
        raw = ipa_package(padding=260_000)
        res = self.upload_ipa(raw)
        info = res.json()
        self.assertEqual(info["bundle_id"], BUNDLE_ID)
        self.assertEqual(info["version_name"], "1.2.0")
        self.assertEqual(info["build_number"], "42")
        self.assertEqual(info["label"], "示例 iOS 应用")
        self.assertEqual(info["team_id"], TEAM_ID)
        self.assertEqual(info["export_method"], "development")
        self.assertEqual(info["device_count"], 2)
        self.assertTrue(info["profile_expires_at"])
        self.assertEqual(info["size"], len(raw))
        self.assertEqual(info["sha256"], hashlib.sha256(raw).hexdigest())

        staged = ios.staged_path(info["token"])
        self.assertTrue(staged.is_file())
        self.assertEqual(staged.stat().st_mode & 0o777, 0o600)

        # 成员不可上传，空包与未配置项目均被拒绝
        self.upload_ipa(raw, client=self.member, check=403)
        self.upload_ipa(b"", check=422)
        self.upload_ipa(raw, pid="P0002", check=409)

        # 发布复测附 IPA 后，数据库任何表都不得保存设备 UDID 明文
        rel = self.client.post(
            self.transition,
            json={
                "action": "release",
                "expected_revision": self.detail()["preview"]["revision"],
                "version": "1.2.0-rc.1",
                "ipa": info["token"],
            },
        )
        self.assertEqual(rel.status_code, 200, rel.text)
        db_bytes = self.database.read_bytes()
        self.assertNotIn(b"SYNTHETICUDID", db_bytes)

    def test_invalid_appstore_expired_or_malicious_ipas_are_rejected(self):
        for method in ("ad-hoc", "enterprise"):
            ok = self.upload_ipa(ipa_package(method=method))
            self.assertEqual(ok.json()["export_method"], method)
            self.client.delete(f"/api/projects/{PID}/ipa/{ok.json()['token']}")

        cases = (
            (ipa_package(method="app-store"), "App Store 分发描述文件"),
            (ipa_package(expired=True), "描述文件已过期"),
            (ipa_package(bundle_id="com.other.app"), "Bundle ID 不符"),
            (ipa_package(cert=OTHER_CERT), "签名证书与登记的不一致"),
            (ipa_package(signed=False), "代码签名校验未通过"),
            (b"not-a-zip", "ZIP 结构损坏"),
            (
                ipa_package(extra_entries={"../escape.txt": b"bad"}),
                "越界路径",
            ),
            (
                ipa_package(
                    symlink=("Payload/Sample.app/leak", "../../../../etc/hosts")
                ),
                "符号链接指向包外路径",
            ),
        )
        for bad_bytes, expected_msg in cases:
            with self.subTest(expected=expected_msg):
                res = self.upload_ipa(bad_bytes, check=422)
                self.assertIn(expected_msg, res.json()["detail"])
                self.assertEqual(self.ipa_files(), [])

    def test_verifier_sandbox_blocks_denied_database_and_registered_repos(self):
        # 不进沙箱直接运行替身探针：读得到数据库而以 3 退出
        direct = subprocess.run(
            [str(self.codesign), "--verify", str(self.root)],
            capture_output=True,
            check=False,
        )
        self.assertEqual(direct.returncode, 3)

        sample = self.root / "ipa-sample" / "app.ipa"
        sample.parent.mkdir()
        sample.write_bytes(ipa_package())
        self.codesign.write_text(codesign_stand_in(self.repo / "package.json"))
        inspected = ios.inspect(sample, [str(self.repo)])
        self.assertEqual(inspected["bundle_id"], BUNDLE_ID)

        # 探针指向未受保护路径时可读，替身以 3 退出被拒
        unprotected = self.root / "unprotected.txt"
        unprotected.write_text("visible")
        self.codesign.write_text(codesign_stand_in(unprotected))
        with self.assertRaisesRegex(ios.PreviewError, "代码签名校验未通过"):
            ios.inspect(sample, [str(self.repo)])

    def test_dual_apk_and_ipa_release_independent_revoke_and_staged_sweep(self):
        stale_tok = self.upload_ipa(ipa_package(version="0.9.0")).json()["token"]
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE ipa_uploads SET created_at=? WHERE token=?",
                (
                    (datetime.now(UTC) - timedelta(hours=25)).isoformat(
                        timespec="milliseconds"
                    ),
                    stale_tok,
                ),
            )
        ios.staged_path("orphan").write_bytes(b"orphan")
        stale_part = ios.root() / "upload-old.part"
        stale_part.write_bytes(b"part")
        old_ts = time.time() - ios.STAGED_SECONDS - 120
        os.utime(stale_part, (old_ts, old_ts))

        ipa_tok = self.upload_ipa().json()["token"]
        self.assertEqual(self.ipa_files(), [ios.staged_path(ipa_tok).name])

        apk_tok = self.upload(apk_package()).json()["token"]
        notices: list[tuple[str, str | None]] = []
        with patch.object(
            notify,
            "enqueue",
            side_effect=lambda conn, ev, pid, num, **kw: (
                notices.append((ev, kw.get("detail"))) or 0
            ),
        ):
            res = self.client.post(
                self.transition,
                json={
                    "action": "release",
                    "expected_revision": self.detail()["preview"]["revision"],
                    "version": "1.2.0 双端测试版",
                    "apk": apk_tok,
                    "ipa": ipa_tok,
                },
            )
        self.assertEqual(res.status_code, 200, res.text)
        self.assertIn(
            ("bug.released", "测试版本 1.2.0 双端测试版，附 Android 与 iOS 安装包"),
            notices,
        )

        android_view = self.entry("android")
        ios_view = self.entry("ios")
        self.assertEqual(android_view["status"], "ready")
        self.assertEqual(ios_view["status"], "ready")
        self.assertEqual(android_view["run_id"], ios_view["run_id"])
        release_run_id = ios_view["run_id"]

        # 单独移除上传的 Android 包：同一次发布上的 iOS 安装包保持就绪，问题保持待复测
        stopped_apk = self.act(
            "stop_preview",
            platform="android",
            expected_run_id=release_run_id,
            check=200,
        )
        self.assertEqual(stopped_apk.json()["status"], "retest")
        self.assertEqual(self.entry("android")["status"], "stopped")
        self.assertEqual(self.entry("ios")["status"], "ready")

        # 关闭问题：剩余的 iOS 上传安装包一并清理
        closed = self.act("close", expected_run_id=release_run_id, check=200)
        self.assertEqual(closed.json()["status"], "closed")
        self.assertEqual(self.ipa_files(), [])


class IpaOtaDeliveryTest(IpaCase):
    def test_ota_token_manifest_plist_range_download_and_lan_https_guard(self):
        raw_ipa = ipa_package(padding=4096)
        ipa_tok = self.upload_ipa(raw_ipa).json()["token"]
        self.client.post(
            self.transition,
            json={
                "action": "release",
                "expected_revision": self.detail()["preview"]["revision"],
                "version": "1.2.0-ota",
                "ipa": ipa_tok,
            },
        )
        run_id = self.entry("ios")["run_id"]

        # 1. 回环 HTTP (127.0.0.1) 拒绝签发无线安装令牌，但可直接用会话下载 IPA
        loopback_res = self.member.post(
            f"/api/projects/{PID}/runs/{run_id}/ipa/ota-token"
        )
        self.assertEqual(loopback_res.status_code, 409)
        self.assertIn("局域网 HTTPS", loopback_res.json()["detail"])

        direct_dl = self.member.get(f"/api/projects/{PID}/runs/{run_id}/ipa")
        self.assertEqual(direct_dl.status_code, 200)
        self.assertEqual(direct_dl.content, raw_ipa)

        qr_res = self.member.get(f"/api/projects/{PID}/runs/{run_id}/ipa/qr.png")
        self.assertEqual(qr_res.status_code, 200)
        self.assertEqual(qr_res.headers["content-type"], "image/png")

        # 2. 局域网 HTTPS（Caddy 反代携带 Host 与 X-Forwarded-Proto: https）正常签发 5 分钟令牌
        lan_client = TestClient(create_app("lan"), base_url="https://192.168.9.6:8443")
        login_res = lan_client.post("/api/login", json={"code": db.admin_identity()[1]})
        self.assertEqual(login_res.status_code, 200)

        ota_res = lan_client.post(f"/api/projects/{PID}/runs/{run_id}/ipa/ota-token")
        self.assertEqual(ota_res.status_code, 200, ota_res.text)
        ota_data = ota_res.json()
        self.assertTrue(
            ota_data["install_url"].startswith(
                "itms-services://?action=download-manifest&url=https%3A%2F%2F192.168.9.6%3A8443"
            )
        )
        manifest_url = ota_data["manifest_url"]
        token = manifest_url.split("token=", 1)[1]

        # 3. 模拟 iOS 系统 appstored（无任何登录 Cookie）拉取 manifest.plist 与分片下载 IPA
        appstored = TestClient(create_app("lan"), base_url="https://192.168.9.6:8443")
        manifest_res = appstored.get(
            f"/api/projects/{PID}/runs/{run_id}/ipa/manifest.plist",
            params={"token": token},
        )
        self.assertEqual(manifest_res.status_code, 200, manifest_res.text)
        self.assertIn("application/xml", manifest_res.headers["content-type"])
        plist_obj = plistlib.loads(manifest_res.content)
        item = plist_obj["items"][0]
        self.assertEqual(item["metadata"]["bundle-identifier"], BUNDLE_ID)
        self.assertEqual(item["metadata"]["bundle-version"], "1.2.0")
        ipa_asset_url = item["assets"][0]["url"]
        self.assertEqual(
            ipa_asset_url,
            f"https://192.168.9.6:8443/api/projects/{PID}/runs/{run_id}/ipa?token={token}",
        )

        head_res = appstored.head(
            f"/api/projects/{PID}/runs/{run_id}/ipa", params={"token": token}
        )
        self.assertEqual(head_res.status_code, 200)
        range_res = appstored.get(
            f"/api/projects/{PID}/runs/{run_id}/ipa",
            params={"token": token},
            headers={"Range": "bytes=0-31"},
        )
        self.assertEqual(range_res.status_code, 206)
        self.assertEqual(range_res.content, raw_ipa[:32])

        # 4. 跨 run_id 或令牌过期后立即失效（401）
        self.assertEqual(
            appstored.get(
                f"/api/projects/{PID}/runs/{run_id + 99}/ipa/manifest.plist",
                params={"token": token},
            ).status_code,
            401,
        )
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE ipa_ota_tokens SET expires_at=?",
                (
                    (datetime.now(UTC) - timedelta(seconds=10)).isoformat(
                        timespec="milliseconds"
                    ),
                ),
            )
        self.assertEqual(
            appstored.get(
                f"/api/projects/{PID}/runs/{run_id}/ipa/manifest.plist",
                params={"token": token},
            ).status_code,
            401,
        )
        self.assertEqual(
            appstored.get(
                f"/api/projects/{PID}/runs/{run_id}/ipa",
                params={"token": token},
            ).status_code,
            401,
        )


if __name__ == "__main__":
    unittest.main()
