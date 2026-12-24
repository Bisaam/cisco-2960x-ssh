#!/usr/bin/env python3
"""A pretend Catalyst 2960X, for testing and practising without real hardware.

The tests use FakeSwitch directly, with a pretend clock, so that "wait six
minutes for the switch to start" takes no time at all.

To practise by hand, run this file, then run enable_ssh.py in a second window
with --port socket://127.0.0.1:2960
"""
from __future__ import annotations

import argparse
import random
import re
import socket
import time

LOGS = [
    "*Mar  1 00:12:01.123: %LINK-3-UPDOWN: Interface Vlan1, changed state to up",
    "*Mar  1 00:12:02.123: %LINEPROTO-5-UPDOWN: Line protocol on Interface GigabitEthernet1/0/1, "
    "changed state to down",
    "000045: Dec 25 2026 10:11:12.001 UTC: %SYS-5-CONFIG_I: Configured from console by console",
    "00:03:11: %SSH-5-ENABLED: SSH 2.0 has been enabled",
    "*Mar  1 00:00:50.900: %STACKMGR-4-SWITCH_ADDED: Switch 1 has been ADDED to the stack",
]
RESTART_LOG = ("*Mar  1 00:01:30.123: %SYS-5-RESTART: System restarted --\r\n"
               "Cisco IOS Software, C2960X Software (C2960X-UNIVERSALK9-M), Version 15.2(7)E4\r\n"
               "Compiled Tue 09-Mar-21 21:01 by prod_rel_team\r\n")
INVALID = "                ^\r\n% Invalid input detected at '^' marker.\r\n\r\n"


