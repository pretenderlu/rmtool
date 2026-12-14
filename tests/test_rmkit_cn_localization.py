import hashlib
import json
import re
import shlex
import stat
import tempfile
import unittest
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import _rmkit_cn
import _reading_enhancements as reading
import _tap_page_turn as tap

ROOT = Path(__file__).resolve().parents[1]


class FakeSFTP:
    def __init__(
        self,
        files,
        file_modes=None,
        file_owners=None,
        symlinks=None,
        after_rename=None,
        before_remove=None,
        file_links=None,
    ):
        self.files = files
        self.file_modes = file_modes or {}
        self.file_owners = file_owners or {}
        self.file_links = file_links or {}
        self.symlinks = symlinks if symlinks is not None else {}
        self.after_rename = after_rename
        self.before_remove = before_remove

    def _attributes(self, path):
        uid, gid = self.file_owners.get(path, (0, 0))
        default_mode = (
            stat.S_IFDIR | 0o755
            if any(item.startswith(path.rstrip("/") + "/") for item in self.files)
            else stat.S_IFREG | 0o644
        )
        return SimpleNamespace(
            st_mode=self.file_modes.get(path, default_mode),
            st_uid=uid,
            st_gid=gid,
            st_nlink=self.file_links.get(path, 1),
        )

    def stat(self, path):
        if path not in self.files and not any(
            item.startswith(path.rstrip("/") + "/") for item in self.files
        ):
            raise FileNotFoundError(path)
        return self._attributes(path)

    def lstat(self, path):
        if path in self.symlinks:
            return SimpleNamespace(
                st_mode=stat.S_IFLNK | 0o777, st_uid=0, st_gid=0, st_nlink=1
            )
        if path not in self.files and not any(
            item.startswith(path.rstrip("/") + "/") for item in self.files
        ):
            raise FileNotFoundError(path)
        return self._attributes(path)

    def open(self, path, _mode="rb"):
        if path not in self.files:
            raise FileNotFoundError(path)
        return BytesIO(self.files[path])

    def listdir_attr(self, remote_dir):
        prefix = remote_dir.rstrip("/") + "/"
        return [
            SimpleNamespace(filename=path[len(prefix):], **vars(self._attributes(path)))
            for path in sorted(self.files)
            if path.startswith(prefix) and "/" not in path[len(prefix):]
        ]

    def rename(self, source, target):
        if source in self.symlinks:
            if target in self.files or target in self.symlinks:
                raise IOError(target)
            self.symlinks[target] = self.symlinks.pop(source)
            if self.after_rename:
                self.after_rename()
            return
        if source not in self.files:
            raise IOError(source)
        if target in self.files:
            raise IOError(target)
        self.files[target] = self.files.pop(source)
        if self.after_rename:
            self.after_rename()

    def remove(self, path):
        if (path in self.symlinks or path in self.files) and self.before_remove:
            self.before_remove()
        if path in self.symlinks:
            del self.symlinks[path]
            return
        if path not in self.files:
            raise IOError(path)
        del self.files[path]

    def symlink(self, target, path):
        if path in self.files or path in self.symlinks:
            raise IOError(path)
        self.symlinks[path] = target

    def readlink(self, path):
        if path not in self.symlinks:
            raise IOError(path)
        return self.symlinks[path]


class FakeSSH:
    def __init__(
        self,
        files=None,
        *,
        firmware="20260612085811",
        fail_transfer_at=None,
        corrupt_transfer_at=None,
        cjk_available=True,
        cjk_font_data=(),
        active_font=None,
        cjk_files=(),
        fail_exec_commands=(),
        device_font_family="Device Font Family",
        font_match_paths=None,
        system_font_match_paths=None,
        fail_cache_count=0,
        root_free_bytes=1024 * 1024 * 1024,
        fail_exec_once_contains=(),
        fail_rename_after_at=None,
        fail_remove_before_at=None,
        file_modes=None,
        file_owners=None,
        symlinks=None,
        file_links=None,
        mountinfo=None,
    ):
        self.files = dict(files or {})
        self.firmware = firmware
        self.fail_transfer_at = fail_transfer_at
        self.corrupt_transfer_at = corrupt_transfer_at
        self.cjk_available = cjk_available
        self.cjk_font_data = set(cjk_font_data)
        self.active_font = active_font or (
            "/usr/share/fonts/active-cjk.otf"
            if cjk_available
            else "/usr/share/fonts/latin-only.otf"
        )
        self.cjk_files = set(cjk_files)
        self.fail_exec_commands = set(fail_exec_commands)
        self.device_font_family = device_font_family
        self.font_match_paths = dict(font_match_paths or {})
        self.system_font_match_paths = dict(system_font_match_paths or {})
        self.fail_cache_count = fail_cache_count
        self.fail_root_transaction = False
        self.root_free_bytes = root_free_bytes
        self.fail_exec_once_contains = list(fail_exec_once_contains)
        self.fail_rename_after_at = fail_rename_after_at
        self.fail_remove_before_at = fail_remove_before_at
        self.file_modes = dict(file_modes or {})
        self.file_owners = dict(file_owners or {})
        self.file_links = dict(file_links or {})
        self.mountinfo = mountinfo or "1 0 8:1 / / rw - ext4 /dev/root rw"
        self.symlinks = dict(symlinks or {})
        if cjk_available:
            self.cjk_files.add(self.active_font)
        self.transfer_count = 0
        self.rename_count = 0
        self.remove_count = 0
        self.close_count = 0
        self.events = []
        self.xochitl_active = True
        self.stop_state = "inactive"

    @contextmanager
    def operation_session(self):
        yield

    @contextmanager
    def sftp_session(self):
        yield FakeSFTP(
            self.files,
            self.file_modes,
            self.file_owners,
            self.symlinks,
            self._after_rename,
            self._before_remove,
            self.file_links,
        )

    def _after_rename(self):
        self.rename_count += 1
        if self.rename_count == self.fail_rename_after_at:
            raise IOError("simulated rename response failure")

    def _before_remove(self):
        self.remove_count += 1
        if self.remove_count == self.fail_remove_before_at:
            raise IOError("simulated remove failure")

    def _apply_expected_clear_script(self, script):
        marker = re.search(
            r": > (/tmp/rmtool-font-clear-[0-9a-f]+\.started)", script
        ).group(1)
        required = set(re.findall(r"sha256sum (/[^ )]+) \|", script))
        with self.sftp_session() as sftp:
            for path in required:
                digest = re.search(
                    rf"sha256sum {re.escape(path)} \|.*= ([0-9a-f]{{64}})", script
                ).group(1)
                _rmkit_cn._home_only_file_metadata(sftp.lstat(path), path)
                if hashlib.sha256(self.files[path]).hexdigest() != digest:
                    raise RuntimeError("expected clear validation failed")
        self.files[marker] = b""
        for path in _rmkit_cn.SYSTEM_FONT_PATHS.values():
            self.files.pop(path, None)
        if self.fail_root_transaction:
            raise RuntimeError("simulated root transaction failure")

    def exec_checked(self, command):
        self.events.append(("exec", command))
        if command in self.fail_exec_commands:
            raise IOError(f"simulated command failure: {command}")
        for index, fragment in enumerate(self.fail_exec_once_contains):
            if fragment in command:
                self.fail_exec_once_contains.pop(index)
                raise IOError(f"simulated one-time command failure: {command}")
        if command == "cat /etc/version":
            return f"{self.firmware}\n"
        if command == "systemctl is-active xochitl":
            return "active\n" if self.xochitl_active else "inactive\n"
        if command == "systemctl stop xochitl":
            self.xochitl_active = self.stop_state != "inactive"
            return ""
        if command == "systemctl show xochitl -p ActiveState --value":
            return "active\n" if self.xochitl_active else "inactive\n"
        if command == _rmkit_cn.PRIMARY_FONT_COMMAND:
            managed = next(
                (
                    path
                    for path in _rmkit_cn.MANAGED_FONT_PATHS
                    if path in self.files
                    and _rmkit_cn.FONTCONFIG_FILE in self.files
                ),
                None,
            )
            return f"{managed or self.active_font}\n"
        if command == _rmkit_cn.CJK_FONT_LIST_COMMAND:
            files = set(self.cjk_files)
            files.update(
                path
                for path in _rmkit_cn.MANAGED_FONT_PATHS
                if self.files.get(path) in self.cjk_font_data
            )
            return "".join(f"{path}\n" for path in sorted(files))
        if command == "cat /proc/self/mountinfo":
            return self.mountinfo + "\n"
        if command.startswith("fc-scan "):
            scanned_path = shlex.split(command)[1]
            if scanned_path not in self.files:
                raise IOError(scanned_path)
            return f'family: "{self.device_font_family}"(s)\n'
        if "fc-match --format='%{file}\\n' " in command:
            args = shlex.split(command)
            pattern = args[args.index("fc-match") + 2]
            system_only = command.startswith(_rmkit_cn.SYSTEM_FONT_MATCH_ENV)
            matches = (
                self.system_font_match_paths if system_only else self.font_match_paths
            )
            matched = matches.get(pattern)
            config_path = (
                _rmkit_cn.SYSTEM_FONTCONFIG_FILE
                if system_only
                else _rmkit_cn.FONTCONFIG_FILE
            )
            if matched is None and config_path in self.files:
                config = ET.fromstring(
                    self.files[config_path].decode("utf-8")
                )
                scan_path = config.find(
                    "./match[@target='scan']/test[@name='file']/string"
                )
                if scan_path is not None:
                    matched = scan_path.text
            return f"{matched or self.active_font}\n"
        if command.startswith("fc-cache -f -v "):
            # Older RM2 Fontconfig fails when asked to index its XML directory.
            for path in shlex.split(command)[3:]:
                if path in (_rmkit_cn.FONTCONFIG_DIR, _rmkit_cn.SYSTEM_FONTCONFIG_DIR):
                    raise RuntimeError(f"{path}: failed to write cache")
            if self.fail_cache_count:
                self.fail_cache_count -= 1
                raise IOError("simulated cache failure")
            return "cache refreshed\n"
        if command == _rmkit_cn.SYSTEM_FONT_FREE_COMMAND:
            return f"{self.root_free_bytes // 1024}\n"
        if command.startswith("wc -c < "):
            path = shlex.split(command)[-1]
            if path not in self.files:
                raise IOError(path)
            return f"{len(self.files[path])}\n"
        if command.startswith("sha256sum "):
            path = shlex.split(command)[1]
            return hashlib.sha256(self.files[path]).hexdigest() + "  " + path + "\n"
        if command in ("mount -o remount,rw /", "mount -o remount,ro /"):
            return ""
        if command == "sync":
            return ""
        if command.startswith("test -d /home"):
            return ""
        if command.startswith("if [ -e /home/root/"):
            return ""

        args = shlex.split(command)
        if args[:1] == ["/bin/sh"] and len(args) == 2:
            script = self.files[args[1]].decode("utf-8")
            if "mount_now=" in script:
                self._apply_expected_clear_script(script)
            stage_dir = str(Path(args[1]).parent).replace("\\", "/")
            config_index = list(_rmkit_cn.SYSTEM_FONT_ROOT_PATHS).index(
                _rmkit_cn.SYSTEM_FONTCONFIG_FILE
            )
            config_stage = f"{stage_dir}/file-{config_index}"
            config = self.files.get(config_stage)
            verifies_matches = (
                _rmkit_cn.SYSTEM_FONT_MATCH_ENV.encode() in self.files[args[1]]
            )
            if config is not None and verifies_matches:
                scan_path = ET.fromstring(config.decode("utf-8")).find(
                    "./match[@target='scan']/test[@name='file']/string"
                )
                expected = scan_path.text if scan_path is not None else ""
                for pattern, matched in self.system_font_match_paths.items():
                    if matched != expected:
                        raise RuntimeError(
                            f"锁屏字体匹配校验失败：{pattern} 实际指向 {matched}。"
                        )
            for path in _rmkit_cn.LEGACY_SYSTEM_FONT_PATHS.values():
                self.files.pop(path, None)
            if config is not None:
                self.files[_rmkit_cn.SYSTEM_FONTCONFIG_FILE] = config
            else:
                self.files.pop(_rmkit_cn.SYSTEM_FONTCONFIG_FILE, None)
            return ""
        if args[:2] == ["mkdir", "-p"]:
            return ""
        if args[:2] == ["cp", "-p"]:
            self.files[args[3]] = self.files[args[2]]
            return ""
        if args[:2] == ["mv", "-f"]:
            self.files[args[3]] = self.files.pop(args[2])
            return ""
        if args and args[0] == "touch":
            self.files[args[1]] = b""
            return ""
        if args[:2] == ["rm", "-f"]:
            for path in args[2:]:
                self.files.pop(path, None)
            return ""
        if args[:2] == ["rm", "-rf"]:
            prefix = args[2].rstrip("/") + "/"
            for path in tuple(self.files):
                if path == args[2] or path.startswith(prefix):
                    self.files.pop(path, None)
            return ""
        if args and args[0] == "chmod":
            return ""
        raise AssertionError(f"unexpected command: {command}")

    def transfer_file(self, local_path, remote_path):
        self.transfer_count += 1
        self.events.append(("transfer", remote_path))
        data = Path(local_path).read_bytes()
        if self.transfer_count == self.fail_transfer_at:
            self.files[remote_path] = data[:1]
            raise IOError("simulated upload failure")
        if self.transfer_count == self.corrupt_transfer_at:
            data += b"corrupt"
        self.files[remote_path] = data

    def close(self):
        self.close_count += 1
        self.events.append(("close", ""))


