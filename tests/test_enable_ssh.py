#!/usr/bin/env python3
"""Tests against a pretend switch. No COM port is ever opened.

Run with:  python test_enable_ssh.py
That runs every test, several at a time. Add a name to run only part of them, for example
python test_enable_ssh.py RunningTwice
"""
from __future__ import annotations

import contextlib
import io
import os
import re
import sys
import tempfile
import time
import unittest
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.dont_write_bytecode = True
sys.path[:0] = [str(HERE), str(HERE.parent / "scripts")]

import enable_ssh  # noqa: E402
from fake_switch import FakeSwitch  # noqa: E402

ENABLE_PW, SSH_PW = "En4ble-Secret!x", "Ssh-S3cret$y"
INPUTS = ["--port", "COM99", "--hostname", "SW1", "--domain", "lab.local", "--username", "admin"]
CONFIG_WORDS = ("configure", "hostname", "enable secret", "username", "crypto key generate", "copy")


class Result:
    def __init__(self, code, text, switch, questions, folder):
        self.code, self.text, self.switch = code, text, switch
        self.questions, self.folder = questions, folder

    @property
    def changed(self):
        return [c for c in self.switch.received if c.startswith(CONFIG_WORDS)]


class SwitchTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.password_file = self.folder / "passwords.env"
        self.write_passwords()
        for name in (enable_ssh.ENABLE_VAR, enable_ssh.SSH_VAR, enable_ssh.CONSOLE_VAR):
            os.environ.pop(name, None)
        enable_ssh._secrets.clear()

    def write_passwords(self, enable=ENABLE_PW, ssh=SSH_PW, console="", encoding="utf-8"):
        self.password_file.write_text(
            f"# a comment\n{enable_ssh.ENABLE_VAR}={enable}\n{enable_ssh.SSH_VAR}={ssh}\n"
            f"{enable_ssh.CONSOLE_VAR}={console}\n", encoding=encoding)

    def run_script(self, switch, answers=None, extra=(), inputs=INPUTS):
        """answers maps part of a question to the reply. Anything else gets 'yes'."""
        questions, opened = [], []

        def ask(question):
            if question.startswith(("Switch IP address", "Subnet mask")):
                return ""  # press Enter to accept the default
            questions.append(question)
            for part, reply in (answers or {}).items():
                if part in question:
                    return reply
            return "yes"

        def open_port(name):
            opened.append(name)
            return switch

        screen = io.StringIO()
        with contextlib.redirect_stdout(screen):
            code = enable_ssh.main([*inputs, "--password-file", str(self.password_file),
                                    "--backup-dir", str(self.folder / "backups"), *extra],
                                   open_port=open_port, ask=ask, clock=switch.clock)
        result = Result(code, screen.getvalue(), switch, questions, self.folder)
        result.opened = opened
        # These must hold in every single test.
        self.assertNotIn("STOPPED by a bug", result.text)
        for secret in (ENABLE_PW, SSH_PW):
            self.assertNotIn(secret, result.text + "".join(questions))
        for command in switch.received:
            self.assertNotRegex(command, r"(?i)^(do )?(write|erase|delete|format|reload)")
            self.assertNotEqual(command, "CONFIRMED SOMETHING ODD")
        return result

    def assert_configured(self, result, ip="192.168.10.1"):
        switch = result.switch
        self.assertEqual(result.code, 0, result.text)
        self.assertEqual(switch.hostname, "SW1")
        self.assertEqual(switch.domain, "lab.local")
        self.assertEqual(switch.enable_secret, ENABLE_PW)
        self.assertEqual(switch.users["admin"], SSH_PW)
        self.assertEqual(switch.vty, {"login": "login local", "transport": "transport input ssh"})
        self.assertEqual((switch.vlan["ip"], switch.vlan["up"]), (ip, True))
        self.assertIsNotNone(switch.saved)
        self.assertIn("DONE", result.text)
        for option in ("KexAlgorithms=+diffie-hellman-group14-sha1", "HostKeyAlgorithms=+ssh-rsa",
                       "Ciphers=+aes256-cbc", "MACs=+hmac-sha1"):
            self.assertIn(f'"-o{option}"', result.text)

    def assert_untouched(self, result):
        self.assertNotEqual(result.code, 0, result.text)
        self.assertEqual(result.changed, [])
        self.assertIsNone(result.switch.saved)