class FakeSwitch:
    """Behaves like a pyserial port with a switch on the other end."""

    def __init__(self, start="user", *, hostname="Switch", domain="", enable_secret="",
                 users=None, console_password="", image="c2960x-universalk9-mz.152-7.E4",
                 software="C2960X-UNIVERSALK9-M", model="WS-C2960X-48TS-L", keys=("TP-self-signed-1234",),
                 vlan_ip="", vlan_mask="", extra_config="", boot_seconds=0.0, setup_secret=False,
                 noise=0.0, sync=False, seed=1, replies=None, drop_letters=0, broken_save=False,
                 ignore=(), old_key_question=False, restart_log=False, overwrite_question=False,
                 sleepy=0, clock=None):
        self.hostname, self.domain, self.enable_secret = hostname, domain, enable_secret
        self.users, self.console_password = dict(users or {}), console_password
        self.image, self.software, self.model = image, software, model
        self.keys = list(keys)
        self.key_makes = 0
        self.vlan = {"ip": vlan_ip, "mask": vlan_mask, "up": bool(vlan_ip)}
        self.vty = {"login": "login", "transport": ""}
        self.ssh_version = "1.99"
        self.extra_config = extra_config
        self.setup_secret, self.noise, self.sync = setup_secret, noise, sync
        self.random = random.Random(seed)
        self.replies = replies or {}            # command -> text the switch answers instead
        self.drop_letters = drop_letters        # lose this many typed letters
        self.broken_save, self.ignore = broken_save, ignore
        self.old_key_question, self.restart_log = old_key_question, restart_log
        self.overwrite_question = overwrite_question
        self.sleepy = sleepy                    # ignore this many Enters before waking up
        self.saved = None                       # copy of the settings, once saved
        self.received: list[str] = []           # every command that was entered
        self.real_clock = clock
        self.now = 0.0
        self.queue: list[tuple[float, bytes]] = []
        self.line, self.mode, self.pending, self.tries = "", start, "", 0
        self.paging = True
        self.closed = False
        if boot_seconds:
            self.mode, self.after_boot = "boot", start
            self.boot_done = boot_seconds
            self._at(0.5, 'Loading "flash:/' + image + '.bin"...')
            for second in range(1, int(boot_seconds), 7):
                self._at(second, "@@@@@@@@@@@@@@@@@@@@")
            self._at(boot_seconds, "\r\n\r\n")

    # -- the parts of pyserial that the script uses

    @property
    def in_waiting(self):
        return sum(len(data) for when, data in self.queue if when <= self.clock())

    def clock(self):
        return self.real_clock() if self.real_clock else self.now

    def flush(self):
        pass

    def close(self):
        self.closed = True

    def read(self, size=1):
        """Give back a small random piece, the way a slow cable does."""
        self._finish_boot()
        if not self.in_waiting:
            coming = min((when for when, _ in self.queue), default=self.now + 99)
            self.now = min(max(coming, self.now + 0.001), self.now + 0.1)
            self._finish_boot()
            if not self.in_waiting:
                return b""
        self.now += 0.01
        when, data = self.queue[0]
        cut = self.random.randint(1, 60)
        self.queue[0] = (when, data[cut:])
        if not data[cut:]:
            self.queue.pop(0)
        return data[:cut]

    def write(self, data):
        self._finish_boot()
        for letter in data.decode("ascii"):
            self._key(letter)
        return len(data)

    # -- sending text back

    def _at(self, when, text):
        if not text:
            return  # an empty piece would never be read, and block the ones behind it
        self.queue.append((when, text.encode("latin-1")))
        self.queue.sort(key=lambda item: item[0])

    def _out(self, text, delay=0.02):
        start = max([self.clock() + delay] + [when for when, _ in self.queue])
        self._at(start, text)

    def _maybe_log(self):
        """Sometimes interrupt with a log message, as a real switch does."""
        if self.random.random() < self.noise:
            again = self._prompt() + self.line if self.sync else ""
            self._out("\r\n" + self.random.choice(LOGS) + "\r\n" + again)

    def _lines(self, text):
        for line in text.split("\n"):
            if self.random.random() < self.noise:
                self._out(self.random.choice(["", "\r\n"]) + self.random.choice(LOGS) + "\r\n")
            self._out(line.rstrip("\r") + "\r\n")

    def _prompt(self):
        host = self.hostname
        return {"user": f"{host}>", "priv": f"{host}#", "config": f"{host[:20]}(config)#",
                "config-if": f"{host[:20]}(config-if)#", "config-line": f"{host[:20]}(config-line)#",
                "dialog": "Would you like to enter the initial configuration dialog? [yes/no]: ",
                "autoinstall": "Would you like to terminate autoinstall? [yes]: ",
                "press_return": "Press RETURN to get started!\r\n\r\n",
                "username": "Username: ", "login_password": "Password: ",
                "console_password": "Password: ", "enable_password": "Password: ",
                "setup": "Would you like to enter basic management setup? [yes/no]: ",
                "setup_secret": "  Enter enable secret: ", "setup_confirm": "  Confirm enable secret: ",
                "setup_menu": "[0] Go to the IOS command prompt without saving this config.\r\n\r\n"
                              "Enter your selection [2]: ",
                "save": "Destination filename [startup-config]? ",
                "overwrite": "Overwrite the previous NVRAM configuration?[confirm]",
                "replace_key": "% Do you really want to replace them? [yes/no]: ",
                "more": " --More-- ", "bootloader": "switch: ",
                "surprise": "Proceed with something odd? [confirm]"}.get(self.mode, "")

    def _go(self, mode):
        self.mode, self.line = mode, ""
        self._out(self._prompt())
        if mode == "press_return" and self.restart_log:
            self._out(RESTART_LOG)
        self._maybe_log()

    def _finish_boot(self):
        if self.mode == "boot" and self.clock() >= self.boot_done:
            self._go(self.after_boot)

    # -- receiving what was typed

    def _key(self, letter):
        if self.mode in ("boot", "dead"):
            return
        if self.sleepy:
            self.sleepy -= letter == "\r"
            return
        if self.mode == "garbage":
            self._out("\xf8\x80\xfe\xe6\x98\xf8")
            return
        if self.mode == "more":
            self._go("priv")
            return
        if self.mode in ("surprise", "overwrite") and letter not in "\ry":
            self._out("\r\n")  # [confirm] takes one key: Enter or y agrees, all others cancel
            self._go("priv")
            return
        if letter == "\x03":
            self._out("^C\r\n")
            if self.mode.startswith("config"):
                self._go("priv")
            elif self.mode.startswith("setup") or self.mode in ("dialog", "autoinstall"):
                self._go("press_return")
            elif self.mode in ("save", "replace_key"):
                self._go("priv")
            else:
                self._go(self.mode)
        elif letter == "\x15":
            self._out("\x08 \x08" * len(self.line))
            self.line = ""
        elif letter == "\r":
            line, self.line = self.line, ""
            self._out("\r\n")
            self._enter(line)
        elif letter == "?":
            self._lines("  LINE    help text\n")
        else:
            if self.drop_letters:
                self.drop_letters -= 1
                return
            self.line += letter
            if "password" in self.mode or "secret" in self.mode:
                return
            width = len(self._prompt() + self.line)
            if width > 79:  # real switches scroll long lines sideways
                self._out("\r" + self._prompt() + "$" + self.line[-20:] + "\x08" * 5, 0.0)
            else:
                self._out(letter, 0.001)
            self._maybe_log()

    def _enter(self, line):
        handler = getattr(self, "_in_" + self.mode, None)
        if handler:
            handler(line)
        else:
            self._run(line.strip())

    def _in_dialog(self, line):
        if line == "no":
            self._go("setup_secret" if self.setup_secret else "autoinstall")
        elif line == "yes":
            self._go("setup")
        else:
            self._out("% Please answer 'yes' or 'no'.\r\n")
            self._go("dialog")

    def _in_setup(self, line):
        self._go("setup")

    def _in_setup_secret(self, line):
        self.pending = line
        self._go("setup_confirm" if line else "setup_secret")

    def _in_setup_confirm(self, line):
        self._go("setup_menu" if line == self.pending else "setup_secret")

    def _in_setup_menu(self, line):
        self._go("press_return" if line == "0" else "setup_menu")

    def _in_autoinstall(self, line):
        self._go("press_return" if line in ("yes", "") else "autoinstall")

    def _in_press_return(self, line):
        self._go("username" if self.users and self.console_password == "local" else
                 "console_password" if self.console_password else "user")

    def _in_username(self, line):
        self.pending = line
        self._go("login_password" if line else "username")

    def _in_login_password(self, line):
        if self.users.get(self.pending) == line:
            self._go("user")
        else:
            self._out("% Login invalid\r\n\r\n")
            self._go("username")

    def _in_console_password(self, line):
        self._go("user" if line == self.console_password else "console_password")

    def _in_enable_password(self, line):
        self.tries += 1
        if line == self.enable_secret:
            self._go("priv")
        elif self.tries >= 3:
            self._out("% Bad secrets\r\n\r\n")
            self._go("user")
        else:
            self._go("enable_password")

    def _in_bootloader(self, line):
        self._go("bootloader")

    def _in_surprise(self, line):
        self.received.append("CONFIRMED SOMETHING ODD")
        self._go("priv")

    def _in_replace_key(self, line):
        if line == "yes":
            self._make_key()
        self._go("config")

    def _in_save(self, line):
        self._go("overwrite") if self.overwrite_question else self._save()

    def _in_overwrite(self, line):
        self._save()

    def _save(self):
        self._out("Building configuration...\r\n")
        if self.broken_save:
            self._out("%Error opening nvram:/startup-config (No space left on device)\r\n", 2)
        else:
            self.saved = self.running_config()
            self._out("[OK]\r\n", 3)
        self._go("priv")

    # -- the commands it understands

    def _run(self, text):
        if not text:
            self._go(self.mode)
            return
        self.received.append(text)
        for start, reply in self.replies.items():
            if text.startswith(start):
                self._out(reply)
                self._go(self.mode)
                return
        if any(text.startswith(start) for start in self.ignore):
            self._go(self.mode)
            return
        if self.mode == "user":
            if text == "enable":
                self.tries = 0
                self._go("enable_password" if self.enable_secret else "priv")
                return
        elif self.mode == "priv":
            if self._run_privileged(text):
                return
        elif self._run_config(text):
            return
        self._out(INVALID)
        self._go(self.mode)

    def _run_privileged(self, text):
        if text == "configure terminal":
            self._out("Enter configuration commands, one per line.  End with CNTL/Z.\r\n")
            self._go("config")
            return True
        if text == "copy running-config startup-config":
            self._go("save")
            return True
        if text == "terminal length 0":
            self.paging = False
        elif text == "show version":
            self._lines(f"Cisco IOS Software, C2960X Software ({self.software}), Version 15.2(7)E4\n"
                        f"\n{self.hostname} uptime is 5 minutes\n"
                        f'System image file is "flash:/{self.image}/{self.image}.bin"\n\n'
                        f"cisco {self.model} (APM86XXX) processor (revision A0) with 524288K bytes")
        elif text == "show running-config":
            self._lines("Building configuration...\n\nCurrent configuration : 3000 bytes\n!\n"
                        + self.running_config())
        elif text == "show ip interface brief":
            status = "up" if self.vlan["up"] else "administratively down"
            self._lines("Interface              IP-Address      OK? Method Status                Protocol\n"
                        f"Vlan1                  {self.vlan['ip'] or 'unassigned':<15} YES manual {status:<21} down\n"
                        "GigabitEthernet1/0/1   unassigned      YES unset  down                  down")
        elif text == "show crypto key mypubkey rsa":
            for name in self.keys:
                self._lines(f"% Key pair was generated at: 00:02:10 UTC Mar 1 1993\nKey name: {name}\n"
                            " Key type: RSA KEYS\n Usage: General Purpose Key\n  30820122 300D0609")
        elif text == "show ip ssh":
            state = f"SSH Enabled - version {self.ssh_version}" if self.keys else "SSH Disabled - version 1.99"
            self._lines(state + "\nAuthentication timeout: 120 secs; Authentication retries: 3")
        elif text == "show running-config | section line vty":
            self._lines(self._vty_config())
        else:
            return False
        self._go("priv")
        return True

    def _run_config(self, text):
        words = text.split()
        if text == "end":
            self._out("*Mar  1 00:20:00.000: %SYS-5-CONFIG_I: Configured from console by console\r\n")
            self._go("priv")
            return True
        if words[0] == "hostname" and len(words) == 2:
            self.hostname = words[1]
        elif text.startswith("enable secret ") and len(words) == 3:
            self.enable_secret = words[2]
        elif text.startswith("ip domain-name ") and len(words) == 3:
            self.domain = words[2]
        elif text == "crypto key generate rsa modulus 2048":
            return self._generate_key()
        elif text == "ip ssh version 2":
            self.ssh_version = "2.0"
        elif words[0] == "username" and words[2:5] == ["privilege", "15", "secret"] and len(words) == 6:
            self.users[words[1]] = words[5]
        elif text == "line vty 0 15":
            self._go("config-line")
            return True
        elif text == "interface vlan 1":
            self._go("config-if")
            return True
        elif self.mode == "config-line" and text == "login local":
            self.vty["login"] = text
        elif self.mode == "config-line" and text == "transport input ssh":
            self.vty["transport"] = text
        elif self.mode == "config-if" and re.fullmatch(r"ip address \S+ \S+", text):
            self.vlan["ip"], self.vlan["mask"] = words[2:]
        elif self.mode == "config-if" and text == "no shutdown":
            self.vlan["up"] = True
            self._out(LOGS[0] + "\r\n")
        else:
            return False
        self._go(self.mode)
        return True

    def _generate_key(self):
        if not self.domain:
            self._out("% Please define a domain-name first.\r\n")
        else:
            name = f"{self.hostname}.{self.domain}"
            if name in self.keys:
                self._out(f"% You already have RSA keys defined named {name}.\r\n")
                if self.old_key_question:
                    self._go("replace_key")
                    return True
                self._out("% They will be replaced.\r\n")
            self._make_key()
        self._go("config")
        return True

    def _make_key(self):
        name = f"{self.hostname}.{self.domain}"
        self.keys = [k for k in self.keys if k != name] + [name]
        self.key_makes += 1
        self._out("\r\n% The key modulus size is 2048 bits\r\n"
                  "% Generating 2048 bit RSA keys, keys will be non-exportable...\r\n")
        self._out("[OK] (elapsed time was 95 seconds)\r\n", 1 if self.real_clock else 95)

    def _vty_config(self):
        body = f" {self.vty['login']}\n" + (f" {self.vty['transport']}\n" if self.vty["transport"] else "")
        return f"line vty 0 4\n{body}line vty 5 15\n{body}".rstrip("\n")

    def running_config(self):
        lines = ["version 15.2", "!", f"hostname {self.hostname}", "!"]
        if self.enable_secret:
            lines.append("enable secret 5 $1$abcd$fakehash")
        lines += [f"username {name} privilege 15 secret 5 $1$abcd$fakehash" for name in self.users]
        if self.domain:
            lines.append(f"ip domain-name {self.domain}")
        lines += self.extra_config.split("\n") if self.extra_config else []
        address = f" ip address {self.vlan['ip']} {self.vlan['mask']}" if self.vlan["ip"] else " no ip address"
        lines += ["!", "interface Vlan1", address] + ([] if self.vlan["up"] else [" shutdown"])
        return "\n".join(lines + ["!", "line con 0", self._vty_config(), "!", "end"])


def practice_server(port: int) -> None:
    listener = socket.create_server(("127.0.0.1", port))
    print(f"Pretend switch ready. In another window, use: --port socket://127.0.0.1:{port}")
    print("Press Ctrl+C here to stop it.", flush=True)
    listener.settimeout(0.5)
    switch = FakeSwitch("dialog", boot_seconds=20, noise=0.02, clock=time.monotonic)
    switch.boot_done += time.monotonic()
    switch.queue = [(when + time.monotonic(), data) for when, data in switch.queue]
    while True:
        try:
            connection, _ = listener.accept()
        except TimeoutError:
            continue
        with connection:
            connection.settimeout(0.02)
            while True:
                try:
                    data = connection.recv(1024)
                    if not data:
                        break
                    switch.write(data)
                except TimeoutError:
                    pass
                except OSError:
                    break
                switch._finish_boot()
                while switch.queue and switch.queue[0][0] <= time.monotonic():
                    connection.sendall(switch.queue.pop(0)[1])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run a pretend 2960X to practise on.")
    parser.add_argument("--tcp-port", type=int, default=2960)
    try:
        practice_server(parser.parse_args().tcp_port)
    except KeyboardInterrupt:
        pass