class RmkitCnLocalizationTests(unittest.TestCase):
    STOCK_QM = b"stock-carrier-qm"
    LOCALIZED_QM = b"localized-qm"

    def setUp(self):
        required_api = (
            "LocalizationState",
            "CARRIER_LANGUAGE",
            "CONFIG_PATH",
            "QM_PATH",
            "BACKUP_CONFIG_PATH",
            "BACKUP_QM_PATH",
            "BACKUP_READY_PATH",
            "STOCK_FRENCH_QM_SHA256",
            "LOCALIZED_QM_SHA256",
            "BUNDLED_FONT_SHA256",
            "FONT_MARKER_PATH",
            "has_cjk_font",
            "install_user_font_override",
            "list_user_fonts",
            "upload_user_font",
            "set_active_user_font",
            "get_legacy_system_font_migration",
            "migrate_legacy_system_font",
            "delete_user_font",
            "upload_font",
            "set_language_config",
            "get_localization_status",
            "import_translation_package",
            "export_translation_package",
            "enable_localization",
            "restore_localization",
        )
        self.assertEqual(
            [name for name in required_api if not hasattr(_rmkit_cn, name)],
            [],
            "localization backend API is not implemented",
        )
        self.assertEqual(_rmkit_cn.SUPPORTED_FIRMWARE, "20260612085811")
        self.assertEqual(
            _rmkit_cn.STOCK_FRENCH_QM_SHA256,
            "8e0db0f7a2d3116469e1aae4f52657ccc38d0422b5b958ae512554bd018f285e",
        )
        self.assertEqual(
            _rmkit_cn.LOCALIZED_QM_SHA256,
            "7f9eefadc342b665e407feb6184fabab7629694d950da93a92991a3705f019bb",
        )
        self.assertEqual(
            _rmkit_cn.BUNDLED_FONT_SHA256,
            "2c76254f6fc379fddfce0a7e84fb5385bb135d3e399294f6eeb6680d0365b74b",
        )
        for name, data in (
            ("STOCK_FRENCH_QM_SHA256", self.STOCK_QM),
            ("LOCALIZED_QM_SHA256", self.LOCALIZED_QM),
        ):
            mocked = patch.object(_rmkit_cn, name, hashlib.sha256(data).hexdigest())
            mocked.start()
            self.addCleanup(mocked.stop)

    def make_ssh(self, config=b"[General]\n", **kwargs):
        return FakeSSH(
            {
                _rmkit_cn.CONFIG_PATH: config,
                _rmkit_cn.QM_PATH: self.STOCK_QM,
            },
            **kwargs,
        )

    def test_data_free_bytes_ignores_df_header(self):
        commands = []

        class SpaceProbe:
            def exec_checked(self, command):
                commands.append(command)
                return (
                    "Filesystem 1024-blocks Used Available Capacity Mounted on\n"
                    "/dev/mmcblk0p1 100000 20000 80000 20% /data\n"
                )

        self.assertEqual(_rmkit_cn._data_free_bytes(SpaceProbe()), 80000 * 1024)
        self.assertIn("NR > 1", commands[0])
        self.assertIn("$4 ~ /^[0-9]+$/", commands[0])

    def test_data_free_bytes_rejects_header_only_output(self):
        class HeaderOnlyProbe:
            def exec_checked(self, _command):
                return "Filesystem 1024-blocks Used Available Capacity Mounted on\n"

        with self.assertRaisesRegex(RuntimeError, "/data 分区可用空间"):
            _rmkit_cn._data_free_bytes(HeaderOnlyProbe())

    def test_data_free_bytes_marks_root_fallback_as_legacy_storage(self):
        class RootFallbackProbe:
            def exec_checked(self, command):
                if command == _rmkit_cn.storage.ROOT_SPACE_COMMAND:
                    return "ordinary"
                self.command = command
                return "/=9000\n"

        probe = RootFallbackProbe()
        free = _rmkit_cn._data_free_bytes(probe)

        self.assertEqual(free, 9000 * 1024)
        self.assertTrue(free.legacy_storage)
        self.assertIn("mountpoint -q /data", probe.command)

    def test_legacy_storage_uses_eight_mib_reserve(self):
        available = 9 * 1024 * 1024
        with patch.object(
            _rmkit_cn,
            "_data_free_bytes",
            return_value=_rmkit_cn._DataFreeBytes(available, legacy_storage=True),
        ):
            plan = _rmkit_cn._prepare_system_font_mirror(
                self.make_ssh(), b"small-font", ".ttf"
            )

        self.assertEqual(plan.free_reserve, 8 * 1024 * 1024)
        self.assertTrue(plan.legacy_storage)

    def make_qm(self, data=None):
        data = self.LOCALIZED_QM if data is None else data
        temp = tempfile.NamedTemporaryFile(delete=False, suffix=".qm")
        temp.write(data)
        temp.close()
        self.addCleanup(Path(temp.name).unlink, missing_ok=True)
        return temp.name

    def make_font(self, data=b"cjk-font", name="custom.ttf"):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        path = Path(temp_dir.name) / name
        path.write_bytes(data)
        return str(path)

    def make_translation_package(self):
        return _rmkit_cn.TranslationPackage(
            firmware=_rmkit_cn.SUPPORTED_FIRMWARE,
            stock_french_sha256=hashlib.sha256(self.STOCK_QM).hexdigest(),
            localized_qm_sha256=hashlib.sha256(self.LOCALIZED_QM).hexdigest(),
            asset=f"reMarkable_zh_CN-{_rmkit_cn.SUPPORTED_FIRMWARE}.qm",
            size=len(self.LOCALIZED_QM),
            release_version="3.27.3.0",
            channel="stable",
        )

    def make_variant_packages(self):
        ferrari_stock = b"ferrari-stock-carrier-qm"
        tatsu_stock = b"tatsu-stock-carrier-qm"
        common = {
            "firmware": _rmkit_cn.SUPPORTED_FIRMWARE,
            "localized_qm_sha256": hashlib.sha256(self.LOCALIZED_QM).hexdigest(),
            "asset": f"reMarkable_zh_CN-{_rmkit_cn.SUPPORTED_FIRMWARE}.qm",
            "size": len(self.LOCALIZED_QM),
            "release_version": "3.27.3.0",
            "channel": "stable",
        }
        ferrari = _rmkit_cn.TranslationPackage(
            stock_french_sha256=hashlib.sha256(ferrari_stock).hexdigest(),
            platform="ferrari",
            **common,
        )
        tatsu = _rmkit_cn.TranslationPackage(
            stock_french_sha256=hashlib.sha256(tatsu_stock).hexdigest(),
            platform="tatsu",
            **common,
        )
        chiappa = _rmkit_cn.TranslationPackage(
            stock_french_sha256=hashlib.sha256(self.STOCK_QM).hexdigest(),
            platform="chiappa",
            variants=(ferrari, tatsu),
            **common,
        )
        return chiappa, ferrari, ferrari_stock, tatsu, tatsu_stock

    def managed_files(self, carrier=None):
        return {
            _rmkit_cn.QM_PATH: self.LOCALIZED_QM if carrier is None else carrier,
            _rmkit_cn.BACKUP_CONFIG_PATH: b"[General]\n",
            _rmkit_cn.BACKUP_QM_PATH: self.STOCK_QM,
            _rmkit_cn.BACKUP_READY_PATH: b"",
        }

    def test_status_distinguishes_all_four_states(self):
        self.assertEqual(_rmkit_cn.CARRIER_LANGUAGE, "fr_FR")
        cases = (
            ("other", {}, _rmkit_cn.LocalizationState.INCOMPATIBLE),
            ("20260612085811", {}, _rmkit_cn.LocalizationState.NOT_INSTALLED),
            (
                "20260612085811",
                self.managed_files(),
                _rmkit_cn.LocalizationState.INSTALLED_NOT_ENABLED,
            ),
            (
                "20260612085811",
                {
                    _rmkit_cn.CONFIG_PATH: (
                        f"[General]\nlanguage={_rmkit_cn.CARRIER_LANGUAGE}\n"
                    ).encode(),
                    **self.managed_files(),
                },
                _rmkit_cn.LocalizationState.ENABLED,
            ),
        )
        for firmware, extra_files, expected in cases:
            with self.subTest(expected=expected):
                ssh = self.make_ssh()
                ssh.firmware = firmware
                ssh.files.update(extra_files)
                self.assertEqual(_rmkit_cn.get_localization_status(ssh).state, expected)

    def test_language_config_only_changes_general_key(self):
        original = (
            "# keep exactly\r\n[General]\r\nfoo = bar\r\n\r\n"
            "[Wifi]\r\nlanguage=do-not-touch\r\nssid=x\r\n"
        )

        localized = _rmkit_cn.set_language_config(
            original, _rmkit_cn.CARRIER_LANGUAGE
        )

        carrier_line = f"language={_rmkit_cn.CARRIER_LANGUAGE}"
        self.assertEqual(localized.count(carrier_line), 1)
        self.assertEqual(localized.replace(f"{carrier_line}\r\n", ""), original)
        self.assertEqual(
            _rmkit_cn.set_language_config(localized, None),
            original,
        )

    def test_enable_preserves_config_backs_up_then_installs_atomically(self):
        original = (
            b"# keep exactly\r\n[General]\r\nfoo = bar\r\n\r\n"
            b"[Wifi]\r\nlanguage=do-not-touch\r\nssid=x\r\n"
        )
        ssh = self.make_ssh(original)

        result = _rmkit_cn.enable_localization(ssh, self.make_qm())

        self.assertEqual(result.state, _rmkit_cn.LocalizationState.ENABLED)
        self.assertEqual(ssh.files[_rmkit_cn.BACKUP_CONFIG_PATH], original)
        self.assertEqual(ssh.files[_rmkit_cn.BACKUP_QM_PATH], self.STOCK_QM)
        self.assertEqual(ssh.files[_rmkit_cn.QM_PATH], self.LOCALIZED_QM)
        self.assertIn(_rmkit_cn.BACKUP_READY_PATH, ssh.files)
        localized = ssh.files[_rmkit_cn.CONFIG_PATH]
        carrier_line = f"language={_rmkit_cn.CARRIER_LANGUAGE}".encode()
        self.assertEqual(localized.count(carrier_line), 1)
        self.assertEqual(localized.replace(carrier_line + b"\r\n", b""), original)

        backup_index = ssh.events.index(
            ("exec", f"cp -p {_rmkit_cn.CONFIG_PATH} {_rmkit_cn.BACKUP_CONFIG_PATH}.tmp")
        )
        ready_index = ssh.events.index(
            ("exec", f"touch {_rmkit_cn.BACKUP_READY_PATH}")
        )
        stop_index = ssh.events.index(("exec", "systemctl stop xochitl"))
        qm_upload_index = ssh.events.index(("transfer", f"{_rmkit_cn.QM_PATH}.tmp"))
        config_upload_index = ssh.events.index(("transfer", f"{_rmkit_cn.CONFIG_PATH}.tmp"))
        self.assertLess(stop_index, backup_index)
        self.assertLess(backup_index, qm_upload_index)
        self.assertLess(ready_index, qm_upload_index)
        self.assertLess(qm_upload_index, config_upload_index)
        # Writes must hit disk before the ready marker and before the
        # operation reports success (hard power-off zeroed unsynced
        # backups on real hardware).
        sync_index = ssh.events.index(("exec", "sync"))
        self.assertLess(sync_index, ready_index)
        exec_events = [value for kind, value in ssh.events if kind == "exec"]
        self.assertEqual(exec_events[-1], "sync")
        # The toolbox closes the session after showing the result.
        self.assertEqual(ssh.close_count, 0)
        commands = "\n".join(value for kind, value in ssh.events if kind == "exec")
        self.assertIn("mount -o remount,rw /", commands)
        self.assertIn("mount -o remount,ro /", commands)
        self.assertNotIn("restart", commands)
        self.assertNotIn("reboot", commands)
        self.assertNotIn("systemctl start xochitl", commands)
        self.assertNotIn("xovi", commands.lower())
        self.assertNotIn(".qmd", commands.lower())
        self.assertNotIn("systemd", commands.lower())

    def test_enable_is_idempotent_and_restore_reinstates_stock_qm(self):
        original = b"[General]\nfoo=bar\n"
        ssh = self.make_ssh(original)
        qm_path = self.make_qm()
        _rmkit_cn.enable_localization(ssh, qm_path)
        transfers_after_first_enable = ssh.transfer_count
        backup = ssh.files[_rmkit_cn.BACKUP_CONFIG_PATH]

        _rmkit_cn.enable_localization(ssh, qm_path)

        self.assertEqual(ssh.transfer_count, transfers_after_first_enable)
        self.assertEqual(ssh.files[_rmkit_cn.BACKUP_CONFIG_PATH], backup)

        runtime_update = b"RuntimeCounter=2\n"
        ssh.files[_rmkit_cn.CONFIG_PATH] += runtime_update
        result = _rmkit_cn.restore_localization(ssh)
        self.assertEqual(result.state, _rmkit_cn.LocalizationState.NOT_INSTALLED)
        self.assertFalse(ssh.xochitl_active)
        self.assertEqual(
            ssh.files[_rmkit_cn.CONFIG_PATH], original + runtime_update
        )
        self.assertEqual(ssh.files[_rmkit_cn.QM_PATH], self.STOCK_QM)
        self.assertNotIn(_rmkit_cn.BACKUP_READY_PATH, ssh.files)

        snapshot = dict(ssh.files)
        _rmkit_cn.restore_localization(ssh)
        self.assertEqual(ssh.files, snapshot)

    def test_restore_reinstates_preexisting_language_and_qm(self):
        original_config = b"[General]\nlanguage=de_DE\nfoo=bar\n"
        ssh = FakeSSH(
            {
                _rmkit_cn.CONFIG_PATH: original_config,
                _rmkit_cn.QM_PATH: self.STOCK_QM,
            }
        )

        _rmkit_cn.enable_localization(ssh, self.make_qm())
        self.assertEqual(ssh.files[_rmkit_cn.BACKUP_QM_PATH], self.STOCK_QM)
        _rmkit_cn.restore_localization(ssh)

        self.assertEqual(ssh.files[_rmkit_cn.CONFIG_PATH], original_config)
        self.assertEqual(ssh.files[_rmkit_cn.QM_PATH], self.STOCK_QM)

    def test_restore_keeps_fallback_font_installed_by_native_chinese(self):
        target = _rmkit_cn.BUNDLED_FONT_PATH
        digest = _rmkit_cn.BUNDLED_FALLBACK_FONT_SHA256
        for owner in (None, _rmkit_cn.FONT_OWNER_NATIVE_CHINESE):
            with self.subTest(owner=owner):
                marker = {"path": target, "sha256": digest, "had_fontconfig": False}
                if owner:
                    marker["owner"] = owner
                ssh = FakeSSH(
                    {
                        _rmkit_cn.CONFIG_PATH: b"[General]\nlanguage=fr_FR\n",
                        **self.managed_files(),
                        target: b"fallback font bytes",
                        _rmkit_cn.FONTCONFIG_FILE: b"<fontconfig>native fallback</fontconfig>",
                        _rmkit_cn.FONT_MARKER_PATH: json.dumps(marker).encode("ascii"),
                    }
                )
                with patch.object(_rmkit_cn, "_remote_sha256",
                                  side_effect=lambda _s, path: digest if path == target
                                  else hashlib.sha256(ssh.files[path]).hexdigest()):
                    _rmkit_cn.restore_localization(ssh)
                self.assertIn(target, ssh.files)
                self.assertIn(_rmkit_cn.FONT_MARKER_PATH, ssh.files)
                self.assertEqual(
                    ssh.files[_rmkit_cn.FONTCONFIG_FILE],
                    b"<fontconfig>native fallback</fontconfig>",
                )
                self.assertEqual(ssh.files[_rmkit_cn.QM_PATH], self.STOCK_QM)
                self.assertNotIn(_rmkit_cn.BACKUP_READY_PATH, ssh.files)

    def test_restore_still_removes_its_own_font(self):
        target = _rmkit_cn.CUSTOM_FONT_PATHS[".ttf"]
        font = b"rmkit selected font"
        for owner in (None, _rmkit_cn.FONT_OWNER_RMKIT):
            with self.subTest(owner=owner):
                marker = {"path": target, "sha256": hashlib.sha256(font).hexdigest(),
                          "had_fontconfig": False}
                if owner:
                    marker["owner"] = owner
                ssh = FakeSSH(
                    {
                        _rmkit_cn.CONFIG_PATH: b"[General]\nlanguage=fr_FR\n",
                        **self.managed_files(),
                        target: font,
                        _rmkit_cn.FONTCONFIG_FILE: _rmkit_cn.fontconfig_override("Managed", target).encode(),
                        _rmkit_cn.FONT_MARKER_PATH: json.dumps(marker).encode("ascii"),
                    }
                )
                _rmkit_cn.restore_localization(ssh)
                self.assertNotIn(target, ssh.files)
                self.assertNotIn(_rmkit_cn.FONT_MARKER_PATH, ssh.files)
                self.assertNotIn(_rmkit_cn.FONTCONFIG_FILE, ssh.files)

    def test_new_markers_record_their_owner(self):
        ssh = self.make_ssh(cjk_available=False, cjk_font_data=(b"cjk",))
        _rmkit_cn.enable_localization(ssh, self.make_qm(), self.make_font(b"cjk", "x.ttf"), "X")
        self.assertEqual(
            json.loads(ssh.files[_rmkit_cn.FONT_MARKER_PATH])["owner"], _rmkit_cn.FONT_OWNER_RMKIT
        )

    def test_upload_failures_roll_back_config_and_qm(self):
        for failure_number in (1, 2):
            with self.subTest(failure_number=failure_number):
                original = b"[General]\nlanguage=de_DE\n"
                ssh = FakeSSH(
                    {
                        _rmkit_cn.CONFIG_PATH: original,
                        _rmkit_cn.QM_PATH: self.STOCK_QM,
                    },
                    fail_transfer_at=failure_number,
                )
                with self.assertRaisesRegex(IOError, "simulated upload failure"):
                    _rmkit_cn.enable_localization(ssh, self.make_qm())
                self.assertEqual(ssh.files[_rmkit_cn.CONFIG_PATH], original)
                self.assertEqual(ssh.files[_rmkit_cn.QM_PATH], self.STOCK_QM)
                self.assertNotIn(_rmkit_cn.BACKUP_READY_PATH, ssh.files)
                self.assertNotIn(f"{_rmkit_cn.QM_PATH}.tmp", ssh.files)
                self.assertNotIn(f"{_rmkit_cn.CONFIG_PATH}.tmp", ssh.files)

    def test_retry_failure_preserves_existing_backup_marker(self):
        ssh = FakeSSH(
            {
                _rmkit_cn.CONFIG_PATH: b"[General]\nlanguage=de_DE\n",
                **self.managed_files(),
            },
            fail_transfer_at=1,
        )

        with self.assertRaisesRegex(IOError, "simulated upload failure"):
            _rmkit_cn.enable_localization(ssh, self.make_qm())

        self.assertIn(_rmkit_cn.BACKUP_READY_PATH, ssh.files)
        self.assertEqual(ssh.files[_rmkit_cn.BACKUP_QM_PATH], self.STOCK_QM)
        self.assertEqual(ssh.files[_rmkit_cn.QM_PATH], self.STOCK_QM)

    def test_incompatible_firmware_blocks_mutation(self):
        ssh = FakeSSH(
            {_rmkit_cn.CONFIG_PATH: b"[General]\n"},
            firmware="20260612085812",
        )
        before = dict(ssh.files)

        with self.assertRaisesRegex(RuntimeError, "20260612085811"):
            _rmkit_cn.enable_localization(ssh, self.make_qm())
        with self.assertRaisesRegex(RuntimeError, "20260612085811"):
            _rmkit_cn.restore_localization(ssh)

        self.assertEqual(ssh.files, before)
        self.assertFalse(any(kind == "transfer" for kind, _value in ssh.events))

    def test_status_probe_is_read_only_and_rejects_unmanaged_localized_qm(self):
        ssh = self.make_ssh()
        before = dict(ssh.files)

        self.assertEqual(
            _rmkit_cn.get_localization_status(ssh).state,
            _rmkit_cn.LocalizationState.NOT_INSTALLED,
        )
        self.assertEqual(ssh.files, before)
        self.assertFalse(any(kind == "transfer" for kind, _value in ssh.events))
        commands = [value for kind, value in ssh.events if kind == "exec"]
        self.assertEqual(
            commands,
            [
                "cat /etc/version",
                f"sha256sum {_rmkit_cn.QM_PATH}",
                _rmkit_cn.PRIMARY_FONT_COMMAND,
                _rmkit_cn.CJK_FONT_LIST_COMMAND,
            ],
        )

        ssh.files[_rmkit_cn.QM_PATH] = self.LOCALIZED_QM
        status = _rmkit_cn.get_localization_status(ssh)
        self.assertEqual(status.state, _rmkit_cn.LocalizationState.RECOVERY_REQUIRED)
        self.assertIn("缺少可还原的备份", status.detail)

    def test_missing_font_without_selection_performs_no_writes(self):
        ssh = self.make_ssh(cjk_available=False)
        before = dict(ssh.files)

        with self.assertRaisesRegex(RuntimeError, "未选择"):
            _rmkit_cn.enable_localization(ssh, self.make_qm())

        self.assertEqual(ssh.files, before)
        self.assertFalse(any(kind == "transfer" for kind, _value in ssh.events))
        self.assertNotIn(("exec", "systemctl stop xochitl"), ssh.events)
        self.assertFalse(
            any(
                kind == "exec"
                and value.startswith(
                    ("mkdir ", "cp ", "mv ", "rm ", "touch ", "chmod ", "fc-cache ", "mount ", "systemctl ")
                )
                for kind, value in ssh.events
            )
        )
        self.assertEqual(ssh.close_count, 0)

    def test_detection_checks_active_sans_serif_not_any_cjk_font(self):
        other_cjk = "/home/root/.local/share/fonts/other-cjk.otf"
        ssh = self.make_ssh(
            cjk_available=False,
            active_font="/usr/share/fonts/latin-ui.otf",
            cjk_files=(other_cjk,),
        )
        before = dict(ssh.files)

        status = _rmkit_cn.get_localization_status(ssh)
        self.assertFalse(status.has_cjk_font)
        ssh.active_font = other_cjk
        self.assertTrue(_rmkit_cn.get_localization_status(ssh).has_cjk_font)
        self.assertEqual(ssh.files, before)
        self.assertFalse(any(kind == "transfer" for kind, _value in ssh.events))

    def test_native_cjk_matching_is_separate_from_primary_font_coverage(self):
        latin = "/usr/share/fonts/ttf/noto/NotoSans-VariableFont_wdth,wght.ttf"
        chinese = "/usr/share/fonts/ttf/noto/NotoSansSC-VariableFont_wght.ttf"
        for listed, matched, languages, expected in (
            ((chinese + "\n") * 10, chinese, "en|zh-cn|zh-tw\n", True),
            (chinese + "\n", chinese, "en\nen|zh-cn\n", True),
            ("", chinese, "en|zh-cn\n", False),
            (chinese + "\n", latin, "en\n", False),
            (chinese + "\n", "", "en|zh-cn\n", False),
            (chinese + "\n", chinese, "", False),
            (chinese + "\n", chinese, "en|zh-tw\n", False),
        ):
            with self.subTest(listed=listed, matched=matched, languages=languages):
                def execute(command):
                    if command == _rmkit_cn.PRIMARY_FONT_COMMAND:
                        return latin + "\n"
                    if command == _rmkit_cn.CJK_FONT_LIST_COMMAND:
                        return listed
                    if command.startswith("fc-match "):
                        return latin + "\n" + matched + "\n"
                    if command.startswith("fc-scan --format="):
                        self.assertEqual(shlex.split(command)[-1], chinese)
                        return languages
                    self.fail(command)

                ssh = Mock(exec_checked=Mock(side_effect=execute))
                self.assertEqual(_rmkit_cn.has_localization_cjk_font(ssh), expected)
                self.assertFalse(_rmkit_cn.has_cjk_font(ssh))
                if expected:
                    self.assertEqual(sum(
                        call.args[0].startswith("fc-scan ")
                        for call in ssh.exec_checked.call_args_list
                    ), 1)
                ssh.transfer_file.assert_not_called()

    def test_native_cjk_probe_does_not_hide_unreadable_fonts_or_partial_matches(self):
        chinese = "/usr/share/fonts/noto-sc.ttf"
        ssh = Mock(exec_checked=Mock(side_effect=[chinese + "\n", chinese + "\n", "latin.ttf\n"]))
        self.assertFalse(_rmkit_cn.has_localization_cjk_font(ssh))
        ssh.exec_checked.side_effect = [chinese + "\n"] * 3 + [OSError("font unreadable")]
        with self.assertRaisesRegex(OSError, "font unreadable"):
            _rmkit_cn.has_localization_cjk_font(ssh)

    def test_user_owned_active_cjk_font_is_preserved_without_font_writes(self):
        user_font = "/home/root/.local/share/fonts/user-ui.ttf"
        user_config = b"<fontconfig>user-owned</fontconfig>\n"
        ssh = self.make_ssh(
            active_font=user_font,
            cjk_files=(user_font,),
            cjk_available=False,
        )
        ssh.files[_rmkit_cn.FONTCONFIG_FILE] = user_config

        _rmkit_cn.enable_localization(ssh, self.make_qm())

        self.assertEqual(ssh.files[_rmkit_cn.FONTCONFIG_FILE], user_config)
        self.assertNotIn(_rmkit_cn.FONT_MARKER_PATH, ssh.files)
        self.assertNotIn(_rmkit_cn.FONTCONFIG_BACKUP_PATH, ssh.files)
        self.assertFalse(
            any(
                kind == "transfer" and value.startswith(_rmkit_cn.FONT_DIR)
                for kind, value in ssh.events
            )
        )

    def test_restore_recovers_preexisting_fontconfig_byte_for_byte(self):
        font_data = b"managed-full-ui-font"
        original_fontconfig = b"\x00<fontconfig>exact user bytes</fontconfig>\r\n"
        ssh = self.make_ssh(cjk_available=False, cjk_font_data=(font_data,))
        ssh.files[_rmkit_cn.FONTCONFIG_FILE] = original_fontconfig

        _rmkit_cn.enable_localization(
            ssh,
            self.make_qm(),
            self.make_font(font_data, "managed.otf"),
            "Managed Full UI",
        )
        self.assertEqual(
            ssh.files[_rmkit_cn.FONTCONFIG_BACKUP_PATH], original_fontconfig
        )

        _rmkit_cn.restore_localization(ssh)

        self.assertEqual(ssh.files[_rmkit_cn.FONTCONFIG_FILE], original_fontconfig)
        self.assertNotIn(_rmkit_cn.FONTCONFIG_BACKUP_PATH, ssh.files)
        self.assertNotIn(_rmkit_cn.FONT_MARKER_PATH, ssh.files)

    def test_restore_removes_generated_fontconfig_when_none_existed(self):
        font_data = b"managed-ui-font-without-prior-config"
        ssh = self.make_ssh(cjk_available=False, cjk_font_data=(font_data,))

        _rmkit_cn.enable_localization(
            ssh,
            self.make_qm(),
            self.make_font(font_data),
            "Managed UI Font",
        )
        self.assertIn(_rmkit_cn.FONTCONFIG_FILE, ssh.files)

        _rmkit_cn.restore_localization(ssh)

        self.assertNotIn(_rmkit_cn.FONTCONFIG_FILE, ssh.files)
        self.assertNotIn(_rmkit_cn.FONT_MARKER_PATH, ssh.files)
        self.assertNotIn(_rmkit_cn.SYSTEM_FONT_PATHS[".ttf"], ssh.files)
        self.assertNotIn(_rmkit_cn.SYSTEM_FONTCONFIG_FILE, ssh.files)

    def test_selected_cjk_font_is_verified_before_translation(self):
        font_data = b"user-selected-cjk-font"
        ssh = self.make_ssh(cjk_available=False)
        ssh.cjk_font_data.add(font_data)

        result = _rmkit_cn.enable_localization(
            ssh, self.make_qm(), self.make_font(font_data), "Selected UI Font"
        )

        self.assertTrue(result.has_cjk_font)
        self.assertEqual(
            ssh.files[_rmkit_cn.CUSTOM_FONT_PATHS[".ttf"]], font_data
        )
        marker = json.loads(ssh.files[_rmkit_cn.FONT_MARKER_PATH])
        self.assertEqual(marker["path"], _rmkit_cn.CUSTOM_FONT_PATHS[".ttf"])
        self.assertEqual(marker["sha256"], hashlib.sha256(font_data).hexdigest())
        self.assertFalse(marker["had_fontconfig"])
        self.assertEqual(
            ssh.files[_rmkit_cn.SYSTEM_FONT_PATHS[".ttf"]], font_data
        )
        self.assertIn(
            b"owner: localization",
            ssh.files[_rmkit_cn.SYSTEM_FONTCONFIG_FILE],
        )
        stop_index = ssh.events.index(("exec", "systemctl stop xochitl"))
        cache_index = next(
            i
            for i, event in enumerate(ssh.events)
            if event[0] == "exec" and event[1].startswith("fc-cache -f -v ")
        )
        validation_index = max(
            i
            for i, event in enumerate(ssh.events)
            if event == ("exec", _rmkit_cn.CJK_FONT_LIST_COMMAND)
        )
        translation_index = ssh.events.index(
            ("transfer", f"{_rmkit_cn.QM_PATH}.tmp")
        )
        self.assertLess(cache_index, stop_index)
        self.assertLess(validation_index, stop_index)
        self.assertLess(validation_index, translation_index)
        commands = "\n".join(value for kind, value in ssh.events if kind == "exec")
        self.assertIn(_rmkit_cn.FONTCONFIG_FILE, ssh.files)
        target = _rmkit_cn.CUSTOM_FONT_PATHS[".ttf"]
        private_family = "rmtool UI Font (Selected UI Font)"
        config = ssh.files[_rmkit_cn.FONTCONFIG_FILE].decode("utf-8")
        self.assertIn(f"<string>{target}</string>", config)
        self.assertIn(
            f"<prefer><family>{private_family}</family></prefer>",
            config,
        )
        for pattern in _rmkit_cn.FONT_OVERRIDE_MATCH_PATTERNS:
            self.assertIn(
                "fc-match --format='%{file}\\n' "
                f"{shlex.quote(pattern)} | head -n 1",
                commands,
            )
        self.assertNotIn("restart", commands)
        self.assertNotIn("reboot", commands)

    def test_font_without_cjk_coverage_is_removed_before_translation_writes(self):
        ssh = self.make_ssh(cjk_available=False)
        before = dict(ssh.files)

        with self.assertRaisesRegex(RuntimeError, "主界面字体"):
            _rmkit_cn.enable_localization(
                ssh, self.make_qm(), self.make_font(b"latin-only"), "Latin Only"
            )

        self.assertEqual(ssh.files, before)
        self.assertNotIn(("exec", "systemctl stop xochitl"), ssh.events)
        self.assertFalse(
            any(
                kind == "transfer"
                and value in (f"{_rmkit_cn.QM_PATH}.tmp", f"{_rmkit_cn.CONFIG_PATH}.tmp")
                for kind, value in ssh.events
            )
        )
        self.assertGreaterEqual(
            sum(
                kind == "exec" and value.startswith("fc-cache -f -v ")
                for kind, value in ssh.events
            ),
            2,
        )

    def test_managed_font_match_failure_rolls_back_before_translation_writes(self):
        font_data = b"managed-font-with-cjk"
        mismatched_pattern = _rmkit_cn.FONT_OVERRIDE_MATCH_PATTERNS[1]
        ssh = self.make_ssh(cjk_available=False)
        ssh.cjk_font_data.add(font_data)
        ssh.font_match_paths[mismatched_pattern] = "/usr/share/fonts/older-name.ttf"
        before = dict(ssh.files)

        with self.assertRaisesRegex(RuntimeError, "字体匹配校验失败"):
            _rmkit_cn.enable_localization(
                ssh,
                self.make_qm(),
                self.make_font(font_data),
                "Duplicate Managed Family",
            )

        self.assertEqual(ssh.files, before)
        self.assertNotIn(("exec", "systemctl stop xochitl"), ssh.events)
        self.assertFalse(
            any(
                kind == "transfer"
                and value
                in (f"{_rmkit_cn.QM_PATH}.tmp", f"{_rmkit_cn.CONFIG_PATH}.tmp")
                for kind, value in ssh.events
            )
        )

    def test_corrupt_remote_font_is_removed_before_cache_or_translation(self):
        font_data = b"valid-local-cjk-font"
        ssh = FakeSSH(
            {
                _rmkit_cn.CONFIG_PATH: b"[General]\n",
                _rmkit_cn.QM_PATH: self.STOCK_QM,
            },
            cjk_available=False,
            cjk_font_data=(font_data,),
            corrupt_transfer_at=2,
        )

        with self.assertRaisesRegex(RuntimeError, "上传后校验失败"):
            _rmkit_cn.enable_localization(
                ssh, self.make_qm(), self.make_font(font_data), "Corrupt Font"
            )

        self.assertNotIn(_rmkit_cn.CUSTOM_FONT_PATHS[".ttf"], ssh.files)
        self.assertNotIn(_rmkit_cn.FONT_MARKER_PATH, ssh.files)
        self.assertNotIn(("exec", "systemctl stop xochitl"), ssh.events)
        self.assertEqual(
            sum(
                kind == "exec" and value.startswith("fc-cache -f -v ")
                for kind, value in ssh.events
            ),
            1,
        )

    def test_enabled_translation_can_repair_only_the_missing_font(self):
        font_data = b"repair-cjk-font"
        ssh = FakeSSH(
            {
                _rmkit_cn.CONFIG_PATH: b"[General]\nlanguage=fr_FR\n",
                **self.managed_files(),
            },
            cjk_available=False,
            cjk_font_data=(font_data,),
        )
        config_before = ssh.files[_rmkit_cn.CONFIG_PATH]
        qm_before = ssh.files[_rmkit_cn.QM_PATH]

        result = _rmkit_cn.enable_localization(
            ssh,
            "missing-qm-is-not-needed",
            self.make_font(font_data, "repair.otf"),
            "Repair UI Font",
        )

        self.assertEqual(result.state, _rmkit_cn.LocalizationState.ENABLED)
        self.assertTrue(result.has_cjk_font)
        self.assertEqual(ssh.files[_rmkit_cn.CONFIG_PATH], config_before)
        self.assertEqual(ssh.files[_rmkit_cn.QM_PATH], qm_before)
        transferred = [value for kind, value in ssh.events if kind == "transfer"]
        self.assertNotIn(f"{_rmkit_cn.QM_PATH}.tmp", transferred)
        self.assertNotIn(f"{_rmkit_cn.CONFIG_PATH}.tmp", transferred)
        self.assertNotIn(("exec", "systemctl stop xochitl"), ssh.events)

    def test_replacing_managed_font_at_same_path_preserves_original_backup(self):
        old_font = b"old-managed-font"
        new_font = b"new-managed-cjk-font"
        target = _rmkit_cn.CUSTOM_FONT_PATHS[".ttf"]
        original_fontconfig = b"user-fontconfig\x00\r\n"
        managed_fontconfig = b"<fontconfig>old managed override</fontconfig>\n"
        old_marker = json.dumps(
            {
                "path": target,
                "sha256": hashlib.sha256(old_font).hexdigest(),
                "had_fontconfig": True,
            },
            separators=(",", ":"),
        ).encode("ascii")
        ssh = FakeSSH(
            {
                _rmkit_cn.CONFIG_PATH: b"[General]\nlanguage=fr_FR\n",
                **self.managed_files(),
                target: old_font,
                _rmkit_cn.FONTCONFIG_FILE: managed_fontconfig,
                _rmkit_cn.FONTCONFIG_BACKUP_PATH: original_fontconfig,
                _rmkit_cn.FONT_MARKER_PATH: old_marker,
            },
            cjk_available=False,
            cjk_font_data=(new_font,),
        )
        config_before = ssh.files[_rmkit_cn.CONFIG_PATH]
        qm_before = ssh.files[_rmkit_cn.QM_PATH]

        result = _rmkit_cn.enable_localization(
            ssh,
            "translation-is-already-installed",
            self.make_font(new_font, "replacement.ttf"),
            "Replacement UI Font",
        )

        self.assertTrue(result.has_cjk_font)
        self.assertEqual(ssh.files[target], new_font)
        self.assertEqual(
            ssh.files[_rmkit_cn.FONTCONFIG_BACKUP_PATH], original_fontconfig
        )
        self.assertEqual(ssh.files[_rmkit_cn.CONFIG_PATH], config_before)
        self.assertEqual(ssh.files[_rmkit_cn.QM_PATH], qm_before)
        marker = json.loads(ssh.files[_rmkit_cn.FONT_MARKER_PATH])
        self.assertEqual(marker["sha256"], hashlib.sha256(new_font).hexdigest())
        self.assertFalse(
            any(path.endswith(".rmtool-rollback") for path in ssh.files)
        )

    def test_same_path_replacement_failures_restore_font_config_and_marker(self):
        old_font = b"old-managed-font"
        new_font = b"new-managed-cjk-font"
        target = _rmkit_cn.CUSTOM_FONT_PATHS[".ttf"]
        old_marker = json.dumps(
            {
                "path": target,
                "sha256": hashlib.sha256(old_font).hexdigest(),
                "had_fontconfig": True,
            },
            separators=(",", ":"),
        ).encode("ascii")

        for failure_number in (1, 2, 3):
            with self.subTest(failure_number=failure_number):
                ssh = FakeSSH(
                    {
                        _rmkit_cn.CONFIG_PATH: b"[General]\nlanguage=fr_FR\n",
                        **self.managed_files(),
                        target: old_font,
                        _rmkit_cn.FONTCONFIG_FILE: b"old managed fontconfig",
                        _rmkit_cn.FONTCONFIG_BACKUP_PATH: b"original user fontconfig",
                        _rmkit_cn.FONT_MARKER_PATH: old_marker,
                    },
                    cjk_available=False,
                    cjk_font_data=(new_font,),
                    fail_transfer_at=failure_number,
                )
                before = dict(ssh.files)

                with self.assertRaisesRegex(IOError, "simulated upload failure"):
                    _rmkit_cn.enable_localization(
                        ssh,
                        "translation-is-already-installed",
                        self.make_font(new_font, "replacement.ttf"),
                        "Replacement UI Font",
                    )

                self.assertEqual(ssh.files, before)
                self.assertFalse(
                    any(
                        kind == "transfer"
                        and value
                        in (
                            f"{_rmkit_cn.QM_PATH}.tmp",
                            f"{_rmkit_cn.CONFIG_PATH}.tmp",
                        )
                        for kind, value in ssh.events
                    )
                )

    def test_same_path_validation_failure_restores_previous_managed_font(self):
        old_font = b"old-managed-font"
        invalid_font = b"new-font-without-cjk"
        target = _rmkit_cn.CUSTOM_FONT_PATHS[".ttf"]
        old_marker = json.dumps(
            {
                "path": target,
                "sha256": hashlib.sha256(old_font).hexdigest(),
                "had_fontconfig": False,
            },
            separators=(",", ":"),
        ).encode("ascii")
        ssh = FakeSSH(
            {
                _rmkit_cn.CONFIG_PATH: b"[General]\nlanguage=fr_FR\n",
                **self.managed_files(),
                target: old_font,
                _rmkit_cn.FONTCONFIG_FILE: b"old managed fontconfig",
                _rmkit_cn.FONT_MARKER_PATH: old_marker,
            },
            cjk_available=False,
        )
        before = dict(ssh.files)

        with self.assertRaisesRegex(RuntimeError, "主界面字体"):
            _rmkit_cn.enable_localization(
                ssh,
                "translation-is-already-installed",
                self.make_font(invalid_font, "replacement.ttf"),
                "Invalid UI Font",
            )

        self.assertEqual(ssh.files, before)

    def test_font_and_fontconfig_uploads_are_staged_before_replacement(self):
        target = _rmkit_cn.CUSTOM_FONT_PATHS[".ttf"]
        ssh = FakeSSH(
            {
                target: b"existing font",
                _rmkit_cn.FONTCONFIG_FILE: b"existing fontconfig",
            },
            fail_transfer_at=2,
        )
        with tempfile.NamedTemporaryFile(delete=False) as config_file:
            config_file.write(b"new fontconfig")
            config_path = config_file.name
        self.addCleanup(Path(config_path).unlink, missing_ok=True)

        with self.assertRaisesRegex(IOError, "simulated upload failure"):
            _rmkit_cn.upload_font(
                ssh,
                self.make_font(b"new font"),
                _rmkit_cn.FONT_DIR,
                Path(target).name,
                fontconfig_local_path=config_path,
                fontconfig_remote_path=_rmkit_cn.FONTCONFIG_FILE,
            )

        self.assertEqual(ssh.files[target], b"existing font")
        self.assertEqual(
            ssh.files[_rmkit_cn.FONTCONFIG_FILE], b"existing fontconfig"
        )
        self.assertNotIn(f"{target}.tmp", ssh.files)
        self.assertNotIn(f"{_rmkit_cn.FONTCONFIG_FILE}.tmp", ssh.files)
        self.assertFalse(
            any(
                command.startswith("mount -o remount,")
                for kind, command in ssh.events if kind == "exec"
            )
        )

    def test_font_upload_remounts_only_for_root_filesystem_targets(self):
        ssh = FakeSSH()
        _rmkit_cn.upload_font(
            ssh,
            self.make_font(b"root font"),
            "/usr/share/fonts/rmtool",
            "root.ttf",
            refresh_cache=False,
        )
        commands = [command for kind, command in ssh.events if kind == "exec"]
        self.assertIn("mount -o remount,rw /", commands)
        self.assertIn("mount -o remount,ro /", commands)

    def test_user_font_override_uses_device_family_and_verifies_all_matches(self):
        target_dir = "/home/root/.local/share/fonts/"
        target = f"{target_dir}zwzt.ttf"
        ssh = FakeSSH(
            device_font_family="Linux Device Family",
            font_match_paths={
                pattern: target for pattern in _rmkit_cn.FONT_OVERRIDE_MATCH_PATTERNS
            },
        )

        result = _rmkit_cn.install_user_font_override(
            ssh,
            self.make_font(b"new user font"),
            target_dir,
            "zwzt.ttf",
        )

        self.assertEqual(result, target)
        self.assertEqual(ssh.files[target], b"new user font")
        config = ssh.files[_rmkit_cn.FONTCONFIG_FILE].decode("utf-8")
        private_family = "rmtool UI Font (Linux Device Family)"
        self.assertIn(f"<string>{target}</string>", config)
        self.assertIn(f"<string>{private_family}</string>", config)
        self.assertEqual(
            config.count(f"<prefer><family>{private_family}</family></prefer>"),
            2,
        )
        commands = [value for kind, value in ssh.events if kind == "exec"]
        for pattern in _rmkit_cn.FONT_OVERRIDE_MATCH_PATTERNS:
            self.assertIn(
                "fc-match --format='%{file}\\n' "
                f"{shlex.quote(pattern)} | head -n 1",
                commands,
            )
        self.assertFalse(any(".rmtool-" in path for path in ssh.files))

    def test_user_font_override_binds_renamed_font_with_existing_same_family(self):
        target_dir = "/home/root/.local/share/fonts/"
        target = f"{target_dir}renamed-upload.ttf"
        existing = f"{target_dir}existing-name.ttf"
        ssh = FakeSSH(
            {existing: b"existing font with same internal family"},
            device_font_family="Duplicate Family",
        )

        result = _rmkit_cn.install_user_font_override(
            ssh,
            self.make_font(b"new font with duplicate family"),
            target_dir,
            "renamed-upload.ttf",
        )

        self.assertEqual(result, target)
        self.assertEqual(ssh.files[existing], b"existing font with same internal family")
        config = ssh.files[_rmkit_cn.FONTCONFIG_FILE].decode("utf-8")
        self.assertIn(f"<string>{target}</string>", config)
        self.assertNotIn(f"<string>{existing}</string>", config)

    def test_home_only_user_font_override_skips_data_and_root_remount(self):
        ssh = FakeSSH(root_free_bytes=0)
        with patch.object(
            _rmkit_cn,
            "_prepare_system_font_mirror",
            side_effect=AssertionError("home-only mode must skip /data"),
        ):
            target = _rmkit_cn.install_user_font_override(
                ssh,
                self.make_font(b"home-only user font"),
                "/home/root/.local/share/fonts",
                "home-only.ttf",
                lock_screen_support=False,
            )

        self.assertIn(target, ssh.files)
        commands = [command for kind, command in ssh.events if kind == "exec"]
        self.assertNotIn(_rmkit_cn.SYSTEM_FONT_FREE_COMMAND, commands)
        self.assertFalse(
            any(command.startswith("mount -o remount,") for command in commands)
        )

    def test_fontconfig_override_normalizes_and_escapes_path_and_family(self):
        config = _rmkit_cn.fontconfig_override(
            "Family & <UI>",
            "/home/root/fonts/subdir/../Renamed & <UI>.ttf",
        )

        self.assertIn(
            "<string>/home/root/fonts/Renamed &amp; &lt;UI&gt;.ttf</string>",
            config,
        )
        self.assertIn(
            "<string>rmtool UI Font (Family &amp; &lt;UI&gt;)</string>",
            config,
        )
        self.assertIn(
            "<prefer><family>rmtool UI Font (Family &amp; &lt;UI&gt;)</family></prefer>",
            config,
        )

    def test_user_font_override_restores_previous_files_when_match_fails(self):
        target_dir = "/home/root/.local/share/fonts/"
        target = f"{target_dir}zwzt.ttf"
        original = {
            target: b"old user font",
            _rmkit_cn.FONTCONFIG_FILE: b"old user fontconfig",
        }
        match_paths = {
            pattern: target for pattern in _rmkit_cn.FONT_OVERRIDE_MATCH_PATTERNS
        }
        match_paths["reMarkable Sans:lang=zh-cn"] = "/usr/share/fonts/default.ttf"
        ssh = FakeSSH(
            original,
            device_font_family="Linux Device Family",
            font_match_paths=match_paths,
        )

        with self.assertRaisesRegex(RuntimeError, "字体匹配校验失败"):
            _rmkit_cn.install_user_font_override(
                ssh,
                self.make_font(b"new user font"),
                target_dir,
                "zwzt.ttf",
            )

        self.assertEqual(ssh.files, original)

    def test_user_font_inventory_lists_only_top_level_regular_fonts(self):
        font_dir = "/home/root/.local/share/fonts"
        active = f"{font_dir}/active.ttf"
        ssh = FakeSSH(
            {
                active: b"active",
                f"{font_dir}/other.otf": b"other",
                f"{font_dir}/notes.txt": b"not a font",
                f"{font_dir}/rmtool-localization/internal.otf": b"internal",
                _rmkit_cn.FONTCONFIG_FILE: _rmkit_cn.fontconfig_override(
                    "Duplicate Family", active
                ).encode("utf-8"),
            },
            device_font_family="Duplicate Family",
        )

        fonts = _rmkit_cn.list_user_fonts(ssh, font_dir)

        self.assertEqual([font.filename for font in fonts], ["active.ttf", "other.otf"])
        self.assertEqual([font.active for font in fonts], [True, False])

    def _trusted_328_identity(self):
        package = next(
            item
            for item in reading._trusted_catalog()
            if item.release_version.startswith("3.28.")
        )
        return tap.DeviceIdentity(
            package.firmware,
            package.platform,
            package.architecture,
            package.xochitl_sha256,
        )

    def test_epub_font_slot_refuses_unknown_firmware_before_writes(self):
        font_dir = "/home/root/.local/share/rmtool/fonts"
        target = f"{font_dir}/reader.ttf"
        ssh = FakeSSH({target: b"reader"})
        unknown = tap.DeviceIdentity("20990101000000", "ferrari", "aarch64", "f" * 64)

        with patch.object(tap, "get_device_identity", return_value=unknown), self.assertRaisesRegex(
            RuntimeError, "EPUB 字体菜单仅支持 Paper Pro / Move 已精确适配"
        ):
            _rmkit_cn.set_epub_font_slot(ssh, font_dir, "reader.ttf")

        self.assertEqual(ssh.events, [])
        self.assertEqual(ssh.symlinks, {})

    def test_epub_font_status_identity_failure_disables_only_epub_action(self):
        ssh = FakeSSH()

        with patch.object(
            tap, "get_device_identity", side_effect=RuntimeError("identity unavailable")
        ):
            status = _rmkit_cn.get_epub_font_slot_status(ssh)

        self.assertEqual(status.state, "unsupported")
        self.assertIn("无法确认", status.detail)
        self.assertEqual(ssh.events, [])
        self.assertEqual(ssh.symlinks, {})

    def test_epub_font_legacy_slots_migrate_in_order_to_dynamic_index(self):
        font_dir = "/home/root/.local/share/rmtool/fonts"
        first = f"{font_dir}/first.ttf"
        third = f"{font_dir}/third.ttf"
        ssh = FakeSSH(
            {
                first: b"first",
                third: b"third",
                _rmkit_cn._epub_font_label_path(3): "中文名称".encode(),
            },
            symlinks={
                _rmkit_cn._epub_font_slot_path(1): first,
                _rmkit_cn._epub_font_slot_path(3): third,
            },
        )

        with patch.object(
            tap, "get_device_identity", return_value=self._trusted_328_identity()
        ):
            status = _rmkit_cn.get_epub_font_slot_status(ssh)

        self.assertEqual(
            status.slots,
            (
                _rmkit_cn.EpubFontSlot(1, first, "first"),
                _rmkit_cn.EpubFontSlot(2, third, "中文名称"),
            ),
        )
        self.assertNotIn(_rmkit_cn.EPUB_FONT_INDEX_PATH, ssh.files)
        _rmkit_cn._epub_font_slots(ssh, migrate_legacy=True)
        index = json.loads(ssh.files[_rmkit_cn.EPUB_FONT_INDEX_PATH])
        self.assertEqual(index["schema"], 1)
        self.assertEqual([item["path"] for item in index["fonts"]], [first, third])
        self.assertEqual(
            ssh.symlinks[_rmkit_cn._epub_font_slot_path(3)], third
        )

    def test_epub_font_dynamic_index_adds_more_than_three_and_deduplicates(self):
        font_dir = "/home/root/.local/share/rmtool/fonts"
        files = {
            f"{font_dir}/{number}.ttf": str(number).encode()
            for number in range(1, 6)
        }
        ssh = FakeSSH(files, device_font_family="设备字体")

        with patch.object(
            tap, "get_device_identity", return_value=self._trusted_328_identity()
        ):
            for number in range(1, 6):
                result = _rmkit_cn.set_epub_font_slot(
                    ssh, font_dir, f"{number}.ttf"
                )
            duplicate = _rmkit_cn.set_epub_font_slot(ssh, font_dir, "3.ttf")

        self.assertEqual(len(result.slots), 5)
        self.assertEqual(duplicate.slots, result.slots)
        self.assertEqual(
            [slot.target_path for slot in result.slots], list(files)
        )
        self.assertTrue(all(slot.label == "设备字体" for slot in result.slots))
        self.assertIn("5 项", result.detail)

    def test_epub_font_assignment_does_not_probe_system_font_space(self):
        font_dir = "/home/root/.local/share/rmtool/fonts"
        ssh = FakeSSH({f"{font_dir}/reader.ttf": b"reader"})

        with patch.object(
            tap, "get_device_identity", return_value=self._trusted_328_identity()
        ), patch.object(
            _rmkit_cn,
            "_prepare_system_font_mirror",
            side_effect=AssertionError("EPUB fonts must not use /data mirror checks"),
        ):
            result = _rmkit_cn.set_epub_font_slot(ssh, font_dir, "reader.ttf")

        self.assertEqual(len(result.slots), 1)
        self.assertEqual(result.slots[0].target_path, f"{font_dir}/reader.ttf")

    def test_bundled_fallback_font_requires_its_verified_asset(self):
        asset = (
            Path(__file__).resolve().parents[1]
            / "assets"
            / "fonts"
            / _rmkit_cn.BUNDLED_FALLBACK_FONT_NAME
        )
        ssh = FakeSSH()

        with patch.object(_rmkit_cn, "_install_managed_font") as install, patch.object(
            _rmkit_cn, "has_cjk_font", return_value=True
        ):
            _rmkit_cn.install_bundled_fallback_font(ssh, str(asset), "Fallback CJK")

        install.assert_called_once_with(
            ssh,
            str(asset),
            "Fallback CJK",
            preserve_previous_managed_font=True,
            lock_screen_support=True,
            owner=_rmkit_cn.FONT_OWNER_NATIVE_CHINESE,
        )

        with patch.object(_rmkit_cn, "_install_managed_font") as install, patch.object(
            _rmkit_cn, "has_cjk_font", return_value=True
        ):
            _rmkit_cn.install_bundled_fallback_font(
                ssh,
                str(asset),
                "Fallback CJK",
                lock_screen_support=False,
            )

        install.assert_called_once_with(
            ssh,
            str(asset),
            "Fallback CJK",
            preserve_previous_managed_font=True,
            lock_screen_support=False,
            owner=_rmkit_cn.FONT_OWNER_NATIVE_CHINESE,
        )

        wrong = self.make_font(b"not the bundled font", _rmkit_cn.BUNDLED_FALLBACK_FONT_NAME)
        with patch.object(_rmkit_cn, "_install_managed_font") as install:
            with self.assertRaisesRegex(RuntimeError, "兜底字体校验失败"):
                _rmkit_cn.install_bundled_fallback_font(ssh, wrong)
        install.assert_not_called()

    def test_home_only_managed_font_skips_data_capacity_and_root_remount(self):
        font_data = b"home-only CJK font"
        ssh = FakeSSH(
            cjk_available=False,
            cjk_font_data=(font_data,),
            root_free_bytes=0,
        )
        with patch.object(
            _rmkit_cn,
            "_prepare_system_font_mirror",
            side_effect=AssertionError("home-only mode must skip /data capacity"),
        ):
            _rmkit_cn._install_managed_font(
                ssh,
                self.make_font(font_data, "home-only.otf"),
                "Home-only CJK",
                lock_screen_support=False,
            )

        self.assertIn(_rmkit_cn.CUSTOM_FONT_PATHS[".otf"], ssh.files)
        commands = [command for kind, command in ssh.events if kind == "exec"]
        self.assertNotIn(_rmkit_cn.SYSTEM_FONT_FREE_COMMAND, commands)
        self.assertFalse(
            any(command.startswith("mount -o remount,") for command in commands)
        )

    def test_epub_font_display_name_prefers_chinese_family_then_family_then_filename(self):
        remote_path = "/home/root/.local/share/rmtool/fonts/reader.ttf"
        chinese = SimpleNamespace(
            exec_checked=lambda _command: (
                'family: "Reader Sans"(s) "阅读黑体"(s)\n'
                'familylang: "en"(s) "zh-cn"(s)\n'
            )
        )
        family = SimpleNamespace(
            exec_checked=lambda _command: 'family: "Reader Sans"(s)\n'
        )
        filename = SimpleNamespace(exec_checked=lambda _command: "")

        self.assertEqual(
            _rmkit_cn._epub_font_display_label(chinese, remote_path, "reader.ttf"),
            "阅读黑体",
        )
        self.assertEqual(
            _rmkit_cn._epub_font_display_label(family, remote_path, "reader.ttf"),
            "Reader Sans",
        )
        self.assertEqual(
            _rmkit_cn._epub_font_display_label(filename, remote_path, "阅读宋体.ttf"),
            "阅读宋体",
        )

    def test_epub_font_remove_compacts_dynamic_order(self):
        font_dir = "/home/root/.local/share/rmtool/fonts"
        targets = tuple(f"{font_dir}/{name}.ttf" for name in ("a", "b", "c", "d"))
        slots = tuple(
            _rmkit_cn.EpubFontSlot(number, target, f"字体 {number}")
            for number, target in enumerate(targets, start=1)
        )
        ssh = FakeSSH(
            {
                **dict.fromkeys(targets, b"font"),
                _rmkit_cn.EPUB_FONT_INDEX_PATH: _rmkit_cn._epub_font_index_data(slots),
            }
        )

        with patch.object(
            tap, "get_device_identity", return_value=self._trusted_328_identity()
        ):
            result = _rmkit_cn.remove_epub_font_slot(ssh, font_dir, "b.ttf")

        self.assertEqual(
            result.slots,
            (
                _rmkit_cn.EpubFontSlot(1, targets[0], "字体 1"),
                _rmkit_cn.EpubFontSlot(2, targets[2], "字体 3"),
                _rmkit_cn.EpubFontSlot(3, targets[3], "字体 4"),
            ),
        )

    def test_epub_font_invalid_index_fails_closed_without_replacing_it(self):
        font_dir = "/home/root/.local/share/rmtool/fonts"
        target = f"{font_dir}/reader.ttf"
        invalid = json.dumps(
            {
                "schema": 1,
                "fonts": [
                    {"path": target, "label": "reader"},
                    {"path": target, "label": "duplicate"},
                ],
            }
        ).encode()
        ssh = FakeSSH({target: b"reader", _rmkit_cn.EPUB_FONT_INDEX_PATH: invalid})

        with patch.object(
            tap, "get_device_identity", return_value=self._trusted_328_identity()
        ):
            status = _rmkit_cn.get_epub_font_slot_status(ssh)
            with self.assertRaisesRegex(RuntimeError, "重复引用"):
                _rmkit_cn.set_epub_font_slot(ssh, font_dir, "reader.ttf")

        self.assertEqual(status.state, "invalid")
        self.assertEqual(ssh.files[_rmkit_cn.EPUB_FONT_INDEX_PATH], invalid)
        self.assertFalse(any(".rmtool-" in path for path in ssh.files))

    def test_epub_font_index_rejects_untrusted_mode_and_owner(self):
        font_dir = "/home/root/.local/share/rmtool/fonts"
        target = f"{font_dir}/reader.ttf"
        slots = (_rmkit_cn.EpubFontSlot(1, target, "reader"),)
        data = _rmkit_cn._epub_font_index_data(slots)
        identity = self._trusted_328_identity()

        for mode, owner in ((stat.S_IFREG | 0o600, (0, 0)), (stat.S_IFREG | 0o644, (1000, 0))):
            with self.subTest(mode=mode, owner=owner):
                ssh = FakeSSH(
                    {target: b"reader", _rmkit_cn.EPUB_FONT_INDEX_PATH: data},
                    file_modes={_rmkit_cn.EPUB_FONT_INDEX_PATH: mode},
                    file_owners={_rmkit_cn.EPUB_FONT_INDEX_PATH: owner},
                )
                with patch.object(tap, "get_device_identity", return_value=identity):
                    status = _rmkit_cn.get_epub_font_slot_status(ssh)
                self.assertEqual(status.state, "invalid")
                self.assertIn("不可信", status.detail)
                self.assertEqual(ssh.files[_rmkit_cn.EPUB_FONT_INDEX_PATH], data)

    def test_epub_font_index_rejects_untrusted_target_owner(self):
        font_dir = "/home/root/.local/share/rmtool/fonts"
        target = f"{font_dir}/reader.ttf"
        slots = (_rmkit_cn.EpubFontSlot(1, target, "reader"),)
        ssh = FakeSSH(
            {
                target: b"reader",
                _rmkit_cn.EPUB_FONT_INDEX_PATH: _rmkit_cn._epub_font_index_data(slots),
            },
            file_owners={target: (1000, 1000)},
        )
        with patch.object(
            tap, "get_device_identity", return_value=self._trusted_328_identity()
        ):
            status = _rmkit_cn.get_epub_font_slot_status(ssh)
        self.assertEqual(status.state, "stale")
        self.assertIn("字体状态不可信", status.detail)

    def test_epub_font_index_refuses_unsafe_parent_before_transfer(self):
        font_dir = _rmkit_cn.USER_FONT_REPOSITORY
        target = f"{font_dir}/reader.ttf"
        ssh = FakeSSH(
            {target: b"reader"},
            fail_exec_once_contains=(
                "if [ -e /home/root/.local/share/rmtool ];",
            ),
        )
        with patch.object(
            tap, "get_device_identity", return_value=self._trusted_328_identity()
        ):
            with self.assertRaisesRegex(RuntimeError, "目录状态不安全"):
                _rmkit_cn.set_epub_font_slot(ssh, font_dir, "reader.ttf")
        self.assertNotIn(_rmkit_cn.EPUB_FONT_INDEX_PATH, ssh.files)
        self.assertEqual(ssh.transfer_count, 0)

    def test_epub_font_index_write_rolls_back_ambiguous_rename(self):
        font_dir = "/home/root/.local/share/rmtool/fonts"
        first = f"{font_dir}/first.ttf"
        second = f"{font_dir}/second.ttf"
        before = (_rmkit_cn.EpubFontSlot(1, first, "first"),)
        before_data = _rmkit_cn._epub_font_index_data(before)

        for failure_at in (1, 2):
            with self.subTest(failure_at=failure_at):
                ssh = FakeSSH(
                    {
                        first: b"first",
                        second: b"second",
                        _rmkit_cn.EPUB_FONT_INDEX_PATH: before_data,
                    },
                    fail_rename_after_at=failure_at,
                )
                with patch.object(
                    tap, "get_device_identity", return_value=self._trusted_328_identity()
                ), self.assertRaisesRegex(IOError, "rename response failure"):
                    _rmkit_cn.set_epub_font_slot(ssh, font_dir, "second.ttf")

                self.assertEqual(
                    ssh.files[_rmkit_cn.EPUB_FONT_INDEX_PATH], before_data
                )
                self.assertFalse(any(".rmtool-" in path for path in ssh.files))

    def test_epub_font_index_backup_cleanup_failure_restores_original(self):
        font_dir = _rmkit_cn.USER_FONT_REPOSITORY
        first = f"{font_dir}/first.ttf"
        second = f"{font_dir}/second.ttf"
        before = (_rmkit_cn.EpubFontSlot(1, first, "first"),)
        before_data = _rmkit_cn._epub_font_index_data(before)
        ssh = FakeSSH(
            {
                first: b"first",
                second: b"second",
                _rmkit_cn.EPUB_FONT_INDEX_PATH: before_data,
            },
            fail_remove_before_at=1,
        )
        with patch.object(
            tap, "get_device_identity", return_value=self._trusted_328_identity()
        ):
            with self.assertRaisesRegex(IOError, "simulated remove failure"):
                _rmkit_cn.set_epub_font_slot(ssh, font_dir, "second.ttf")

        self.assertEqual(ssh.files[_rmkit_cn.EPUB_FONT_INDEX_PATH], before_data)
        self.assertFalse(any(".rmtool-" in path for path in ssh.files))

    def test_epub_font_index_protects_upload_and_delete(self):
        font_dir = "/home/root/.local/share/rmtool/fonts"
        target = f"{font_dir}/reader.ttf"
        slots = (_rmkit_cn.EpubFontSlot(1, target, "reader"),)
        ssh = FakeSSH(
            {
                target: b"reader",
                _rmkit_cn.EPUB_FONT_INDEX_PATH: _rmkit_cn._epub_font_index_data(slots),
            }
        )

        with self.assertRaisesRegex(RuntimeError, "作为 EPUB 字体"):
            _rmkit_cn.upload_user_font(
                ssh,
                self.make_font(b"new", "reader.ttf"),
                font_dir,
                "reader.ttf",
            )
        with self.assertRaisesRegex(RuntimeError, "当前 EPUB 字体不能删除"):
            _rmkit_cn.delete_user_font(ssh, font_dir, "reader.ttf")

        self.assertEqual(ssh.files[target], b"reader")

    def test_user_font_inventory_protects_every_divergent_ui_match(self):
        font_dir = "/home/root/.local/share/fonts"
        first = f"{font_dir}/first.ttf"
        second = f"{font_dir}/second.otf"
        matches = {
            _rmkit_cn.FONT_OVERRIDE_MATCH_PATTERNS[0]: first,
            _rmkit_cn.FONT_OVERRIDE_MATCH_PATTERNS[1]: second,
            _rmkit_cn.FONT_OVERRIDE_MATCH_PATTERNS[2]: "/usr/share/fonts/default.ttf",
        }
        ssh = FakeSSH(
            {first: b"first", second: b"second"},
            font_match_paths=matches,
        )

        fonts = _rmkit_cn.list_user_fonts(ssh, font_dir)

        self.assertEqual([font.filename for font in fonts], ["first.ttf", "second.otf"])
        self.assertEqual([font.active for font in fonts], [True, True])
        for filename in ("first.ttf", "second.otf"):
            with self.subTest(filename=filename), self.assertRaisesRegex(
                RuntimeError, "当前系统字体不能删除"
            ):
                _rmkit_cn.delete_user_font(ssh, font_dir, filename)

    def test_upload_user_font_does_not_change_active_fontconfig_path(self):
        font_dir = "/home/root/.local/share/fonts"
        active = f"{font_dir}/active.ttf"
        config = _rmkit_cn.fontconfig_override("Same Family", active).encode("utf-8")
        ssh = FakeSSH(
            {active: b"active", _rmkit_cn.FONTCONFIG_FILE: config},
            device_font_family="Same Family",
        )

        uploaded = _rmkit_cn.upload_user_font(
            ssh, self.make_font(b"new font", "new.ttf"), font_dir, "new.ttf"
        )

        self.assertEqual(ssh.files[f"{font_dir}/new.ttf"], b"new font")
        self.assertEqual(ssh.files[_rmkit_cn.FONTCONFIG_FILE], config)
        self.assertFalse(uploaded.active)
        self.assertFalse(
            any(
                command.startswith("mount -o remount,")
                for kind, command in ssh.events if kind == "exec"
            )
        )

    def test_fresh_device_first_font_stays_outside_fontconfig_until_selected(self):
        font_dir = _rmkit_cn.USER_FONT_REPOSITORY
        target = f"{font_dir}/first-cjk.ttf"
        ssh = FakeSSH(cjk_available=False)

        def expose_uploaded_font(*_paths):
            ssh.active_font = target

        with patch.object(
            _rmkit_cn, "refresh_font_cache", side_effect=expose_uploaded_font
        ) as refresh:
            uploaded = _rmkit_cn.upload_user_font(
                ssh,
                self.make_font(b"first cjk font", "first-cjk.ttf"),
                font_dir,
                "first-cjk.ttf",
            )

        refresh.assert_not_called()
        self.assertEqual(ssh.files[target], b"first cjk font")
        self.assertFalse(uploaded.active)
        self.assertNotIn(_rmkit_cn.FONTCONFIG_FILE, ssh.files)

    def test_repository_second_upload_preserves_explicit_active_font(self):
        font_dir = _rmkit_cn.USER_FONT_REPOSITORY
        first = f"{font_dir}/first.ttf"
        second = f"{font_dir}/second.otf"
        ssh = FakeSSH({first: b"first font"})
        _rmkit_cn.set_active_user_font(ssh, font_dir, "first.ttf")
        active_before = _rmkit_cn._ui_font_match_paths(ssh)
        config_before = ssh.files[_rmkit_cn.FONTCONFIG_FILE]

        with patch.object(_rmkit_cn, "refresh_font_cache") as refresh:
            uploaded = _rmkit_cn.upload_user_font(
                ssh,
                self.make_font(b"second font", "second.otf"),
                font_dir,
                "second.otf",
            )

        refresh.assert_not_called()
        self.assertEqual(_rmkit_cn._ui_font_match_paths(ssh), active_before)
        self.assertEqual(ssh.files[_rmkit_cn.FONTCONFIG_FILE], config_before)
        self.assertEqual(ssh.files[second], b"second font")
        self.assertFalse(uploaded.active)

    def test_repository_font_activation_adds_scan_dir_and_data_mirror(self):
        font_dir = _rmkit_cn.USER_FONT_REPOSITORY
        source = f"{font_dir}/selected.ttf"
        ssh = FakeSSH({source: b"selected font"})

        selected = _rmkit_cn.set_active_user_font(ssh, font_dir, "selected.ttf")

        self.assertTrue(selected.active)
        self.assertEqual(
            ssh.files[_rmkit_cn.SYSTEM_FONT_PATHS[".ttf"]], b"selected font"
        )
        user_config = ssh.files[_rmkit_cn.FONTCONFIG_FILE].decode("utf-8")
        self.assertIn(f"<dir>{font_dir}</dir>", user_config)
        self.assertIn(f"<string>{source}</string>", user_config)
        root = ET.fromstring(user_config)
        self.assertIsNone(root.find("./selectfont"))
        self.assertIsNone(root.find(".//rejectfont"))
        self.assertIsNone(root.find(".//acceptfont"))
        self.assertEqual(
            root.findtext("./match/test[@name='file']/string"), source
        )

    def test_custom_unscanned_font_directory_matches_exact_selected_file(self):
        font_dir = "/home/root/my-font-library"
        source = f"{font_dir}/selected.otf"
        other = f"{font_dir}/inactive.ttf"
        ssh = FakeSSH({source: b"selected font", other: b"inactive font"})

        selected = _rmkit_cn.set_active_user_font(ssh, font_dir, "selected.otf")

        self.assertTrue(selected.active)
        self.assertEqual(
            ssh.files[_rmkit_cn.SYSTEM_FONT_PATHS[".otf"]], b"selected font"
        )
        root = ET.fromstring(
            ssh.files[_rmkit_cn.FONTCONFIG_FILE].decode("utf-8")
        )
        self.assertEqual(root.findtext("./dir"), font_dir)
        self.assertIsNone(root.find("./selectfont"))
        self.assertIsNone(root.find(".//rejectfont"))
        self.assertIsNone(root.find(".//acceptfont"))
        self.assertEqual(
            root.findtext("./match/test[@name='file']/string"), source
        )
        self.assertNotIn(other, tuple(root.itertext()))
        self.assertEqual(
            {
                node.text
                for node in root.findall("./alias/prefer/family")
            },
            {f"rmtool UI Font ({selected.family})"},
        )

    def test_upload_user_font_refuses_to_replace_any_active_filename(self):
        font_dir = "/home/root/.local/share/fonts"
        target = f"{font_dir}/zwzt.ttf"
        matches = {
            _rmkit_cn.FONT_OVERRIDE_MATCH_PATTERNS[0]: target,
            _rmkit_cn.FONT_OVERRIDE_MATCH_PATTERNS[1]: "/usr/share/fonts/default.ttf",
            _rmkit_cn.FONT_OVERRIDE_MATCH_PATTERNS[2]: target,
        }
        ssh = FakeSSH({target: b"active font"}, font_match_paths=matches)

        with self.assertRaisesRegex(RuntimeError, "上传目标正被系统字体配置使用"):
            _rmkit_cn.upload_user_font(
                ssh, self.make_font(b"replacement", "zwzt.ttf"), font_dir, "zwzt.ttf"
            )

        self.assertEqual(ssh.files[target], b"active font")
        self.assertFalse(any(kind == "transfer" for kind, _ in ssh.events))

    def test_upload_user_font_rechecks_active_path_after_transfer(self):
        font_dir = "/home/root/.local/share/fonts"
        target = f"{font_dir}/candidate.ttf"
        ssh = FakeSSH()

        with patch.object(
            _rmkit_cn,
            "_ui_font_match_paths",
            side_effect=[("/usr/share/fonts/default.ttf",), (target,)],
        ), self.assertRaisesRegex(RuntimeError, "操作期间成为系统字体"):
            _rmkit_cn.upload_user_font(
                ssh,
                self.make_font(b"candidate", "candidate.ttf"),
                font_dir,
                "candidate.ttf",
            )

        self.assertNotIn(target, ssh.files)
        self.assertFalse(any(".rmtool-" in path for path in ssh.files))

    def test_upload_user_font_rejects_symlink_at_exact_target_path(self):
        font_dir = "/home/root/.local/share/fonts"
        target = f"{font_dir}/link.ttf"
        ssh = FakeSSH({target: b"link target"})

        class SymlinkTargetSFTP(FakeSFTP):
            def lstat(self, path):
                if path == target:
                    return SimpleNamespace(st_mode=stat.S_IFLNK | 0o777)
                return super().lstat(path)

        @contextmanager
        def symlink_session():
            yield SymlinkTargetSFTP(ssh.files)

        ssh.sftp_session = symlink_session

        with self.assertRaisesRegex(RuntimeError, "非普通字体文件"):
            _rmkit_cn.upload_user_font(
                ssh, self.make_font(b"new", "link.ttf"), font_dir, "link.ttf"
            )

        self.assertEqual(ssh.files[target], b"link target")
        self.assertFalse(any(".rmtool-" in path for path in ssh.files))

    def _legacy_system_font_files(self, *, include_user_config=True):
        directory = "/home/root/.local/share/fonts"
        source = f"{directory}/legacy-source.ttf"
        legacy = _rmkit_cn.LEGACY_SYSTEM_FONT_PATHS[".ttf"]
        data = b"exact legacy font bytes"
        files = {
            source: data,
            legacy: data,
            _rmkit_cn.SYSTEM_FONTCONFIG_FILE: _rmkit_cn._legacy_system_fontconfig(
                "Legacy Family", legacy
            ),
        }
        if include_user_config:
            files[_rmkit_cn.FONTCONFIG_FILE] = _rmkit_cn.fontconfig_override(
                "Legacy Family", source
            ).encode("utf-8")
        return directory, source, legacy, files

    def test_legacy_system_font_migration_succeeds_from_exact_layout(self):
        directory, source, legacy, files = self._legacy_system_font_files()
        files[f"{directory}/duplicate.ttf"] = files[source]
        ssh = FakeSSH(files, device_font_family="Legacy Family")

        status = _rmkit_cn.get_legacy_system_font_migration(ssh, directory)
        migrated = _rmkit_cn.migrate_legacy_system_font(ssh, directory)

        target = _rmkit_cn.SYSTEM_FONT_PATHS[".ttf"]
        self.assertTrue(status.migratable)
        self.assertEqual(status.filename, "legacy-source.ttf")
        self.assertEqual(migrated.filename, "legacy-source.ttf")
        self.assertEqual(ssh.files[source], b"exact legacy font bytes")
        self.assertNotIn(legacy, ssh.files)
        self.assertEqual(ssh.files[target], b"exact legacy font bytes")
        self.assertEqual(
            _rmkit_cn._font_config_target(
                ssh.files[_rmkit_cn.SYSTEM_FONTCONFIG_FILE]
            ),
            target,
        )
        commands = "\n".join(value for kind, value in ssh.events if kind == "exec")
        self.assertNotIn("restart xochitl", commands)
        self.assertNotIn("reboot", commands)

    def test_legacy_system_font_migration_reports_no_legacy_state(self):
        status = _rmkit_cn.get_legacy_system_font_migration(
            FakeSSH(), "/home/root/.local/share/fonts"
        )

        self.assertEqual(status.state, "none")
        self.assertFalse(status.migratable)

    def test_legacy_system_font_migration_ignores_clean_current_layout(self):
        target = _rmkit_cn.SYSTEM_FONT_PATHS[".ttf"]
        files = {
            target: b"current data font",
            _rmkit_cn.SYSTEM_FONTCONFIG_FILE: _rmkit_cn.fontconfig_override(
                "Current Family", target
            ).replace(
                "<!-- ponytail: user-level UI font override; restore the prior file to undo. -->",
                "<!-- rmtool system UI font; owner: user -->",
            ).encode("utf-8"),
        }
        ssh = FakeSSH(files, device_font_family="Current Family")

        status = _rmkit_cn.get_legacy_system_font_migration(
            ssh, "/home/root/.local/share/fonts"
        )

        self.assertEqual(status.state, "none")
        self.assertFalse(status.migratable)
        self.assertEqual(ssh.transfer_count, 0)

    def test_legacy_system_font_migration_ignores_unrelated_file_without_legacy_layout(self):
        files = {f"{_rmkit_cn.LEGACY_SYSTEM_FONT_DIR}/notes.txt": b"unrelated"}
        ssh = FakeSSH(files)

        status = _rmkit_cn.get_legacy_system_font_migration(
            ssh, "/home/root/.local/share/fonts"
        )

        self.assertEqual(status.state, "none")
        self.assertFalse(status.migratable)
        self.assertEqual(ssh.events, [])

    def test_legacy_system_font_migration_rejects_missing_ambiguous_and_mismatch(self):
        directory, source, _, files = self._legacy_system_font_files()
        missing = dict(files)
        del missing[source]

        _, _, _, ambiguous = self._legacy_system_font_files(
            include_user_config=False
        )
        ambiguous[f"{directory}/duplicate.ttf"] = b"exact legacy font bytes"

        mismatch = dict(files)
        mismatch[source] = b"different user font"
        malformed = dict(files)
        malformed[_rmkit_cn.FONTCONFIG_FILE] = b"<fontconfig>"

        for label, candidate, message in (
            ("missing", missing, "缺失"),
            ("ambiguous", ambiguous, "多个"),
            ("mismatch", mismatch, "内容不一致"),
            ("malformed", malformed, "无法解析"),
        ):
            with self.subTest(label=label):
                status = _rmkit_cn.get_legacy_system_font_migration(
                    FakeSSH(candidate, device_font_family="Legacy Family"), directory
                )
                self.assertEqual(status.state, "invalid")
                self.assertIn(message, status.detail)

    def test_legacy_system_font_migration_refuses_special_and_mixed_before_writes(self):
        directory, source, legacy, files = self._legacy_system_font_files()
        mixed_types = dict(files)
        mixed_types[_rmkit_cn.LEGACY_SYSTEM_FONT_PATHS[".otf"]] = files[legacy]
        mixed_layout = dict(files)
        mixed_layout[_rmkit_cn.SYSTEM_FONT_PATHS[".ttf"]] = files[legacy]
        malformed_system_config = dict(files)
        malformed_system_config[_rmkit_cn.SYSTEM_FONTCONFIG_FILE] = b"<fontconfig>"
        cases = (
            ("legacy-symlink", dict(files), {legacy: stat.S_IFLNK | 0o777}),
            ("source-special", dict(files), {source: stat.S_IFCHR | 0o600}),
            ("mixed-types", mixed_types, {}),
            ("mixed-layout", mixed_layout, {}),
            ("malformed-system-config", malformed_system_config, {}),
        )

        for label, candidate, modes in cases:
            with self.subTest(label=label):
                ssh = FakeSSH(
                    candidate,
                    file_modes=modes,
                    device_font_family="Legacy Family",
                )
                before = dict(ssh.files)
                with self.assertRaises(RuntimeError):
                    _rmkit_cn.migrate_legacy_system_font(ssh, directory)
                self.assertEqual(ssh.files, before)
                self.assertEqual(ssh.transfer_count, 0)
                self.assertFalse(
                    any(
                        kind == "exec"
                        and value.startswith(
                            ("mkdir ", "rm ", "mv ", "cp ", "chmod ", "mount ", "/bin/sh ")
                        )
                        for kind, value in ssh.events
                    )
                )

    def test_legacy_system_font_migration_rejects_non_rmtool_configs_and_extra_files(self):
        directory, source, legacy, files = self._legacy_system_font_files()
        arbitrary_system_config = dict(files)
        arbitrary_system_config[_rmkit_cn.SYSTEM_FONTCONFIG_FILE] = (
            _rmkit_cn.fontconfig_override("Legacy Family", legacy).encode("utf-8")
        )
        arbitrary_user_config = dict(files)
        arbitrary_user_config[_rmkit_cn.FONTCONFIG_FILE] = (
            _rmkit_cn.fontconfig_override("Another Family", source).encode("utf-8")
        )
        extra_root_file = dict(files)
        extra_root_file[f"{_rmkit_cn.LEGACY_SYSTEM_FONT_DIR}/extra.ttf"] = b"extra"

        for label, candidate, message in (
            ("system-config", arbitrary_system_config, "不是旧版 rmtool"),
            ("user-config", arbitrary_user_config, "不是旧版 rmtool"),
            ("extra-root-file", extra_root_file, "额外文件"),
        ):
            with self.subTest(label=label):
                ssh = FakeSSH(candidate, device_font_family="Legacy Family")
                before = dict(ssh.files)

                status = _rmkit_cn.get_legacy_system_font_migration(ssh, directory)

                self.assertEqual(status.state, "invalid")
                self.assertIn(message, status.detail)
                self.assertEqual(ssh.files, before)
                self.assertEqual(ssh.transfer_count, 0)

    def test_legacy_system_font_migration_rejects_wrong_mode_or_owner(self):
        directory, source, legacy, files = self._legacy_system_font_files()
        paths = (
            legacy,
            _rmkit_cn.SYSTEM_FONTCONFIG_FILE,
            _rmkit_cn.FONTCONFIG_FILE,
        )

        for path in paths:
            with self.subTest(path=path, defect="mode"):
                ssh = FakeSSH(
                    files,
                    device_font_family="Legacy Family",
                    file_modes={path: stat.S_IFREG | 0o600},
                )
                status = _rmkit_cn.get_legacy_system_font_migration(ssh, directory)
                self.assertEqual(status.state, "invalid")
                self.assertIn("0644", status.detail)
                self.assertEqual(ssh.transfer_count, 0)

            with self.subTest(path=path, defect="owner"):
                ssh = FakeSSH(
                    files,
                    device_font_family="Legacy Family",
                    file_owners={path: (502, 20)},
                )
                status = _rmkit_cn.get_legacy_system_font_migration(ssh, directory)
                self.assertEqual(status.state, "invalid")
                self.assertIn("root:root", status.detail)
                self.assertEqual(ssh.transfer_count, 0)

    def test_legacy_system_font_migration_accepts_regular_home_source_metadata(self):
        directory, source, _, files = self._legacy_system_font_files()
        ssh = FakeSSH(
            files,
            device_font_family="Legacy Family",
            file_modes={source: stat.S_IFREG | 0o600},
            file_owners={source: (1000, 1000)},
        )

        status = _rmkit_cn.get_legacy_system_font_migration(ssh, directory)

        self.assertTrue(status.migratable)
        self.assertEqual(status.filename, "legacy-source.ttf")

    def test_legacy_system_font_migration_revalidates_snapshot_before_first_write(self):
        directory, source, _, files = self._legacy_system_font_files()
        ssh = FakeSSH(files, device_font_family="Legacy Family")
        original_get = _rmkit_cn.get_legacy_system_font_migration
        calls = 0

        def mutate_after_initial_detection(client, remote_dir):
            nonlocal calls
            status = original_get(client, remote_dir)
            calls += 1
            if calls == 1:
                client.files[source] = b"changed after detection"
            return status

        with patch.object(
            _rmkit_cn,
            "get_legacy_system_font_migration",
            side_effect=mutate_after_initial_detection,
        ), self.assertRaisesRegex(RuntimeError, "迁移开始前发生变化"):
            _rmkit_cn.migrate_legacy_system_font(ssh, directory)

        self.assertEqual(calls, 2)
        self.assertEqual(ssh.transfer_count, 0)
        mutating_commands = (
            "mkdir ",
            "rm ",
            "mv ",
            "cp ",
            "chmod ",
            "mount ",
            "/bin/sh ",
        )
        self.assertFalse(
            any(
                kind == "exec" and value.startswith(mutating_commands)
                for kind, value in ssh.events
            )
        )

    def test_legacy_system_font_migration_inherits_activation_rollback(self):
        directory, _, _, files = self._legacy_system_font_files()
        ssh = FakeSSH(
            files, fail_cache_count=1, device_font_family="Legacy Family"
        )
        before = dict(ssh.files)

        with self.assertRaisesRegex(IOError, "cache failure"):
            _rmkit_cn.migrate_legacy_system_font(ssh, directory)

        self.assertEqual(ssh.files, before)
        commands = "\n".join(value for kind, value in ssh.events if kind == "exec")
        self.assertNotIn("restart xochitl", commands)
        self.assertNotIn("reboot", commands)

    def test_set_active_user_font_creates_exact_system_mirror(self):
        font_dir = "/home/root/.local/share/fonts"
        target = f"{font_dir}/selected.ttf"
        font_data = b"exact selected font bytes"
        ssh = FakeSSH({target: font_data}, device_font_family="Selected Family")

        selected = _rmkit_cn.set_active_user_font(
            ssh, font_dir, "selected.ttf"
        )

        system_target = _rmkit_cn.SYSTEM_FONT_PATHS[".ttf"]
        self.assertTrue(selected.active)
        self.assertEqual(ssh.files[system_target], font_data)
        self.assertEqual(
            hashlib.sha256(ssh.files[system_target]).hexdigest(),
            hashlib.sha256(font_data).hexdigest(),
        )
        system_config = ssh.files[_rmkit_cn.SYSTEM_FONTCONFIG_FILE].decode("utf-8")
        self.assertIn(f"<string>{system_target}</string>", system_config)
        self.assertIn(f"<dir>{_rmkit_cn.SYSTEM_FONT_DIR}</dir>", system_config)
        self.assertFalse(any(".rmtool-" in path for path in ssh.files))

    def test_home_only_inspector_and_expected_plan_execute_exact_transaction(self):
        font_dir = "/home/root/.local/share/fonts"
        target = f"{font_dir}/selected.ttf"
        font_data = b"exact home-only candidate"
        ssh = FakeSSH({target: font_data}, device_font_family="Selected Family")
        _rmkit_cn.set_active_user_font(ssh, font_dir, "selected.ttf")

        plan = _rmkit_cn.inspect_home_only_font(ssh)

        self.assertEqual(plan.remote_path, target)
        self.assertEqual(plan.mirror_path, _rmkit_cn.SYSTEM_FONT_PATHS[".ttf"])
        self.assertEqual(plan.size, len(font_data))
        self.assertTrue(plan.metadata)
        self.assertTrue(plan.mount_fingerprint)
        self.assertTrue(all(item.nlink == 1 for item in plan.metadata))
        _rmkit_cn.set_active_user_font(
            ssh, font_dir, "selected.ttf", False, expected_home_only=plan
        )
        self.assertEqual(ssh.files[target], font_data)
        self.assertNotIn(plan.mirror_path, ssh.files)
        self.assertNotIn(_rmkit_cn.SYSTEM_FONTCONFIG_FILE, ssh.files)

    def test_home_only_inspector_rejects_unmanaged_links_and_mismatch_without_writes(self):
        font_dir = "/home/root/.local/share/fonts"
        target = f"{font_dir}/selected.ttf"
        mirror = _rmkit_cn.SYSTEM_FONT_PATHS[".ttf"]
        for case in ("unmanaged-config", "source-link", "mirror-link", "mirror-bytes", "unknown-file"):
            with self.subTest(case=case):
                ssh = FakeSSH({target: b"font"})
                _rmkit_cn.set_active_user_font(ssh, font_dir, "selected.ttf")
                if case == "unmanaged-config":
                    ssh.files[_rmkit_cn.SYSTEM_FONTCONFIG_FILE] = b"custom config"
                elif case == "source-link":
                    ssh.symlinks[target] = target
                elif case == "mirror-link":
                    ssh.symlinks[mirror] = mirror
                elif case == "unknown-file":
                    ssh.files[f"{_rmkit_cn.SYSTEM_FONT_DIR}/unknown.ttf"] = b"unknown"
                else:
                    ssh.files[mirror] = b"different"
                before = dict(ssh.files)
                event_count = len(ssh.events)
                transfers = ssh.transfer_count
                with self.assertRaises(RuntimeError):
                    _rmkit_cn.inspect_home_only_font(ssh)
                self.assertEqual(ssh.files, before)
                self.assertFalse(any(
                    kind == "exec" and command.startswith(("mkdir ", "rm ", "mv ", "mount "))
                    for kind, command in ssh.events[event_count:]
                ))
                self.assertEqual(ssh.transfer_count, transfers)

    def test_home_only_metadata_parent_mount_and_io_guards(self):
        font_dir = "/home/root/.local/share/fonts"
        target = f"{font_dir}/selected.ttf"
        mirror = _rmkit_cn.SYSTEM_FONT_PATHS[".ttf"]
        cases = (
            "wrong-owner", "wrong-group", "mode-0666", "mode-0600",
            "hardlink", "parent-symlink", "parent-mode", "mount-cover",
            "lstat-error", "open-error", "listdir-error",
        )
        for case in cases:
            with self.subTest(case=case):
                ssh = FakeSSH({target: b"font"})
                _rmkit_cn.set_active_user_font(ssh, font_dir, "selected.ttf")
                if case == "wrong-owner":
                    ssh.file_owners[target] = (1000, 0)
                elif case == "wrong-group":
                    ssh.file_owners[mirror] = (0, 1000)
                elif case == "mode-0666":
                    ssh.file_modes[_rmkit_cn.FONTCONFIG_FILE] = stat.S_IFREG | 0o666
                elif case == "mode-0600":
                    ssh.file_modes[_rmkit_cn.SYSTEM_FONTCONFIG_FILE] = stat.S_IFREG | 0o600
                elif case == "hardlink":
                    ssh.file_links[target] = 2
                elif case == "parent-symlink":
                    ssh.symlinks[font_dir] = font_dir
                elif case == "parent-mode":
                    ssh.file_modes[font_dir] = stat.S_IFDIR | 0o700
                elif case == "mount-cover":
                    ssh.mountinfo += "\n2 1 8:2 / /data/rmtool rw - ext4 /dev/data rw"
                before = dict(ssh.files)
                transfers = ssh.transfer_count
                if case.endswith("-error"):
                    class FailingSFTP(FakeSFTP):
                        def lstat(self, path):
                            if case == "lstat-error" and path == _rmkit_cn.FONTCONFIG_FILE:
                                raise IOError("injected lstat failure")
                            return super().lstat(path)

                        def open(self, path, mode="rb"):
                            if case == "open-error" and path == target:
                                raise IOError("injected open failure")
                            return super().open(path, mode)

                        def listdir_attr(self, path):
                            if case == "listdir-error" and path == _rmkit_cn.SYSTEM_FONT_DIR:
                                raise IOError("injected listdir failure")
                            return super().listdir_attr(path)

                    @contextmanager
                    def failing_session():
                        yield FailingSFTP(
                            ssh.files, ssh.file_modes, ssh.file_owners, ssh.symlinks,
                            file_links=ssh.file_links,
                        )
                    ssh.sftp_session = failing_session
                with self.assertRaises(RuntimeError):
                    _rmkit_cn.inspect_home_only_font(ssh)
                self.assertEqual(ssh.files, before)
                self.assertEqual(ssh.transfer_count, transfers)

    def test_home_only_expected_plan_drift_stops_before_transaction(self):
        font_dir = "/home/root/.local/share/fonts"
        target = f"{font_dir}/selected.ttf"
        mirror = _rmkit_cn.SYSTEM_FONT_PATHS[".ttf"]
        ssh = FakeSSH({target: b"font"})
        _rmkit_cn.set_active_user_font(ssh, font_dir, "selected.ttf")
        plan = _rmkit_cn.inspect_home_only_font(ssh)
        ssh.files[mirror] = b"changed after confirmation"
        before = dict(ssh.files)
        transfers = ssh.transfer_count
        event_count = len(ssh.events)

        with self.assertRaisesRegex(RuntimeError, "重新检测"):
            _rmkit_cn.set_active_user_font(
                ssh, font_dir, "selected.ttf", False, expected_home_only=plan
            )

        self.assertEqual(ssh.files, before)
        self.assertEqual(ssh.transfer_count, transfers)
        self.assertFalse(any(
            kind == "exec" and command.startswith(("mkdir ", "rm ", "mv ", "mount "))
            for kind, command in ssh.events[event_count:]
        ))

    def test_home_only_delete_window_rejects_valid_a_to_b_and_preserves_new_bytes(self):
        font_dir = "/home/root/.local/share/fonts"
        target = f"{font_dir}/selected.ttf"
        mirror = _rmkit_cn.SYSTEM_FONT_PATHS[".ttf"]
        ssh = FakeSSH({target: b"state A"})
        _rmkit_cn.set_active_user_font(ssh, font_dir, "selected.ttf")
        plan = _rmkit_cn.inspect_home_only_font(ssh)
        original_sha256 = _rmkit_cn._remote_sha256
        drifted = False

        def sha256_with_drift(client, path):
            nonlocal drifted
            digest = original_sha256(client, path)
            if path == target and not drifted:
                drifted = True
                ssh.files[target] = b"valid state B"
                ssh.files[mirror] = b"valid state B"
            return digest

        with patch.object(_rmkit_cn, "_remote_sha256", side_effect=sha256_with_drift):
            with self.assertRaisesRegex(RuntimeError, "新字节不会被清理"):
                _rmkit_cn.set_active_user_font(
                    ssh, font_dir, "selected.ttf", False, expected_home_only=plan
                )

        self.assertTrue(drifted)
        self.assertEqual(ssh.files[target], b"valid state B")
        self.assertEqual(ssh.files[mirror], b"valid state B")
        self.assertNotIn(
            f"rm -f {_rmkit_cn.SYSTEM_FONT_PATHS['.otf']} {mirror}",
            [command for kind, command in ssh.events if kind == "exec"],
        )

    def test_clear_device_script_rejects_drift_after_inspector_without_rollback(self):
        font_dir = "/home/root/.local/share/fonts"
        target = f"{font_dir}/selected.ttf"
        mirror = _rmkit_cn.SYSTEM_FONT_PATHS[".ttf"]
        ssh = FakeSSH({target: b"state A"})
        _rmkit_cn.set_active_user_font(ssh, font_dir, "selected.ttf")
        plan = _rmkit_cn.inspect_home_only_font(ssh)
        original_inspector = _rmkit_cn.inspect_home_only_font

        def inspect_then_drift(client):
            snapshot = original_inspector(client)
            ssh.files[target] = b"valid state B"
            ssh.files[mirror] = b"valid state B"
            return snapshot

        with patch.object(
            _rmkit_cn, "inspect_home_only_font", side_effect=inspect_then_drift
        ), patch.object(_rmkit_cn, "_restore_system_font_mirror") as restore:
            with self.assertRaises(RuntimeError):
                _rmkit_cn._clear_system_font_mirror(
                    ssh, expected_home_only=plan
                )

        restore.assert_not_called()
        self.assertEqual(ssh.files[target], b"valid state B")
        self.assertEqual(ssh.files[mirror], b"valid state B")
        self.assertFalse(any(path.endswith(".started") for path in ssh.files))

    def test_expected_clear_rollback_uses_verified_snapshot_without_stat_reread(self):
        font_dir = "/home/root/.local/share/fonts"
        target = f"{font_dir}/selected.ttf"
        mirror = _rmkit_cn.SYSTEM_FONT_PATHS[".ttf"]
        ssh = FakeSSH({target: b"state A"})
        _rmkit_cn.set_active_user_font(ssh, font_dir, "selected.ttf")
        plan = _rmkit_cn.inspect_home_only_font(ssh)
        expected = dict(plan.verified_files)
        ssh.fail_root_transaction = True

        with patch.object(
            _rmkit_cn, "_system_font_snapshot",
            side_effect=AssertionError("expected mode must not reread a fail-open snapshot"),
        ) as snapshot:
            with self.assertRaises(RuntimeError):
                _rmkit_cn._clear_system_font_mirror(
                    ssh, expected_home_only=plan
                )

        snapshot.assert_not_called()
        self.assertEqual(ssh.files[mirror], expected[mirror])
        self.assertEqual(
            ssh.files[_rmkit_cn.SYSTEM_FONTCONFIG_FILE],
            expected[_rmkit_cn.SYSTEM_FONTCONFIG_FILE],
        )
        self.assertFalse(any(path.endswith(".started") for path in ssh.files))

    def test_set_active_user_font_home_only_skips_data_space_check(self):
        font_dir = "/home/root/.local/share/fonts"
        target = f"{font_dir}/selected.ttf"
        font_data = b"home-only selected font bytes"
        ssh = FakeSSH({target: font_data}, root_free_bytes=0)

        with patch.object(
            _rmkit_cn,
            "_data_free_bytes",
            side_effect=AssertionError("home-only fonts must not probe /data"),
        ):
            selected = _rmkit_cn.set_active_user_font(
                ssh, font_dir, "selected.ttf", False
            )

        self.assertTrue(selected.active)
        self.assertEqual(
            _rmkit_cn._font_config_target(ssh.files[_rmkit_cn.FONTCONFIG_FILE]),
            target,
        )
        self.assertNotIn(_rmkit_cn.SYSTEM_FONTCONFIG_FILE, ssh.files)
        self.assertFalse(
            any(path in ssh.files for path in _rmkit_cn.SYSTEM_FONT_PATHS.values())
        )
        self.assertNotIn(
            _rmkit_cn.SYSTEM_FONT_FREE_COMMAND,
            [value for kind, value in ssh.events if kind == "exec"],
        )

    def test_switching_to_home_only_clears_previous_lock_screen_mirror(self):
        font_dir = "/home/root/.local/share/fonts"
        target = f"{font_dir}/selected.ttf"
        font_data = b"switched to home-only font bytes"
        ssh = FakeSSH({target: font_data})

        _rmkit_cn.set_active_user_font(ssh, font_dir, "selected.ttf")
        self.assertIn(_rmkit_cn.SYSTEM_FONTCONFIG_FILE, ssh.files)

        with patch.object(
            _rmkit_cn,
            "_data_free_bytes",
            side_effect=AssertionError("home-only switch must not probe /data"),
        ):
            _rmkit_cn.set_active_user_font(
                ssh, font_dir, "selected.ttf", False
            )

        self.assertNotIn(_rmkit_cn.SYSTEM_FONTCONFIG_FILE, ssh.files)
        self.assertFalse(
            any(path in ssh.files for path in _rmkit_cn.SYSTEM_FONT_PATHS.values())
        )

    def test_set_active_user_font_ignores_existing_system_scan_alias(self):
        font_dir = "/home/root/.local/share/fonts"
        source = f"{font_dir}/new.ttf"
        system_target = _rmkit_cn.SYSTEM_FONT_PATHS[".ttf"]
        old_config = _rmkit_cn.fontconfig_override(
            "Old Private Family", system_target
        ).replace(
            "<!-- ponytail: user-level UI font override; restore the prior file to undo. -->",
            "<!-- rmtool system UI font; owner: user -->",
        ).encode("utf-8")
        ssh = FakeSSH(
            {
                source: b"new font bytes",
                system_target: b"old font bytes",
                _rmkit_cn.SYSTEM_FONTCONFIG_FILE: old_config,
            }
        )
        scanned_paths = []

        def scan_family(client, remote_path):
            self.assertIs(client, ssh)
            scanned_paths.append(remote_path)
            if remote_path == system_target:
                return "Old Private Family"
            return "New Family"

        with patch.object(_rmkit_cn, "_scan_font_family", side_effect=scan_family):
            selected = _rmkit_cn.set_active_user_font(ssh, font_dir, "new.ttf")

        self.assertEqual(selected.family, "New Family")
        self.assertEqual(scanned_paths, [source])
        self.assertEqual(ssh.files[system_target], b"new font bytes")
        system_config = ssh.files[_rmkit_cn.SYSTEM_FONTCONFIG_FILE].decode("utf-8")
        self.assertIn("<string>rmtool UI Font (New Family)</string>", system_config)
        self.assertIn(f"<string>{system_target}</string>", system_config)

    def test_system_mirror_is_verified_without_home_fontconfig(self):
        target = _rmkit_cn.SYSTEM_FONT_PATHS[".otf"]
        root_files = {
            **{path: None for path in _rmkit_cn.LEGACY_SYSTEM_FONT_PATHS.values()},
            _rmkit_cn.SYSTEM_FONTCONFIG_FILE: ("/data/staged-config", "0" * 64),
        }
        script = _rmkit_cn._root_font_transaction_script(
            "e6e1f43c837d", root_files, target
        )

        for pattern in _rmkit_cn.FONT_OVERRIDE_MATCH_PATTERNS:
            self.assertIn(shlex.quote(pattern), script)
        self.assertIn("mount --bind /", script)
        self.assertIn("mount -o remount,rw /", script)
        self.assertIn('mount -o remount,rw "$MOUNT_DIR"', script)
        self.assertIn("mount -o remount,ro / || return 1", script)
        self.assertIn(
            'if mount -o remount,ro "$MOUNT_DIR"; then ROOT_RW=0; else released=0; fi', script
        )
        self.assertIn('if umount "$MOUNT_DIR"; then', script)

    def test_restore_keeps_previous_data_font_if_root_restore_fails(self):
        target = _rmkit_cn.SYSTEM_FONT_PATHS[".ttf"]
        previous = {path: None for path in _rmkit_cn.SYSTEM_FONT_STATE_PATHS}
        previous[target] = b"previous font"
        ssh = FakeSSH({target: b"failed replacement"})

        with patch.object(
            _rmkit_cn,
            "_apply_persistent_root_font_state",
            side_effect=RuntimeError("root restore failed"),
        ), self.assertRaisesRegex(RuntimeError, "root restore failed"):
            _rmkit_cn._restore_system_font_mirror(ssh, previous, "token")

        self.assertEqual(ssh.files[target], b"previous font")

    def test_failed_mirror_install_uses_new_root_rollback_transaction(self):
        target = _rmkit_cn.SYSTEM_FONT_PATHS[".ttf"]
        ssh = FakeSSH({target: b"previous font"})
        plan = _rmkit_cn._prepare_system_font_mirror(ssh, b"replacement font", ".ttf")
        with patch.object(
            _rmkit_cn, "_apply_persistent_root_font_state",
            side_effect=[RuntimeError("mount point is busy"), None],
        ) as apply, patch.object(_rmkit_cn.os, "urandom", return_value=b"\xab" * 6):
            with self.assertRaisesRegex(RuntimeError, "mount point is busy"):
                _rmkit_cn._install_system_font_mirror(ssh, plan, "Replacement")
        self.assertEqual(apply.call_args_list[0].args[2], "ab" * 6)
        self.assertEqual(apply.call_args_list[1].args[2], "ab" * 6 + "-rollback")
        self.assertEqual(ssh.files[target], b"previous font")

    def test_set_active_user_font_switches_ttf_to_otf_without_stale_copy(self):
        font_dir = "/home/root/.local/share/fonts"
        ttf = f"{font_dir}/first.ttf"
        otf = f"{font_dir}/second.otf"
        ssh = FakeSSH({ttf: b"first font", otf: b"second font"})

        _rmkit_cn.set_active_user_font(ssh, font_dir, "first.ttf")
        _rmkit_cn.set_active_user_font(ssh, font_dir, "second.otf")

        self.assertNotIn(_rmkit_cn.SYSTEM_FONT_PATHS[".ttf"], ssh.files)
        self.assertEqual(
            ssh.files[_rmkit_cn.SYSTEM_FONT_PATHS[".otf"]], b"second font"
        )
        self.assertFalse(any(".rmtool-" in path for path in ssh.files))

    def test_system_mirror_rejects_insufficient_final_capacity_before_mutation(self):
        font_dir = "/home/root/.local/share/fonts"
        target = f"{font_dir}/selected.ttf"
        old_target = _rmkit_cn.SYSTEM_FONT_PATHS[".otf"]
        old_font = b"o" * (2 * 1024 * 1024)
        new_font = b"n" * (4 * 1024 * 1024)
        previous = b"existing user fontconfig"
        ssh = FakeSSH(
            {
                target: new_font,
                old_target: old_font,
                _rmkit_cn.FONTCONFIG_FILE: previous,
            },
            root_free_bytes=_rmkit_cn.SYSTEM_FONT_FREE_RESERVE + 1024 * 1024,
        )
        before = dict(ssh.files)

        with self.assertRaisesRegex(
            RuntimeError,
            rf"/data 分区空间不足.*至少需保留 "
            rf"{_rmkit_cn.SYSTEM_FONT_FREE_RESERVE // (1024 * 1024)} MiB",
        ):
            _rmkit_cn.set_active_user_font(ssh, font_dir, "selected.ttf")

        self.assertEqual(ssh.files, before)
        self.assertFalse(any(kind == "transfer" for kind, _ in ssh.events))

    def test_tight_system_mirror_backs_up_before_removal_and_succeeds(self):
        font_dir = "/home/root/.local/share/fonts"
        target = f"{font_dir}/selected.ttf"
        old_system_font = _rmkit_cn.SYSTEM_FONT_PATHS[".otf"]
        old_font_data = b"larger previous system font"
        new_font_data = b"complete new font"
        available = _rmkit_cn.SYSTEM_FONT_FREE_RESERVE + len(new_font_data) - 1
        ssh = FakeSSH({target: new_font_data, old_system_font: old_font_data})

        with patch.object(
            _rmkit_cn,
            "_data_free_bytes",
            side_effect=(available, available, available + len(old_font_data)),
        ):
            _rmkit_cn.set_active_user_font(ssh, font_dir, "selected.ttf")

        self.assertEqual(
            ssh.files[_rmkit_cn.SYSTEM_FONT_PATHS[".ttf"]], new_font_data
        )
        self.assertNotIn(old_system_font, ssh.files)
        commands = [value for kind, value in ssh.events if kind == "exec"]
        backup_index = next(
            index
            for index, command in enumerate(commands)
            if command.startswith(f"cp -p {old_system_font} ")
            and "/.font-data-swap-" in command
        )
        remove_index = commands.index(
            "rm -f " + " ".join(_rmkit_cn.SYSTEM_FONT_PATHS.values())
        )
        target_path = _rmkit_cn.SYSTEM_FONT_PATHS[".ttf"]
        install_index = next(
            index
            for index, command in enumerate(commands)
            if command.startswith("mv -f ") and command.endswith(f" {target_path}")
        )
        root_commit_index = next(
            index
            for index, command in enumerate(commands)
            if command.startswith("/bin/sh ")
        )
        self.assertLess(backup_index, remove_index)
        self.assertEqual(commands[remove_index + 1], "sync")
        self.assertLess(remove_index, install_index)
        self.assertLess(install_index, root_commit_index)
        self.assertNotIn("restart xochitl", "\n".join(commands))
        self.assertNotIn("reboot", "\n".join(commands))
        self.assertFalse(any("/.font-data-swap-" in path for path in ssh.files))

    def test_tight_system_mirror_cleanup_failure_keeps_committed_state(self):
        font_dir = "/home/root/.local/share/fonts"
        source = f"{font_dir}/selected.ttf"
        old_target = _rmkit_cn.SYSTEM_FONT_PATHS[".otf"]
        old_font = b"previous mirror"
        new_font = b"complete replacement"
        available = _rmkit_cn.SYSTEM_FONT_FREE_RESERVE + len(new_font) - 1
        token_bytes = b"\x01" * 6
        token = token_bytes.hex()
        swap_dir = f"{_rmkit_cn.BACKUP_DIR}/.font-data-swap-{token}"
        ssh = FakeSSH(
            {source: new_font, old_target: old_font},
            fail_exec_commands=(f"rm -rf {swap_dir}",),
        )

        with patch.object(
            _rmkit_cn,
            "_data_free_bytes",
            side_effect=(available, available, available + len(old_font)),
        ), patch.object(
            _rmkit_cn.os, "urandom", return_value=token_bytes
        ), self.assertLogs(level="WARNING") as logs:
            selected = _rmkit_cn.set_active_user_font(
                ssh, font_dir, "selected.ttf"
            )

        new_target = _rmkit_cn.SYSTEM_FONT_PATHS[".ttf"]
        self.assertTrue(selected.active)
        self.assertEqual(ssh.files[new_target], new_font)
        self.assertNotIn(old_target, ssh.files)
        self.assertIn(
            f"<string>{new_target}</string>",
            ssh.files[_rmkit_cn.SYSTEM_FONTCONFIG_FILE].decode("utf-8"),
        )
        self.assertEqual(ssh.files[f"{swap_dir}/file-0"], old_font)
        self.assertTrue(
            any(
                "Could not clean committed font swap backup" in log
                and swap_dir in log
                for log in logs.output
            )
        )

    def test_tight_system_mirror_backup_failure_does_not_rewrite_data(self):
        old_target = _rmkit_cn.SYSTEM_FONT_PATHS[".otf"]
        old_font = b"previous mirror"
        previous = {path: None for path in _rmkit_cn.SYSTEM_FONT_STATE_PATHS}
        previous[old_target] = old_font
        plan = _rmkit_cn._SystemFontMirrorPlan(
            font_data=b"new mirror",
            extension=".ttf",
            previous_files=previous,
            reclaim_before_write=True,
        )
        ssh = FakeSSH({old_target: old_font})
        real_remote_sha256 = _rmkit_cn._remote_sha256

        def corrupt_backup_hash(client, path):
            if "/.font-data-swap-" in path:
                return "0" * 64
            return real_remote_sha256(client, path)

        with patch.object(
            _rmkit_cn, "_remote_sha256", side_effect=corrupt_backup_hash
        ), self.assertRaisesRegex(RuntimeError, "交换备份哈希不一致"):
            _rmkit_cn._install_system_font_mirror(
                plan=plan, ssh_client=ssh, font_family="New"
            )

        self.assertEqual(ssh.files, {old_target: old_font})
        self.assertEqual(ssh.transfer_count, 0)
        data_removal = "rm -f " + " ".join(_rmkit_cn.SYSTEM_FONT_PATHS.values())
        self.assertNotIn(
            data_removal,
            [value for kind, value in ssh.events if kind == "exec"],
        )

    def test_system_mirror_uses_normal_path_at_coexistence_boundary(self):
        old_target = _rmkit_cn.SYSTEM_FONT_PATHS[".otf"]
        new_font = b"complete replacement"
        ssh = FakeSSH({old_target: b"previous mirror"})

        with patch.object(
            _rmkit_cn,
            "_data_free_bytes",
            return_value=_rmkit_cn.SYSTEM_FONT_FREE_RESERVE + len(new_font),
        ):
            plan = _rmkit_cn._prepare_system_font_mirror(ssh, new_font, ".ttf")

        self.assertFalse(plan.reclaim_before_write)

    def test_system_mirror_rechecks_capacity_before_any_write(self):
        ssh = self.make_ssh()
        plan = _rmkit_cn._prepare_system_font_mirror(ssh, b"new font", ".ttf")
        before = dict(ssh.files)
        ssh.events.clear()
        with patch.object(_rmkit_cn, "_data_free_bytes", return_value=0), \
                self.assertRaisesRegex(RuntimeError, "/data 空间不足"):
            _rmkit_cn._install_system_font_mirror(ssh, plan, "Test")
        self.assertEqual(ssh.files, before)
        self.assertEqual(ssh.events, [])
        self.assertEqual(ssh.transfer_count, 0)

    def test_system_mirror_refuses_partition_change_before_write(self):
        ssh = self.make_ssh()
        plan = _rmkit_cn._prepare_system_font_mirror(ssh, b"new font", ".ttf")
        before = dict(ssh.files)
        with patch.object(_rmkit_cn, "_data_free_bytes", return_value=
                          _rmkit_cn._DataFreeBytes(100 * 1048576, legacy_storage=True)), \
                self.assertRaisesRegex(RuntimeError, "目标分区发生变化"):
            _rmkit_cn._install_system_font_mirror(ssh, plan, "Test")
        self.assertEqual(ssh.files, before)
        self.assertEqual(ssh.transfer_count, 0)

    def test_tight_system_mirror_space_drift_restores_exact_previous_state(self):
        old_target = _rmkit_cn.SYSTEM_FONT_PATHS[".otf"]
        ssh = self.make_ssh()
        ssh.files[old_target] = b"previous font larger than new"
        before = dict(ssh.files)
        available = _rmkit_cn.SYSTEM_FONT_FREE_RESERVE
        with patch.object(_rmkit_cn, "_data_free_bytes", side_effect=(available, available, available)):
            plan = _rmkit_cn._prepare_system_font_mirror(ssh, b"new", ".ttf")
            self.assertTrue(plan.reclaim_before_write)
            with self.assertRaisesRegex(RuntimeError, "/data 空间不足"):
                _rmkit_cn._install_system_font_mirror(ssh, plan, "Test")
        self.assertEqual(ssh.files, before)

    def test_root_backed_font_mirror_uses_verified_root_capacity(self):
        from tests.test_device_storage import root_snapshot

        ssh = self.make_ssh()
        original_exec = ssh.exec_checked
        def execute(command):
            if command == _rmkit_cn.SYSTEM_FONT_FREE_COMMAND:
                return "/=0"
            if command == _rmkit_cn.storage.ROOT_SPACE_COMMAND:
                return root_snapshot()
            return original_exec(command)
        ssh.exec_checked = execute
        plan = _rmkit_cn._prepare_system_font_mirror(ssh, b"small font", ".ttf")
        self.assertTrue(plan.legacy_storage)
        self.assertEqual(plan.free_reserve, 8 * 1048576)
        _rmkit_cn._install_system_font_mirror(ssh, plan, "Test")
        self.assertEqual(ssh.files[_rmkit_cn.SYSTEM_FONT_PATHS[".ttf"]], b"small font")
        with self.assertRaisesRegex(RuntimeError, r"根分区.*还差.*仅保存在 /home"):
            _rmkit_cn._prepare_system_font_mirror(ssh, b"x" * (3 * 1048576), ".ttf")

    def test_large_system_font_is_allowed_with_sufficient_final_capacity(self):
        font_dir = "/home/root/.local/share/fonts"
        target = f"{font_dir}/selected.ttf"
        font_data = b"x" * (24 * 1024 * 1024 + 1)
        ssh = FakeSSH({target: font_data})

        _rmkit_cn.set_active_user_font(ssh, font_dir, "selected.ttf")

        self.assertEqual(ssh.files[_rmkit_cn.SYSTEM_FONT_PATHS[".ttf"]], font_data)

    def test_tight_system_mirror_failure_restores_previous_mirror(self):
        font_dir = "/home/root/.local/share/fonts"
        source = f"{font_dir}/selected.ttf"
        old_target = _rmkit_cn.SYSTEM_FONT_PATHS[".otf"]
        old_config = b"<fontconfig>exact previous root config</fontconfig>\r\n"
        old_user_config = b"<fontconfig>exact previous user config</fontconfig>\r\n"
        old_font = b"exact previous mirror"
        new_font = b"complete replacement"
        available = _rmkit_cn.SYSTEM_FONT_FREE_RESERVE + len(new_font) - 1
        ssh = FakeSSH(
            {
                source: new_font,
                old_target: old_font,
                _rmkit_cn.SYSTEM_FONTCONFIG_FILE: old_config,
                _rmkit_cn.FONTCONFIG_FILE: old_user_config,
            },
            fail_transfer_at=2,
        )
        before = dict(ssh.files)

        with patch.object(
            _rmkit_cn,
            "_data_free_bytes",
            side_effect=(available, available, available + len(old_font)),
        ), self.assertRaisesRegex(IOError, "simulated upload failure"):
            _rmkit_cn.set_active_user_font(ssh, font_dir, "selected.ttf")

        self.assertEqual(ssh.files, before)
        self.assertFalse(any("/.font-data-swap-" in path for path in ssh.files))

    def test_font_mirror_verification_labels_are_exact(self):
        cases = (
            (
                _rmkit_cn.FONT_MIRROR_VERIFIED_IDENTITY,
                "verified",
                "已实机验证",
            ),
            (
                _rmkit_cn.FONT_MIRROR_MOVE_PENDING_IDENTITY,
                "pending",
                "待实机验证",
            ),
            (
                ("20990101000000", "rm2", "armv7l", "f" * 64),
                "unverified",
                "未实机验证",
            ),
        )
        for identity, level, label in cases:
            with self.subTest(identity=identity), patch.object(
                tap,
                "get_device_identity",
                return_value=tap.DeviceIdentity(*identity),
            ):
                result = _rmkit_cn.get_font_mirror_verification(FakeSSH())
            self.assertEqual((result.level, result.label), (level, label))

    def test_legacy_localization_font_backup_marker_remains_parseable(self):
        state = {
            path: None for path in _rmkit_cn.LEGACY_SYSTEM_FONT_BACKUP_PATHS
        }
        marker = {"system_mirror_before_localization": state}

        self.assertEqual(_rmkit_cn._parse_system_font_backup_state(marker), state)

    def test_setting_font_cleans_legacy_root_mirror_and_validation_files(self):
        font_dir = "/home/root/.local/share/fonts"
        target = f"{font_dir}/selected.ttf"
        files = {
            target: b"selected",
            _rmkit_cn.LEGACY_SYSTEM_FONT_PATHS[".otf"]: b"legacy",
            **{path: b"test" for path in _rmkit_cn.SYSTEM_FONT_VALIDATION_ARTIFACTS},
        }
        ssh = FakeSSH(files)

        _rmkit_cn.set_active_user_font(ssh, font_dir, "selected.ttf")

        for path in _rmkit_cn.LEGACY_SYSTEM_FONT_PATHS.values():
            self.assertNotIn(path, ssh.files)
        for path in _rmkit_cn.SYSTEM_FONT_VALIDATION_ARTIFACTS:
            self.assertNotIn(path, ssh.files)
        self.assertEqual(
            ssh.files[_rmkit_cn.SYSTEM_FONT_PATHS[".ttf"]], b"selected"
        )

    def test_user_font_config_source_stays_active_when_system_mirror_matches(self):
        font_dir = "/home/root/.local/share/fonts"
        source = f"{font_dir}/selected.ttf"
        data_target = _rmkit_cn.SYSTEM_FONT_PATHS[".ttf"]
        config = _rmkit_cn.fontconfig_override("Selected", source).encode("utf-8")
        matches = {
            pattern: data_target for pattern in _rmkit_cn.FONT_OVERRIDE_MATCH_PATTERNS
        }
        ssh = FakeSSH(
            {
                source: b"source",
                data_target: b"source",
                _rmkit_cn.FONTCONFIG_FILE: config,
            },
            font_match_paths=matches,
        )

        fonts = _rmkit_cn.list_user_fonts(ssh, font_dir)

        self.assertEqual(
            [(font.filename, font.active) for font in fonts],
            [("selected.ttf", True)],
        )
        with self.assertRaisesRegex(RuntimeError, "当前系统字体不能删除"):
            _rmkit_cn.delete_user_font(ssh, font_dir, "selected.ttf")

    def test_set_active_user_font_restores_system_mirror_on_match_failure(self):
        font_dir = "/home/root/.local/share/fonts"
        target = f"{font_dir}/selected.otf"
        old_system_font = _rmkit_cn.SYSTEM_FONT_PATHS[".ttf"]
        old_system_config = b"<fontconfig>exact old system config</fontconfig>\r\n"
        previous_user_config = b"<fontconfig>exact old user config</fontconfig>\r\n"
        mismatch = {
            pattern: "/usr/share/fonts/stock.ttf"
            for pattern in _rmkit_cn.FONT_OVERRIDE_MATCH_PATTERNS
        }
        ssh = FakeSSH(
            {
                target: b"new otf font",
                old_system_font: b"exact old system font",
                _rmkit_cn.SYSTEM_FONTCONFIG_FILE: old_system_config,
                _rmkit_cn.FONTCONFIG_FILE: previous_user_config,
            },
            system_font_match_paths=mismatch,
        )
        before = dict(ssh.files)

        with self.assertRaisesRegex(RuntimeError, "锁屏字体匹配校验失败"):
            _rmkit_cn.set_active_user_font(ssh, font_dir, "selected.otf")

        self.assertEqual(ssh.files, before)
        self.assertFalse(any(".rmtool-" in path for path in ssh.files))

    def test_install_user_font_cleanup_failure_rolls_back_both_levels(self):
        remote_dir = "/home/root/.local/share/fonts"
        remote_path = f"{remote_dir}/selected.ttf"
        old_user_config = b"<fontconfig>exact old user config</fontconfig>\r\n"
        old_system_font = _rmkit_cn.SYSTEM_FONT_PATHS[".otf"]
        old_system_config = b"<fontconfig>exact old system config</fontconfig>\r\n"
        ssh = FakeSSH(
            {
                remote_path: b"exact old user font",
                _rmkit_cn.FONTCONFIG_FILE: old_user_config,
                old_system_font: b"exact old system font",
                _rmkit_cn.SYSTEM_FONTCONFIG_FILE: old_system_config,
            },
            fail_exec_once_contains=(f"rm -f {remote_path}.rmtool-",),
        )
        before = dict(ssh.files)

        with self.assertRaisesRegex(IOError, "one-time command failure"):
            _rmkit_cn.install_user_font_override(
                ssh,
                self.make_font(b"replacement font", "replacement.ttf"),
                remote_dir,
                "selected.ttf",
            )

        self.assertEqual(ssh.files, before)
        self.assertFalse(any(".rmtool-" in path for path in ssh.files))

    def test_localization_restore_recovers_prior_user_owned_system_mirror(self):
        prior_system_font = _rmkit_cn.SYSTEM_FONT_PATHS[".ttf"]
        prior_system_font_data = b"exact prior lock-screen font"
        prior_system_config = _rmkit_cn.fontconfig_override(
            "Prior User Font", prior_system_font
        ).replace(
            "<!-- ponytail: user-level UI font override; restore the prior file to undo. -->",
            "<!-- rmtool system UI font; owner: user -->",
        ).encode("utf-8")
        prior_user_config = b"<fontconfig>exact prior user bytes</fontconfig>\r\n"
        managed_data = b"managed localization font"
        ssh = FakeSSH(
            {
                _rmkit_cn.FONTCONFIG_FILE: prior_user_config,
                prior_system_font: prior_system_font_data,
                _rmkit_cn.SYSTEM_FONTCONFIG_FILE: prior_system_config,
            },
            cjk_available=False,
            cjk_font_data=(managed_data,),
        )

        _rmkit_cn._install_managed_font(
            ssh,
            self.make_font(managed_data, "managed.otf"),
            "Managed Localization Font",
        )
        _rmkit_cn._remove_managed_font(ssh)

        self.assertEqual(ssh.files[_rmkit_cn.FONTCONFIG_FILE], prior_user_config)
        self.assertEqual(ssh.files[prior_system_font], prior_system_font_data)
        self.assertEqual(
            ssh.files[_rmkit_cn.SYSTEM_FONTCONFIG_FILE], prior_system_config
        )
        for backup_path in _rmkit_cn.SYSTEM_FONT_BACKUP_PATHS.values():
            self.assertNotIn(backup_path, ssh.files)

    def test_localization_restore_keeps_later_user_owned_system_mirror(self):
        managed_data = b"managed localization font"
        ssh = FakeSSH(
            cjk_available=False,
            cjk_font_data=(managed_data,),
        )
        _rmkit_cn._install_managed_font(
            ssh,
            self.make_font(managed_data, "managed.otf"),
            "Managed Localization Font",
        )
        later_target = _rmkit_cn.SYSTEM_FONT_PATHS[".ttf"]
        later_data = b"later user-selected system font"
        later_config = _rmkit_cn.fontconfig_override(
            "Later User Font", later_target
        ).replace(
            "<!-- ponytail: user-level UI font override; restore the prior file to undo. -->",
            "<!-- rmtool system UI font; owner: user -->",
        ).encode("utf-8")
        ssh.files.pop(_rmkit_cn.SYSTEM_FONT_PATHS[".otf"], None)
        ssh.files[later_target] = later_data
        ssh.files[_rmkit_cn.SYSTEM_FONTCONFIG_FILE] = later_config

        _rmkit_cn._remove_managed_font(ssh)

        self.assertEqual(ssh.files[later_target], later_data)
        self.assertEqual(ssh.files[_rmkit_cn.SYSTEM_FONTCONFIG_FILE], later_config)
        for backup_path in _rmkit_cn.SYSTEM_FONT_BACKUP_PATHS.values():
            self.assertNotIn(backup_path, ssh.files)

    def test_set_active_user_font_uses_exact_path_for_duplicate_family(self):
        font_dir = "/home/root/.local/share/fonts"
        old_path = f"{font_dir}/old-name.ttf"
        new_path = f"{font_dir}/new-name.ttf"
        ssh = FakeSSH(
            {old_path: b"old", new_path: b"new"},
            device_font_family="Duplicate Family",
        )

        selected = _rmkit_cn.set_active_user_font(ssh, font_dir, "new-name.ttf")

        self.assertTrue(selected.active)
        self.assertEqual(selected.remote_path, new_path)
        config = ET.fromstring(ssh.files[_rmkit_cn.FONTCONFIG_FILE].decode("utf-8"))
        self.assertEqual(
            config.find("./match[@target='scan']/test[@name='file']/string").text,
            new_path,
        )

    def test_legacy_rm2_refreshes_only_font_directory_and_checks_match(self):
        directory = _rmkit_cn.USER_FONT_REPOSITORY
        target = f"{directory}/zwzt.ttf"
        ssh = FakeSSH({target: b"font"}, firmware="20221208102714", cjk_available=False)
        with patch.object(_rmkit_cn.storage, "system_free_bytes", return_value=("/", 22254 * 1024)):
            selected = _rmkit_cn.set_active_user_font(
                ssh, directory, "zwzt.ttf", lock_screen_support=True
            )
        self.assertTrue(selected.active)
        self.assertIn(_rmkit_cn.FONTCONFIG_FILE, ssh.files)
        self.assertEqual(ssh.files[_rmkit_cn.SYSTEM_FONT_PATHS[".ttf"]], b"font")
        commands = [cmd for kind, cmd in ssh.events if kind == "exec"]
        self.assertEqual([cmd for cmd in commands if cmd.startswith("fc-cache ")],
                         [f"fc-cache -f -v {directory}"])
        self.assertEqual(
            [shlex.split(cmd)[2] for cmd in commands if cmd.startswith("fc-match ")],
            list(_rmkit_cn.FONT_OVERRIDE_MATCH_PATTERNS),
        )

    def test_legacy_rm2_match_failure_removes_only_new_config_and_refreshes_fonts(self):
        directory = _rmkit_cn.USER_FONT_REPOSITORY
        target = f"{directory}/zwzt.ttf"
        ssh = FakeSSH(
            {target: b"font"}, firmware="20221208102714",
            font_match_paths={"reMarkable Sans:lang=zh-cn": "/usr/share/fonts/default.ttf"},
        )
        with self.assertRaisesRegex(RuntimeError, "字体匹配校验失败") as error:
            _rmkit_cn.set_active_user_font(ssh, directory, "zwzt.ttf", lock_screen_support=False)
        self.assertNotIn("回滚未完整", str(error.exception))
        self.assertNotIn(_rmkit_cn.FONTCONFIG_FILE, ssh.files)
        self.assertEqual(ssh.files[target], b"font")
        self.assertEqual(ssh.events.count(("exec", f"fc-cache -f -v {directory}")), 2)

    def test_set_active_user_font_restores_exact_fontconfig_bytes_on_failure(self):
        font_dir = "/home/root/.local/share/fonts"
        target = f"{font_dir}/candidate.ttf"
        previous = b"\x00<fontconfig>exact prior bytes</fontconfig>\r\n"
        mismatch = {pattern: target for pattern in _rmkit_cn.FONT_OVERRIDE_MATCH_PATTERNS}
        mismatch["reMarkable Sans:lang=zh-cn"] = "/usr/share/fonts/default.ttf"
        ssh = FakeSSH(
            {target: b"candidate", _rmkit_cn.FONTCONFIG_FILE: previous},
            font_match_paths=mismatch,
        )

        with self.assertRaisesRegex(RuntimeError, "字体匹配校验失败"):
            _rmkit_cn.set_active_user_font(ssh, font_dir, "candidate.ttf")

        self.assertEqual(ssh.files[_rmkit_cn.FONTCONFIG_FILE], previous)

    def test_set_active_user_font_restores_config_after_transfer_failure(self):
        font_dir = "/home/root/.local/share/fonts"
        target = f"{font_dir}/candidate.ttf"
        previous = b"<fontconfig>prior transfer bytes</fontconfig>\r\n"
        ssh = FakeSSH(
            {target: b"candidate", _rmkit_cn.FONTCONFIG_FILE: previous},
            fail_transfer_at=1,
        )

        with self.assertRaisesRegex(IOError, "upload failure"):
            _rmkit_cn.set_active_user_font(ssh, font_dir, "candidate.ttf")

        self.assertEqual(ssh.files[_rmkit_cn.FONTCONFIG_FILE], previous)
        self.assertNotIn(f"{_rmkit_cn.FONTCONFIG_FILE}.tmp", ssh.files)

    def test_set_active_user_font_restores_config_after_cache_failure(self):
        font_dir = "/home/root/.local/share/fonts"
        target = f"{font_dir}/candidate.ttf"
        previous = b"<fontconfig>prior cache bytes</fontconfig>\n"
        ssh = FakeSSH(
            {target: b"candidate", _rmkit_cn.FONTCONFIG_FILE: previous},
            fail_cache_count=1,
        )

        with self.assertRaisesRegex(IOError, "cache failure"):
            _rmkit_cn.set_active_user_font(ssh, font_dir, "candidate.ttf")

        self.assertEqual(ssh.files[_rmkit_cn.FONTCONFIG_FILE], previous)
        self.assertNotIn(f"{_rmkit_cn.FONTCONFIG_FILE}.tmp", ssh.files)

    def test_persistent_font_cache_failure_does_not_misreport_config_restore(self):
        directory = _rmkit_cn.USER_FONT_REPOSITORY
        target = f"{directory}/zwzt.ttf"
        previous = b"<fontconfig/>\r\n"
        ssh = FakeSSH(
            {target: b"font", _rmkit_cn.FONTCONFIG_FILE: previous}, fail_cache_count=2,
        )
        with self.assertRaisesRegex(RuntimeError, "字体配置已还原，但字体缓存刷新失败") as error:
            _rmkit_cn.set_active_user_font(ssh, directory, "zwzt.ttf", lock_screen_support=False)
        self.assertNotIn("字体配置恢复失败", str(error.exception))
        self.assertEqual(ssh.files[_rmkit_cn.FONTCONFIG_FILE], previous)
        self.assertEqual(ssh.files[target], b"font")

    def test_upload_user_font_restores_replaced_file_when_cache_fails(self):
        font_dir = "/home/root/.local/share/fonts"
        target = f"{font_dir}/replace.ttf"
        ssh = FakeSSH({target: b"old"}, fail_cache_count=1)

        with self.assertRaisesRegex(IOError, "cache failure"):
            _rmkit_cn.upload_user_font(
                ssh, self.make_font(b"new", "replace.ttf"), font_dir, "replace.ttf"
            )

        self.assertEqual(ssh.files[target], b"old")
        self.assertFalse(any(".rmtool-" in path for path in ssh.files))

    def test_upload_user_font_rolls_back_if_refresh_changes_ui_matches(self):
        font_dir = "/home/root/.local/share/fonts"
        target = f"{font_dir}/replace.ttf"
        original_matches = ("/usr/share/fonts/default.ttf",)
        ssh = FakeSSH({target: b"old"})

        with patch.object(
            _rmkit_cn,
            "_ui_font_match_paths",
            side_effect=[original_matches, original_matches, (target,)],
        ), self.assertRaisesRegex(RuntimeError, "系统字体匹配发生变化"):
            _rmkit_cn.upload_user_font(
                ssh, self.make_font(b"new", "replace.ttf"), font_dir, "replace.ttf"
            )

        self.assertEqual(ssh.files[target], b"old")
        self.assertFalse(any(".rmtool-" in path for path in ssh.files))

    def test_upload_user_font_restores_replaced_file_when_backup_remove_fails(self):
        font_dir = "/home/root/.local/share/fonts"
        target = f"{font_dir}/replace.ttf"
        ssh = FakeSSH({target: b"old"})
        failed = False

        class RemoveOnceSFTP(FakeSFTP):
            def remove(self, path):
                nonlocal failed
                if path.endswith(".bak") and not failed:
                    failed = True
                    raise IOError("simulated remove failure")
                return super().remove(path)

        @contextmanager
        def failing_session():
            yield RemoveOnceSFTP(ssh.files)

        ssh.sftp_session = failing_session

        with self.assertRaisesRegex(IOError, "remove failure"):
            _rmkit_cn.upload_user_font(
                ssh, self.make_font(b"new", "replace.ttf"), font_dir, "replace.ttf"
            )

        self.assertEqual(ssh.files[target], b"old")
        self.assertFalse(any(".rmtool-" in path for path in ssh.files))

    def test_upload_user_font_cleans_partial_transfer(self):
        font_dir = "/home/root/.local/share/fonts"
        target = f"{font_dir}/new.ttf"
        ssh = FakeSSH(fail_transfer_at=1)

        with self.assertRaisesRegex(IOError, "upload failure"):
            _rmkit_cn.upload_user_font(
                ssh, self.make_font(b"new", "new.ttf"), font_dir, "new.ttf"
            )

        self.assertNotIn(target, ssh.files)
        self.assertFalse(any(".rmtool-" in path for path in ssh.files))

    def test_delete_user_font_blocks_active_and_deletes_only_selected_file(self):
        font_dir = "/home/root/.local/share/fonts"
        active = f"{font_dir}/active.ttf"
        inactive = f"{font_dir}/inactive.ttf"
        config = _rmkit_cn.fontconfig_override("Family", active).encode("utf-8")
        ssh = FakeSSH(
            {
                active: b"active",
                inactive: b"inactive",
                f"{font_dir}/keep.otf": b"keep",
                _rmkit_cn.FONTCONFIG_FILE: config,
            }
        )

        with self.assertRaisesRegex(RuntimeError, "当前系统字体不能删除"):
            _rmkit_cn.delete_user_font(ssh, font_dir, "active.ttf")
        _rmkit_cn.delete_user_font(ssh, font_dir, "inactive.ttf")

        self.assertIn(active, ssh.files)
        self.assertNotIn(inactive, ssh.files)
        self.assertIn(f"{font_dir}/keep.otf", ssh.files)

    def test_delete_user_font_restores_selected_file_when_cache_fails(self):
        font_dir = "/home/root/.local/share/fonts"
        target = f"{font_dir}/inactive.ttf"
        ssh = FakeSSH({target: b"inactive"}, fail_cache_count=1)

        with self.assertRaisesRegex(IOError, "cache failure"):
            _rmkit_cn.delete_user_font(ssh, font_dir, "inactive.ttf")

        self.assertEqual(ssh.files[target], b"inactive")
        self.assertFalse(any("rmtool-delete" in path for path in ssh.files))

    def test_delete_user_font_restores_selected_file_when_backup_remove_fails(self):
        font_dir = "/home/root/.local/share/fonts"
        target = f"{font_dir}/inactive.ttf"
        ssh = FakeSSH({target: b"inactive"})
        failed = False

        class RemoveOnceSFTP(FakeSFTP):
            def remove(self, path):
                nonlocal failed
                if "rmtool-delete" in path and not failed:
                    failed = True
                    raise IOError("simulated remove failure")
                return super().remove(path)

        @contextmanager
        def failing_session():
            yield RemoveOnceSFTP(ssh.files)

        ssh.sftp_session = failing_session

        with self.assertRaisesRegex(IOError, "remove failure"):
            _rmkit_cn.delete_user_font(ssh, font_dir, "inactive.ttf")

        self.assertEqual(ssh.files[target], b"inactive")
        self.assertFalse(any("rmtool-delete" in path for path in ssh.files))

    def test_delete_user_font_revalidates_regular_file_before_removal(self):
        font_dir = "/home/root/.local/share/fonts"
        target = f"{font_dir}/link.ttf"
        ssh = FakeSSH({target: b"link target"})

        class SymlinkSFTP(FakeSFTP):
            def lstat(self, path):
                if path == target:
                    return SimpleNamespace(st_mode=stat.S_IFLNK | 0o777)
                return super().lstat(path)

        @contextmanager
        def symlink_session():
            yield SymlinkSFTP(ssh.files)

        ssh.sftp_session = symlink_session

        with self.assertRaisesRegex(RuntimeError, "不是普通文件"):
            _rmkit_cn.delete_user_font(ssh, font_dir, "link.ttf")

        self.assertEqual(ssh.files[target], b"link target")

    def test_user_font_operations_reject_traversal_system_and_internal_paths(self):
        ssh = FakeSSH()
        for directory, filename in (
            ("/home/root/.local/share/fonts", "../escape.ttf"),
            ("/usr/share/fonts", "system.ttf"),
            (_rmkit_cn.FONT_DIR, "internal.ttf"),
        ):
            with self.subTest(directory=directory, filename=filename):
                with self.assertRaises(RuntimeError):
                    _rmkit_cn.delete_user_font(ssh, directory, filename)

    def test_malformed_font_markers_are_rejected_without_writes(self):
        # A localized carrier makes the font state safety-relevant, so a
        # malformed marker must still abort without touching anything.
        target = _rmkit_cn.CUSTOM_FONT_PATHS[".ttf"]
        malformed_markers = (
            b"{",
            json.dumps(
                {"path": [], "sha256": "0" * 64, "had_fontconfig": False}
            ).encode(),
            json.dumps(
                {"path": target, "sha256": 7, "had_fontconfig": False}
            ).encode(),
            json.dumps(
                {"path": target, "sha256": "0" * 64, "had_fontconfig": 1}
            ).encode(),
        )

        for marker in malformed_markers:
            with self.subTest(marker=marker):
                ssh = self.make_ssh()
                ssh.files[_rmkit_cn.QM_PATH] = self.LOCALIZED_QM
                ssh.files[_rmkit_cn.BACKUP_READY_PATH] = b""
                ssh.files[_rmkit_cn.BACKUP_CONFIG_PATH] = b"[General]\n"
                ssh.files[_rmkit_cn.BACKUP_QM_PATH] = self.STOCK_QM
                ssh.files[_rmkit_cn.FONT_MARKER_PATH] = marker
                before = dict(ssh.files)

                status = _rmkit_cn.get_localization_status(ssh)
                self.assertEqual(status.state, _rmkit_cn.LocalizationState.RECOVERY_REQUIRED)
                self.assertIn("字体标记无效", status.detail)

                self.assertEqual(ssh.files, before)
                self.assertFalse(any(kind == "transfer" for kind, _ in ssh.events))
                self.assertFalse(
                    any(
                        kind == "exec"
                        and value.startswith(
                            ("mkdir ", "cp ", "mv ", "rm ", "touch ", "chmod ", "fc-cache ", "mount ", "systemctl ")
                        )
                        for kind, value in ssh.events
                    )
                )

    def test_stock_carrier_retains_malformed_font_marker_until_explicit_recovery(self):
        ssh = self.make_ssh()
        target = _rmkit_cn.CUSTOM_FONT_PATHS[".ttf"]
        current_config = b"<fontconfig>current managed bytes</fontconfig>\n"
        original_config = b"\x00<fontconfig>exact original</fontconfig>\r\n"
        font_data = b"possibly user-owned font"
        ssh.files[_rmkit_cn.FONT_MARKER_PATH] = b"{"
        ssh.files[_rmkit_cn.FONTCONFIG_FILE] = current_config
        ssh.files[_rmkit_cn.FONTCONFIG_BACKUP_PATH] = original_config
        ssh.files[target] = font_data

        status = _rmkit_cn.get_localization_status(ssh)

        self.assertEqual(status.state, _rmkit_cn.LocalizationState.RECOVERY_REQUIRED)
        self.assertEqual(ssh.files[_rmkit_cn.FONT_MARKER_PATH], b"{")
        self.assertEqual(ssh.files[_rmkit_cn.FONTCONFIG_FILE], current_config)
        self.assertEqual(
            ssh.files[_rmkit_cn.FONTCONFIG_BACKUP_PATH], original_config
        )
        self.assertEqual(ssh.files[target], font_data)

    def test_stale_status_retains_valid_managed_font_state(self):
        target = _rmkit_cn.CUSTOM_FONT_PATHS[".ttf"]
        font_data = b"managed font from stale localization"
        original_config = b"\x00<fontconfig>pre-localization bytes</fontconfig>\r\n"
        ssh = self.make_ssh()
        ssh.files.update(
            {
                _rmkit_cn.BACKUP_READY_PATH: b"",
                _rmkit_cn.BACKUP_CONFIG_PATH: b"[General]\n",
                _rmkit_cn.BACKUP_QM_PATH: b"old-firmware-stock-qm",
                _rmkit_cn.FONTCONFIG_FILE: b"managed override",
                _rmkit_cn.FONTCONFIG_BACKUP_PATH: original_config,
                _rmkit_cn.FONT_MARKER_PATH: json.dumps(
                    {
                        "path": target,
                        "sha256": hashlib.sha256(font_data).hexdigest(),
                        "had_fontconfig": True,
                    },
                    separators=(",", ":"),
                ).encode("ascii"),
                target: font_data,
            }
        )

        before = dict(ssh.files)
        status = _rmkit_cn.get_localization_status(ssh)
        self.assertEqual(status.state, _rmkit_cn.LocalizationState.RECOVERY_REQUIRED)
        self.assertEqual(ssh.files, before)

    def test_stale_backup_cleanup_failure_preserves_retry_metadata(self):
        target = _rmkit_cn.CUSTOM_FONT_PATHS[".ttf"]
        font_data = b"managed font from stale localization"
        original_config = b"exact original fontconfig\r\n"
        marker = json.dumps(
            {
                "path": target,
                "sha256": hashlib.sha256(font_data).hexdigest(),
                "had_fontconfig": True,
            },
            separators=(",", ":"),
        ).encode("ascii")
        ssh = self.make_ssh()
        ssh.files.update(
            {
                _rmkit_cn.BACKUP_READY_PATH: b"",
                _rmkit_cn.BACKUP_CONFIG_PATH: b"[General]\n",
                _rmkit_cn.BACKUP_QM_PATH: b"old-firmware-stock-qm",
                _rmkit_cn.FONTCONFIG_FILE: b"managed override",
                _rmkit_cn.FONTCONFIG_BACKUP_PATH: original_config,
                _rmkit_cn.FONT_MARKER_PATH: marker,
                target: font_data,
            }
        )
        ssh.fail_exec_commands.add(f"rm -f {target}")

        status = _rmkit_cn.get_localization_status(ssh)
        self.assertEqual(status.state, _rmkit_cn.LocalizationState.RECOVERY_REQUIRED)
        self.assertEqual(ssh.files[_rmkit_cn.FONTCONFIG_FILE], b"managed override")
        for path in (
            _rmkit_cn.BACKUP_READY_PATH,
            _rmkit_cn.BACKUP_CONFIG_PATH,
            _rmkit_cn.BACKUP_QM_PATH,
            _rmkit_cn.FONT_MARKER_PATH,
            _rmkit_cn.FONTCONFIG_BACKUP_PATH,
            target,
        ):
            self.assertIn(path, ssh.files)

    def test_stock_carrier_recovers_stale_backup_only_on_explicit_restore(self):
        ssh = self.make_ssh()
        ssh.files[_rmkit_cn.BACKUP_READY_PATH] = b""
        ssh.files[_rmkit_cn.BACKUP_CONFIG_PATH] = b"[General]\n"
        ssh.files[_rmkit_cn.BACKUP_QM_PATH] = b"old-firmware-stock-qm"

        status = _rmkit_cn.get_localization_status(ssh)

        self.assertEqual(status.state, _rmkit_cn.LocalizationState.RECOVERY_REQUIRED)
        _rmkit_cn.restore_localization(ssh)
        self.assertNotIn(_rmkit_cn.BACKUP_READY_PATH, ssh.files)
        self.assertNotIn(_rmkit_cn.BACKUP_QM_PATH, ssh.files)

        result = _rmkit_cn.enable_localization(ssh, self.make_qm())
        self.assertEqual(result.state, _rmkit_cn.LocalizationState.ENABLED)
        self.assertEqual(ssh.files[_rmkit_cn.BACKUP_QM_PATH], self.STOCK_QM)

    def test_stock_carrier_preserves_zeroed_backup_until_restore(self):
        # Regression for the real-device incident: unsynced writes left
        # zero-byte backup files after a hard power-off.
        ssh = self.make_ssh()
        ssh.files[_rmkit_cn.BACKUP_READY_PATH] = b""
        ssh.files[_rmkit_cn.BACKUP_CONFIG_PATH] = b""
        ssh.files[_rmkit_cn.BACKUP_QM_PATH] = b""

        status = _rmkit_cn.get_localization_status(ssh)

        self.assertEqual(status.state, _rmkit_cn.LocalizationState.RECOVERY_REQUIRED)
        self.assertIn(_rmkit_cn.BACKUP_READY_PATH, ssh.files)

    def test_restore_with_stale_backup_and_stock_carrier_is_a_noop(self):
        ssh = self.make_ssh()
        ssh.files[_rmkit_cn.BACKUP_READY_PATH] = b""
        ssh.files[_rmkit_cn.BACKUP_CONFIG_PATH] = b""
        ssh.files[_rmkit_cn.BACKUP_QM_PATH] = b""

        status = _rmkit_cn.restore_localization(ssh)

        self.assertEqual(status.state, _rmkit_cn.LocalizationState.NOT_INSTALLED)
        self.assertEqual(ssh.files[_rmkit_cn.QM_PATH], self.STOCK_QM)
        self.assertNotIn(_rmkit_cn.BACKUP_READY_PATH, ssh.files)
        exec_commands = [value for kind, value in ssh.events if kind == "exec"]
        self.assertNotIn("systemctl stop xochitl", exec_commands)

    def test_restore_keeps_all_retry_metadata_when_font_removal_fails(self):
        font_data = b"managed-font"
        target = _rmkit_cn.CUSTOM_FONT_PATHS[".otf"]
        marker = json.dumps(
            {
                "path": target,
                "sha256": hashlib.sha256(font_data).hexdigest(),
                "had_fontconfig": True,
            },
            separators=(",", ":"),
        ).encode("ascii")
        remove_command = f"rm -f {target}"
        ssh = FakeSSH(
            {
                _rmkit_cn.CONFIG_PATH: b"[General]\nlanguage=fr_FR\nruntime=1\n",
                **self.managed_files(),
                target: font_data,
                _rmkit_cn.FONTCONFIG_FILE: b"managed fontconfig",
                _rmkit_cn.FONTCONFIG_BACKUP_PATH: b"original user fontconfig",
                _rmkit_cn.FONT_MARKER_PATH: marker,
            },
            cjk_available=False,
            cjk_font_data=(font_data,),
            fail_exec_commands=(remove_command,),
        )

        with self.assertRaisesRegex(IOError, "simulated command failure"):
            _rmkit_cn.restore_localization(ssh)

        self.assertEqual(ssh.files[_rmkit_cn.QM_PATH], self.STOCK_QM)
        self.assertNotIn(b"language=fr_FR", ssh.files[_rmkit_cn.CONFIG_PATH])
        for path in (
            _rmkit_cn.BACKUP_READY_PATH,
            _rmkit_cn.BACKUP_CONFIG_PATH,
            _rmkit_cn.BACKUP_QM_PATH,
            _rmkit_cn.FONT_MARKER_PATH,
            _rmkit_cn.FONTCONFIG_BACKUP_PATH,
        ):
            self.assertIn(path, ssh.files)

        ssh.fail_exec_commands.clear()
        result = _rmkit_cn.restore_localization(ssh)

        self.assertEqual(result.state, _rmkit_cn.LocalizationState.NOT_INSTALLED)
        self.assertNotIn(target, ssh.files)
        for path in (
            _rmkit_cn.BACKUP_READY_PATH,
            _rmkit_cn.BACKUP_CONFIG_PATH,
            _rmkit_cn.BACKUP_QM_PATH,
            _rmkit_cn.FONT_MARKER_PATH,
            _rmkit_cn.FONTCONFIG_BACKUP_PATH,
        ):
            self.assertNotIn(path, ssh.files)

    def test_failed_enable_keeps_retry_metadata_when_font_rollback_fails(self):
        font_data = b"new-managed-cjk-font"
        target = _rmkit_cn.CUSTOM_FONT_PATHS[".ttf"]
        remove_command = f"rm -f {target}"
        ssh = self.make_ssh(
            cjk_available=False,
            cjk_font_data=(font_data,),
            fail_exec_commands=(remove_command,),
        )
        transfer = ssh.transfer_file

        def fail_config_once(local, remote):
            if remote == f"{_rmkit_cn.CONFIG_PATH}.tmp":
                ssh.transfer_file = transfer
                ssh.fail_transfer_at = ssh.transfer_count + 1
            return transfer(local, remote)

        ssh.transfer_file = fail_config_once

        with self.assertRaisesRegex(IOError, "simulated upload failure"):
            _rmkit_cn.enable_localization(
                ssh,
                self.make_qm(),
                self.make_font(font_data),
                "Managed UI Font",
            )

        self.assertEqual(ssh.files[_rmkit_cn.QM_PATH], self.STOCK_QM)
        self.assertEqual(ssh.files[_rmkit_cn.CONFIG_PATH], b"[General]\n")
        for path in (
            _rmkit_cn.BACKUP_READY_PATH,
            _rmkit_cn.BACKUP_CONFIG_PATH,
            _rmkit_cn.BACKUP_QM_PATH,
            _rmkit_cn.FONT_MARKER_PATH,
        ):
            self.assertIn(path, ssh.files)

        ssh.fail_exec_commands.clear()
        result = _rmkit_cn.restore_localization(ssh)

        self.assertEqual(result.state, _rmkit_cn.LocalizationState.NOT_INSTALLED)
        self.assertNotIn(target, ssh.files)
        self.assertNotIn(_rmkit_cn.FONT_MARKER_PATH, ssh.files)
        self.assertNotIn(_rmkit_cn.BACKUP_READY_PATH, ssh.files)

    def test_restore_removes_only_hash_matching_managed_font(self):
        for changed in (False, True):
            with self.subTest(changed=changed):
                original_font = b"managed-cjk-font"
                current_font = b"user-replaced-font" if changed else original_font
                font_path = _rmkit_cn.CUSTOM_FONT_PATHS[".otf"]
                marker = json.dumps(
                    {
                        "path": font_path,
                        "sha256": hashlib.sha256(original_font).hexdigest(),
                        "had_fontconfig": False,
                    },
                    separators=(",", ":"),
                ).encode("ascii")
                ssh = FakeSSH(
                    {
                        _rmkit_cn.CONFIG_PATH: b"[General]\nlanguage=fr_FR\n",
                        **self.managed_files(),
                        font_path: current_font,
                        _rmkit_cn.FONT_MARKER_PATH: marker,
                    }
                )

                _rmkit_cn.restore_localization(ssh)

                self.assertEqual(font_path in ssh.files, changed)
                if changed:
                    self.assertEqual(ssh.files[font_path], current_font)
                self.assertNotIn(_rmkit_cn.FONT_MARKER_PATH, ssh.files)

    def test_bundled_font_and_cloud_translation_inputs_are_present(self):
        font_path = (ROOT / "assets/fonts") / _rmkit_cn.BUNDLED_FONT_NAME
        license_path = (ROOT / "assets/fonts/LICENSE")
        qm_path = (ROOT / "translations/reMarkable_zh_CN.qm")
        ferrari_qm_path = (ROOT / "translations/reMarkable_zh_CN_ferrari.qm")
        legacy_qm_path = (ROOT / "translations/reMarkable_zh_CN-20260612085811-legacy.qm"
        )
        beta_qm_path = (ROOT / "translations/reMarkable_zh_CN-20260629074044.qm"
        )
        beta_164_paths = {
            platform: (ROOT / f"translations/reMarkable_zh_CN-3.28.0.164-{platform}.qm"
            )
            for platform in ("chiappa", "ferrari")
        }
        beta_166_path = (ROOT / "translations/reMarkable_zh_CN-3.28.0.166-ferrari.qm"
        )
        manifest_path = (ROOT / "translations/manifest.json")
        self.assertEqual(
            _rmkit_cn.BUNDLED_TRANSLATION_MANIFEST_PATH,
            Path(_rmkit_cn.__file__).resolve().parent
            / "translations"
            / "manifest.json",
        )

        self.assertEqual(font_path.stat().st_size, 16_437_364)
        self.assertEqual(
            hashlib.sha256(font_path.read_bytes()).hexdigest(),
            _rmkit_cn.BUNDLED_FONT_SHA256,
        )
        self.assertIn(
            "SIL OPEN FONT LICENSE Version 1.1",
            license_path.read_text(encoding="utf-8"),
        )
        packages = _rmkit_cn.parse_translation_manifest(manifest_path.read_bytes())
        package = packages[_rmkit_cn.SUPPORTED_FIRMWARE]
        self.assertEqual(package.size, qm_path.stat().st_size)
        self.assertEqual(
            package.localized_qm_sha256,
            hashlib.sha256(qm_path.read_bytes()).hexdigest(),
        )
        self.assertEqual(
            package.stock_french_sha256,
            "8e0db0f7a2d3116469e1aae4f52657ccc38d0422b5b958ae512554bd018f285e",
        )
        self.assertEqual(package.platform, "chiappa")
        self.assertEqual(len(package.variants), 4)
        ferrari = package.variants[0]
        self.assertEqual(ferrari.platform, "ferrari")
        self.assertEqual(ferrari.size, ferrari_qm_path.stat().st_size)
        self.assertEqual(
            ferrari.localized_qm_sha256,
            hashlib.sha256(ferrari_qm_path.read_bytes()).hexdigest(),
        )
        self.assertEqual(
            ferrari.stock_french_sha256,
            "9f62dc83b150e48b8d4e1688c1b16d22aa09fdd1ba09b772954394ec6c1ab4fb",
        )
        tatsu = package.variants[1]
        self.assertEqual(tatsu.release_version, package.release_version)
        self.assertEqual(tatsu.channel, package.channel)
        self.assertEqual(tatsu.platform, "tatsu")
        self.assertEqual(tatsu.asset, package.asset)
        self.assertEqual(tatsu.size, 175_578)
        self.assertEqual(tatsu.localized_qm_sha256, package.localized_qm_sha256)
        self.assertEqual(
            tatsu.stock_french_sha256,
            "2ee88b18955776e8f6f52949b6c172d50d14f60f3e59d75db7d17881377a7b3a",
        )
        legacy_bytes = legacy_qm_path.read_bytes()
        rm1, rm2 = package.variants[2:]
        self.assertEqual([rm1.platform, rm2.platform], ["rm1", "rm2"])
        self.assertEqual(rm1.release_version, package.release_version)
        self.assertEqual(rm2.release_version, package.release_version)
        self.assertEqual(rm1.channel, package.channel)
        self.assertEqual(rm2.channel, package.channel)
        self.assertEqual(rm1.asset, legacy_qm_path.name)
        self.assertEqual(rm2.asset, legacy_qm_path.name)
        self.assertEqual(rm1.size, len(legacy_bytes))
        self.assertEqual(rm2.size, len(legacy_bytes))
        self.assertEqual(rm1.size, 188_466)
        self.assertEqual(
            hashlib.sha256(legacy_bytes).hexdigest(),
            "f29f6bd02cc98f8d357bd286bff6f354d3ba4219c2bf7d7bf339a61f01b7dc2e",
        )
        self.assertEqual(
            rm1.localized_qm_sha256,
            hashlib.sha256(legacy_bytes).hexdigest(),
        )
        self.assertEqual(rm2.localized_qm_sha256, rm1.localized_qm_sha256)
        self.assertEqual(
            rm1.stock_french_sha256,
            "0767babb6d55fc960565568d6af89455ba233194a4d887d70bd1c7987c3898a4",
        )
        self.assertEqual(
            rm2.stock_french_sha256,
            "8080219cb5b3a75a1423ac0cee5bd12d3ee1c9029ff22ecf981cf075559900a7",
        )
        self.assertEqual(package.release_version, "3.27.3.0")
        self.assertEqual(package.channel, "stable")
        previous = packages["20260506100933"]
        self.assertEqual(previous.release_version, "3.27.1.0")
        self.assertEqual(previous.asset, package.asset)
        self.assertEqual(previous.localized_qm_sha256, package.localized_qm_sha256)
        self.assertEqual(previous.stock_french_sha256, package.stock_french_sha256)
        self.assertEqual(len(previous.variants), 1)
        self.assertEqual(
            [previous.platform, *(item.platform for item in previous.variants)],
            ["chiappa", "ferrari"],
        )
        previous_ferrari = previous.variants[0]
        self.assertEqual(previous_ferrari.asset, ferrari.asset)
        self.assertEqual(
            previous_ferrari.localized_qm_sha256,
            ferrari.localized_qm_sha256,
        )
        self.assertEqual(
            previous_ferrari.stock_french_sha256,
            ferrari.stock_french_sha256,
        )
        beta = packages["20260629074044"]
        beta_bytes = beta_qm_path.read_bytes()
        self.assertEqual(beta.release_version, "3.28.0.162")
        self.assertEqual(beta.channel, "beta")
        self.assertEqual(beta.platform, "chiappa")
        self.assertEqual(beta.asset, beta_qm_path.name)
        self.assertEqual(beta.size, len(beta_bytes))
        self.assertEqual(beta.size, 178_229)
        self.assertEqual(
            hashlib.sha256(beta_bytes).hexdigest(),
            "496dc225fc6b50180ebaa44917717b3b7ad27ee79295a92ea5548384eace10b2",
        )
        self.assertEqual(
            beta.localized_qm_sha256,
            hashlib.sha256(beta_bytes).hexdigest(),
        )
        self.assertEqual(
            beta.stock_french_sha256,
            "3d722f4018f33a24c738bfd14f821603c176d06c9d7e81714e2763d3d40eeb12",
        )
        self.assertEqual(len(beta.variants), 1)
        self.assertEqual(
            [beta.platform, *(item.platform for item in beta.variants)],
            ["chiappa", "ferrari"],
        )
        beta_ferrari = beta.variants[0]
        self.assertEqual(beta_ferrari.release_version, beta.release_version)
        self.assertEqual(beta_ferrari.channel, beta.channel)
        self.assertEqual(beta_ferrari.platform, "ferrari")
        self.assertEqual(beta_ferrari.asset, beta.asset)
        self.assertEqual(beta_ferrari.size, beta.size)
        self.assertEqual(
            beta_ferrari.localized_qm_sha256,
            beta.localized_qm_sha256,
        )
        self.assertEqual(
            beta_ferrari.stock_french_sha256,
            "24393f00d9edb933933b436ffe5020990dd97d31d7788172907d75ff1d42d3a5",
        )
        latest = packages["20260702125656"]
        latest_candidates = (latest, *latest.variants)
        self.assertEqual(
            [(item.platform, item.release_version) for item in latest_candidates],
            [
                ("chiappa", "3.28.0.163"),
                ("ferrari", "3.28.0.163"),
                ("chiappa", "3.28.0.164"),
                ("ferrari", "3.28.0.164"),
            ],
        )
        latest_164 = {
            item.platform: item
            for item in latest_candidates
            if item.release_version == "3.28.0.164"
        }
        self.assertEqual(
            latest_164["chiappa"].stock_french_sha256,
            "53728fd166e2658363c38c3951c135f59ca1502f2d2e9c43ee6c4cff1ae9871a",
        )
        self.assertEqual(
            latest_164["ferrari"].stock_french_sha256,
            "ef07588e04ade2f19ce2e4545fc9d5e63f7a541b3410803b4727cf82f1b5f946",
        )
        for platform, item in latest_164.items():
            data = beta_164_paths[platform].read_bytes()
            self.assertEqual(item.asset, beta_164_paths[platform].name)
            self.assertEqual(item.size, len(data))
            self.assertEqual(
                item.localized_qm_sha256,
                hashlib.sha256(data).hexdigest(),
            )
        beta_166 = packages["20260806095513"]
        beta_166_data = beta_166_path.read_bytes()
        self.assertEqual(beta_166.release_version, "3.28.0.166")
        self.assertEqual(beta_166.channel, "beta")
        self.assertEqual(beta_166.platform, "ferrari")
        self.assertEqual(beta_166.asset, beta_166_path.name)
        self.assertEqual(beta_166.size, len(beta_166_data))
        self.assertEqual(beta_166.size, 196_626)
        self.assertEqual(
            beta_166.localized_qm_sha256,
            "49cf09fc23ef3fcacb956d426915e3f80b85a02fa7e597a8b5fc8013a2bdb931",
        )
        self.assertEqual(
            hashlib.sha256(beta_166_data).hexdigest(),
            beta_166.localized_qm_sha256,
        )
        self.assertEqual(
            beta_166.stock_french_sha256,
            "2b03e8bdf26566d06189604f4678b1929af60b8bef65b662fafc9f04eebed9cc",
        )
        self.assertEqual(
            beta_166.xochitl_sha256,
            "8726b4fce55a9154a5014956e5204401ce881d752c1ff3813adb622a68aac2f9",
        )
        invalid_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        invalid_manifest["firmwares"]["20260806095513"]["xochitl_sha256"] = "bad"
        with self.assertRaisesRegex(RuntimeError, "xochitl"):
            _rmkit_cn.parse_translation_manifest(
                json.dumps(invalid_manifest).encode("utf-8")
            )
        build_script = (ROOT / "build-portable.ps1").read_text(encoding="utf-8-sig")
        release_workflow = (ROOT / ".github/workflows/release.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn("assets\\fonts\\NotoSansCJKsc-Regular.otf", build_script)
        self.assertIn("assets\\fonts\\LICENSE", build_script)
        import _bundle_resources
        self.assertIn("tools\\build_app.py", build_script)
        self.assertIn("tools/build_app.py", release_workflow)
        for relative in ("assets/fonts", "translations/manifest.json", "native-chinese/manifest.json",
                         "pinyin-input/manifest.json", "reading-enhancements/manifest.json"):
            self.assertIn(relative, _bundle_resources.DATA_PATHS)
        self.assertNotIn("translations:translations", release_workflow)
        self.assertNotIn(".qm", release_workflow)
        self.assertNotIn(".qm", build_script)
        self.assertIn('"--onefile"', build_script)
        self.assertIn("rmtool-windows-x64-onefile.exe", build_script)

    def test_localization_workflow_is_validation_only(self):
        workflow = (ROOT / ".github/workflows/sync-localization-assets.yml"
        ).read_text(encoding="utf-8")

        self.assertIn("tools/publish_resources.py verify", workflow)
        self.assertIn("--resource localization", workflow)
        self.assertNotIn("TENCENT_CLOUD", workflow)
        self.assertNotIn("qcloud", workflow.casefold())
        self.assertNotIn("put_object", workflow)

    def test_cloud_manifest_refresh_is_cached_for_offline_use(self):
        manifest = (ROOT / "translations/manifest.json").read_bytes()
        with tempfile.TemporaryDirectory() as state_dir:
            with patch.object(
                _rmkit_cn, "_download_limited", return_value=manifest
            ) as download:
                online = _rmkit_cn.load_translation_catalog(state_dir)

            manifest_cache = (
                Path(state_dir) / "cache" / "localization" / "manifest.json"
            )
            self.assertEqual(manifest_cache.read_bytes(), manifest)
            self.assertFalse(manifest_cache.with_name("manifest.json.tmp").exists())
            download.assert_called_once_with(
                _rmkit_cn.TRANSLATION_MANIFEST_URLS[0],
                _rmkit_cn.MAX_MANIFEST_BYTES,
            )

            with patch.object(
                _rmkit_cn, "_download_limited", side_effect=OSError("offline")
            ) as download:
                offline = _rmkit_cn.load_translation_catalog(state_dir)

            self.assertEqual(online, offline)
            self.assertEqual(
                [call.args[0] for call in download.call_args_list],
                list(_rmkit_cn.TRANSLATION_MANIFEST_URLS),
            )

    def test_localization_remote_source_order_and_legacy_manifest_url(self):
        package = self.make_translation_package()
        self.assertEqual(
            _rmkit_cn.TRANSLATION_REMOTE_BASE_URLS,
            (
                _rmkit_cn.TRANSLATION_RELEASE_URL,
                _rmkit_cn.TRANSLATION_COS_URL,
            ),
        )
        self.assertEqual(
            _rmkit_cn.TRANSLATION_MANIFEST_URL,
            f"{_rmkit_cn.TRANSLATION_RELEASE_URL}/manifest.json",
        )
        self.assertEqual(
            _rmkit_cn.TRANSLATION_MANIFEST_URLS,
            (
                _rmkit_cn.TRANSLATION_MANIFEST_URL,
                f"{_rmkit_cn.TRANSLATION_COS_URL}/manifest.json",
            ),
        )
        self.assertEqual(
            package.download_urls,
            tuple(
                f"{base_url}/{package.asset}"
                for base_url in _rmkit_cn.TRANSLATION_REMOTE_BASE_URLS
            ),
        )
        self.assertEqual(package.download_url, package.download_urls[0])

    def test_cache_writes_use_unique_temporary_paths(self):
        with tempfile.TemporaryDirectory() as state_dir:
            destination = Path(state_dir) / "cache" / "manifest.json"
            with patch.object(
                _rmkit_cn.os,
                "replace",
                wraps=_rmkit_cn.os.replace,
            ) as replace_mock:
                _rmkit_cn._write_cache_file(destination, b"first")
                _rmkit_cn._write_cache_file(destination, b"second")

            temporary_paths = [
                Path(call.args[0]) for call in replace_mock.call_args_list
            ]
            self.assertEqual(len(temporary_paths), 2)
            self.assertNotEqual(temporary_paths[0], temporary_paths[1])
            self.assertEqual(destination.read_bytes(), b"second")
            self.assertFalse(
                list(destination.parent.glob(f".{destination.name}.*.tmp"))
            )

    def test_cache_replace_failure_preserves_existing_file(self):
        with tempfile.TemporaryDirectory() as state_dir:
            destination = Path(state_dir) / "cache" / "manifest.json"
            destination.parent.mkdir(parents=True)
            destination.write_bytes(b"existing")

            with patch.object(
                _rmkit_cn.os,
                "replace",
                side_effect=OSError("simulated replace failure"),
            ), self.assertRaisesRegex(OSError, "replace failure"):
                _rmkit_cn._write_cache_file(destination, b"replacement")

            self.assertEqual(destination.read_bytes(), b"existing")
            self.assertFalse(
                list(destination.parent.glob(f".{destination.name}.*.tmp"))
            )

    def test_invalid_remote_manifests_preserve_valid_cache(self):
        manifest = (ROOT / "translations/manifest.json").read_bytes()
        with tempfile.TemporaryDirectory() as state_dir:
            manifest_path = (
                Path(state_dir) / "cache" / "localization" / "manifest.json"
            )
            manifest_path.parent.mkdir(parents=True)
            manifest_path.write_bytes(manifest)

            with patch.object(
                _rmkit_cn,
                "_download_limited",
                return_value=b'{"schema": 999}',
            ) as download:
                packages = _rmkit_cn.load_translation_catalog(state_dir)

            self.assertEqual(
                packages,
                _rmkit_cn.parse_translation_manifest(manifest),
            )
            self.assertEqual(manifest_path.read_bytes(), manifest)
            self.assertEqual(
                [call.args[0] for call in download.call_args_list],
                list(_rmkit_cn.TRANSLATION_MANIFEST_URLS),
            )

    def test_invalid_cos_manifest_falls_back_to_github(self):
        manifest = (ROOT / "translations/manifest.json").read_bytes()

        def download(url, _max_bytes):
            if url == _rmkit_cn.TRANSLATION_MANIFEST_URLS[0]:
                return b'{"schema": 999}'
            return manifest

        with tempfile.TemporaryDirectory() as state_dir, patch.object(
            _rmkit_cn, "_download_limited", side_effect=download
        ) as download_mock:
            packages = _rmkit_cn.load_translation_catalog(state_dir)

        self.assertEqual(
            packages,
            _rmkit_cn.parse_translation_manifest(manifest),
        )
        self.assertEqual(
            [call.args[0] for call in download_mock.call_args_list],
            list(_rmkit_cn.TRANSLATION_MANIFEST_URLS),
        )

    def test_first_run_remote_failure_uses_bundled_manifest(self):
        manifest = (ROOT / "translations/manifest.json").read_bytes()
        with tempfile.TemporaryDirectory() as state_dir:
            bundled_path = (
                Path(state_dir)
                / "bundle"
                / "translations"
                / "manifest.json"
            )
            bundled_path.parent.mkdir(parents=True)
            bundled_path.write_bytes(manifest)

            with patch.object(
                _rmkit_cn,
                "BUNDLED_TRANSLATION_MANIFEST_PATH",
                bundled_path,
            ), patch.object(
                _rmkit_cn,
                "_download_limited",
                side_effect=OSError("offline"),
            ) as download:
                packages = _rmkit_cn.load_translation_catalog(state_dir)

            self.assertEqual(
                packages,
                _rmkit_cn.parse_translation_manifest(manifest),
            )
            self.assertEqual(
                [call.args[0] for call in download.call_args_list],
                list(_rmkit_cn.TRANSLATION_MANIFEST_URLS),
            )
            self.assertFalse(
                (
                    Path(state_dir)
                    / "cache"
                    / "localization"
                    / "manifest.json"
                ).exists()
            )

    def test_cloud_manifest_rejects_unsafe_release_metadata(self):
        valid_entry = {
            "asset": "reMarkable_zh_CN-20260612085811.qm",
            "release_version": "3.27.3.0",
            "channel": "stable",
            "size": 175_519,
            "sha256": "1" * 64,
            "stock_french_sha256": "2" * 64,
        }
        for field, value in (
            ("asset", "../other.qm"),
            ("channel", "nightly"),
            ("size", _rmkit_cn.MAX_TRANSLATION_BYTES + 1),
            ("sha256", "not-a-hash"),
        ):
            with self.subTest(field=field):
                entry = dict(valid_entry)
                entry[field] = value
                data = json.dumps(
                    {
                        "schema": _rmkit_cn.TRANSLATION_MANIFEST_SCHEMA,
                        "firmwares": {_rmkit_cn.SUPPORTED_FIRMWARE: entry},
                    }
                ).encode()
                with self.assertRaises(RuntimeError):
                    _rmkit_cn.parse_translation_manifest(data)

    def test_cloud_manifest_parses_hardware_variants(self):
        common = {
            "asset": "reMarkable_zh_CN-20260612085811.qm",
            "release_version": "3.27.3.0",
            "channel": "stable",
            "size": 175_519,
            "sha256": "1" * 64,
        }
        entry = {
            **common,
            "platform": "chiappa",
            "stock_french_sha256": "2" * 64,
            "variants": [
                {
                    **common,
                    "platform": "ferrari",
                    "stock_french_sha256": "3" * 64,
                }
            ],
        }
        package = _rmkit_cn.parse_translation_manifest(
            json.dumps(
                {
                    "schema": _rmkit_cn.TRANSLATION_MANIFEST_SCHEMA,
                    "firmwares": {_rmkit_cn.SUPPORTED_FIRMWARE: entry},
                }
            ).encode()
        )[_rmkit_cn.SUPPORTED_FIRMWARE]

        self.assertEqual(package.platform, "chiappa")
        self.assertEqual(package.stock_french_sha256, "2" * 64)
        self.assertEqual(len(package.variants), 1)
        self.assertEqual(package.variants[0].platform, "ferrari")
        self.assertEqual(package.variants[0].stock_french_sha256, "3" * 64)
        self.assertEqual(
            package.localized_qm_sha256,
            package.variants[0].localized_qm_sha256,
        )

    def test_cloud_manifest_rejects_malformed_or_duplicate_variants(self):
        common = {
            "asset": "reMarkable_zh_CN-20260612085811.qm",
            "release_version": "3.27.3.0",
            "channel": "stable",
            "size": 175_519,
            "sha256": "1" * 64,
        }
        primary = {
            **common,
            "platform": "chiappa",
            "stock_french_sha256": "2" * 64,
        }
        variant = {
            **common,
            "platform": "ferrari",
            "stock_french_sha256": "3" * 64,
        }
        cases = (
            ("non-list", {**primary, "variants": {}}),
            ("missing-primary-platform", {
                **common,
                "stock_french_sha256": "2" * 64,
                "variants": [variant],
            }),
            ("non-record", {**primary, "variants": ["ferrari"]}),
            ("missing-platform", {
                **primary,
                "variants": [{**common, "stock_french_sha256": "3" * 64}],
            }),
            ("unsafe-platform", {
                **primary,
                "variants": [{**variant, "platform": "../ferrari"}],
            }),
            ("duplicate-platform", {
                **primary,
                "variants": [{**variant, "platform": "CHIAPPA"}],
            }),
            ("duplicate-stock", {
                **primary,
                "variants": [
                    {**variant, "stock_french_sha256": "2" * 64}
                ],
            }),
        )
        for name, entry in cases:
            with self.subTest(name=name), self.assertRaises(RuntimeError):
                _rmkit_cn.parse_translation_manifest(
                    json.dumps(
                        {
                            "schema": _rmkit_cn.TRANSLATION_MANIFEST_SCHEMA,
                            "firmwares": {
                                _rmkit_cn.SUPPORTED_FIRMWARE: entry
                            },
                        }
                    ).encode()
                )

    def test_cloud_translation_download_is_verified_and_reused(self):
        package = self.make_translation_package()
        with tempfile.TemporaryDirectory() as state_dir, patch.object(
            _rmkit_cn, "_download_limited", return_value=self.LOCALIZED_QM
        ) as download:
            first = _rmkit_cn.download_translation_package(package, state_dir)
            second = _rmkit_cn.download_translation_package(package, state_dir)

            self.assertEqual(first, second)
            self.assertEqual(first.read_bytes(), self.LOCALIZED_QM)
            self.assertFalse(first.with_name(f"{first.name}.tmp").exists())
            download.assert_called_once_with(
                package.download_url, _rmkit_cn.MAX_TRANSLATION_BYTES
            )

    def test_invalid_cos_translation_falls_back_to_github(self):
        package = self.make_translation_package()

        def download(url, _max_bytes):
            if url == package.download_urls[0]:
                return b"truncated"
            return self.LOCALIZED_QM

        with tempfile.TemporaryDirectory() as state_dir, patch.object(
            _rmkit_cn, "_download_limited", side_effect=download
        ) as download_mock:
            destination = _rmkit_cn.download_translation_package(
                package, state_dir
            )

            self.assertEqual(destination.read_bytes(), self.LOCALIZED_QM)
            self.assertEqual(
                [call.args[0] for call in download_mock.call_args_list],
                list(package.download_urls),
            )

    def test_invalid_cloud_translation_never_replaces_cache(self):
        package = self.make_translation_package()
        with tempfile.TemporaryDirectory() as state_dir:
            destination = (
                Path(state_dir)
                / "cache"
                / "localization"
                / package.firmware
                / package.asset
            )
            destination.parent.mkdir(parents=True)
            destination.write_bytes(b"previous-invalid-cache")

            with patch.object(
                _rmkit_cn, "_download_limited", return_value=b"truncated"
            ), self.assertRaisesRegex(RuntimeError, "大小"):
                _rmkit_cn._validate_translation_data(b"truncated", package, "下载的")
            with patch.object(
                _rmkit_cn, "_download_limited", side_effect=OSError("unreachable")
            ), self.assertRaisesRegex(RuntimeError, "github.com") as ctx:
                _rmkit_cn.download_translation_package(package, state_dir)
            message = str(ctx.exception)
            self.assertIn("myqcloud.com", message)
            self.assertIn("加载本地汉化包", message)

            self.assertEqual(destination.read_bytes(), b"previous-invalid-cache")
            self.assertFalse(destination.with_name(f"{destination.name}.tmp").exists())

    def test_valid_local_translation_is_imported_into_verified_cache(self):
        package = self.make_translation_package()
        with tempfile.TemporaryDirectory() as state_dir:
            source = Path(state_dir) / "downloaded-package.qm"
            source.write_bytes(self.LOCALIZED_QM)

            destination = _rmkit_cn.import_translation_package(
                package, state_dir, source
            )

            self.assertEqual(destination.read_bytes(), self.LOCALIZED_QM)
            self.assertEqual(destination.name, package.asset)
            self.assertFalse(
                destination.with_name(f"{destination.name}.tmp").exists()
            )

    def test_invalid_local_translation_never_replaces_existing_cache(self):
        package = self.make_translation_package()
        for invalid_data, error in (
            (b"short", "大小"),
            (
                b"x" * len(self.LOCALIZED_QM),
                "校验失败",
            ),
        ):
            with self.subTest(error=error), tempfile.TemporaryDirectory() as state_dir:
                destination = (
                    Path(state_dir)
                    / "cache"
                    / "localization"
                    / package.firmware
                    / package.asset
                )
                destination.parent.mkdir(parents=True)
                destination.write_bytes(b"existing-cache")
                source = Path(state_dir) / "user-selected.qm"
                source.write_bytes(invalid_data)

                with self.assertRaisesRegex(RuntimeError, error):
                    _rmkit_cn.import_translation_package(
                        package, state_dir, source
                    )

                self.assertEqual(destination.read_bytes(), b"existing-cache")
                self.assertFalse(
                    destination.with_name(f"{destination.name}.tmp").exists()
                )

    def test_cloud_manifest_allows_same_platform_for_distinct_public_releases(self):
        common = {
            "channel": "beta",
            "platform": "chiappa",
        }
        entry = {
            **common,
            "asset": "old.qm",
            "release_version": "3.28.0.163",
            "size": 1,
            "sha256": "1" * 64,
            "stock_french_sha256": "2" * 64,
            "variants": [
                {
                    **common,
                    "asset": "new.qm",
                    "release_version": "3.28.0.164",
                    "size": 1,
                    "sha256": "3" * 64,
                    "stock_french_sha256": "4" * 64,
                }
            ],
        }
        packages = _rmkit_cn.parse_translation_manifest(
            json.dumps(
                {
                    "schema": _rmkit_cn.TRANSLATION_MANIFEST_SCHEMA,
                    "firmwares": {"20260702125656": entry},
                }
            ).encode()
        )
        package = packages["20260702125656"]
        self.assertEqual(package.platform, package.variants[0].platform)
        self.assertNotEqual(
            package.release_version, package.variants[0].release_version
        )

    def test_export_translation_package_reuses_verified_downloader(self):
        package = self.make_translation_package()
        with tempfile.TemporaryDirectory() as state_dir:
            cached = Path(state_dir) / "cached.qm"
            cached.write_bytes(self.LOCALIZED_QM)
            destination = Path(state_dir) / "Downloads" / "localization.qm"

            with patch.object(
                _rmkit_cn,
                "download_translation_package",
                return_value=cached,
            ) as download:
                result = _rmkit_cn.export_translation_package(
                    package, state_dir, destination
                )

            download.assert_called_once_with(package, state_dir)
            self.assertEqual(result, destination)
            self.assertEqual(destination.read_bytes(), self.LOCALIZED_QM)

    def test_cloud_download_failure_happens_before_device_mutation(self):
        package = self.make_translation_package()
        ssh = self.make_ssh()
        with patch.object(
            _rmkit_cn,
            "download_translation_package",
            side_effect=RuntimeError("offline"),
        ), self.assertRaisesRegex(RuntimeError, "offline"):
            _rmkit_cn.enable_cloud_localization(ssh, package, ".rmtool")

        self.assertEqual(ssh.events, [])
        self.assertEqual(ssh.close_count, 0)

    def test_cloud_status_matches_exact_firmware_package(self):
        package = self.make_translation_package()
        ssh = self.make_ssh()
        with patch.object(
            _rmkit_cn,
            "load_translation_catalog",
            return_value={package.firmware: package},
        ):
            status = _rmkit_cn.get_cloud_localization_status(ssh, ".rmtool")

        self.assertIs(status.package, package)
        self.assertEqual(status.available_packages, (package,))
        self.assertEqual(status.state, _rmkit_cn.LocalizationState.NOT_INSTALLED)

        unsupported = self.make_ssh(firmware="20260612085812")
        with patch.object(
            _rmkit_cn,
            "load_translation_catalog",
            return_value={package.firmware: package},
        ):
            status = _rmkit_cn.get_cloud_localization_status(
                unsupported, ".rmtool"
            )

        self.assertEqual(status.state, _rmkit_cn.LocalizationState.INCOMPATIBLE)
        self.assertIsNone(status.package)
        self.assertEqual(status.available_packages, ())
        self.assertEqual(unsupported.events, [("exec", "cat /etc/version")])

    def test_cloud_status_selects_hardware_variant_by_stock_hash(self):
        package, ferrari, ferrari_stock, tatsu, tatsu_stock = (
            self.make_variant_packages()
        )
        for carrier, expected in (
            (self.STOCK_QM, package),
            (ferrari_stock, ferrari),
            (tatsu_stock, tatsu),
        ):
            with self.subTest(platform=expected.platform):
                ssh = self.make_ssh()
                ssh.files[_rmkit_cn.QM_PATH] = carrier
                with patch.object(
                    _rmkit_cn,
                    "load_translation_catalog",
                    return_value={package.firmware: package},
                ):
                    status = _rmkit_cn.get_cloud_localization_status(
                        ssh, ".rmtool"
                    )

                self.assertIs(status.package, expected)
                self.assertEqual(
                    status.state, _rmkit_cn.LocalizationState.NOT_INSTALLED
                )
                self.assertEqual(status.available_packages, (expected,))

    def test_shared_localized_qm_uses_exact_stock_backup_for_variant(self):
        package, ferrari, ferrari_stock, tatsu, tatsu_stock = (
            self.make_variant_packages()
        )
        for backup, expected in (
            (self.STOCK_QM, package),
            (ferrari_stock, ferrari),
            (tatsu_stock, tatsu),
        ):
            with self.subTest(platform=expected.platform):
                ssh = self.make_ssh(
                    config=b"[General]\nlanguage=fr_FR\n"
                )
                ssh.files.update(self.managed_files())
                ssh.files[_rmkit_cn.BACKUP_QM_PATH] = backup
                with patch.object(
                    _rmkit_cn,
                    "load_translation_catalog",
                    return_value={package.firmware: package},
                ):
                    status = _rmkit_cn.get_cloud_localization_status(
                        ssh, ".rmtool"
                    )

                self.assertIs(status.package, expected)
                self.assertEqual(status.state, _rmkit_cn.LocalizationState.ENABLED)
                self.assertNotIn(
                    ("exec", "systemctl stop xochitl"), ssh.events
                )

    def test_shared_legacy_qm_uses_exact_stock_backup_for_rm1_rm2(self):
        legacy_qm = b"legacy-localized-qm"
        common = {
            "firmware": _rmkit_cn.SUPPORTED_FIRMWARE,
            "localized_qm_sha256": hashlib.sha256(legacy_qm).hexdigest(),
            "asset": "reMarkable_zh_CN-20260612085811-legacy.qm",
            "size": len(legacy_qm),
            "release_version": "3.27.3.0",
            "channel": "stable",
        }
        rm1_stock = b"rm1-stock-carrier-qm"
        rm2_stock = b"rm2-stock-carrier-qm"
        rm1 = _rmkit_cn.TranslationPackage(
            stock_french_sha256=hashlib.sha256(rm1_stock).hexdigest(),
            platform="rm1",
            **common,
        )
        rm2 = _rmkit_cn.TranslationPackage(
            stock_french_sha256=hashlib.sha256(rm2_stock).hexdigest(),
            platform="rm2",
            **common,
        )
        root, *_existing = self.make_variant_packages()
        root = _rmkit_cn.TranslationPackage(
            firmware=root.firmware,
            stock_french_sha256=root.stock_french_sha256,
            localized_qm_sha256=root.localized_qm_sha256,
            asset=root.asset,
            size=root.size,
            release_version=root.release_version,
            channel=root.channel,
            platform=root.platform,
            variants=(*root.variants, rm1, rm2),
        )

        for stock, expected in ((rm1_stock, rm1), (rm2_stock, rm2)):
            with self.subTest(platform=expected.platform, carrier="stock"):
                ssh = self.make_ssh()
                ssh.files[_rmkit_cn.QM_PATH] = stock
                with patch.object(
                    _rmkit_cn,
                    "load_translation_catalog",
                    return_value={root.firmware: root},
                ):
                    status = _rmkit_cn.get_cloud_localization_status(
                        ssh, ".rmtool"
                    )
                self.assertIs(status.package, expected)

            with self.subTest(platform=expected.platform, carrier="localized"):
                ssh = self.make_ssh(config=b"[General]\nlanguage=fr_FR\n")
                ssh.files.update(self.managed_files(carrier=legacy_qm))
                ssh.files[_rmkit_cn.BACKUP_QM_PATH] = stock
                with patch.object(
                    _rmkit_cn,
                    "load_translation_catalog",
                    return_value={root.firmware: root},
                ):
                    status = _rmkit_cn.get_cloud_localization_status(
                        ssh, ".rmtool"
                    )
                self.assertIs(status.package, expected)
                self.assertEqual(status.state, _rmkit_cn.LocalizationState.ENABLED)

    def test_shared_localized_qm_requires_complete_backup(self):
        package, *_variants = self.make_variant_packages()
        ssh = self.make_ssh(config=b"[General]\nlanguage=fr_FR\n")
        ssh.files[_rmkit_cn.QM_PATH] = self.LOCALIZED_QM
        before = dict(ssh.files)

        with patch.object(
            _rmkit_cn,
            "load_translation_catalog",
            return_value={package.firmware: package},
        ), self.assertRaisesRegex(RuntimeError, "缺少完整备份"):
            _rmkit_cn.get_cloud_localization_status(ssh, ".rmtool")

        self.assertEqual(ssh.files, before)
        self.assertTrue(ssh.xochitl_active)
        self.assertNotIn(("exec", "systemctl stop xochitl"), ssh.events)
        self.assertFalse(any(kind == "transfer" for kind, _value in ssh.events))

    def test_variant_selection_rejects_unknown_carrier_and_stale_backup_read_only(self):
        package, *_variants = self.make_variant_packages()
        unknown = self.make_ssh()
        unknown.files[_rmkit_cn.QM_PATH] = b"unknown-carrier"
        stale = self.make_ssh(config=b"[General]\nlanguage=fr_FR\n")
        stale.files.update(self.managed_files())
        stale.files[_rmkit_cn.BACKUP_QM_PATH] = b"stale-stock-backup"

        for name, ssh in (("unknown", unknown), ("stale", stale)):
            with self.subTest(name=name):
                before = dict(ssh.files)
                with patch.object(
                    _rmkit_cn,
                    "load_translation_catalog",
                    return_value={package.firmware: package},
                ), self.assertRaises(RuntimeError):
                    _rmkit_cn.get_cloud_localization_status(ssh, ".rmtool")

                self.assertEqual(ssh.files, before)
                self.assertTrue(ssh.xochitl_active)
                self.assertNotIn(
                    ("exec", "systemctl stop xochitl"), ssh.events
                )
                self.assertFalse(
                    any(kind == "transfer" for kind, _value in ssh.events)
                )

    def test_unknown_carrier_and_wrong_local_qm_are_rejected_before_stop(self):
        for carrier, local_qm, message in (
            (b"unknown-carrier", self.LOCALIZED_QM, "均不匹配"),
            (self.STOCK_QM, b"wrong-localized-qm", "校验失败"),
        ):
            with self.subTest(message=message):
                ssh = self.make_ssh()
                ssh.files[_rmkit_cn.QM_PATH] = carrier
                before = dict(ssh.files)

                with self.assertRaisesRegex(RuntimeError, message):
                    _rmkit_cn.enable_localization(ssh, self.make_qm(local_qm))

                self.assertEqual(ssh.files, before)
                self.assertTrue(ssh.xochitl_active)
                self.assertFalse(any(kind == "transfer" for kind, _value in ssh.events))
                self.assertNotIn(
                    ("exec", "systemctl stop xochitl"),
                    ssh.events,
                )

    def test_restore_rejects_unknown_carrier_and_corrupt_backup_before_stop(self):
        for current_qm, backup_qm, missing_config, message in (
            (b"unknown-carrier", self.STOCK_QM, False, "均不匹配"),
            (self.LOCALIZED_QM, b"corrupt-backup", False, "均不匹配"),
            (self.LOCALIZED_QM, self.STOCK_QM, True, "备份不完整"),
        ):
            with self.subTest(message=message):
                ssh = self.make_ssh()
                ssh.files.update(self.managed_files(current_qm))
                ssh.files[_rmkit_cn.BACKUP_QM_PATH] = backup_qm
                if missing_config:
                    del ssh.files[_rmkit_cn.BACKUP_CONFIG_PATH]
                before = dict(ssh.files)

                with self.assertRaisesRegex(RuntimeError, message):
                    _rmkit_cn.restore_localization(ssh)

                self.assertEqual(ssh.files, before)
                self.assertTrue(ssh.xochitl_active)
                self.assertNotIn(
                    ("exec", "systemctl stop xochitl"),
                    ssh.events,
                )

    def test_active_xochitl_after_stop_blocks_all_writes(self):
        ssh = self.make_ssh()
        ssh.stop_state = "active"
        before = dict(ssh.files)

        with self.assertRaisesRegex(RuntimeError, "xochitl"):
            _rmkit_cn.enable_localization(ssh, self.make_qm())

        self.assertEqual(ssh.files, before)
        self.assertFalse(any(kind == "transfer" for kind, _value in ssh.events))


if __name__ == "__main__":
    unittest.main()