class StartingStates(SwitchTest):
    def test_every_starting_point(self):
        for start in ("dialog", "autoinstall", "press_return", "user", "priv", "config",
                      "config-if", "config-line", "more", "setup", "surprise"):
            with self.subTest(start):
                self.assert_configured(self.run_script(FakeSwitch(start)))

    def test_idle_console_needs_several_enters(self):
        for start in ("press_return", "user"):
            with self.subTest(start):
                switch = FakeSwitch(start, sleepy=4)
                self.assertEqual(self.run_script(switch, extra=["--check"]).code, 0)
                self.assertLess(switch.now, 25)

    def test_half_typed_command_is_not_run(self):
        switch = FakeSwitch("priv")
        switch.line = "reload"
        self.assert_configured(self.run_script(switch))

    def test_exact_commands_in_order(self):
        result = self.run_script(FakeSwitch("dialog"))
        begin = result.switch.received.index("configure terminal")
        self.assertEqual(result.switch.received[begin:], [
            "configure terminal", "hostname SW1", f"enable secret {ENABLE_PW}",
            "ip domain-name lab.local", "crypto key generate rsa modulus 2048", "ip ssh version 2",
            f"username admin privilege 15 secret {SSH_PW}", "line vty 0 15", "login local",
            "transport input ssh", "interface vlan 1", "ip address 192.168.10.1 255.255.255.0",
            "no shutdown", "end", "show ip ssh", "show ip interface brief",
            "show running-config | section line vty", "copy running-config startup-config"])

    def test_slow_start(self):
        result = self.run_script(FakeSwitch("dialog", boot_seconds=400))
        self.assert_configured(result)
        self.assertIn("Still waiting", result.text)

    def test_never_finishes_starting(self):
        result = self.run_script(FakeSwitch("dialog", boot_seconds=5000))
        self.assert_untouched(result)
        self.assertIn("still isn't ready after 15 minutes", result.text)

    def test_newer_software_that_demands_a_secret_first(self):
        self.assert_configured(self.run_script(FakeSwitch("dialog", setup_secret=True,
                                                          enable_secret=ENABLE_PW)))

    def test_username_login(self):
        self.assert_configured(self.run_script(FakeSwitch("username", users={"admin": SSH_PW})))

    def test_wrong_username_login_tries_once(self):
        result = self.run_script(FakeSwitch("username", users={"admin": "other"}))
        self.assert_untouched(result)
        self.assertEqual(result.text.count("asks for a login"), 1)

    def test_console_password(self):
        self.write_passwords(console="cable-pw")
        self.assert_configured(self.run_script(FakeSwitch("console_password", console_password="cable-pw")))

    def test_console_password_missing(self):
        result = self.run_script(FakeSwitch("console_password", console_password="cable-pw"))
        self.assert_untouched(result)
        self.assertIn(enable_ssh.CONSOLE_VAR, result.text)

    def test_left_at_enable_password_question(self):
        self.assert_configured(self.run_script(FakeSwitch("enable_password", enable_secret=ENABLE_PW)))

    def test_enable_password(self):
        self.assert_configured(self.run_script(FakeSwitch("user", enable_secret=ENABLE_PW)))

    def test_wrong_enable_password(self):
        result = self.run_script(FakeSwitch("user", enable_secret="something-else"))
        self.assert_untouched(result)
        self.assertIn("already has an enable password", result.text)

    def test_recovery_prompt(self):
        result = self.run_script(FakeSwitch("bootloader"))
        self.assert_untouched(result)
        self.assertIn("recovery prompt", result.text)

    def test_no_answer_at_all(self):
        result = self.run_script(FakeSwitch("dead"))
        self.assert_untouched(result)
        self.assertIn("sent nothing at all", result.text)

    def test_wrong_speed(self):
        result = self.run_script(FakeSwitch("garbage"))
        self.assert_untouched(result)
        self.assertIn("unreadable characters", result.text)


class Interruptions(SwitchTest):
    def log_messages_everywhere(self, sync, seeds):
        for seed in seeds:
            with self.subTest(sync=sync, seed=seed):
                switch = FakeSwitch("dialog", noise=0.08, sync=sync, seed=seed, boot_seconds=30)
                result = self.run_script(switch)
                self.assert_configured(result)
                backup = sorted((self.folder / "backups").iterdir())[-1].read_text()
                self.assertNotRegex(backup, r"%[A-Z]+-\d-")

    # 300 different runs, in four parts so they can run side by side.
    def test_log_messages_1(self):
        self.log_messages_everywhere(False, range(75))

    def test_log_messages_2(self):
        self.log_messages_everywhere(False, range(75, 150))

    def test_log_messages_logging_synchronous_1(self):
        self.log_messages_everywhere(True, range(75))

    def test_log_messages_logging_synchronous_2(self):
        self.log_messages_everywhere(True, range(75, 150))

    def test_long_restart_message_after_prompt(self):
        self.assert_configured(self.run_script(FakeSwitch("press_return", restart_log=True)))

    def test_lost_letter_is_typed_again(self):
        result = self.run_script(FakeSwitch("priv", drop_letters=2))
        self.assert_configured(result)

    def test_bad_cable_never_presses_enter(self):
        result = self.run_script(FakeSwitch("priv", drop_letters=10_000))
        self.assert_untouched(result)
        self.assertEqual([c for c in result.switch.received if c], [])

    def test_long_names_and_passwords(self):
        long_pw = "Abcdefghij-1234567890!xyz"
        self.write_passwords(ssh=long_pw)
        inputs = ["--port", "COM99", "--hostname", "Building7-Floor3-Access-Switch12",
                  "--domain", "lab.local", "--username", "network.administrator"]
        result = self.run_script(FakeSwitch("user"), inputs=inputs)
        self.assertEqual(result.code, 0, result.text)
        self.assertEqual(result.switch.users["network.administrator"], long_pw)
        self.assertNotIn(long_pw, result.text)
        self.assertNotIn(long_pw[-12:], result.text)


class Stopping(SwitchTest):
    def test_no_k9(self):
        result = self.run_script(FakeSwitch("user", image="c2960x-universal-mz.152-7.E4",
                                            software="C2960X-UNIVERSAL-M"))
        self.assert_untouched(result)
        self.assertIn("no 'k9'", result.text)
        self.assertEqual(result.switch.received[-1], "show version")

    def test_errors_stop_at_the_right_command(self):
        cases = {
            "ip domain-name": "                ^\r\n% Invalid input detected at '^' marker.\r\n",
            "ip ssh version": "% Incomplete command.\r\n",
            "crypto key generate": "% Please define a domain-name first.\r\n",
            "username": "ERROR: Can not have both a user password and a user secret.\r\n",
            "enable secret": "% Invalid Password length - must contain 1 to 25 characters.\r\n",
            "ip address": "% 192.168.10.0 overlaps with Vlan10\r\n",
        }
        for command, reply in cases.items():
            with self.subTest(command):
                result = self.run_script(FakeSwitch("user", replies={command: reply}))
                self.assertEqual(result.code, 1)
                self.assertRegex(result.text, rf"rejected this command:\n  {command}")
                self.assertIn(reply.strip().splitlines()[-1].strip(), result.text)
                self.assertIn("Nothing was saved", result.text)
                self.assertIsNone(result.switch.saved)
                self.assertTrue(result.switch.received[-1].startswith((command, "end")))
                self.assertEqual(result.switch.mode, "priv")

    def test_unexpected_question(self):
        result = self.run_script(FakeSwitch("user", replies={
            "ip ssh version": "Really do this? [confirm]"}))
        self.assertEqual(result.code, 1)
        self.assertIsNone(result.switch.saved)

    def test_harmless_notices(self):
        for line in ("% Generating 2048 bit RSA keys, keys will be non-exportable...",
                     "% You already have RSA keys defined named SW1.lab.local.",
                     "% They will be replaced.", "% The key modulus size is 2048 bits",
                     "%Warning: this is only advice"):
            self.assertEqual(enable_ssh.find_errors(line, strict=True), [], line)
        log = "*Mar  1 00:12:01.123: %SYS-5-CONFIG_I: Configured from console by console"
        self.assertEqual(enable_ssh.find_errors(enable_ssh.clean(log), strict=True), [])

    def test_saying_no(self):
        for reply in ("no", "", "y", "maybe"):
            with self.subTest(reply):
                result = self.run_script(FakeSwitch("user"), {"Type yes to apply": reply})
                self.assert_untouched(result)
                self.assertEqual(result.code, 3)

    def test_failed_check_is_not_saved(self):
        for ignored, message in (("ip ssh version 2", "SSH version 2 isn't enabled"),
                                 ("no shutdown", "still switched off"),
                                 ("login local", "remote login lines"),
                                 ("transport input", "remote login lines"),
                                 ("ip address", "instead of")):
            with self.subTest(ignored):
                result = self.run_script(FakeSwitch("user", ignore=(ignored,)))
                self.assertEqual(result.code, 1)
                self.assertIn(message, result.text)
                self.assertIsNone(result.switch.saved)
                self.assertNotIn(enable_ssh.SAVE_COMMAND, result.switch.received)

    def test_save_problem_is_reported(self):
        result = self.run_script(FakeSwitch("user", broken_save=True))
        self.assertEqual(result.code, 1)
        self.assertIn("couldn't confirm the save", result.text)
        self.assertNotIn("DONE", result.text)

    def test_settings_that_would_fail_halfway(self):
        for extra in ("aaa new-model", "username admin password 0 old"):
            with self.subTest(extra):
                self.assert_untouched(self.run_script(FakeSwitch("user", extra_config=extra)))

    def test_other_model_asks_first(self):
        result = self.run_script(FakeSwitch("user", model="WS-C3750G-24T"),
                                 {"doesn't look like": "no"})
        self.assert_untouched(result)

    def test_overwrite_question_when_saving(self):
        self.assert_configured(self.run_script(FakeSwitch("user", overwrite_question=True)))
        result = self.run_script(FakeSwitch("user", overwrite_question=True), {"Overwrite": "no"})
        self.assertEqual((result.code, result.switch.saved), (1, None))

    def test_cable_pulled_out_midway(self):
        switch = FakeSwitch("user")
        original = switch.write

        def write(data):
            if switch.mode == "config-line":
                raise OSError("device disconnected")
            return original(data)

        switch.write = write
        result = self.run_script(switch)
        self.assertEqual(result.code, 1)
        self.assertIn("Nothing was saved", result.text)
        self.assertTrue(switch.closed)


class RunningTwice(SwitchTest):
    def configured_switch(self, **changes):
        options = dict(hostname="SW1", domain="lab.local", enable_secret=ENABLE_PW,
                       users={"admin": SSH_PW}, keys=("TP-self-signed-1234", "SW1.lab.local"),
                       vlan_ip="192.168.10.1", vlan_mask="255.255.255.0")
        return FakeSwitch("user", **{**options, **changes})

    def test_keep_the_keys(self):
        result = self.run_script(self.configured_switch(), {"Replace the existing RSA keys": "no"})
        self.assert_configured(result)
        self.assertEqual(result.switch.key_makes, 0)
        self.assertFalse(any("Replace it with" in q for q in result.questions))

    def test_replace_the_keys(self):
        for old_style in (False, True):
            with self.subTest(old_style):
                result = self.run_script(self.configured_switch(old_key_question=old_style))
                self.assert_configured(result)
                self.assertEqual(result.switch.key_makes, 1)

    def test_other_address(self):
        for reply, ip in (("no", "10.0.0.5"), ("yes", "192.168.10.1")):
            with self.subTest(reply):
                switch = self.configured_switch(vlan_ip="10.0.0.5")
                result = self.run_script(switch, {"Replace it with": reply})
                self.assert_configured(result, ip)
                self.assertIn(f"admin@{ip}", result.text)

    def test_own_web_key_does_not_ask(self):
        result = self.run_script(FakeSwitch("user"))
        self.assertFalse(any("RSA" in q for q in result.questions))

    def test_really_twice(self):
        switch = FakeSwitch("dialog")
        self.assert_configured(self.run_script(switch))
        self.assert_configured(self.run_script(switch))


class ReadOnlyCheck(SwitchTest):
    READS = {"enable", *enable_ssh.READ_COMMANDS}

    def test_blank_switch_without_passwords(self):
        self.write_passwords(enable="", ssh="")
        for start in ("dialog", "press_return", "user", "priv"):
            with self.subTest(start):
                result = self.run_script(FakeSwitch(start), extra=["--check"])
                self.assertEqual(result.code, 0, result.text)
                self.assertIn("CHECK PASSED", result.text)
                self.assertLessEqual(set(result.switch.received), self.READS)
                self.assertEqual(result.questions, [])

    def test_passwords_are_used_when_present(self):
        result = self.run_script(FakeSwitch("user", enable_secret=ENABLE_PW), extra=["--check"])
        self.assertEqual(result.code, 0, result.text)

    def test_stops_clearly_when_a_password_is_needed(self):
        self.write_passwords(enable="", ssh="")
        for switch in (FakeSwitch("user", enable_secret="x"), FakeSwitch("username", users={"a": "b"}),
                       FakeSwitch("dialog", setup_secret=True)):
            result = self.run_script(switch, extra=["--check"])
            self.assertEqual(result.code, 1, result.text)
            self.assertLessEqual(set(switch.received), self.READS)


class DryRunAndInputs(SwitchTest):
    def test_dry_run_opens_nothing(self):
        result = self.run_script(FakeSwitch("user"), extra=["--dry-run"])
        self.assertEqual(result.code, 0)
        self.assertEqual((result.opened, result.switch.received, result.questions), ([], [], []))
        for text in ("enable secret ********", "username admin privilege 15 secret ********",
                     "crypto key generate rsa modulus 2048", "ip address 192.168.10.1 255.255.255.0",
                     "copy running-config startup-config"):
            self.assertIn(text, result.text)

    def test_dry_run_without_passwords(self):
        self.password_file.unlink()
        self.assertEqual(self.run_script(FakeSwitch("user"), extra=["--dry-run"]).code, 0)

    def test_bad_passwords_never_reach_the_port_or_screen(self):
        for bad in ("", "has space", "what?ever", '"quoted-pw"', "x" * 26, "caf\u00e9-pass"):
            with self.subTest(bad):
                self.write_passwords(ssh=bad)
                result = self.run_script(FakeSwitch("user"))
                self.assertEqual((result.code, result.opened), (1, []))
                self.assertIn(enable_ssh.SSH_VAR, result.text)
                if bad:
                    self.assertNotIn(bad, result.text)

    def test_password_that_is_also_a_name(self):
        for enable, ssh, variable in (("SW1", SSH_PW, enable_ssh.ENABLE_VAR),
                                      (ENABLE_PW, "Admin", enable_ssh.SSH_VAR),
                                      (ENABLE_PW, "lab", enable_ssh.SSH_VAR)):
            with self.subTest(variable):
                self.write_passwords(enable, ssh)
                result = self.run_script(FakeSwitch("user"), {"Use it anyway": "no"})
                self.assertEqual((result.code, result.opened), (3, []))
                self.assertIn(f"the password in {variable} is the same as", result.text)
                dry = self.run_script(FakeSwitch("user"), extra=["--dry-run"])
                self.assertIn("Easy to guess", dry.text)
                self.assertIn("hostname SW1", dry.text)

    def test_accepting_a_password_that_is_also_a_name(self):
        self.write_passwords("SW1", "admin")
        result = self.run_script(FakeSwitch("user"))
        self.assertEqual(result.code, 0, result.text)
        self.assertEqual((result.switch.enable_secret, result.switch.users), ("SW1", {"admin": "admin"}))
        for text in ("hostname SW1", "enable secret ********", "username admin privilege 15 secret ********"):
            self.assertIn(text, result.text)
        self.assertNotIn("secret SW1", result.text)
        self.assertNotIn("secret admin", result.text)

    def test_file_formats(self):
        for encoding in ("utf-8", "utf-8-sig", "utf-16"):
            with self.subTest(encoding):
                self.write_passwords(encoding=encoding)
                self.assert_configured(self.run_script(FakeSwitch("user")))

    def test_environment_wins(self):
        self.write_passwords(enable="wrong-one-1", ssh="wrong-one-2")
        os.environ[enable_ssh.ENABLE_VAR], os.environ[enable_ssh.SSH_VAR] = ENABLE_PW, SSH_PW
        self.addCleanup(os.environ.pop, enable_ssh.ENABLE_VAR)
        self.addCleanup(os.environ.pop, enable_ssh.SSH_VAR)
        self.assert_configured(self.run_script(FakeSwitch("user")))

    def test_bad_inputs(self):
        for option, value in (("--hostname", "my switch"), ("--hostname", "1st"), ("--domain", "a..b"),
                              ("--username", "bob ?"), ("--ip", "192.168.10.0"), ("--ip", "300.1.1.1"),
                              ("--ip", "192.168.10.255"), ("--mask", "0.0.0.255"),
                              ("--mask", "255.0.255.0")):
            with self.subTest(f"{option} {value}"):
                result = self.run_script(FakeSwitch("user"), extra=[option, value])
                self.assertEqual((result.code, result.opened), (1, []))

    def test_laptop_address(self):
        self.assertEqual(enable_ssh.laptop_address("192.168.10.1", "255.255.255.0"), "192.168.10.2")
        self.assertEqual(enable_ssh.laptop_address("10.0.0.9", "255.255.255.0"), "10.0.0.1")

    def test_password_file_is_never_overwritten(self):
        before = self.password_file.read_bytes()
        self.run_script(FakeSwitch("user"), extra=["--make-password-file"])
        self.assertEqual(self.password_file.read_bytes(), before)

    def test_backup_is_complete(self):
        self.run_script(FakeSwitch("user", hostname="OldName"))
        backup, = (self.folder / "backups").iterdir()
        self.assertRegex(backup.name, r"^OldName-\d{8}-\d{6}\.cfg$")
        text = backup.read_text()
        self.assertTrue(text.startswith("version 15.2") and text.endswith("\nend\n"))
        self.assertIn("hostname OldName", text)

    def test_forbidden_commands_are_refused(self):
        console = enable_ssh.Console(FakeSwitch("priv"))
        for text in ("reload", "erase startup-config", "write erase", "wr e", "do reload",
                     "delete flash:x", "format flash:"):
            with self.subTest(text), self.assertRaises(enable_ssh.Stop):
                console._type(text)
        for cmd in enable_ssh.READ_COMMANDS + enable_ssh.VERIFY_COMMANDS + [enable_ssh.SAVE_COMMAND]:
            self.assertIsNone(re.match(enable_ssh.FORBIDDEN_RE, cmd))


def run_one(name):
    suite = unittest.defaultTestLoader.loadTestsFromName(name, sys.modules[__name__])
    result = unittest.TextTestRunner(stream=io.StringIO()).run(suite)
    return result.testsRun, [f"FAILED: {test}\n{text}" for test, text in result.failures + result.errors]


def run_all() -> int:
    start = time.monotonic()
    loader = unittest.defaultTestLoader
    names = [f"{case.__name__}.{test}" for case in SwitchTest.__subclasses__()
             for test in loader.getTestCaseNames(case)]
    names.sort(key=lambda name: "log_messages" not in name)  # the slow ones first
    with ProcessPoolExecutor(max_workers=min(4, os.cpu_count() or 1)) as pool:
        results = list(pool.map(run_one, names))
    problems = [text for _, texts in results for text in texts]
    print("\n".join(problems + [f"Ran {sum(count for count, _ in results)} tests in "
                                f"{time.monotonic() - start:.0f}s", "FAILED" if problems else "OK"]))
    return 1 if problems else 0


if __name__ == "__main__":
    if len(sys.argv) > 1:
        unittest.main()
    sys.exit(run_all())
